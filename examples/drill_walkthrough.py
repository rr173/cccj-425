#!/usr/bin/env python3
"""老师视角的积水沙盘疏散演练端到端演示（仅标准库）。

用法：
    python3 examples/drill_walkthrough.py                 # 起在 127.0.0.1:8000
    python3 examples/drill_walkthrough.py --port 8011    # 指定端口

脚本会：建一张带低洼通道的冻结图 -> 开立演练（2 队 + 1 避难所 + 1 道可操作门
+ 3 拍水位/检修）-> 求解最优逐拍方案并打印 -> 按拍执行、重放第 0 拍 ->
修订未来拍条件并重新规划。所有数据落在临时 SQLite 文件，演示结束即清理。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from flood_sandbox.api import build_server  # noqa: E402


def call(method: str, url: str, body=None):
    data = None
    headers = {}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def show(title: str, payload) -> None:
    print(f"\n===== {title} =====")
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def main() -> int:
    port = 8000
    if "--port" in sys.argv:
        port = int(sys.argv[sys.argv.index("--port") + 1])

    tmp = tempfile.mkdtemp(prefix="drill-demo-")
    httpd, service, platform = build_server(
        f"{tmp}/sandbox.db", f"{tmp}/payout.db", host="127.0.0.1", port=port)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        # 1) 准备冻结图：5x3，中间一行是入海低洼通道，右端是高围墙。
        status, m = call("POST", f"{base}/admin/map/init", {
            "width": 5, "height": 3,
            "elevations": {
                "0,0": 9, "1,0": 9, "2,0": 9, "3,0": 9, "4,0": 9,
                "0,1": 0, "1,1": 0, "2,1": 0, "3,1": 0, "4,1": 9,
                "0,2": 9, "1,2": 9, "2,2": 9, "3,2": 9, "4,2": 9,
            },
        })
        assert status == 200, m
        status, v = call("POST", f"{base}/admin/versions", {"note": "演示通道图"})
        assert status == 200, v
        version = v["version"]
        print(f"冻结图 V{version} 就绪（门初始均为开放：冻结关闭边={v['closed_edges']}）")

        # 2) 开立演练。
        status, drill = call("POST", f"{base}/drills", {
            "version": version,
            "name": "初一(3)班涨水疏散演示",
            "roads": [[[0, 1], [1, 1]], [[1, 1], [2, 1]], [[2, 1], [3, 1]]],
            "teams": [
                {"team_id": "T1-先锋", "start": [1, 1], "size": 12},
                {"team_id": "T2-殿后", "start": [2, 1], "size": 8},
            ],
            "shelter": {"cell": [3, 1], "capacity": 30},
            "gates": [[[0, 1], [1, 1]]],
            "beats": [
                {"water_level": 0, "maintenance": []},
                {"water_level": 1, "maintenance": []},
                {"water_level": 1, "maintenance": ["0,1|1,1"]},
            ],
        })
        assert status == 200, drill
        did = drill["drill_id"]
        print(f"演练 {did} 已开立：下一待执行拍={drill['next_beat']}，"
              f"可操作门={[g['edge'] for g in drill['gates']]}")

        # 3) 求最优方案。注意第 2 拍门检修，求解器会把切门安排在第 1 拍。
        status, plan = call("POST", f"{base}/drills/{did}/plans", {})
        assert status == 200, plan
        show(f"最优方案 {plan['plan_id']}（最后入所拍={plan['last_entry_beat']}，"
             f"切门={plan['switch_count']}，状态={plan['status']}）", plan)

        # 4) 逐拍执行（只打印老师最关心的指令摘要）。
        pid = plan["plan_id"]
        for beat in range(3):
            status, r = call("POST", f"{base}/drills/{did}/execute",
                             {"plan_id": pid, "beat": beat})
            assert status == 200, r
            gate = ("不切门" if r["gate"] is None
                    else f"切门 {r['gate']['edge']} "
                         f"{r['gate']['before_closed']}->{r['gate']['after_closed']}")
            moves = "; ".join(
                f"{m['team_id']} {m['from']}->{m['to']}（道路 {m['road']}）"
                for m in r["moves"]) or "无移动"
            entries = ", ".join(f"{e['team_id']}({e['size']}人)" for e in r["entries"]) or "无"
            print(f"[第{r['beat']}拍] 水位={r['water_level']} 门：{gate}")
            print(f"         移动：{moves}")
            print(f"         入所：{entries}；避难名额 {r['shelter']['occupancy']}/"
                  f"{r['shelter']['capacity']}；淹水格数={r['flooded_count']}；"
                  f"下一待执行拍={r['next_beat']}")

        # 5) 幂等重放第 1 拍。
        status, replay = call("POST", f"{base}/drills/{did}/execute",
                             {"plan_id": pid, "beat": 1})
        print(f"\n重送 {pid} 第 1 拍 -> HTTP {status}，replayed={replay.get('replayed')} "
              f"（返回原结果，不重复生效）")

        # 6) 修订尚未执行的拍（本例 3 拍已全部执行，故另开一场演示修订/重规划）。
        status, drill2 = call("POST", f"{base}/drills", {
            "version": version,
            "name": "修订重规划演示",
            "roads": [[[x, 1], [x + 1, 1]] for x in range(3)],
            "teams": [{"team_id": "T1", "start": [1, 1], "size": 10}],
            "shelter": {"cell": [3, 1], "capacity": 20},
            "gates": [[[0, 1], [1, 1]]],
            "beats": [{"water_level": 0, "maintenance": []} for _ in range(4)],
        })
        did2 = drill2["drill_id"]
        p1 = call("POST", f"{base}/drills/{did2}/plans", {})[1]
        call("POST", f"{base}/drills/{did2}/execute", {"plan_id": p1["plan_id"], "beat": 0})
        # 老师把第 2 拍水位改成 1 并安排门检修。
        status, rev = call("POST", f"{base}/drills/{did2}/revise", {"updates": [
            {"beat": 1, "water_level": 1, "maintenance": ["0,1|1,1"]},
            {"beat": 2, "water_level": 1, "maintenance": []},
            {"beat": 3, "water_level": 0, "maintenance": []},
        ]})
        assert status == 200, rev
        old = call("POST", f"{base}/drills/{did2}/execute",
                   {"plan_id": p1["plan_id"], "beat": 1})
        print(f"\n修订后旧方案剩余指令执行 -> HTTP {old[0]} {old[1].get('type')}："
              f"{old[1].get('error')}")
        p2 = call("POST", f"{base}/drills/{did2}/plans", {})[1]
        print(f"重新规划 {p2['plan_id']}：feasible={p2['feasible']} "
              f"start_beat={p2['start_beat']} L={p2['last_entry_beat']} "
              f"切门={p2['switch_count']}")
        for bp in p2["instructions"]:
            sw = "无切门" if bp["gate_switch"] is None else \
                f"切 {bp['gate_switch']['edge']}->{bp['gate_switch']['to_closed']}"
            mv = [(m["team_id"], m["from"], m["to"]) for m in bp["moves"]]
            en = [e["team_id"] for e in bp["entries"]]
            print(f"  第{bp['beat']}拍：{sw}；移动={mv}；入所={en}")
        print("\n演示完成。接口用法详见 README.md 的“疏散演练调度”一节。")
        return 0
    finally:
        httpd.shutdown()
        httpd.server_close()
        service.close()
        platform.close()
        thread.join(timeout=3)
        time.sleep(0.05)


if __name__ == "__main__":
    raise SystemExit(main())

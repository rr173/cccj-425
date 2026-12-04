#!/usr/bin/env python3
"""老师视角的蓄排实验端到端演示（仅标准库）。

用法：
    python3 examples/storage_walkthrough.py                 # 起在 127.0.0.1:8000
    python3 examples/storage_walkthrough.py --port 8012

演示内容：
 1. 建一张低地冻结图，登记并冻结一道关闭的阀；
 2. 从冻结图开立蓄排实验（选格、选阀、统一最高水面、量杯、初始示踪水）；
 3. 打印初始平衡态（每格水量与各来源份额）；
 4. 关阀切分水体，看各格留住自己的水；
 5. 从同一历史状态开两条实验，各试一种抽法，比较结果；
 6. 幂等重放与历史步查询。

所有数据落在临时 SQLite，演示结束即清理。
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


def show_state(view: dict) -> None:
    """老师最关心的逐格水量与来源、量杯水量。"""
    print("  阀态: " + ", ".join(
        f"{e}={('关' if c else '开')}" for e, c in view["valves"].items()))
    for comp in view["components"]:
        print(f"  水体 {comp['cells']} 水面={comp['level']} "
              f"总水量={comp['volume']} 来源={comp['sources']}")
    for key, cell in view["cells"].items():
        print(f"    格 {key} 底高={cell['base']} 水量={cell['volume']} "
              f"来源={cell['sources']}")
    for cid, cup in view["cups"].items():
        print(f"    量杯 {cid} 容量={cup['capacity']} 水量={cup['volume']} "
              f"内容={cup['contents']}")


def main() -> int:
    port = 8000
    if "--port" in sys.argv:
        port = int(sys.argv[sys.argv.index("--port") + 1])

    tmp = tempfile.mkdtemp(prefix="storage-demo-")
    httpd, service, platform = build_server(
        f"{tmp}/sandbox.db", f"{tmp}/payout.db", host="127.0.0.1", port=port)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        # 1) 冻结图：3x3 中间行三格低地，x=0..2 底高 0/0/0；(1,1)|(2,1) 之间一道阀。
        status, m = call("POST", f"{base}/admin/map/init", {
            "width": 3, "height": 3,
            "elevations": {
                "0,0": 9, "1,0": 9, "2,0": 9,
                "0,1": 0, "1,1": 0, "2,1": 0,
                "0,2": 9, "1,2": 9, "2,2": 9,
            },
        })
        assert status == 200, m
        status, _ = call("POST", f"{base}/admin/gates", {"edge": [[1, 1], [2, 1]]})
        assert status == 200
        status, v = call("POST", f"{base}/admin/versions", {"note": "演示低地图"})
        assert status == 200, v
        print(f"冻结图 V{v['version']} 就绪，关闭边={v['closed_edges']}")

        # 2) 开立实验：三格蓄水，阀 0,1|1,1 开、1,1|2,1 沿用冻结图（关）。
        #    红水 2 在 (0,1)，蓝水 1 在 (2,1)；量杯 C1 有绿水 3。
        status, exp = call("POST", f"{base}/storage-experiments", {
            "version": v["version"], "name": "三(1)班蓄排演示",
            "cells": [[0, 1], [1, 1], [2, 1]],
            "valves": ["0,1|1,1", "1,1|2,1"],
            "max_surface": 5,
            "cups": [{"cup": "C1", "capacity": 20}, {"cup": "C2", "capacity": 20}],
            "initial_sources": {
                "cells": {"0,1": {"red": 2}, "2,1": {"blue": 1}},
                "cups": {"C1": {"green": 3}},
            },
        })
        assert status == 200, exp
        sid = exp["experiment_id"]
        print(f"\n实验 {sid} 开立（初始平衡态）：")
        show_state(exp)

        # 3) 第1步：开阀 1,1|2,1 合并三格，同时把 1 单位水抽进量杯 C2。
        status, r1 = call("POST", f"{base}/storage-experiments/{sid}/steps", {
            "step": 1,
            "valve_changes": [{"edge": "1,1|2,1", "closed": False}],
            "pumps": [{"from": {"cell": "0,1"}, "to": {"cup": "C2"}, "amount": 1}],
        })
        assert status == 200, r1
        print(f"\n第1步（开阀 + 从 (0,1) 抽 1 到 C2）：")
        print(f"  抽出水的来源份额={r1['pumps'][0]['sources']}（取合并前混匀比例）")
        show_state(r1)

        # 4) 第2步：关阀 0,1|1,1 切出 (0,1)。
        status, r2 = call("POST", f"{base}/storage-experiments/{sid}/steps", {
            "step": 2, "valve_changes": [{"edge": "0,1|1,1", "closed": True}],
            "pumps": [],
        })
        assert status == 200, r2
        print(f"\n第2步（关阀 0,1|1,1，水体切分）：")
        show_state(r2)

        # 5) 从第 1 步开两条实验，比较两种抽法。
        status, a = call("POST", f"{base}/storage-experiments/{sid}/branch",
                         {"from_step": 1, "name": "抽法A(抽1)"})
        status, b = call("POST", f"{base}/storage-experiments/{sid}/branch",
                         {"from_step": 1, "name": "抽法B(抽2)"})
        sa, sb = a["experiment_id"], b["experiment_id"]
        status, ra = call("POST", f"{base}/storage-experiments/{sa}/steps", {
            "step": 2, "pumps": [{"from": {"cell": "1,1"}, "to": {"cup": "C1"},
                                 "amount": 1}]})
        assert status == 200, ra
        status, rb = call("POST", f"{base}/storage-experiments/{sb}/steps", {
            "step": 2, "pumps": [{"from": {"cell": "1,1"}, "to": {"cup": "C1"},
                                 "amount": 2}]})
        assert status == 200, rb
        print(f"\n从第1步开两条实验比较抽法：")
        print(f"  抽法A {sa} 第2步抽1 -> C1 杯水量={ra['cups']['C1']['volume']}，"
              f"来源={ra['cups']['C1']['contents']}")
        print(f"  抽法B {sb} 第2步抽2 -> C1 杯水量={rb['cups']['C1']['volume']}，"
              f"来源={rb['cups']['C1']['contents']}")
        print(f"  A 的格体各格水量={[c['volume'] for c in ra['cells'].values()]}")
        print(f"  B 的格体各格水量={[c['volume'] for c in rb['cells'].values()]}")

        # 6) 幂等重放与历史查询
        status, replay = call("POST", f"{base}/storage-experiments/{sid}/steps", {
            "step": 1,
            "valve_changes": [{"edge": "1,1|2,1", "closed": False}],
            "pumps": [{"from": {"cell": "0,1"}, "to": {"cup": "C2"}, "amount": 1}],
        })
        print(f"\n重送 {sid} 第1步 -> HTTP {status}，replayed={replay.get('replayed')}")
        status, hist = call("GET", f"{base}/storage-experiments/{sid}/steps")
        parts = []
        for s in hist:
            desc = f"第{s['step']}步"
            if s["valve_changes"]:
                desc += " 阀" + ",".join(
                    f"{e['edge']}={e['closed']}" for e in s["valve_changes"])
            if s["pumps"]:
                desc += f" 泵{len(s['pumps'])}笔"
            parts.append(desc)
        print("历史步摘要：" + "; ".join(parts))
        print("\n演示完成。接口用法详见 README.md 的“蓄排实验”一节。")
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

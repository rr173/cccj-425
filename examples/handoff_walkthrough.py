#!/usr/bin/env python3
"""老师视角的“课堂堤门交接”可复跑端到端演示（仅标准库）。

本脚本同时拉起两个**独立进程**：

1. 沙盘服务：在本脚本进程内用 ``flood_sandbox.api.build_server`` 起 HTTP 服务
   （等价于 ``python3 -m flood_sandbox.api --console-url ...``）；
2. 模拟控制台：以**独立子进程**运行
   ``python3 -m flood_sandbox.console``，拥有自己的 SQLite；脚本会在演示中途
   把它杀掉再用同一 DB/端口重启，复现“控制台暂不可达 -> 交接待确认 ->
   重启后续定”。

剧情（与 tests/test_handoff_api.py 同源，可逐条复跑）：

* 选一张冻结的 5x5 星形图（中央模型池 (2,2)，四邻各一道堤门，初态全关）
  开立演示，指定 W/E/N/S 四道四邻堤门交给控制台；
* 第一组接管 W 并开闸，淹水查询按控制台实际门态算出中央池进水；
* 复现控制台三类故障：指令延迟送达（旧组指令卡住，新组照常接手并使旧指令
  在动作时失去资格）、收到指令但延迟动作（查询不认目标位置）、已动作但回执
  丢失（对账恢复成功）；
* 演示请求编号幂等/同号异内容拒绝；
* 杀掉控制台进程：S 门交接待确认、淹水查询明确 503；重启控制台后对账续定，
  新组操作成功，旧结果与事件序号均可核对。

用法：
    python3 examples/handoff_walkthrough.py
    python3 examples/handoff_walkthrough.py --sandbox-port 8020 --console-port 8021

所有数据库落在临时目录，脚本结束自动清理服务端；控制台日志写到
``<tmp>/console.log``，失败时会打印末尾。
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)

from flood_sandbox.api import build_server  # noqa: E402
from flood_sandbox.console_client import ConsoleClient  # noqa: E402

W = "1,2|2,2"
E = "2,2|3,2"
N = "2,1|2,2"
S = "2,2|2,3"
GATES = [W, E, N, S]
GATE_PAIRS = [
    [[1, 2], [2, 2]], [[2, 2], [3, 2]],
    [[2, 1], [2, 2]], [[2, 2], [2, 3]],
]

STAR_ELEV = {}
for x in range(5):
    for y in range(5):
        STAR_ELEV[f"{x},{y}"] = 9
for cx, cy in [(0, 2), (1, 2), (2, 2), (3, 2), (4, 2),
               (2, 0), (2, 1), (2, 3), (2, 4)]:
    STAR_ELEV[f"{cx},{cy}"] = 0


def call(method: str, url: str, body=None, timeout: float = 10):
    data = None
    headers = {}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def show(title: str, payload) -> None:
    print(f"\n----- {title} -----")
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def check(cond: bool, message: str) -> None:
    if not cond:
        raise AssertionError(f"断言失败: {message}")
    print(f"  ✓ {message}")


def wait_http(url: str, timeout: float = 15.0) -> None:
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2) as resp:
                if resp.status == 200:
                    return
        except Exception as exc:  # 进程刚启动时连接被拒是正常的
            last = exc
            time.sleep(0.15)
    raise RuntimeError(f"等待 {url} 就绪超时: {last}")


def main() -> int:
    parser = argparse.ArgumentParser(description="课堂堤门交接可复跑演示")
    parser.add_argument("--sandbox-port", type=int, default=8020)
    parser.add_argument("--console-port", type=int, default=8021)
    args = parser.parse_args()

    tmp = tempfile.mkdtemp(prefix="handoff-demo-")
    console_db = os.path.join(tmp, "gate_console.db")
    console_log = open(os.path.join(tmp, "console.log"), "wb")  # noqa: SIM115
    env = dict(os.environ, PYTHONPATH=REPO_ROOT)
    console_proc: subprocess.Popen | None = None

    def start_console() -> subprocess.Popen:
        proc = subprocess.Popen(
            [sys.executable, "-m", "flood_sandbox.console",
             "--db", console_db, "--host", "127.0.0.1",
             "--port", str(args.console_port)],
            cwd=REPO_ROOT, env=env, stdout=console_log, stderr=subprocess.STDOUT,
        )
        wait_http(f"http://127.0.0.1:{args.console_port}/health")
        return proc

    def stop_console(proc: subprocess.Popen) -> None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)

    print("=" * 72)
    print("课堂堤门交接演示：沙盘服务 + 独立模拟控制台（双 SQLite，仅 HTTP 交互）")
    print(f"临时目录: {tmp}")
    print("=" * 72)

    console_proc = start_console()
    cc = ConsoleClient(f"http://127.0.0.1:{args.console_port}")
    print(f"[控制台] 独立进程已启动: http://127.0.0.1:{args.console_port} "
          f"(DB={console_db})")

    httpd, service, platform = build_server(
        os.path.join(tmp, "sandbox.db"), os.path.join(tmp, "payout.db"),
        host="127.0.0.1", port=args.sandbox_port,
        console_url=f"http://127.0.0.1:{args.console_port}",
    )
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{args.sandbox_port}"
    wait_http(f"{base}/admin/versions")  # GET 不存在也会回 404，说明 HTTP 在听；改用下面探测
    print(f"[沙盘] 服务已启动: {base}（已配置 --console-url 指向控制台）")

    try:
        # 0) 准备并冻结星形图：四道四邻门登记时默认关闭，冻结快照包含这四条边。
        st, m = call("POST", f"{base}/admin/map/init",
                      {"width": 5, "height": 5, "elevations": STAR_ELEV})
        check(st == 200, f"初始化 5x5 星形图 (HTTP {st})")
        for pair in GATE_PAIRS:
            st, g = call("POST", f"{base}/admin/gates", {"edge": pair})
            check(st == 200 and g["closed"] is True, f"登记堤门 {pair}（默认关闭）")
        st, v = call("POST", f"{base}/admin/versions", {"note": "课堂星形四邻图"})
        check(st == 200, f"冻结版本 V{v['version']}，关闭边 {len(v['closed_edges'])} 条")
        version = v["version"]

        # 1) 开立课堂演示：指定 W/E/N/S 四道四邻堤门交给控制台。
        st, d = call("POST", f"{base}/handoff-demos", {
            "version": version, "name": "三(2)班堤门交接课", "gates": GATES})
        check(st == 200, f"开立演示 {d.get('demo_id')}（HTTP {st}）")
        did = d["demo_id"]
        check([g["edge"] for g in d["gates"]] == GATES, "四道指定堤门顺序与内容正确")
        check(all(g["initial_closed"] for g in d["gates"]), "四门初态全部取自冻结图（关）")
        check(d["console"]["provisioned"], "演示与初态已登记到独立控制台")

        # 2) 第一组接管 W；其开闸指令被受理且控制台立即实际动作。
        st, h1 = call("POST", f"{base}/handoff-demos/{did}/handovers",
                      {"request_id": "HO-W1", "gate": W, "group_id": "第一组"})
        check(st == 200 and h1["confirmed"], f"第一组接管 W：{h1.get('status')}（任次 {h1.get('tenure_no')}）")
        st, c1 = call("POST", f"{base}/handoff-demos/{did}/commands", {
            "request_id": "CMD-1", "gate": W, "closed": False, "handover_id": "HO-W1"})
        check(st == 200 and c1["lifecycle"] == "acted",
              f"CMD-1 开 W：沙盘受理且控制台已动作（{c1.get('lifecycle')}/"
              f"{c1.get('outcome')}，changed={c1.get('changed')}）")
        st, f1 = call("POST", f"{base}/handoff-demos/{did}/flood", {"water_level": 1})
        check(st == 200 and [2, 2] in f1["flooded_cells"],
              f"按控制台实际门态查水位 1：中央池 (2,2) 已淹，共 {f1['count']} 格")

        # 3) 故障一：指令延迟送达。旧组 CMD-2（关 W）卡在控制台送达暂存。
        cc.set_fault("delivery_delay")
        st, c2 = call("POST", f"{base}/handoff-demos/{did}/commands", {
            "request_id": "CMD-2", "gate": W, "closed": True, "handover_id": "HO-W1"})
        check(st == 200 and c2["lifecycle"] == "delivery_delayed",
              "CMD-2 延迟送达：沙盘已受理，控制台暂存（delivery_delayed）")
        check([q["request_id"] for q in cc.admin_queue()["staged"]] == ["CMD-2"],
              "控制台管理队列可见滞留的 CMD-2")

        # 老师不等滞留指令，把 W 交给第二组——接管一次成功，新组即可操作。
        st, h2 = call("POST", f"{base}/handoff-demos/{did}/handovers",
                      {"request_id": "HO-W2", "gate": W, "group_id": "第二组"})
        check(st == 200 and h2["confirmed"] and h2["tenure_no"] == 2,
              "第二组接管 W 成功（任次 2），无须等待 CMD-2 送达/动作")
        st, c3 = call("POST", f"{base}/handoff-demos/{did}/commands", {
            "request_id": "CMD-3", "gate": W, "closed": False, "handover_id": "HO-W2"})
        check(st == 200, f"新组 CMD-3 以 HO-W2 身份提交并受理（{c3.get('lifecycle')}）")

        # 推进控制台管线：CMD-2 动作时发现任次已被 HO-W2 取代 -> 失去资格；
        # CMD-3 属现任次 -> 动作。交接前已动作的 CMD-1 仍为成功。
        pump = cc.pump("all")
        outcomes = {p["request_id"]: (p["state"], p.get("reject_reason")) for p in pump["processed"]}
        check(outcomes.get("CMD-2") == ("rejected", "tenure_superseded"),
              f"滞留旧指令 CMD-2 被裁决失去动作资格：{outcomes.get('CMD-2')}")
        check(outcomes.get("CMD-3", ("",))[0] == "acted", "新组 CMD-3 实际动作成功")
        cc.set_fault(None)
        call("POST", f"{base}/handoff-demos/{did}/sync", {})
        st, c2v = call("GET", f"{base}/handoff-demos/{did}/commands/CMD-2")
        check(c2v["lifecycle"] == "rejected", "沙盘查询 CMD-2：rejected/tenure_superseded（结果原样可查）")
        st, c1v = call("GET", f"{base}/handoff-demos/{did}/commands/CMD-1")
        check(c1v["outcome"] == "success", "交接前已实际动作的 CMD-1 仍记成功")
        st, f2 = call("POST", f"{base}/handoff-demos/{did}/flood", {"water_level": 1})
        check([2, 2] in f2["flooded_cells"], "W 实际保持开启（旧的关闭指令从未改门）")

        # 4) 故障二：收到指令但延迟动作。E 门 CMD-E 停在 queued；
        #    淹水查询只认控制台实际门态，E 仍关。
        st, he = call("POST", f"{base}/handoff-demos/{did}/handovers",
                      {"request_id": "HO-E", "gate": E, "group_id": "第三组"})
        check(st == 200 and he["confirmed"], "第三组接管 E")
        cc.set_fault("action_delay")
        st, ce = call("POST", f"{base}/handoff-demos/{did}/commands", {
            "request_id": "CMD-E", "gate": E, "closed": False, "handover_id": "HO-E"})
        check(ce["lifecycle"] == "queued" and ce["actual_closed"] is None,
              "CMD-E 已送达但延迟动作（queued，无实际位置）")
        st, fe = call("POST", f"{base}/handoff-demos/{did}/flood", {"water_level": 1})
        e_closed_now = [g for g in fe["gate_states"] if g["edge"] == E][0]["closed"]
        check(e_closed_now is True, "延迟期间淹水查询使用控制台现实：E 实际仍关（不拿目标位置当真）")
        cc.pump("action")
        cc.set_fault(None)
        call("POST", f"{base}/handoff-demos/{did}/sync", {})
        st, cev = call("GET", f"{base}/handoff-demos/{did}/commands/CMD-E")
        check(cev["lifecycle"] == "acted", "推进动作后 CMD-E 成功，E 实际开启")

        # 5) 故障三：已经动作但回执丢失。沙盘先记 result_unknown，对账后核对为成功。
        st, hn = call("POST", f"{base}/handoff-demos/{did}/handovers",
                      {"request_id": "HO-N", "gate": N, "group_id": "第四组"})
        check(st == 200 and hn["confirmed"], "第四组接管 N")
        cc.set_fault("receipt_lost")
        st, cn = call("POST", f"{base}/handoff-demos/{did}/commands", {
            "request_id": "CMD-N", "gate": N, "closed": False, "handover_id": "HO-N"})
        check(cn["lifecycle"] == "result_unknown",
              "CMD-N 回执丢失：沙盘只记结果未知，不重复发令")
        cc.set_fault(None)
        call("POST", f"{base}/handoff-demos/{did}/sync", {})
        st, cnv = call("GET", f"{base}/handoff-demos/{did}/commands/CMD-N")
        check(cnv["lifecycle"] == "acted" and cnv["outcome"] == "success",
              "对账凭请求编号核对到 CMD-N 已实际动作成功")

        # 6) 请求编号幂等与同号异内容拒绝。
        st, replay = call("POST", f"{base}/handoff-demos/{did}/handovers",
                           {"request_id": "HO-W1", "gate": W, "group_id": "第一组"})
        check(st == 200 and replay.get("replayed") and replay["tenure_no"] == 1,
              "HO-W1 同号同内容重送 -> 原请求（replayed，任次不变）")
        st, conflict = call("POST", f"{base}/handoff-demos/{did}/handovers",
                             {"request_id": "HO-W1", "gate": W, "group_id": "冒名组"})
        check(st == 409 and conflict["type"] == "StateError", "HO-W1 同号变更内容 -> 409 拒绝")
        st, replay_cmd = call("POST", f"{base}/handoff-demos/{did}/commands", {
            "request_id": "CMD-1", "gate": W, "closed": False, "handover_id": "HO-W1"})
        check(st == 200 and replay_cmd.get("replayed"), "CMD-1 同号同内容重送 -> 原结果")
        st, conflict_cmd = call("POST", f"{base}/handoff-demos/{did}/commands", {
            "request_id": "CMD-1", "gate": W, "closed": True, "handover_id": "HO-W1"})
        check(st == 409 and conflict_cmd["type"] == "StateError",
              "CMD-1 同号变更目标 -> 409 拒绝")

        # 7) 控制台独立进程停机：S 门交接只能待确认，淹水查询明确告知取不到实际门态。
        print("\n----- 模拟控制台进程停机（kill 独立子进程） -----")
        stop_console(console_proc)
        console_proc = None
        st, hs = call("POST", f"{base}/handoff-demos/{did}/handovers",
                       {"request_id": "HO-S", "gate": S, "group_id": "第五组"})
        check(st == 200 and hs["status"] == "pending_confirmation" and not hs["confirmed"],
              "控制台不可达：HO-S 由沙盘受理但停在待确认，绝不宣称成功")
        st, fs_down = call("POST", f"{base}/handoff-demos/{did}/flood", {"water_level": 1})
        check(st == 503 and "实际门态" in fs_down.get("error", ""),
              f"控制台不可达时淹水查询明确报错（HTTP {st} {fs_down.get('type')}）")
        st, bad = call("POST", f"{base}/handoff-demos/{did}/commands", {
            "request_id": "CMD-S-BAD", "gate": S, "closed": False, "handover_id": "HO-S"})
        check(st == 409 and bad["type"] == "StateError",
              "待确认交接下不能以该接管身份提交指令（409）")

        # 8) 用同一 SQLite、同一端口重启控制台：未定交接经对账续定，旧结果/事件可核对。
        print("\n----- 控制台以同一 DB/端口重启 -----")
        console_proc = start_console()
        cc = ConsoleClient(f"http://127.0.0.1:{args.console_port}")
        st, old_cmd = call("GET", f"{base}/handoff-demos/{did}/commands/CMD-N")
        check(old_cmd["lifecycle"] == "acted", "重启后沙盘侧旧指令结果原样可查")
        events_before = cc.list_events(did)
        check(len(events_before) > 0 and events_before[-1]["seq"] == len(events_before),
              f"控制台事件流水持久化（{len(events_before)} 条，序号连续）")
        st, sy = call("POST", f"{base}/handoff-demos/{did}/sync", {})
        check(st == 200 and sy["demos"][0]["handovers_confirmed"] >= 1,
              f"重启后对账续定待确认交接（报告 {sy['demos'][0]}）")
        st, hsb = call("GET", f"{base}/handoff-demos/{did}/handovers/HO-S")
        check(hsb["status"] == "confirmed" and hsb["tenure_no"] == 1, "HO-S 重启后续定成功（S 门首任）")
        st, cs = call("POST", f"{base}/handoff-demos/{did}/commands", {
            "request_id": "CMD-S", "gate": S, "closed": False, "handover_id": "HO-S"})
        check(cs["lifecycle"] == "acted", "第五组接手 S 后指令实际动作成功")

        # 9) 终态核对：四门实际全开 -> 水位 1 时整条十字低地（9 格）全淹；
        #    时间线把接管与动作的先后完整列出。
        st, ff = call("POST", f"{base}/handoff-demos/{did}/flood", {"water_level": 1})
        check(ff["count"] == 9 and [2, 2] in ff["flooded_cells"],
              f"终态四门实际全开：水位 1 淹 {ff['count']} 格（含中央池）")
        st, tl = call("GET", f"{base}/handoff-demos/{did}/timeline")
        print("\n----- 接管/动作时间线（控制台全局事件序号） -----")
        for e in tl["console_events"]:
            detail = e["detail"]
            extra = detail.get("reason") or (
                f"{detail.get('group_id', '')} 任次{detail.get('tenure_no', '')}"
                if e["kind"] == "handover_confirmed" else
                f"{detail.get('from_closed', '')}->{detail.get('to_closed', '')}"
                if e["kind"] == "command_action" else "")
            print(f"  #{e['seq']:>2} {e['kind']:<22} {e['request_id'] or '-':<10} "
                  f"{e['edge'] or '-':<14} {extra}")

        st, final_demo = call("GET", f"{base}/handoff-demos/{did}")
        show("演示最终状态（各门当前接管 + 全部指令结论）", {
            "demo_id": did,
            "gates": [{"edge": g["edge"], "actual_closed": g["actual_closed_cached"],
                       "current": g["current_handover"]} for g in final_demo["gates"]],
            "commands": [{"request_id": c["request_id"], "edge": c["edge"],
                         "target": c["target_closed"], "tenure": c["handover_id"],
                         "lifecycle": c["lifecycle"], "reason": c["reject_reason"]}
                        for c in final_demo["commands"]],
        })
        print("\n" + "=" * 72)
        print("=== 课堂堤门交接演示完成：全部断言通过 ===")
        print(f"控制台日志: {console_log.name}（临时目录 {tmp}）")
        print("接口用法见 README.md 的“堤门交接演示”一节；可复跑测试:")
        print("  python3 -m unittest tests.test_console tests.test_handoff_service "
              "tests.test_handoff_api tests.test_handoff_walkthrough -v")
        print("=" * 72)
        return 0
    finally:
        httpd.shutdown()
        httpd.server_close()
        service.close()
        platform.close()
        thread.join(timeout=3)
        if console_proc is not None and console_proc.poll() is None:
            stop_console(console_proc)
        console_log.close()


if __name__ == "__main__":
    raise SystemExit(main())

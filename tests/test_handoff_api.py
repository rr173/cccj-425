"""堤门交接的真实 HTTP 端到端测试：沙盘服务（api.build_server）与独立模拟
控制台（console.build_console_server）各跑一个线程服务器，测试只用 urllib
走 HTTP（控制台故障/推进也走它的管理接口）。

覆盖老师课堂完整流程：冻结图开立 -> 逐组接管 -> 三种延迟/丢失故障 ->
交接不等滞留指令、旧指令失效 -> 幂等/冲突状态码 -> 控制台进程停机/同端口
重启后续定待确认交接、核对旧结果 -> 按实际门态淹水查询与错误码。
"""

import json
import socket
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

from flood_sandbox.api import build_server
from flood_sandbox.console import build_console_server
from flood_sandbox.console_client import ConsoleClient

W = "1,2|2,2"
E = "2,2|3,2"
N = "2,1|2,2"
S = "2,2|2,3"
GATES = [W, E, N, S]
GATE_PAIRS = [
    [[1, 2], [2, 2]], [[2, 2], [3, 2]],
    [[2, 1], [2, 2]], [[2, 2], [2, 3]],
]

STAR_ELEV_HTTP = {}
for x in range(5):
    for y in range(5):
        STAR_ELEV_HTTP[f"{x},{y}"] = 9
for cx, cy in [(0, 2), (1, 2), (2, 2), (3, 2), (4, 2),
               (2, 0), (2, 1), (2, 3), (2, 4)]:
    STAR_ELEV_HTTP[f"{cx},{cy}"] = 0


def http(method, url, body=None):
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


def free_port():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


class HandoffApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.console_db = f"{self.tmp.name}/console.db"
        self.console_port = free_port()
        self.console_httpd, self.console = build_console_server(
            self.console_db, host="127.0.0.1", port=self.console_port)
        self.console_thread = threading.Thread(
            target=self.console_httpd.serve_forever, daemon=True)
        self.console_thread.start()
        self.cc = ConsoleClient(f"http://127.0.0.1:{self.console_port}")
        self.cc.wait_until_ready()

        self.httpd, self.service, self.platform = build_server(
            f"{self.tmp.name}/service.db",
            f"{self.tmp.name}/platform.db",
            host="127.0.0.1", port=0,
            console_url=f"http://127.0.0.1:{self.console_port}",
        )
        self.port = self.httpd.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

        status, m = http("POST", f"{self.base}/admin/map/init",
                          {"width": 5, "height": 5, "elevations": STAR_ELEV_HTTP})
        self.assertEqual(status, 200, m)
        for pair in GATE_PAIRS:
            status, g = http("POST", f"{self.base}/admin/gates", {"edge": pair})
            self.assertEqual(status, 200, g)
        status, v = http("POST", f"{self.base}/admin/versions", {"note": "星形四邻图"})
        self.assertEqual(status, 200, v)
        self.version = v["version"]

    def tearDown(self):
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
            self.service.close()
            self.platform.close()
            self.thread.join(timeout=3)
        finally:
            self._stop_console()
            self.tmp.cleanup()

    # ------------------------------------------------------------ 控制台进程控制
    def _stop_console(self):
        try:
            self.console_httpd.shutdown()
            self.console_httpd.server_close()
            self.console.close()
            self.console_thread.join(timeout=3)
        except Exception:
            pass

    def _start_console(self):
        self.console_httpd, self.console = build_console_server(
            self.console_db, host="127.0.0.1", port=self.console_port)
        self.console_thread = threading.Thread(
            target=self.console_httpd.serve_forever, daemon=True)
        self.console_thread.start()
        self.cc.wait_until_ready()

    def _ho(self, did, rid, gate, group):
        return http("POST", f"{self.base}/handoff-demos/{did}/handovers",
                    {"request_id": rid, "gate": gate, "group_id": group})

    def _cmd(self, did, rid, gate, closed, handover):
        return http("POST", f"{self.base}/handoff-demos/{did}/commands",
                    {"request_id": rid, "gate": gate, "closed": closed,
                     "handover_id": handover})

    def test_full_classroom_workflow_over_http(self):
        B = self.base
        # 1) 选冻结图开立课堂演示：恰好四道四邻堤门，初态全关取自 V1。
        st, d = http("POST", f"{B}/handoff-demos",
                      {"version": self.version, "name": "三(2)班堤门交接", "gates": GATES})
        self.assertEqual(st, 200, d)
        did = d["demo_id"]
        self.assertEqual(did, "HND-1")
        self.assertEqual([g["edge"] for g in d["gates"]], GATES)
        self.assertTrue(all(g["initial_closed"] for g in d["gates"]))
        self.assertTrue(d["console"]["provisioned"])

        st, listing = http("GET", f"{B}/handoff-demos")
        self.assertEqual(st, 200)
        self.assertTrue(any(x["demo_id"] == did for x in listing))
        st, detail = http("GET", f"{B}/handoff-demos/{did}")
        self.assertEqual(st, 200)
        self.assertEqual(len(detail["handovers"]), 0)
        self.assertEqual(len(detail["commands"]), 0)

        # 2) 第一组接管 W，提交开 W 指令 -> 受理且控制台已实际动作。
        st, h1 = self._ho(did, "HO-W1", W, "第一组")
        self.assertEqual(st, 200, h1)
        self.assertTrue(h1["confirmed"])
        self.assertEqual(h1["tenure_no"], 1)
        st, c1 = self._cmd(did, "CMD-1", W, False, "HO-W1")
        self.assertEqual(st, 200, c1)
        self.assertEqual(c1["lifecycle"], "acted")
        self.assertEqual(c1["actual_result"], "success")
        self.assertFalse(c1["actual_closed"])
        st, flood = http("POST", f"{B}/handoff-demos/{did}/flood", {"water_level": 1})
        self.assertEqual(st, 200, flood)
        self.assertIn([2, 2], flood["flooded_cells"])
        self.assertEqual(flood["count"], 9)

        # 3) 复现“指令延迟送达”：旧组关 W 指令卡在控制台暂存队列。
        self.cc.set_fault("delivery_delay")
        st, c2 = self._cmd(did, "CMD-2", W, True, "HO-W1")
        self.assertEqual(st, 200, c2)
        self.assertEqual(c2["lifecycle"], "delivery_delayed")
        self.assertEqual(c2["delivery_state"], "staged")
        self.assertEqual([x["request_id"] for x in self.cc.admin_queue()["staged"]], ["CMD-2"])

        # 老师不让下一组等：W 交给第二组，接管立即成功。
        st, h2 = self._ho(did, "HO-W2", W, "第二组")
        self.assertEqual(st, 200, h2)
        self.assertTrue(h2["confirmed"])
        self.assertEqual(h2["tenure_no"], 2)

        # 控制台推进管线：滞留旧指令在动作时刻因任次被取代而失去资格。
        pump = self.cc.pump("all")
        c2p = [p for p in pump["processed"] if p["request_id"] == "CMD-2"][0]
        self.assertEqual(c2p["state"], "rejected")
        self.assertEqual(c2p["reject_reason"], "tenure_superseded")
        self.cc.set_fault(None)

        st, sync = http("POST", f"{B}/handoff-demos/{did}/sync", {})
        self.assertEqual(st, 200, sync)
        st, c2b = http("GET", f"{B}/handoff-demos/{did}/commands/CMD-2")
        self.assertEqual(st, 200)
        self.assertEqual(c2b["lifecycle"], "rejected")
        self.assertEqual(c2b["reject_reason"], "tenure_superseded")
        # W 实际仍开（旧的关闭指令从未生效）。
        st, d2 = http("GET", f"{B}/handoff-demos/{did}")
        wg = [g for g in d2["gates"] if g["edge"] == W][0]
        self.assertFalse(wg["actual_closed_cached"])
        self.assertEqual(wg["current_handover"]["request_id"], "HO-W2")

        # 4) 请求编号幂等与同号异内容拒绝（HTTP 状态码约定）。
        st, rep = self._ho(did, "HO-W1", W, "第一组")
        self.assertEqual(st, 200)
        self.assertTrue(rep["replayed"])
        self.assertEqual(rep["tenure_no"], 1)
        st, conflict = self._ho(did, "HO-W1", W, "冲突组")
        self.assertEqual(st, 409)
        self.assertEqual(conflict["type"], "StateError")

        st, repc = self._cmd(did, "CMD-1", W, False, "HO-W1")
        self.assertEqual(st, 200)
        self.assertTrue(repc["replayed"])
        self.assertEqual(repc["action_seq"], c1["action_seq"])
        st, conflictc = self._cmd(did, "CMD-1", W, True, "HO-W1")
        self.assertEqual(st, 409)
        self.assertEqual(conflictc["type"], "StateError")

        # 5) 复现“收到指令但延迟动作”：查询只能看到控制台实际门态（E 仍关）。
        st, he = self._ho(did, "HO-E", E, "第三组")
        self.assertEqual(st, 200, he)
        self.cc.set_fault("action_delay")
        st, ce = self._cmd(did, "CMD-E", E, False, "HO-E")
        self.assertEqual(st, 200)
        self.assertEqual(ce["lifecycle"], "queued")
        self.assertIsNone(ce["actual_closed"])
        st, fe = http("POST", f"{B}/handoff-demos/{did}/flood", {"water_level": 1})
        self.assertEqual(st, 200, fe)
        e_state = [g for g in fe["gate_states"] if g["edge"] == E][0]
        self.assertTrue(e_state["closed"])  # 目标“开”尚不是现实
        self.cc.pump("action")
        http("POST", f"{B}/handoff-demos/{did}/sync", {})
        st, ceb = http("GET", f"{B}/handoff-demos/{did}/commands/CMD-E")
        self.assertEqual(ceb["lifecycle"], "acted")
        self.cc.set_fault(None)

        # 6) 复现“已经动作但回执丢失”：沙盘先记结果未知，对账后核对为成功。
        st, hn = self._ho(did, "HO-N", N, "第四组")
        self.assertEqual(st, 200, hn)
        self.cc.set_fault("receipt_lost")
        st, cn = self._cmd(did, "CMD-N", N, False, "HO-N")
        self.assertEqual(st, 200)
        self.assertEqual(cn["lifecycle"], "result_unknown")
        self.assertEqual(cn["outcome"], "unknown")
        self.cc.set_fault(None)
        st, sy = http("POST", f"{B}/handoff-demos/{did}/sync", {})
        self.assertEqual(st, 200, sy)
        st, cnb = http("GET", f"{B}/handoff-demos/{did}/commands/CMD-N")
        self.assertEqual(cnb["lifecycle"], "acted")
        self.assertEqual(cnb["outcome"], "success")

        # 7) 控制台进程真正停机：S 门交接只能待确认，淹水查询明确 503。
        self._stop_console()
        st, hs = self._ho(did, "HO-S", S, "第五组")
        self.assertEqual(st, 200, hs)  # 沙盘照常受理交接请求
        self.assertEqual(hs["status"], "pending_confirmation")
        self.assertFalse(hs["confirmed"])
        st, fs_down = http("POST", f"{B}/handoff-demos/{did}/flood", {"water_level": 1})
        self.assertEqual(st, 503)
        self.assertEqual(fs_down["type"], "ConsoleUnavailableError")
        self.assertIn("实际门态", fs_down["error"])
        # 待确认期间不能以该接管身份提交指令。
        st, bad = self._cmd(did, "CMD-S-BAD", S, False, "HO-S")
        self.assertEqual(st, 409)

        # 8) 控制台同端口、同 SQLite 重启：未定交接经对账续定，旧结果可核对。
        self._start_console()
        st, old1 = http("GET", f"{B}/handoff-demos/{did}/commands/CMD-1")
        self.assertEqual(st, 200)
        self.assertEqual(old1["lifecycle"], "acted")
        events = self.cc.list_events(did)
        self.assertIn("CMD-N", [e["request_id"] for e in events])
        st, sy2 = http("POST", f"{B}/handoff/reconcile", {})
        self.assertEqual(st, 200, sy2)
        self.assertIn(did, [d["demo_id"] for d in sy2["demos"]])
        st, hsb = http("GET", f"{B}/handoff-demos/{did}/handovers/HO-S")
        self.assertEqual(st, 200, hsb)
        self.assertEqual(hsb["status"], "confirmed")
        self.assertEqual(hsb["tenure_no"], 1)
        st, cs = self._cmd(did, "CMD-S", S, False, "HO-S")
        self.assertEqual(st, 200, cs)
        self.assertEqual(cs["lifecycle"], "acted")

        # 9) 时间线可查且控制台事件序号连续。
        st, tl = http("GET", f"{B}/handoff-demos/{did}/timeline")
        self.assertEqual(st, 200)
        self.assertTrue(tl["console_reachable"])
        seqs = [e["seq"] for e in tl["console_events"]]
        self.assertEqual(seqs, list(range(1, len(seqs) + 1)))
        st, handovers = http("GET", f"{B}/handoff-demos/{did}/handovers")
        self.assertEqual(st, 200)
        self.assertEqual({h["request_id"] for h in handovers},
                         {"HO-W1", "HO-W2", "HO-E", "HO-N", "HO-S"})
        st, cmds = http("GET", f"{B}/handoff-demos/{did}/commands")
        self.assertEqual(st, 200)
        # 实际落库 5 条：CMD-1、CMD-2、CMD-E、CMD-N、CMD-S（CMD-S-BAD 在待确认
        # 交接下被沙盘 409 拒绝，不产生指令记录；所有重送都是原记录）。
        self.assertEqual({c["request_id"] for c in cmds},
                         {"CMD-1", "CMD-2", "CMD-E", "CMD-N", "CMD-S"})

    def test_error_status_codes_over_http(self):
        B = self.base
        # 开立校验：必须恰好四道。
        st, err = http("POST", f"{B}/handoff-demos",
                       {"version": self.version, "gates": GATES[:3]})
        self.assertEqual(st, 400)
        self.assertEqual(err["type"], "ValidationError")
        st, err = http("POST", f"{B}/handoff-demos", {"version": 999, "gates": GATES})
        self.assertEqual(st, 404)

        st, d = http("POST", f"{B}/handoff-demos",
                     {"version": self.version, "gates": GATES})
        self.assertEqual(st, 200, d)
        did = d["demo_id"]

        # 不存在的演示。
        st, err = http("GET", f"{B}/handoff-demos/HND-NOPE")
        self.assertEqual(st, 404)
        st, err = http("POST", f"{B}/handoff-demos/HND-NOPE/flood", {"water_level": 1})
        self.assertEqual(st, 404)

        # 水位类型错误。
        st, err = http("POST", f"{B}/handoff-demos/{did}/flood", {"water_level": "一"})
        self.assertEqual(st, 400)

        # 控制台 down：交接仍被沙盘受理为待确认；flood 503；恢复后对账成功。
        self.cc.set_fault("down")
        st, h = self._ho(did, "HO-D", W, "甲组")
        self.assertEqual(st, 200)
        self.assertEqual(h["status"], "pending_confirmation")
        st, f = http("POST", f"{B}/handoff-demos/{did}/flood", {"water_level": 1})
        self.assertEqual(st, 503)
        self.cc.set_fault(None)
        st, sync = http("POST", f"{B}/handoff-demos/{did}/sync", {})
        self.assertEqual(st, 200)
        self.assertEqual(sync["demos"][0]["handovers_confirmed"], 1)
        st, h2 = http("GET", f"{B}/handoff-demos/{did}/handovers/HO-D")
        self.assertEqual(h2["status"], "confirmed")

        # 按门过滤指令列表（边键中的 | 需百分号编码）。
        from urllib.parse import quote
        st, c = self._cmd(did, "CMD-D", W, False, "HO-D")
        self.assertEqual(st, 200, c)
        st, lst = http("GET", f"{B}/handoff-demos/{did}/commands?gate={quote(E, safe='')}")
        self.assertEqual(st, 200)
        self.assertEqual(lst, [])
        st, lstw = http("GET", f"{B}/handoff-demos/{did}/commands?gate={quote(W, safe='')}")
        self.assertEqual(len(lstw), 1)


if __name__ == "__main__":
    unittest.main()

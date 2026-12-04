"""模拟控制台（GateConsole + 独立 HTTP 服务）测试。

覆盖：登记幂等/同号异内容拒绝、接管任次单调（同组可再接手）、
指令按当前任次裁决（旧任次/同组前任指令不能改门）、三类管线故障
（延迟送达 / 延迟动作 / 回执丢失）、down 故障、SQLite 重启续跑，
以及真实 HTTP 服务器 + 同端口重启后状态与事件序号保持。
"""

import json
import socket
import tempfile
import threading
import unittest

from flood_sandbox.console import (
    CMD_ACTED,
    CMD_QUEUED,
    CMD_REJECTED,
    CMD_STAGED,
    GateConsole,
    build_console_server,
)
from flood_sandbox.console_client import ConsoleClient
from flood_sandbox.errors import (
    ConsoleReceiptLost,
    ConsoleUnavailableError,
    StateError,
)

GATES = [
    "1,2|2,2",  # W  中央池 (2,2) 西侧
    "2,2|3,2",  # E
    "2,1|2,2",  # N
    "2,2|2,3",  # S
]


def free_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def demo_payload(**over):
    body = {
        "demo_id": "HND-1",
        "version": 1,
        "width": 5,
        "height": 5,
        "gates": [{"edge": e, "initial_closed": True} for e in GATES],
    }
    body.update(over)
    return body


class GateConsoleDomainTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = f"{self.tmp.name}/console.db"
        self.c = GateConsole(self.db)
        self.c.register_demo(demo_payload())

    def tearDown(self):
        self.c.close()
        self.tmp.cleanup()

    def ho(self, rid, edge=GATES[0], group="第一组"):
        return self.c.post_handover("HND-1", {"request_id": rid, "edge": edge, "group_id": group})

    def cmd(self, rid, edge=GATES[0], closed=False, handover="HO-1"):
        return self.c.post_command("HND-1", {
            "request_id": rid, "edge": edge, "closed": closed, "handover_id": handover})

    # ------------------------------------------------------------ 登记与初态
    def test_register_idempotent_and_content_conflict(self):
        again = self.c.register_demo(demo_payload())
        self.assertTrue(again["replayed"])
        self.assertEqual(again["actual_gates"], {e: True for e in GATES})

        with self.assertRaises(StateError):
            self.c.register_demo(demo_payload(
                gates=[{"edge": e, "initial_closed": False} for e in GATES]))
        # 不同 demo_id 是另一场演示，同内容也应正常登记
        h2 = self.c.register_demo(demo_payload(demo_id="HND-2"))
        self.assertEqual(h2["demo_id"], "HND-2")
        self.assertEqual(self.c.get_demo("HND-2")["demo_id"], "HND-2")

    def test_initial_positions_come_from_payload(self):
        c2 = GateConsole(f"{self.tmp.name}/c2.db")
        try:
            c2.register_demo(demo_payload(
                demo_id="HND-X",
                gates=[
                    {"edge": GATES[0], "initial_closed": False},
                    {"edge": GATES[1], "initial_closed": True},
                    {"edge": GATES[2], "initial_closed": False},
                    {"edge": GATES[3], "initial_closed": True},
                ]))
            snap = c2.get_demo("HND-X")
            self.assertEqual(snap["actual_gates"], {
                GATES[0]: False, GATES[1]: True, GATES[2]: False, GATES[3]: True})
        finally:
            c2.close()

    def test_invalid_gate_count_and_adjacency(self):
        with self.assertRaises(Exception):
            self.c.register_demo(demo_payload(
                demo_id="BAD", gates=[{"edge": "0,0|4,4", "initial_closed": True}]))
        with self.assertRaises(Exception):
            self.c.post_handover("HND-1",
                                  {"request_id": "HOX", "edge": "0,0|1,1", "group_id": "g"})

    # ------------------------------------------------------------ 接管任次
    def test_tenure_monotonic_per_gate_and_same_group_can_retake(self):
        h1 = self.ho("HO-W1", GATES[0], "第一组")
        h2 = self.ho("HO-W2", GATES[0], "第二组")
        h3 = self.ho("HO-W3", GATES[0], "第一组")  # 同一组日后再接手
        self.assertEqual([h1["tenure_no"], h2["tenure_no"], h3["tenure_no"]], [1, 2, 3])
        self.assertLess(h1["seq"], h2["seq"])
        self.assertLess(h2["seq"], h3["seq"])
        # 其他门的任次独立计数
        he = self.ho("HO-E1", GATES[1], "第三组")
        self.assertEqual(he["tenure_no"], 1)
        snap = self.c.get_demo("HND-1")
        self.assertEqual(snap["gates"][0]["current_handover"]["request_id"], "HO-W3")
        self.assertEqual(snap["gates"][1]["current_handover"]["request_id"], "HO-E1")

    def test_handover_idempotent_same_content_replay_conflict(self):
        h1 = self.ho("HO-1")
        h2 = self.c.post_handover("HND-1", {
            "request_id": "HO-1", "edge": GATES[0], "group_id": "第一组"})
        # 同号同内容返回同一条任次记录，不新增任次/事件
        self.assertEqual(h2["tenure_no"], h1["tenure_no"])
        self.assertEqual(h2["seq"], h1["seq"])
        self.assertEqual(len([e for e in self.c.list_events("HND-1")
                             if e["kind"] == "handover_confirmed"]), 1)
        with self.assertRaises(StateError):
            self.c.post_handover("HND-1", {
                "request_id": "HO-1", "edge": GATES[0], "group_id": "改了组"})

    # ------------------------------------------------------------ 动作裁决
    def test_command_acts_under_current_tenure_and_is_idempotent(self):
        self.ho("HO-1")
        rec = self.cmd("CMD-1", closed=False)
        self.assertEqual(rec["state"], CMD_ACTED)
        self.assertFalse(rec["actual_closed"])
        self.assertTrue(rec["changed"])
        self.assertIsNotNone(rec["action_seq"])
        snap = self.c.get_demo("HND-1")
        self.assertFalse(snap["actual_gates"][GATES[0]])

        # 同号同内容重送：原记录、原 action_seq，不产生第二个动作事件
        again = self.c.post_command("HND-1", {
            "request_id": "CMD-1", "edge": GATES[0], "closed": False, "handover_id": "HO-1"})
        self.assertTrue(again["replayed"])
        self.assertEqual(again["action_seq"], rec["action_seq"])
        actions = [e for e in self.c.list_events("HND-1")
                   if e["kind"] == "command_action" and e["request_id"] == "CMD-1"]
        self.assertEqual(len(actions), 1)

        # 同号不同内容拒绝
        with self.assertRaises(StateError):
            self.cmd("CMD-1", closed=True)

    def test_already_acted_old_command_stays_success_after_handover(self):
        self.ho("HO-OLD", GATES[0], "第一组")
        done = self.cmd("CMD-OLD", closed=False, handover="HO-OLD")
        self.assertEqual(done["state"], CMD_ACTED)
        self.ho("HO-NEW", GATES[0], "第二组")
        # 交接基于实际位置继续：W 仍是开的，控制台不会重置门位
        self.assertFalse(self.c.get_demo("HND-1")["actual_gates"][GATES[0]])
        old = self.c.get_command("HND-1", "CMD-OLD")
        self.assertEqual(old["state"], CMD_ACTED)  # 交接前已动作 -> 仍记成功

    def test_stuck_old_command_loses_qualification_after_handover(self):
        self.ho("HO-1", GATES[0], "第一组")
        self.cmd("CMD-1", closed=False, handover="HO-1")  # 先开 W
        self.ho("HO-2", GATES[0], "第二组")              # 老师让下一组接手
        # 旧任次的“关 W”指令此刻才被控制台处理 -> 拒绝，门保持开
        late = self.cmd("CMD-2", closed=True, handover="HO-1")
        self.assertEqual(late["state"], CMD_REJECTED)
        self.assertEqual(late["reject_reason"], "tenure_superseded")
        self.assertFalse(self.c.get_demo("HND-1")["actual_gates"][GATES[0]])

        # 即使同一组重新接手，上一任的指令也不能改门
        self.ho("HO-3", GATES[0], "第一组")  # 同一组再次接手（新任次）
        prev = self.cmd("CMD-3", closed=True, handover="HO-2")
        self.assertEqual(prev["state"], CMD_REJECTED)
        self.assertEqual(prev["reject_reason"], "tenure_superseded")
        self.assertFalse(self.c.get_demo("HND-1")["actual_gates"][GATES[0]])
        # 现任次指令可以动作
        cur = self.cmd("CMD-4", closed=True, handover="HO-3")
        self.assertEqual(cur["state"], CMD_ACTED)
        self.assertTrue(self.c.get_demo("HND-1")["actual_gates"][GATES[0]])

    def test_unknown_handover_rejected(self):
        rec = self.cmd("CMD-X", handover="HO-GHOST")
        self.assertEqual(rec["state"], CMD_REJECTED)
        self.assertEqual(rec["reject_reason"], "unknown_handover")

    def test_gate_independence(self):
        self.ho("HO-W", GATES[0], "A")
        self.ho("HO-E", GATES[1], "B")
        self.cmd("CMD-W", GATES[0], False, "HO-W")
        # W 交接被取代不影响 E 的现任指令
        self.ho("HO-W2", GATES[0], "C")
        e_rec = self.cmd("CMD-E", GATES[1], False, "HO-E")
        self.assertEqual(e_rec["state"], CMD_ACTED)
        snap = self.c.get_demo("HND-1")
        self.assertFalse(snap["actual_gates"][GATES[1]])
        self.assertTrue(snap["actual_gates"][GATES[2]])  # N 未动仍关

    # ------------------------------------------------------------ 故障管线
    def test_delivery_delay_stages_then_pump_delivers_and_acts(self):
        self.ho("HO-1")
        self.c.set_fault("delivery_delay")
        rec = self.cmd("CMD-D", closed=False)
        self.assertEqual(rec["state"], CMD_STAGED)
        self.assertEqual(rec["stage"], "in_transit")
        queue = self.c.admin_queue()
        self.assertEqual([x["request_id"] for x in queue["staged"]], ["CMD-D"])
        # 延迟期间控制台事件流里还没有 command_received
        self.assertFalse(any(e["request_id"] == "CMD-D" for e in self.c.list_events("HND-1")))
        # 只推进送达：进入 queued，尚未动作，门位不变
        pumped = self.c.pump("delivery")
        self.assertEqual(pumped["delivered"], ["CMD-D"])
        rec = self.c.get_command("HND-1", "CMD-D")
        self.assertEqual(rec["state"], CMD_QUEUED)
        self.assertTrue(self.c.get_demo("HND-1")["actual_gates"][GATES[0]])  # 初态关
        # 再推进动作
        acted = self.c.pump("action")
        self.assertEqual(acted["processed"][0]["state"], CMD_ACTED)
        self.assertFalse(self.c.get_demo("HND-1")["actual_gates"][GATES[0]])

    def test_action_delay_holds_until_pump(self):
        self.ho("HO-1")
        self.c.set_fault("action_delay")
        rec = self.cmd("CMD-A", closed=False)
        self.assertEqual(rec["state"], CMD_QUEUED)
        self.assertIsNotNone(rec["seq"])  # 已送达
        self.assertTrue(self.c.get_demo("HND-1")["actual_gates"][GATES[0]])  # 仍关
        out = self.c.process_one("HND-1", "CMD-A")
        self.assertEqual(out["state"], CMD_ACTED)
        self.assertFalse(self.c.get_demo("HND-1")["actual_gates"][GATES[0]])

    def test_receipt_lost_acts_and_commits_then_raises(self):
        self.ho("HO-1")
        self.c.set_fault("receipt_lost")
        with self.assertRaises(ConsoleReceiptLost):
            self.cmd("CMD-L", closed=False)
        # 控制台侧其实已经动作落库
        rec = self.c.get_command("HND-1", "CMD-L")
        self.assertEqual(rec["state"], CMD_ACTED)
        self.assertFalse(self.c.get_demo("HND-1")["actual_gates"][GATES[0]])
        # 故障解除后同号重送走幂等原记录，不再抛错、不重复动作
        self.c.set_fault(None)
        again = self.cmd("CMD-L", closed=False)
        self.assertTrue(again["replayed"])
        self.assertEqual(again["action_seq"], rec["action_seq"])

    def test_down_fault_blocks_data_plane_but_admin_works(self):
        self.c.set_fault("down")
        with self.assertRaises(ConsoleUnavailableError):
            self.c.get_demo("HND-1")
        with self.assertRaises(ConsoleUnavailableError):
            self.ho("HO-X")
        # 管理面/故障解除不经过数据面闸门
        self.assertEqual(self.c.set_fault(None)["fault"], "none")
        self.assertIn("gates", self.c.get_demo("HND-1"))

    # ------------------------------------------------------------ 重启持久化
    def test_restart_persists_gates_tenures_queue_and_events(self):
        self.ho("HO-1", GATES[0], "第一组")
        self.cmd("CMD-DONE", GATES[0], False, "HO-1")  # 已动作 W 开
        self.c.set_fault("action_delay")
        self.ho("HO-E", GATES[1], "第二组")
        self.cmd("CMD-QUEUED", GATES[1], False, "HO-E")  # 停在 queued
        self.c.set_fault("delivery_delay")
        self.ho("HO-N", GATES[2], "第三组")
        self.cmd("CMD-STAGED", GATES[2], False, "HO-N")  # 停在 staged
        self.c.close()

        # 新实例（模拟控制台进程重启）：故障开关复位，SQLite 状态全在
        c2 = GateConsole(self.db)
        try:
            snap = c2.get_demo("HND-1")
            self.assertFalse(snap["actual_gates"][GATES[0]])   # CMD-DONE 的动作保留
            self.assertTrue(snap["actual_gates"][GATES[1]])    # E 尚未动作仍关
            self.assertTrue(snap["actual_gates"][GATES[2]])    # N 暂存未送达仍关
            self.assertEqual(snap["gates"][0]["current_handover"]["request_id"], "HO-1")
            self.assertEqual(snap["gates"][1]["current_handover"]["request_id"], "HO-E")
            events = c2.list_events("HND-1")
            self.assertEqual([e["seq"] for e in events], list(range(1, len(events) + 1)))

            # 重启后继续推进两条滞留管线
            c2.pump("all")
            self.assertFalse(c2.get_demo("HND-1")["actual_gates"][GATES[1]])
            self.assertFalse(c2.get_demo("HND-1")["actual_gates"][GATES[2]])
            q = c2.admin_queue()
            self.assertEqual(q["staged"], [])
            self.assertEqual(q["queued"], [])
            # 事件序号继续单调
            seqs = [e["seq"] for e in c2.list_events("HND-1")]
            self.assertEqual(seqs, sorted(seqs))
        finally:
            c2.close()


class ConsoleHttpRestartTest(unittest.TestCase):
    """真实 HTTP 服务器 + 客户端，并在同端口重启控制台进程。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = f"{self.tmp.name}/console.db"
        self.port = free_port()
        self.httpd, self.console = build_console_server(self.db, port=self.port)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.client = ConsoleClient(f"http://127.0.0.1:{self.port}")
        self.client.wait_until_ready()

    def tearDown(self):
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
            self.console.close()
        finally:
            self.thread.join(timeout=3)
            self.tmp.cleanup()

    def _restart_console(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.console.close()
        self.thread.join(timeout=3)
        self.httpd, self.console = build_console_server(self.db, port=self.port)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.client.wait_until_ready()

    def test_http_flow_and_same_port_restart(self):
        r = self.client.register_demo(demo_payload())
        self.assertTrue(all(v is True for v in r["actual_gates"].values()))
        h = self.client.post_handover("HND-1", {
            "request_id": "HO-1", "edge": GATES[0], "group_id": "第一组"})
        self.assertEqual(h["tenure_no"], 1)
        status, rec = self.client.post_command("HND-1", {
            "request_id": "CMD-1", "edge": GATES[0], "closed": False, "handover_id": "HO-1"})
        self.assertEqual(status, 200)
        self.assertEqual(rec["state"], CMD_ACTED)

        # 故障 + pump 走真实 HTTP 管理面
        self.client.set_fault("action_delay")
        self.client.post_handover("HND-1", {
            "request_id": "HO-E", "edge": GATES[1], "group_id": "第二组"})
        _, queued = self.client.post_command("HND-1", {
            "request_id": "CMD-E", "edge": GATES[1], "closed": False, "handover_id": "HO-E"})
        self.assertEqual(queued["state"], CMD_QUEUED)

        # 控制台“进程”重启（同 DB、同端口）
        self._restart_console()
        snap = self.client.get_demo("HND-1")
        self.assertFalse(snap["actual_gates"][GATES[0]])  # 旧动作可核对
        self.assertTrue(snap["actual_gates"][GATES[1]])   # 滞留动作仍未执行
        q = self.client.admin_queue()
        self.assertEqual([x["request_id"] for x in q["queued"]], ["CMD-E"])
        pump = self.client.pump("action")
        self.assertEqual(pump["processed"][0]["request_id"], "CMD-E")
        self.assertFalse(self.client.get_demo("HND-1")["actual_gates"][GATES[1]])
        events = self.client.list_events("HND-1")
        self.assertIn("CMD-1", [e["request_id"] for e in events])
        self.assertIn("CMD-E", [e["request_id"] for e in events])


if __name__ == "__main__":
    unittest.main()

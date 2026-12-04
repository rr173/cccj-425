"""沙盘服务侧的堤门交接编排测试（真实控制台 HTTP 服务 + 真实 SQLite 双端）。

每个用例都起一个独立的 GateConsole HTTP 服务器（临时 DB、随机端口），
FloodService 通过 ConsoleClient 只经 HTTP 与其交互；覆盖题设全部关键语义：

* 冻结图开立、四道四邻堤门、初态取自冻结图、其他边沿用冻结图；
* 交接待确认/确认、控制台不可达、沙箱重启后续推；
* 受理与动作分离、三类控制台故障的对账恢复；
* 交接后旧指令（含交接前已动作 / 滞留中 / 同组再接手的上一任）的资格裁决；
* 其他门独立；请求编号幂等与同号异内容拒绝；
* 淹水查询只认控制台实际门态，取不到明确报错。
"""

import socket
import tempfile
import threading
import unittest

from flood_sandbox.console import build_console_server
from flood_sandbox.console_client import ConsoleClient
from flood_sandbox.errors import (
    ConsoleUnavailableError,
    NotFoundError,
    StateError,
    ValidationError,
)
from flood_sandbox.platform import PayoutPlatform
from flood_sandbox.service import FloodService

# 5x5 星形图：中央池 (2,2)，四条轴臂以高程 0 直通外海，其余格高程 9。
W = "1,2|2,2"   # 中央西侧四邻门
E = "2,2|3,2"   # 东侧
N = "2,1|2,2"   # 北侧
S = "2,2|2,3"   # 南侧
GATES = [W, E, N, S]
W_PAIR = [[1, 2], [2, 2]]

STAR_ELEV = {}
for x in range(5):
    for y in range(5):
        STAR_ELEV[f"{x},{y}"] = 9
for cx, cy in [(0, 2), (1, 2), (2, 2), (3, 2), (4, 2),
               (2, 0), (2, 1), (2, 3), (2, 4)]:
    STAR_ELEV[f"{cx},{cy}"] = 0

# 四道全关、水位 1 时被淹的正好是四条臂上的 8 个格（中央池干）。
ARM_CELLS = {(0, 2), (1, 2), (4, 2), (3, 2),
             (2, 0), (2, 1), (2, 4), (2, 3)}


def free_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


class HandoffServiceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.console_db = f"{self.tmp.name}/console.db"
        self.svc_db = f"{self.tmp.name}/service.db"
        self.plat_db = f"{self.tmp.name}/platform.db"

        self.console_port = free_port()
        self.console_httpd, self.console = build_console_server(
            self.console_db, host="127.0.0.1", port=self.console_port)
        self.console_thread = threading.Thread(
            target=self.console_httpd.serve_forever, daemon=True)
        self.console_thread.start()
        self.client = ConsoleClient(f"http://127.0.0.1:{self.console_port}")
        self.client.wait_until_ready()

        self.platform = PayoutPlatform(self.plat_db)
        self.svc = FloodService(self.svc_db, self.platform, console_client=self.client)

        # 准备冻结图：登记四道星形堤门（登记默认关闭）并冻结 -> V1 四门全关。
        self.svc.init_map(5, 5, {(int(k.split(",")[0]), int(k.split(",")[1])): v
                                  for k, v in STAR_ELEV.items()})
        for pair in (W_PAIR, [[2, 2], [3, 2]], [[2, 1], [2, 2]], [[2, 2], [2, 3]]):
            self.svc.register_gate(pair)
        self.version = self.svc.freeze_version("星形四邻图")["version"]

        self.demo = self.svc.create_handoff_demo(self.version, GATES, name="三(2)班交接")
        self.did = self.demo["demo_id"]

    def tearDown(self):
        self.svc.close()
        self.platform.close()
        self.console_httpd.shutdown()
        self.console_httpd.server_close()
        self.console.close()
        self.console_thread.join(timeout=3)
        self.tmp.cleanup()

    # ------------------------------------------------------------ 辅助
    def ho(self, rid, gate=W, group="第一组", did=None):
        return self.svc.create_handoff(did or self.did, rid, gate, group)

    def cmd(self, rid, gate=W, closed=False, handover="HO-1", did=None):
        return self.svc.submit_handoff_command(
            did or self.did, rid, gate, closed, handover)

    def restart_sandbox(self):
        """模拟沙盘服务进程重启：新 FloodService 从同一 SQLite 恢复。"""
        self.svc.close()
        self.platform.close()
        self.platform = PayoutPlatform(self.plat_db)
        self.svc = FloodService(self.svc_db, self.platform, console_client=self.client)
        return self.svc

    # ============================================================ 开立与初态
    def test_demo_creation_validation(self):
        with self.assertRaises(ValidationError):
            self.svc.create_handoff_demo(self.version, GATES[:3])
        with self.assertRaises(ValidationError):
            self.svc.create_handoff_demo(self.version, GATES + [W])
        with self.assertRaises(ValidationError):
            self.svc.create_handoff_demo(self.version, [W, W, E, N])
        with self.assertRaises(ValidationError):
            self.svc.create_handoff_demo(self.version, ["0,0|2,0", W, E, N])
        with self.assertRaises(NotFoundError):
            self.svc.create_handoff_demo(999, GATES)

        view = self.svc.get_handoff_demo(self.did)
        self.assertEqual(view["demo_id"], "HND-1")
        self.assertEqual([g["edge"] for g in view["gates"]], GATES)
        self.assertTrue(all(g["initial_closed"] for g in view["gates"]))
        self.assertTrue(view["console"]["provisioned"])
        self.assertEqual(self.client.get_demo(self.did)["actual_gates"],
                         {e: True for e in GATES})

    def test_initial_state_taken_from_chosen_frozen_version(self):
        # 在 V1 之后把 W 打开再冻结 V2：V2 中 W 不在关闭边集合。
        self.svc.edit_map([{"op": "set_gate", "edge": W_PAIR, "closed": False}])
        v2 = self.svc.freeze_version("W 开着的图")["version"]
        demo2 = self.svc.create_handoff_demo(v2, GATES, name="第二张冻结图")
        did2 = demo2["demo_id"]
        self.assertEqual(did2, "HND-2")
        view = self.svc.get_handoff_demo(did2)
        initial = {g["edge"]: g["initial_closed"] for g in view["gates"]}
        self.assertEqual(initial, {W: False, E: True, N: True, S: True})
        snap = self.client.get_demo(did2)
        self.assertEqual(snap["actual_gates"][W], False)
        self.assertEqual(snap["actual_gates"][E], True)

    def test_other_edges_continue_from_frozen_image(self):
        # 额外登记一道**不属本场四邻门**的西外臂门并冻结 V2，它必须整场保持封死。
        self.svc.register_gate([[0, 2], [1, 2]])  # 默认关闭
        v2 = self.svc.freeze_version("含其他封闭边")["version"]
        did2 = self.svc.create_handoff_demo(v2, GATES)["demo_id"]

        flood = self.svc.flood_handoff_demo(did2, 1)
        cells = {tuple(c) for c in flood["flooded_cells"]}
        # 西外臂门封住 (0,2)-(1,2)；四道星门全关 -> 中央与西内臂都不淹。
        self.assertEqual(cells, ARM_CELLS - {(1, 2)} | {(0, 2)})
        self.assertNotIn((2, 2), cells)
        self.assertNotIn((1, 2), cells)
        self.assertEqual(flood["frozen_other_closed_edges"], ["0,2|1,2"])
        self.assertIn("0,2|1,2", flood["used_closed_edges"])

        # 控制台只打开本场的 E 门：东臂海水经 E 进入中央；西外臂冻结门仍封着。
        self.ho("HO-E", E, "第二组", did=did2)
        self.cmd("CMD-E", E, False, "HO-E", did=did2)
        flood2 = self.svc.flood_handoff_demo(did2, 1)
        cells2 = {tuple(c) for c in flood2["flooded_cells"]}
        self.assertIn((2, 2), cells2)
        self.assertNotIn((1, 2), cells2)
        self.assertIn("0,2|1,2", flood2["used_closed_edges"])

    # ============================================================ 正常受理/动作
    def test_happy_path_accept_and_actual_action(self):
        h = self.ho("HO-1", W, "第一组")
        self.assertEqual(h["status"], "confirmed")
        self.assertTrue(h["confirmed"])
        self.assertEqual(h["tenure_no"], 1)

        c = self.cmd("CMD-1", W, False, "HO-1")
        self.assertEqual(c["accepted"], True)
        self.assertEqual(c["lifecycle"], "acted")
        self.assertEqual(c["outcome"], "success")
        self.assertFalse(c["actual_closed"])
        self.assertTrue(c["changed"])
        self.assertIsNotNone(c["action_seq"])

        flood = self.svc.flood_handoff_demo(self.did, 1)
        cells = {tuple(x) for x in flood["flooded_cells"]}
        self.assertIn((2, 2), cells)  # W 已实际打开
        self.assertEqual(flood["state_source"], "console_actual")
        self.assertEqual({g["edge"]: g["closed"] for g in flood["gate_states"]}[W], False)

    def test_flood_never_uses_pending_target_and_reports_console_down(self):
        self.ho("HO-E", E, "第二组")
        self.client.set_fault("action_delay")
        c = self.cmd("CMD-E", E, False, "HO-E")
        self.assertEqual(c["lifecycle"], "queued")
        self.assertEqual(c["outcome"], "pending")
        self.assertIsNone(c["actual_closed"])  # 尚未动作，没有实际位置

        # 目标是“开 E”，但控制台实际 E 仍关 -> 淹水集合按现实：中央不干？中央不淹。
        flood = self.svc.flood_handoff_demo(self.did, 1)
        cells = {tuple(x) for x in flood["flooded_cells"]}
        self.assertEqual(cells, ARM_CELLS)
        self.assertNotIn((2, 2), cells)
        e_state = [g for g in flood["gate_states"] if g["edge"] == E][0]
        self.assertTrue(e_state["closed"])

        # 控制台不可达：明确 503 告知，而不是拿目标位置算一个“看起来正确”的结果。
        self.client.set_fault("down")
        with self.assertRaises(ConsoleUnavailableError) as cm:
            self.svc.flood_handoff_demo(self.did, 1)
        self.assertIn("实际门态", str(cm.exception))

        self.client.set_fault(None)
        self.client.pump("action")
        report = self.svc.reconcile_handoffs(self.did)
        self.assertEqual(report["demos"][0]["console_reachable"], True)
        c2 = self.svc.get_handoff_command(self.did, "CMD-E")
        self.assertEqual(c2["lifecycle"], "acted")
        flood2 = self.svc.flood_handoff_demo(self.did, 1)
        self.assertIn((2, 2), {tuple(x) for x in flood2["flooded_cells"]})

    # ============================================================ 交接与滞留指令
    def test_delivery_delay_handover_proceeds_and_old_command_fenced(self):
        # 交接前 W 已被第一组实际打开（CMD-OPEN 成功）。
        self.ho("HO-W1", W, "第一组")
        opened = self.cmd("CMD-OPEN", W, False, "HO-W1")
        self.assertEqual(opened["lifecycle"], "acted")

        # 第一组一条“关 W”的指令卡在延迟送达管道。
        self.client.set_fault("delivery_delay")
        stuck = self.cmd("CMD-STUCK", W, True, "HO-W1")
        self.assertEqual(stuck["lifecycle"], "delivery_delayed")
        self.assertEqual(stuck["delivery_state"], "staged")
        staged = self.client.admin_queue()["staged"]
        self.assertEqual([x["request_id"] for x in staged], ["CMD-STUCK"])

        # 老师不等滞留指令，直接把 W 交给第二组 -> 接管成功。
        h2 = self.ho("HO-W2", W, "第二组")
        self.assertEqual(h2["status"], "confirmed")
        self.assertEqual(h2["tenure_no"], 2)

        # 新组立刻操作（其指令同样进入演练管道，随后随泵按序处理）。
        new_cmd = self.cmd("CMD-NEW", W, False, "HO-W2")
        self.assertEqual(new_cmd["lifecycle"], "delivery_delayed")

        # 控制台推进管道：先送达两条，再按事件序动作裁决。
        pump = self.client.pump("all")
        self.assertEqual(pump["delivered"], ["CMD-STUCK", "CMD-NEW"])
        states = {p["request_id"]: p for p in pump["processed"]}
        self.assertEqual(states["CMD-STUCK"]["state"], "rejected")
        self.assertEqual(states["CMD-STUCK"]["reject_reason"], "tenure_superseded")
        self.assertEqual(states["CMD-NEW"]["state"], "acted")

        report = self.svc.reconcile_handoffs(self.did)
        self.assertTrue(report["demos"][0]["console_reachable"])

        stuck_view = self.svc.get_handoff_command(self.did, "CMD-STUCK")
        self.assertEqual(stuck_view["lifecycle"], "rejected")
        self.assertEqual(stuck_view["outcome"], "rejected")
        self.assertEqual(stuck_view["reject_reason"], "tenure_superseded")
        new_view = self.svc.get_handoff_command(self.did, "CMD-NEW")
        self.assertEqual(new_view["lifecycle"], "acted")
        # 交接前已实际动作的旧指令仍是成功；W 实际位置保持开启（交接基于实际继续）。
        self.assertEqual(self.svc.get_handoff_command(self.did, "CMD-OPEN")["outcome"], "success")
        self.assertFalse(self.client.get_demo(self.did)["actual_gates"][W])
        flood = self.svc.flood_handoff_demo(self.did, 1)
        self.assertIn((2, 2), {tuple(x) for x in flood["flooded_cells"]})

        # 事件先后链可解释：HO-W2 位于 CMD-OPEN 动作之后、CMD-STUCK 裁决之前。
        events = self.client.list_events(self.did)
        seq_open_action = next(e["seq"] for e in events
                               if e["request_id"] == "CMD-OPEN" and e["kind"] == "command_action")
        seq_ho2 = next(e["seq"] for e in events if e["request_id"] == "HO-W2")
        seq_stuck_action = next(e["seq"] for e in events
                                if e["request_id"] == "CMD-STUCK" and e["kind"] == "command_action")
        self.assertLess(seq_open_action, seq_ho2)
        self.assertLess(seq_ho2, seq_stuck_action)

    def test_same_group_retake_previous_tenure_commands_cannot_change_gate(self):
        self.ho("HO-1", W, "第一组")
        self.cmd("CMD-1", W, False, "HO-1")  # 第一组开 W

        # 同一组日后重新接手，生成新任次 HO-2。
        h2 = self.ho("HO-2", W, "第一组")
        self.assertEqual(h2["tenure_no"], 2)

        # 引用上一任 HO-1 的指令即使此刻才送达，也被控制台拒绝。
        old = self.cmd("CMD-2", W, True, "HO-1")
        self.assertEqual(old["lifecycle"], "rejected")
        self.assertEqual(old["reject_reason"], "tenure_superseded")
        self.assertFalse(self.client.get_demo(self.did)["actual_gates"][W])

        # 现任 HO-2 的关 W 指令生效。
        cur = self.cmd("CMD-3", W, True, "HO-2")
        self.assertEqual(cur["lifecycle"], "acted")
        self.assertTrue(self.client.get_demo(self.did)["actual_gates"][W])

        flood = self.svc.flood_handoff_demo(self.did, 1)
        self.assertEqual({tuple(c) for c in flood["flooded_cells"]}, ARM_CELLS)

    def test_other_gates_control_and_accepted_commands_proceed(self):
        # W 门发生交接与旧指令失效的整个过程，E/N 两门照常交接、动作。
        self.ho("HO-W1", W, "第一组")
        self.cmd("CMD-W1", W, False, "HO-W1")
        self.ho("HO-W2", W, "第二组")
        w_old = self.cmd("CMD-W2", W, True, "HO-W1")
        self.assertEqual(w_old["lifecycle"], "rejected")

        self.ho("HO-E", E, "第三组")
        e_cmd = self.cmd("CMD-E", E, False, "HO-E")
        self.assertEqual(e_cmd["lifecycle"], "acted")
        self.ho("HO-N", N, "第四组")
        n_cmd = self.cmd("CMD-N", N, False, "HO-N")
        self.assertEqual(n_cmd["lifecycle"], "acted")

        snap = self.client.get_demo(self.did)
        self.assertFalse(snap["actual_gates"][E])
        self.assertFalse(snap["actual_gates"][N])
        # E、N 各自的任次都从 1 开始，不受 W 任次影响。
        self.assertEqual(snap["gates"][1]["current_handover"]["request_id"], "HO-E")
        self.assertEqual(snap["gates"][2]["current_handover"]["request_id"], "HO-N")

    # ============================================================ 回执丢失
    def test_receipt_lost_leaves_unknown_then_reconcile_acts(self):
        self.ho("HO-N", N, "第四组")
        self.client.set_fault("receipt_lost")
        c = self.cmd("CMD-L", N, False, "HO-N")
        # 沙盘受理成功，但转发回执丢失 -> 结果未知，不假装成功。
        self.assertEqual(c["lifecycle"], "result_unknown")
        self.assertEqual(c["outcome"], "unknown")
        # 控制台侧其实已动作提交。
        console_rec = self.client.get_command(self.did, "CMD-L")
        self.assertEqual(console_rec["state"], "acted")

        self.client.set_fault(None)
        report = self.svc.reconcile_handoffs(self.did)
        self.assertGreaterEqual(report["commands_synced"], 1)
        c2 = self.svc.get_handoff_command(self.did, "CMD-L")
        self.assertEqual(c2["lifecycle"], "acted")
        self.assertEqual(c2["outcome"], "success")

        # 同号重送仍是原请求，不产生第二次动作。
        replay = self.cmd("CMD-L", N, False, "HO-N")
        self.assertTrue(replay["replayed"])
        actions = [e for e in self.client.list_events(self.did)
                   if e["request_id"] == "CMD-L" and e["kind"] == "command_action"]
        self.assertEqual(len(actions), 1)

        flood = self.svc.flood_handoff_demo(self.did, 1)
        self.assertIn((2, 2), {tuple(x) for x in flood["flooded_cells"]})

    # ============================================================ 幂等/冲突
    def test_request_id_idempotency_and_content_conflict(self):
        h1 = self.ho("HO-1", W, "第一组")
        h1_replay = self.ho("HO-1", W, "第一组")
        self.assertTrue(h1_replay.get("replayed"))
        self.assertEqual(h1_replay["tenure_no"], h1["tenure_no"])

        with self.assertRaises(StateError):
            self.ho("HO-1", W, "另一组")  # 同号不同内容

        c1 = self.cmd("CMD-1", W, False, "HO-1")
        c1_replay = self.cmd("CMD-1", W, False, "HO-1")
        self.assertTrue(c1_replay.get("replayed"))
        self.assertEqual(c1_replay["action_seq"], c1["action_seq"])

        with self.assertRaises(StateError):
            self.cmd("CMD-1", W, True, "HO-1")  # 同号改目标

        # 同一请求编号拿到另一场演示、内容不同 -> 同样拒绝。
        demo2 = self.svc.create_handoff_demo(self.version, GATES, name="第二场")
        with self.assertRaises(StateError):
            self.svc.create_handoff(demo2["demo_id"], "HO-1", E, "第二组")

    def test_command_requires_confirmed_handover_of_same_gate(self):
        # 控制台 down 时交接停在待确认；引用它提交指令必须被沙盘拒绝（409）。
        self.client.set_fault("down")
        pending = self.ho("HO-P", E, "第三组")
        self.assertEqual(pending["status"], "pending_confirmation")
        self.assertFalse(pending["confirmed"])
        with self.assertRaises(StateError):
            self.cmd("CMD-BAD", E, False, "HO-P")
        # 引用不存在的接管 / 跨门接管 -> 400 类校验错误
        self.client.set_fault(None)
        with self.assertRaises(ValidationError):
            self.cmd("CMD-BAD2", W, False, "HO-GHOST")
        self.ho("HO-E", E, "第三组")
        with self.assertRaises(ValidationError):
            self.cmd("CMD-BAD3", W, False, "HO-E")  # HO-E 属于 E 门

    # ============================================================ 重启续跑
    def test_sandbox_restart_resumes_pending_handover_and_keeps_results(self):
        # 先有一条确定成功的旧结果。
        self.ho("HO-W", W, "第一组")
        self.cmd("CMD-OLD", W, False, "HO-W")

        # 控制台不可达期间老师为 E 门发起交接 -> 待确认。
        self.client.set_fault("down")
        pending = self.ho("HO-E-PEND", E, "第三组")
        self.assertEqual(pending["status"], "pending_confirmation")

        # 沙盘服务重启：启动对账遇到控制台 down，安全跳过且不丢状态。
        svc2 = self.restart_sandbox()
        listing = svc2.list_handoff_demos()
        self.assertEqual(listing[0]["handovers_pending"], 1)
        old_cmd = svc2.get_handoff_command(self.did, "CMD-OLD")
        self.assertEqual(old_cmd["lifecycle"], "acted")  # 旧结果原样可查

        # 控制台恢复；再次重启沙盘也可以（这里直接对账）把待确认交接续定。
        self.client.set_fault(None)
        report = svc2.reconcile_handoffs()
        self.assertEqual(report["handovers_confirmed"], 1)
        ho = svc2.get_handoff_handover(self.did, "HO-E-PEND")
        self.assertEqual(ho["status"], "confirmed")
        self.assertEqual(ho["tenure_no"], 1)

        # 新组接手后可以操作。
        c = svc2.submit_handoff_command(self.did, "CMD-E-NEW", E, False, "HO-E-PEND")
        self.assertEqual(c["lifecycle"], "acted")

    def test_timeline_merges_ordering(self):
        self.ho("HO-1", W, "第一组")
        self.cmd("CMD-1", W, False, "HO-1")
        self.ho("HO-2", W, "第二组")
        self.cmd("CMD-2", W, True, "HO-1")  # 被取代拒绝
        tl = self.svc.handoff_timeline(self.did)
        self.assertTrue(tl["console_reachable"])
        self.assertIsNotNone(tl["console_events"])
        seqs = [e["seq"] for e in tl["console_events"]]
        self.assertEqual(seqs, sorted(seqs))
        kinds = [(e["kind"], e["request_id"]) for e in tl["timeline"]]
        self.assertIn(("handover", "HO-2"), kinds)
        result2 = [e for e in tl["timeline"]
                   if e["kind"] == "command_result" and e["request_id"] == "CMD-2"][0]
        self.assertEqual(result2["outcome"], "rejected")

    def test_flood_validation(self):
        with self.assertRaises(ValidationError):
            self.svc.flood_handoff_demo(self.did, "1")
        with self.assertRaises(NotFoundError):
            self.svc.flood_handoff_demo("HND-NOPE", 1)


if __name__ == "__main__":
    unittest.main()

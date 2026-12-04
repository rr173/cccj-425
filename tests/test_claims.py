"""理赔全流程测试：凭据校验、去重租约、并行分片、FIFO 唤醒、撤回与更正。"""

import tempfile
import unittest

from flood_sandbox import FloodService, PayoutPlatform
from flood_sandbox.errors import StateError, ValidationError
from flood_sandbox.service import (
    CELL_CANCELLED, CELL_INFLIGHT, CELL_PAID, CELL_PAID_ELSEWHERE,
    CLAIM_PAID, CLAIM_REJECTED, CLAIM_REVIEW, CLAIM_WITHDRAWN,
)

A, B, C = [0, 1], [1, 1], [2, 1]  # 走廊三格；B-C 之间有一道可开闭的堤门，C 是内陆格


class ClaimTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        # 手动裁决台端，便于精确演练“等待台端结果期间”的并发情形。
        self.platform = PayoutPlatform(f"{self.tmp.name}/platform.db", auto_settle=False)
        self.svc = FloodService(f"{self.tmp.name}/service.db", self.platform)
        # 5x3：中间一行是入海走廊，海水只从左边界 (0,1) 进入；右端 (4,1) 是高墙。
        # B-C 之间登记一道关闭的堤门：水位 3 时只有门外的 A、B 被淹，门内 C 保持干燥。
        self.svc.init_map(
            5, 3,
            {
                (0, 0): 9, (1, 0): 9, (2, 0): 9, (3, 0): 9, (4, 0): 9,
                (0, 1): 0, (1, 1): 0, (2, 1): 0, (3, 1): 0, (4, 1): 9,
                (0, 2): 9, (1, 2): 9, (2, 2): 9, (3, 2): 9, (4, 2): 9,
            },
        )
        self.svc.register_gate([B, C])
        self.svc.freeze_version("理赔演练版")  # V1：关门，水位 3 仅 A、B 淹
        self.policy = self.svc.create_policy(
            cells=[A, B, C], version=1, water_level=3,
            amounts={"0,1": 100, "1,1": 101, "2,1": 102},
        )
        self.pid = self.policy["policy_id"]

    def tearDown(self):
        self.svc.close()
        self.platform.close()
        self.tmp.cleanup()

    def cell_state(self, claim, cell):
        (entry,) = [c for c in claim["cells"] if c["cell"] == tuple(cell)]
        return entry["state"]

    def op_of(self, claim, cell):
        (entry,) = [c for c in claim["cells"] if c["cell"] == tuple(cell)]
        return entry["op_id"]

    def settle_all(self, claim, status="success", **kw):
        for cell in claim["cells"]:
            self.svc.settle_operation(cell["op_id"], status, **kw)

    def open_gate_freeze_v2(self):
        """开门并冻结第二版：V2 水位 3 下 A、B、C 三格全淹。"""
        self.svc.edit_map([{"op": "set_gate", "edge": [B, C], "closed": False}])
        return self.svc.freeze_version("开门版")


class CredentialTest(ClaimTestBase):
    def test_claimed_must_be_actually_flooded_subset(self):
        # 关门版水位 3 确切被淹关注格是 A、B；只报子集 [A] 是合法分片申请。
        claim = self.svc.submit_claim(self.pid, [A])
        self.assertEqual(claim["water_level"], 3)
        self.assertEqual(self.cell_state(claim, A), CELL_INFLIGHT)

        # 把门内干燥的 C 虚报为被淹 -> 明确拒绝，且指出确切被淹集合。
        with self.assertRaises(ValidationError) as ctx:
            self.svc.submit_claim(self.pid, [A, C])
        self.assertIn("并未被淹", str(ctx.exception))

        # 水位 0 下没有格被淹，空申报/干地申报都拒绝。
        with self.assertRaises(ValidationError):
            self.svc.submit_claim(self.pid, [A], water_level=0)
        with self.assertRaises(ValidationError):
            self.svc.submit_claim(self.pid, [])

    def test_cell_outside_policy_rejected(self):
        with self.assertRaises(ValidationError):
            self.svc.submit_claim(self.pid, [A, [2, 2]])

    def test_reference_version_is_snapshot(self):
        # 冻结后在工作图上开门并垫高 B：旧保单理赔仍按 V1（关门、低高程）计算并受理。
        self.svc.edit_map([
            {"op": "set_gate", "edge": [B, C], "closed": False},
            {"op": "set_elevation", "cell": B, "elevation": 9},
        ])
        claim = self.svc.submit_claim(self.pid, [A, B])
        self.assertEqual(claim["status"], CLAIM_REVIEW)  # 已受理，等待台端
        # 工作图上 B 已垫高，证明保单没有读到新旧混合的地图。
        working = self.svc.flood_working(3)["flooded_cells"]
        self.assertNotIn(tuple(B), working)

    def test_different_water_levels_are_independent_flood_events(self):
        # 第一次涨水（水位 3）：门外侧 A、B 被淹，门内 C 干燥。
        c1 = self.svc.submit_claim(self.pid, [A, B])
        self.settle_all(c1)
        # 第二次涨水（水位 10）：水漫过高程 9 的围墙，C 也连通海水，关注格三格全淹；
        # 同一格 A 在新涨水里是新的去重键 (保单, 10, A)，可以再次计费。
        c2 = self.svc.submit_claim(self.pid, [A, B, C], water_level=10)
        self.assertEqual(self.cell_state(c2, A), CELL_INFLIGHT)
        self.settle_all(c2)
        ledger = self.svc.policy_ledger(self.pid)
        # A、B 在两次涨水里各实付一笔，C 只在第二次涨水实付。
        self.assertEqual(ledger["paid_total"], 100 + 101 + 100 + 101 + 102)
        a_entries = [e for e in ledger["entries"] if e["cell"] == tuple(A)]
        self.assertEqual({e["water_level"] for e in a_entries}, {3, 10})


class ParallelAndQueueTest(ClaimTestBase):
    def test_disjoint_claims_pay_in_parallel_while_waiting(self):
        # 同一保单：旧申请 A 在途；无交集的新申请 B 立即并行出款。
        old = self.svc.submit_claim(self.pid, [A])
        new = self.svc.submit_claim(self.pid, [B])
        self.assertEqual(self.cell_state(old, A), CELL_INFLIGHT)
        self.assertEqual(self.cell_state(new, B), CELL_INFLIGHT)
        # 分片操作号彼此独立、全局单调可比对。
        ops = [c["op_id"] for c in old["cells"] + new["cells"]]
        self.assertEqual(len(set(ops)), 2)
        self.assertEqual(ops, sorted(ops, key=lambda o: int(o.split("-")[1])))

    def test_overlapping_claim_pays_non_intersecting_part_first(self):
        """题设示例：旧申请关注 A、B，出款不明；新申请关注 B、C，地图证实三格均淹。

        开门冻结 V2 让 C 也确实被淹；同一保单内去重键 (POL, 3, B) 互斥：
        C（非相交部分）先付；B 排队等旧申请确定。
        """
        self.open_gate_freeze_v2()
        # 再建一份绑定 V2 的保单，关注 A、B、C，两次申请都落在它上面。
        pol = self.svc.create_policy(
            [A, B, C], version=2, water_level=3,
            amounts={"0,1": 100, "1,1": 101, "2,1": 102},
        )
        pid = pol["policy_id"]
        old = self.svc.submit_claim(pid, [A, B])  # 旧申请 A、B
        new = self.svc.submit_claim(pid, [B, C])  # 新申请 B、C
        self.assertEqual(self.cell_state(new, C), CELL_INFLIGHT)  # C 先付
        self.assertEqual(self.cell_state(new, B), "waiting")      # B 等待

        # 旧款成功：B 只在旧申请计费一次，新申请的 B 标记为已在别处实付。
        self.settle_all(old)
        new = self.svc.get_claim(new["claim_id"])
        self.assertEqual(self.cell_state(new, B), CELL_PAID_ELSEWHERE)
        self.svc.settle_operation(self.op_of(new, C), "success")
        self.assertEqual(self.svc.get_claim(new["claim_id"])["status"], CLAIM_PAID)

        # 台账里去重键 (保单, 3, B) 只有一条实付记录，且归属旧申请。
        ledger = self.svc.policy_ledger(pid)
        b_entries = [e for e in ledger["entries"] if e["cell"] == tuple(B)]
        self.assertEqual(len(b_entries), 1)
        self.assertEqual(b_entries[0]["claim_id"], old["claim_id"])
        self.assertEqual(ledger["paid_total"], 100 + 101 + 102)  # A + B（旧）+ C（新）

    def test_after_old_claim_rejected_waiting_claim_gets_invoiced(self):
        self.open_gate_freeze_v2()
        pol = self.svc.create_policy(
            [A, B, C], version=2, water_level=3,
            amounts={"0,1": 100, "1,1": 101, "2,1": 102},
        )
        pid = pol["policy_id"]
        old = self.svc.submit_claim(pid, [A, B])
        new = self.svc.submit_claim(pid, [B, C])
        # 旧申请被台端明确拒绝（未执行）-> 新申请的 B 获得计费权并可发票。
        self.settle_all(old, status="failed", detail="余额不足")
        new = self.svc.get_claim(new["claim_id"])
        self.assertEqual(self.cell_state(new, B), CELL_INFLIGHT)
        self.assertEqual(self.cell_state(new, C), CELL_INFLIGHT)
        self.settle_all(new)
        new = self.svc.get_claim(new["claim_id"])
        self.assertTrue(all(c["state"] == CELL_PAID for c in new["cells"]))
        # 旧申请全部拒绝，状态为 rejected。
        self.assertEqual(self.svc.get_claim(old["claim_id"])["status"], CLAIM_REJECTED)

    def test_fifo_when_three_claims_queue_on_same_cell(self):
        c1 = self.svc.submit_claim(self.pid, [A])
        c2 = self.svc.submit_claim(self.pid, [A])
        c3 = self.svc.submit_claim(self.pid, [A])
        self.assertEqual(self.cell_state(c2, A), "waiting")
        self.assertEqual(self.cell_state(c3, A), "waiting")

        self.svc.settle_operation(self.op_of(c1, A), "failed")
        c2 = self.svc.get_claim(c2["claim_id"])
        c3 = self.svc.get_claim(c3["claim_id"])
        self.assertEqual(self.cell_state(c2, A), CELL_INFLIGHT)
        self.assertEqual(self.cell_state(c3, A), "waiting")  # FIFO，c3 继续等

        self.svc.settle_operation(self.op_of(c2, A), "failed")
        c3 = self.svc.get_claim(c3["claim_id"])
        self.assertEqual(self.cell_state(c3, A), CELL_INFLIGHT)
        self.svc.settle_operation(self.op_of(c3, A), "success")
        self.assertEqual(self.svc.policy_ledger(self.pid)["paid_total"], 100)


class WithdrawCorrectTest(ClaimTestBase):
    def test_withdraw_unpaid_claim_releases_lease_and_promotes_waiter(self):
        # 场景一：旧申请持有 B 且在途，新申请的 B 排队；旧申请的 B 被台端拒绝后，
        # 撤回该（已失败、未支付）格，排队者立即接续并出款。
        old = self.svc.submit_claim(self.pid, [A, B])
        new = self.svc.submit_claim(self.pid, [B])
        self.svc.settle_operation(self.op_of(old, B), "failed", detail="余额不足")
        # 失败瞬间 FIFO 已把新申请的 B 提升并派发。
        new = self.svc.get_claim(new["claim_id"])
        self.assertEqual(self.cell_state(new, B), CELL_INFLIGHT)
        # 旧申请撤回那个未支付的失败格。
        self.svc.withdraw_claim(old["claim_id"], cells=[B])
        old = self.svc.get_claim(old["claim_id"])
        self.assertEqual(self.cell_state(old, B), CELL_CANCELLED)

        # 场景二：在途的 A 不允许撤回；等台端明确失败后才能整单撤回。
        with self.assertRaises(StateError):
            self.svc.withdraw_claim(old["claim_id"])
        self.svc.settle_operation(self.op_of(old, A), "failed")
        self.svc.withdraw_claim(old["claim_id"])
        self.assertEqual(self.svc.get_claim(old["claim_id"])["status"], CLAIM_WITHDRAWN)

    def test_withdraw_waiting_cell_does_not_touch_holders_lease(self):
        # 旧申请持有 B 在途；新申请的 B 处于等待。新申请主动撤回自己的排队格，
        # 旧申请的在途付款与租约完全不受影响。
        old = self.svc.submit_claim(self.pid, [A, B])
        new = self.svc.submit_claim(self.pid, [B])
        self.assertEqual(self.cell_state(new, B), "waiting")
        self.svc.withdraw_claim(new["claim_id"])
        self.assertEqual(self.cell_state(self.svc.get_claim(new["claim_id"]), B), CELL_CANCELLED)
        old = self.svc.get_claim(old["claim_id"])
        self.assertEqual(self.cell_state(old, B), CELL_INFLIGHT)  # 持有者毫发无损
        self.svc.settle_operation(self.op_of(old, B), "success")
        self.assertEqual(self.svc.policy_ledger(self.pid)["paid_total"], 101)

    def test_paid_amount_immutable_and_visible(self):
        claim = self.svc.submit_claim(self.pid, [A, B])
        self.svc.settle_operation(self.op_of(claim, A), "success")
        with self.assertRaises(StateError):
            self.svc.withdraw_claim(claim["claim_id"], cells=[A])
        view = self.svc.get_claim(claim["claim_id"])
        self.assertEqual(view["paid_amount"], 100)  # 已发金额原样可查，B 仍在途

    def test_correct_claim_revalidates_and_keeps_locked_cells(self):
        claim = self.svc.submit_claim(self.pid, [A, B])
        self.svc.settle_operation(self.op_of(claim, A), "success")  # A 已实付
        # 去掉在途的 B 不允许（在途/已付格必须保留）。
        with self.assertRaises(StateError):
            self.svc.correct_claim(claim["claim_id"], [A])
        # 合法更正：凭据集合不变（A、B 都确实被淹），走同集合重提的幂等路径。
        corrected = self.svc.correct_claim(claim["claim_id"], [A, B])
        states = {tuple(c["cell"]): c["state"] for c in corrected["cells"]}
        self.assertEqual(states[tuple(A)], CELL_PAID)
        self.assertEqual(states[tuple(B)], CELL_INFLIGHT)

        # B 被台端拒绝并撤回后释放租约，新申请可以立刻取得 B 的计费权。
        self.svc.settle_operation(self.op_of(corrected, B), "failed")
        self.svc.withdraw_claim(claim["claim_id"], cells=[B])
        follower = self.svc.submit_claim(self.pid, [B])
        self.assertEqual(self.cell_state(follower, B), CELL_INFLIGHT)


if __name__ == "__main__":
    unittest.main()

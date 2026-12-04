"""重启恢复与对账测试：地图端、出款台端都可重启，且绝不重复出款。"""

import tempfile
import unittest

from flood_sandbox import FloodService, PayoutPlatform
from flood_sandbox.service import CELL_INFLIGHT, CELL_PAID, CELL_PAYABLE
from flood_sandbox.errors import PlatformError


class RestartTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.svc_db = f"{self.tmp.name}/service.db"
        self.plat_db = f"{self.tmp.name}/platform.db"

    def tearDown(self):
        self.tmp.cleanup()

    def _start(self, auto=True):
        platform = PayoutPlatform(self.plat_db, auto_settle=auto)
        service = FloodService(self.svc_db, platform)
        return platform, service

    def test_state_survives_full_restart(self):
        platform, svc = self._start(auto=True)
        svc.init_map(3, 1, {(x, 0): 0 for x in range(3)})
        svc.freeze_version()
        policy = svc.create_policy([[0, 0], [1, 0]], 1, 2)
        claim = svc.submit_claim(policy["policy_id"], [[0, 0], [1, 0]])
        self.assertEqual(claim["paid_amount"], 200)
        svc.close()
        platform.close()

        # 两个进程（这里用两个实例模拟）各自从 SQLite 恢复。
        platform2, svc2 = self._start(auto=True)
        claim2 = svc2.get_claim(claim["claim_id"])
        self.assertTrue(all(c["state"] == CELL_PAID for c in claim2["cells"]))
        self.assertEqual(svc2.policy_ledger(policy["policy_id"])["paid_total"], 200)
        svc2.close()
        platform2.close()

    def test_lost_response_reconciled_without_double_payment(self):
        platform, svc = self._start(auto=True)
        svc.init_map(2, 1, {(0, 0): 0, (1, 0): 0})
        svc.freeze_version()
        policy = svc.create_policy([[0, 0], [1, 0]], 1, 2)

        # 提交瞬间“响应丢失”：台端已记 inflight，服务端也已持久化操作号。
        platform.set_fault("lost")
        claim = svc.submit_claim(policy["policy_id"], [[0, 0], [1, 0]])
        self.assertTrue(all(c["state"] == CELL_INFLIGHT for c in claim["cells"]))
        op_ids = [c["op_id"] for c in claim["cells"]]

        # 模拟服务端重启：构造新服务实例时自动对账；台端仍在 inflight，状态保持。
        svc.close()
        platform2 = PayoutPlatform(self.plat_db, auto_settle=False)
        svc2 = FloodService(self.svc_db, platform2)
        claim = svc2.get_claim(claim["claim_id"])
        self.assertTrue(all(c["state"] == CELL_INFLIGHT for c in claim["cells"]))

        # 台端后来明确裁决成功；再次对账后服务端落账，且台端每笔只有一条记录。
        for op_id in op_ids:
            platform2.settle(op_id, "success", detail="重启后手动确认")
        svc2.reconcile()
        claim = svc2.get_claim(claim["claim_id"])
        self.assertTrue(all(c["state"] == CELL_PAID for c in claim["cells"]))
        self.assertEqual(svc2.policy_ledger(policy["policy_id"])["paid_total"], 200)

        # 用同一操作号再提交必须幂等，不会产生第二笔钱。
        for op_id in op_ids:
            again = platform2.submit(op_id, 100)
            self.assertEqual(again["op_id"], op_id)
            self.assertEqual(again["status"], "success")
        self.assertEqual(len(platform2.list_inflight()), 0)
        svc2.close()
        platform2.close()

    def test_platform_down_then_recovery_dispatches_pending(self):
        platform, svc = self._start(auto=True)
        svc.init_map(2, 1, {(0, 0): 0, (1, 0): 0})
        svc.freeze_version()
        policy = svc.create_policy([[0, 0], [1, 0]], 1, 2)

        # 台端宕机：理赔照常受理并持久化；操作号已先落库（inflight），
        # 台端没有任何记录，恢复后凭操作号对账即可，绝不会重复出款。
        platform.set_fault("down")
        claim = svc.submit_claim(policy["policy_id"], [[0, 0], [1, 0]])
        self.assertTrue(all(c["state"] == CELL_INFLIGHT for c in claim["cells"]))
        self.assertEqual(platform.list_inflight(), [])  # 台端确实没收到

        # 服务端先重启、台端仍宕机：对账报告 platform_down，数据不丢不重。
        svc.close()
        platform.close()
        platform2 = PayoutPlatform(self.plat_db, auto_settle=True)
        platform2.set_fault("down")
        svc2 = FloodService(self.svc_db, platform2)
        report = svc2.reconcile()
        self.assertIsNotNone(report["platform_down"])

        # 台端恢复：一次对账把全部在途操作号补送台端并自动出款成功。
        platform2.set_fault(None)
        report = svc2.reconcile()
        self.assertEqual(report["inflight_checked"], 2)
        claim = svc2.get_claim(claim["claim_id"])
        self.assertTrue(all(c["state"] == CELL_PAID for c in claim["cells"]))
        self.assertEqual(svc2.policy_ledger(policy["policy_id"])["paid_total"], 200)
        svc2.close()
        platform2.close()

    def test_platform_restart_keeps_terminal_decisions(self):
        platform, svc = self._start(auto=False)
        svc.init_map(1, 1, {(0, 0): 0})
        svc.freeze_version()
        policy = svc.create_policy([[0, 0]], 1, 2)
        claim = svc.submit_claim(policy["policy_id"], [[0, 0]])
        op_id = claim["cells"][0]["op_id"]
        platform.settle(op_id, "failed", detail="演练拒绝")
        svc.close()
        platform.close()

        # 台端重启后终态不变，服务端重启对账时把失败结果同步并释放租约。
        platform2, svc2 = self._start(auto=False)
        self.assertEqual(platform2.get(op_id)["status"], "failed")
        claim2 = svc2.get_claim(claim["claim_id"])
        self.assertEqual(claim2["cells"][0]["state"], "failed")

        # 租约已释放：新申请可以就同一去重格重新发起付款。
        follower = svc2.submit_claim(policy["policy_id"], [[0, 0]])
        self.assertEqual(follower["cells"][0]["state"], CELL_INFLIGHT)
        svc2.close()
        platform2.close()


if __name__ == "__main__":
    unittest.main()

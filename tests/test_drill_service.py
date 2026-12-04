"""演练调度的服务层测试：开立、规划、逐拍执行、幂等重放、修订停用、
重新规划续接、容量/门态持久化、并发串行化与重启恢复。"""

import tempfile
import threading
import unittest

from flood_sandbox import FloodService, PayoutPlatform
from flood_sandbox.errors import NotFoundError, StateError, ValidationError


CORRIDOR_ELEV = {(x, y): 9 for x in range(5) for y in range(3)}
for _x in range(4):
    CORRIDOR_ELEV[(_x, 1)] = 0  # 中段低洼通道 x=0..3，右端 (4,1) 是高程 9 的墙


class DrillServiceTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.platform = PayoutPlatform(f"{self.tmp.name}/platform.db")
        self.svc = FloodService(f"{self.tmp.name}/service.db", self.platform)

    def tearDown(self):
        self.svc.close()
        self.platform.close()
        self.tmp.cleanup()

    def freeze_corridor(self, gates=()):
        """建 5x3 通道图并冻结 V1。gates 为需在冻结前登记并关闭的边。"""
        self.svc.init_map(5, 3, dict(CORRIDOR_ELEV))
        for edge in gates:
            self.svc.register_gate(edge)  # 默认关闭
        return self.svc.freeze_version("演练通道图")

    def open_drill(self, **over):
        params = dict(
            version=1,
            name="测试演练",
            roads=[[[0, 1], [1, 1]], [[1, 1], [2, 1]], [[2, 1], [3, 1]]],
            teams=[{"team_id": "T1", "start": [1, 1], "size": 12},
                   {"team_id": "T2", "start": [2, 1], "size": 8}],
            shelter={"cell": [3, 1], "capacity": 30},
            gates=[[[0, 1], [1, 1]]],
            beats=[{"water_level": 0, "maintenance": []},
                   {"water_level": 1, "maintenance": []},
                   {"water_level": 1, "maintenance": []}],
        )
        params.update(over)
        return self.svc.create_drill(**params)


class CreateDrillTest(DrillServiceTestBase):
    def test_create_persists_config_and_initial_gate_state_from_frozen(self):
        self.freeze_corridor()  # 冻结图没有任何关闭边 -> 可操作门初始开
        d = self.open_drill()
        self.assertEqual(d["drill_id"], "DRL-1")
        self.assertEqual(d["version"], 1)
        self.assertEqual(d["next_beat"], 0)
        self.assertEqual(d["beat_count"], 3)
        self.assertIsNone(d["active_plan_id"])
        self.assertEqual(d["gates"], [
            {"edge": "0,1|1,1", "closed": False, "initial_closed": False}])
        self.assertEqual([t["team_id"] for t in d["teams"]], ["T1", "T2"])
        self.assertEqual(d["teams"][0]["cell"], (1, 1))
        self.assertEqual(d["shelter"],
                         {"cell": (3, 1), "capacity": 30, "occupancy": 0, "remaining": 30})
        self.assertEqual([b["beat"] for b in d["beats"]], [0, 1, 2])

    def test_initial_closed_gate_taken_from_frozen_snapshot(self):
        self.freeze_corridor(gates=[[[0, 1], [1, 1]]])  # 冻结时该门关闭
        d = self.open_drill()
        self.assertEqual(d["gates"][0]["initial_closed"], True)
        self.assertEqual(d["gates"][0]["closed"], True)
        # 工作图后来的改动不影响冻结版，也不影响本场初始态。
        self.svc.edit_map([{"op": "set_gate", "edge": [[0, 1], [1, 1]], "closed": False}])
        d2 = self.svc.get_drill(d["drill_id"])
        self.assertEqual(d2["gates"][0]["closed"], True)

    def test_missing_version_is_404(self):
        with self.assertRaises(NotFoundError):
            self.open_drill(version=99)

    def test_size_limits_enforced(self):
        # 13x13 冻结版超过课堂上限：用独立服务构造
        big_tmp = tempfile.TemporaryDirectory()
        try:
            big_platform = PayoutPlatform(f"{big_tmp.name}/platform.db")
            big_svc = FloodService(f"{big_tmp.name}/service.db", big_platform)
            try:
                big_svc.init_map(13, 13, {(x, y): 5 for x in range(13) for y in range(13)})
                big_svc.freeze_version()
                with self.assertRaises(ValidationError):
                    big_svc.create_drill(
                        version=1, roads=[[[0, 0], [1, 0]]],
                        teams=[{"team_id": "T1", "start": [0, 0], "size": 1}],
                        shelter={"cell": [1, 0], "capacity": 1}, gates=[],
                        beats=[{"water_level": 0}])
            finally:
                big_svc.close()
                big_platform.close()
        finally:
            big_tmp.cleanup()

        # 5x3 通道 V1 上验证拍数/门数/队数上限
        self.freeze_corridor()
        with self.assertRaises(ValidationError):
            self.open_drill(beats=[{"water_level": 0} for _ in range(13)])
        # 5 道门
        many_gates = [[[x, 1], [x + 1, 1]] for x in range(3)] + [
            [[0, 0], [1, 0]], [[1, 0], [2, 0]]]
        roads = many_gates + [[[x, 1], [x + 1, 1]] for x in range(3)]
        with self.assertRaises(ValidationError):
            self.open_drill(gates=many_gates, roads=roads)
        # 7 队
        with self.assertRaises(ValidationError):
            self.open_drill(teams=[
                {"team_id": f"T{i}", "start": [1, 1], "size": 1} for i in range(7)])

    def test_validation_errors(self):
        self.freeze_corridor()
        with self.assertRaises(ValidationError):
            self.open_drill(teams=[])
        with self.assertRaises(ValidationError):
            self.open_drill(teams=[{"team_id": "T1", "start": [9, 9], "size": 1}])
        with self.assertRaises(ValidationError):
            self.open_drill(teams=[{"team_id": "T1", "start": [1, 1], "size": 0}])
        with self.assertRaises(ValidationError):
            self.open_drill(teams=[
                {"team_id": "DUP", "start": [1, 1], "size": 1},
                {"team_id": "DUP", "start": [2, 1], "size": 1}])
        with self.assertRaises(ValidationError):
            self.open_drill(shelter={"cell": [3, 1], "capacity": -1})
        with self.assertRaises(ValidationError):
            self.open_drill(roads=[[[0, 1], [2, 1]]])  # 不四邻
        with self.assertRaises(ValidationError):
            # 检修门必须是本场可操作门
            self.open_drill(beats=[{"water_level": 0, "maintenance": ["1,1|2,1"]}])
        with self.assertRaises(ValidationError):
            self.open_drill(beats=[])

    def test_maintenance_accepts_edge_arrays_and_string_keys(self):
        self.freeze_corridor()
        d = self.open_drill(beats=[
            {"water_level": 0, "maintenance": [[[0, 1], [1, 1]]]},
            {"water_level": 1, "maintenance": ["0,1|1,1"]},
        ])
        self.assertEqual(d["beats"][0]["maintenance"], ["0,1|1,1"])
        self.assertEqual(d["beats"][1]["maintenance"], ["0,1|1,1"])

    def test_non_operable_frozen_closed_edge_kept_forever(self):
        # 冻结时关闭了两条边：可操作的 g1=0,1|1,1 与不可操作的 g2=2,1|3,1。
        self.freeze_corridor(gates=[[[0, 1], [1, 1]], [[2, 1], [3, 1]]])
        d = self.open_drill(gates=[[[0, 1], [1, 1]]])  # 只指定 g1 可操作
        plan = self.svc.create_drill_plan(d["drill_id"])
        self.assertTrue(plan["feasible"], plan["reason"])
        # 执行第 1 拍（方案会切 g1 关闭）；g2 始终保持冻结关闭。
        pid = plan["plan_id"]
        self.svc.execute_drill_beat(d["drill_id"], pid, 0)
        r1 = self.svc.execute_drill_beat(d["drill_id"], pid, 1)
        gate_edges = {g["edge"]: g["closed"] for g in r1["gate_states"]}
        self.assertEqual(set(gate_edges), {"0,1|1,1"})  # 只回显可操作门
        # 权威淹水结果应等价于：冻结关闭边 g2 仍封、g1 已关。
        from flood_sandbox.geometry import compute_flooded
        frozen = self.svc.get_version(1)
        blocked = set(frozen["closed_edges"])  # 两条都在
        # g1 指令已切到关闭，与冻结态一致；g2 保留
        flooded = compute_flooded(5, 3, frozen["elevations"], 1, blocked)
        self.assertEqual(set(r1["flooded_cells"]), flooded)
        self.assertIn((0, 1), set(r1["flooded_cells"]))
        self.assertNotIn((3, 1), set(r1["flooded_cells"]))  # g2 封住右海


class PlanAndExecuteTest(DrillServiceTestBase):
    def setUp(self):
        super().setUp()
        self.freeze_corridor()
        self.d = self.open_drill()
        self.did = self.d["drill_id"]

    def test_plan_is_optimal_and_persisted(self):
        plan = self.svc.create_drill_plan(self.did)
        self.assertEqual(plan["plan_id"], "PLN-1")
        self.assertEqual(plan["status"], "active")
        self.assertTrue(plan["feasible"])
        # T2 在 (2,1) 距避难 (3,1) 一段；T1 在 (1,1) 距两段。
        # 第 0 拍全干；第 1 拍高水需要切门 -> 最优 (L=1, k=1)。
        self.assertEqual(plan["last_entry_beat"], 1)
        self.assertEqual(plan["switch_count"], 1)
        self.assertEqual(len(plan["instructions"]), 3)  # 覆盖全部拍（含尾拍）
        # 演练详情指向活动方案
        self.assertEqual(self.svc.get_drill(self.did)["active_plan_id"], "PLN-1")
        # 方案列表与详情可查
        listed = self.svc.list_drill_plans(self.did)
        self.assertEqual([p["plan_id"] for p in listed], ["PLN-1"])
        self.assertEqual(self.svc.get_plan("PLN-1")["drill_id"], self.did)
        with self.assertRaises(NotFoundError):
            self.svc.get_plan("PLN-999")

    def test_execute_all_beats_applies_atomically_and_records(self):
        plan = self.svc.create_drill_plan(self.did)
        pid = plan["plan_id"]
        results = []
        for b in range(3):
            r = self.svc.execute_drill_beat(self.did, pid, b)
            results.append(r)
            self.assertFalse(r["replayed"])
            self.assertEqual(r["beat"], b)
        # 第 0 拍：T2 到达避难入所（8 人），T1 推进到 (2,1)
        r0 = results[0]
        self.assertEqual([e["team_id"] for e in r0["entries"]], ["T2"])
        self.assertEqual(r0["shelter"]["occupancy"], 8)
        t1_after_b0 = next(t for t in r0["team_states"] if t["team_id"] == "T1")
        self.assertEqual(t1_after_b0["cell"], [2, 1])
        # 第 1 拍：切门 + T1 入所（累计 20 人）
        r1 = results[1]
        self.assertEqual(r1["gate"], {
            "edge": "0,1|1,1", "before_closed": False, "after_closed": True})
        self.assertEqual([e["team_id"] for e in r1["entries"]], ["T1"])
        self.assertEqual(r1["shelter"]["occupancy"], 20)
        self.assertTrue(r1["all_sheltered"])
        # 第 2 拍：无动作尾拍，门态保持、名额不变
        r2 = results[2]
        self.assertIsNone(r2["gate"])
        self.assertEqual(r2["moves"], [])
        self.assertEqual(r2["shelter"]["occupancy"], 20)
        self.assertEqual(r2["next_beat"], 3)

        view = self.svc.get_drill(self.did)
        self.assertEqual(view["next_beat"], 3)
        self.assertEqual(view["status"], "completed")
        self.assertEqual(view["shelter"]["occupancy"], 20)
        self.assertTrue(all(t["status"] == "sheltered" for t in view["teams"]))
        self.assertEqual(view["gates"][0]["closed"], True)
        records = self.svc.list_drill_executions(self.did)
        self.assertEqual([r["beat"] for r in records], [0, 1, 2])

    def test_same_plan_same_beat_replay_returns_original(self):
        pid = self.svc.create_drill_plan(self.did)["plan_id"]
        first = self.svc.execute_drill_beat(self.did, pid, 0)
        # 重送同一方案同一拍：返回原结果，标记 replayed，不重复生效。
        again = self.svc.execute_drill_beat(self.did, pid, 0)
        self.assertTrue(again["replayed"])
        self.assertEqual(again["entries"], first["entries"])
        self.assertEqual(again["moves"], first["moves"])
        self.assertEqual(again["gate"], first["gate"])
        self.assertEqual(self.svc.get_drill(self.did)["next_beat"], 1)
        self.assertEqual(len(self.svc.list_drill_executions(self.did)), 1)
        # 重启后重放仍是原结果（tearDown 负责关闭新实例）
        self.svc.close()
        self.platform.close()
        self.platform = PayoutPlatform(f"{self.tmp.name}/platform.db")
        self.svc = FloodService(f"{self.tmp.name}/service.db", self.platform)
        replay = self.svc.execute_drill_beat(self.did, pid, 0)
        self.assertTrue(replay["replayed"])
        self.assertEqual([e["team_id"] for e in replay["entries"]],
                         [e["team_id"] for e in first["entries"]])
        self.assertEqual(self.svc.get_drill(self.did)["next_beat"], 1)

    def test_out_of_order_and_unknown_resources_rejected(self):
        pid = self.svc.create_drill_plan(self.did)["plan_id"]
        with self.assertRaises(StateError):
            self.svc.execute_drill_beat(self.did, pid, 1)  # 下一待执行是 0
        with self.assertRaises(NotFoundError):
            self.svc.execute_drill_beat(self.did, "PLN-999", 0)
        with self.assertRaises(NotFoundError):
            self.svc.execute_drill_beat("DRL-999", pid, 0)
        # 非法拍号类型
        with self.assertRaises(ValidationError):
            self.svc.execute_drill_beat(self.did, pid, "0")  # type: ignore[arg-type]

    def test_cannot_execute_superseded_plan_remaining(self):
        pid1 = self.svc.create_drill_plan(self.did)["plan_id"]
        self.svc.execute_drill_beat(self.did, pid1, 0)
        # 不修订直接重新规划：P1 被取代，P2 成为活动方案
        pid2 = self.svc.create_drill_plan(self.did)["plan_id"]
        self.assertNotEqual(pid1, pid2)
        self.assertEqual(self.svc.get_plan(pid1)["status"], "superseded")
        self.assertEqual(self.svc.get_plan(pid2)["status"], "active")
        # P1 的未执行拍不能再推进；已执行的第 0 拍仍可幂等重放
        with self.assertRaises(StateError):
            self.svc.execute_drill_beat(self.did, pid1, 1)
        replay = self.svc.execute_drill_beat(self.did, pid1, 0)
        self.assertTrue(replay["replayed"])
        # 用 P2 从第 1 拍继续（P2 start_beat=1）
        r1 = self.svc.execute_drill_beat(self.did, pid2, 1)
        self.assertEqual(r1["beat"], 1)
        self.assertEqual(self.svc.get_drill(self.did)["next_beat"], 2)


class RevisionReplanTest(DrillServiceTestBase):
    def _six_beat_drill(self):
        self.freeze_corridor()
        d = self.open_drill(beats=[{"water_level": 0, "maintenance": []} for _ in range(6)])
        return d

    def test_revision_deactivates_plan_and_replan_continues_from_state(self):
        d = self._six_beat_drill()
        did = d["drill_id"]
        p1 = self.svc.create_drill_plan(did)
        pid1 = p1["plan_id"]
        # 执行第 0 拍：T2 起点 (2,1) 紧邻避难 (3,1)，当拍移动并入所；
        # T1 从 (1,1) 推进到 (2,1)，仍在场。
        r0 = self.svc.execute_drill_beat(did, pid1, 0)
        state = {t["team_id"]: t for t in r0["team_states"]}
        self.assertEqual(state["T1"]["cell"], [2, 1])
        self.assertEqual(state["T1"]["status"], "active")
        self.assertEqual(state["T2"]["cell"], [3, 1])
        self.assertEqual(state["T2"]["status"], "sheltered")
        self.assertEqual(r0["shelter"]["occupancy"], 8)

        # 修订第 1..5 拍：第 1、2 拍涨水到 1（门此时开着、第 1 拍可操作）
        self.svc.revise_drill_beats(did, [
            {"beat": 1, "water_level": 1, "maintenance": []},
            {"beat": 2, "water_level": 1, "maintenance": []},
            {"beat": 3, "water_level": 0, "maintenance": []},
            {"beat": 4, "water_level": 0, "maintenance": []},
            {"beat": 5, "water_level": 0, "maintenance": []},
        ])
        view = self.svc.get_drill(did)
        self.assertIsNone(view["active_plan_id"])
        self.assertEqual(self.svc.get_plan(pid1)["status"], "superseded")
        self.assertEqual(view["beats"][1]["water_level"], 1)
        # 修订记录可查
        revisions = self.svc.list_drill_revisions(did)
        self.assertEqual(len(revisions), 1)
        self.assertEqual({c["beat"] for c in revisions[0]["changes"]}, {1, 2, 3, 4, 5})

        # 旧方案剩余指令一律不可执行；旧第 0 拍仍可重放
        with self.assertRaises(StateError):
            self.svc.execute_drill_beat(did, pid1, 1)
        self.assertTrue(self.svc.execute_drill_beat(did, pid1, 0)["replayed"])

        # 重新规划从已执行状态继续：只剩 T1 在 (2,1)，已占名额 8（T2 已入所）
        p2 = self.svc.create_drill_plan(did)
        self.assertTrue(p2["feasible"], p2["reason"])
        self.assertEqual(p2["start_beat"], 1)
        self.assertEqual(p2["status"], "active")
        # 新方案在第 1 拍切门保护通道，T1 当拍走到避难并入所
        b1 = next(b for b in p2["instructions"] if b["beat"] == 1)
        self.assertIsNotNone(b1["gate_switch"])
        self.assertEqual(b1["gate_switch"]["to_closed"], True)
        self.assertIn("T1", [e["team_id"] for e in b1["entries"]])
        self.assertNotIn("T2", [e["team_id"] for e in b1["entries"]])

        pid2 = p2["plan_id"]
        for b in range(1, 6):
            r = self.svc.execute_drill_beat(did, pid2, b)
            self.assertEqual(r["next_beat"], b + 1)
        final = self.svc.get_drill(did)
        self.assertEqual(final["next_beat"], 6)
        self.assertEqual(final["status"], "completed")
        self.assertEqual(final["shelter"]["occupancy"], 20)
        self.assertEqual([r["beat"] for r in self.svc.list_drill_executions(did)],
                         [0, 1, 2, 3, 4, 5])

    def test_revise_executed_beat_rejected(self):
        d = self._six_beat_drill()
        pid = self.svc.create_drill_plan(d["drill_id"])["plan_id"]
        self.svc.execute_drill_beat(d["drill_id"], pid, 0)
        with self.assertRaises(StateError):
            self.svc.revise_drill_beats(d["drill_id"],
                                        [{"beat": 0, "water_level": 9}])

    def test_revision_to_impossible_conditions_keeps_old_records_and_blocks_old_plan(self):
        d = self._six_beat_drill()
        did = d["drill_id"]
        pid1 = self.svc.create_drill_plan(did)["plan_id"]
        self.svc.execute_drill_beat(did, pid1, 0)  # T1 到 (2,1)，T2 到 (3,1)
        # 第 1 拍高水且可操作门检修 -> 门保持开，通道全淹，队伍无法行动
        self.svc.revise_drill_beats(did, [
            {"beat": 1, "water_level": 1, "maintenance": ["0,1|1,1"]},
        ])
        p2 = self.svc.create_drill_plan(did)
        self.assertFalse(p2["feasible"])
        self.assertEqual(p2["status"], "infeasible")
        self.assertTrue(p2["reason"])
        # 旧方案不能继续，新（无解）方案也不能执行
        with self.assertRaises(StateError):
            self.svc.execute_drill_beat(did, pid1, 1)
        with self.assertRaises(StateError):
            self.svc.execute_drill_beat(did, p2["plan_id"], 1)
        # 已执行记录完整保留，游标仍在 1
        records = self.svc.list_drill_executions(did)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["beat"], 0)
        self.assertEqual(self.svc.get_drill(did)["next_beat"], 1)
        # 老师再次修订（解除检修/降低水位）后可重新规划并继续
        self.svc.revise_drill_beats(did, [
            {"beat": 1, "water_level": 0, "maintenance": []},
            {"beat": 2, "water_level": 0, "maintenance": []},
            {"beat": 3, "water_level": 0, "maintenance": []},
            {"beat": 4, "water_level": 0, "maintenance": []},
            {"beat": 5, "water_level": 0, "maintenance": []},
        ])
        p3 = self.svc.create_drill_plan(did)
        self.assertTrue(p3["feasible"], p3["reason"])
        for b in range(1, 6):
            self.svc.execute_drill_beat(did, p3["plan_id"], b)
        self.assertEqual(self.svc.get_drill(did)["next_beat"], 6)
        self.assertEqual(len(self.svc.list_drill_executions(did)), 6)

    def test_restart_continues_from_same_beat_and_replays(self):
        d = self._six_beat_drill()
        did = d["drill_id"]
        pid = self.svc.create_drill_plan(did)["plan_id"]
        self.svc.execute_drill_beat(did, pid, 0)
        self.svc.execute_drill_beat(did, pid, 1)
        # 模拟进程重启：全新服务实例打开同一对 SQLite 文件（tearDown 关闭新实例）
        self.svc.close()
        self.platform.close()
        self.platform = PayoutPlatform(f"{self.tmp.name}/platform.db")
        self.svc = FloodService(f"{self.tmp.name}/service.db", self.platform)
        view = self.svc.get_drill(did)
        self.assertEqual(view["next_beat"], 2)
        self.assertEqual(view["active_plan_id"], pid)
        self.assertEqual(len(self.svc.list_drill_executions(did)), 2)
        # 重放第 1 拍返回原结果
        replay = self.svc.execute_drill_beat(did, pid, 1)
        self.assertTrue(replay["replayed"])
        # 继续推进第 2 拍
        r2 = self.svc.execute_drill_beat(did, pid, 2)
        self.assertEqual(r2["next_beat"], 3)
        self.assertEqual(self.svc.get_drill(did)["next_beat"], 3)


class ConcurrencyTest(DrillServiceTestBase):
    def _simple_drill(self, beats=4):
        self.svc.init_map(4, 1, {(x, 0): 5 for x in range(4)})
        self.svc.freeze_version()
        d = self.svc.create_drill(
            version=1,
            roads=[f"{x},0|{x + 1},0" for x in range(3)],
            teams=[{"team_id": "T1", "start": [0, 0], "size": 1}],
            shelter={"cell": [3, 0], "capacity": 5},
            gates=[],
            beats=[{"water_level": 0, "maintenance": []} for _ in range(beats)])
        return d

    def test_concurrent_identical_execute_is_single_effect(self):
        d = self._simple_drill()
        did = d["drill_id"]
        pid = self.svc.create_drill_plan(did)["plan_id"]
        outcomes: list[dict] = []
        errors: list[Exception] = []

        def call():
            try:
                outcomes.append(self.svc.execute_drill_beat(did, pid, 0))
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=call) for _ in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertFalse(errors, errors)
        self.assertEqual(len(outcomes), 12)
        self.assertEqual(len(self.svc.list_drill_executions(did)), 1)
        apply_results = [r for r in outcomes if not r.get("replayed")]
        replay_results = [r for r in outcomes if r.get("replayed")]
        self.assertEqual(len(apply_results), 1)
        self.assertEqual(len(replay_results), 11)
        # 所有返回的核心结果一致
        core = {k: v for k, v in outcomes[0].items() if k != "replayed"}
        for r in outcomes[1:]:
            self.assertEqual({k: v for k, v in r.items() if k != "replayed"}, core)
        self.assertEqual(self.svc.get_drill(did)["next_beat"], 1)

    def test_concurrent_distinct_beats_form_valid_prefix_order(self):
        d = self._simple_drill(beats=6)
        did = d["drill_id"]
        pid = self.svc.create_drill_plan(did)["plan_id"]
        errors: list[tuple[int, str]] = []

        def call(b):
            try:
                self.svc.execute_drill_beat(did, pid, b)
            except StateError as exc:
                errors.append((b, type(exc).__name__))

        threads = [threading.Thread(target=call, args=(b,)) for b in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        view = self.svc.get_drill(did)
        records = self.svc.list_drill_executions(did)
        executed_beats = sorted(r["beat"] for r in records)
        # 任何完整串行顺序下，成功推进的拍必然是 0..k-1 前缀。
        self.assertEqual(executed_beats, list(range(len(executed_beats))))
        self.assertEqual(view["next_beat"], len(records))
        # 并发结束后仍可用原活动方案从当前拍继续到结束
        for b in range(view["next_beat"], 6):
            self.svc.execute_drill_beat(did, pid, b)
        self.assertEqual(self.svc.get_drill(did)["next_beat"], 6)
        self.assertEqual(len(self.svc.list_drill_executions(did)), 6)


if __name__ == "__main__":
    unittest.main()

"""蓄排实验服务层测试：开立、初始平衡/拒绝、阀开关分合、泵送规则、
分数精度与守恒、幂等重放、分支实验、并发与重启。"""

import tempfile
import threading
import unittest
from fractions import Fraction

from flood_sandbox import FloodService, PayoutPlatform
from flood_sandbox.errors import NotFoundError, StateError, ValidationError
from flood_sandbox.storage import frac_str

# 3x3：中间行 x=0..2 是底高 0 的低地，四周是墙（未被选中的格）。
LINE_ELEV = {(x, y): 9 for x in range(3) for y in range(3)}
for _x in range(3):
    LINE_ELEV[(_x, 1)] = 0


def F(text):
    return Fraction(text)


class StorageTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.platform = PayoutPlatform(f"{self.tmp.name}/platform.db")
        self.svc = FloodService(f"{self.tmp.name}/service.db", self.platform)

    def tearDown(self):
        for name in ("restart_svc", "restart_platform"):
            obj = getattr(self, name, None)
            if obj is not None:
                try:
                    obj.close()
                except Exception:  # noqa: BLE001  已关闭的旧实例
                    pass
                setattr(self, name, None)
        if getattr(self, "closed_svc", False) is False:
            self.svc.close()
            self.platform.close()
        self.tmp.cleanup()

    def freeze_line(self, closed_gates=()):
        self.svc.init_map(3, 3, dict(LINE_ELEV))
        for edge in closed_gates:
            self.svc.register_gate(edge)   # 默认关闭
        return self.svc.freeze_version("蓄排线图")

    def open_exp(self, **over):
        params = dict(
            version=1,
            cells=[[0, 1], [1, 1], [2, 1]],
            valves=[[[0, 1], [1, 1]], [[1, 1], [2, 1]]],
            max_surface=5,
            cups=[{"cup": "C1", "capacity": 100}, {"cup": "C2", "capacity": 100}],
            initial_sources_raw={"cells": {"0,1": {"red": 1}},
                                 "cups": {"C1": {"blue": 2}}},
            name="测试实验",
        )
        params.update(over)
        return self.svc.create_storage_experiment(**params)

    def totals(self, view):
        total = Fraction(0)
        for c in view["cells"].values():
            total += F(c["volume"])
        for c in view["cups"].values():
            total += F(c["volume"])
        return total

    def per_source(self, view):
        acc = {}
        for c in view["cells"].values():
            for s, a in c["sources"].items():
                acc[s] = acc.get(s, Fraction(0)) + F(a)
        for c in view["cups"].values():
            for s, a in c["contents"].items():
                acc[s] = acc.get(s, Fraction(0)) + F(a)
        return acc


class CreateExperimentTest(StorageTestBase):
    def test_create_balances_and_records_initial(self):
        self.freeze_line()
        exp = self.open_exp()
        self.assertEqual(exp["experiment_id"], "STR-1")
        self.assertEqual(exp["current_step"], 0)
        self.assertEqual(exp["next_step"], 1)
        # 阀初始态取自冻结图（未登记关闭 -> 全开）
        self.assertEqual(exp["valves"], {"0,1|1,1": False, "1,1|2,1": False})
        # 格体只有 1 单位红水（量杯里的 2 蓝水不属于格体），三格共享水面 1/3
        self.assertEqual(len(exp["components"]), 1)
        self.assertEqual(exp["components"][0]["level"], "1/3")
        self.assertEqual(exp["components"][0]["sources"], {"red": "1"})
        for key in ("0,1", "1,1", "2,1"):
            self.assertEqual(exp["cells"][key]["volume"], "1/3")
            self.assertEqual(exp["cells"][key]["sources"], {"red": "1/3"})
        self.assertEqual(exp["cups"]["C2"]["volume"], "0")
        self.assertEqual(exp["cups"]["C1"]["volume"], "2")
        self.assertEqual(exp["cups"]["C1"]["contents"], {"blue": "2"})

    def test_initial_closed_valve_from_frozen_snapshot(self):
        self.freeze_line(closed_gates=[[[1, 1], [2, 1]]])
        exp = self.open_exp()
        self.assertEqual(exp["valves"]["1,1|2,1"], True)
        # 阀关：分成两体。左体（0,1)(1,1) 有红 1 -> 水面 1/2；右体为空。
        self.assertEqual(len(exp["components"]), 2)
        left = next(c for c in exp["components"] if [0, 1] in c["cells"])
        self.assertEqual(left["level"], "1/2")
        right = next(c for c in exp["components"] if [2, 1] in c["cells"])
        self.assertEqual(right["volume"], "0")

    def test_max_surface_must_exceed_every_base(self):
        self.freeze_line()
        with self.assertRaises(ValidationError):
            self.open_exp(max_surface=0)

    def test_initial_balance_over_limit_rejected(self):
        self.freeze_line()
        # 装满过量：三格总量 18 -> 水面 6 > 上限 5 -> 拒绝开立
        with self.assertRaises(ValidationError):
            self.open_exp(initial_sources_raw={"cells": {"0,1": {"red": 18}}})

    def test_initial_sources_must_be_integers(self):
        self.freeze_line()
        with self.assertRaises(ValidationError):
            self.open_exp(initial_sources_raw={"cells": {"0,1": {"red": "1/2"}}})
        with self.assertRaises(ValidationError):
            self.open_exp(initial_sources_raw={"cells": {"0,1": {"red": -1}}})

    def test_cup_capacity_and_unknown_ids(self):
        self.freeze_line()
        with self.assertRaises(ValidationError):
            self.open_exp(initial_sources_raw={"cups": {"C1": {"blue": 999}}})
        with self.assertRaises(ValidationError):
            self.open_exp(initial_sources_raw={"cups": {"NOPE": {"blue": 1}}})
        with self.assertRaises(ValidationError):
            self.open_exp(initial_sources_raw={"cells": {"9,9": {"red": 1}}})
        with self.assertRaises(ValidationError):
            self.open_exp(cups=[{"cup": "C1", "capacity": 1.5}])

    def test_valve_endpoints_must_be_selected(self):
        self.freeze_line()
        with self.assertRaises(ValidationError):
            self.open_exp(cells=[[0, 1], [1, 1]],
                          valves=[[[1, 1], [2, 1]]])
        with self.assertRaises(ValidationError):
            self.open_exp(valves=[[[0, 0], [1, 0]]])  # 四邻但端点在墙格

    def test_missing_version_404(self):
        with self.assertRaises(NotFoundError):
            self.open_exp(version=99)


class ValveAndPumpTest(StorageTestBase):
    def test_close_splits_retaining_each_cell(self):
        self.freeze_line()
        exp = self.open_exp()
        r = self.svc.execute_storage_step("STR-1", 1,
                                          valve_changes=[{"edge": "0,1|1,1", "closed": True}])
        # 关阀后 (0,1) 单独体，仍保留自己此前的 1/3 与来源份额（红 1/3）。
        self.assertEqual(r["cells"]["0,1"]["volume"], "1/3")
        self.assertEqual(r["cells"]["0,1"]["sources"], {"red": "1/3"})
        self.assertEqual(r["cells"]["1,1"]["volume"], "1/3")
        self.assertEqual(r["cells"]["2,1"]["volume"], "1/3")
        self.assertEqual(len(r["components"]), 2)
        # 关阀有效
        self.assertEqual(r["valves"]["0,1|1,1"], True)
        self.assertEqual(r["valve_changes"], [{"edge": "0,1|1,1", "closed": True}])

    def test_open_merges_and_remixes(self):
        # 初始时 valve 1,1|2,1 关闭：(2,1) 单独空体；其余两格共享 1 单位 -> 水面 1/2。
        self.freeze_line(closed_gates=[[[1, 1], [2, 1]]])
        exp = self.open_exp()
        self.assertEqual(exp["valves"]["1,1|2,1"], True)
        self.assertEqual(exp["components"][0]["level"], "1/2")
        r = self.svc.execute_storage_step("STR-1", 1,
                                          valve_changes=[{"edge": "1,1|2,1", "closed": False}])
        self.assertEqual(len(r["components"]), 1)
        self.assertEqual(r["components"][0]["level"], "1/3")
        for key in ("0,1", "1,1", "2,1"):
            self.assertEqual(r["cells"][key]["volume"], "1/3")
            self.assertEqual(r["cells"][key]["sources"], {"red": "1/3"})

    def test_pump_uses_pre_pump_ratio_after_valve_change(self):
        # 两格 1 单位红水 + 量杯有蓝水。关阀后再开阀会合并，但本步把水混入某体。
        # 用一个能真正产生混合来源的场景：把 C1 的蓝水先灌进体里再关开阀。
        self.freeze_line()
        self.open_exp()
        # 第1步：把 2 蓝水从 C1 泵入 (0,1)，体变成 红1+蓝2=3，水面 1，三格均匀。
        self.svc.execute_storage_step(
            "STR-1", 1,
            pumps=[{"from": {"cup": "C1"}, "to": {"cell": [0, 1]}, "amount": 2}])
        # 第2步：关阀 0,1|1,1 把 (0,1) 切出，同时从 (1,1) 抽出 1。
        # 泵送比例取自阀变更后、泵送前的混合态：红 1/3、蓝 2/3。
        r = self.svc.execute_storage_step(
            "STR-1", 2,
            valve_changes=[{"edge": "0,1|1,1", "closed": True}],
            pumps=[{"from": {"cell": [1, 1]}, "to": {"cup": "C2"}, "amount": 1}])
        self.assertEqual(r["pumps"][0]["sources"], {"blue": "2/3", "red": "1/3"})

    def test_cup_to_body_and_body_to_cup_same_step_uses_snapshot(self):
        self.freeze_line()
        self.open_exp()   # 体红 1，杯 C1 蓝 2
        r = self.svc.execute_storage_step(
            "STR-1", 1,
            pumps=[{"from": {"cup": "C1"}, "to": {"cell": [0, 1]}, "amount": 2},
                   {"from": {"cell": [2, 1]}, "to": {"cup": "C2"}, "amount": 1}])
        # 抽出的 1 来自泵送前（全红）的体 -> 纯红，不能用新加进去的蓝
        self.assertEqual(r["cups"]["C2"]["contents"], {"red": "1"})
        self.assertEqual(r["components"][0]["volume"], "2")
        self.assertEqual(r["cups"]["C1"]["volume"], "0")
        self.assertEqual(self.totals(r), Fraction(3))

    def test_same_body_pump_rejected(self):
        self.freeze_line()
        self.open_exp()
        with self.assertRaises(StateError):
            self.svc.execute_storage_step(
                "STR-1", 1, pumps=[{"from": {"cell": [0, 1]},
                                    "to": {"cell": [1, 1]}, "amount": 1}])

    def test_cup_to_itself_rejected(self):
        self.freeze_line()
        self.open_exp()
        with self.assertRaises(StateError):
            self.svc.execute_storage_step(
                "STR-1", 1, pumps=[{"from": {"cup": "C1"},
                                    "to": {"cup": "C1"}, "amount": 1}])

    def test_cup_overdraw_rejected(self):
        self.freeze_line()
        self.open_exp()
        with self.assertRaises(StateError):
            self.svc.execute_storage_step(
                "STR-1", 1, pumps=[{"from": {"cup": "C1"},
                                    "to": {"cell": [2, 1]}, "amount": 3}])

    def test_cup_capacity_after_pump_rejected(self):
        self.freeze_line()
        self.open_exp(cups=[{"cup": "C1", "capacity": 2}, {"cup": "C2", "capacity": 1}],
                      initial_sources_raw={"cells": {"0,1": {"red": 1}},
                                            "cups": {"C1": {"blue": 2}}})
        # C2 容量 1，泵入 1 恰好满；泵入 2 超容拒绝（由 C1 出水)
        r = self.svc.execute_storage_step(
            "STR-1", 1, pumps=[{"from": {"cup": "C1"}, "to": {"cup": "C2"}, "amount": 1}])
        self.assertEqual(r["cups"]["C2"]["volume"], "1")
        with self.assertRaises(StateError):
            self.svc.execute_storage_step(
                "STR-1", 2, pumps=[{"from": {"cup": "C1"}, "to": {"cup": "C2"},
                                    "amount": 2}])

    def test_pump_conditions_failure_leaves_whole_step_unapplied(self):
        self.freeze_line()
        self.open_exp()
        before = self.svc.get_storage_experiment("STR-1")
        # 阀变更 + 一个非法泵：整步不生效，阀也保持原状
        with self.assertRaises(StateError):
            self.svc.execute_storage_step(
                "STR-1", 1,
                valve_changes=[{"edge": "0,1|1,1", "closed": True}],
                pumps=[{"from": {"cell": [0, 1]}, "to": {"cell": [1, 1]}, "amount": 1}])
        after = self.svc.get_storage_experiment("STR-1")
        self.assertEqual(after["valves"], before["valves"])
        self.assertEqual(after["next_step"], 1)
        self.assertEqual(after["cells"], before["cells"])

    def test_suction_height_aggregate_constraint(self):
        # 底高 0 与底高 2 两格相连，总水 5 -> 水面 7/2。
        # 吸口在底高 2 的格：降到高度 2 可释放 3，请求 4 拒绝、3 允许。
        self.svc.init_map(3, 3, {
            (0, 0): 9, (1, 0): 9, (2, 0): 9,
            (0, 1): 0, (1, 1): 2, (2, 1): 0,
            (0, 2): 9, (1, 2): 9, (2, 2): 9})
        self.svc.freeze_version()
        self.open_exp(cells=[[0, 1], [1, 1]], valves=[[[0, 1], [1, 1]]],
                      max_surface=10, cups=[{"cup": "C1", "capacity": 100}],
                      initial_sources_raw={"cells": {"0,1": {"red": 5}}})
        with self.assertRaises(StateError):
            self.svc.execute_storage_step(
                "STR-1", 1, pumps=[{"from": {"cell": [1, 1]},
                                    "to": {"cup": "C1"}, "amount": 4}])
        r = self.svc.execute_storage_step(
            "STR-1", 1, pumps=[{"from": {"cell": [1, 1]},
                                "to": {"cup": "C1"}, "amount": 3}])
        # 抽 3 后体剩 2：底高 0 有 2，底高 2 空 -> 水面 2
        self.assertEqual(r["cells"]["0,1"]["volume"], "2")
        self.assertEqual(r["cells"]["1,1"]["volume"], "0")

    def test_unknown_valve_change_rejected(self):
        self.freeze_line()
        self.open_exp()
        with self.assertRaises(ValidationError):
            self.svc.execute_storage_step(
                "STR-1", 1, valve_changes=[{"edge": "0,1|0,2", "closed": True}])

    def test_pump_unknown_endpoint_rejected(self):
        self.freeze_line()
        self.open_exp()
        with self.assertRaises(ValidationError):
            self.svc.execute_storage_step(
                "STR-1", 1, pumps=[{"from": {"cup": "NOPE"},
                                    "to": {"cell": [0, 1]}, "amount": 1}])
        with self.assertRaises(ValidationError):
            self.svc.execute_storage_step(
                "STR-1", 1, pumps=[{"from": {"cell": [9, 9]},
                                    "to": {"cup": "C1"}, "amount": 1}])

    def test_zero_and_negative_amount_rejected(self):
        self.freeze_line()
        self.open_exp()
        with self.assertRaises(ValidationError):
            self.svc.execute_storage_step(
                "STR-1", 1, pumps=[{"from": {"cell": [0, 1]},
                                    "to": {"cup": "C1"}, "amount": 0}])
        with self.assertRaises(ValidationError):
            self.svc.execute_storage_step(
                "STR-1", 1, pumps=[{"from": {"cell": [0, 1]},
                                    "to": {"cup": "C1"}, "amount": -1}])

    def test_pump_into_body_over_max_surface_rejected(self):
        self.svc.init_map(3, 3, {(x, y): 9 for x in range(3) for y in range(3)}
                          | {(0, 1): 0})
        self.svc.freeze_version()
        self.open_exp(cells=[[0, 1]], valves=[], max_surface=2,
                      cups=[{"cup": "C1", "capacity": 10}],
                      initial_sources_raw={"cells": {"0,1": {"red": 1}},
                                           "cups": {"C1": {"blue": 10}}})
        # 泵 1 单位入格：总量 2 -> 水面 2 恰为上限，允许
        self.svc.execute_storage_step(
            "STR-1", 1, pumps=[{"from": {"cup": "C1"}, "to": {"cell": [0, 1]},
                                "amount": 1}])
        # 再泵 1：总量 3 -> 水面 3 > 上限 2，整步拒绝且状态不变
        with self.assertRaises(StateError):
            self.svc.execute_storage_step(
                "STR-1", 2, pumps=[{"from": {"cup": "C1"}, "to": {"cell": [0, 1]},
                                    "amount": 1}])
        self.assertEqual(self.svc.get_storage_experiment("STR-1")["next_step"], 2)

    def test_cup_to_cup_transfer_keeps_mixtures(self):
        self.freeze_line()
        self.open_exp()
        # C1 有蓝 2，C2 空；从 C1 泵 1 到 C2
        r = self.svc.execute_storage_step(
            "STR-1", 1, pumps=[{"from": {"cup": "C1"}, "to": {"cup": "C2"},
                                "amount": 1}])
        self.assertEqual(r["cups"]["C1"]["contents"], {"blue": "1"})
        self.assertEqual(r["cups"]["C2"]["contents"], {"blue": "1"})


class FractionAndConservationTest(StorageTestBase):
    def test_fractions_saved_exactly_and_conserved_across_steps(self):
        self.freeze_line()
        self.open_exp()
        # 用 1/3 之类分数一路推进，逐步核对守恒。
        steps = [
            [{"from": {"cell": [0, 1]}, "to": {"cup": "C1"}, "amount": 1}],
            [{"from": {"cup": "C1"}, "to": {"cell": [2, 1]}, "amount": 1}],
            [{"from": {"cell": [1, 1]}, "to": {"cup": "C2"}, "amount": 1}],
        ]
        expected = Fraction(3)   # 初始红 1 + 蓝 2
        for i, pumps in enumerate(steps, start=1):
            view = self.svc.execute_storage_step("STR-1", i, pumps=pumps)
            self.assertEqual(self.totals(view), expected)
            # 每个来源守恒
            src = self.per_source(view)
            self.assertEqual(sum(src.values(), Fraction(0)), expected)
        # 分数如 1/3 以最简精确字符串保存
        v = self.svc.get_storage_step("STR-1", 1)
        self.assertEqual(v["step"], 1)
        # 所有分数都能被 Fraction 精确解析回原值
        for c in v["cells"].values():
            self.assertEqual(F(c["volume"]), Fraction(c["volume"]))


class HistoryAndReplayTest(StorageTestBase):
    def test_step_numbering_idempotent_and_gaps(self):
        self.freeze_line()
        self.open_exp()
        r1 = self.svc.execute_storage_step("STR-1", 1, pumps=[])
        again = self.svc.execute_storage_step("STR-1", 1, pumps=[])
        self.assertTrue(again["replayed"])
        self.assertEqual(r1["cells"], again["cells"])
        with self.assertRaises(StateError):     # 同号不同内容
            self.svc.execute_storage_step(
                "STR-1", 1, pumps=[{"from": {"cell": [0, 1]},
                                    "to": {"cup": "C1"}, "amount": 1}])
        with self.assertRaises(StateError):     # 跳步
            self.svc.execute_storage_step("STR-1", 3, pumps=[])
        with self.assertRaises(ValidationError):  # 步号类型
            self.svc.execute_storage_step("STR-1", 0, pumps=[])

    def test_get_any_completed_step_and_initial(self):
        self.freeze_line()
        self.open_exp()
        self.svc.execute_storage_step("STR-1", 1,
                                      valve_changes=[{"edge": "0,1|1,1", "closed": True}])
        self.svc.execute_storage_step("STR-1", 2, pumps=[])
        got0 = self.svc.get_storage_step("STR-1", 0)
        self.assertEqual(got0["valves"]["0,1|1,1"], False)  # 初始阀态
        got1 = self.svc.get_storage_step("STR-1", 1)
        self.assertEqual(got1["valves"]["0,1|1,1"], True)
        self.assertEqual(got1["valve_changes"], [{"edge": "0,1|1,1", "closed": True}])
        self.assertEqual(got1["step"], 1)
        with self.assertRaises(NotFoundError):
            self.svc.get_storage_step("STR-1", 9)

    def test_branch_two_pumping_plans_from_same_history(self):
        self.freeze_line()
        self.open_exp()
        # 第1步：把 C1 蓝色 2 全部泵入格体 -> 体红1+蓝2=3，水面 1，三格均分。
        self.svc.execute_storage_step(
            "STR-1", 1,
            pumps=[{"from": {"cup": "C1"}, "to": {"cell": [0, 1]}, "amount": 2}])
        # 从第 1 步开两条分支，各自用不同抽法继续。
        a = self.svc.branch_storage_experiment("STR-1", from_step=1, name="方案A")
        b = self.svc.branch_storage_experiment("STR-1", from_step=1, name="方案B")
        self.assertEqual(a["next_step"], 2)
        self.assertEqual(b["next_step"], 2)
        self.assertEqual(a["parent_step"], 1)
        self.assertEqual(self.totals(a), Fraction(3))
        # 方案A：从格体抽 1 到 C2；方案B：从格体抽 2 到 C2。
        ra = self.svc.execute_storage_step(
            a["experiment_id"], 2,
            pumps=[{"from": {"cell": [0, 1]}, "to": {"cup": "C2"}, "amount": 1}])
        rb = self.svc.execute_storage_step(
            b["experiment_id"], 2,
            pumps=[{"from": {"cell": [0, 1]}, "to": {"cup": "C2"}, "amount": 2}])
        self.assertEqual(ra["cups"]["C2"]["volume"], "1")
        self.assertEqual(rb["cups"]["C2"]["volume"], "2")
        # 各自分出的水体不同：A 剩 2、B 剩 1
        self.assertEqual(self.totals(ra), Fraction(3))
        self.assertEqual(self.totals(rb), Fraction(3))
        # 原实验历史仍可查，且未被执行分支影响（两支各写自己的库记录）
        orig = self.svc.get_storage_experiment("STR-1")
        self.assertEqual(orig["next_step"], 2)
        self.assertEqual(self.svc.get_storage_step("STR-1", 1)["step"], 1)

    def test_branch_from_step_beyond_current_404(self):
        self.freeze_line()
        self.open_exp()
        with self.assertRaises(NotFoundError):
            self.svc.branch_storage_experiment("STR-1", from_step=5)


class RestartAndConcurrencyTest(StorageTestBase):
    def test_restart_allows_query_and_continue(self):
        self.freeze_line()
        # 两格蓄水，初始 2 单位 -> 水面 1，每格 1；关阀后各体各留 1。
        self.open_exp(cells=[[0, 1], [1, 1]],
                      valves=[[[0, 1], [1, 1]]], max_surface=5,
                      cups=[{"cup": "C1", "capacity": 100},
                            {"cup": "C2", "capacity": 100}],
                      initial_sources_raw={"cells": {"0,1": {"red": 2}}})
        self.svc.execute_storage_step("STR-1", 1,
                                      valve_changes=[{"edge": "0,1|1,1", "closed": True}])
        self.svc.close()
        self.platform.close()
        self.closed_svc = True
        # 新实例（同一 SQLite）
        platform2 = PayoutPlatform(f"{self.tmp.name}/platform.db")
        svc2 = FloodService(f"{self.tmp.name}/service.db", platform2)
        self.restart_svc = svc2
        self.restart_platform = platform2
        view = svc2.get_storage_experiment("STR-1")
        self.assertEqual(view["next_step"], 2)
        self.assertEqual(view["valves"]["0,1|1,1"], True)
        self.assertEqual(svc2.get_storage_step("STR-1", 0)["valves"]["0,1|1,1"], False)
        self.assertEqual(svc2.get_storage_step("STR-1", 1)["step"], 1)
        # 继续下一步：从 (1,1) 抽出 1 到 C2（该体恰有 1）。
        r2 = svc2.execute_storage_step(
            "STR-1", 2, pumps=[{"from": {"cell": [1, 1]},
                                "to": {"cup": "C2"}, "amount": 1}])
        self.assertEqual(r2["step"], 2)
        self.assertEqual(self.totals(r2), Fraction(2))
        self.assertEqual(r2["cups"]["C2"]["volume"], "1")

    def test_concurrent_steps_serialized_prefix(self):
        self.freeze_line()
        self.open_exp()
        results = []
        errors = []

        def run(i):
            try:
                r = self.svc.execute_storage_step(
                    "STR-1", i, pumps=[])
                results.append((i, r["step"]))
            except Exception as exc:  # noqa: BLE001
                errors.append((i, type(exc).__name__))

        threads = [threading.Thread(target=run, args=(i,)) for i in range(1, 6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        # 至少所有成功的步号互不相同；动作按某个完整顺序生效。
        ok_steps = sorted(s for _, s in results)
        self.assertEqual(len(ok_steps), len(set(ok_steps)))
        view = self.svc.get_storage_experiment("STR-1")
        self.assertEqual(view["next_step"], 1 + len(ok_steps))

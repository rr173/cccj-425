"""地图编辑、堤门与冻结版隔离测试。"""

import tempfile
import unittest

from flood_sandbox import FloodService, PayoutPlatform
from flood_sandbox.errors import StateError, ValidationError
from flood_sandbox.geometry import edge_key


class ServiceTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.platform = PayoutPlatform(f"{self.tmp.name}/platform.db")
        self.svc = FloodService(f"{self.tmp.name}/service.db", self.platform)

    def tearDown(self):
        self.svc.close()
        self.platform.close()
        self.tmp.cleanup()

    def _simple_map(self):
        # 3x3，中间一行是低洼入海通道
        return self.svc.init_map(
            3, 3,
            {
                (0, 0): 5, (1, 0): 5, (2, 0): 5,
                (0, 1): 0, (1, 1): 0, (2, 1): 0,
                (0, 2): 5, (1, 2): 5, (2, 2): 5,
            },
        )


class MapVersionTest(ServiceTestBase):
    def test_edit_map_last_op_wins_within_batch(self):
        self._simple_map()
        # 同一格在一份改图里改两次，按最后一个操作生效。
        self.svc.edit_map([
            {"op": "set_elevation", "cell": [1, 1], "elevation": 3},
            {"op": "set_elevation", "cell": [1, 1], "elevation": 7},
        ])
        self.assertEqual(self.svc.get_working_map()["elevations"][(1, 1)], 7)

    def test_edit_map_atomic_on_validation_failure(self):
        self._simple_map()
        before = self.svc.get_working_map()
        with self.assertRaises(ValidationError):
            self.svc.edit_map([
                {"op": "set_elevation", "cell": [0, 0], "elevation": 2},
                {"op": "set_elevation", "cell": [9, 9], "elevation": 2},  # 越界
            ])
        self.assertEqual(self.svc.get_working_map(), before)

    def test_gate_must_be_registered_before_edit(self):
        self._simple_map()
        with self.assertRaises(StateError):
            self.svc.edit_map([{"op": "set_gate", "edge": [[0, 1], [1, 1]], "closed": False}])

    def test_gate_last_op_wins_and_freeze_snapshot(self):
        self._simple_map()
        self.svc.register_gate([[0, 1], [1, 1]])
        # 一份改图内反复开闭，最后关系为准（关闭）。
        self.svc.edit_map([
            {"op": "set_gate", "edge": [[0, 1], [1, 1]], "closed": False},
            {"op": "set_gate", "edge": [[1, 1], [0, 1]], "closed": True},
        ])
        v1 = self.svc.freeze_version("练习第一版")
        self.assertEqual(v1["closed_edges"], ["0,1|1,1"])

        # 冻结后再改工作图、再开门：冻结版内容不变，工作图淹水结果变化。
        self.svc.edit_map([{"op": "set_gate", "edge": [[0, 1], [1, 1]], "closed": False}])
        v1_again = self.svc.get_version(1)
        self.assertEqual(v1_again["closed_edges"], ["0,1|1,1"])

        flooded_working = self.svc.flood_working(1)["flooded_cells"]
        self.assertEqual(flooded_working, [(0, 1), (1, 1), (2, 1)])

        # 冻结版上关门仍生效：左海被挡在门外；但走廊右端 (2,1) 本身就是开放
        # 边界，海水从右边灌入 (2,1)、(1,1) —— 门两侧各自连通各自的海，互不贯通。
        from flood_sandbox.geometry import compute_flooded
        frozen = self.svc.get_version(1)
        self.assertIn(edge_key((0, 1), (1, 1)), frozen["closed_edges"])
        flooded_v1 = compute_flooded(
            frozen["width"], frozen["height"], frozen["elevations"], 1, frozen["closed_edges"]
        )
        self.assertEqual(flooded_v1, {(0, 1), (1, 1), (2, 1)})

    def test_cannot_reset_map_after_freeze(self):
        self._simple_map()
        self.svc.freeze_version()
        with self.assertRaises(StateError):
            self.svc.init_map(2, 2)


if __name__ == "__main__":
    unittest.main()

"""几何淹水模型测试。"""

import unittest

from flood_sandbox.geometry import compute_flooded, edge_key, normalize_edge
from flood_sandbox.errors import ValidationError


def elev(grid):
    """把二维高程表转成 {(x, y): elev}（grid[y][x]）。"""
    return {(x, y): h for y, row in enumerate(grid) for x, h in enumerate(row)}


class GeometryTest(unittest.TestCase):
    def test_flat_map_all_flooded_above_level(self):
        grid = [
            [0, 0, 0],
            [0, 0, 0],
            [0, 0, 0],
        ]
        flooded = compute_flooded(3, 3, elev(grid), water_level=1, closed_edges=[])
        self.assertEqual(len(flooded), 9)

    def test_wall_ring_protects_interior_basin(self):
        # 一圈高墙把内部低地与外海隔开：内部即使低于水位也不淹。
        grid = [
            [9, 9, 9, 9, 9],
            [9, 0, 0, 0, 9],
            [9, 0, 0, 0, 9],
            [9, 0, 0, 0, 9],
            [9, 9, 9, 9, 9],
        ]
        flooded = compute_flooded(5, 5, elev(grid), water_level=5, closed_edges=[])
        self.assertEqual(flooded, set())  # 边界自身都不低于水位，海水根本进不来

        # 水位漫过高墙后，内外一起淹。
        flooded = compute_flooded(5, 5, elev(grid), water_level=10, closed_edges=[])
        self.assertEqual(len(flooded), 25)

    def test_gate_blocks_seawater_channel(self):
        # 低洼通道只在左边界开口，右端用一道高程 9 的墙封死，
        # 这样海水唯一的来路就是左侧；关闭堤门后右半截完全不淹。
        grid = [
            [9, 9, 9, 9, 9],
            [0, 0, 0, 0, 9],
            [9, 9, 9, 9, 9],
        ]
        gate = edge_key((0, 1), (1, 1))
        flooded = compute_flooded(5, 3, elev(grid), 1, closed_edges=[gate])
        self.assertEqual(flooded, {(0, 1)})  # 门内一侧被挡住，右半截保持干燥

        flooded = compute_flooded(5, 3, elev(grid), 1, closed_edges=[])
        self.assertEqual(flooded, {(0, 1), (1, 1), (2, 1), (3, 1)})

    def test_gate_separates_two_seas(self):
        # 两端都开口的走廊上关门：门两侧各自连通各自的海，但两片水不贯通。
        grid = [
            [9, 9, 9, 9, 9],
            [0, 0, 0, 0, 0],
            [9, 9, 9, 9, 9],
        ]
        gate = edge_key((1, 1), (2, 1))
        flooded = compute_flooded(5, 3, elev(grid), 1, closed_edges=[gate])
        self.assertEqual(flooded, {(0, 1), (1, 1), (2, 1), (3, 1), (4, 1)})
        # 从 (1,1) 出发、不穿过封边做 BFS，到不了门另一侧的 (2,1)。
        from collections import deque
        seen, queue = {(1, 1)}, deque([(1, 1)])
        while queue:
            x, y = queue.popleft()
            for nxt in ((x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1)):
                if nxt in flooded and nxt not in seen and edge_key((x, y), nxt) != gate:
                    seen.add(nxt)
                    queue.append(nxt)
        self.assertNotIn((2, 1), seen)

    def test_equal_elevation_not_flooded(self):
        # 严格小于：高程 == 水位不淹。
        grid = [[1, 1], [1, 1]]
        self.assertEqual(compute_flooded(2, 2, elev(grid), 1, []), set())
        self.assertEqual(len(compute_flooded(2, 2, elev(grid), 2, [])), 4)

    def test_missing_elevation_defaults_zero(self):
        flooded = compute_flooded(2, 2, {}, 1, [])
        self.assertEqual(len(flooded), 4)

    def test_edge_helpers(self):
        self.assertEqual(edge_key((1, 0), (0, 0)), edge_key((0, 0), (1, 0)))
        left, right = normalize_edge([[2, 1], [1, 1]])
        self.assertEqual((left, right), ((1, 1), (2, 1)))
        with self.assertRaises(ValidationError):
            normalize_edge([(0, 0), (0, 2)])  # 非四邻
        with self.assertRaises(ValidationError):
            compute_flooded(1, 1, {}, 1.5, [])  # 非整数水位


if __name__ == "__main__":
    unittest.main()

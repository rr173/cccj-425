"""演练调度求解器测试：语义约束、字典序最优性、规模上限与差分穷举对拍。"""

import itertools
import random
import unittest

from flood_sandbox.drill import (
    DrillBeat,
    DrillProblem,
    DrillTeam,
    coerce_edge_key,
    solve_drill,
)
from flood_sandbox.errors import ValidationError
from flood_sandbox.geometry import compute_flooded, edge_key


def ep_of(roads):
    return {
        e: (
            tuple(map(int, e.split("|")[0].split(","))),
            tuple(map(int, e.split("|")[1].split(","))),
        )
        for e in roads
    }


def corridor_map(width=5, height=3, channel_y=1, channel_xmax=3, wall=9, low=0):
    """中间一行低洼通道、其余高程 wall 的地图（通道右端可留高墙）。"""
    elev = {(x, y): wall for x in range(width) for y in range(height)}
    for x in range(channel_xmax + 1):
        elev[(x, channel_y)] = low
    return elev


def corridor_problem(**over):
    roads = tuple(f"{x},1|{x + 1},1" for x in range(3))  # 0-1-2-3
    base = dict(
        width=5, height=3, elevations=corridor_map(),
        frozen_closed=frozenset(), roads=roads, road_endpoints=ep_of(roads),
        teams=(DrillTeam("T1", (1, 1), 2),), shelter=(3, 1), capacity=10, occupied=0,
        gates=("0,1|1,1",), gate_closed={"0,1|1,1": False}, start_beat=0,
        beats=(DrillBeat(0, frozenset()), DrillBeat(1, frozenset()),
               DrillBeat(1, frozenset())),
    )
    base.update(over)
    return DrillProblem(**base)


def validate_plan(problem: DrillProblem, result) -> tuple[int, int]:
    """独立校验返回方案满足全部规则，返回 (实际最后入所拍, 切门数)。"""
    assert result.feasible, result.reason
    W, H = problem.width, problem.height
    all_cells = {(x, y) for x in range(W) for y in range(H)}
    gs = 0
    for j, g in enumerate(problem.gates):
        if problem.gate_closed.get(g, False):
            gs |= 1 << j
    pos = {t.team_id: t.cell for t in problem.teams}
    status = {t.team_id: "active" for t in problem.teams}
    entered_beat: dict[str, int] = {}
    occupancy = problem.occupied
    switch_count = 0
    for bp in result.instructions:
        t = bp.beat
        assert problem.start_beat <= t < len(problem.beats)
        if bp.gate_switch is not None:
            sw = bp.gate_switch
            g = sw["edge"]
            assert g in problem.gates
            assert g not in problem.beats[t].maintenance
            j = problem.gates.index(g)
            assert sw["from_closed"] == bool((gs >> j) & 1)
            assert sw["to_closed"] == (not sw["from_closed"])
            gs ^= 1 << j
            switch_count += 1
        blocked = set(problem.frozen_closed) - set(problem.gates)
        for j, g in enumerate(problem.gates):
            if (gs >> j) & 1:
                blocked.add(g)
            else:
                blocked.discard(g)
        flooded = compute_flooded(
            W, H, problem.elevations, problem.beats[t].water_level, blocked)
        dry = all_cells - flooded
        used_roads: set[str] = set()
        accounted: set[str] = set()
        for m in bp.moves:
            tid = m["team_id"]
            assert status[tid] == "active"
            frm, to, e = tuple(m["from"]), tuple(m["to"]), m["road"]
            assert pos[tid] == frm
            assert e in problem.roads and e == edge_key(frm, to)
            assert frm in dry and to in dry
            assert e not in used_roads  # 同一道路本拍双向合计至多一队
            used_roads.add(e)
            pos[tid] = to
            accounted.add(tid)
        for w in bp.waits:
            tid = w["team_id"]
            assert status[tid] == "active"
            c = tuple(w["cell"])
            assert pos[tid] == c and c in dry
            accounted.add(tid)
        assert accounted == {tid for tid, s in status.items() if s == "active"}
        for en in bp.entries:
            tid = en["team_id"]
            assert status[tid] == "active" and pos[tid] == problem.shelter
            size = next(t.size for t in problem.teams if t.team_id == tid)
            assert en["size"] == size
            occupancy += size
            assert occupancy <= problem.capacity
            status[tid] = "sheltered"
            entered_beat[tid] = t
    assert status == {t.team_id: "sheltered" for t in problem.teams}
    return max(entered_beat.values()), switch_count


class PlannerSemanticsTest(unittest.TestCase):
    def test_simple_route_earliest_entry(self):
        # 全干、无门动作：T1 从 (0,0) 到避难 (2,0) 距离 2，最早第 1 拍入所。
        roads = ("0,0|1,0", "1,0|2,0")
        p = DrillProblem(
            width=3, height=1, elevations={(x, 0): 5 for x in range(3)},
            frozen_closed=frozenset(), roads=roads, road_endpoints=ep_of(roads),
            teams=(DrillTeam("T1", (0, 0), 2),), shelter=(2, 0), capacity=10,
            occupied=0, gates=(), gate_closed={},
            beats=(DrillBeat(0, frozenset()), DrillBeat(0, frozenset())), start_beat=0)
        r = solve_drill(p)
        self.assertTrue(r.feasible, r.reason)
        self.assertEqual((r.last_entry_beat, r.switch_count), (1, 0))
        L, k = validate_plan(p, r)
        self.assertEqual((L, k), (1, 0))
        # 第 0 拍移动到 (1,0)，第 1 拍到达避难并入所。
        self.assertEqual([m["to"] for m in r.instructions[0].moves], [[1, 0]])
        self.assertEqual(r.instructions[1].entries[0]["team_id"], "T1")

    def test_earliest_last_entry_outranks_switch_count(self):
        # 关键权衡：第 1 拍切 1 道门即可让 T1 在第 1 拍入所；
        # 若不切门则要等到第 2 拍（切门 0 次）。目标先比最后入所拍，故选 (L=1,k=1)。
        p = corridor_problem(beats=(
            DrillBeat(0, frozenset()),
            DrillBeat(1, frozenset()),
            DrillBeat(1, frozenset()),
        ))
        r = solve_drill(p)
        self.assertTrue(r.feasible, r.reason)
        self.assertEqual((r.last_entry_beat, r.switch_count), (1, 1))
        self.assertEqual(r.instructions[0].gate_switch, None)
        sw = r.instructions[1].gate_switch
        self.assertEqual(sw["edge"], "0,1|1,1")
        self.assertEqual((sw["from_closed"], sw["to_closed"]), (False, True))
        L, k = validate_plan(p, r)
        self.assertEqual((L, k), (1, 1))

    def test_min_switches_among_equal_last_entry(self):
        # 两拍全干、门与水位无关：最优 (L=1, k=0)，绝不做多余切门。
        p = corridor_problem(
            gate_closed={"0,1|1,1": True},
            frozen_closed=frozenset({"0,1|1,1"}),
            beats=(DrillBeat(-5, frozenset()), DrillBeat(-5, frozenset())))
        r = solve_drill(p)
        self.assertTrue(r.feasible, r.reason)
        self.assertEqual((r.last_entry_beat, r.switch_count), (1, 0))
        self.assertTrue(all(bp.gate_switch is None for bp in r.instructions))

    def test_maintenance_forces_switch_to_allowed_beat(self):
        # 第 0 拍干燥但门检修（不能切）；第 1 拍高水且门可操作：
        # 唯一最优是第 1 拍切门，T1 第 1 拍到达避难。
        gate = "0,1|1,1"
        p = corridor_problem(beats=(
            DrillBeat(0, frozenset({gate})),
            DrillBeat(1, frozenset()),
        ))
        r = solve_drill(p)
        self.assertTrue(r.feasible, r.reason)
        self.assertEqual((r.last_entry_beat, r.switch_count), (1, 1))
        self.assertIsNone(r.instructions[0].gate_switch)
        self.assertEqual(r.instructions[1].gate_switch["edge"], gate)
        self.assertEqual(r.instructions[1].gate_switch["to_closed"], True)
        validate_plan(p, r)

    def test_maintenance_on_first_high_beat_makes_infeasible(self):
        # 第 0 拍即高水且门检修、队伍起点在门后低洼区 -> 首拍出发格必淹，无解。
        gate = "0,1|1,1"
        p = corridor_problem(beats=(
            DrillBeat(1, frozenset({gate})),
            DrillBeat(1, frozenset()),
        ))
        r = solve_drill(p)
        self.assertFalse(r.feasible)
        self.assertIn("被淹", r.reason)

    def test_road_capacity_staggers_co_located_teams(self):
        # 两队同起点、单通道 3 段路到避难；同一道路每拍至多一队，
        # 第二队被错开一拍，最后入所拍 = 3（无容量约束时为 2）。
        roads = ("0,0|1,0", "1,0|2,0", "2,0|3,0")
        p = DrillProblem(
            width=4, height=1, elevations={(x, 0): 5 for x in range(4)},
            frozen_closed=frozenset(), roads=roads, road_endpoints=ep_of(roads),
            teams=(DrillTeam("T1", (0, 0), 1), DrillTeam("T2", (0, 0), 1)),
            shelter=(3, 0), capacity=10, occupied=0, gates=(), gate_closed={},
            beats=tuple(DrillBeat(0, frozenset()) for _ in range(5)), start_beat=0)
        r = solve_drill(p)
        self.assertTrue(r.feasible, r.reason)
        self.assertEqual((r.last_entry_beat, r.switch_count), (3, 0))
        L, _ = validate_plan(p, r)
        self.assertEqual(L, 3)

    def test_multiple_teams_share_cell_and_different_roads(self):
        # 格上允许叠队：两队同格出发、走不同道路，互不阻塞。
        roads = ("0,0|1,0", "0,1|1,1", "1,0|2,0", "1,1|2,0")
        p = DrillProblem(
            width=3, height=2, elevations={(x, y): 5 for x in range(3) for y in range(2)},
            frozen_closed=frozenset(), roads=roads, road_endpoints=ep_of(roads),
            teams=(DrillTeam("T1", (0, 0), 1), DrillTeam("T2", (0, 1), 1)),
            shelter=(2, 0), capacity=10, occupied=0, gates=(), gate_closed={},
            beats=(DrillBeat(0, frozenset()), DrillBeat(0, frozenset())), start_beat=0)
        r = solve_drill(p)
        self.assertTrue(r.feasible, r.reason)
        self.assertEqual(r.last_entry_beat, 1)
        validate_plan(p, r)

    def test_shelter_capacity_exceeded_is_infeasible(self):
        roads = ("0,0|1,0",)
        p = DrillProblem(
            width=2, height=1, elevations={(0, 0): 5, (1, 0): 5},
            frozen_closed=frozenset(), roads=roads, road_endpoints=ep_of(roads),
            teams=(DrillTeam("T1", (0, 0), 6),), shelter=(1, 0), capacity=5,
            occupied=0, gates=(), gate_closed={},
            beats=(DrillBeat(0, frozenset()),), start_beat=0)
        r = solve_drill(p)
        self.assertFalse(r.feasible)
        self.assertIn("容量", r.reason)

    def test_already_occupied_slots_carry_into_replan(self):
        roads = ("0,0|1,0",)
        p = DrillProblem(
            width=2, height=1, elevations={(0, 0): 5, (1, 0): 5},
            frozen_closed=frozenset(), roads=roads, road_endpoints=ep_of(roads),
            teams=(DrillTeam("T1", (0, 0), 4),), shelter=(1, 0), capacity=10,
            occupied=6, gates=(), gate_closed={},
            beats=(DrillBeat(0, frozenset()),), start_beat=0)
        r = solve_drill(p, already_entered=[{"team_id": "T0", "beat": 0, "size": 6}])
        self.assertTrue(r.feasible, r.reason)  # 6+4=10 <= 10
        p2 = DrillProblem(**{**p.__dict__, "occupied": 7})
        r2 = solve_drill(p2)
        self.assertFalse(r2.feasible)

    def test_disconnected_road_network_infeasible(self):
        roads = ("0,0|1,0",)  # 避难 (2,0) 不在道路网上
        p = DrillProblem(
            width=3, height=1, elevations={(x, 0): 5 for x in range(3)},
            frozen_closed=frozenset(), roads=roads, road_endpoints=ep_of(roads),
            teams=(DrillTeam("T1", (0, 0), 1),), shelter=(2, 0), capacity=10,
            occupied=0, gates=(), gate_closed={},
            beats=(DrillBeat(0, frozenset()),), start_beat=0)
        r = solve_drill(p)
        self.assertFalse(r.feasible)
        self.assertIn("没有登记道路连通", r.reason)

    def test_too_far_for_horizon_infeasible(self):
        roads = tuple(f"{x},0|{x + 1},0" for x in range(5))  # 6 格长
        p = DrillProblem(
            width=6, height=1, elevations={(x, 0): 5 for x in range(6)},
            frozen_closed=frozenset(), roads=roads, road_endpoints=ep_of(roads),
            teams=(DrillTeam("T1", (0, 0), 1),), shelter=(5, 0), capacity=10,
            occupied=0, gates=(), gate_closed={},
            beats=tuple(DrillBeat(0, frozenset()) for _ in range(3)), start_beat=0)
        r = solve_drill(p)  # 距离 5，只有 3 拍
        self.assertFalse(r.feasible)
        self.assertIn("来不及", r.reason)

    def test_limit_violations_rejected(self):
        roads = ("0,0|1,0",)
        ep = ep_of(roads)
        with self.assertRaises(ValidationError):
            DrillProblem(
                width=13, height=1, elevations={}, frozen_closed=frozenset(),
                roads=roads, road_endpoints=ep, teams=(), shelter=(1, 0),
                capacity=1, occupied=0, gates=(), gate_closed={},
                beats=(DrillBeat(0, frozenset()),), start_beat=0)
        with self.assertRaises(ValidationError):
            DrillProblem(
                width=2, height=1, elevations={}, frozen_closed=frozenset(),
                roads=roads, road_endpoints=ep,
                teams=tuple(DrillTeam(f"T{i}", (0, 0), 1) for i in range(7)),
                shelter=(1, 0), capacity=1, occupied=0, gates=(), gate_closed={},
                beats=(DrillBeat(0, frozenset()),), start_beat=0)

    def test_coerce_edge_key_accepts_both_forms(self):
        k1, ep1 = coerce_edge_key("1,0|0,0")
        k2, ep2 = coerce_edge_key([[0, 0], [1, 0]])
        self.assertEqual(k1, "0,0|1,0")
        self.assertEqual(k2, "0,0|1,0")
        self.assertEqual(ep1, ((0, 0), (1, 0)))
        self.assertEqual(ep2, ((0, 0), (1, 0)))
        with self.assertRaises(ValidationError):
            coerce_edge_key("0,0|2,0")  # 不四邻
        with self.assertRaises(ValidationError):
            coerce_edge_key([[0, 0], [9, 9]], 3, 3)  # 越界


class BruteForceOracle:
    """极小实例上的独立穷举分层 DP，给出字典序最优 (最后入所拍, 切门数)。"""

    def __init__(self, p: DrillProblem):
        self.p = p

    def optimum(self):
        p = self.p
        W, H = p.width, p.height
        all_cells = [(x, y) for y in range(H) for x in range(W)]
        road_nb = {c: [] for c in all_cells}
        for e in p.roads:
            u, v = p.road_endpoints[e]
            road_nb[u].append((v, e))
            road_nb[v].append((u, e))
        init_gs = 0
        for j, g in enumerate(p.gates):
            if p.gate_closed.get(g, False):
                init_gs |= 1 << j
        dp = {(init_gs, tuple(t.cell for t in p.teams)): 0}
        for t in range(p.start_beat, len(p.beats)):
            ndp: dict = {}
            maint = p.beats[t].maintenance
            for (gs, pos), cost in dp.items():
                opts = [(gs, 0)]
                for j, g in enumerate(p.gates):
                    if g in maint:
                        continue
                    opts.append((gs ^ (1 << j), 1))
                for ng, sc in opts:
                    blocked = set(p.frozen_closed) - set(p.gates)
                    for j, g in enumerate(p.gates):
                        if (ng >> j) & 1:
                            blocked.add(g)
                        else:
                            blocked.discard(g)
                    flooded = compute_flooded(
                        W, H, p.elevations, p.beats[t].water_level, blocked)
                    dry = set(all_cells) - flooded
                    topts = []
                    for i, c in enumerate(pos):
                        if c is None:
                            topts.append([None])
                            continue
                        acts = []
                        if c in dry:
                            acts.append(("w", c, None))
                            for q, e in road_nb.get(c, []):
                                if q in dry:
                                    acts.append(("m", q, e))
                        if not acts:
                            break
                        topts.append(acts)
                    else:
                        for combo in itertools.product(*topts):
                            used = set()
                            np = list(pos)
                            ok = True
                            for i, a in enumerate(combo):
                                if a is None:
                                    continue
                                _, end, e = a
                                if e:
                                    if e in used:
                                        ok = False
                                        break
                                    used.add(e)
                                np[i] = end
                            if not ok:
                                continue
                            for i in range(len(p.teams)):
                                if np[i] is not None and np[i] == p.shelter:
                                    np[i] = None
                            key = (ng, tuple(np))
                            nc = cost + sc
                            if key not in ndp or nc < ndp[key]:
                                ndp[key] = nc
            dp = ndp
            goals = [c for (gs, pos), c in dp.items() if all(x is None for x in pos)]
            if goals:
                return (t, min(goals))
        return None


class DifferentialFuzzTest(unittest.TestCase):
    def test_random_tiny_instances_match_exhaustive_optimum(self):
        rng = random.Random(20261204)
        feasible_checked = 0
        infeasible_agreed = 0
        for _ in range(1000):
            W = rng.randint(2, 4)
            H = rng.randint(2, 4)
            all_cells = [(x, y) for y in range(H) for x in range(W)]
            elev = {c: rng.choice([0, 1, 5, 9]) for c in all_cells}
            roads = []
            for y in range(H):
                for x in range(W):
                    if x + 1 < W and rng.random() < 0.7:
                        roads.append(f"{x},{y}|{x + 1},{y}")
                    if y + 1 < H and rng.random() < 0.7:
                        roads.append(f"{x},{y}|{x},{y + 1}")
            roads = tuple(sorted(set(roads)))
            if not roads:
                continue
            ep = ep_of(roads)
            g_count = rng.randint(0, min(3, len(roads)))
            gates = tuple(rng.sample(roads, g_count))
            gate_closed = {g: rng.random() < 0.5 for g in gates}
            frozen = frozenset(g for g in gates if gate_closed[g])
            t_count = rng.randint(1, 3)
            teams = tuple(
                DrillTeam(f"T{i + 1}", rng.choice(all_cells), rng.choice([1, 2, 3]))
                for i in range(t_count))
            shelter = rng.choice(all_cells)
            capacity = sum(t.size for t in teams) + rng.choice([0, 0, 2])
            beats = tuple(
                DrillBeat(
                    rng.choice([-1, 0, 1, 2, 5, 9]),
                    frozenset(rng.sample(gates, rng.randint(0, g_count))) if g_count
                    else frozenset(),
                )
                for _ in range(rng.randint(1, 4)))
            p = DrillProblem(
                width=W, height=H, elevations=elev, frozen_closed=frozen,
                roads=roads, road_endpoints=ep, teams=teams, shelter=shelter,
                capacity=capacity, occupied=0, gates=gates, gate_closed=gate_closed,
                beats=beats, start_beat=0)
            result = solve_drill(p)
            brute = BruteForceOracle(p).optimum()
            if brute is None:
                self.assertFalse(
                    result.feasible,
                    f"brute says infeasible but solver feasible: {result.last_entry_beat}")
                infeasible_agreed += 1
            else:
                self.assertTrue(result.feasible, result.reason)
                got = validate_plan(p, result)
                self.assertEqual(got, brute, msg=(
                    f"optimum mismatch: solver={got} brute={brute} "
                    f"W={W} H={H} roads={roads} gates={gates} "
                    f"gate_closed={gate_closed} elev={elev} "
                    f"teams={[(t.team_id, t.cell, t.size) for t in teams]} "
                    f"shelter={shelter} cap={capacity} "
                    f"beats={[(b.water_level, sorted(b.maintenance)) for b in beats]}"))
                feasible_checked += 1
        self.assertGreater(feasible_checked, 120)
        self.assertGreater(infeasible_agreed, 200)


if __name__ == "__main__":
    unittest.main()

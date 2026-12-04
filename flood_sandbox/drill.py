"""演练调度求解器（纯领域逻辑，不碰 HTTP / SQLite）。

题设约束（课堂规模上限）
========================
* 网格最多 12×12；拍数最多 12（拍号从 0 开始）；
* 本场可操作堤门最多 4 道；队伍最多 6 支；
* 每拍最多切换一道“可操作且当拍未检修”的门；检修门保留拍前状态；
* 先按变更后的门态 + 本拍水位用 :func:`flood_sandbox.geometry.compute_flooded`
  算整张图淹水；
* 未入所队伍每拍整队等待或沿一条登记道路移动；出发格与到达格本拍都须干燥；
* 同一条道路（不分方向）每拍最多通过一队；格上可以有多队；
* 队伍可在当拍到达的避难点整队入所（原地等待也可入所），入所占用名额至结束。

优化目标（字典序）
==================
1. 所有队伍入所的最后拍号最早；
2. 切门次数最少；
3. 同分方案任取（本求解器给确定性的首个最优解）。

算法
====
门态只有 ``2**G <= 16`` 种，拍数 <= 12，门序列本身很小；
对一条确定的门态序列，每拍的淹水集合随之确定。队伍之间唯一的耦合是
“同一条道路每拍最多一队”，而格上允许叠队，因此固定门序列后的路由可行性
等价于一个**时间展开网络上的整数最大流**：

* 每个边界时刻 ``b`` 的每个格一个节点 ``(cell, b)``；
* 等待弧 ``(c,b)->(c,b+1)`` 容量无穷（格可叠队），仅当 ``c`` 本拍干燥；
* 每条道路 r={u,v} 在每拍 t 用一个共享容量 1 的小门控装置
  ``(u,t)->R->Q->(u/v,t+1)``，``R->Q`` 容量 1，强制双向合计每拍至多一队；
* 每队一个容量 1 的源弧（起点），避难点各边界时刻到汇点的弧表示当拍入所。

最大流值等于队伍数即存在合法路由，再做流分解还原每队逐拍动作。
门序列按切门数从小到大枚举（外层再按截止拍 D 从最早可行拍递增），
第一个可行解即字典序最优。枚举前用“单队无视道路容量的时间展开可达性”剪枝，
并用“所有可操作门全关”的宽松淹水 schedule 做全局不可行快判。
"""

from __future__ import annotations

import re
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Optional, Sequence

from .errors import ValidationError
from .geometry import compute_flooded, normalize_cell

# 课堂规模硬上限（题设）
MAX_GRID_SIZE = 12
MAX_BEATS = 12
MAX_OPERABLE_GATES = 4
MAX_TEAMS = 6

# 流网络里“无穷容量”取一个大于队伍数的整数即可（每队只有 1 个流单位）。
_INF_CAP = 10 ** 6

Cell = tuple[int, int]

_EDGE_STR_RE = re.compile(r"^\s*(-?\d+)\s*,\s*(-?\d+)\s*\|\s*(-?\d+)\s*,\s*(-?\d+)\s*$")


def coerce_edge_key(raw: Any, width: Optional[int] = None,
                    height: Optional[int] = None) -> tuple[str, tuple[Cell, Cell]]:
    """把边的两种 HTTP/进程内写法统一成规范 ``"x1,y1|x2,y2"`` + 规范端点。

    接受规范字符串 ``"0,1|1,1"`` 或四邻端点序列 ``[[0,1],[1,1]]`` / ``((0,1),(1,1))``。
    可选地校验端点在 ``width x height`` 网格内。
    """
    if isinstance(raw, str):
        m = _EDGE_STR_RE.match(raw)
        if m is None:
            raise ValidationError(
                f"边键必须是 'x1,y1|x2,y2' 形式或 [[x1,y1],[x2,y2]]: {raw!r}")
        a: Cell = (int(m.group(1)), int(m.group(2)))
        b: Cell = (int(m.group(3)), int(m.group(4)))
    elif isinstance(raw, (list, tuple)) and len(raw) == 2:
        a = normalize_cell(raw[0])
        b = normalize_cell(raw[1])
    else:
        raise ValidationError(f"边必须是 'x1,y1|x2,y2' 或 [[x1,y1],[x2,y2]]: {raw!r}")
    if abs(a[0] - b[0]) + abs(a[1] - b[1]) != 1:
        raise ValidationError(f"演练道路/堤门边只能连接四邻格: {raw!r}")
    if width is not None and height is not None:
        for c in (a, b):
            if not (0 <= c[0] < width and 0 <= c[1] < height):
                raise ValidationError(f"边端点 {list(c)} 越界（地图尺寸 {width}x{height}）")
    left, right = sorted((a, b))
    return f"{left[0]},{left[1]}|{right[0]},{right[1]}", (left, right)


# --------------------------------------------------------------------------- 输入结构
@dataclass(frozen=True)
class DrillTeam:
    team_id: str
    cell: Cell               # 规划开始时的当前格（首规划=起点；重规划=已执行后的位置）
    size: int


@dataclass(frozen=True)
class DrillBeat:
    water_level: int
    maintenance: frozenset[str]    # 本拍检修、禁止切换的可操作门 edge key 集合


@dataclass
class DrillProblem:
    """一次规划所需的全部条件（由 service 从持久化状态装配）。"""

    width: int
    height: int
    elevations: dict[Cell, int]
    frozen_closed: frozenset[str]  # 冻结图里全部关闭边（含本场不可操作的其余堤门）
    roads: tuple[str, ...]         # 登记演练道路的规范 edge key（有序、去重）
    road_endpoints: dict[str, tuple[Cell, Cell]]
    teams: tuple[DrillTeam, ...]     # 规划开始时仍未入所的队伍
    shelter: Cell
    capacity: int                   # 避难点总容纳人数
    occupied: int                   # 已入所队伍占用的名额（已执行前缀）
    gates: tuple[str, ...]          # 本场可操作门 edge key（有序，<=4）
    gate_closed: dict[str, bool]     # 规划开始时各门的拍前开闭态
    beats: tuple[DrillBeat, ...]    # 全部拍条件，下标即绝对拍号 0..H-1
    start_beat: int                 # 规划覆盖的第一个待执行拍（重规划时=已执行拍数）

    def __post_init__(self) -> None:
        if not (1 <= self.width <= MAX_GRID_SIZE and 1 <= self.height <= MAX_GRID_SIZE):
            raise ValidationError(f"课堂规模最多 {MAX_GRID_SIZE}×{MAX_GRID_SIZE} 格")
        if not (1 <= len(self.beats) <= MAX_BEATS):
            raise ValidationError(f"拍数必须在 1..{MAX_BEATS} 之间")
        if len(self.gates) > MAX_OPERABLE_GATES:
            raise ValidationError(f"本场可操作堤门最多 {MAX_OPERABLE_GATES} 道")
        if len(self.teams) > MAX_TEAMS:
            raise ValidationError(f"队伍最多 {MAX_TEAMS} 支")
        if not (0 <= self.start_beat < len(self.beats)):
            raise ValidationError("start_beat 必须是有效拍号")
        if self.capacity <= 0:
            raise ValidationError("避难点容纳人数必须是正整数")


@dataclass
class BeatPlan:
    beat: int
    gate_switch: Optional[dict[str, Any]] = None   # None=本拍不切门；否则 {edge, from_closed, to_closed}
    moves: list[dict[str, Any]] = field(default_factory=list)
    waits: list[dict[str, Any]] = field(default_factory=list)
    entries: list[dict[str, Any]] = field(default_factory=list)
    flooded_cells: list[list[int]] = field(default_factory=list)
    gate_states_after: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class DrillPlanResult:
    feasible: bool
    reason: Optional[str]
    last_entry_beat: Optional[int]      # 全部队伍（含已在历史拍入所者）最后入所的绝对拍号
    new_last_entry_beat: Optional[int]  # 本方案新产生的最后入所拍号
    switch_count: int                   # 本方案指令中的切门次数
    instructions: list[BeatPlan]


# --------------------------------------------------------------------------- 小工具
def _cells_sorted(cells: set[Cell] | frozenset[Cell]) -> list[list[int]]:
    return [[x, y] for x, y in sorted(cells)]


def _all_cells(width: int, height: int) -> set[Cell]:
    return {(x, y) for x in range(width) for y in range(height)}


def _gate_bits(gates: Sequence[str], gate_closed: dict[str, bool]) -> int:
    bits = 0
    for j, e in enumerate(gates):
        if gate_closed.get(e, False):
            bits |= 1 << j
    return bits


def _closed_set_for_state(problem: DrillProblem, gstate: int) -> set[str]:
    """给定可操作门位掩码，算出淹水用的全部封闭边集合。

    冻结图中关闭、但不属于本场可操作门的边永远保持原样（封住）；
    可操作门按当前位决定开闭。
    """
    blocked = set(problem.frozen_closed) - set(problem.gates)
    for j, e in enumerate(problem.gates):
        if (gstate >> j) & 1:
            blocked.add(e)
        else:
            blocked.discard(e)
    return blocked


def _flooded(problem: DrillProblem, beat_index: int, gstate: int,
             cache: dict[tuple[int, int], frozenset[Cell]]) -> frozenset[Cell]:
    key = (beat_index, gstate)
    got = cache.get(key)
    if got is None:
        flooded = compute_flooded(
            problem.width, problem.height, problem.elevations,
            problem.beats[beat_index].water_level,
            _closed_set_for_state(problem, gstate),
        )
        got = frozenset(flooded)
        cache[key] = got
    return got


def _road_distance(problem: DrillProblem, start: Cell, target: Cell) -> Optional[int]:
    """只看登记道路的最短路长度（乐观下界，不考虑水淹与容量）。"""
    if start == target:
        return 0
    adj: dict[Cell, list[Cell]] = {}
    for e in problem.roads:
        u, v = problem.road_endpoints[e]
        adj.setdefault(u, []).append(v)
        adj.setdefault(v, []).append(u)
    if start not in adj:
        return None
    seen = {start}
    q: deque[tuple[Cell, int]] = deque([(start, 0)])
    while q:
        c, d = q.popleft()
        for nxt in adj.get(c, ()):
            if nxt in seen:
                continue
            if nxt == target:
                return d + 1
            seen.add(nxt)
            q.append((nxt, d + 1))
    return None


# --------------------------------------------------------------------------- 最大流路由
class _Edge:
    __slots__ = ("to", "rev", "cap", "orig", "meta")

    def __init__(self, to: int, rev: int, cap: int, orig: int, meta: Optional[dict]):
        self.to = to
        self.rev = rev
        self.cap = cap      # 剩余容量
        self.orig = orig    # 初始容量（反向边为 0）
        self.meta = meta


class _MaxFlow:
    def __init__(self, n: int):
        self.g: list[list[_Edge]] = [[] for _ in range(n)]

    def add(self, u: int, v: int, cap: int, meta: Optional[dict] = None) -> _Edge:
        f = _Edge(v, len(self.g[v]), cap, cap, meta)
        r = _Edge(u, len(self.g[u]), 0, 0, None)
        self.g[u].append(f)
        self.g[v].append(r)
        return f

    def max_flow(self, s: int, t: int, limit: int) -> int:
        total = 0
        n = len(self.g)
        while total < limit:
            parent: list[Optional[tuple[int, int]]] = [None] * n
            seen = {s}
            q = deque([s])
            while q and parent[t] is None:
                u = q.popleft()
                for ei, e in enumerate(self.g[u]):
                    if e.cap > 0 and e.to not in seen:
                        seen.add(e.to)
                        parent[e.to] = (u, ei)
                        q.append(e.to)
            if parent[t] is None:
                break
            aug = limit - total
            v = t
            while v != s:
                assert parent[v] is not None
                u, ei = parent[v]  # type: ignore[misc]
                aug = min(aug, self.g[u][ei].cap)
                v = u
            v = t
            while v != s:
                assert parent[v] is not None
                u, ei = parent[v]  # type: ignore[misc]
                e = self.g[u][ei]
                e.cap -= aug
                self.g[v][e.rev].cap += aug
                v = u
            total += aug
        return total


def _route_for_states(
    problem: DrillProblem,
    D: int,
    states: Sequence[int],
    flood_cache: dict[tuple[int, int], frozenset[Cell]],
) -> Optional[list[list[dict[str, Any]]]]:
    """对一条确定门序列（覆盖拍 ``start_beat..D``）求全部队伍的逐拍动作。

    成功返回 ``paths[i]``：第 i 支队伍从 ``start_beat`` 到入所拍的动作链，
    每个元素是 ``{"beat", "kind": "wait"|"move", ..., "entry": bool}``。
    不可行返回 None。
    """
    t0 = problem.start_beat
    team_count = len(problem.teams)
    all_cells = _all_cells(problem.width, problem.height)

    # ---- 先分配全部节点 id（节点键是可哈希元组）。
    ids: dict[Any, int] = {}

    def nid(key: Any) -> int:
        if key not in ids:
            ids[key] = len(ids)
        return ids[key]

    S = nid("S")
    K = nid("K")
    cell_node: dict[tuple[int, Cell], int] = {}
    for b in range(t0, D + 2):  # 边界 t0 .. D+1
        for c in all_cells:
            cell_node[(b, c)] = nid(("c", b, c))
    gadget_r: dict[tuple[int, str], int] = {}
    gadget_q: dict[tuple[int, str], int] = {}
    for t in range(t0, D + 1):
        for e in problem.roads:
            gadget_r[(t, e)] = nid(("rR", t, e))
            gadget_q[(t, e)] = nid(("rQ", t, e))

    mf = _MaxFlow(len(ids))

    def L(boundary: int, c: Cell) -> int:
        return cell_node[(boundary, c)]

    # 源弧：每队一条容量 1，保留句柄还原队伍身份。
    source_edges: list[tuple[DrillTeam, _Edge]] = []
    for team in problem.teams:
        se = mf.add(S, L(t0, team.cell), 1, {"kind": "source", "team": team.team_id})
        source_edges.append((team, se))

    # 汇弧：避难点在每个 boundary=t+1 都可入所（入所发生在拍 t 动作之后）。
    for t in range(t0, D + 1):
        mf.add(L(t + 1, problem.shelter), K, team_count,
               {"kind": "enter", "beat": t})

    # 逐拍弧
    for rel, t in enumerate(range(t0, D + 1)):
        dry = _flooded(problem, t, states[rel], flood_cache)  # 被淹集合
        dry_cells = all_cells - dry

        # 等待弧：出发/到达同格，本拍必须干燥；容量无穷（格上可叠队）。
        for c in dry_cells:
            mf.add(L(t, c), L(t + 1, c), _INF_CAP,
                   {"kind": "wait", "beat": t, "cell": c})

        # 道路移动：两端本拍都干燥才可用；双向共享 R->Q 容量 1。
        for e in problem.roads:
            u, v = problem.road_endpoints[e]
            if u not in dry_cells or v not in dry_cells:
                continue
            rn = gadget_r[(t, e)]
            qn = gadget_q[(t, e)]
            mf.add(L(t, u), rn, 1, {"kind": "road_in", "beat": t, "road": e, "end": u})
            mf.add(L(t, v), rn, 1, {"kind": "road_in", "beat": t, "road": e, "end": v})
            mf.add(rn, qn, 1, {"kind": "road_cap", "beat": t, "road": e})
            mf.add(qn, L(t + 1, u), 1,
                   {"kind": "road_out", "beat": t, "road": e, "end": u})
            mf.add(qn, L(t + 1, v), 1,
                   {"kind": "road_out", "beat": t, "road": e, "end": v})

    if mf.max_flow(S, K, team_count) != team_count:
        return None

    # ---- 流分解：按每队源弧抽出一条单位路径，并逐单位扣减原始弧流量。
    consumed: dict[int, int] = {}

    def remaining_flow(e: _Edge) -> int:
        return (e.orig - e.cap) - consumed.get(id(e), 0)

    paths: list[list[dict[str, Any]]] = []
    for team, src_edge in source_edges:
        if src_edge.orig - src_edge.cap < 1:
            return None  # 源弧未饱和（maxflow==T 时不应发生）
        consumed[id(src_edge)] = consumed.get(id(src_edge), 0) + 1
        u = src_edge.to
        chain: list[dict[str, Any]] = []
        move_dep: Optional[Cell] = None
        move_road: Optional[str] = None
        entry_beat: Optional[int] = None

        def flush_move(end_cell: Cell, beat: int) -> None:
            nonlocal move_dep, move_road
            if move_dep is None or move_road is None:
                return
            if move_dep == end_cell:
                chain.append({"beat": beat, "kind": "wait", "cell": end_cell})
            else:
                chain.append({"beat": beat, "kind": "move",
                              "from": move_dep, "to": end_cell, "road": move_road})
            move_dep = None
            move_road = None

        guard = 0
        while u != K:
            guard += 1
            if guard > len(ids) + 10:
                return None
            choices = [e for e in mf.g[u] if e.orig > 0 and remaining_flow(e) > 0]
            if not choices:
                return None
            # 到了避难点优先走汇点弧：等价于“第一次到达避难即入所”，最早且不损可行性。
            enter_choice = next(
                (e for e in choices if e.meta and e.meta.get("kind") == "enter"), None)
            e = enter_choice or choices[0]
            consumed[id(e)] = consumed.get(id(e), 0) + 1
            meta = e.meta or {}
            kind = meta.get("kind")
            t = meta.get("beat")
            if kind == "wait":
                chain.append({"beat": t, "kind": "wait", "cell": meta["cell"]})
            elif kind == "road_in":
                move_dep = meta["end"]
                move_road = meta["road"]
            elif kind == "road_out":
                flush_move(meta["end"], t)
            elif kind == "enter":
                entry_beat = t
            u = e.to

        if entry_beat is None:
            return None
        by_beat: dict[int, dict[str, Any]] = {}
        for act in chain:
            by_beat[act["beat"]] = act
        full: list[dict[str, Any]] = []
        for t in range(t0, entry_beat + 1):
            act = by_beat.get(t)
            if act is None:
                return None
            act = dict(act)
            act["entry"] = (t == entry_beat)
            full.append(act)
        paths.append(full)
    return paths


# --------------------------------------------------------------------------- 单队可达剪枝
def _team_reachable_ignoring_capacity(
    problem: DrillProblem, team: Team, D: int,
    states: Sequence[int], flood_cache: dict[tuple[int, int], frozenset[Cell]],
) -> bool:
    """无视道路容量时，该队能否在截止拍 D 前到达避难并当拍入所。"""
    t0 = problem.start_beat
    all_cells = _all_cells(problem.width, problem.height)
    reach: set[Cell] = {team.cell}
    for rel, t in enumerate(range(t0, D + 1)):
        dry = all_cells - _flooded(problem, t, states[rel], flood_cache)
        nxt: set[Cell] = set()
        for c in reach:
            if c not in dry:
                continue  # 出发格本拍必须干燥
            nxt.add(c)  # 原地等待
            for e in problem.roads:
                u, v = problem.road_endpoints[e]
                if c == u and v in dry:
                    nxt.add(v)
                elif c == v and u in dry:
                    nxt.add(u)
        reach = nxt
        if problem.shelter in reach:
            return True  # 本拍到达/等待在避难，可入所
    return False


# --------------------------------------------------------------------------- 门序列枚举
def _gate_choices(problem: DrillProblem, t: int, gstate: int) -> list[tuple[int, Optional[str], int]]:
    """本拍从 gstate 出发的合法门动作：(新位掩码, 切换的 edge 或 None, 切门数)。"""
    choices: list[tuple[int, Optional[str], int]] = [(gstate, None, 0)]
    maintenance = problem.beats[t].maintenance
    for j, e in enumerate(problem.gates):
        if e in maintenance:
            continue  # 检修门当拍不能操作，保留拍前状态（不提供切换）
        choices.append((gstate ^ (1 << j), e, 1))
    return choices


def _find_for_deadline(
    problem: DrillProblem,
    D: int,
    flood_cache: dict[tuple[int, int], frozenset[Cell]],
) -> Optional[tuple[list[int], list[Optional[str]], list[list[dict[str, Any]]]]]:
    """在拍 ``start_beat..D`` 内找切门数最少的可行门序列 + 路由。

    返回 ``(states, switch_actions, paths)``；找不到返回 None。
    """
    t0 = problem.start_beat
    n_beats = D - t0 + 1
    init_bits = _gate_bits(problem.gates, problem.gate_closed)

    def dfs(t: int, gstate: int, used_switches: int, need_exact: int,
            states: list[int], actions: list[Optional[str]]) -> Optional[
                tuple[list[int], list[Optional[str]], list[list[dict[str, Any]]]]]:
        remaining = D - t + 1
        if used_switches > need_exact or used_switches + remaining < need_exact:
            return None
        if t > D:
            if used_switches != need_exact:
                return None
            seq_states = tuple(states)
            # 便宜剪枝：每队独立可达（忽略道路容量）。
            for team in problem.teams:
                if not _team_reachable_ignoring_capacity(
                        problem, team, D, seq_states, flood_cache):
                    return None
            paths = _route_for_states(problem, D, seq_states, flood_cache)
            if paths is None:
                return None
            return list(seq_states), list(actions), paths

        for ng, edge, cost in _gate_choices(problem, t, gstate):
            states.append(ng)
            actions.append(edge)
            found = dfs(t + 1, ng, used_switches + cost, need_exact, states, actions)
            if found is not None:
                return found
            states.pop()
            actions.pop()
        return None

    # 按切门数从少到多枚举；同一切门数内 DFS 字典序给出确定性同分解。
    for k in range(0, n_beats + 1):
        found = dfs(t0, init_bits, 0, k, [], [])
        if found is not None:
            return found
    return None


# --------------------------------------------------------------------------- 主入口
def solve_drill(problem: DrillProblem,
                already_entered: Optional[list[dict[str, Any]]] = None) -> DrillPlanResult:
    """求解一个演练的最优逐拍方案。

    ``already_entered`` 给出已在已执行前缀入所的队伍信息
    ``[{"team_id", "beat", "size"}]``，仅用于汇总最后入所拍号。
    """
    history = already_entered or []
    hist_last = max((h["beat"] for h in history), default=None)

    # 1) 名额硬约束：已占 + 在场队伍人数不得超过容量。
    active_people = sum(t.size for t in problem.teams)
    if problem.occupied + active_people > problem.capacity:
        return DrillPlanResult(
            False,
            f"避难点容量不足：已占用 {problem.occupied} 人，在场队伍共 {active_people} 人，"
            f"超过容量 {problem.capacity} 人",
            hist_last, None, 0, [])

    # 2) 道路图乐观可达性：任何队伍在剩余拍数内都不可能走到避难 -> 无解。
    horizon_beats = len(problem.beats) - problem.start_beat
    lower_last = problem.start_beat  # 最早可能的新入所拍下界
    for team in problem.teams:
        dist = _road_distance(problem, team.cell, problem.shelter)
        if dist is None:
            return DrillPlanResult(
                False, f"队伍 {team.team_id} 的当前格 {list(team.cell)} 与避难点 "
                       f"{list(problem.shelter)} 之间没有登记道路连通",
                hist_last, None, 0, [])
        # dist=0：当拍等待即可入所；dist>=1：最快 dist-1 拍后到达并当拍入所。
        earliest_entry = problem.start_beat + (0 if dist == 0 else dist - 1)
        lower_last = max(lower_last, earliest_entry)
        if dist > horizon_beats:
            return DrillPlanResult(
                False, f"队伍 {team.team_id} 沿登记道路到避难点至少需要 {dist} 段路，"
                       f"剩余只有 {horizon_beats} 拍，来不及在给定拍数内入所",
                hist_last, None, 0, [])

    flood_cache: dict[tuple[int, int], frozenset[Cell]] = {}
    all_cells = _all_cells(problem.width, problem.height)

    # 2.5) 第一拍必要条件：每支队伍的出发格必须在“本拍某种合法门动作后的门态”
    #      下干燥（等待/移动都要求出发格干燥）。若任何队伍在所有合法首拍门态下
    #      出发格都被淹，则任何方案都无法迈出第一拍，直接无解——同时避免门序列
    #      枚举在注定失败的前缀上爆炸。
    init_bits = _gate_bits(problem.gates, problem.gate_closed)
    first_choices = _gate_choices(problem, problem.start_beat, init_bits)
    for team in problem.teams:
        first_ok = False
        for ng, _edge, _cost in first_choices:
            dry0 = all_cells - _flooded(problem, problem.start_beat, ng, flood_cache)
            if team.cell in dry0:
                first_ok = True
                break
        if not first_ok:
            return DrillPlanResult(
                False,
                f"第 {problem.start_beat} 拍水位 {problem.beats[problem.start_beat].water_level} 下，"
                f"队伍 {team.team_id} 的出发格 {list(team.cell)} 在本拍所有合法门态"
                f"（含检修限制）中都被淹，队伍当拍无法等待或移动",
                hist_last, None, 0, [])

    # 3) 宽松全局快判：所有可操作门在每拍都关（淹水最小的乐观 schedule，
    #    不考虑逐拍切换限制）。若连它都无法路由，则任何合法门序列都无解。
    all_closed_bits = _gate_bits(problem.gates, {e: True for e in problem.gates})
    all_closed_states = [all_closed_bits] * (len(problem.beats) - problem.start_beat)
    if _route_for_states(problem, len(problem.beats) - 1,
                         all_closed_states, flood_cache) is None:
        return DrillPlanResult(
            False, "在现有水位/检修条件下，即使把全部可操作堤门始终关闭，"
                   "也无法让所有队伍在给定拍数内沿干燥道路到达避难点",
            hist_last, None, 0, [])

    # 4) 外层按“最后入所拍 D”从最早可行拍递增；内层按切门数递增。
    chosen: Optional[tuple[int, list[int], list[Optional[str]], list[list[dict[str, Any]]]]] = None
    for D in range(max(problem.start_beat, lower_last), len(problem.beats)):
        found = _find_for_deadline(problem, D, flood_cache)
        if found is not None:
            states, actions, paths = found
            chosen = (D, states, actions, paths)
            break

    if chosen is None:
        return DrillPlanResult(
            False, "不存在满足全部约束（干燥格、道路容量、每拍至多切一门、检修安排）的疏散方案",
            hist_last, None, 0, [])

    D, states, actions, paths = chosen

    # 5) 还原成逐拍指令（覆盖 start_beat..H-1；最后入所之后为无动作尾拍）。
    instructions: list[BeatPlan] = []
    entry_beat_by_team: dict[str, int] = {}
    actions_by_beat_team: dict[int, dict[str, dict[str, Any]]] = {}
    for team, path in zip(problem.teams, paths):
        entry_beat = path[-1]["beat"]
        entry_beat_by_team[team.team_id] = entry_beat
        for act in path:
            actions_by_beat_team.setdefault(act["beat"], {})[team.team_id] = act

    new_last = max(entry_beat_by_team.values()) if entry_beat_by_team else problem.start_beat
    switch_total = sum(1 for a in actions if a is not None)

    for t in range(problem.start_beat, len(problem.beats)):
        rel = t - problem.start_beat
        gstate_after = states[rel] if t <= D else states[-1]
        switch_edge = actions[rel] if t <= D else None
        bp = BeatPlan(beat=t)

        if switch_edge is not None:
            j = problem.gates.index(switch_edge)
            if t == problem.start_beat:
                before = bool(problem.gate_closed.get(switch_edge, False))
            else:
                before = bool((states[rel - 1] >> j) & 1)
            after = bool((gstate_after >> j) & 1)
            bp.gate_switch = {
                "edge": switch_edge,
                "from_closed": before,
                "to_closed": after,
            }

        flooded = _flooded(problem, t, gstate_after, flood_cache)
        bp.flooded_cells = _cells_sorted(flooded)
        bp.gate_states_after = [
            {"edge": e, "closed": bool((gstate_after >> j) & 1)}
            for j, e in enumerate(problem.gates)
        ]

        beat_acts = actions_by_beat_team.get(t, {})
        for team in problem.teams:
            act = beat_acts.get(team.team_id)
            if act is None:
                continue
            if act["kind"] == "move":
                bp.moves.append({
                    "team_id": team.team_id,
                    "from": list(act["from"]),
                    "to": list(act["to"]),
                    "road": act["road"],
                })
            else:
                bp.waits.append({"team_id": team.team_id, "cell": list(act["cell"])})
            if act.get("entry"):
                bp.entries.append({
                    "team_id": team.team_id,
                    "cell": list(problem.shelter),
                    "size": team.size,
                    "beat": t,
                })
        instructions.append(bp)

    overall_last = max(hist_last if hist_last is not None else problem.start_beat, new_last)
    return DrillPlanResult(
        feasible=True,
        reason=None,
        last_entry_beat=overall_last,
        new_last_entry_beat=new_last,
        switch_count=switch_total,
        instructions=instructions,
    )

"""蓄排实验纯领域逻辑（不碰 HTTP / SQLite）。

题设模型
========
* 老师从一张**冻结图**里选出一组参与蓄水的格和它们之间的联通阀；实验区与海、
  未选格完全隔绝。选中的格之间**只有登记为阀且处于开启状态的边**可以过水，
  其余相邻关系一律视为封死。
* 每格底高取自冻结图；实验另设统一的整数最高水面 ``max_surface``，必须严格
  高于所有选中格的底高。任何连通水体的水面都不得超过它。
* 格面积为单位面积。连通水体平衡时共享水面 ``level``：格内水量为
  ``max(0, level - base)``；水面未到格底时该格为空。
* 连通水体内各来源（示踪颜色）均匀混合；量杯单独混匀。水量与容量同为整数单位。
* 开立时按冻结图给出的初始阀态达到平衡，水面超上限即拒绝开立。

一步之内的顺序
==============
1. 若干阀开闭**一起生效**（同一边多次给出时最后一个胜出）；
2. 按变更后的阀态重算连通水体：关阀把水体切开时各格保留变更前自己的水量与
   各来源份额；开阀合并水体时水面重新平衡、来源重新混匀；
3. 所有泵送请求统一按 **阀变更后、泵送前** 的水量和水源比例计算（本步新泵入的
   水不能供本步继续取出）；
4. 校验泵送条件（同水体格不能互泵、量杯不能泵向自身、任一吸口高度的累计取水
   不得超过“水面降到该高度可释放的水量”、量杯取水不超过原有水量），任一不
   成立整步不生效（服务层因此不会落库阀态）；
5. 扣除/加入水量后再次平衡每个水体，核对最高水面与各杯容量；
6. 全程精确分数（:class:`fractions.Fraction`），每个来源的水量严格守恒。

分数在 JSON 里以 ``"n"``（整数）或 ``"n/d"``（最简分数）字符串表示。
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from fractions import Fraction
from typing import Any, Optional, Sequence

from .errors import StateError, ValidationError

Cell = tuple[int, int]

KIND_CELL = "cell"
KIND_CUP = "cup"


# --------------------------------------------------------------------------- 精确分数
def frac_str(value: Fraction) -> str:
    """把 Fraction 序列化成精确、可复用的字符串（整数不带分母）。"""
    value = Fraction(value)
    if value.denominator == 1:
        return str(value.numerator)
    return f"{value.numerator}/{value.denominator}"


def parse_frac(value: Any) -> Fraction:
    """解析 :func:`frac_str` 的输出（也接受整数与 Fraction；拒绝浮点，避免精度流失）。"""
    if isinstance(value, bool):
        raise ValidationError(f"水量必须是整数或分数: {value!r}")
    if isinstance(value, Fraction):
        return value
    if isinstance(value, int):
        return Fraction(value)
    if isinstance(value, str):
        try:
            return Fraction(value)
        except (ValueError, ZeroDivisionError):
            raise ValidationError(f"水量分数格式不合法: {value!r}")
    raise ValidationError(f"水量必须是整数或分数字符串: {value!r}")


def nonneg_int(value: Any, what: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ValidationError(f"{what}必须是非负整数: {value!r}")
    return value


def pos_int(value: Any, what: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise ValidationError(f"{what}必须是正整数: {value!r}")
    return value


# --------------------------------------------------------------------------- 数据模型
@dataclass
class CupSpec:
    cup_id: str
    capacity: int                                              # 整数容量
    contents: dict[str, Fraction] = field(default_factory=dict)  # 来源 -> 水量

    @property
    def total(self) -> Fraction:
        return sum(self.contents.values(), Fraction(0))


@dataclass
class StorageSpec:
    """一次实验的不可变配置（开立时冻结图 + 选格/阀 + 量杯 + 上限）。"""

    version: int
    cells: tuple[Cell, ...]
    bases: dict[Cell, int]                 # 选中格底高（来自冻结图）
    valves: tuple[str, ...]                # 选中的阀 edge key（有序去重）
    valve_ends: dict[str, tuple[Cell, Cell]]
    initial_closed: dict[str, bool]        # 阀的初始开闭（冻结图快照）
    max_surface: int
    cups: dict[str, CupSpec]


# 内存态：{"valves": {edge: bool}, "cells": {"x,y": {"base": int,
#   "volume": Fraction, "sources": {来源: Fraction}}}, "cups": {id: {...}}}
State = dict[str, Any]


def _cell_key(c: Cell) -> str:
    return f"{c[0]},{c[1]}"


def _edge_key(a: Cell, b: Cell) -> str:
    left, right = sorted((a, b))
    return f"{left[0]},{left[1]}|{right[0]},{right[1]}"


def _norm_sources(raw: Any) -> dict[str, Fraction]:
    """把 ``{"来源": 水量}`` 规范成精确 Fraction；省略 0 值来源。"""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValidationError("来源水量必须是 {来源: 水量} 映射")
    out: dict[str, Fraction] = {}
    for src, amount in raw.items():
        if not isinstance(src, str) or not src.strip():
            raise ValidationError(f"来源名称必须是非空字符串: {src!r}")
        val = parse_frac(amount)
        if val < 0:
            raise ValidationError(f"来源 {src} 的水量不能为负: {amount!r}")
        if val != 0:
            out[src.strip()] = val
    return out


def initial_sources(raw: Any, what: str) -> dict[str, Fraction]:
    """开立时的初始水量：题设要求各来源为**非负整数**（拒绝分数/浮点）。"""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValidationError(f"{what}必须是 {{来源: 非负整数水量}} 映射")
    out: dict[str, Fraction] = {}
    for src, amount in raw.items():
        if not isinstance(src, str) or not src.strip():
            raise ValidationError(f"来源名称必须是非空字符串: {src!r}")
        if not isinstance(amount, int) or isinstance(amount, bool) or amount < 0:
            raise ValidationError(
                f"{what}中来源 {src!r} 的初始水量必须是非负整数: {amount!r}")
        if amount:
            out[src.strip()] = Fraction(amount)
    return out


def _add_sources(dst: dict[str, Fraction], src: dict[str, Fraction],
                 factor: Fraction = Fraction(1)) -> None:
    for name, amount in src.items():
        value = amount * factor
        if value == 0:
            continue
        new = dst.get(name, Fraction(0)) + value
        if new == 0:
            dst.pop(name, None)
        else:
            dst[name] = new


def _scale_sources(src: dict[str, Fraction], factor: Fraction) -> dict[str, Fraction]:
    out: dict[str, Fraction] = {}
    _add_sources(out, src, factor)
    return out


# --------------------------------------------------------------------------- 连通水体
def _valve_blocked_edges(spec: StorageSpec, state: State) -> set[str]:
    """当前被关阀封住的边。未选中的相邻关系一律封死，只有开阀是通水口。"""
    blocked: set[str] = set(spec.valves)
    for edge in spec.valves:
        if not state["valves"].get(edge, False):
            blocked.discard(edge)
    return blocked


def _components(spec: StorageSpec, state: State) -> list[list[Cell]]:
    """按当前阀态把选中的格分成连通水体（只经开启的阀边相连）。"""
    blocked = _valve_blocked_edges(spec, state)
    selected = set(spec.cells)
    seen: set[Cell] = set()
    comps: list[list[Cell]] = []
    for start in spec.cells:
        if start in seen:
            continue
        comp: list[Cell] = []
        queue: deque[Cell] = deque([start])
        seen.add(start)
        while queue:
            c = queue.popleft()
            comp.append(c)
            for nb in ((c[0] + 1, c[1]), (c[0] - 1, c[1]),
                       (c[0], c[1] + 1), (c[0], c[1] - 1)):
                if nb not in selected or nb in seen:
                    continue
                key = _edge_key(c, nb)
                if key in spec.valve_ends and key not in blocked:
                    seen.add(nb)
                    queue.append(nb)
        comps.append(sorted(comp))
    return comps


# --------------------------------------------------------------------------- 平衡与混匀
def level_for_total(bases: Sequence[int], total: Fraction) -> Fraction:
    """连通水体总量 ``total`` 下的平衡水面。底高可重复，按升序逐段抬升。"""
    ordered = sorted(bases)
    if not ordered:
        return Fraction(0)
    count = 0
    prev: Optional[int] = None
    remaining = Fraction(total)
    index = 0
    while index < len(ordered):
        base = ordered[index]
        if prev is not None:
            need = Fraction(count * (base - prev))
            if remaining < need:
                return Fraction(prev) + remaining / count
            remaining -= need
        while index < len(ordered) and ordered[index] == base:
            index += 1
            count += 1
        prev = base
    if count == 0:
        return Fraction(0)
    return Fraction(prev) + remaining / count


def _mix_of(cells: Sequence[Cell], state: State) -> tuple[Fraction, dict[str, Fraction]]:
    total = Fraction(0)
    mix: dict[str, Fraction] = {}
    for c in cells:
        entry = state["cells"][_cell_key(c)]
        total += entry["volume"]
        _add_sources(mix, entry["sources"])
    return total, mix


def _write_body(spec: StorageSpec, state: State, cells: Sequence[Cell],
                total: Fraction, sources: dict[str, Fraction],
                strict: bool = True) -> Fraction:
    """把水体按 total + 混合来源重新平衡写入各格，返回平衡水面。"""
    if total < 0:
        raise StateError("泵送使水体水量为负，该步不生效")
    for name, amount in sources.items():
        if amount < 0:
            raise StateError(f"来源 {name} 的水量变为负值，该步不生效")
    level = level_for_total([spec.bases[c] for c in cells], total)
    if strict and level > spec.max_surface:
        raise StateError(
            f"重新平衡后水体水面 {frac_str(level)} 超过实验最高水面 "
            f"{spec.max_surface}，该步不生效")
    share = total > 0
    ratio = {name: amount / total for name, amount in sources.items()} if share else {}
    for c in cells:
        vol = max(Fraction(0), level - spec.bases[c])
        cell_sources = _scale_sources(ratio, vol)
        state["cells"][_cell_key(c)] = {
            "base": spec.bases[c], "volume": vol, "sources": cell_sources,
        }
    return level


def _balance_all(spec: StorageSpec, state: State) -> None:
    """按当前阀态重算全部水体：切分时各格留住自己的水与份额，合并时重新混匀。"""
    for comp in _components(spec, state):
        total, mix = _mix_of(comp, state)
        _write_body(spec, state, comp, total, mix)


# --------------------------------------------------------------------------- 开立平衡
def build_initial_state(spec: StorageSpec,
                        cell_sources: dict[Cell, dict[str, Fraction]]) -> State:
    """开立时按初始阀态平衡；超最高水面则拒绝开立。"""
    for c in spec.cells:
        if spec.bases[c] >= spec.max_surface:
            raise ValidationError(
                f"实验最高水面 {spec.max_surface} 必须严格高于所有选中格底高，"
                f"格 {list(c)} 底高 {spec.bases[c]}")
    state: State = {
        "valves": {e: bool(spec.initial_closed.get(e, False)) for e in spec.valves},
        "cells": {},
        "cups": {cid: {"capacity": cup.capacity, "contents": dict(cup.contents)}
                 for cid, cup in spec.cups.items()},
    }
    for c in spec.cells:
        srcs = cell_sources.get(c, {})
        vol = sum(srcs.values(), Fraction(0))
        state["cells"][_cell_key(c)] = {
            "base": spec.bases[c], "volume": vol, "sources": srcs,
        }
    try:
        _balance_all(spec, state)
    except StateError as exc:
        raise ValidationError(str(exc))
    return state


# --------------------------------------------------------------------------- 状态序列化
def state_to_json(state: State) -> dict:
    """内存态 -> 可精确落库/返回的 JSON 结构（分数为字符串）。"""
    return {
        "valves": dict(state["valves"]),
        "cells": {
            key: {
                "base": entry["base"],
                "volume": frac_str(entry["volume"]),
                "sources": {s: frac_str(a) for s, a in entry["sources"].items()},
            }
            for key, entry in state["cells"].items()
        },
        "cups": {
            cid: {
                "capacity": cup["capacity"],
                "contents": {s: frac_str(a) for s, a in cup["contents"].items()},
            }
            for cid, cup in state["cups"].items()
        },
    }


def state_from_json(raw: dict) -> State:
    """JSON 结构 -> 内存态（分数换回 Fraction）。"""
    state: State = {
        "valves": {e: bool(v) for e, v in raw["valves"].items()},
        "cells": {},
        "cups": {},
    }
    for key, entry in raw["cells"].items():
        state["cells"][key] = {
            "base": int(entry["base"]),
            "volume": parse_frac(entry["volume"]),
            "sources": {s: parse_frac(a) for s, a in entry["sources"].items()},
        }
    for cid, cup in raw["cups"].items():
        state["cups"][cid] = {
            "capacity": int(cup["capacity"]),
            "contents": {s: parse_frac(a) for s, a in cup["contents"].items()},
        }
    return state


def cup_total(cup: dict) -> Fraction:
    return sum((parse_frac(a) for a in cup["contents"].values()), Fraction(0))


# --------------------------------------------------------------------------- 每一步
@dataclass
class Pump:
    src_kind: str
    src_id: Any            # Cell 或 cup_id
    dst_kind: str
    dst_id: Any
    amount: int


@dataclass
class Endpoint:
    kind: str
    ident: Any


def _coerce_cell_list(raw: Any) -> Cell:
    """HTTP 下格可能写作 "x,y" 字符串或 [x,y] 数组。"""
    if isinstance(raw, str):
        parts = raw.split(",")
        if len(parts) != 2:
            raise ValidationError(f"格键必须是 'x,y' 或 [x,y]: {raw!r}")
        try:
            return (int(parts[0]), int(parts[1]))
        except ValueError:
            raise ValidationError(f"格键坐标必须是整数: {raw!r}")
    if not isinstance(raw, (list, tuple)) or len(raw) != 2:
        raise ValidationError(f"格坐标必须是 'x,y' 或 [x,y]: {raw!r}")
    x, y = raw
    if not isinstance(x, int) or isinstance(x, bool) or not isinstance(y, int) or isinstance(y, bool):
        raise ValidationError(f"格坐标必须是整数: {raw!r}")
    return (x, y)


def _coerce_endpoint(raw: Any, what: str) -> Endpoint:
    if not isinstance(raw, dict):
        raise ValidationError(f"{what} 必须是 {{\"cell\": [x,y]}} 或 {{\"cup\": \"C1\"}}")
    cell = raw.get("cell")
    cup = raw.get("cup")
    if cell is not None and cup is not None:
        raise ValidationError(f"{what} 不能同时给出 cell 与 cup")
    if cell is not None:
        return Endpoint(KIND_CELL, _coerce_cell_list(cell))
    if isinstance(cup, str) and cup.strip():
        return Endpoint(KIND_CUP, cup.strip())
    raise ValidationError(f"{what} 必须指定 cell 或 cup")


def _coerce_pump(raw: Any) -> Pump:
    if not isinstance(raw, dict):
        raise ValidationError("泵送请求必须是 {from, to, amount} 对象")
    src = _coerce_endpoint(raw.get("from"), "from")
    dst = _coerce_endpoint(raw.get("to"), "to")
    amount = pos_int(raw.get("amount"), "泵送水量 amount ")
    return Pump(src.kind, src.ident, dst.kind, dst.ident, amount)


def _coerce_valve_changes(raw: Any) -> dict[str, bool]:
    if raw is None:
        return {}
    if not isinstance(raw, list):
        raise ValidationError("valve changes 必须是 [{edge, closed}] 列表")
    final: dict[str, bool] = {}
    for i, ch in enumerate(raw):
        if not isinstance(ch, dict) or "edge" not in ch or "closed" not in ch:
            raise ValidationError(f"第 {i} 个阀改动必须是 {{edge, closed}}")
        edge = ch["edge"]
        if not isinstance(edge, str) or not edge.strip():
            raise ValidationError(f"第 {i} 个阀改动的 edge 必须是规范边键字符串")
        if not isinstance(ch["closed"], bool):
            raise ValidationError(f"第 {i} 个阀改动的 closed 必须是布尔值")
        final[edge.strip()] = ch["closed"]   # 同一边多次给出：最后一个胜出
    return final


def apply_step(spec: StorageSpec, state: State,
               valve_changes: Any, pumps_raw: Any) -> tuple[State, dict]:
    """在内存态上推进一步；任何条件不成立抛 StateError/ValidationError。

    返回 ``(新状态, 步骤结果摘要)``；调用方负责持久化。输入状态不会被修改。
    """
    changes = _coerce_valve_changes(valve_changes)
    for edge in changes:
        if edge not in spec.valves:
            raise ValidationError(f"边 {edge} 不是本实验登记的联通阀")
    reqs = [] if pumps_raw is None else pumps_raw
    if not isinstance(reqs, list):
        raise ValidationError("pumps 必须是 [{from, to, amount}] 列表")
    pumps = [_coerce_pump(p) for p in reqs]
    # 深拷贝（Fraction 不可变，逐格复制即可）
    new: State = {
        "valves": dict(state["valves"]),
        "cells": {k: {"base": e["base"], "volume": e["volume"],
                      "sources": dict(e["sources"])}
                  for k, e in state["cells"].items()},
        "cups": {cid: {"capacity": c["capacity"], "contents": dict(c["contents"])}
                 for cid, c in state["cups"].items()},
    }

    # 1) 阀的最终状态一起生效。
    new["valves"].update(changes)

    # 2) 阀变更后立即平衡/混匀：这就是“泵送前”的水量与来源比例。
    _balance_all(spec, new)

    comps = _components(spec, new)
    comp_of: dict[Cell, int] = {}
    pools: list[dict] = []
    for idx, comp in enumerate(comps):
        total, mix = _mix_of(comp, new)
        ratio = {s: a / total for s, a in mix.items()} if total > 0 else {}
        pools.append({
            "cells": comp, "total": total, "mix": mix, "ratio": ratio,
            "level": level_for_total([spec.bases[c] for c in comp], total),
            "volumes": {c: new["cells"][_cell_key(c)]["volume"] for c in comp},
        })
        for c in comp:
            comp_of[c] = idx

    def _check_endpoint(ep: Endpoint, what: str) -> None:
        if ep.kind == KIND_CELL:
            if ep.ident not in spec.bases:
                raise ValidationError(f"{what} 引用的格 {list(ep.ident)} 不在本实验选中格内")
        elif ep.ident not in new["cups"]:
            raise ValidationError(f"{what} 引用的量杯 {ep.ident!r} 未登记")

    # 3) 全部泵共用“阀变更后、泵送前”的快照：新泵入的水不能同一步再取出。
    body_reqs: dict[int, list[tuple[int, int]]] = {}
    cup_out: dict[str, int] = {}
    for p in pumps:
        _check_endpoint(Endpoint(p.src_kind, p.src_id), "泵送来源")
        _check_endpoint(Endpoint(p.dst_kind, p.dst_id), "泵送受水")
        if p.src_kind == KIND_CELL:
            base = spec.bases[p.src_id]
            body_reqs.setdefault(comp_of[p.src_id], []).append((base, p.amount))
            if p.dst_kind == KIND_CELL and comp_of[p.dst_id] == comp_of[p.src_id]:
                raise StateError(
                    f"同一连通水体内的格不能彼此泵送：{list(p.src_id)} -> {list(p.dst_id)}")
        else:
            cup_out[p.src_id] = cup_out.get(p.src_id, 0) + p.amount
            if p.dst_kind == KIND_CUP and p.dst_id == p.src_id:
                raise StateError(f"量杯 {p.src_id} 不能向自身泵送")

    # 吸口高度 = 取水格底高。对每个高度 h，取 h 及以上吸口的请求量之和，不能超过
    # 抽水前水面降到 h 可释放的水量。
    for idx, reqs_at in body_reqs.items():
        pool = pools[idx]
        level = pool["level"]
        for h in sorted({base for base, _amt in reqs_at}):
            lhs = Fraction(sum(amt for base, amt in reqs_at if base >= h))
            released = Fraction(0)
            for c in pool["cells"]:
                if spec.bases[c] >= h:
                    released += pool["volumes"][c]
                else:
                    gap = level - h
                    if gap > 0:
                        released += gap
            if lhs > released:
                raise StateError(
                    f"泵送超量：吸口高度 {h} 及以上的请求合计 {frac_str(lhs)}，"
                    f"但水面从 {frac_str(level)} 降到 {h} 只能释放 {frac_str(released)}")

    for cid, amount in cup_out.items():
        available = cup_total(new["cups"][cid])
        if Fraction(amount) > available:
            raise StateError(
                f"量杯 {cid} 取水合计 {amount} 超过泵送前杯中的水量 "
                f"{frac_str(available)}")

    # 4) 计算转移：每个水体/量杯取出时按各自的混合比例，受水方按来源记账。
    #     所有比例都取自“泵送前”快照：本步新泵入的水不能供本步继续取出。
    body_removed: dict[int, Fraction] = {}
    body_removed_sources: dict[int, dict[str, Fraction]] = {}
    body_added: dict[int, dict[str, Fraction]] = {}
    cup_added: dict[str, dict[str, Fraction]] = {}
    cup_ratio: dict[str, dict[str, Fraction]] = {}
    for cid, cup in new["cups"].items():
        tot = cup_total(cup)
        cup_ratio[cid] = ({s: a / tot for s, a in cup["contents"].items()}
                          if tot > 0 else {})
    pump_details: list[dict] = []
    for p in pumps:
        if p.src_kind == KIND_CELL:
            src_ratio = pools[comp_of[p.src_id]]["ratio"]
        else:
            src_ratio = cup_ratio[p.src_id]
        moved = _scale_sources(src_ratio, Fraction(p.amount))
        if p.src_kind == KIND_CELL:
            key = comp_of[p.src_id]
            body_removed[key] = body_removed.get(key, Fraction(0)) + p.amount
            _add_sources(body_removed_sources.setdefault(key, {}), moved)
        else:
            _add_sources(new["cups"][p.src_id]["contents"], moved, Fraction(-1))
        if p.dst_kind == KIND_CELL:
            _add_sources(body_added.setdefault(comp_of[p.dst_id], {}), moved)
        else:
            _add_sources(cup_added.setdefault(p.dst_id, {}), moved)
        pump_details.append({
            "from": _endpoint_json(p.src_kind, p.src_id),
            "to": _endpoint_json(p.dst_kind, p.dst_id),
            "amount": p.amount,
            "sources": {s: frac_str(a) for s, a in moved.items()},
        })

    # 5) 受水后的重新平衡 + 混匀，并核对最高水面。
    for idx, pool in enumerate(pools):
        removed = body_removed.get(idx, Fraction(0))
        present = dict(pool["mix"])
        _add_sources(present, body_removed_sources.get(idx, {}), Fraction(-1))
        _add_sources(present, body_added.get(idx, {}))
        total2 = pool["total"] - removed
        for entry in body_added.get(idx, {}).values():
            total2 += entry
        _write_body(spec, new, pool["cells"], total2, present)

    # 6) 量杯：单独混匀，核对容量。
    for cid, cup in new["cups"].items():
        _add_sources(cup["contents"], cup_added.get(cid, {}))
        total = cup_total(cup)
        if total > cup["capacity"]:
            raise StateError(
                f"量杯 {cid} 泵入后水量 {frac_str(total)} 超过容量 {cup['capacity']}，"
                "该步不生效")

    summary = {
        "valve_changes": [{"edge": e, "closed": c} for e, c in changes.items()],
        "pumps": pump_details,
        "components": [
            {
                "cells": [list(c) for c in pool["cells"]],
                "level": frac_str(level_for_total(
                    [spec.bases[c] for c in pool["cells"]],
                    sum((new["cells"][_cell_key(c)]["volume"]
                         for c in pool["cells"]), Fraction(0)))),
                "total": frac_str(sum((new["cells"][_cell_key(c)]["volume"]
                                       for c in pool["cells"]), Fraction(0))),
            }
            for pool in pools
        ],
    }
    return new, summary


def _endpoint_json(kind: str, ident: Any) -> dict:
    if kind == KIND_CELL:
        return {"cell": [ident[0], ident[1]]}
    return {"cup": ident}


def canonical_request(valve_changes: Any, pumps_raw: Any) -> dict:
    """把一步请求规范化成可比较、可落库的 JSON 结构（用于幂等重放判定）。"""
    changes = _coerce_valve_changes(valve_changes)
    reqs = [] if pumps_raw is None else pumps_raw
    if not isinstance(reqs, list):
        raise ValidationError("pumps 必须是 [{from, to, amount}] 列表")
    canon_pumps: list[dict] = []
    for p in reqs:
        pump = _coerce_pump(p)
        canon_pumps.append({
            "from": _endpoint_json(pump.src_kind, pump.src_id),
            "to": _endpoint_json(pump.dst_kind, pump.dst_id),
            "amount": pump.amount,
        })
    return {
        "valve_changes": [{"edge": e, "closed": c} for e, c in changes.items()],
        "pumps": canon_pumps,
    }


def canonical_from_json(raw: dict) -> dict:
    """把落库的规范请求还原成同一结构（边顺序固定）。"""
    changes = [{"edge": c["edge"], "closed": bool(c["closed"])}
               for c in raw.get("valve_changes", [])]
    pumps = []
    for p in raw.get("pumps", []):
        src = p["from"]
        dst = p["to"]
        pumps.append({"from": _endpoint_json_from(src), "to": _endpoint_json_from(dst),
                      "amount": int(p["amount"])})
    return {"valve_changes": changes, "pumps": pumps}


def _endpoint_json_from(raw: dict) -> dict:
    if "cup" in raw:
        return {"cup": raw["cup"]}
    return {"cell": [int(raw["cell"][0]), int(raw["cell"][1])]}


# --------------------------------------------------------------------------- 视图
def state_view(spec: StorageSpec, state: State) -> dict:
    """老师查询用：阀态、逐格水量、各杯水量，以及每个来源去了哪里。"""
    comps = _components(spec, state)
    comp_views = []
    for comp in comps:
        total = sum((state["cells"][_cell_key(c)]["volume"] for c in comp),
                    Fraction(0))
        level = level_for_total([spec.bases[c] for c in comp], total)
        mix: dict[str, Fraction] = {}
        for c in comp:
            _add_sources(mix, state["cells"][_cell_key(c)]["sources"])
        comp_views.append({
            "cells": [list(c) for c in comp],
            "level": frac_str(level),
            "volume": frac_str(total),
            "sources": {s: frac_str(a) for s, a in mix.items()},
        })
    cell_views = {}
    for c in spec.cells:
        entry = state["cells"][_cell_key(c)]
        cell_views[f"{c[0]},{c[1]}"] = {
            "base": entry["base"],
            "volume": frac_str(entry["volume"]),
            "sources": {s: frac_str(a) for s, a in entry["sources"].items()},
        }
    cup_views = {}
    for cid, cup in state["cups"].items():
        cup_views[cid] = {
            "capacity": cup["capacity"],
            "volume": frac_str(cup_total(cup)),
            "contents": {s: frac_str(a) for s, a in cup["contents"].items()},
        }
    return {
        "version": spec.version,
        "max_surface": spec.max_surface,
        "valves": {e: bool(state["valves"].get(e, False)) for e in spec.valves},
        "cells": cell_views,
        "cups": cup_views,
        "components": comp_views,
    }


def spec_to_json(spec: StorageSpec) -> dict:
    return {
        "version": spec.version,
        "cells": [list(c) for c in spec.cells],
        "bases": {f"{c[0]},{c[1]}": spec.bases[c] for c in spec.cells},
        "valves": list(spec.valves),
        "valve_ends": {e: [list(a), list(b)] for e, (a, b) in spec.valve_ends.items()},
        "initial_closed": dict(spec.initial_closed),
        "max_surface": spec.max_surface,
        "cups": {cid: {"capacity": cup.capacity} for cid, cup in spec.cups.items()},
    }


def spec_from_json(raw: dict) -> StorageSpec:
    cells = tuple((int(c[0]), int(c[1])) for c in raw["cells"])
    bases = {tuple(int(p) for p in key.split(",")): int(v)
             for key, v in raw["bases"].items()}
    valve_ends = {}
    for e, ends in raw["valve_ends"].items():
        a = tuple(int(v) for v in ends[0])
        b = tuple(int(v) for v in ends[1])
        valve_ends[e] = (a, b)
    cups = {
        cid: CupSpec(cup_id=cid, capacity=int(cup["capacity"]),
                     contents={s: parse_frac(a)
                               for s, a in (cup.get("contents") or {}).items()})
        for cid, cup in raw["cups"].items()
    }
    return StorageSpec(
        version=int(raw["version"]), cells=cells, bases=bases,
        valves=tuple(raw["valves"]), valve_ends=valve_ends,
        initial_closed={e: bool(v) for e, v in raw["initial_closed"].items()},
        max_surface=int(raw["max_surface"]), cups=cups,
    )

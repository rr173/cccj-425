"""沙盘主服务。

职责总览
========
* 地图管理：工作图（高程 + 堤门）、一份改图内多次修改按最后操作生效、冻结版本快照；
* 保单管理：绑定冻结参照版，关注格与关注水位，保单之间允许相交；
* 理赔凭据：按申请时固定的参照版 + 一次水位，校验“确切被淹关注格”；
* 计费去重：去重键 ``(保单, 水位, 格)``，同一保单一次涨水的同一格只可能实付一次；
* 分片出款：每个可付格一条独立操作号 ``OP-n``（全局单调、可比对），出款台幂等；
* 并发语义：等待台端结果期间，无交集的理赔可并行付款；有交集的非相交部分先付、
  相交部分排队，旧申请确定后按 FIFO 唤醒；
* 可重启：全部状态落 SQLite；重启后自动与出款台对账，inflight 指令不会重复出款。
"""

from __future__ import annotations

import json
import sqlite3
import threading
from dataclasses import asdict
from datetime import datetime, timezone
from fractions import Fraction
from typing import Any, Iterable, Optional, Sequence

from .errors import FloodSandboxError, NotFoundError, PlatformError, StateError, ValidationError
from .geometry import compute_flooded, edge_key, normalize_cell, normalize_edge
from .platform import FAILED, INFLIGHT, SUCCESS, PayoutPlatform
from .storage import (
    CupSpec,
    StorageSpec,
    apply_step,
    build_initial_state,
    canonical_from_json,
    canonical_request,
    initial_sources,
    nonneg_int,
    pos_int,
    spec_from_json,
    spec_to_json,
    state_from_json,
    state_to_json,
    state_view,
)
from .drill import (
    MAX_BEATS as DRILL_MAX_BEATS,
    MAX_GRID_SIZE as DRILL_MAX_GRID,
    MAX_OPERABLE_GATES as DRILL_MAX_GATES,
    MAX_TEAMS as DRILL_MAX_TEAMS,
    DrillBeat,
    DrillProblem,
    DrillTeam,
    coerce_edge_key,
    solve_drill,
)
from .handoff import HandoffMixin

# 租约状态：held=某个申请持有计费权（可能正在等待台端结果）；paid=已实付，终态
LEASE_HELD = "held"
LEASE_PAID = "paid"

# 理赔-格状态
CELL_WAITING = "waiting"      # 与尚未确定的旧申请相交，排队中
CELL_PAYABLE = "payable"      # 已具备出款条件，等待派发
CELL_INFLIGHT = "inflight"    # 操作号已送出款台，等待台端结果
CELL_PAID = "paid"            # 已实际支付
CELL_FAILED = "failed"        # 台端明确拒绝
CELL_CANCELLED = "cancelled"  # 申请被撤回 / 更正移除
CELL_PAID_ELSEWHERE = "paid_elsewhere"  # 该格已在同一保单同一水位的另一申请中实付

# 理赔整体状态（由各格状态汇总）
CLAIM_REVIEW = "review"          # 仍有格在等待或派发中
CLAIM_PAID = "paid"              # 全部格已实付（含在别的申请里实付的情况）
CLAIM_REJECTED = "rejected"      # 全部格被台端拒绝
CLAIM_WITHDRAWN = "withdrawn"    # 全部格撤回
CLAIM_CLOSED = "closed"          # 混合终态（部分拒绝/撤回，部分支付）

OPEN_CELL_STATES = (CELL_WAITING, CELL_PAYABLE, CELL_INFLIGHT)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _cell_str(cell: tuple[int, int]) -> str:
    return f"{cell[0]},{cell[1]}"


def _parse_cell(text: str) -> tuple[int, int]:
    x, y = text.split(",")
    return (int(x), int(y))


def _coerce_cell(raw: Any) -> tuple[int, int]:
    """接受 [x, y] 序列（进程内调用）或 "x,y" 字符串（HTTP JSON 键）。"""
    if isinstance(raw, str):
        parts = raw.split(",")
        if len(parts) != 2:
            raise ValidationError(f"格键必须是 'x,y' 形式: {raw!r}")
        try:
            return (int(parts[0]), int(parts[1]))
        except ValueError:
            raise ValidationError(f"格键必须是整数坐标: {raw!r}")
    return normalize_cell(raw)


class FloodService(HandoffMixin):
    """积水沙盘 + 保险练习的全部领域逻辑。线程安全（进程内一把可重入锁）。"""

    def __init__(self, db_path: str, platform: PayoutPlatform, console_client=None):
        self.db_path = db_path
        self.platform = platform
        # 课堂堤门交接演示的独立模拟控制台客户端；None 表示本服务未配置控制台
        # （交接相关接口会给出明确的 503/配置提示，其余功能不受影响）。
        self.console = console_client
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._init_schema()
        self._init_handoff_schema()
        self._conn.commit()
        # 重启恢复：所有 inflight 指令与出款台对账；台端宕机则留待下一次 reconcile。
        self.reconcile()
        # 堤门交接侧同样在启动时对账：续推待确认交接/未送达指令、核对控制台结果。
        # 控制台不可达时报告 console_down 并安全跳过，不影响沙盘其余功能启动。
        self.reconcile_handoffs()

    # ================================================================ 存储骨架
    def _init_schema(self) -> None:
        c = self._conn
        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS working_map (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                width INTEGER NOT NULL,
                height INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS working_elevations (
                cell TEXT PRIMARY KEY,
                elevation INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS gates (
                edge TEXT PRIMARY KEY,
                closed INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS versions (
                version INTEGER PRIMARY KEY,
                width INTEGER NOT NULL,
                height INTEGER NOT NULL,
                elevations_json TEXT NOT NULL,
                gates_json TEXT NOT NULL,
                note TEXT,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS policies (
                policy_id TEXT PRIMARY KEY,
                version INTEGER NOT NULL,
                water_level INTEGER NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS policy_cells (
                policy_id TEXT NOT NULL,
                cell TEXT NOT NULL,
                amount INTEGER NOT NULL,
                PRIMARY KEY (policy_id, cell)
            );
            CREATE TABLE IF NOT EXISTS claims (
                claim_id TEXT PRIMARY KEY,
                policy_id TEXT NOT NULL,
                water_level INTEGER NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS claim_cells (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                claim_id TEXT NOT NULL,
                cell TEXT NOT NULL,
                amount INTEGER NOT NULL,
                state TEXT NOT NULL,
                op_id TEXT,
                detail TEXT,
                UNIQUE (claim_id, cell)
            );
            CREATE TABLE IF NOT EXISTS leases (
                policy_id TEXT NOT NULL,
                water_level INTEGER NOT NULL,
                cell TEXT NOT NULL,
                state TEXT NOT NULL,
                claim_id TEXT NOT NULL,
                op_id TEXT,
                paid_amount INTEGER,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (policy_id, water_level, cell)
            );
            CREATE TABLE IF NOT EXISTS operations (
                op_id TEXT PRIMARY KEY,
                claim_id TEXT NOT NULL,
                policy_id TEXT NOT NULL,
                cell TEXT NOT NULL,
                amount INTEGER NOT NULL,
                status TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            -- ============================================================ 演练调度
            CREATE TABLE IF NOT EXISTS drills (
                drill_id TEXT PRIMARY KEY,
                name TEXT,
                version INTEGER NOT NULL,
                width INTEGER NOT NULL,
                height INTEGER NOT NULL,
                roads_json TEXT NOT NULL,
                teams_config_json TEXT NOT NULL,
                shelter_cell TEXT NOT NULL,
                shelter_capacity INTEGER NOT NULL,
                gates_json TEXT NOT NULL,
                gate_initial_json TEXT NOT NULL,
                next_beat INTEGER NOT NULL DEFAULT 0,
                active_plan_id TEXT,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS drill_beats (
                drill_id TEXT NOT NULL,
                beat INTEGER NOT NULL,
                water_level INTEGER NOT NULL,
                maintenance_json TEXT NOT NULL,
                PRIMARY KEY (drill_id, beat)
            );
            CREATE TABLE IF NOT EXISTS drill_team_state (
                drill_id TEXT NOT NULL,
                team_id TEXT NOT NULL,
                size INTEGER NOT NULL,
                start_cell TEXT NOT NULL,
                cell TEXT NOT NULL,
                status TEXT NOT NULL,
                entered_beat INTEGER,
                PRIMARY KEY (drill_id, team_id)
            );
            CREATE TABLE IF NOT EXISTS drill_gate_state (
                drill_id TEXT NOT NULL,
                edge TEXT NOT NULL,
                closed INTEGER NOT NULL,
                PRIMARY KEY (drill_id, edge)
            );
            CREATE TABLE IF NOT EXISTS drill_plans (
                plan_id TEXT PRIMARY KEY,
                drill_id TEXT NOT NULL,
                seq INTEGER NOT NULL,
                start_beat INTEGER NOT NULL,
                end_beat INTEGER NOT NULL,
                status TEXT NOT NULL,
                feasible INTEGER NOT NULL,
                last_entry_beat INTEGER,
                new_last_entry_beat INTEGER,
                switch_count INTEGER NOT NULL,
                reason TEXT,
                instructions_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS drill_executions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                drill_id TEXT NOT NULL,
                plan_id TEXT NOT NULL,
                beat INTEGER NOT NULL,
                result_json TEXT NOT NULL,
                executed_at TEXT NOT NULL,
                UNIQUE (plan_id, beat)
            );
            CREATE TABLE IF NOT EXISTS drill_revisions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                drill_id TEXT NOT NULL,
                changes_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            -- ============================================================ 蓄排实验
            CREATE TABLE IF NOT EXISTS storage_experiments (
                experiment_id TEXT PRIMARY KEY,
                name TEXT,
                version INTEGER NOT NULL,
                spec_json TEXT NOT NULL,
                initial_state_json TEXT NOT NULL,
                current_state_json TEXT NOT NULL,
                next_step INTEGER NOT NULL DEFAULT 1,
                parent_experiment_id TEXT,
                parent_step INTEGER,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS storage_steps (
                experiment_id TEXT NOT NULL,
                step INTEGER NOT NULL,
                request_json TEXT,
                result_json TEXT NOT NULL,
                state_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY (experiment_id, step)
            );
            """
        )

    def close(self) -> None:
        with self._lock:
            if getattr(self, "_closed", False):
                return
            self._closed = True
            self._conn.commit()
            self._conn.close()

    # ------------------------------------------------------------------ 小工具
    def _next_id(self, counter: str, prefix: str) -> str:
        row = self._conn.execute(
            "SELECT value FROM meta WHERE key = ?", (counter,)
        ).fetchone()
        n = int(row["value"]) + 1 if row else 1
        self._conn.execute(
            "INSERT INTO meta(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (counter, str(n)),
        )
        return f"{prefix}-{n}"

    def _working_dims(self) -> tuple[int, int]:
        row = self._conn.execute("SELECT width, height FROM working_map WHERE id = 1").fetchone()
        if row is None:
            raise StateError("地图尚未初始化，请先调用 init_map")
        return row["width"], row["height"]

    def _in_bounds(self, cell: tuple[int, int], width: int, height: int) -> None:
        if not (0 <= cell[0] < width and 0 <= cell[1] < height):
            raise ValidationError(f"格 {cell} 越界（地图尺寸 {width}x{height}）")

    def _elevations_map(self, version_row: Optional[sqlite3.Row] = None) -> dict[tuple[int, int], int]:
        if version_row is not None:
            return {_parse_cell(k): v for k, v in json.loads(version_row["elevations_json"]).items()}
        return {
            _parse_cell(r["cell"]): r["elevation"]
            for r in self._conn.execute("SELECT cell, elevation FROM working_elevations")
        }

    def _closed_edges(self, version_row: Optional[sqlite3.Row] = None) -> set[str]:
        if version_row is not None:
            return set(json.loads(version_row["gates_json"]))
        return {
            r["edge"]
            for r in self._conn.execute("SELECT edge FROM gates WHERE closed = 1")
        }

    def _flood_on_working(self, water_level: int) -> set[tuple[int, int]]:
        width, height = self._working_dims()
        return compute_flooded(
            width, height,
            self._elevations_map(), water_level, self._closed_edges(),
        )

    def _flood_on_version(self, version: int, water_level: int) -> set[tuple[int, int]]:
        row = self._conn.execute("SELECT * FROM versions WHERE version = ?", (version,)).fetchone()
        if row is None:
            raise NotFoundError(f"冻结版 {version} 不存在")
        return compute_flooded(
            row["width"], row["height"],
            self._elevations_map(row), water_level, self._closed_edges(row),
        )

    # ================================================================ 地图管理
    def init_map(self, width: int, height: int, elevations: Optional[dict] = None) -> dict:
        """初始化（或整体重置）工作图。冻结版一旦存在则禁止重置，保证参照不可变。"""
        if not isinstance(width, int) or not isinstance(height, int) or width <= 0 or height <= 0:
            raise ValidationError("地图宽高必须是正整数")
        with self._lock:
            frozen = self._conn.execute("SELECT COUNT(*) AS n FROM versions").fetchone()["n"]
            if frozen:
                raise StateError("已有冻结版本，工作图不可整体重置（请使用 edit_map 增量修改）")
            self._conn.execute("DELETE FROM working_elevations")
            self._conn.execute("DELETE FROM gates")
            self._conn.execute("INSERT OR REPLACE INTO working_map(id, width, height) VALUES (1, ?, ?)",
                               (width, height))
            parsed: dict[tuple[int, int], int] = {}
            if elevations is not None and not isinstance(elevations, dict):
                raise ValidationError("elevations 必须是 格->高程 的映射（HTTP 下键用 'x,y' 字符串）")
            for raw_cell, elev in (elevations or {}).items():
                cell = _coerce_cell(raw_cell)
                self._in_bounds(cell, width, height)
                if not isinstance(elev, int) or isinstance(elev, bool):
                    raise ValidationError(f"格 {cell} 的高程必须是整数")
                parsed[cell] = elev
            self._conn.executemany(
                "INSERT INTO working_elevations(cell, elevation) VALUES (?, ?)",
                [(_cell_str(c), e) for c, e in parsed.items()],
            )
            self._conn.commit()
            return self.get_working_map()

    def edit_map(self, changes: Sequence[dict]) -> dict:
        """在一份改图内做多处修改，全部成功才生效；同类目标的最后一个操作胜出。

        支持的操作：
        * ``{"op": "set_elevation", "cell": [x,y], "elevation": n}``
        * ``{"op": "set_gate", "edge": [[x1,y1],[x2,y2]], "closed": true/false}``

        “堤门开闭可以在一份改图内多次修改，最终关系按最后一个操作”：
        先在内存里折叠整份改图，再一次性落库。
        """
        if not isinstance(changes, Sequence) or isinstance(changes, (str, bytes)):
            raise ValidationError("changes 必须是操作列表")
        width, height = self._working_dims()

        elev_todo: dict[tuple[int, int], int] = {}
        gate_todo: dict[str, bool] = {}
        for idx, ch in enumerate(changes):
            if not isinstance(ch, dict) or "op" not in ch:
                raise ValidationError(f"第 {idx} 个改动格式错误")
            op = ch["op"]
            if op == "set_elevation":
                cell = normalize_cell(ch["cell"])
                self._in_bounds(cell, width, height)
                elev = ch["elevation"]
                if not isinstance(elev, int) or isinstance(elev, bool):
                    raise ValidationError(f"格 {cell} 的高程必须是整数")
                elev_todo[cell] = elev  # 后写覆盖先写 -> 最后操作胜出
            elif op == "set_gate":
                left, right = normalize_edge(ch["edge"])
                self._in_bounds(left, width, height)
                self._in_bounds(right, width, height)
                closed = ch["closed"]
                if not isinstance(closed, bool):
                    raise ValidationError("堤门 closed 必须是布尔值")
                gate_todo[edge_key(left, right)] = closed  # 最后操作胜出
            else:
                raise ValidationError(f"未知改图操作: {op!r}")

        with self._lock:
            # 所有目标堤门必须事先登记；未登记的边不允许在改图里直接操作。
            for ekey in gate_todo:
                exists = self._conn.execute("SELECT 1 FROM gates WHERE edge = ?", (ekey,)).fetchone()
                if exists is None:
                    raise StateError(f"边 {ekey} 尚未登记堤门，请先 register_gate")
            for cell, elev in elev_todo.items():
                self._conn.execute(
                    "INSERT INTO working_elevations(cell, elevation) VALUES (?, ?) "
                    "ON CONFLICT(cell) DO UPDATE SET elevation = excluded.elevation",
                    (_cell_str(cell), elev),
                )
            for ekey, closed in gate_todo.items():
                self._conn.execute("UPDATE gates SET closed = ? WHERE edge = ?",
                                   (1 if closed else 0, ekey))
            self._conn.commit()
            return self.get_working_map()

    def register_gate(self, edge: Sequence[Sequence[int]]) -> dict:
        """登记一道堤门（默认关闭，即默认封住该边）。"""
        width, height = self._working_dims()
        left, right = normalize_edge(edge)
        self._in_bounds(left, width, height)
        self._in_bounds(right, width, height)
        ekey = edge_key(left, right)
        with self._lock:
            existing = self._conn.execute("SELECT * FROM gates WHERE edge = ?", (ekey,)).fetchone()
            if existing is not None:
                return {"edge": ekey, "closed": bool(existing["closed"])}
            self._conn.execute("INSERT INTO gates(edge, closed) VALUES (?, 1)", (ekey,))
            self._conn.commit()
            return {"edge": ekey, "closed": True}

    def freeze_version(self, note: Optional[str] = None) -> dict:
        """冻结一版地图（高程 + 全部关闭堤门边的快照），供保单固定参照。"""
        with self._lock:
            width, height = self._working_dims()
            elevations = {
                cell: elev for cell, elev in self._elevations_map().items()
            }
            closed = sorted(self._closed_edges())
            version = int(self._next_id("version_counter", "V").split("-")[1])
            self._conn.execute(
                "INSERT INTO versions(version, width, height, elevations_json, gates_json, note, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (version, width, height,
                 json.dumps({_cell_str(c): e for c, e in elevations.items()}, sort_keys=True),
                 json.dumps(closed), note, _utc_now()),
            )
            self._conn.commit()
            return self.get_version(version)

    def get_version(self, version: int) -> dict:
        row = self._conn.execute("SELECT * FROM versions WHERE version = ?", (version,)).fetchone()
        if row is None:
            raise NotFoundError(f"冻结版 {version} 不存在")
        return {
            "version": row["version"],
            "width": row["width"],
            "height": row["height"],
            "elevations": {_parse_cell(k): v for k, v in json.loads(row["elevations_json"]).items()},
            "closed_edges": json.loads(row["gates_json"]),
            "note": row["note"],
            "created_at": row["created_at"],
        }

    def list_versions(self) -> list[dict]:
        rows = self._conn.execute("SELECT version FROM versions ORDER BY version").fetchall()
        return [self.get_version(r["version"]) for r in rows]

    def get_working_map(self) -> dict:
        width, height = self._working_dims()
        return {
            "width": width,
            "height": height,
            "elevations": dict(sorted(self._elevations_map().items())),
            "gates": [
                {"edge": r["edge"], "closed": bool(r["closed"])}
                for r in self._conn.execute("SELECT edge, closed FROM gates ORDER BY edge")
            ],
        }

    def flood_working(self, water_level: int) -> dict:
        """在当前工作图上模拟淹水（沙盘演示用，不影响任何冻结版/保单）。"""
        if not isinstance(water_level, int) or isinstance(water_level, bool):
            raise ValidationError("水位必须是整数")
        with self._lock:
            flooded = self._flood_on_working(water_level)
            return {
                "water_level": water_level,
                "flooded_cells": sorted(flooded),
                "count": len(flooded),
            }

    # ================================================================ 保单管理
    def create_policy(
        self,
        cells: Sequence[Sequence[int]],
        version: int,
        water_level: int,
        amounts: Optional[dict] = None,
        default_amount: int = 100,
    ) -> dict:
        """登记保单：关注格集合 + 冻结参照版 + 关注水位。不同保单允许相交。"""
        if not isinstance(water_level, int) or isinstance(water_level, bool):
            raise ValidationError("关注水位必须是整数")
        if not isinstance(default_amount, int) or default_amount <= 0:
            raise ValidationError("默认保额必须是正整数")
        with self._lock:
            vrow = self._conn.execute("SELECT * FROM versions WHERE version = ?", (version,)).fetchone()
            if vrow is None:
                raise NotFoundError(f"冻结版 {version} 不存在")
            amounts = amounts or {}
            # HTTP 下金额映射的键是 "x,y" 字符串，进程内调用也接受 (x, y) 元组，统一转成规范串。
            norm_amounts = {_cell_str(_coerce_cell(k)): v for k, v in amounts.items()}
            parsed_amounts: dict[tuple[int, int], int] = {}
            seen: set[tuple[int, int]] = set()
            for raw in cells:
                cell = normalize_cell(raw)
                self._in_bounds(cell, vrow["width"], vrow["height"])
                if cell in seen:
                    raise ValidationError(f"关注格 {cell} 重复")
                seen.add(cell)
                raw_amt = norm_amounts.get(_cell_str(cell), default_amount)
                if not isinstance(raw_amt, int) or isinstance(raw_amt, bool) or raw_amt <= 0:
                    raise ValidationError(f"格 {cell} 的保额必须是正整数")
                parsed_amounts[cell] = raw_amt
            if not parsed_amounts:
                raise ValidationError("保单至少包含一个关注格")

            policy_id = self._next_id("policy_counter", "POL")
            self._conn.execute(
                "INSERT INTO policies(policy_id, version, water_level, created_at) VALUES (?, ?, ?, ?)",
                (policy_id, version, water_level, _utc_now()),
            )
            self._conn.executemany(
                "INSERT INTO policy_cells(policy_id, cell, amount) VALUES (?, ?, ?)",
                [(policy_id, _cell_str(c), a) for c, a in sorted(parsed_amounts.items())],
            )
            self._conn.commit()
            return self.get_policy(policy_id)

    def get_policy(self, policy_id: str) -> dict:
        prow = self._conn.execute("SELECT * FROM policies WHERE policy_id = ?", (policy_id,)).fetchone()
        if prow is None:
            raise NotFoundError(f"保单 {policy_id} 不存在")
        cells = {
            _parse_cell(r["cell"]): r["amount"]
            for r in self._conn.execute(
                "SELECT cell, amount FROM policy_cells WHERE policy_id = ? ORDER BY cell",
                (policy_id,),
            )
        }
        return {
            "policy_id": policy_id,
            "version": prow["version"],
            "water_level": prow["water_level"],
            "cells": cells,
            "created_at": prow["created_at"],
        }

    def list_policies(self) -> list[dict]:
        rows = self._conn.execute("SELECT policy_id FROM policies ORDER BY policy_id").fetchall()
        return [self.get_policy(r["policy_id"]) for r in rows]

    # ================================================================ 理赔申请
    def _load_policy(self, policy_id: str) -> sqlite3.Row:
        prow = self._conn.execute("SELECT * FROM policies WHERE policy_id = ?", (policy_id,)).fetchone()
        if prow is None:
            raise NotFoundError(f"保单 {policy_id} 不存在")
        return prow

    def submit_claim(
        self,
        policy_id: str,
        claimed_flooded: Sequence[Sequence[int]],
        water_level: Optional[int] = None,
    ) -> dict:
        """提交理赔。

        凭据固定三件套：保单的冻结参照版、一次水位、确切被淹关注格。
        服务在参照版上独立计算淹水集合，申请方声称的被淹格必须与
        “关注格 ∩ 实际被淹格”完全一致，否则明确拒绝受理。
        受理后每个可付格立即尝试分片出款；与未确定旧申请相交的格排队等待。
        """
        with self._lock:
            prow = self._load_policy(policy_id)
            if water_level is None:
                water_level = prow["water_level"]
            if not isinstance(water_level, int) or isinstance(water_level, bool):
                raise ValidationError("水位必须是整数")

            policy_cells = {
                _parse_cell(r["cell"]): r["amount"]
                for r in self._conn.execute(
                    "SELECT cell, amount FROM policy_cells WHERE policy_id = ?", (policy_id,)
                )
            }
            claimed = {normalize_cell(c) for c in claimed_flooded}
            unknown = claimed - set(policy_cells)
            if unknown:
                raise ValidationError(f"以下格不在保单 {policy_id} 的关注集合内: {sorted(unknown)}")

            # 凭据校验（参照版 + 本次水位）：
            # 申请声称被淹的每一格都必须 *确实* 在参照版上被淹（杜绝虚报干地骗保），
            # 且必须属于本保单关注格；允许只报被淹关注格的一个子集（分片申请），
            # 未申报的格留给后续申请，由去重租约保证同一格不会被重复计费。
            actual = self._flood_on_version(prow["version"], water_level)
            not_flooded = claimed - actual
            if not_flooded:
                raise ValidationError(
                    "理赔凭据与沙盘模型不符，以下关注格在参照版 "
                    f"V{prow['version']} 水位 {water_level} 下并未被淹，不能申报: "
                    f"{sorted(not_flooded)}；该版本下确切被淹关注格="
                    f"{sorted(set(policy_cells) & actual)}"
                )
            if not claimed:
                raise ValidationError("理赔至少要申报一个被淹关注格")

            claim_id = self._next_id("claim_counter", "CLM")
            self._conn.execute(
                "INSERT INTO claims(claim_id, policy_id, water_level, created_at) VALUES (?, ?, ?, ?)",
                (claim_id, policy_id, water_level, _utc_now()),
            )

            # 去重键 (policy_id, water_level, cell)：逐格决定持有、排队还是已在别处实付。
            ordered = sorted(claimed)
            for cell in ordered:
                amount = policy_cells[cell]
                lease = self._conn.execute(
                    "SELECT * FROM leases WHERE policy_id = ? AND water_level = ? AND cell = ?",
                    (policy_id, water_level, _cell_str(cell)),
                ).fetchone()
                existing_op: Optional[str] = None
                if lease is None:
                    state = CELL_PAYABLE
                    detail = None
                elif lease["state"] == LEASE_PAID:
                    state = CELL_PAID_ELSEWHERE
                    existing_op = lease["op_id"]
                    detail = f"已在理赔 {lease['claim_id']} 中实付（操作号 {lease['op_id']}），不重复计费"
                else:
                    state = CELL_WAITING
                    existing_op = lease["op_id"]
                    detail = f"等待理赔 {lease['claim_id']}（操作号 {lease['op_id']}）确定"
                self._conn.execute(
                    "INSERT INTO claim_cells(claim_id, cell, amount, state, op_id, detail)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    (claim_id, _cell_str(cell), amount, state, existing_op, detail),
                )
                if state == CELL_PAYABLE:
                    self._conn.execute(
                        "INSERT INTO leases(policy_id, water_level, cell, state, claim_id, updated_at)"
                        " VALUES (?, ?, ?, ?, ?, ?)",
                        (policy_id, water_level, _cell_str(cell),
                         LEASE_HELD, claim_id, _utc_now()),
                    )
            self._conn.commit()

            # 尽力派发；台端故障不影响受理，状态留在 payable/inflight，稍后 reconcile。
            self._dispatch_claim(claim_id)
            return self.get_claim(claim_id)

    # ------------------------------------------------------------ 出款与租约
    def _dispatch_claim(self, claim_id: str) -> None:
        """把该理赔所有 payable 格逐格派发出款台，每格一个独立操作号。"""
        rows = self._conn.execute(
            "SELECT * FROM claim_cells WHERE claim_id = ? AND state = ? ORDER BY id",
            (claim_id, CELL_PAYABLE),
        ).fetchall()
        for row in rows:
            op_id = self._next_id("op_counter", "OP")  # 全局单调、可比对
            amount = row["amount"]
            cell = row["cell"]
            self._conn.execute(
                "INSERT INTO operations(op_id, claim_id, policy_id, cell, amount, status, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (op_id, claim_id,
                 self._conn.execute("SELECT policy_id FROM claims WHERE claim_id = ?",
                                    (claim_id,)).fetchone()["policy_id"],
                 cell, amount, INFLIGHT, _utc_now()),
            )
            self._conn.execute(
                "UPDATE claim_cells SET state = ?, op_id = ?, detail = ? WHERE id = ?",
                (CELL_INFLIGHT, op_id, "已送出款台，等待结果", row["id"]),
            )
            self._conn.execute(
                "UPDATE leases SET state = ?, claim_id = ?, op_id = ?, updated_at = ?"
                " WHERE policy_id = (SELECT policy_id FROM claims WHERE claim_id = ?)"
                " AND water_level = (SELECT water_level FROM claims WHERE claim_id = ?) AND cell = ?",
                (LEASE_HELD, claim_id, op_id, _utc_now(), claim_id, claim_id, cell),
            )
            # 先落库再对外调用：任何故障下重启都能凭操作号找回同一笔指令。
            self._conn.commit()
            try:
                result = self.platform.submit(op_id, amount)
            except PlatformError as exc:
                self._conn.execute(
                    "UPDATE claim_cells SET detail = ? WHERE id = ?",
                    (f"台端通信故障，已挂起待对账: {exc}", row["id"]),
                )
                self._conn.commit()
                continue
            self._settle_local(op_id, result["status"], result.get("detail"))

    def _settle_local(self, op_id: str, status: str, detail: Optional[str] = None) -> None:
        """根据出款台的终态/在途态更新本服务的操作、理赔格与租约，并唤醒排队者。"""
        op = self._conn.execute("SELECT * FROM operations WHERE op_id = ?", (op_id,)).fetchone()
        if op is None:
            raise NotFoundError(f"本地不存在操作号 {op_id}")
        if op["status"] != INFLIGHT:
            return  # 已处理过，保持幂等
        cell = op["cell"]
        claim_id = op["claim_id"]
        policy_id = op["policy_id"]
        wl = self._conn.execute(
            "SELECT water_level FROM claims WHERE claim_id = ?", (claim_id,)
        ).fetchone()["water_level"]

        if status == INFLIGHT:
            return  # 台端仍未裁决，继续等待，下次 reconcile 再看

        now = _utc_now()
        self._conn.execute(
            "UPDATE operations SET status = ?, updated_at = ? WHERE op_id = ?",
            (status, now, op_id),
        )
        if status == SUCCESS:
            self._conn.execute(
                "UPDATE claim_cells SET state = ?, detail = ? WHERE claim_id = ? AND cell = ?",
                (CELL_PAID, f"出款成功，操作号 {op_id}", claim_id, cell),
            )
            self._conn.execute(
                "UPDATE leases SET state = ?, paid_amount = ?, op_id = ?, updated_at = ?"
                " WHERE policy_id = ? AND water_level = ? AND cell = ?",
                (LEASE_PAID, op["amount"], op_id, now, policy_id, wl, cell),
            )
            # 同一去重键上所有仍在等待的格：该格已在本次实付中计费，永不重复出款，
            # 直接终态化为 paid_elsewhere，并记下归属的理赔与操作号便于追溯。
            self._conn.execute(
                """
                UPDATE claim_cells
                SET state = ?, op_id = ?,
                    detail = ?
                WHERE state = ? AND cell = ?
                  AND claim_id IN (
                      SELECT claim_id FROM claims WHERE policy_id = ? AND water_level = ?
                  )
                """,
                (CELL_PAID_ELSEWHERE, op_id,
                 f"该格已在理赔 {claim_id} 中实付（操作号 {op_id}），不重复计费",
                 CELL_WAITING, cell, policy_id, wl),
            )
        else:  # FAILED —— 台端明确拒绝，释放计费权并按 FIFO 交给排队的下一份申请
            self._conn.execute(
                "UPDATE claim_cells SET state = ?, detail = ? WHERE claim_id = ? AND cell = ?",
                (CELL_FAILED, detail or f"出款台明确拒绝，操作号 {op_id}", claim_id, cell),
            )
            self._promote_waiters(policy_id, wl, cell, released_by=claim_id)
        self._conn.commit()

    def _promote_waiters(self, policy_id: str, water_level: int, cell: str,
                         released_by: str) -> None:
        """旧申请确定（拒绝/撤回自己持有的格）后，把该去重键上最早的等待格
        提升为可付并立租约。只释放 *本理赔* 持有的租约，绝不动别人的 held。"""
        # 旧 held 租约随拒绝/撤回而删除；附带 claim_id 条件，避免误删当前持有者。
        self._conn.execute(
            "DELETE FROM leases WHERE policy_id = ? AND water_level = ? AND cell = ?"
            " AND state = ? AND claim_id = ?",
            (policy_id, water_level, cell, LEASE_HELD, released_by),
        )
        nxt = self._conn.execute(
            """
            SELECT cc.* FROM claim_cells cc
            JOIN claims c ON c.claim_id = cc.claim_id
            WHERE c.policy_id = ? AND c.water_level = ? AND cc.cell = ? AND cc.state = ?
            ORDER BY cc.id LIMIT 1
            """,
            (policy_id, water_level, cell, CELL_WAITING),
        ).fetchone()
        if nxt is None:
            return
        self._conn.execute(
            "UPDATE claim_cells SET state = ?, detail = ? WHERE id = ?",
            (CELL_PAYABLE, f"前序理赔 {released_by} 未执行，轮到本申请", nxt["id"]),
        )
        self._conn.execute(
            "INSERT INTO leases(policy_id, water_level, cell, state, claim_id, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (policy_id, water_level, cell, LEASE_HELD, nxt["claim_id"], _utc_now()),
        )

    def reconcile(self) -> dict:
        """与出款台对账：逐条核对本地 inflight 指令，并补派所有挂起的 payable 格。

        服务重启后自动调用；台端暂时宕机时安全跳过，下次调用继续。
        台端上查不到的操作号（宕机发生在台端落账之前）用**原操作号补送**，
        台端按操作号幂等，因此任何故障序列下都不会重复出款。
        """
        with self._lock:
            inflight = self._conn.execute(
                "SELECT op_id FROM operations WHERE status = ? ORDER BY op_id",
                (INFLIGHT,),
            ).fetchall()
            checked = 0
            resubmitted = 0
            platform_down: Optional[str] = None
            for row in inflight:
                op_id = row["op_id"]
                try:
                    remote = self.platform.get(op_id)
                except NotFoundError:
                    # 台端从未见过该指令：用原操作号、原金额补送。
                    local = self._conn.execute(
                        "SELECT amount FROM operations WHERE op_id = ?", (op_id,)
                    ).fetchone()
                    try:
                        remote = self.platform.submit(op_id, local["amount"])
                    except PlatformError as exc:
                        platform_down = str(exc)
                        break
                    resubmitted += 1
                except PlatformError as exc:
                    platform_down = str(exc)
                    break
                checked += 1
                self._settle_local(op_id, remote["status"], remote.get("detail"))

            # 台端可用时，把所有因故障或排队唤醒遗留的 payable 格补派出去。
            dispatched = 0
            if platform_down is None:
                dispatched = self._dispatch_all_payable()

            return {
                "inflight_checked": checked,
                "resubmitted": resubmitted,
                "payable_dispatched": dispatched,
                "platform_down": platform_down,
            }

    def _dispatch_all_payable(self) -> int:
        """把所有理赔上停留在 payable 的格补派出款台，返回本次派发的格数。"""
        pending = self._conn.execute(
            "SELECT DISTINCT claim_id FROM claim_cells WHERE state = ? ORDER BY claim_id",
            (CELL_PAYABLE,),
        ).fetchall()
        total = 0
        for r in pending:
            before = self._conn.execute(
                "SELECT COUNT(*) AS n FROM claim_cells WHERE state = ?", (CELL_PAYABLE,)
            ).fetchone()["n"]
            self._dispatch_claim(r["claim_id"])
            after = self._conn.execute(
                "SELECT COUNT(*) AS n FROM claim_cells WHERE state = ?", (CELL_PAYABLE,)
            ).fetchone()["n"]
            total += before - after
        return total

    def settle_operation(self, op_id: str, status: str, detail: Optional[str] = None) -> dict:
        """在手动裁决模式下，代表出款台给出终态并立即把结果同步回本服务。

        生产部署里台端通常通过回调/对账上报结果；这个方法把“台端裁决 + 本地落账”
        合并成一步，保证调用返回后租约、排队者、操作状态已全部推进完毕。
        """
        with self._lock:
            # 先确认本地确有此在途操作，避免对台端凭空制造指令。
            op = self._conn.execute(
                "SELECT * FROM operations WHERE op_id = ?", (op_id,)
            ).fetchone()
            if op is None:
                raise NotFoundError(f"本地不存在操作号 {op_id}")
            self.platform.settle(op_id, status, detail)
            self._settle_local(op_id, status, detail)
            # 本次裁决（尤其失败）可能唤醒了其它理赔里排队的等待者，统一补派所有 payable。
            self._dispatch_all_payable()
            return self.get_operation(op_id)

    # ================================================================ 撤回 / 更正
    def withdraw_claim(self, claim_id: str, cells: Optional[Sequence[Sequence[int]]] = None) -> dict:
        """撤回尚未实际支付的申请格（默认整单撤回）。

        已实付的金额原样保留、不可撤回；inflight 格须等台端结果确定后才能处理。
        撤回释放计费权，排队中的下一份申请自动接续。
        """
        with self._lock:
            crow = self._conn.execute("SELECT * FROM claims WHERE claim_id = ?", (claim_id,)).fetchone()
            if crow is None:
                raise NotFoundError(f"理赔 {claim_id} 不存在")
            targets = {normalize_cell(c) for c in cells} if cells is not None else None
            rows = self._conn.execute(
                "SELECT * FROM claim_cells WHERE claim_id = ? ORDER BY id", (claim_id,)
            ).fetchall()
            if targets is not None:
                have = {_parse_cell(r["cell"]) for r in rows}
                missing = targets - have
                if missing:
                    raise ValidationError(f"理赔 {claim_id} 不含格 {sorted(missing)}")
            blocked: list[str] = []
            for r in rows:
                cell = _parse_cell(r["cell"])
                if targets is not None and cell not in targets:
                    continue
                if r["state"] == CELL_INFLIGHT:
                    blocked.append(r["cell"])
                if r["state"] in (CELL_PAID, CELL_PAID_ELSEWHERE):
                    blocked.append(f"{r['cell']}(已实付不可撤回)")
            if blocked:
                raise StateError(f"以下格不能撤回（在途或已实付）: {blocked}")

            for r in rows:
                cell = _parse_cell(r["cell"])
                if targets is not None and cell not in targets:
                    continue
                if r["state"] in (CELL_WAITING, CELL_PAYABLE, CELL_FAILED, CELL_CANCELLED):
                    self._conn.execute(
                        "UPDATE claim_cells SET state = ?, detail = ? WHERE id = ?",
                        (CELL_CANCELLED, "申请人撤回", r["id"]),
                    )
                    if r["state"] == CELL_PAYABLE:
                        # 本理赔持有计费权：释放租约并让 FIFO 队首接续。
                        self._promote_waiters(crow["policy_id"], crow["water_level"],
                                              r["cell"], released_by=claim_id)
                    # waiting 格没有本理赔的租约（租约在当前持有者手里），
                    # 仅取消自己的排队，不动任何 held。
            self._conn.commit()
            # 可能有等待者被提升为 payable，统一补派。
            self._dispatch_all_payable()
            return self.get_claim(claim_id)

    def correct_claim(
        self,
        claim_id: str,
        new_flooded: Sequence[Sequence[int]],
        water_level: Optional[int] = None,
    ) -> dict:
        """更正一份尚未实际支付的申请：替换其被淹格凭据（同一参照版重新校验）。

        已实付 / 在途的格必须继续包含在新集合里，不能借更正抹掉；
        新加入的格重新走去重判断（可付 / 排队 / 已在别处实付）。
        """
        with self._lock:
            crow = self._conn.execute("SELECT * FROM claims WHERE claim_id = ?", (claim_id,)).fetchone()
            if crow is None:
                raise NotFoundError(f"理赔 {claim_id} 不存在")
            policy_id = crow["policy_id"]
            if water_level is None:
                water_level = crow["water_level"]
            if water_level != crow["water_level"]:
                raise ValidationError("更正不能改变一次水位（水位是理赔凭据的一部分）")

            rows = self._conn.execute(
                "SELECT * FROM claim_cells WHERE claim_id = ?", (claim_id,)
            ).fetchall()
            by_cell = {r["cell"]: r for r in rows}
            locked_states = {CELL_PAID, CELL_PAID_ELSEWHERE, CELL_INFLIGHT}
            locked_cells = {c for c, r in by_cell.items() if r["state"] in locked_states}

            new_set = {_cell_str(normalize_cell(c)) for c in new_flooded}
            missing_locked = locked_cells - new_set
            if missing_locked:
                raise StateError(
                    f"以下格已在途或已实付，更正时必须保留: {sorted(missing_locked)}"
                )

            prow = self._load_policy(policy_id)
            policy_cells = {
                _parse_cell(r["cell"]): r["amount"]
                for r in self._conn.execute(
                    "SELECT cell, amount FROM policy_cells WHERE policy_id = ?", (policy_id,)
                )
            }
            unknown = {_parse_cell(c) for c in new_set} - set(policy_cells)
            if unknown:
                raise ValidationError(f"以下格不在保单关注集合内: {sorted(unknown)}")
            actual = self._flood_on_version(prow["version"], water_level)
            not_flooded = {_parse_cell(c) for c in new_set} - actual
            if not_flooded:
                raise ValidationError(
                    "更正后凭据仍与沙盘模型不符，以下格并未被淹，不能申报: "
                    f"{sorted(not_flooded)}"
                )

            # 移除的格：取消并释放持有的计费权。
            for ctext, r in by_cell.items():
                if ctext not in new_set and r["state"] in (
                    CELL_WAITING, CELL_PAYABLE, CELL_FAILED, CELL_CANCELLED
                ):
                    self._conn.execute(
                        "UPDATE claim_cells SET state = ?, detail = ? WHERE id = ?",
                        (CELL_CANCELLED, "更正移除", r["id"]),
                    )
                    if r["state"] in (CELL_WAITING, CELL_PAYABLE):
                        self._promote_waiters(policy_id, water_level, ctext, released_by=claim_id)

            # 新增的格：重新走租约去重。
            for ctext in sorted(new_set):
                if ctext in by_cell:
                    continue
                lease = self._conn.execute(
                    "SELECT * FROM leases WHERE policy_id = ? AND water_level = ? AND cell = ?",
                    (policy_id, water_level, ctext),
                ).fetchone()
                amount = policy_cells[_parse_cell(ctext)]
                if lease is None:
                    state, detail = CELL_PAYABLE, None
                    self._conn.execute(
                        "INSERT INTO leases(policy_id, water_level, cell, state, claim_id, updated_at)"
                        " VALUES (?, ?, ?, ?, ?, ?)",
                        (policy_id, water_level, ctext, LEASE_HELD, claim_id, _utc_now()),
                    )
                elif lease["state"] == LEASE_PAID:
                    state = CELL_PAID_ELSEWHERE
                    detail = f"已在理赔 {lease['claim_id']} 中实付（操作号 {lease['op_id']}），不重复计费"
                else:
                    state = CELL_WAITING
                    detail = f"等待理赔 {lease['claim_id']}（操作号 {lease['op_id']}）确定"
                self._conn.execute(
                    "INSERT INTO claim_cells(claim_id, cell, amount, state, detail)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (claim_id, ctext, amount, state, detail),
                )
            self._conn.commit()
            self._dispatch_claim(claim_id)
            return self.get_claim(claim_id)

    # ================================================================ 查询视图
    @staticmethod
    def _claim_status(states: Iterable[str]) -> str:
        states = set(states)
        if states <= {CELL_PAID, CELL_PAID_ELSEWHERE}:
            return CLAIM_PAID
        if states <= {CELL_FAILED}:
            return CLAIM_REJECTED
        if states <= {CELL_CANCELLED}:
            return CLAIM_WITHDRAWN
        if states & set(OPEN_CELL_STATES):
            return CLAIM_REVIEW
        return CLAIM_CLOSED  # 混合终态：部分支付、部分拒绝/撤回

    def get_claim(self, claim_id: str) -> dict:
        crow = self._conn.execute("SELECT * FROM claims WHERE claim_id = ?", (claim_id,)).fetchone()
        if crow is None:
            raise NotFoundError(f"理赔 {claim_id} 不存在")
        rows = self._conn.execute(
            "SELECT * FROM claim_cells WHERE claim_id = ? ORDER BY id", (claim_id,)
        ).fetchall()
        cells = []
        paid_total = 0
        for r in rows:
            entry = {
                "cell": _parse_cell(r["cell"]),
                "amount": r["amount"],
                "state": r["state"],
                "op_id": r["op_id"],
                "detail": r["detail"],
            }
            cells.append(entry)
            if r["state"] == CELL_PAID:
                paid_total += r["amount"]
        return {
            "claim_id": claim_id,
            "policy_id": crow["policy_id"],
            "water_level": crow["water_level"],
            "status": self._claim_status(r["state"] for r in rows),
            "paid_amount": paid_total,
            "created_at": crow["created_at"],
            "cells": cells,
        }

    def list_claims(self, policy_id: Optional[str] = None) -> list[dict]:
        if policy_id is not None:
            self._load_policy(policy_id)
            rows = self._conn.execute(
                "SELECT claim_id FROM claims WHERE policy_id = ? ORDER BY claim_id", (policy_id,)
            ).fetchall()
        else:
            rows = self._conn.execute("SELECT claim_id FROM claims ORDER BY claim_id").fetchall()
        return [self.get_claim(r["claim_id"]) for r in rows]

    def get_operation(self, op_id: str) -> dict:
        row = self._conn.execute("SELECT * FROM operations WHERE op_id = ?", (op_id,)).fetchone()
        if row is None:
            raise NotFoundError(f"操作号 {op_id} 不存在")
        return dict(row)

    def list_operations(self, claim_id: Optional[str] = None) -> list[dict]:
        if claim_id is not None:
            rows = self._conn.execute(
                "SELECT op_id FROM operations WHERE claim_id = ? ORDER BY op_id", (claim_id,)
            ).fetchall()
        else:
            rows = self._conn.execute("SELECT op_id FROM operations ORDER BY op_id").fetchall()
        return [self.get_operation(r["op_id"]) for r in rows]

    def policy_ledger(self, policy_id: str) -> dict:
        """保单台账：已发金额原样可查，逐格列出去重键的最终归属。"""
        prow = self._load_policy(policy_id)
        lease_rows = self._conn.execute(
            "SELECT * FROM leases WHERE policy_id = ? ORDER BY water_level, cell", (policy_id,)
        ).fetchall()
        paid_total = 0
        entries = []
        for r in lease_rows:
            entry = {
                "water_level": r["water_level"],
                "cell": _parse_cell(r["cell"]),
                "state": r["state"],
                "claim_id": r["claim_id"],
                "op_id": r["op_id"],
                "paid_amount": r["paid_amount"],
            }
            entries.append(entry)
            if r["state"] == LEASE_PAID:
                paid_total += r["paid_amount"] or 0
        return {
            "policy_id": policy_id,
            "reference_version": prow["version"],
            "paid_total": paid_total,
            "entries": entries,
        }

    # ================================================================ 演练调度
    # 领域规则与最优求解在 flood_sandbox.drill；这里负责持久化、逐拍执行、
    # 修订停用、幂等重放与重启恢复。所有写操作都在 self._lock 内的单个事务里。
    def _load_drill_row(self, drill_id: str) -> sqlite3.Row:
        d = self._conn.execute("SELECT * FROM drills WHERE drill_id = ?", (drill_id,)).fetchone()
        if d is None:
            raise NotFoundError(f"演练 {drill_id} 不存在")
        return d

    @staticmethod
    def _normalize_water(raw: Any, beat_index: int) -> int:
        if not isinstance(raw, int) or isinstance(raw, bool):
            raise ValidationError(f"第 {beat_index} 拍水位必须是整数")
        return raw

    def create_drill(
        self,
        version: int,
        roads: Sequence[Any],
        teams: Sequence[dict],
        shelter: dict,
        gates: Sequence[Any],
        beats: Sequence[Any],
        name: Optional[str] = None,
    ) -> dict:
        """开立一场疏散演练：选定冻结图、登记道路/队伍/避难点/可操作门/逐拍条件。

        门的初始开闭一律取自冻结图快照（``versions.gates_json`` 里的关闭边集合）；
        其余边（含未指定为本场可操作的冻结关闭边）在整场演练中保持原样。
        """
        with self._lock:
            if not isinstance(version, int) or isinstance(version, bool):
                raise ValidationError("version 必须是已冻结地图版本的整数编号")
            vrow = self._conn.execute(
                "SELECT * FROM versions WHERE version = ?", (version,)
            ).fetchone()
            if vrow is None:
                raise NotFoundError(f"冻结版 {version} 不存在，请先 freeze_version")
            width, height = vrow["width"], vrow["height"]
            if width > DRILL_MAX_GRID or height > DRILL_MAX_GRID:
                raise ValidationError(
                    f"课堂规模最多 {DRILL_MAX_GRID}×{DRILL_MAX_GRID} 格，"
                    f"冻结版 V{version} 为 {width}×{height}")
            frozen_closed = set(json.loads(vrow["gates_json"]))

            # ---- 演练道路（四邻边），规范键去重、保序
            if not isinstance(roads, Sequence) or isinstance(roads, (str, bytes)):
                raise ValidationError("roads 必须是边的列表")
            road_keys: list[str] = []
            road_endpoints: dict[str, tuple[tuple[int, int], tuple[int, int]]] = {}
            for raw in roads:
                key, ep = coerce_edge_key(raw, width, height)
                if key not in road_endpoints:
                    road_endpoints[key] = ep
                    road_keys.append(key)

            # ---- 队伍
            if not isinstance(teams, Sequence) or isinstance(teams, (str, bytes)) or not teams:
                raise ValidationError("演练至少登记一支队伍")
            if len(teams) > DRILL_MAX_TEAMS:
                raise ValidationError(f"队伍最多 {DRILL_MAX_TEAMS} 支")
            team_configs: list[dict] = []
            seen_ids: set[str] = set()
            for i, t in enumerate(teams):
                if not isinstance(t, dict):
                    raise ValidationError(f"第 {i + 1} 支队伍必须是对象 {{team_id?, start, size}}")
                tid = t.get("team_id") or f"T{i + 1}"
                if not isinstance(tid, str) or not tid.strip():
                    raise ValidationError(f"第 {i + 1} 支队伍的 team_id 必须是非空字符串")
                tid = tid.strip()
                if tid in seen_ids:
                    raise ValidationError(f"队伍编号重复: {tid}")
                seen_ids.add(tid)
                start = _coerce_cell(t.get("start"))
                self._in_bounds(start, width, height)
                size = t.get("size")
                if not isinstance(size, int) or isinstance(size, bool) or size <= 0:
                    raise ValidationError(f"队伍 {tid} 的人数 size 必须是正整数")
                team_configs.append({"team_id": tid, "start": [start[0], start[1]], "size": size})

            # ---- 避难点
            if not isinstance(shelter, dict):
                raise ValidationError("shelter 必须是对象 {cell, capacity}")
            shelter_cell = _coerce_cell(shelter.get("cell"))
            self._in_bounds(shelter_cell, width, height)
            capacity = shelter.get("capacity")
            if not isinstance(capacity, int) or isinstance(capacity, bool) or capacity <= 0:
                raise ValidationError("避难点容纳人数 capacity 必须是正整数")

            # ---- 本场可操作堤门边（初始态取自冻结图）
            if not isinstance(gates, Sequence) or isinstance(gates, (str, bytes)):
                raise ValidationError("gates 必须是边的列表")
            gate_keys: list[str] = []
            for raw in gates:
                item = raw["edge"] if isinstance(raw, dict) and "edge" in raw else raw
                key, _ep = coerce_edge_key(item, width, height)
                if key not in gate_keys:
                    gate_keys.append(key)
            if len(gate_keys) > DRILL_MAX_GATES:
                raise ValidationError(f"本场可操作堤门最多 {DRILL_MAX_GATES} 道")
            gate_initial = {g: (g in frozen_closed) for g in gate_keys}

            # ---- 逐拍水位 + 检修安排（拍号即列表下标，从 0 开始）
            if not isinstance(beats, Sequence) or isinstance(beats, (str, bytes)) or not beats:
                raise ValidationError("beats 至少给出第 0 拍的水位")
            if len(beats) > DRILL_MAX_BEATS:
                raise ValidationError(f"拍数最多 {DRILL_MAX_BEATS} 拍（给出了 {len(beats)} 拍）")
            beat_rows: list[tuple[int, int, list[str]]] = []
            for i, b in enumerate(beats):
                if isinstance(b, int) and not isinstance(b, bool):
                    wl = b
                    maintenance_raw: Sequence[Any] = []
                elif isinstance(b, dict):
                    wl = self._normalize_water(b.get("water_level"), i)
                    maintenance_raw = b.get("maintenance") or []
                    if not isinstance(maintenance_raw, Sequence) or isinstance(
                            maintenance_raw, (str, bytes)):
                        raise ValidationError(f"第 {i} 拍 maintenance 必须是边列表")
                else:
                    raise ValidationError(
                        f"第 {i} 拍条件必须是整数水位或 {{water_level, maintenance}} 对象")
                maintenance: list[str] = []
                for m in maintenance_raw:
                    mk, _ep = coerce_edge_key(m, width, height)
                    if mk not in gate_keys:
                        raise ValidationError(
                            f"第 {i} 拍检修门 {mk} 不是本场登记的可操作堤门")
                    if mk not in maintenance:
                        maintenance.append(mk)
                beat_rows.append((i, wl, maintenance))

            drill_id = self._next_id("drill_counter", "DRL")
            now = _utc_now()
            self._conn.execute(
                "INSERT INTO drills(drill_id, name, version, width, height, roads_json, "
                "teams_config_json, shelter_cell, shelter_capacity, gates_json, "
                "gate_initial_json, next_beat, active_plan_id, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, NULL, ?)",
                (drill_id, name, version, width, height,
                 json.dumps(road_keys, ensure_ascii=False),
                 json.dumps(team_configs, ensure_ascii=False),
                 _cell_str(shelter_cell), capacity,
                 json.dumps(gate_keys, ensure_ascii=False),
                 json.dumps(gate_initial, ensure_ascii=False), now),
            )
            self._conn.executemany(
                "INSERT INTO drill_beats(drill_id, beat, water_level, maintenance_json) "
                "VALUES (?, ?, ?, ?)",
                [(drill_id, b, wl, json.dumps(maint, ensure_ascii=False))
                 for b, wl, maint in beat_rows],
            )
            self._conn.executemany(
                "INSERT INTO drill_team_state(drill_id, team_id, size, start_cell, cell, "
                "status, entered_beat) VALUES (?, ?, ?, ?, ?, 'active', NULL)",
                [(drill_id, c["team_id"], c["size"],
                  _cell_str((c["start"][0], c["start"][1])),
                  _cell_str((c["start"][0], c["start"][1]))) for c in team_configs],
            )
            self._conn.executemany(
                "INSERT INTO drill_gate_state(drill_id, edge, closed) VALUES (?, ?, ?)",
                [(drill_id, g, 1 if gate_initial[g] else 0) for g in gate_keys],
            )
            self._conn.commit()
            return self.get_drill(drill_id)

    def _drill_view(self, d: sqlite3.Row) -> dict:
        did = d["drill_id"]
        road_keys = json.loads(d["roads_json"])
        team_configs = json.loads(d["teams_config_json"])
        beat_rows = self._conn.execute(
            "SELECT beat, water_level, maintenance_json FROM drill_beats "
            "WHERE drill_id = ? ORDER BY beat", (did,)).fetchall()
        beat_views = [
            {"beat": r["beat"], "water_level": r["water_level"],
             "maintenance": json.loads(r["maintenance_json"])}
            for r in beat_rows
        ]
        gate_now = {
            r["edge"]: bool(r["closed"])
            for r in self._conn.execute(
                "SELECT edge, closed FROM drill_gate_state WHERE drill_id = ?", (did,))
        }
        gate_initial = json.loads(d["gate_initial_json"])
        gate_views = [
            {"edge": g, "closed": gate_now.get(g, False),
             "initial_closed": bool(gate_initial.get(g, False))}
            for g in json.loads(d["gates_json"])
        ]
        team_rows = {
            r["team_id"]: r
            for r in self._conn.execute(
                "SELECT * FROM drill_team_state WHERE drill_id = ?", (did,))
        }
        teams: list[dict] = []
        occupancy = 0
        for cfg in team_configs:
            r = team_rows[cfg["team_id"]]
            if r["status"] == "sheltered":
                occupancy += r["size"]
            teams.append({
                "team_id": cfg["team_id"],
                "start": list(cfg["start"]),
                "size": r["size"],
                "cell": _parse_cell(r["cell"]),
                "status": r["status"],
                "entered_beat": r["entered_beat"],
            })
        h = len(beat_views)
        cur = d["next_beat"]
        exec_count = self._conn.execute(
            "SELECT COUNT(*) AS n FROM drill_executions WHERE drill_id = ?", (did,)
        ).fetchone()["n"]
        return {
            "drill_id": did,
            "name": d["name"],
            "version": d["version"],
            "width": d["width"],
            "height": d["height"],
            "roads": road_keys,
            "teams": teams,
            "shelter": {
                "cell": _parse_cell(d["shelter_cell"]),
                "capacity": d["shelter_capacity"],
                "occupancy": occupancy,
                "remaining": d["shelter_capacity"] - occupancy,
            },
            "gates": gate_views,
            "beats": beat_views,
            "next_beat": cur,
            "beat_count": h,
            "status": "completed" if cur >= h else "running",
            "active_plan_id": d["active_plan_id"],
            "execution_count": exec_count,
            "created_at": d["created_at"],
        }

    def get_drill(self, drill_id: str) -> dict:
        with self._lock:
            return self._drill_view(self._load_drill_row(drill_id))

    def list_drills(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT drill_id FROM drills ORDER BY rowid").fetchall()
            return [self._drill_view(self._load_drill_row(r["drill_id"])) for r in rows]

    # ------------------------------------------------------------ 修订（仅未执行拍）
    def revise_drill_beats(self, drill_id: str, updates: Sequence[dict]) -> dict:
        """修订尚未执行拍的水位/检修；立即停用当前活动方案的剩余指令。

        已执行记录与已落定的门态/位置/名额不受影响；重新规划从当前状态继续。
        """
        if not isinstance(updates, Sequence) or isinstance(updates, (str, bytes)):
            raise ValidationError("updates 必须是 [{beat, water_level?, maintenance?}] 列表")
        with self._lock:
            d = self._load_drill_row(drill_id)
            beat_rows = {
                r["beat"]: r
                for r in self._conn.execute(
                    "SELECT * FROM drill_beats WHERE drill_id = ?", (drill_id,))
            }
            cur = d["next_beat"]
            gate_keys = set(json.loads(d["gates_json"]))
            changes: list[dict] = []
            for u in updates:
                if not isinstance(u, dict) or "beat" not in u:
                    raise ValidationError(f"修订项格式错误: {u!r}")
                b = u["beat"]
                if not isinstance(b, int) or isinstance(b, bool):
                    raise ValidationError("修订拍号 beat 必须是整数")
                if b not in beat_rows:
                    raise ValidationError(f"拍号 {b} 不存在（本场共 {len(beat_rows)} 拍）")
                if b < cur:
                    raise StateError(
                        f"第 {b} 拍已经执行（下一待执行拍为第 {cur} 拍），水位/检修不可修订；"
                        "已执行记录保留")
                row = beat_rows[b]
                wl = row["water_level"]
                if "water_level" in u and u["water_level"] is not None:
                    wl = self._normalize_water(u["water_level"], b)
                maintenance = json.loads(row["maintenance_json"])
                if "maintenance" in u and u["maintenance"] is not None:
                    raw_maint = u["maintenance"]
                    if not isinstance(raw_maint, Sequence) or isinstance(raw_maint, (str, bytes)):
                        raise ValidationError(f"第 {b} 拍 maintenance 必须是边列表")
                    maintenance = []
                    for m in raw_maint:
                        mk, _ep = coerce_edge_key(m, d["width"], d["height"])
                        if mk not in gate_keys:
                            raise ValidationError(
                                f"第 {b} 拍检修门 {mk} 不是本场登记的可操作堤门")
                        if mk not in maintenance:
                            maintenance.append(mk)
                self._conn.execute(
                    "UPDATE drill_beats SET water_level = ?, maintenance_json = ? "
                    "WHERE drill_id = ? AND beat = ?",
                    (wl, json.dumps(maintenance, ensure_ascii=False), drill_id, b),
                )
                changes.append({"beat": b, "water_level": wl, "maintenance": maintenance})

            if changes:
                # 修订立即停用原方案剩余指令（已执行的拍仍可幂等重放）。
                if d["active_plan_id"]:
                    self._conn.execute(
                        "UPDATE drill_plans SET status = 'superseded' "
                        "WHERE plan_id = ? AND status = 'active'",
                        (d["active_plan_id"],))
                self._conn.execute(
                    "UPDATE drills SET active_plan_id = NULL WHERE drill_id = ?", (drill_id,))
                self._conn.execute(
                    "INSERT INTO drill_revisions(drill_id, changes_json, created_at) "
                    "VALUES (?, ?, ?)",
                    (drill_id, json.dumps(changes, ensure_ascii=False), _utc_now()),
                )
                self._conn.commit()
            return self.get_drill(drill_id)

    def list_drill_revisions(self, drill_id: str) -> list[dict]:
        with self._lock:
            self._load_drill_row(drill_id)
            rows = self._conn.execute(
                "SELECT changes_json, created_at FROM drill_revisions "
                "WHERE drill_id = ? ORDER BY id", (drill_id,)).fetchall()
            return [{"changes": json.loads(r["changes_json"]), "created_at": r["created_at"]}
                    for r in rows]

    # ------------------------------------------------------------ 规划
    def _build_problem(self, d: sqlite3.Row) -> DrillProblem:
        vrow = self._conn.execute(
            "SELECT * FROM versions WHERE version = ?", (d["version"],)).fetchone()
        if vrow is None:  # 冻结版理论上不会被删（无删除接口），防御性处理
            raise NotFoundError(f"冻结版 {d['version']} 不存在")
        roads = json.loads(d["roads_json"])
        road_endpoints = {e: coerce_edge_key(e, d["width"], d["height"])[1] for e in roads}
        gate_keys = tuple(json.loads(d["gates_json"]))
        gate_closed = {
            r["edge"]: bool(r["closed"])
            for r in self._conn.execute(
                "SELECT edge, closed FROM drill_gate_state WHERE drill_id = ?",
                (d["drill_id"],))
        }
        team_configs = json.loads(d["teams_config_json"])
        team_rows = {
            r["team_id"]: r
            for r in self._conn.execute(
                "SELECT * FROM drill_team_state WHERE drill_id = ?", (d["drill_id"],))
        }
        active_teams: list[DrillTeam] = []
        history: list[dict] = []
        occupied = 0
        for cfg in team_configs:
            r = team_rows[cfg["team_id"]]
            if r["status"] == "sheltered":
                occupied += r["size"]
                history.append({"team_id": cfg["team_id"], "beat": r["entered_beat"],
                                "size": r["size"]})
            else:
                active_teams.append(DrillTeam(
                    team_id=cfg["team_id"], cell=_parse_cell(r["cell"]), size=r["size"]))
        beat_rows = self._conn.execute(
            "SELECT beat, water_level, maintenance_json FROM drill_beats "
            "WHERE drill_id = ? ORDER BY beat", (d["drill_id"],)).fetchall()
        beats = tuple(DrillBeat(
            water_level=r["water_level"],
            maintenance=frozenset(json.loads(r["maintenance_json"])),
        ) for r in beat_rows)
        return DrillProblem(
            width=d["width"], height=d["height"],
            elevations=self._elevations_map(vrow),
            frozen_closed=frozenset(json.loads(vrow["gates_json"])),
            roads=tuple(roads), road_endpoints=road_endpoints,
            teams=tuple(active_teams),
            shelter=_parse_cell(d["shelter_cell"]),
            capacity=d["shelter_capacity"], occupied=occupied,
            gates=gate_keys, gate_closed=gate_closed,
            beats=beats, start_beat=d["next_beat"],
        ), history

    def create_drill_plan(self, drill_id: str) -> dict:
        """从已执行得到的门态/位置/名额与当前拍条件重新求解最优逐拍方案。

        求解在服务锁内完成（规模上限很小，最坏情况也在秒级）；新方案成为唯一
        active 方案，旧 active 方案（若有）立即 superseded。无解时落一条
        status='infeasible' 的方案记录并明确返回 feasible=False，且旧指令不可执行。
        """
        with self._lock:
            d = self._load_drill_row(drill_id)
            if d["next_beat"] >= self._conn.execute(
                    "SELECT COUNT(*) AS n FROM drill_beats WHERE drill_id = ?",
                    (drill_id,)).fetchone()["n"]:
                raise StateError("演练的全部拍都已执行完毕，没有可重新规划的拍")
            problem, history = self._build_problem(d)
            result = solve_drill(problem, history)

            plan_id = self._next_id("plan_counter", "PLN")
            seq = self._conn.execute(
                "SELECT COUNT(*) AS n FROM drill_plans WHERE drill_id = ?",
                (drill_id,)).fetchone()["n"] + 1
            instructions_json = json.dumps(
                [asdict(bp) for bp in result.instructions], ensure_ascii=False)
            now = _utc_now()
            if result.feasible:
                self._conn.execute(
                    "UPDATE drill_plans SET status = 'superseded' "
                    "WHERE drill_id = ? AND status = 'active'", (drill_id,))
                self._conn.execute(
                    "INSERT INTO drill_plans(plan_id, drill_id, seq, start_beat, end_beat, "
                    "status, feasible, last_entry_beat, new_last_entry_beat, switch_count, "
                    "reason, instructions_json, created_at) "
                    "VALUES (?, ?, ?, ?, ?, 'active', 1, ?, ?, ?, NULL, ?, ?)",
                    (plan_id, drill_id, seq, problem.start_beat, len(problem.beats) - 1,
                     result.last_entry_beat, result.new_last_entry_beat,
                     result.switch_count, instructions_json, now),
                )
                self._conn.execute(
                    "UPDATE drills SET active_plan_id = ? WHERE drill_id = ?",
                    (plan_id, drill_id))
            else:
                self._conn.execute(
                    "UPDATE drill_plans SET status = 'superseded' "
                    "WHERE drill_id = ? AND status = 'active'", (drill_id,))
                self._conn.execute(
                    "UPDATE drills SET active_plan_id = NULL WHERE drill_id = ?", (drill_id,))
                self._conn.execute(
                    "INSERT INTO drill_plans(plan_id, drill_id, seq, start_beat, end_beat, "
                    "status, feasible, last_entry_beat, new_last_entry_beat, switch_count, "
                    "reason, instructions_json, created_at) "
                    "VALUES (?, ?, ?, ?, ?, 'infeasible', 0, NULL, NULL, 0, ?, '[]', ?)",
                    (plan_id, drill_id, seq, problem.start_beat, len(problem.beats) - 1,
                     result.reason, now),
                )
            self._conn.commit()
            return self.get_plan(plan_id)

    def _plan_view(self, p: sqlite3.Row) -> dict:
        return {
            "plan_id": p["plan_id"],
            "drill_id": p["drill_id"],
            "seq": p["seq"],
            "start_beat": p["start_beat"],
            "end_beat": p["end_beat"],
            "status": p["status"],
            "feasible": bool(p["feasible"]),
            "last_entry_beat": p["last_entry_beat"],
            "new_last_entry_beat": p["new_last_entry_beat"],
            "switch_count": p["switch_count"],
            "reason": p["reason"],
            "created_at": p["created_at"],
            "instructions": json.loads(p["instructions_json"]),
        }

    def get_plan(self, plan_id: str) -> dict:
        with self._lock:
            p = self._conn.execute(
                "SELECT * FROM drill_plans WHERE plan_id = ?", (plan_id,)).fetchone()
            if p is None:
                raise NotFoundError(f"方案 {plan_id} 不存在")
            return self._plan_view(p)

    def list_drill_plans(self, drill_id: str) -> list[dict]:
        with self._lock:
            self._load_drill_row(drill_id)
            rows = self._conn.execute(
                "SELECT plan_id FROM drill_plans WHERE drill_id = ? ORDER BY rowid",
                (drill_id,)).fetchall()
            return [self.get_plan(r["plan_id"]) for r in rows]

    # ------------------------------------------------------------ 逐拍执行
    def _apply_drill_beat(self, d: sqlite3.Row, plan_row: sqlite3.Row,
                          instr: dict, beat: int) -> dict:
        """按方案指令在当前持久化状态上推导并校验本拍结果（不落库）。

        任何规则不符都抛业务错误，调用方不会写入任何状态；正常返回完整结果。
        """
        did = d["drill_id"]
        vrow = self._conn.execute(
            "SELECT * FROM versions WHERE version = ?", (d["version"],)).fetchone()
        width, height = d["width"], d["height"]
        elevations = self._elevations_map(vrow)
        frozen_closed = set(json.loads(vrow["gates_json"]))
        road_keys = set(json.loads(d["roads_json"]))
        gate_keys = list(json.loads(d["gates_json"]))
        gate_state = {
            r["edge"]: bool(r["closed"])
            for r in self._conn.execute(
                "SELECT edge, closed FROM drill_gate_state WHERE drill_id = ?", (did,))
        }
        team_rows = {
            r["team_id"]: r
            for r in self._conn.execute(
                "SELECT * FROM drill_team_state WHERE drill_id = ?", (did,))
        }
        beat_row = self._conn.execute(
            "SELECT * FROM drill_beats WHERE drill_id = ? AND beat = ?", (did, beat)
        ).fetchone()
        water_level = beat_row["water_level"]
        maintenance = set(json.loads(beat_row["maintenance_json"]))
        shelter = _parse_cell(d["shelter_cell"])
        capacity = d["shelter_capacity"]
        beat_count = self._conn.execute(
            "SELECT COUNT(*) AS n FROM drill_beats WHERE drill_id = ?", (did,)
        ).fetchone()["n"]

        # ---- 门：至多一道、可操作、当拍未检修；指令必须是拍前态的一次翻转。
        gs = dict(gate_state)
        gate_applied: Optional[dict] = None
        sw = instr.get("gate_switch")
        if sw is not None:
            e = sw.get("edge")
            if e not in gate_keys:
                raise ValidationError(f"方案第 {beat} 拍切换的门 {e} 不在本场可操作门内")
            if e in maintenance:
                raise StateError(f"第 {beat} 拍门 {e} 正在检修，不能操作")
            before = gs.get(e, False)
            if sw.get("from_closed") != before:
                raise StateError(
                    f"方案第 {beat} 拍门 {e} 的拍前态 {sw.get('from_closed')} "
                    f"与实际门态 {before} 不一致（方案可能基于旧状态）")
            if sw.get("to_closed") == before:
                raise StateError(f"方案第 {beat} 拍对门 {e} 的“切换”没有改变开闭状态")
            gs[e] = not before
            gate_applied = {"edge": e, "before_closed": before, "after_closed": gs[e]}

        # ---- 以变更后的门态 + 本拍水位重算整张图淹水（权威结果，不信方案预览）。
        blocked = (frozen_closed - set(gate_keys)) | {e for e in gate_keys if gs.get(e)}
        flooded = compute_flooded(width, height, elevations, water_level, blocked)
        all_cells = {(x, y) for x in range(width) for y in range(height)}
        dry = all_cells - flooded

        pos = {tid: _parse_cell(r["cell"]) for tid, r in team_rows.items()}
        tstatus = {tid: r["status"] for tid, r in team_rows.items()}
        entered_beat = {tid: r["entered_beat"] for tid, r in team_rows.items()}
        sizes = {tid: r["size"] for tid, r in team_rows.items()}
        occupancy = sum(r["size"] for r in team_rows.values() if r["status"] == "sheltered")

        used_roads: set[str] = set()
        accounted: set[str] = set()
        moves_out: list[dict] = []
        waits_out: list[dict] = []
        entries_out: list[dict] = []

        for m in instr.get("moves", []):
            tid = m.get("team_id")
            if tid not in team_rows:
                raise ValidationError(f"方案第 {beat} 拍引用了不存在的队伍 {tid!r}")
            if tstatus[tid] != "active":
                raise StateError(f"队伍 {tid} 已入所，第 {beat} 拍不能再移动")
            frm = tuple(m["from"])  # type: ignore[arg-type]
            to = tuple(m["to"])    # type: ignore[arg-type]
            e = m.get("road")
            if pos[tid] != frm:
                raise StateError(
                    f"队伍 {tid} 第 {beat} 拍出发格 {list(frm)} 与当前位置 {list(pos[tid])} 不一致")
            if e not in road_keys or e != edge_key(frm, to):
                raise ValidationError(f"队伍 {tid} 第 {beat} 拍的道路 {e!r} 未登记或与位移不符")
            if frm not in dry or to not in dry:
                raise StateError(
                    f"第 {beat} 拍水位 {water_level} 下，队伍 {tid} 的移动 "
                    f"{list(frm)}->{list(to)} 涉及淹水格（出发/到达均须干燥）")
            if e in used_roads:
                raise StateError(f"道路 {e} 在第 {beat} 拍被多队同时通过（双向合计每拍至多一队）")
            used_roads.add(e)
            pos[tid] = to
            accounted.add(tid)
            moves_out.append({"team_id": tid, "from": list(frm), "to": list(to), "road": e})

        for w in instr.get("waits", []):
            tid = w.get("team_id")
            if tid not in team_rows:
                raise ValidationError(f"方案第 {beat} 拍引用了不存在的队伍 {tid!r}")
            if tstatus[tid] != "active":
                raise StateError(f"队伍 {tid} 已入所，第 {beat} 拍不能再等待")
            c = tuple(w["cell"])  # type: ignore[arg-type]
            if pos[tid] != c:
                raise StateError(f"队伍 {tid} 第 {beat} 拍等待格 {list(c)} 与当前位置不一致")
            if c not in dry:
                raise StateError(f"第 {beat} 拍队伍 {tid} 在 {list(c)} 等待，但该格已淹水")
            accounted.add(tid)
            waits_out.append({"team_id": tid, "cell": list(c)})

        active_ids = {tid for tid, r in team_rows.items() if r["status"] == "active"}
        if accounted != active_ids:
            raise StateError(
                f"方案第 {beat} 拍指令没有覆盖全部未入所队伍："
                f"缺失 {sorted(active_ids - accounted)}，多余 {sorted(accounted - active_ids)}")

        for en in instr.get("entries", []):
            tid = en.get("team_id")
            if tid not in team_rows:
                raise ValidationError(f"方案第 {beat} 拍入所引用了不存在的队伍 {tid!r}")
            if tstatus[tid] != "active":
                raise StateError(f"队伍 {tid} 第 {beat} 拍重复入所")
            if pos[tid] != shelter:
                raise StateError(
                    f"队伍 {tid} 第 {beat} 拍动作后位于 {list(pos[tid])}，不在避难点 "
                    f"{list(shelter)}，不能入所")
            if shelter not in dry:
                raise StateError(f"避难点 {list(shelter)} 第 {beat} 拍已淹水，不能入所")
            if occupancy + sizes[tid] > capacity:
                raise StateError(
                    f"避难点容量不足：已占 {occupancy} 人 + 队伍 {tid} {sizes[tid]} 人 "
                    f"超过容量 {capacity}")
            occupancy += sizes[tid]
            tstatus[tid] = "sheltered"
            entered_beat[tid] = beat
            entries_out.append({"team_id": tid, "cell": list(shelter),
                                "size": sizes[tid], "beat": beat})

        team_states_out = []
        for cfg in json.loads(d["teams_config_json"]):
            tid = cfg["team_id"]
            team_states_out.append({
                "team_id": tid,
                "start": list(cfg["start"]),
                "size": sizes[tid],
                "cell": list(pos[tid]),
                "status": tstatus[tid],
                "entered_beat": entered_beat[tid],
            })
        return {
            "drill_id": did,
            "plan_id": plan_row["plan_id"],
            "beat": beat,
            "replayed": False,
            "water_level": water_level,
            "maintenance": sorted(maintenance),
            "gate": gate_applied,
            "gate_states": [{"edge": e, "closed": gs.get(e, False)} for e in gate_keys],
            "flooded_cells": sorted(flooded),
            "flooded_count": len(flooded),
            "moves": moves_out,
            "waits": waits_out,
            "entries": entries_out,
            "team_states": team_states_out,
            "shelter": {"cell": list(shelter), "capacity": capacity,
                        "occupancy": occupancy, "remaining": capacity - occupancy},
            "next_beat": beat + 1,
            "beat_count": beat_count,
            "all_sheltered": all(s == "sheltered" for s in tstatus.values()),
            "executed_at": _utc_now(),
        }

    def execute_drill_beat(self, drill_id: str, plan_id: str, beat: int) -> dict:
        """按方案编号 + 拍号执行一拍；门态、移动、入所同事务一起生效。

        * 同一方案同一拍已执行过：直接返回当时落库的原结果（幂等重放）；
        * 新执行要求 beat 恰好是演练当前下一待执行拍，且方案处于 active；
        * 所有并发调用由服务锁串行化，配合 SQLite 事务得到某个完整处理顺序，
          重启后 ``next_beat`` 与执行记录仍在，可从同一拍继续。
        """
        if not isinstance(beat, int) or isinstance(beat, bool):
            raise ValidationError("拍号 beat 必须是整数")
        if not isinstance(plan_id, str) or not plan_id.strip():
            raise ValidationError("plan_id 必须是非空方案编号")
        with self._lock:
            d = self._load_drill_row(drill_id)
            plan_row = self._conn.execute(
                "SELECT * FROM drill_plans WHERE plan_id = ?", (plan_id,)).fetchone()
            if plan_row is None:
                raise NotFoundError(f"方案 {plan_id} 不存在")
            if plan_row["drill_id"] != drill_id:
                raise NotFoundError(f"方案 {plan_id} 不属于演练 {drill_id}")

            old = self._conn.execute(
                "SELECT result_json FROM drill_executions WHERE plan_id = ? AND beat = ?",
                (plan_id, beat)).fetchone()
            if old is not None:
                result = json.loads(old["result_json"])
                result["replayed"] = True
                return result

            cur = d["next_beat"]
            if beat != cur:
                raise StateError(
                    f"演练 {drill_id} 的下一待执行拍是第 {cur} 拍；请按拍号顺序执行 "
                    f"第 {cur} 拍（已执行拍的重送请使用原方案+原拍号，将返回原结果）")
            if plan_row["status"] != "active":
                raise StateError(
                    f"方案 {plan_id} 当前状态为 {plan_row['status']}，其剩余指令已被修订停用"
                    "或被更新方案取代，不能继续执行；请重新规划后执行新方案")

            instructions = json.loads(plan_row["instructions_json"])
            instr = next((x for x in instructions if x.get("beat") == beat), None)
            if instr is None:
                raise StateError(f"方案 {plan_id} 不包含第 {beat} 拍的指令")

            result = self._apply_drill_beat(d, plan_row, instr, beat)

            self._conn.execute(
                "INSERT INTO drill_executions(drill_id, plan_id, beat, result_json, executed_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (drill_id, plan_id, beat,
                 json.dumps(result, ensure_ascii=False, default=str), result["executed_at"]),
            )
            for g in result["gate_states"]:
                self._conn.execute(
                    "UPDATE drill_gate_state SET closed = ? WHERE drill_id = ? AND edge = ?",
                    (1 if g["closed"] else 0, drill_id, g["edge"]))
            for ts in result["team_states"]:
                self._conn.execute(
                    "UPDATE drill_team_state SET cell = ?, status = ?, entered_beat = ? "
                    "WHERE drill_id = ? AND team_id = ?",
                    (_cell_str((ts["cell"][0], ts["cell"][1])), ts["status"],
                     ts["entered_beat"], drill_id, ts["team_id"]))
            self._conn.execute(
                "UPDATE drills SET next_beat = ? WHERE drill_id = ?", (beat + 1, drill_id))
            self._conn.commit()
            return result

    def list_drill_executions(self, drill_id: str) -> list[dict]:
        """已执行记录（按拍号顺序），每条是当拍生效的完整结果。"""
        with self._lock:
            self._load_drill_row(drill_id)
            rows = self._conn.execute(
                "SELECT result_json FROM drill_executions WHERE drill_id = ? "
                "ORDER BY beat, id", (drill_id,)).fetchall()
            return [json.loads(r["result_json"]) for r in rows]

    # ================================================================ 蓄排实验
    # 领域计算在 flood_sandbox.storage（纯函数）；这里负责校验输入、装配冻结图、
    # 持久化逐步状态、幂等重放、从历史状态开新实验与并发串行化。
    def _load_storage_row(self, experiment_id: str) -> sqlite3.Row:
        row = self._conn.execute(
            "SELECT * FROM storage_experiments WHERE experiment_id = ?",
            (experiment_id,)).fetchone()
        if row is None:
            raise NotFoundError(f"蓄排实验 {experiment_id} 不存在")
        return row

    def _storage_spec(self, row: sqlite3.Row) -> StorageSpec:
        return spec_from_json(json.loads(row["spec_json"]))

    def _storage_state_json(self, row: sqlite3.Row) -> dict:
        return json.loads(row["current_state_json"])

    def _storage_initial_sources(self, spec: StorageSpec, raw: Any) -> dict:
        """解析开立时各格/量杯的初始来源水量（非负整数）。"""
        if raw is None:
            raw = {}
        if not isinstance(raw, dict):
            raise ValidationError(
                "initial_sources 必须是 {\"cell\": {...}, \"cup\": {...}} 对象")
        unknown = set(raw) - {"cells", "cup", "cups"}
        if unknown:
            raise ValidationError(f"initial_sources 含未知键 {sorted(unknown)}")
        cell_map: dict[tuple[int, int], dict] = {}
        cells_raw = raw.get("cells") or {}
        if not isinstance(cells_raw, dict):
            raise ValidationError("initial_sources.cells 必须是 {格: {来源: 水量}} 映射")
        for key, val in cells_raw.items():
            cell = _coerce_cell(key)
            if cell not in spec.bases:
                raise ValidationError(f"格 {list(cell)} 不在本实验的选中格内")
            cell_map[cell] = initial_sources(val, f"格 {list(cell)} 的初始来源")
        cups_raw = raw.get("cups") if "cups" in raw else raw.get("cup") or {}
        if not isinstance(cups_raw, dict):
            raise ValidationError("initial_sources.cups 必须是 {量杯: {来源: 水量}} 映射")
        cup_map: dict[str, dict] = {}
        for cid, val in cups_raw.items():
            if cid not in spec.cups:
                raise ValidationError(f"量杯 {cid!r} 未在本实验登记")
            cup_map[cid] = initial_sources(val, f"量杯 {cid} 的初始来源")
        return cell_map, cup_map

    def create_storage_experiment(
        self,
        version: int,
        cells: Sequence[Any],
        valves: Sequence[Any],
        max_surface: int,
        cups: Optional[Sequence[Any]] = None,
        initial_sources_raw: Optional[dict] = None,
        name: Optional[str] = None,
    ) -> dict:
        """开立蓄排实验：选冻结图、选蓄水格与联通阀、量杯、统一最高水面。

        阀的初始开闭取自冻结图快照；实验区与海和未选格隔绝（只有选中的阀是
        通水口）。按初始阀态平衡后，任一体水面超过 ``max_surface`` 即拒绝开立。
        """
        if not isinstance(version, int) or isinstance(version, bool):
            raise ValidationError("version 必须是已冻结地图版本的整数编号")
        with self._lock:
            vrow = self._conn.execute(
                "SELECT * FROM versions WHERE version = ?", (version,)).fetchone()
            if vrow is None:
                raise NotFoundError(f"冻结版 {version} 不存在，请先 freeze_version")
            elevations = self._elevations_map(vrow)
            frozen_closed = set(json.loads(vrow["gates_json"]))
            width, height = vrow["width"], vrow["height"]

            # ---- 选中格
            if not isinstance(cells, Sequence) or isinstance(cells, (str, bytes)) or not cells:
                raise ValidationError("cells 至少要选一个参与蓄水的格")
            selected: list[tuple[int, int]] = []
            seen: set[tuple[int, int]] = set()
            for raw in cells:
                cell = _coerce_cell(raw)
                self._in_bounds(cell, width, height)
                if cell in seen:
                    raise ValidationError(f"选中格 {list(cell)} 重复")
                seen.add(cell)
                selected.append(cell)
            bases = {c: elevations.get(c, 0) for c in selected}

            # ---- 统一最高水面：整数且严格高于所有选中格底高
            max_surface = pos_int(max_surface, "最高水面 max_surface ")
            for c in selected:
                if bases[c] >= max_surface:
                    raise ValidationError(
                        f"最高水面 {max_surface} 必须严格高于所有选中格底高，"
                        f"格 {list(c)} 底高 {bases[c]}")

            # ---- 联通阀：必须四邻、两端都是选中格
            if not isinstance(valves, Sequence) or isinstance(valves, (str, bytes)):
                raise ValidationError("valves 必须是边的列表")
            valve_keys: list[str] = []
            valve_ends: dict[str, tuple[tuple[int, int], tuple[int, int]]] = {}
            for raw in valves:
                item = raw["edge"] if isinstance(raw, dict) and "edge" in raw else raw
                key, ep = coerce_edge_key(item, width, height)
                if ep[0] not in seen or ep[1] not in seen:
                    raise ValidationError(
                        f"联通阀 {key} 的两端必须都是本实验选中的格")
                if key not in valve_ends:
                    valve_ends[key] = ep
                    valve_keys.append(key)
            initial_closed = {g: (g in frozen_closed) for g in valve_keys}

            # ---- 量杯
            cups_spec: dict[str, CupSpec] = {}
            if cups is not None:
                if isinstance(cups, (str, bytes)) or not isinstance(cups, Sequence):
                    raise ValidationError("cups 必须是 [{cup, capacity}] 列表")
                for i, raw in enumerate(cups):
                    if not isinstance(raw, dict):
                        raise ValidationError(f"第 {i + 1} 个量杯必须是 {{cup, capacity}} 对象")
                    cid = raw.get("cup", raw.get("cup_id"))
                    if not isinstance(cid, str) or not cid.strip():
                        raise ValidationError(f"第 {i + 1} 个量杯的编号必须是非空字符串")
                    cid = cid.strip()
                    if cid in cups_spec:
                        raise ValidationError(f"量杯编号重复: {cid}")
                    capacity = nonneg_int(raw.get("capacity"), f"量杯 {cid} 的容量 ")
                    cups_spec[cid] = CupSpec(cup_id=cid, capacity=capacity)

            spec = StorageSpec(
                version=version, cells=tuple(selected), bases=bases,
                valves=tuple(valve_keys), valve_ends=valve_ends,
                initial_closed=initial_closed, max_surface=max_surface,
                cups=cups_spec,
            )
            cell_seed, cup_seed = self._storage_initial_sources(
                spec, initial_sources_raw)

            state = build_initial_state(spec, cell_seed)
            # 量杯初始水量（题设允许空杯；只校验容量）
            for cid, cup in spec.cups.items():
                seeded = cup_seed.get(cid, {})
                total = sum(seeded.values(), Fraction(0))
                if total > cup.capacity:
                    raise ValidationError(
                        f"量杯 {cid} 初始水量 {total} 超过容量 {cup.capacity}")
                state["cups"][cid]["contents"] = dict(seeded)

            exp_id = self._next_id("storage_counter", "STR")
            now = _utc_now()
            state_json = state_to_json(state)
            self._conn.execute(
                "INSERT INTO storage_experiments(experiment_id, name, version, "
                "spec_json, initial_state_json, current_state_json, next_step, "
                "parent_experiment_id, parent_step, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, 1, NULL, NULL, ?)",
                (exp_id, name, version, json.dumps(spec_to_json(spec), ensure_ascii=False),
                 json.dumps(state_json, ensure_ascii=False),
                 json.dumps(state_json, ensure_ascii=False), now),
            )
            self._conn.commit()
            return self.get_storage_experiment(exp_id)

    def _storage_view(self, row: sqlite3.Row, state_json: Optional[dict] = None) -> dict:
        spec = self._storage_spec(row)
        state = state_from_json(state_json or self._storage_state_json(row))
        view = state_view(spec, state)
        view.update({
            "experiment_id": row["experiment_id"],
            "name": row["name"],
            "current_step": row["next_step"] - 1,
            "next_step": row["next_step"],
            "parent_experiment_id": row["parent_experiment_id"],
            "parent_step": row["parent_step"],
            "created_at": row["created_at"],
            "cups_registered": {cid: cup["capacity"] for cid, cup in view["cups"].items()},
        })
        return view

    def get_storage_experiment(self, experiment_id: str) -> dict:
        with self._lock:
            row = self._load_storage_row(experiment_id)
            return self._storage_view(row)

    def list_storage_experiments(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT experiment_id FROM storage_experiments ORDER BY rowid").fetchall()
            return [self._storage_view(self._load_storage_row(r["experiment_id"]))
                    for r in rows]

    def get_storage_step(self, experiment_id: str, step: int,
                         replay: bool = False) -> dict:
        """查询任一已完成步（或第 0 步 = 初始状态）的阀态/逐格水量/各杯水量/来源。"""
        try:
            step = int(step)
        except (TypeError, ValueError):
            raise ValidationError("步号 step 必须是整数")
        if isinstance(step, bool):
            raise ValidationError("步号 step 必须是整数")
        with self._lock:
            row = self._load_storage_row(experiment_id)
            if step == 0:
                view = self._storage_view(row, json.loads(row["initial_state_json"]))
                view["step"] = 0
                view["next_step"] = 1
                view["current_step"] = 0
                view["replayed"] = replay
                view["valve_changes"] = []
                view["pumps"] = []
                return view
            srow = self._conn.execute(
                "SELECT * FROM storage_steps WHERE experiment_id = ? AND step = ?",
                (experiment_id, step)).fetchone()
            if srow is None:
                raise NotFoundError(
                    f"实验 {experiment_id} 没有第 {step} 步（当前已完成到第 "
                    f"{row['next_step'] - 1} 步）")
            result = json.loads(srow["result_json"])
            view = self._storage_view(row, json.loads(srow["state_json"]))
            view["step"] = step
            view["replayed"] = replay
            view["valve_changes"] = result.get("valve_changes", [])
            view["pumps"] = result.get("pumps", [])
            view["created_at"] = srow["created_at"]
            return view

    def list_storage_steps(self, experiment_id: str) -> list[dict]:
        """该实验的逐步摘要（步号、阀变动、泵送、落库时间）。"""
        with self._lock:
            row = self._load_storage_row(experiment_id)
            steps = [{
                "step": 0, "valve_changes": [], "pumps": [],
                "created_at": row["created_at"],
            }]
            for r in self._conn.execute(
                "SELECT step, result_json, created_at FROM storage_steps "
                "WHERE experiment_id = ? ORDER BY step", (experiment_id,)):
                result = json.loads(r["result_json"])
                steps.append({
                    "step": r["step"],
                    "valve_changes": result.get("valve_changes", []),
                    "pumps": result.get("pumps", []),
                    "created_at": r["created_at"],
                })
            return steps

    def execute_storage_step(
        self,
        experiment_id: str,
        step: int,
        valve_changes: Any = None,
        pumps: Any = None,
    ) -> dict:
        """推进一步：若干阀开闭 + 若干泵送请求同时生效。

        同一实验同一步号同一内容重送返回原结果（``replayed: true``）；
        同号不同内容或跳步则拒绝。任何泵送条件不成立整步不生效，阀也保持原状。
        """
        if not isinstance(step, int) or isinstance(step, bool) or step < 1:
            raise ValidationError("步号 step 必须是正整数")
        with self._lock:
            row = self._load_storage_row(experiment_id)
            if step < row["next_step"]:
                # 幂等重放：同号同内容 -> 原结果；同号不同内容 -> 409。
                srow = self._conn.execute(
                    "SELECT * FROM storage_steps WHERE experiment_id = ? AND step = ?",
                    (experiment_id, step)).fetchone()
                if srow is None:
                    raise NotFoundError(f"实验 {experiment_id} 没有第 {step} 步")
                stored_req = json.loads(srow["request_json"] or "{}")
                try:
                    given = canonical_request(valve_changes, pumps)
                except FloodSandboxError:
                    given = None
                stored = canonical_from_json(stored_req)
                if given != stored:
                    raise StateError(
                        f"第 {step} 步已执行且内容不同；同一步号只能重送相同内容")
                result = json.loads(srow["result_json"])
                result["replayed"] = True
                return result
            if step > row["next_step"]:
                raise StateError(
                    f"实验 {experiment_id} 的下一个可执行步是第 {row['next_step']} 步，"
                    f"不能跳到第 {step} 步")
            spec = self._storage_spec(row)
            state = state_from_json(self._storage_state_json(row))
            new_state, summary = apply_step(spec, state, valve_changes, pumps)

            result = {
                "experiment_id": experiment_id,
                "step": step,
                "replayed": False,
                **state_view(spec, new_state),
                "valve_changes": summary["valve_changes"],
                "pumps": summary["pumps"],
                "created_at": _utc_now(),
            }
            request = canonical_request(valve_changes, pumps)
            new_json = state_to_json(new_state)
            self._conn.execute(
                "INSERT INTO storage_steps(experiment_id, step, request_json, result_json, "
                "state_json, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (experiment_id, step, json.dumps(request, ensure_ascii=False, sort_keys=True),
                 json.dumps(result, ensure_ascii=False),
                 json.dumps(new_json, ensure_ascii=False), result["created_at"]),
            )
            self._conn.execute(
                "UPDATE storage_experiments SET current_state_json = ?, next_step = ? "
                "WHERE experiment_id = ?",
                (json.dumps(new_json, ensure_ascii=False), step + 1, experiment_id),
            )
            self._conn.commit()
            return result

    def branch_storage_experiment(
        self,
        experiment_id: str,
        from_step: int = 0,
        name: Optional[str] = None,
    ) -> dict:
        """从任一已完成步（或第 0 步初始状态）开一条新实验，继承当时的阀、格、杯状态。

        新实验与原实验各自独立继续；原实验的历史结果仍可查询。
        """
        if not isinstance(from_step, int) or isinstance(from_step, bool) or from_step < 0:
            raise ValidationError("from_step 必须是非负整数")
        with self._lock:
            row = self._load_storage_row(experiment_id)
            if from_step > row["next_step"] - 1:
                raise NotFoundError(
                    f"实验 {experiment_id} 当前只完成到第 {row['next_step'] - 1} 步，"
                    f"不能从第 {from_step} 步分支")
            if from_step == 0:
                base_state_json = json.loads(row["initial_state_json"])
            else:
                srow = self._conn.execute(
                    "SELECT state_json FROM storage_steps WHERE experiment_id = ? "
                    "AND step = ?", (experiment_id, from_step)).fetchone()
                if srow is None:
                    raise NotFoundError(
                        f"实验 {experiment_id} 没有第 {from_step} 步")
                base_state_json = json.loads(srow["state_json"])

            new_id = self._next_id("storage_counter", "STR")
            now = _utc_now()
            self._conn.execute(
                "INSERT INTO storage_experiments(experiment_id, name, version, spec_json, "
                "initial_state_json, current_state_json, next_step, parent_experiment_id, "
                "parent_step, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (new_id, name, row["version"], row["spec_json"],
                 json.dumps(base_state_json, ensure_ascii=False),
                 json.dumps(base_state_json, ensure_ascii=False), from_step + 1,
                 experiment_id, from_step, now),
            )
            self._conn.commit()
            return self.get_storage_experiment(new_id)

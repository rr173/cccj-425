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
from datetime import datetime, timezone
from typing import Any, Iterable, Optional, Sequence

from .errors import NotFoundError, PlatformError, StateError, ValidationError
from .geometry import compute_flooded, edge_key, normalize_cell, normalize_edge
from .platform import FAILED, INFLIGHT, SUCCESS, PayoutPlatform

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


class FloodService:
    """积水沙盘 + 保险练习的全部领域逻辑。线程安全（进程内一把可重入锁）。"""

    def __init__(self, db_path: str, platform: PayoutPlatform):
        self.db_path = db_path
        self.platform = platform
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._init_schema()
        self._conn.commit()
        # 重启恢复：所有 inflight 指令与出款台对账；台端宕机则留待下一次 reconcile。
        self.reconcile()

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
            """
        )

    def close(self) -> None:
        with self._lock:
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

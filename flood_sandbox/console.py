"""模拟堤门控制台（可独立重启的 HTTP 服务，仅依赖 Python 标准库）。

它是课堂演示里“真正控制模型堤门开闭的那台控制台”的模拟物，与沙盘主服务
（``flood_sandbox.api``）是**两个独立进程、两个独立 SQLite 文件**，双方只通过
HTTP/JSON 接口交互。控制台是本场演示中每道门**实际位置**的唯一事实源。

管线与可复现故障
================

每条开关指令在控制台内有两个推进阶段，状态保存在 SQLite，重启不丢：

1. 送达阶段：``in_transit/staged`` —— 指令已到控制台进程但还在“延迟送达”管道里；
   管理端 ``POST /console/admin/pump {"stage":"delivery"}`` 才把它送入控制核
   （``received/queued`` 并写 ``command_received`` 事件）。
2. 动作阶段：``queued`` —— 控制核已收到但尚未动作；
   ``pump {"stage":"action"}``（或正常模式下提交即处理）按事件顺序逐条裁决：
   - 指令引用的接管（handover）仍是该门当前任次 -> 真正改门位，``acted``；
   - 已被更新的接管取代（哪怕同一组重新接手）-> ``rejected/tenure_superseded``，门不动；
   - 引用的接管在控制台不存在 -> ``rejected/unknown_handover``。

故障注入（运行时内存态，重启清空；管理面在 down 时仍可用以便解除）：

* ``delivery_delay``：新指令停在送达暂存（HTTP 202），复现“指令延迟送达”；
* ``action_delay``：新指令收到后停在 queued，复现“收到指令但延迟动作”；
* ``receipt_lost``：指令照常落库并动作，但提交响应在回程丢失（HTTP 503
  ``ConsoleReceiptLost``），沙盘只能靠 GET 对账发现已动作；
* ``down``：所有数据面接口返回 503，模拟控制台暂时不可达（交接可停留待确认）。

另外直接 kill/重启本进程（``python3 -m flood_sandbox.console --db ...``）可验证
双端独立重启：门位、接管任次、指令与事件序号都在 SQLite 里，重启后可继续推进。
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Optional

from .drill import coerce_edge_key
from .errors import (
    ConsoleReceiptLost,
    ConsoleUnavailableError,
    FloodSandboxError,
    NotFoundError,
    StateError,
    ValidationError,
)

# 指令阶段 / 状态
STAGE_IN_TRANSIT = "in_transit"
STAGE_RECEIVED = "received"
CMD_STAGED = "staged"
CMD_QUEUED = "queued"
CMD_ACTED = "acted"
CMD_REJECTED = "rejected"

# 故障种类
FAULT_NONE = "none"
FAULT_DELIVERY_DELAY = "delivery_delay"
FAULT_ACTION_DELAY = "action_delay"
FAULT_RECEIPT_LOST = "receipt_lost"
FAULT_DOWN = "down"
FAULTS = (
    FAULT_NONE,
    FAULT_DELIVERY_DELAY,
    FAULT_ACTION_DELAY,
    FAULT_RECEIPT_LOST,
    FAULT_DOWN,
)

# 事件种类
EVT_DEMO_REGISTERED = "demo_registered"
EVT_HANDOVER = "handover_confirmed"
EVT_COMMAND_RECEIVED = "command_received"
EVT_COMMAND_ACTION = "command_action"


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _canonical_hash(obj: Any) -> str:
    """对语义内容做稳定哈希（请求编号本身是主键，不参与内容指纹）。"""
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


class GateConsole:
    """由独立 SQLite 支撑的堤门控制台：实际门态 + 接管任次 + 指令管线 + 事件序。"""

    def __init__(self, db_path: str = ":memory:"):
        self.db_path = db_path
        # 故障注入是运行时演练开关，刻意不持久化：进程重启即恢复正常。
        self.fault: Optional[str] = None
        self._closed = False
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._init_schema()
        self._conn.commit()

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS console_demos (
                demo_id      TEXT PRIMARY KEY,
                version      INTEGER,
                width        INTEGER NOT NULL,
                height       INTEGER NOT NULL,
                gates_json   TEXT NOT NULL,
                content_hash TEXT NOT NULL,
                created_at   TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS console_gates (
                demo_id    TEXT NOT NULL,
                edge       TEXT NOT NULL,
                closed     INTEGER NOT NULL,
                updated_seq INTEGER,
                PRIMARY KEY (demo_id, edge)
            );
            CREATE TABLE IF NOT EXISTS console_handovers (
                request_id   TEXT PRIMARY KEY,
                demo_id      TEXT NOT NULL,
                edge         TEXT NOT NULL,
                group_id     TEXT NOT NULL,
                tenure_no    INTEGER NOT NULL,
                seq          INTEGER NOT NULL,
                content_hash TEXT NOT NULL,
                created_at   TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS console_commands (
                request_id   TEXT PRIMARY KEY,
                demo_id      TEXT NOT NULL,
                edge         TEXT NOT NULL,
                target_closed INTEGER NOT NULL,
                handover_id  TEXT NOT NULL,
                content_hash TEXT NOT NULL,
                stage        TEXT NOT NULL,
                state        TEXT NOT NULL,
                changed      INTEGER,
                actual_closed INTEGER,
                reject_reason TEXT,
                seq          INTEGER,
                action_seq   INTEGER,
                created_at   TEXT NOT NULL,
                received_at  TEXT,
                acted_at     TEXT
            );
            CREATE TABLE IF NOT EXISTS console_events (
                seq        INTEGER PRIMARY KEY AUTOINCREMENT,
                demo_id    TEXT NOT NULL,
                kind       TEXT NOT NULL,
                request_id TEXT,
                edge       TEXT,
                detail_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_console_events_demo ON console_events(demo_id, seq);
            CREATE INDEX IF NOT EXISTS idx_console_cmds_demo ON console_commands(demo_id, created_at);
            CREATE INDEX IF NOT EXISTS idx_console_ho_demo_edge ON console_handovers(demo_id, edge, tenure_no);
            """
        )

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._conn.commit()
            self._conn.close()

    # ------------------------------------------------------------------ 故障
    def set_fault(self, kind: Optional[str]) -> dict:
        if kind in (None, FAULT_NONE):
            self.fault = None
        elif kind in FAULTS:
            self.fault = kind
        else:
            raise ValidationError(f"未知控制台故障类型: {kind!r}（可选 {list(FAULTS)}）")
        return {"fault": self.fault or FAULT_NONE}

    def _data_plane(self) -> None:
        """数据面故障 down 时拒绝沙盘的所有读写；管理面不走这里。"""
        if self.fault == FAULT_DOWN:
            raise ConsoleUnavailableError("模拟控制台不可达（故障注入 down）")

    def _event(
        self, demo_id: str, kind: str, *, request_id: Optional[str] = None,
        edge: Optional[str] = None, detail: Optional[dict] = None,
    ) -> int:
        cur = self._conn.execute(
            "INSERT INTO console_events(demo_id, kind, request_id, edge, detail_json, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (demo_id, kind, request_id, edge,
             json.dumps(detail or {}, ensure_ascii=False, sort_keys=True), _utc_now()),
        )
        return int(cur.lastrowid)

    # ------------------------------------------------------------------ 演示登记
    def register_demo(self, payload: dict) -> dict:
        demo_id = payload.get("demo_id")
        if not isinstance(demo_id, str) or not demo_id.strip():
            raise ValidationError("demo_id 必须是非空字符串")
        raw_gates = payload.get("gates")
        if not isinstance(raw_gates, list) or not raw_gates:
            raise ValidationError("gates 必须是非空列表（本场交给控制台的四邻堤门）")
        width = payload.get("width")
        height = payload.get("height")
        if not isinstance(width, int) or isinstance(width, bool) or not isinstance(height, int) \
                or isinstance(height, bool):
            raise ValidationError("width/height 必须是整数")

        gates: list[dict] = []
        seen: set[str] = set()
        for item in raw_gates:
            if not isinstance(item, dict) or "edge" not in item:
                raise ValidationError(f"gate 项必须是 {{'edge': ..., 'initial_closed': bool}}: {item!r}")
            key, _ = coerce_edge_key(item["edge"], width, height)
            if key in seen:
                raise ValidationError(f"控制台演示中堤门重复: {key}")
            seen.add(key)
            initial = item.get("initial_closed", False)
            if not isinstance(initial, bool):
                raise ValidationError(f"门 {key} 的 initial_closed 必须是布尔值")
            gates.append({"edge": key, "initial_closed": initial})

        content = {
            "demo_id": demo_id, "version": payload.get("version"),
            "width": width, "height": height,
            "gates": [{"edge": g["edge"], "initial_closed": g["initial_closed"]} for g in gates],
        }
        hashv = _canonical_hash(content)
        now = _utc_now()
        with self._lock:
            row = self._conn.execute(
                "SELECT content_hash FROM console_demos WHERE demo_id = ?", (demo_id,)
            ).fetchone()
            if row is not None:
                if row["content_hash"] != hashv:
                    raise StateError(
                        f"控制台已登记演示 {demo_id}，但同 demo_id 内容不同（同号变更内容拒绝）")
                view = self.get_demo(demo_id)
                view["replayed"] = True
                return view

            self._conn.execute(
                "INSERT INTO console_demos(demo_id, version, width, height, gates_json, content_hash, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (demo_id, payload.get("version"), width, height,
                 json.dumps([g["edge"] for g in gates], ensure_ascii=False), hashv, now),
            )
            for g in gates:
                self._conn.execute(
                    "INSERT INTO console_gates(demo_id, edge, closed, updated_seq) VALUES (?, ?, ?, NULL)",
                    (demo_id, g["edge"], 1 if g["initial_closed"] else 0),
                )
            self._event(demo_id, EVT_DEMO_REGISTERED,
                        detail={"gates": gates, "version": payload.get("version")})
            self._conn.commit()
            return self.get_demo(demo_id)

    # ------------------------------------------------------------------ 接管
    def post_handover(self, demo_id: str, payload: dict) -> dict:
        self._data_plane()
        request_id = payload.get("request_id")
        group_id = payload.get("group_id")
        if not isinstance(request_id, str) or not request_id.strip():
            raise ValidationError("交接请求编号 request_id 必须是非空字符串")
        if not isinstance(group_id, str) or not group_id.strip():
            raise ValidationError("group_id 必须是非空字符串（接管小组）")
        edge_raw = payload.get("edge")
        if edge_raw is None:
            raise ValidationError("交接必须指定 gate")
        with self._lock:
            demo = self._get_demo_row(demo_id)
            key = self._check_demo_edge(demo, edge_raw)
            hashv = _canonical_hash({"demo_id": demo_id, "edge": key, "group_id": group_id})

            existing = self._conn.execute(
                "SELECT * FROM console_handovers WHERE request_id = ?", (request_id,)
            ).fetchone()
            if existing is not None:
                if existing["content_hash"] != hashv:
                    raise StateError(f"交接请求 {request_id} 同号不同内容，拒绝变更")
                return self._handover_view(existing)

            tenure_no = int(self._conn.execute(
                "SELECT COALESCE(MAX(tenure_no), 0) + 1 AS n FROM console_handovers"
                " WHERE demo_id = ? AND edge = ?", (demo_id, key),
            ).fetchone()["n"])
            seq = self._event(
                demo_id, EVT_HANDOVER, request_id=request_id, edge=key,
                detail={"group_id": group_id, "tenure_no": tenure_no},
            )
            self._conn.execute(
                "INSERT INTO console_handovers(request_id, demo_id, edge, group_id, tenure_no,"
                " seq, content_hash, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (request_id, demo_id, key, group_id, tenure_no, seq, hashv, _utc_now()),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM console_handovers WHERE request_id = ?", (request_id,)
            ).fetchone()
            return self._handover_view(row)

    # ------------------------------------------------------------------ 指令
    def post_command(self, demo_id: str, payload: dict) -> dict:
        """接收一条开关指令。返回控制台记录；``state=='staged'`` 表示延迟送达暂存。"""
        self._data_plane()
        request_id = payload.get("request_id")
        handover_id = payload.get("handover_id")
        target = payload.get("closed")
        if not isinstance(request_id, str) or not request_id.strip():
            raise ValidationError("指令请求编号 request_id 必须是非空字符串")
        if not isinstance(handover_id, str) or not handover_id.strip():
            raise ValidationError("提交指令必须表明自己是哪一次接管的操作方（handover_id）")
        if not isinstance(target, bool):
            raise ValidationError("closed 必须是布尔值（目标开闭位置）")
        with self._lock:
            demo = self._get_demo_row(demo_id)
            key = self._check_demo_edge(demo, payload.get("edge"))
            hashv = _canonical_hash({
                "demo_id": demo_id, "edge": key, "closed": target, "handover_id": handover_id,
            })

            # 幂等优先：同号同内容永远返回原记录（且不再触发故障）。
            existing = self._conn.execute(
                "SELECT * FROM console_commands WHERE request_id = ?", (request_id,)
            ).fetchone()
            if existing is not None:
                if existing["content_hash"] != hashv:
                    raise StateError(f"开关指令 {request_id} 同号不同内容，拒绝变更")
                view = self._command_view(existing)
                view["replayed"] = True
                return view

            now = _utc_now()
            if self.fault == FAULT_DELIVERY_DELAY:
                # 指令进入“延迟送达”管道：控制核尚未收到，不分配 received 事件序号。
                self._conn.execute(
                    "INSERT INTO console_commands(request_id, demo_id, edge, target_closed,"
                    " handover_id, content_hash, stage, state, created_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (request_id, demo_id, key, 1 if target else 0, handover_id, hashv,
                     STAGE_IN_TRANSIT, CMD_STAGED, now),
                )
                self._conn.commit()
                row = self._conn.execute(
                    "SELECT * FROM console_commands WHERE request_id = ?", (request_id,)
                ).fetchone()
                view = self._command_view(row)
                view["delivery"] = "delayed"
                return view

            # 正常送达控制核：先落库 + 写 received 事件，再决定是否立即动作。
            seq = self._event(
                demo_id, EVT_COMMAND_RECEIVED, request_id=request_id, edge=key,
                detail={"target_closed": target, "handover_id": handover_id},
            )
            self._conn.execute(
                "INSERT INTO console_commands(request_id, demo_id, edge, target_closed,"
                " handover_id, content_hash, stage, state, seq, created_at, received_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (request_id, demo_id, key, 1 if target else 0, handover_id, hashv,
                 STAGE_RECEIVED, CMD_QUEUED, seq, now, now),
            )
            self._conn.commit()

            if self.fault != FAULT_ACTION_DELAY:
                self._process_locked(request_id)
                self._conn.commit()

            if self.fault == FAULT_RECEIPT_LOST:
                # 动作（或裁决）已经提交，但回执在回程丢失：用 503 表达“结果未知”。
                row = self._conn.execute(
                    "SELECT * FROM console_commands WHERE request_id = ?", (request_id,)
                ).fetchone()
                raise ConsoleReceiptLost(
                    f"指令 {request_id} 已送达控制台并可能已动作，但回执丢失；请按请求编号对账"
                )
            row = self._conn.execute(
                "SELECT * FROM console_commands WHERE request_id = ?", (request_id,)
            ).fetchone()
            return self._command_view(row)

    def process_one(self, demo_id: str, request_id: str) -> dict:
        self._data_plane()
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM console_commands WHERE request_id = ? AND demo_id = ?",
                (request_id, demo_id),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"控制台不存在指令 {request_id}")
            if row["state"] == CMD_STAGED:
                raise StateError(f"指令 {request_id} 仍在延迟送达暂存，请先 pump delivery")
            self._process_locked(request_id)
            self._conn.commit()
            return self._command_view(
                self._conn.execute(
                    "SELECT * FROM console_commands WHERE request_id = ?", (request_id,)
                ).fetchone()
            )

    def pump(self, stage: str = "all", limit: int = 100) -> dict:
        """推进管线。返回本次发生的送达/动作明细（确定性 FIFO，按事件序号）。"""
        if stage not in ("delivery", "action", "all"):
            raise ValidationError("pump stage 只能是 delivery / action / all")
        limit = int(limit)
        if limit <= 0:
            raise ValidationError("limit 必须是正整数")
        delivered: list[str] = []
        processed: list[dict] = []
        with self._lock:
            if stage in ("delivery", "all"):
                rows = self._conn.execute(
                    "SELECT request_id FROM console_commands WHERE state = ?"
                    " ORDER BY rowid ASC LIMIT ?",
                    (CMD_STAGED, limit),
                ).fetchall()
                for r in rows:
                    rid = r["request_id"]
                    cmd = self._conn.execute(
                        "SELECT * FROM console_commands WHERE request_id = ?", (rid,)
                    ).fetchone()
                    seq = self._event(
                        cmd["demo_id"], EVT_COMMAND_RECEIVED, request_id=rid, edge=cmd["edge"],
                        detail={"target_closed": bool(cmd["target_closed"]),
                                "handover_id": cmd["handover_id"], "delivered_by": "pump"},
                    )
                    self._conn.execute(
                        "UPDATE console_commands SET stage = ?, state = ?, seq = ?, received_at = ?"
                        " WHERE request_id = ?",
                        (STAGE_RECEIVED, CMD_QUEUED, seq, _utc_now(), rid),
                    )
                    delivered.append(rid)
                self._conn.commit()

            if stage in ("action", "all"):
                rows = self._conn.execute(
                    "SELECT request_id FROM console_commands WHERE state = ?"
                    " ORDER BY COALESCE(seq, 1e18) ASC, rowid ASC LIMIT ?",
                    (CMD_QUEUED, limit),
                ).fetchall()
                for r in rows:
                    rid = r["request_id"]
                    self._process_locked(rid)
                    row = self._conn.execute(
                        "SELECT * FROM console_commands WHERE request_id = ?", (rid,)
                    ).fetchone()
                    processed.append(self._command_view(row))
                self._conn.commit()

        return {"stage": stage, "delivered": delivered, "processed": processed,
                "fault": self.fault or FAULT_NONE}

    # ------------------------------------------------------------------ 内部裁决
    def _process_locked(self, request_id: str) -> None:
        """按“指令所属接管是否仍是该门当前任次”裁决并真正动作（调用方持锁）。"""
        cmd = self._conn.execute(
            "SELECT * FROM console_commands WHERE request_id = ?", (request_id,)
        ).fetchone()
        if cmd is None or cmd["state"] in (CMD_ACTED, CMD_REJECTED):
            return
        demo_id, edge = cmd["demo_id"], cmd["edge"]

        ho = self._conn.execute(
            "SELECT * FROM console_handovers WHERE request_id = ?", (cmd["handover_id"],)
        ).fetchone()
        current = self._conn.execute(
            "SELECT request_id FROM console_handovers WHERE demo_id = ? AND edge = ?"
            " ORDER BY tenure_no DESC LIMIT 1",
            (demo_id, edge),
        ).fetchone()
        current_id = current["request_id"] if current else None

        if ho is None or ho["demo_id"] != demo_id or ho["edge"] != edge:
            reason = "unknown_handover"
            self._reject_locked(cmd, reason, current_id)
            return
        if cmd["handover_id"] != current_id:
            self._reject_locked(cmd, "tenure_superseded", current_id)
            return

        gate = self._conn.execute(
            "SELECT closed FROM console_gates WHERE demo_id = ? AND edge = ?",
            (demo_id, edge),
        ).fetchone()
        if gate is None:  # 理论上登记时已建
            raise StateError(f"控制台缺少门 {edge} 的实际位置记录")
        from_closed = bool(gate["closed"])
        to_closed = bool(cmd["target_closed"])
        changed = int(from_closed != to_closed)
        action_seq = self._event(
            demo_id, EVT_COMMAND_ACTION, request_id=request_id, edge=edge,
            detail={"outcome": CMD_ACTED, "from_closed": from_closed,
                    "to_closed": to_closed, "changed": bool(changed),
                    "handover_id": cmd["handover_id"]},
        )
        self._conn.execute(
            "UPDATE console_gates SET closed = ?, updated_seq = ? WHERE demo_id = ? AND edge = ?",
            (1 if to_closed else 0, action_seq, demo_id, edge),
        )
        self._conn.execute(
            "UPDATE console_commands SET state = ?, changed = ?, actual_closed = ?,"
            " reject_reason = NULL, action_seq = ?, acted_at = ? WHERE request_id = ?",
            (CMD_ACTED, changed, 1 if to_closed else 0, action_seq, _utc_now(), request_id),
        )

    def _reject_locked(self, cmd: sqlite3.Row, reason: str, current_id: Optional[str]) -> None:
        action_seq = self._event(
            cmd["demo_id"], EVT_COMMAND_ACTION, request_id=cmd["request_id"], edge=cmd["edge"],
            detail={"outcome": CMD_REJECTED, "reason": reason,
                    "handover_id": cmd["handover_id"], "current_handover_id": current_id},
        )
        self._conn.execute(
            "UPDATE console_commands SET state = ?, reject_reason = ?, action_seq = ?, acted_at = ?"
            " WHERE request_id = ?",
            (CMD_REJECTED, reason, action_seq, _utc_now(), cmd["request_id"]),
        )

    # ------------------------------------------------------------------ 查询
    def health(self) -> dict:
        return {"ok": True, "service": "gate-console", "fault": self.fault or FAULT_NONE}

    def get_demo(self, demo_id: str) -> dict:
        self._data_plane()
        with self._lock:
            demo = self._get_demo_row(demo_id)
            edge_keys = json.loads(demo["gates_json"])
            gates: list[dict] = []
            actual: dict[str, bool] = {}
            for edge in edge_keys:
                g = self._conn.execute(
                    "SELECT closed, updated_seq FROM console_gates WHERE demo_id = ? AND edge = ?",
                    (demo_id, edge),
                ).fetchone()
                closed = bool(g["closed"]) if g else False
                actual[edge] = closed
                cur_ho = self._conn.execute(
                    "SELECT request_id, group_id, tenure_no, seq FROM console_handovers"
                    " WHERE demo_id = ? AND edge = ? ORDER BY tenure_no DESC LIMIT 1",
                    (demo_id, edge),
                ).fetchone()
                gates.append({
                    "edge": edge,
                    "closed": closed,
                    "updated_seq": g["updated_seq"] if g else None,
                    "current_handover": (
                        {"request_id": cur_ho["request_id"], "group_id": cur_ho["group_id"],
                         "tenure_no": cur_ho["tenure_no"], "seq": cur_ho["seq"]}
                        if cur_ho else None),
                })
            return {
                "demo_id": demo_id,
                "version": demo["version"],
                "width": demo["width"],
                "height": demo["height"],
                "gates": gates,
                "actual_gates": actual,
                "fault_mode": self.fault or FAULT_NONE,
                "created_at": demo["created_at"],
            }

    def list_commands(self, demo_id: str) -> list[dict]:
        self._data_plane()
        with self._lock:
            self._get_demo_row(demo_id)
            rows = self._conn.execute(
                "SELECT * FROM console_commands WHERE demo_id = ?"
                " ORDER BY COALESCE(seq, 1e18) ASC, rowid ASC", (demo_id,)
            ).fetchall()
            return [self._command_view(r) for r in rows]

    def get_command(self, demo_id: str, request_id: str) -> dict:
        self._data_plane()
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM console_commands WHERE request_id = ? AND demo_id = ?",
                (request_id, demo_id),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"控制台不存在指令 {request_id}")
            return self._command_view(row)

    def list_events(self, demo_id: str) -> list[dict]:
        self._data_plane()
        with self._lock:
            self._get_demo_row(demo_id)
            rows = self._conn.execute(
                "SELECT seq, demo_id, kind, request_id, edge, detail_json, created_at"
                " FROM console_events WHERE demo_id = ? ORDER BY seq ASC", (demo_id,)
            ).fetchall()
            return [{
                "seq": r["seq"], "kind": r["kind"], "request_id": r["request_id"],
                "edge": r["edge"], "detail": json.loads(r["detail_json"]),
                "created_at": r["created_at"],
            } for r in rows]

    def admin_queue(self) -> dict:
        with self._lock:
            staged = [self._command_view(r) for r in self._conn.execute(
                "SELECT * FROM console_commands WHERE state = ? ORDER BY rowid", (CMD_STAGED,))]
            queued = [self._command_view(r) for r in self._conn.execute(
                "SELECT * FROM console_commands WHERE state = ? ORDER BY COALESCE(seq, 1e18)",
                (CMD_QUEUED,))]
            return {"fault": self.fault or FAULT_NONE, "staged": staged, "queued": queued}

    # ------------------------------------------------------------------ 视图/校验
    def _get_demo_row(self, demo_id: str) -> sqlite3.Row:
        row = self._conn.execute("SELECT * FROM console_demos WHERE demo_id = ?", (demo_id,)).fetchone()
        if row is None:
            raise NotFoundError(f"控制台尚未登记演示 {demo_id}（沙盘应先调用 /console/demos）")
        return row

    def _check_demo_edge(self, demo: sqlite3.Row, raw_edge: Any) -> str:
        key, _ = coerce_edge_key(raw_edge, demo["width"], demo["height"])
        if key not in json.loads(demo["gates_json"]):
            raise ValidationError(f"边 {key} 不是演示 {demo['demo_id']} 指定的四邻堤门之一")
        return key

    @staticmethod
    def _handover_view(r: sqlite3.Row) -> dict:
        return {
            "request_id": r["request_id"], "demo_id": r["demo_id"], "edge": r["edge"],
            "group_id": r["group_id"], "tenure_no": r["tenure_no"], "seq": r["seq"],
            "created_at": r["created_at"],
        }

    @staticmethod
    def _command_view(r: sqlite3.Row) -> dict:
        return {
            "request_id": r["request_id"], "demo_id": r["demo_id"], "edge": r["edge"],
            "target_closed": bool(r["target_closed"]), "handover_id": r["handover_id"],
            "stage": r["stage"], "state": r["state"],
            "changed": (None if r["changed"] is None else bool(r["changed"])),
            "actual_closed": (None if r["actual_closed"] is None else bool(r["actual_closed"])),
            "reject_reason": r["reject_reason"],
            "seq": r["seq"], "action_seq": r["action_seq"],
            "created_at": r["created_at"],
            "received_at": r["received_at"], "acted_at": r["acted_at"],
        }


# --------------------------------------------------------------------------- HTTP 适配
class ConsoleHTTPHandler(BaseHTTPRequestHandler):
    console: GateConsole = None  # type: ignore[assignment]

    def log_message(self, fmt: str, *args: Any) -> None:
        print(f"[console-http] {self.address_string()} {fmt % args}")

    def _send(self, status: int, payload: Any) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except json.JSONDecodeError as exc:
            raise ValidationError(f"请求体不是合法 JSON: {exc}")
        if not isinstance(data, dict):
            raise ValidationError("请求体必须是 JSON 对象")
        return data

    def do_GET(self) -> None:  # noqa: N802
        self._dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")

    def _dispatch(self, method: str) -> None:
        from urllib.parse import urlsplit

        path = urlsplit(self.path).path.rstrip("/") or "/"
        c = self.console
        try:
            body = self._read_json() if method == "POST" else {}
            route = self._match(method, path, body)
            if route is None:
                self._send(404, {"error": f"控制台无此路由: {method} {path}", "type": "NotFoundError"})
                return
            status, payload = route
            self._send(status, payload)
        except FloodSandboxError as exc:
            self._send(exc.http_status, {"error": str(exc), "type": type(exc).__name__})
        except Exception as exc:  # 兜底，避免连接被静默掐断
            self._send(500, {"error": f"控制台内部错误: {exc}", "type": type(exc).__name__})

    def _match(self, method: str, path: str, body: dict) -> Optional[tuple[int, dict]]:
        c = self.console

        def ok(payload: Any, status: int = 200) -> tuple[int, dict]:
            return status, payload

        # 健康检查始终可用（即使故障 down）。
        if method == "GET" and path == "/health":
            return ok(c.health())

        routes = [
            ("POST", r"^/console/demos$", lambda b: ok(c.register_demo(b))),
            ("GET", r"^/console/demos/(?P<did>[^/]+)$",
             lambda b, did: ok(c.get_demo(did))),
            ("POST", r"^/console/demos/(?P<did>[^/]+)/handovers$",
             lambda b, did: ok(c.post_handover(did, b))),
            ("POST", r"^/console/demos/(?P<did>[^/]+)/commands$",
             lambda b, did: self._submit_command(did, b)),
            ("GET", r"^/console/demos/(?P<did>[^/]+)/commands$",
             lambda b, did: ok({"commands": c.list_commands(did)})),
            ("GET", r"^/console/demos/(?P<did>[^/]+)/commands/(?P<rid>[^/]+)$",
             lambda b, did, rid: ok(c.get_command(did, rid))),
            ("POST", r"^/console/demos/(?P<did>[^/]+)/commands/(?P<rid>[^/]+)/process$",
             lambda b, did, rid: ok(c.process_one(did, rid))),
            ("GET", r"^/console/demos/(?P<did>[^/]+)/events$",
             lambda b, did: ok({"events": c.list_events(did)})),
            ("GET", r"^/console/admin/queue$", lambda b: ok(c.admin_queue())),
            ("POST", r"^/console/admin/fault$",
             lambda b: ok(c.set_fault(b.get("kind")))),
            ("POST", r"^/console/admin/pump$",
             lambda b: ok(c.pump(b.get("stage", "all"), int(b.get("limit", 100))))),
        ]
        for m, pattern, fn in routes:
            if m != method:
                continue
            match = re.match(pattern, path)
            if match:
                return fn(body, **match.groupdict())
        return None

    def _submit_command(self, did: str, body: dict) -> tuple[int, dict]:
        record = self.console.post_command(did, body)
        # 延迟送达暂存用 202 明确表达“尚未进入控制核”。
        status = 202 if record.get("state") == CMD_STAGED else 200
        return status, record


def build_console_server(
    db_path: str, host: str = "127.0.0.1", port: int = 8010,
) -> tuple[ThreadingHTTPServer, GateConsole]:
    """组装控制台 + HTTP 服务器，返回二者便于测试与独立重启。"""
    console = GateConsole(db_path)
    ConsoleHTTPHandler.console = console
    httpd = ThreadingHTTPServer((host, port), ConsoleHTTPHandler)
    return httpd, console


def main() -> None:
    parser = argparse.ArgumentParser(description="课堂堤门模拟控制台（独立服务）")
    parser.add_argument("--db", default="gate_console.db", help="控制台 SQLite 路径")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8010)
    args = parser.parse_args()

    httpd, console = build_console_server(args.db, args.host, args.port)
    print(f"堤门模拟控制台已启动: http://{args.host}:{args.port} （DB={args.db}）")
    print("故障注入: POST /console/admin/fault {\"kind\":\"delivery_delay|"
          "action_delay|receipt_lost|down|none\"}")
    print("管线推进: POST /console/admin/pump {\"stage\":\"delivery|action|all\"}")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        console.close()


if __name__ == "__main__":
    main()

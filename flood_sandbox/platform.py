"""模拟出款台。

独立于沙盘主服务的持久化组件，拥有自己的 SQLite 文件：

* 每个付款指令由调用方（沙盘服务）分配全局唯一、单调可比对的操作号 ``OP-n``；
* 出款台按操作号幂等：同一个操作号重复提交永远返回同一条记录，不会重复出款；
* 指令状态机为 ``inflight -> success | failed``，终态不可更改；
* 支持手动模式（先挂 inflight，管理员之后明确确认成功或拒绝），
  用于演练“等待台端结果期间”的各种并发情形；
* 内置故障注入钩子，可以模拟“请求没送到”和“台端已记账但响应丢失”两类故障，
  配合服务端重启后的对账逻辑验证 at-least-once 安全性。
"""

from __future__ import annotations

import sqlite3
import threading
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from .errors import NotFoundError, PlatformError, StateError, ValidationError

# 台端指令终态 / 中间态常量
INFLIGHT = "inflight"
SUCCESS = "success"
FAILED = "failed"
_TERMINAL = (SUCCESS, FAILED)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class PayoutPlatform:
    """一个由 SQLite 支撑的、可重启的模拟出款台。"""

    def __init__(self, db_path: str = ":memory:", auto_settle: bool = True):
        """
        参数
        ----
        db_path:
            SQLite 文件路径；``:memory:`` 用于单元测试。
        auto_settle:
            True（默认）时提交即出结果；False 时指令先停在 inflight，
            需要调用 :meth:`settle` 手动确认成功或拒绝。
        """
        self.db_path = db_path
        self.auto_settle = auto_settle
        # 自动模式下的默认裁决；练习时可翻成 False 模拟台端明确拒绝。
        self.auto_succeed = True
        # 故障钩子：f(op_id, amount)，抛异常即模拟通信故障。
        self.fault: Optional[Callable[[str, int], None]] = None
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._init_schema()
        self._conn.commit()

    def _init_schema(self) -> None:
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS operations (
                op_id      TEXT PRIMARY KEY,
                amount     INTEGER NOT NULL CHECK (amount > 0),
                status     TEXT NOT NULL CHECK (status IN ('inflight','success','failed')),
                detail     TEXT,
                created_at TEXT NOT NULL,
                settled_at TEXT
            )
            """
        )

    def close(self) -> None:
        with self._lock:
            if getattr(self, "_closed", False):
                return
            self._closed = True
            self._conn.commit()
            self._conn.close()

    # ------------------------------------------------------------------ 故障注入
    def set_fault(self, kind: Optional[str]) -> None:
        """设置故障模式。

        * ``None``：无故障；
        * ``"down"``：请求根本送不到台端（台端不留痕），模拟网络/宕机；
        * ``"lost"``：台端已把指令记为 inflight，但响应在回程丢失，调用方面对未知结果。
        """
        if kind is None:
            self.fault = None
        elif kind == "down":
            def _down(op_id: str, amount: int) -> None:
                raise PlatformError("出款台不可达（模拟宕机）")
            self.fault = _down
        elif kind == "lost":
            def _lost(op_id: str, amount: int) -> None:
                raise PlatformError("出款台响应丢失（指令可能已受理）")
            self.fault = _lost
        else:
            raise ValidationError(f"未知故障类型: {kind!r}")

    # ------------------------------------------------------------------ 核心接口
    def submit(self, op_id: str, amount: int) -> dict[str, Any]:
        """提交一条付款指令；同操作号重试是幂等的，返回台端当前记录。"""
        if not isinstance(amount, int) or isinstance(amount, bool) or amount <= 0:
            raise ValidationError("出款金额必须是正整数")
        with self._lock:
            existing = self._get_row(op_id)
            if existing is not None:
                # 幂等重试：无论之前提交时发生过什么，都只回传同一条记录。
                return dict(existing)

            now = _utc_now()
            # “响应丢失”故障需要先落账再抛错；宕机故障则在落账前抛错。
            lost_after_insert = False
            if self.fault is not None:
                try:
                    self.fault(op_id, amount)
                except PlatformError as exc:
                    if "响应丢失" not in str(exc):
                        raise
                    lost_after_insert = True

            if lost_after_insert:
                self._conn.execute(
                    "INSERT INTO operations(op_id, amount, status, detail, created_at, settled_at)"
                    " VALUES (?, ?, 'inflight', ?, ?, NULL)",
                    (op_id, amount, "响应丢失时已受理", now),
                )
                self._conn.commit()
                raise PlatformError(f"操作 {op_id} 已送达但响应丢失，台端状态为 inflight")

            status = INFLIGHT
            settled_at: Optional[str] = None
            detail: Optional[str] = None
            if self.auto_settle:
                status = SUCCESS if self.auto_succeed else FAILED
                settled_at = now
                detail = "自动出款成功" if self.auto_succeed else "台端明确拒绝"

            self._conn.execute(
                "INSERT INTO operations(op_id, amount, status, detail, created_at, settled_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (op_id, amount, status, detail, now, settled_at),
            )
            self._conn.commit()
            return dict(self._get_row(op_id))  # type: ignore[arg-type]

    def settle(self, op_id: str, status: str, detail: Optional[str] = None) -> dict[str, Any]:
        """手动把一条 inflight 指令明确裁决为 success 或 failed。"""
        if status not in _TERMINAL:
            raise ValidationError("裁决结果只能是 success 或 failed")
        with self._lock:
            row = self._get_row(op_id)
            if row is None:
                raise NotFoundError(f"出款台不存在操作号 {op_id}")
            if row["status"] in _TERMINAL:
                # 终态重复裁决保持幂等，原样返回。
                return dict(row)
            self._conn.execute(
                "UPDATE operations SET status = ?, detail = ?, settled_at = ? WHERE op_id = ?",
                (status, detail, _utc_now(), op_id),
            )
            self._conn.commit()
            return dict(self._get_row(op_id))  # type: ignore[arg-type]

    def get(self, op_id: str) -> dict[str, Any]:
        # 故障注入下，查询也应失败，模拟台端整体不可达（对账会据此安全跳过）。
        if self.fault is not None:
            self.fault(op_id, 0)
        with self._lock:
            row = self._get_row(op_id)
            if row is None:
                raise NotFoundError(f"出款台不存在操作号 {op_id}")
            return dict(row)

    def list_inflight(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM operations WHERE status = 'inflight' ORDER BY op_id"
            ).fetchall()
            return [dict(r) for r in rows]

    def _get_row(self, op_id: str) -> Optional[sqlite3.Row]:
        return self._conn.execute(
            "SELECT * FROM operations WHERE op_id = ?", (op_id,)
        ).fetchone()

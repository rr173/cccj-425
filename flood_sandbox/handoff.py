"""课堂堤门交接演示：沙盘服务侧的持久化与编排（``FloodService`` mixin）。

职责边界（题设）
================

* 沙盘服务是老师/学生面对的“现有 HTTP 服务”：开立演示（绑定一张冻结图 + 恰好
  四道四邻堤门，初态取自冻结快照，其余边沿用冻结图）、受理接管请求与开关指令、
  保存每个请求的编号/内容指纹/受理状态/与控制台对账后的实际结果。
* 模拟控制台（``flood_sandbox.console.GateConsole``，独立进程 + 独立 SQLite）
  才持有每道门的**实际开闭位置**与接管任次；沙盘通过
  :class:`flood_sandbox.console_client.ConsoleClient` 只经 HTTP 与它交互。
* “受理”与“真正动作”分离：指令在沙盘落库即受理；是否送达、是否动作、是否因
  交接被取消资格，由控制台管线裁决，沙盘靠即时转发 + 对账同步结论。

关键语义落地
============

* 交接/指令都带客户端请求编号；``(编号, 内容指纹)`` 幂等：同号同内容重送返回
  原记录，同号不同内容 409。
* 交接先在沙盘落 ``pending_confirmation``，控制台确认后才 ``confirmed``；
  控制台不可达时永远停在待确认，任何视图都不得宣称成功。
* 指令提交时必须引用一道**本门、已确认**的接管（哪一次接管的操作方）；
  引用已被取代的旧任次的指令仍可被受理（它是“卡住的旧指令”），但控制台在
  动作时刻按当前任次裁决为 ``rejected/tenure_superseded``，门不动。
* 交接不重置门位：新任次基于控制台记录的实际位置继续；交接前已实际动作的旧
  指令保持 ``acted/success``。同一组日后再接手会生成新的任次号，上一任指令
  同样失去资格。
* 淹水查询用控制台**当前实际门态**替换冻结快照中这四条边的状态，其余关闭边
  仍取冻结图；控制台取不到时直接 503 明确告知，绝不拿指令目标位置冒充现实。
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Optional

from .errors import (
    ConsoleReceiptLost,
    ConsoleUnavailableError,
    NotFoundError,
    StateError,
    ValidationError,
)
from .geometry import compute_flooded
from .drill import coerce_edge_key

if TYPE_CHECKING:  # pragma: no cover
    from .console_client import ConsoleClient

# 控制台指令管线状态字符串（必须与 flood_sandbox.console 中的取值一致）。
# 这里刻意不 ``from .console import ...``：否则 ``python -m flood_sandbox.console``
# 执行前，包初始化经 service -> handoff 提前载入 console 模块，触发 runpy 警告。
CONSOLE_STATE_STAGED = "staged"
CONSOLE_STATE_QUEUED = "queued"
CONSOLE_STATE_ACTED = "acted"
CONSOLE_STATE_REJECTED = "rejected"

DEMO_ID_PREFIX = "HND"

# 交接状态
HANDOVER_PENDING = "pending_confirmation"
HANDOVER_CONFIRMED = "confirmed"

# 指令生命周期（沙盘视角，随对账推进）
CMD_WAITING_DELIVERY = "waiting_delivery"   # 已受理，尚未成功送到控制台
CMD_DELIVERY_DELAYED = "delivery_delayed"   # 控制台复现“延迟送达”，暂存管道中
CMD_QUEUED_STATE = "queued"                 # 控制台已收到、待动作
CMD_ACTED_STATE = "acted"                   # 控制台已实际动作（成功终态）
CMD_REJECTED_STATE = "rejected"             # 控制台取消动作资格（终态）
CMD_UNKNOWN_STATE = "result_unknown"        # 回执丢失，实际结果待对账

# 受理后结果维度
OUTCOME_PENDING = "pending"
OUTCOME_SUCCESS = "success"
OUTCOME_REJECTED = "rejected"
OUTCOME_UNKNOWN = "unknown"

_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_.\-:一-龥]{1,128}$")


def _handoff_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _content_hash(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


class HandoffMixin:
    """为 ``FloodService`` 增加课堂堤门交接演示能力（共用同一把锁与 SQLite）。"""

    # 由 FloodService.__init__ 注入：ConsoleClient | None
    console: "Optional[ConsoleClient]"

    # ================================================================ 建表
    def _init_handoff_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS handoff_demos (
                demo_id          TEXT PRIMARY KEY,
                name             TEXT,
                version          INTEGER NOT NULL,
                width            INTEGER NOT NULL,
                height           INTEGER NOT NULL,
                gates_json       TEXT NOT NULL,
                initial_json     TEXT NOT NULL,
                actual_json      TEXT NOT NULL,
                provisioned      INTEGER NOT NULL DEFAULT 0,
                actual_synced_at TEXT,
                console_last_error TEXT,
                created_at       TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS handoff_handovers (
                request_id   TEXT PRIMARY KEY,
                demo_id      TEXT NOT NULL,
                edge         TEXT NOT NULL,
                group_id     TEXT NOT NULL,
                content_hash TEXT NOT NULL,
                status       TEXT NOT NULL,
                tenure_no    INTEGER,
                console_seq  INTEGER,
                created_at   TEXT NOT NULL,
                confirmed_at TEXT,
                updated_at   TEXT NOT NULL,
                last_error   TEXT
            );
            CREATE TABLE IF NOT EXISTS handoff_commands (
                request_id    TEXT PRIMARY KEY,
                demo_id       TEXT NOT NULL,
                edge          TEXT NOT NULL,
                target_closed INTEGER NOT NULL,
                handover_id   TEXT NOT NULL,
                group_id      TEXT NOT NULL,
                content_hash  TEXT NOT NULL,
                lifecycle     TEXT NOT NULL,
                delivery_state TEXT NOT NULL,
                outcome       TEXT NOT NULL,
                console_seq   INTEGER,
                action_seq    INTEGER,
                actual_closed INTEGER,
                changed       INTEGER,
                reject_reason TEXT,
                created_at    TEXT NOT NULL,
                accepted_at   TEXT NOT NULL,
                updated_at    TEXT NOT NULL,
                last_error    TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_handoff_ho_demo ON handoff_handovers(demo_id, created_at);
            CREATE INDEX IF NOT EXISTS idx_handoff_cmd_demo ON handoff_commands(demo_id, created_at);
            """
        )

    # ------------------------------------------------------------------ 小工具
    def _require_console(self) -> "ConsoleClient":
        if self.console is None:
            raise ConsoleUnavailableError(
                "沙盘服务未配置模拟控制台地址；启动服务时请加 --console-url "
                "（例如 --console-url http://127.0.0.1:8010）"
            )
        return self.console

    @staticmethod
    def _validate_request_id(request_id: Any, what: str) -> str:
        if not isinstance(request_id, str) or not _REQUEST_ID_RE.match(request_id):
            raise ValidationError(
                f"{what}请求编号 request_id 必须是 1-128 位字母/数字/中文/._-: 且非空: {request_id!r}")
        return request_id

    def _get_handoff_demo_row(self, demo_id: str):
        row = self._conn.execute(
            "SELECT * FROM handoff_demos WHERE demo_id = ?", (demo_id,)
        ).fetchone()
        if row is None:
            raise NotFoundError(f"堤门交接演示 {demo_id} 不存在")
        return row

    def _demo_gate_keys(self, row) -> list[str]:
        return json.loads(row["gates_json"])

    def _check_demo_gate(self, row, gate: Any) -> str:
        key, _ = coerce_edge_key(gate, row["width"], row["height"])
        if key not in self._demo_gate_keys(row):
            raise ValidationError(
                f"边 {key} 不是演示 {row['demo_id']} 指定交给控制台的四道四邻堤门之一")
        return key

    # ================================================================ 开立演示
    def create_handoff_demo(
        self,
        version: int,
        gates: Any,
        name: Optional[str] = None,
    ) -> dict:
        """选一张冻结图开立课堂演示；恰好四道四邻堤门交给控制台。

        四道門的初始开闭严格取自冻结快照（在 ``versions.gates_json`` 关闭边集合中
        即关）；冻结图中其余边的状态在后续淹水计算中原样沿用。
        """
        if not isinstance(version, int) or isinstance(version, bool):
            raise ValidationError("version 必须是整数冻结版本号")
        vrow = self._conn.execute(
            "SELECT * FROM versions WHERE version = ?", (version,)
        ).fetchone()
        if vrow is None:
            raise NotFoundError(f"冻结版 {version} 不存在")
        if not isinstance(gates, (list, tuple)) or isinstance(gates, (str, bytes)):
            raise ValidationError("gates 必须是恰好四条边的列表")
        if len(gates) != 4:
            raise ValidationError(
                f"课堂演示必须指定恰好四道交给控制台操作的四邻堤门，当前收到 {len(gates)} 道")

        keys: list[str] = []
        seen: set[str] = set()
        for raw in gates:
            key, _ = coerce_edge_key(raw, vrow["width"], vrow["height"])
            if key in seen:
                raise ValidationError(f"指定的四道堤门中有重复边: {key}")
            seen.add(key)
            keys.append(key)

        frozen_closed = set(json.loads(vrow["gates_json"]))
        initial = {e: (e in frozen_closed) for e in keys}
        now = _handoff_now()

        with self._lock:
            demo_id = self._next_id(DEMO_ID_PREFIX + "_counter", DEMO_ID_PREFIX)
            self._conn.execute(
                "INSERT INTO handoff_demos(demo_id, name, version, width, height, gates_json,"
                " initial_json, actual_json, provisioned, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?)",
                (demo_id, name, version, vrow["width"], vrow["height"],
                 json.dumps(keys, ensure_ascii=False),
                 json.dumps(initial, ensure_ascii=False, sort_keys=True),
                 json.dumps(initial, ensure_ascii=False, sort_keys=True), now),
            )
            self._conn.commit()
            self._provision_console(demo_id)
            self._conn.commit()
            return self.get_handoff_demo(demo_id)

    def _provision_console(self, demo_id: str) -> bool:
        """把演示与初态登记到控制台（幂等）；控制台不可达时留待对账。

        返回是否已在控制台侧就绪。调用方需持有 ``self._lock``。
        """
        row = self._get_handoff_demo_row(demo_id)
        if row["provisioned"]:
            return True
        client = self.console
        if client is None:
            self._set_demo_error(demo_id, "沙盘服务未配置模拟控制台地址（--console-url）")
            return False
        initial = json.loads(row["initial_json"])
        try:
            snap = client.register_demo({
                "demo_id": demo_id,
                "version": row["version"],
                "width": row["width"],
                "height": row["height"],
                "gates": [
                    {"edge": e, "initial_closed": bool(initial[e])}
                    for e in self._demo_gate_keys(row)
                ],
            })
        except ConsoleUnavailableError as exc:
            self._set_demo_error(demo_id, str(exc))
            return False
        actual = snap.get("actual_gates") or initial
        self._conn.execute(
            "UPDATE handoff_demos SET provisioned = 1, actual_json = ?, actual_synced_at = ?,"
            " console_last_error = NULL WHERE demo_id = ?",
            (json.dumps(actual, ensure_ascii=False, sort_keys=True), _handoff_now(), demo_id),
        )
        return True

    def _set_demo_error(self, demo_id: str, error: str) -> None:
        self._conn.execute(
            "UPDATE handoff_demos SET console_last_error = ? WHERE demo_id = ?",
            (error[:500], demo_id),
        )

    # ================================================================ 老师交接
    def create_handoff(
        self, demo_id: str, request_id: Any, gate: Any, group_id: Any,
    ) -> dict:
        """老师指定某道门由哪个组接管（一次接管 = 一个带编号的任次）。

        同号同内容重送返回原记录并顺手补推待确认；同号不同内容 409。
        控制台不可达时记录保持 ``pending_confirmation``，响应明确 ``confirmed=false``。
        """
        rid = self._validate_request_id(request_id, "交接")
        if not isinstance(group_id, str) or not group_id.strip() or len(group_id) > 64:
            raise ValidationError("group_id 必须是 1-64 字符的小组名称")
        with self._lock:
            row = self._get_handoff_demo_row(demo_id)
            edge = self._check_demo_gate(row, gate)
            content = {"demo_id": demo_id, "edge": edge, "group_id": group_id.strip()}
            hashv = _content_hash(content)
            now = _handoff_now()

            existing = self._conn.execute(
                "SELECT * FROM handoff_handovers WHERE request_id = ?", (rid,)
            ).fetchone()
            if existing is not None:
                if existing["content_hash"] != hashv:
                    raise StateError(
                        f"交接请求编号 {rid} 已用于不同内容（同号变更内容被拒绝）")
                if existing["status"] == HANDOVER_PENDING:
                    self._push_handover(rid)
                    self._conn.commit()
                view = self.get_handoff_handover(demo_id, rid)
                view["replayed"] = True
                return view

            self._conn.execute(
                "INSERT INTO handoff_handovers(request_id, demo_id, edge, group_id,"
                " content_hash, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (rid, demo_id, edge, group_id.strip(), hashv, HANDOVER_PENDING, now, now),
            )
            self._push_handover(rid)
            self._conn.commit()
            return self.get_handoff_handover(demo_id, rid)

    def _push_handover(self, request_id: str) -> bool:
        """把一条待确认交接送达控制台；成功则置 confirmed。调用方持锁。"""
        ho = self._conn.execute(
            "SELECT * FROM handoff_handovers WHERE request_id = ?", (request_id,)
        ).fetchone()
        if ho is None or ho["status"] == HANDOVER_CONFIRMED:
            return bool(ho is not None)
        if not self._provision_console(ho["demo_id"]):
            return False
        client = self._require_console()
        try:
            rec = client.post_handover(ho["demo_id"], {
                "request_id": request_id, "edge": ho["edge"], "group_id": ho["group_id"],
            })
        except ConsoleUnavailableError as exc:
            self._conn.execute(
                "UPDATE handoff_handovers SET last_error = ?, updated_at = ? WHERE request_id = ?",
                (str(exc)[:500], _handoff_now(), request_id),
            )
            return False
        self._conn.execute(
            "UPDATE handoff_handovers SET status = ?, tenure_no = ?, console_seq = ?,"
            " confirmed_at = ?, updated_at = ?, last_error = NULL WHERE request_id = ?",
            (HANDOVER_CONFIRMED, rec.get("tenure_no"), rec.get("seq"),
             _handoff_now(), _handoff_now(), request_id),
        )
        return True

    # ================================================================ 学生开关指令
    def submit_handoff_command(
        self,
        demo_id: str,
        request_id: Any,
        gate: Any,
        closed: Any,
        handover_id: Any,
    ) -> dict:
        """学生以“某一次接管的操作方”身份提交开关指令。

        沙盘只负责受理与持久化；真正动作由控制台管线按任次资格裁决。
        """
        rid = self._validate_request_id(request_id, "开关指令")
        if not isinstance(closed, bool):
            raise ValidationError("closed（目标位置）必须是布尔值：true=关闭，false=开启")
        if not isinstance(handover_id, str) or not handover_id.strip():
            raise ValidationError("必须用 handover_id 表明自己是哪一次接管的操作方")
        with self._lock:
            row = self._get_handoff_demo_row(demo_id)
            edge = self._check_demo_gate(row, gate)

            ho = self._conn.execute(
                "SELECT * FROM handoff_handovers WHERE request_id = ? AND demo_id = ?",
                (handover_id, demo_id),
            ).fetchone()
            if ho is None:
                raise ValidationError(
                    f"接管编号 {handover_id!r} 不属于演示 {demo_id}，无法表明操作方身份")
            if ho["edge"] != edge:
                raise ValidationError(
                    f"指令门 {edge} 与接管 {handover_id} 对应的门 {ho['edge']} 不一致")
            if ho["status"] != HANDOVER_CONFIRMED:
                raise StateError(
                    f"接管 {handover_id} 尚未经控制台确认成功（待确认），"
                    "不能以该次接管操作方身份提交指令")

            content = {
                "demo_id": demo_id, "edge": edge, "closed": closed,
                "handover_id": handover_id,
            }
            hashv = _content_hash(content)
            now = _handoff_now()

            existing = self._conn.execute(
                "SELECT * FROM handoff_commands WHERE request_id = ?", (rid,)
            ).fetchone()
            if existing is not None:
                if existing["content_hash"] != hashv:
                    raise StateError(
                        f"开关指令编号 {rid} 已用于不同内容（同号变更内容被拒绝）")
                self._forward_command(rid)
                self._conn.commit()
                view = self.get_handoff_command(demo_id, rid)
                view["replayed"] = True
                return view

            self._conn.execute(
                "INSERT INTO handoff_commands(request_id, demo_id, edge, target_closed,"
                " handover_id, group_id, content_hash, lifecycle, delivery_state, outcome,"
                " created_at, accepted_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (rid, demo_id, edge, 1 if closed else 0, handover_id, ho["group_id"], hashv,
                 CMD_WAITING_DELIVERY, "not_sent", OUTCOME_PENDING, now, now, now),
            )
            self._forward_command(rid)
            self._conn.commit()
            return self.get_handoff_command(demo_id, rid)

    def _forward_command(self, request_id: str) -> None:
        """把已受理指令转发控制台并即时采纳其当前状态；任何通信故障都安全落为待对账。

        调用方持锁。
        """
        cmd = self._conn.execute(
            "SELECT * FROM handoff_commands WHERE request_id = ?", (request_id,)
        ).fetchone()
        if cmd is None:
            return
        if not self._provision_console(cmd["demo_id"]):
            return  # 控制台不可达：保持 waiting_delivery/not_sent
        client = self._require_console()
        try:
            status, rec = client.post_command(cmd["demo_id"], {
                "request_id": request_id,
                "edge": cmd["edge"],
                "closed": bool(cmd["target_closed"]),
                "handover_id": cmd["handover_id"],
            })
        except ConsoleReceiptLost as exc:
            # 控制台在抛错前已提交动作/裁决；结果未知，等对账 GET 定论。
            self._update_command(request_id, {
                "lifecycle": CMD_UNKNOWN_STATE, "delivery_state": "delivered",
                "outcome": OUTCOME_UNKNOWN, "last_error": str(exc)[:500],
            })
            return
        except ConsoleUnavailableError as exc:
            self._update_command(request_id, {
                "lifecycle": CMD_WAITING_DELIVERY, "delivery_state": "not_sent",
                "last_error": str(exc)[:500],
            })
            return
        self._adopt_console_command(request_id, rec, http_status=status)

    def _adopt_console_command(
        self, request_id: str, rec: dict, http_status: int = 200,
    ) -> None:
        """把控制台指令记录的状态同步到沙盘行（调用方持锁）。"""
        state = rec.get("state")
        updates: dict[str, Any] = {
            "console_seq": rec.get("seq"),
            "action_seq": rec.get("action_seq"),
            "last_error": None,
            "updated_at": _handoff_now(),
        }
        if state == CONSOLE_STATE_STAGED or http_status == 202 or rec.get("delivery") == "delayed":
            updates.update(lifecycle=CMD_DELIVERY_DELAYED, delivery_state="staged",
                           outcome=OUTCOME_PENDING)
        elif state == CONSOLE_STATE_QUEUED:
            updates.update(lifecycle=CMD_QUEUED_STATE, delivery_state="delivered",
                           outcome=OUTCOME_PENDING)
        elif state == CONSOLE_STATE_ACTED:
            actual_closed = (bool(rec["actual_closed"])
                             if rec.get("actual_closed") is not None else None)
            updates.update(
                lifecycle=CMD_ACTED_STATE, delivery_state="delivered",
                outcome=OUTCOME_SUCCESS,
                actual_closed=(1 if actual_closed else 0) if actual_closed is not None else None,
                changed=(1 if rec.get("changed") else 0)
                if rec.get("changed") is not None else None,
                reject_reason=None,
            )
            self._merge_cached_actual(request_id, rec.get("edge"), actual_closed)
        elif state == CONSOLE_STATE_REJECTED:
            updates.update(
                lifecycle=CMD_REJECTED_STATE, delivery_state="delivered",
                outcome=OUTCOME_REJECTED,
                reject_reason=rec.get("reject_reason"),
            )
        else:
            # 未知控制台状态：保持现状，只记录序号。
            updates["last_error"] = f"未识别的控制台指令状态: {state!r}"
        self._update_command(request_id, updates)

    def _update_command(self, request_id: str, updates: dict) -> None:
        if not updates:
            return
        cols = ", ".join(f"{k} = ?" for k in updates)
        params = list(updates.values()) + [request_id]
        self._conn.execute(
            f"UPDATE handoff_commands SET {cols} WHERE request_id = ?", params)

    def _merge_cached_actual(
        self, request_id: str, edge: Optional[str], actual_closed: Optional[bool],
    ) -> None:
        """指令在控制台已动作时，把权威门位合并进演示的缓存实际门态（调用方持锁）。

        全量 sync 的控制台快照随后也会覆盖它；这里保证普通提交后立即查演示详情
        时，缓存门态与刚从控制台记录采纳的结果一致，而不是停在初态。
        """
        if actual_closed is None:
            return
        cmd = self._conn.execute(
            "SELECT demo_id, edge FROM handoff_commands WHERE request_id = ?",
            (request_id,),
        ).fetchone()
        if cmd is None:
            return
        edge_key = edge or cmd["edge"]
        row = self._conn.execute(
            "SELECT actual_json FROM handoff_demos WHERE demo_id = ?",
            (cmd["demo_id"],),
        ).fetchone()
        if row is None:
            return
        try:
            cached = json.loads(row["actual_json"])
        except (TypeError, json.JSONDecodeError):
            cached = {}
        if cached.get(edge_key) == actual_closed:
            return
        cached[edge_key] = actual_closed
        self._conn.execute(
            "UPDATE handoff_demos SET actual_json = ?, actual_synced_at = ?"
            " WHERE demo_id = ?",
            (json.dumps(cached, ensure_ascii=False, sort_keys=True),
             _handoff_now(), cmd["demo_id"]),
        )

    # ================================================================ 对账 / 续推
    def reconcile_handoffs(self, demo_id: Optional[str] = None) -> dict:
        """与控制台对账：补登记演示、续推待确认交接与未送达指令、拉取实际门态/结果。

        服务启动时自动执行一次；老师也可 ``POST /handoff-demos/{id}/sync``
        或 ``POST /handoff/reconcile`` 手动触发。控制台不可达的演示安全跳过并报告。
        """
        if self.console is None:
            return {"skipped": "console_not_configured", "demos": []}
        report: dict[str, Any] = {"demos": [], "handovers_confirmed": 0,
                                  "commands_synced": 0, "console_down": []}
        with self._lock:
            if demo_id is not None:
                self._get_handoff_demo_row(demo_id)
                demo_ids = [demo_id]
            else:
                demo_ids = [r["demo_id"] for r in self._conn.execute(
                    "SELECT demo_id FROM handoff_demos ORDER BY created_at, rowid")]
            for did in demo_ids:
                drep: dict[str, Any] = {
                    "demo_id": did, "console_reachable": False,
                    "provisioned": False, "handovers_confirmed": 0,
                    "commands_synced": 0,
                }
                try:
                    drep["provisioned"] = self._provision_console(did)
                    if not drep["provisioned"]:
                        raise ConsoleUnavailableError("演示尚未在控制台就绪")

                    for ho in self._conn.execute(
                        "SELECT request_id FROM handoff_handovers WHERE demo_id = ?"
                        " AND status = ? ORDER BY created_at, rowid",
                        (did, HANDOVER_PENDING),
                    ).fetchall():
                        if self._push_handover(ho["request_id"]):
                            drep["handovers_confirmed"] += 1
                            report["handovers_confirmed"] += 1

                    # 未送达 / 延迟暂存 / 结果未知的指令：用原编号幂等补推。
                    pending_cmds = self._conn.execute(
                        "SELECT request_id FROM handoff_commands WHERE demo_id = ?"
                        " AND lifecycle IN (?, ?, ?) ORDER BY created_at, rowid",
                        (did, CMD_WAITING_DELIVERY, CMD_DELIVERY_DELAYED, CMD_UNKNOWN_STATE),
                    ).fetchall()
                    for c in pending_cmds:
                        self._forward_command(c["request_id"])

                    # 以控制台记录为准全量拉取指令结果与实际门态。
                    client = self._require_console()
                    snap = client.get_demo(did)
                    drep["console_reachable"] = True
                    actual = snap.get("actual_gates") or {}
                    self._conn.execute(
                        "UPDATE handoff_demos SET actual_json = ?, actual_synced_at = ?,"
                        " console_last_error = NULL WHERE demo_id = ?",
                        (json.dumps(actual, ensure_ascii=False, sort_keys=True),
                         _handoff_now(), did),
                    )
                    for rec in client.list_commands(did):
                        local = self._conn.execute(
                            "SELECT request_id FROM handoff_commands WHERE request_id = ?",
                            (rec["request_id"],),
                        ).fetchone()
                        if local is not None:
                            self._adopt_console_command(rec["request_id"], rec)
                            drep["commands_synced"] += 1
                            report["commands_synced"] += 1
                except ConsoleUnavailableError as exc:
                    drep["console_reachable"] = False
                    drep["error"] = str(exc)[:300]
                    self._set_demo_error(did, str(exc))
                    report["console_down"].append(did)
                report["demos"].append(drep)
            self._conn.commit()
        return report

    # ================================================================ 查询视图
    def list_handoff_demos(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM handoff_demos ORDER BY created_at, rowid").fetchall()
            out = []
            for r in rows:
                ho_total = self._conn.execute(
                    "SELECT COUNT(*) n FROM handoff_handovers WHERE demo_id = ?", (r["demo_id"],)
                ).fetchone()["n"]
                ho_pending = self._conn.execute(
                    "SELECT COUNT(*) n FROM handoff_handovers WHERE demo_id = ? AND status = ?",
                    (r["demo_id"], HANDOVER_PENDING),
                ).fetchone()["n"]
                cmd_total = self._conn.execute(
                    "SELECT COUNT(*) n FROM handoff_commands WHERE demo_id = ?", (r["demo_id"],)
                ).fetchone()["n"]
                cmd_acted = self._conn.execute(
                    "SELECT COUNT(*) n FROM handoff_commands WHERE demo_id = ? AND lifecycle = ?",
                    (r["demo_id"], CMD_ACTED_STATE),
                ).fetchone()["n"]
                out.append({
                    "demo_id": r["demo_id"], "name": r["name"], "version": r["version"],
                    "gates": json.loads(r["gates_json"]),
                    "provisioned": bool(r["provisioned"]),
                    "actual_synced_at": r["actual_synced_at"],
                    "console_last_error": r["console_last_error"],
                    "handovers_total": ho_total, "handovers_pending": ho_pending,
                    "commands_total": cmd_total, "commands_acted": cmd_acted,
                    "created_at": r["created_at"],
                })
            return out

    def get_handoff_demo(self, demo_id: str) -> dict:
        with self._lock:
            r = self._get_handoff_demo_row(demo_id)
            keys = json.loads(r["gates_json"])
            initial = json.loads(r["initial_json"])
            try:
                actual_cache = json.loads(r["actual_json"])
            except (TypeError, json.JSONDecodeError):
                actual_cache = dict(initial)

            # 每道门当前任次（沙盘已确认记录中 tenure_no/seq 最大者）。
            current_ho: dict[str, dict] = {}
            for ho in self._conn.execute(
                "SELECT * FROM handoff_handovers WHERE demo_id = ? AND status = ?"
                " ORDER BY COALESCE(tenure_no, 0) ASC, rowid ASC",
                (demo_id, HANDOVER_CONFIRMED),
            ).fetchall():
                current_ho[ho["edge"]] = ho  # 后者覆盖 -> 最新任次

            gates_view = []
            for e in keys:
                ho = current_ho.get(e)
                gates_view.append({
                    "edge": e,
                    "initial_closed": bool(initial.get(e, False)),
                    "actual_closed_cached": bool(actual_cache.get(e, initial.get(e, False))),
                    "actual_source": "console_cache" if r["provisioned"] else "frozen_initial",
                    "current_handover": (
                        {"request_id": ho["request_id"], "group_id": ho["group_id"],
                         "tenure_no": ho["tenure_no"], "console_seq": ho["console_seq"]}
                        if ho is not None else None),
                })

            return {
                "demo_id": r["demo_id"],
                "name": r["name"],
                "version": r["version"],
                "width": r["width"],
                "height": r["height"],
                "gates": gates_view,
                "console": {
                    "base_url": self.console.base_url if self.console is not None else None,
                    "provisioned": bool(r["provisioned"]),
                    "actual_synced_at": r["actual_synced_at"],
                    "last_error": r["console_last_error"],
                },
                "handovers": [self._handover_view(x) for x in self._conn.execute(
                    "SELECT * FROM handoff_handovers WHERE demo_id = ? ORDER BY created_at, rowid",
                    (demo_id,)).fetchall()],
                "commands": [self._command_view(x) for x in self._conn.execute(
                    "SELECT * FROM handoff_commands WHERE demo_id = ? ORDER BY created_at, rowid",
                    (demo_id,)).fetchall()],
                "created_at": r["created_at"],
            }

    def list_handoff_handovers(self, demo_id: str) -> list[dict]:
        with self._lock:
            self._get_handoff_demo_row(demo_id)
            return [self._handover_view(r) for r in self._conn.execute(
                "SELECT * FROM handoff_handovers WHERE demo_id = ? ORDER BY created_at, rowid",
                (demo_id,)).fetchall()]

    def get_handoff_handover(self, demo_id: str, request_id: str) -> dict:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM handoff_handovers WHERE request_id = ? AND demo_id = ?",
                (request_id, demo_id)).fetchone()
            if row is None:
                raise NotFoundError(f"交接请求 {request_id} 不存在于演示 {demo_id}")
            return self._handover_view(row)

    def list_handoff_commands(self, demo_id: str, gate: Optional[str] = None) -> list[dict]:
        with self._lock:
            self._get_handoff_demo_row(demo_id)
            if gate is not None:
                key, _ = coerce_edge_key(gate)
                rows = self._conn.execute(
                    "SELECT * FROM handoff_commands WHERE demo_id = ? AND edge = ?"
                    " ORDER BY created_at, rowid", (demo_id, key)).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM handoff_commands WHERE demo_id = ? ORDER BY created_at, rowid",
                    (demo_id,)).fetchall()
            return [self._command_view(r) for r in rows]

    def get_handoff_command(self, demo_id: str, request_id: str) -> dict:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM handoff_commands WHERE request_id = ? AND demo_id = ?",
                (request_id, demo_id)).fetchone()
            if row is None:
                raise NotFoundError(f"开关指令 {request_id} 不存在于演示 {demo_id}")
            return self._command_view(row)

    def handoff_timeline(self, demo_id: str) -> dict:
        """合并沙盘侧交接/指令记录与控制台事件序号，给出可解释的先后链。

        若控制台可达，附带其**未间断的事件日志**（含每次动作/裁决的全局 seq）；
        不可达时 ``console_events`` 为 None 并明确标注，不影响本地时间线查询。
        """
        with self._lock:
            self._get_handoff_demo_row(demo_id)
            entries: list[dict] = []
            for ho in self._conn.execute(
                "SELECT * FROM handoff_handovers WHERE demo_id = ? ORDER BY rowid", (demo_id,)
            ).fetchall():
                entries.append({
                    "kind": "handover", "request_id": ho["request_id"], "edge": ho["edge"],
                    "group_id": ho["group_id"], "status": ho["status"],
                    "seq": ho["console_seq"], "time": ho["confirmed_at"] or ho["created_at"],
                })
            for cmd in self._conn.execute(
                "SELECT * FROM handoff_commands WHERE demo_id = ? ORDER BY rowid", (demo_id,)
            ).fetchall():
                entries.append({
                    "kind": "command_received", "request_id": cmd["request_id"],
                    "edge": cmd["edge"], "handover_id": cmd["handover_id"],
                    "target_closed": bool(cmd["target_closed"]), "seq": cmd["console_seq"],
                    "time": cmd["accepted_at"], "lifecycle": cmd["lifecycle"],
                })
                entries.append({
                    "kind": "command_result", "request_id": cmd["request_id"],
                    "edge": cmd["edge"], "lifecycle": cmd["lifecycle"],
                    "outcome": cmd["outcome"], "seq": cmd["action_seq"],
                    "reject_reason": cmd["reject_reason"], "time": cmd["updated_at"],
                })
            entries.sort(key=lambda e: (e["seq"] is None, e["seq"] if e["seq"] is not None else 0))

            console_events = None
            console_reachable = False
            if self.console is not None:
                try:
                    console_events = self.console.list_events(demo_id)
                    console_reachable = True
                except ConsoleUnavailableError:
                    console_events = None
            return {
                "demo_id": demo_id,
                "timeline": entries,
                "console_events": console_events,
                "console_reachable": console_reachable,
            }

    # ================================================================ 实际门态淹水
    def flood_handoff_demo(self, demo_id: str, water_level: Any) -> dict:
        """按控制台**当前实际门态** + 冻结图其余边，用既有淹水规则计算淹水格。

        关键：只认控制台实时返回的门位，绝不使用指令目标位置或沙盘缓存冒充；
        控制台取不到时抛 503 并明确告知。
        """
        if not isinstance(water_level, int) or isinstance(water_level, bool):
            raise ValidationError("水位必须是整数")
        with self._lock:
            demo = self._get_handoff_demo_row(demo_id)
            vrow = self._conn.execute(
                "SELECT * FROM versions WHERE version = ?", (demo["version"],)
            ).fetchone()
            if vrow is None:  # 不应发生：演示绑定的冻结版不可变
                raise NotFoundError(f"冻结版 {demo['version']} 不存在")
            keys = self._demo_gate_keys(demo)
            client = self._require_console()
            try:
                snap = client.get_demo(demo_id)
            except ConsoleUnavailableError as exc:
                raise ConsoleUnavailableError(
                    f"无法从模拟控制台取得演示 {demo_id} 的实际门态，"
                    f"因此不能按实际门态计算水位 {water_level} 的淹水格；"
                    f"请确认控制台已启动后重试（错误：{exc}）"
                ) from exc

            actual = snap.get("actual_gates") or {}
            missing = [e for e in keys if e not in actual]
            if missing:
                raise ConsoleUnavailableError(
                    f"控制台返回的实际门态缺少堤门 {missing}，无法计算淹水")

            frozen_closed = set(json.loads(vrow["gates_json"]))
            managed = set(keys)
            # 四条交接门以控制台实际位置为准；其余边完全沿用冻结快照。
            used_closed = sorted(
                (frozen_closed - managed)
                | {e for e in keys if bool(actual[e])}
            )
            elevations = self._elevations_map(vrow)
            flooded = compute_flooded(
                vrow["width"], vrow["height"], elevations, water_level, used_closed,
            )
            gate_states = [{
                "edge": e,
                "closed": bool(actual[e]),
                "initial_closed_from_version": e in frozen_closed,
                "source": "console_actual",
            } for e in keys]
            return {
                "demo_id": demo_id,
                "version": demo["version"],
                "water_level": water_level,
                "flooded_cells": [[x, y] for x, y in sorted(flooded)],
                "count": len(flooded),
                "gate_states": gate_states,
                "frozen_other_closed_edges": sorted(frozen_closed - managed),
                "used_closed_edges": used_closed,
                "state_source": "console_actual",
                "console_fault_mode": snap.get("fault_mode"),
                "fetched_at": _handoff_now(),
            }

    # ------------------------------------------------------------------ 视图序列化
    @staticmethod
    def _handover_view(r) -> dict:
        return {
            "request_id": r["request_id"],
            "demo_id": r["demo_id"],
            "edge": r["edge"],
            "group_id": r["group_id"],
            "status": r["status"],
            "tenure_no": r["tenure_no"],
            "console_seq": r["console_seq"],
            "created_at": r["created_at"],
            "confirmed_at": r["confirmed_at"],
            "updated_at": r["updated_at"],
            "last_error": r["last_error"],
            "confirmed": r["status"] == HANDOVER_CONFIRMED,
        }

    @staticmethod
    def _command_view(r) -> dict:
        return {
            "request_id": r["request_id"],
            "demo_id": r["demo_id"],
            "edge": r["edge"],
            "target_closed": bool(r["target_closed"]),
            "handover_id": r["handover_id"],
            "operator_group": r["group_id"],
            "accepted": True,
            "accepted_at": r["accepted_at"],
            "lifecycle": r["lifecycle"],
            "delivery_state": r["delivery_state"],
            "outcome": r["outcome"],
            "console_seq": r["console_seq"],
            "action_seq": r["action_seq"],
            "actual_closed": (None if r["actual_closed"] is None else bool(r["actual_closed"])),
            "changed": (None if r["changed"] is None else bool(r["changed"])),
            "reject_reason": r["reject_reason"],
            "last_error": r["last_error"],
            "updated_at": r["updated_at"],
            # 老师最关心的“受理 vs 实际结果”一句话状态：
            "acceptance": "accepted",
            "actual_result": {
                CMD_ACTED_STATE: "success",
                CMD_REJECTED_STATE: "rejected",
                CMD_UNKNOWN_STATE: "unknown",
            }.get(r["lifecycle"], "pending"),
        }

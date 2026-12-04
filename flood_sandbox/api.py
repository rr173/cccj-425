"""HTTP/JSON 适配层（仅用标准库）。

路由一览
========
地图（管理端）
  POST /admin/map/init          初始化/重置工作图
  POST /admin/map/edit          一份改图内多次修改（最后操作胜出）
  POST /admin/gates             登记堤门
  POST /admin/versions          冻结一版地图
  GET  /admin/versions          版本列表
  GET  /admin/versions/{v}      查看某冻结版
  GET  /map                     查看工作图
  POST /map/flood               工作图淹水模拟

保单 / 理赔（业务端）
  POST /policies                登记保单
  GET  /policies                保单列表
  GET  /policies/{id}           保单详情
  POST /claims                  提交理赔
  GET  /claims                  理赔列表（可按 policy_id 过滤）
  GET  /claims/{id}             理赔详情（含逐格状态、操作号、已发金额）
  POST /claims/{id}/withdraw    撤回（可带 cells 部分撤回）
  POST /claims/{id}/correct     更正被淹格凭据
  GET  /policies/{id}/ledger    保单台账（已发金额原样查）
  GET  /operations              操作号列表（可按 claim_id 过滤）
  GET  /operations/{id}         单个分片付款操作

运维 / 演练
  POST /admin/reconcile         立即与出款台对账
  POST /admin/platform/settle   手动裁决台端 inflight 指令
  POST /admin/platform/fault    故障注入（down / lost / null）
  GET  /admin/platform/inflight 台端在途指令

疏散演练调度
  POST /drills                          开立演练（冻结版+道路+队伍+避难点+可操作门+逐拍水位/检修）
  GET  /drills                          演练列表（下一待执行拍、状态）
  GET  /drills/{did}                    演练详情（门态、队伍位置/入所、名额、拍条件、活动方案）
  POST /drills/{did}/revise             修订未执行拍的水位/检修（立即停用原方案剩余指令）
  GET  /drills/{did}/revisions          修订记录
  POST /drills/{did}/plans              从当前状态求解最优逐拍方案（方案编号 PLN-n）
  GET  /drills/{did}/plans              该演练的全部方案
  GET  /plans/{pid}                     方案详情（逐拍门态/移动/入所指令 + 淹水预览）
  POST /drills/{did}/execute            按 {plan_id, beat} 执行一拍（同方案同拍重送返回原结果）
  GET  /drills/{did}/executions         已执行记录（按拍号）

蓄排实验
  POST /storage-experiments                         开立实验（冻结版+选格+联通阀+量杯+最高水面+初始示踪水）
  GET  /storage-experiments                         实验列表
  GET  /storage-experiments/{sid}                   实验当前状态（阀态/逐格水量/各杯水量/来源）
  GET  /storage-experiments/{sid}/steps             历史步摘要
  GET  /storage-experiments/{sid}/steps/{n}         第 n 步状态（0 = 初始状态）
  POST /storage-experiments/{sid}/steps             执行一步 {step, valve_changes, pumps}
  POST /storage-experiments/{sid}/branch            从已完成步（或初始）开新实验，试另一种做法

课堂堤门交接演示（配合独立运行的模拟控制台 python -m flood_sandbox.console）
  POST /handoff-demos                               选冻结图开立演示（恰好四道四邻堤门，初态取自冻结图）
  GET  /handoff-demos                               演示列表
  GET  /handoff-demos/{did}                         演示详情（各门接管情况 + 每条指令受理/实际结果 + 控制台缓存门态）
  POST /handoff-demos/{did}/handovers               老师指定某道门由某组接管 {request_id, gate, group_id}
  GET  /handoff-demos/{did}/handovers               接管记录列表
  GET  /handoff-demos/{did}/handovers/{rid}         单条接管（待确认/已确认原样可查）
  POST /handoff-demos/{did}/commands                 学生以某次接管身份提交开关指令
                                                    {request_id, gate, closed, handover_id}
  GET  /handoff-demos/{did}/commands[?gate=]        指令列表（受理与实际结果）
  GET  /handoff-demos/{did}/commands/{rid}          单条指令
  POST /handoff-demos/{did}/sync                    与控制台对账：续推待确认交接/指令、拉实际门态与结果
  POST /handoff/reconcile                           对全部交接演示立即对账
  POST /handoff-demos/{did}/flood                   按控制台实际门态 + 冻结图其余边计算指定水位淹水格
  GET  /handoff-demos/{did}/timeline                接管/送达/动作先后时间线（含控制台事件序号）
"""

from __future__ import annotations

import json
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Optional

from .errors import FloodSandboxError, PlatformError
from .platform import PayoutPlatform
from .service import FloodService
from .console_client import ConsoleClient


def _json_default(obj: Any) -> Any:
    if isinstance(obj, (tuple, set)):
        return sorted(obj)
    raise TypeError(f"不可序列化的对象: {type(obj)!r}")


def _to_jsonable(obj: Any) -> Any:
    """递归把 tuple 键/集合等 Python 对象转成 JSON 友好结构。"""
    if isinstance(obj, dict):
        return {
            (",".join(str(i) for i in k) if isinstance(k, tuple) else str(k)): _to_jsonable(v)
            for k, v in obj.items()
        }
    if isinstance(obj, (list, tuple, set)):
        return [_to_jsonable(v) for v in obj]
    return obj


class _Handler(BaseHTTPRequestHandler):
    service: FloodService = None  # type: ignore[assignment]
    platform: PayoutPlatform = None  # type: ignore[assignment]

    # 静音默认访问日志，改用带方法/路径的简洁日志。
    def log_message(self, fmt: str, *args: Any) -> None:
        print(f"[http] {self.address_string()} {fmt % args}")

    def _send(self, status: int, payload: Any) -> None:
        body = json.dumps(_to_jsonable(payload), ensure_ascii=False, default=_json_default).encode("utf-8")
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
            raise FloodSandboxError(f"请求体不是合法 JSON: {exc}")
        if not isinstance(data, dict):
            raise FloodSandboxError("请求体必须是 JSON 对象")
        return data

    # ------------------------------------------------------------------ 路由
    def do_GET(self) -> None:  # noqa: N802 (标准库命名)
        self._dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")

    def _dispatch(self, method: str) -> None:
        from urllib.parse import parse_qs, urlsplit

        parts = urlsplit(self.path)
        path = parts.path.rstrip("/") or "/"
        query = {k: v[0] for k, v in parse_qs(parts.query).items()}
        try:
            handler, kwargs = self._match(method, path)
            if handler is None:
                self._send(404, {"error": f"无此路由: {method} {path}"})
                return
            body = self._read_json() if method == "POST" else {}
            if method == "GET":
                body.update(query)  # 查询参数并入，供路由闭包取用
            result = handler(body, **kwargs)
            self._send(200, result)
        except FloodSandboxError as exc:
            self._send(exc.http_status, {"error": str(exc), "type": type(exc).__name__})
        except Exception as exc:  # 兜底，避免连接被静默掐断
            self._send(500, {"error": f"内部错误: {exc}", "type": type(exc).__name__})

    def _match(self, method: str, path: str) -> tuple[Optional[Callable], dict]:
        s, p = self.service, self.platform
        routes = [
            ("POST", r"^/admin/map/init$", lambda b: s.init_map(b["width"], b["height"], b.get("elevations"))),
            ("POST", r"^/admin/map/edit$", lambda b: s.edit_map(b["changes"])),
            ("POST", r"^/admin/gates$", lambda b: s.register_gate(b["edge"])),
            ("POST", r"^/admin/versions$", lambda b: s.freeze_version(b.get("note"))),
            ("GET", r"^/admin/versions$", lambda b: s.list_versions()),
            ("GET", r"^/admin/versions/(?P<v>\d+)$", lambda b, v: s.get_version(int(v))),
            ("GET", r"^/map$", lambda b: s.get_working_map()),
            ("POST", r"^/map/flood$", lambda b: s.flood_working(b["water_level"])),
            ("POST", r"^/policies$", lambda b: s.create_policy(
                b["cells"], b["version"], b["water_level"],
                b.get("amounts"), b.get("default_amount", 100))),
            ("GET", r"^/policies$", lambda b: s.list_policies()),
            ("GET", r"^/policies/(?P<pid>[^/]+)$", lambda b, pid: s.get_policy(pid)),
            ("GET", r"^/policies/(?P<pid>[^/]+)/ledger$", lambda b, pid: s.policy_ledger(pid)),
            ("POST", r"^/claims$", lambda b: s.submit_claim(b["policy_id"], b["claimed_flooded"], b.get("water_level"))),
            ("GET", r"^/claims$", lambda b: s.list_claims(b.get("policy_id"))),
            ("GET", r"^/claims/(?P<cid>[^/]+)$", lambda b, cid: s.get_claim(cid)),
            ("POST", r"^/claims/(?P<cid>[^/]+)/withdraw$", lambda b, cid: s.withdraw_claim(cid, b.get("cells"))),
            ("POST", r"^/claims/(?P<cid>[^/]+)/correct$",
             lambda b, cid: s.correct_claim(cid, b["new_flooded"], b.get("water_level"))),
            ("GET", r"^/operations$", lambda b: s.list_operations(b.get("claim_id"))),
            ("GET", r"^/operations/(?P<oid>[^/]+)$", lambda b, oid: s.get_operation(oid)),
            # ------------------------------------------------------------ 疏散演练
            ("POST", r"^/drills$", lambda b: s.create_drill(
                b.get("version"), b.get("roads", []), b.get("teams"), b.get("shelter"),
                b.get("gates", []), b.get("beats"), b.get("name"))),
            ("GET", r"^/drills$", lambda b: s.list_drills()),
            ("GET", r"^/drills/(?P<did>[^/]+)$", lambda b, did: s.get_drill(did)),
            ("POST", r"^/drills/(?P<did>[^/]+)/revise$",
             lambda b, did: s.revise_drill_beats(
                 did, b.get("updates") if b.get("updates") is not None else b.get("beats", []))),
            ("GET", r"^/drills/(?P<did>[^/]+)/revisions$",
             lambda b, did: s.list_drill_revisions(did)),
            ("POST", r"^/drills/(?P<did>[^/]+)/plans$",
             lambda b, did: s.create_drill_plan(did)),
            ("GET", r"^/drills/(?P<did>[^/]+)/plans$",
             lambda b, did: s.list_drill_plans(did)),
            ("GET", r"^/plans/(?P<pid>[^/]+)$", lambda b, pid: s.get_plan(pid)),
            ("POST", r"^/drills/(?P<did>[^/]+)/execute$",
             lambda b, did: s.execute_drill_beat(did, b.get("plan_id"), b.get("beat"))),
            # ------------------------------------------------------------ 蓄排实验
            ("POST", r"^/storage-experiments$", lambda b: s.create_storage_experiment(
                b.get("version"), b.get("cells"), b.get("valves"), b.get("max_surface"),
                b.get("cups", []), b.get("initial_sources"), b.get("name"))),
            ("GET", r"^/storage-experiments$", lambda b: s.list_storage_experiments()),
            ("GET", r"^/storage-experiments/(?P<sid>[^/]+)$",
             lambda b, sid: s.get_storage_experiment(sid)),
            ("POST", r"^/storage-experiments/(?P<sid>[^/]+)/steps$",
             lambda b, sid: s.execute_storage_step(
                 sid, b.get("step"), b.get("valve_changes"), b.get("pumps"))),
            ("GET", r"^/storage-experiments/(?P<sid>[^/]+)/steps$",
             lambda b, sid: s.list_storage_steps(sid)),
            ("GET", r"^/storage-experiments/(?P<sid>[^/]+)/steps/(?P<n>[^/]+)$",
             lambda b, sid, n: s.get_storage_step(sid, n)),
            ("POST", r"^/storage-experiments/(?P<sid>[^/]+)/branch$",
             lambda b, sid: s.branch_storage_experiment(
                 sid, b.get("from_step", 0), b.get("name"))),
            # ------------------------------------------------------------ 课堂堤门交接
            ("POST", r"^/handoff-demos$", lambda b: s.create_handoff_demo(
                b.get("version"), b.get("gates"), b.get("name"))),
            ("GET", r"^/handoff-demos$", lambda b: s.list_handoff_demos()),
            ("POST", r"^/handoff/reconcile$", lambda b: s.reconcile_handoffs(None)),
            ("GET", r"^/handoff-demos/(?P<did>[^/]+)$",
             lambda b, did: s.get_handoff_demo(did)),
            ("POST", r"^/handoff-demos/(?P<did>[^/]+)/handovers$",
             lambda b, did: s.create_handoff(
                 did, b.get("request_id"), b.get("gate"), b.get("group_id"))),
            ("GET", r"^/handoff-demos/(?P<did>[^/]+)/handovers$",
             lambda b, did: s.list_handoff_handovers(did)),
            ("GET", r"^/handoff-demos/(?P<did>[^/]+)/handovers/(?P<rid>[^/]+)$",
             lambda b, did, rid: s.get_handoff_handover(did, rid)),
            ("POST", r"^/handoff-demos/(?P<did>[^/]+)/commands$",
             lambda b, did: s.submit_handoff_command(
                 did, b.get("request_id"), b.get("gate"), b.get("closed"),
                 b.get("handover_id"))),
            ("GET", r"^/handoff-demos/(?P<did>[^/]+)/commands$",
             lambda b, did: s.list_handoff_commands(did, b.get("gate"))),
            ("GET", r"^/handoff-demos/(?P<did>[^/]+)/commands/(?P<rid>[^/]+)$",
             lambda b, did, rid: s.get_handoff_command(did, rid)),
            ("POST", r"^/handoff-demos/(?P<did>[^/]+)/sync$",
             lambda b, did: s.reconcile_handoffs(did)),
            ("POST", r"^/handoff-demos/(?P<did>[^/]+)/flood$",
             lambda b, did: s.flood_handoff_demo(did, b.get("water_level"))),
            ("GET", r"^/handoff-demos/(?P<did>[^/]+)/timeline$",
             lambda b, did: s.handoff_timeline(did)),
            ("GET", r"^/drills/(?P<did>[^/]+)/executions$",
             lambda b, did: s.list_drill_executions(did)),
            ("POST", r"^/admin/reconcile$", lambda b: s.reconcile()),
            ("POST", r"^/admin/platform/settle$",
             lambda b: s.settle_operation(b["op_id"], b["status"], b.get("detail"))),
            ("POST", r"^/admin/platform/fault$", lambda b: (p.set_fault(b.get("kind")), {"fault": b.get("kind")})[1]),
            ("GET", r"^/admin/platform/inflight$", lambda b: p.list_inflight()),
        ]
        for m, pattern, fn in routes:
            if m != method:
                continue
            match = re.match(pattern, path)
            if match:
                return fn, match.groupdict()
        return None, {}


def build_server(
    db_path: str,
    platform_db_path: str,
    host: str = "127.0.0.1",
    port: int = 8000,
    manual_platform: bool = False,
    console_url: Optional[str] = None,
) -> tuple[ThreadingHTTPServer, FloodService, PayoutPlatform]:
    """组装台端 + 服务 + HTTP 服务器，返回三者便于测试与优雅关闭。

    ``console_url`` 指向独立运行的模拟控制台（``python -m flood_sandbox.console``）；
    不传则交接演示接口仍可开立/受理，但需要控制台的步骤会给出明确的不可达提示。
    """
    platform = PayoutPlatform(platform_db_path, auto_settle=not manual_platform)
    console_client = ConsoleClient(console_url) if console_url else None
    service = FloodService(db_path, platform, console_client=console_client)
    _Handler.service = service
    _Handler.platform = platform
    httpd = ThreadingHTTPServer((host, port), _Handler)
    return httpd, service, platform


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="教室积水沙盘服务")
    parser.add_argument("--db", default="flood_sandbox.db", help="沙盘服务 SQLite 路径")
    parser.add_argument("--platform-db", default="payout_platform.db", help="出款台 SQLite 路径")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--manual", action="store_true", help="出款台手动裁决模式（练习等待语义）")
    parser.add_argument("--console-url", default="http://127.0.0.1:8010",
                        help="课堂堤门交接模拟控制台地址（默认 http://127.0.0.1:8010；"
                             "传空串可禁用交接控制台联动）")
    args = parser.parse_args()

    console_url = args.console_url or None
    httpd, service, platform = build_server(
        args.db, args.platform_db, args.host, args.port, args.manual,
        console_url=console_url,
    )
    mode = "手动裁决" if args.manual else "自动出款"
    console_note = (f"；交接控制台={console_url}" if console_url
                    else "；未配置交接控制台（--console-url 传空可禁用）")
    print(f"积水沙盘服务已启动: http://{args.host}:{args.port} （出款台：{mode}{console_note}）")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        service.close()
        platform.close()


if __name__ == "__main__":
    main()

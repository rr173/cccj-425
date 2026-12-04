"""沙盘服务访问“模拟堤门控制台”的唯一 HTTP 客户端（仅标准库）。

沙盘服务与控制台是两个独立进程、各有自己的 SQLite；双方只通过本客户端
对应的 HTTP/JSON 接口交互，绝不打开对方的数据库文件。

所有写接口都以请求编号做幂等键：
- 同号同内容重送 -> 控制台返回同一条原记录；
- 同号不同内容 -> 控制台 409（``StateError``）；
- 控制台不可达 -> :class:`ConsoleUnavailableError`；
- 控制台已动作但回执丢失（故障注入 receipt_lost）->
  :class:`ConsoleReceiptLost`，调用方应随后用 :meth:`get_command` /
  :meth:`get_demo` 对账，而不是另发指令。
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any, Optional

from .errors import (
    ConsoleReceiptLost,
    ConsoleUnavailableError,
    FloodSandboxError,
    NotFoundError,
    StateError,
    ValidationError,
)


class ConsoleClient:
    def __init__(self, base_url: str, timeout: float = 10.0):
        if not base_url or not isinstance(base_url, str):
            raise ValidationError("控制台地址必须是非空 URL，例如 http://127.0.0.1:8010")
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    # ------------------------------------------------------------------ 底层
    def _request(self, method: str, path: str, body: Optional[dict] = None) -> tuple[int, dict]:
        url = f"{self.base_url}{path}"
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8")
                status = resp.status
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            status = exc.code
            try:
                payload = json.loads(raw) if raw else {}
            except json.JSONDecodeError:
                payload = {"error": raw or f"HTTP {status}"}
            self._raise_http_error(status, payload)  # 总是抛出
            raise ConsoleUnavailableError(f"控制台返回 HTTP {status}")  # 理论不可达
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            raise ConsoleUnavailableError(f"模拟控制台不可达（{url}）：{exc}") from exc
        try:
            payload = json.loads(raw) if raw else {}
        except json.JSONDecodeError as exc:
            raise ConsoleUnavailableError(f"控制台响应不是合法 JSON: {raw[:200]!r}") from exc
        return status, payload

    @staticmethod
    def _raise_http_error(status: int, payload: dict) -> None:
        etype = payload.get("type") or ""
        message = payload.get("error") or f"控制台接口错误（HTTP {status}）"
        if status == 404:
            raise NotFoundError(message)
        if status == 409:
            raise StateError(message)
        if status == 400:
            raise ValidationError(message)
        if status == 503 and etype == "ConsoleReceiptLost":
            raise ConsoleReceiptLost(message)
        if status >= 500:
            raise ConsoleUnavailableError(message)
        raise FloodSandboxError(f"控制台拒绝请求（HTTP {status}）：{message}")

    # ------------------------------------------------------------------ 健康
    def health(self) -> dict:
        _, payload = self._request("GET", "/health")
        return payload

    def wait_until_ready(self, attempts: int = 50, interval: float = 0.1) -> dict:
        """轮询 /health，供启动脚本/测试等待独立控制台进程就绪。"""
        import time

        last: Optional[Exception] = None
        for _ in range(attempts):
            try:
                return self.health()
            except ConsoleUnavailableError as exc:
                last = exc
                time.sleep(interval)
        raise ConsoleUnavailableError(f"控制台在 {attempts * interval:.1f}s 内未就绪: {last}")

    # ------------------------------------------------------------------ 演示
    def register_demo(self, payload: dict) -> dict:
        """在控制台侧登记（或幂等取回）一场演示及其四道实际门位初态。"""
        _, payload_out = self._request("POST", "/console/demos", payload)
        return payload_out

    def get_demo(self, demo_id: str) -> dict:
        _, payload = self._request("GET", f"/console/demos/{demo_id}")
        return payload

    def list_commands(self, demo_id: str) -> list[dict]:
        _, payload = self._request("GET", f"/console/demos/{demo_id}/commands")
        return payload.get("commands", [])

    def get_command(self, demo_id: str, request_id: str) -> dict:
        _, payload = self._request(
            "GET", f"/console/demos/{demo_id}/commands/{request_id}"
        )
        return payload

    def list_events(self, demo_id: str) -> list[dict]:
        _, payload = self._request("GET", f"/console/demos/{demo_id}/events")
        return payload.get("events", [])

    # ------------------------------------------------------------------ 交接/指令
    def post_handover(self, demo_id: str, payload: dict) -> dict:
        """把老师的接管请求送达控制台确认（同请求号幂等）。"""
        _, payload_out = self._request(
            "POST", f"/console/demos/{demo_id}/handovers", payload
        )
        return payload_out

    def post_command(self, demo_id: str, payload: dict) -> tuple[int, dict]:
        """转发一条开关指令（同请求号幂等）。

        返回 ``(http_status, record)``；延迟送达故障下控制台回 202 且
        ``record['state'] == 'staged'``。
        """
        return self._request("POST", f"/console/demos/{demo_id}/commands", payload)

    # ------------------------------------------------------------------ 模拟控制面
    def set_fault(self, kind: Optional[str]) -> dict:
        _, payload = self._request("POST", "/console/admin/fault", {"kind": kind})
        return payload

    def pump(self, stage: str = "all", limit: int = 100) -> dict:
        """推进控制台管线：delivery=送达暂存指令；action=处理排队指令；all=两者。"""
        _, payload = self._request(
            "POST", "/console/admin/pump", {"stage": stage, "limit": limit}
        )
        return payload

    def process_command(self, demo_id: str, request_id: str) -> dict:
        _, payload = self._request(
            "POST", f"/console/demos/{demo_id}/commands/{request_id}/process", {}
        )
        return payload

    def admin_queue(self) -> dict:
        _, payload = self._request("GET", "/console/admin/queue")
        return payload

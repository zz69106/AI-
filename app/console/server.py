"""本机看板 HTTP 服务（标准库实现，只绑回环）。

路由与权限：

| 方法 | 路径 | 权限 |
|---|---|---|
| GET | ``/`` | 公开（登录页 + 单页应用） |
| GET | ``/api/session`` | 公开（只回答是否已登录） |
| POST | ``/api/session`` | 公开（用一次性口令换 cookie） |
| GET | ``/api/logout`` | 公开（清 cookie） |
| GET | ``/s/<code>`` | 能力 URL（短链码本身即凭据，只在本机回环可达） |
| GET | ``/api/{board,todo,tasks,tasks/<id>,health,audit,audit/actions,meta,chat-bindings,orgs}`` | 需会话 |
| POST | ``/api/actions/{resend_pdf,regenerate_short_link,reconcile_unknown,backfill}`` | 需会话 |
| POST | ``/api/chat-bindings/{save,remove,clear,scope-all,alias,alias-clear}`` | 需会话 |
| POST | ``/api/orgs/{save,status,delete,bind-sessions,reveal-password}`` | 需会话 |

**除四个任务动作、会话绑定写操作与单位库写操作外全部 GET**；未知路径 404，已知路径用错方法 405。
监听地址只接受 ``127.0.0.1`` / ``localhost``，``0.0.0.0`` 一律拒绝。

日志只记来源 IP、方法、路径（不含 query）、状态与耗时，**不记口令、不记 cookie、不记请求体**；
单位密码只在 ``reveal-password`` 的响应体里出现一次，审计只记"查看过密码"。
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import threading
import time
from http import HTTPStatus
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import parse_qs, unquote, urlsplit

from app.clock import Clock, SystemClock
from app.console.actions import ConsoleActions, decode_base64
from app.console.auth import (
    COOKIE_NAME,
    LoginThrottle,
    OneTimeToken,
    SessionStore,
    clear_cookie,
    session_cookie,
)
from app.console.reader import ConsoleReader
from app.console.spa import PAGE_HTML
from app.errors import AppError

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8720
ALLOWED_HOSTS = frozenset({"127.0.0.1", "localhost"})
MAX_BODY_BYTES = 16 * 1024 * 1024
SESSION_TTL_SECONDS = 12 * 3600

GET_ROUTES = frozenset(
    {
        "/api/board",
        "/api/todo",
        "/api/tasks",
        "/api/health",
        "/api/audit",
        "/api/audit/actions",
        "/api/meta",
        "/api/chat-bindings",
        "/api/orgs",
    }
)
ACTION_ROUTES = frozenset(
    {
        "/api/actions/resend_pdf",
        "/api/actions/regenerate_short_link",
        "/api/actions/reconcile_unknown",
        "/api/actions/backfill",
    }
)
#: 会话绑定写操作：与四个白名单动作同等要求登录态、同源与审计。
BINDING_ACTION_ROUTES = frozenset(
    {
        "/api/chat-bindings/save",
        "/api/chat-bindings/remove",
        "/api/chat-bindings/clear",
        "/api/chat-bindings/scope-all",
        "/api/chat-bindings/alias",
        "/api/chat-bindings/alias-clear",
    }
)
#: 单位库写操作：同一套登录态 / 同源 JSON / 审计要求。
ORG_ACTION_ROUTES = frozenset(
    {
        "/api/orgs/save",
        "/api/orgs/status",
        "/api/orgs/delete",
        "/api/orgs/bind-sessions",
        "/api/orgs/reveal-password",
    }
)
_TASK_DETAIL_RE = re.compile(r"/api/tasks/([^/]+)")
_SHORT_LINK_RE = re.compile(r"/s/([A-Za-z0-9_\-]{4,64})")
CONTENT_TYPES = {
    "pdf": "application/pdf",
    "ofd": "application/octet-stream",
    "xml": "application/xml; charset=utf-8",
}


def normalize_host(host: str | None) -> str:
    """只允许回环：显式拒绝 ``0.0.0.0`` / ``::`` / 任何非回环地址。"""
    text = str(host or "").strip().lower()
    if text in ALLOWED_HOSTS:
        return DEFAULT_HOST
    raise AppError(
        "CONSOLE_HOST_FORBIDDEN",
        f"看板只允许绑回环地址（127.0.0.1 / localhost），拒绝 {host!r}",
        doc_ref="§2.10",
        exit_code=2,
    )


def _status_for(exc: AppError) -> int:
    if exc.exit_code == 2:
        return HTTPStatus.BAD_REQUEST
    if exc.exit_code == 4:
        return HTTPStatus.NOT_FOUND
    return HTTPStatus.CONFLICT


class _Handler(BaseHTTPRequestHandler):
    server_version = "InvoiceConsole/1.0"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    # --- 基础 ---------------------------------------------------------------

    @property
    def console(self) -> "ConsoleServer":
        return self.server.console            # type: ignore[attr-defined]

    def log_message(self, format: str, *args: Any) -> None:   # noqa: A002 - 保持基类签名
        """屏蔽基类默认日志：它会把请求行（可能带 query）打到 stderr。"""

    def log_error(self, format: str, *args: Any) -> None:     # noqa: A002
        self.console.logger.warning("console http error: %s", format % args)

    def _common_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
            "connect-src 'self'; img-src 'self' data:; form-action 'none'; base-uri 'none'",
        )
        self.send_header("Connection", "close")
        self.close_connection = True

    def _send(
        self,
        status: int,
        body: bytes,
        content_type: str,
        extra_headers: Mapping[str, str] | None = None,
    ) -> None:
        self._status = int(status)
        self.send_response(status)
        self._common_headers()
        if extra_headers:
            for name, value in extra_headers.items():
                self.send_header(name, value)
        if body:
            self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _send_json(
        self, payload: Any, status: int = 200, extra_headers: Mapping[str, str] | None = None
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8", extra_headers)

    def _error(
        self,
        status: int,
        code: str,
        message: str,
        extra: Mapping[str, str] | None = None,
        detail: Mapping[str, Any] | None = None,
    ) -> None:
        body: dict[str, Any] = {"code": code, "message": message}
        if detail:
            body["detail"] = dict(detail)
        self._send_json({"error": body}, status=status, extra_headers=extra)

    def _not_found(self) -> None:
        self._error(HTTPStatus.NOT_FOUND, "CONSOLE_NOT_FOUND", "接口不存在")

    def _method_not_allowed(self, allow: str) -> None:
        self._error(HTTPStatus.METHOD_NOT_ALLOWED, "METHOD_NOT_ALLOWED", "方法不被允许", {"Allow": allow})

    # --- 请求入口 -----------------------------------------------------------

    def do_GET(self) -> None:             # noqa: N802
        self._dispatch("GET")

    def do_POST(self) -> None:            # noqa: N802
        self._dispatch("POST")

    def do_PUT(self) -> None:             # noqa: N802
        self._dispatch("PUT")

    def do_PATCH(self) -> None:           # noqa: N802
        self._dispatch("PATCH")

    def do_DELETE(self) -> None:          # noqa: N802
        self._dispatch("DELETE")

    def do_HEAD(self) -> None:            # noqa: N802
        self._dispatch("HEAD")

    def _dispatch(self, method: str) -> None:
        started = time.monotonic()
        self._status = 500
        parts = urlsplit(self.path)
        path = parts.path
        self._query = parse_qs(parts.query, keep_blank_values=True)
        self._method = method
        try:
            self._route(method, path)
        except AppError as exc:
            self._error(_status_for(exc), exc.code, exc.message, detail=exc.detail)
        except (BrokenPipeError, ConnectionResetError):
            raise
        except Exception:                                            # pragma: no cover - 兜底
            self.console.logger.exception("console request failed path=%s", path)
            if self._status == 500:
                self._error(HTTPStatus.INTERNAL_SERVER_ERROR, "CONSOLE_INTERNAL", "看板内部错误")
        finally:
            elapsed = (time.monotonic() - started) * 1000
            self.console.logger.info(
                "console request ip=%s method=%s path=%s status=%s ms=%.0f",
                self.client_address[0],
                method,
                path,
                self._status,
                elapsed,
            )

    def _route(self, method: str, path: str) -> None:
        if path == "/":
            if method != "GET":
                return self._method_not_allowed("GET")
            return self._send(
                HTTPStatus.OK, PAGE_HTML.encode("utf-8"), "text/html; charset=utf-8"
            )
        if path == "/favicon.ico":
            return self._send(HTTPStatus.NO_CONTENT, b"", "text/plain")
        if path == "/api/session":
            if method == "GET":
                return self._send_json({"authenticated": self._authenticated()})
            if method == "POST":
                return self._login()
            return self._method_not_allowed("GET, POST")
        if path == "/api/logout":
            if method != "GET":
                return self._method_not_allowed("GET")
            return self._logout()

        short = _SHORT_LINK_RE.fullmatch(path)
        if short:
            if method != "GET":
                return self._method_not_allowed("GET")
            return self._serve_short_link(short.group(1))

        if path in BINDING_ACTION_ROUTES:
            if method != "POST":
                return self._method_not_allowed("POST")
            if not self._require_auth():
                return
            return self._run_binding_action(path)

        if path in ORG_ACTION_ROUTES:
            if method != "POST":
                return self._method_not_allowed("POST")
            if not self._require_auth():
                return
            return self._run_org_action(path)

        if path in ACTION_ROUTES:
            if method != "POST":
                return self._method_not_allowed("POST")
            if not self._require_auth():
                return
            return self._run_action(path)

        if path in GET_ROUTES:
            if method != "GET":
                return self._method_not_allowed("GET")
            if not self._require_auth():
                return
            return self._run_get(path)

        detail = _TASK_DETAIL_RE.fullmatch(path)
        if detail:
            if method != "GET":
                return self._method_not_allowed("GET")
            if not self._require_auth():
                return
            return self._send_json(self.console.reader.task_detail(unquote(detail.group(1))))

        return self._not_found()

    # --- 认证 ---------------------------------------------------------------

    def _cookie_value(self) -> str | None:
        raw = self.headers.get("Cookie")
        if not raw:
            return None
        jar = SimpleCookie()
        try:
            jar.load(raw)
        except CookieError:
            return None
        morsel = jar.get(COOKIE_NAME)
        return None if morsel is None else morsel.value

    def _authenticated(self) -> bool:
        return self.console.sessions.validate(self._cookie_value())

    def _require_auth(self) -> bool:
        if self._authenticated():
            return True
        self._error(HTTPStatus.UNAUTHORIZED, "CONSOLE_UNAUTHORIZED", "未认证：先用一次性口令登录")
        return False

    def _origin_allowed(self) -> bool:
        origin = self.headers.get("Origin")
        if not origin:
            return True                                  # 非浏览器客户端（curl/单测）
        parts = urlsplit(origin)
        return parts.scheme in ("http", "https") and parts.hostname in ALLOWED_HOSTS

    def _login(self) -> None:
        ip = self.client_address[0]
        retry = self.console.throttle.retry_after(ip)
        if retry > 0:
            self.console.logger.warning("console login throttled ip=%s retry_after=%ss", ip, retry)
            return self._error(
                HTTPStatus.TOO_MANY_REQUESTS,
                "CONSOLE_THROTTLED",
                f"尝试过于频繁，请 {retry} 秒后再试",
                {"Retry-After": str(retry)},
            )
        if not self._origin_allowed():
            return self._error(HTTPStatus.FORBIDDEN, "CONSOLE_ORIGIN_FORBIDDEN", "来源不被允许")
        payload = self._read_json()
        token = payload.get("token")
        if not self.console.token.redeem(token):
            delay = self.console.throttle.record_failure(ip)
            self.console.logger.warning("console login failed ip=%s retry_after=%ss", ip, delay)
            message = (
                "口令已失效：一次性口令成功登录后即作废，请重启看板进程取新口令"
                if self.console.token.used and self.console.token.matches(token)
                else "口令不正确：请从终端复制粘贴（首尾空白与大小写已忽略）"
            )
            return self._error(
                HTTPStatus.UNAUTHORIZED,
                "CONSOLE_AUTH_FAILED",
                message,
                {"Retry-After": str(delay)},
            )
        self.console.throttle.record_success(ip)
        self.console.logger.info("console login ok ip=%s", ip)
        value = self.console.sessions.issue()
        self._send_json(
            {"ok": True},
            status=HTTPStatus.OK,
            extra_headers={
                "Set-Cookie": session_cookie(value, max_age=self.console.session_ttl_seconds)
            },
        )

    def _logout(self) -> None:
        self.console.sessions.revoke(self._cookie_value())
        self._send_json({"ok": True}, extra_headers={"Set-Cookie": clear_cookie()})

    # --- GET 查询 -----------------------------------------------------------

    def _one(self, name: str) -> str | None:
        values = self._query.get(name) or []
        return values[0] if values else None

    def _run_get(self, path: str) -> None:
        reader = self.console.reader
        if path == "/api/meta":
            return self._send_json(reader.meta())
        if path == "/api/chat-bindings":
            return self._send_json(reader.chat_bindings())
        if path == "/api/orgs":
            payload = reader.orgs()
            payload["crypto"] = self.console.actions.describe_cipher()
            return self._send_json(payload)
        if path == "/api/board":
            return self._send_json(reader.board())
        if path == "/api/todo":
            return self._send_json(reader.todo())
        if path == "/api/health":
            return self._send_json(reader.health_report())
        if path == "/api/audit/actions":
            return self._send_json(reader.audit_actions())
        if path == "/api/tasks":
            states: list[str] = []
            for raw in self._query.get("state", []):
                states.extend([part.strip() for part in raw.split(",") if part.strip()])
            return self._send_json(
                reader.tasks(
                    states=states or None,
                    since=self._one("since"),
                    until=self._one("until"),
                    limit=self._one("limit"),
                    offset=self._one("offset"),
                )
            )
        if path == "/api/audit":
            return self._send_json(
                reader.audit(
                    task_id=self._one("task_id") or None,
                    action=self._one("action") or None,
                    since=self._one("since"),
                    until=self._one("until"),
                    limit=self._one("limit"),
                )
            )
        return self._not_found()

    # --- POST 动作 ----------------------------------------------------------

    def _run_action(self, path: str) -> None:
        if not self._origin_allowed():
            return self._error(HTTPStatus.FORBIDDEN, "CONSOLE_ORIGIN_FORBIDDEN", "来源不被允许")
        payload = self._read_json()
        task_id = payload.get("task_id")
        if not isinstance(task_id, str) or not task_id.strip():
            return self._error(HTTPStatus.BAD_REQUEST, "CONSOLE_BAD_REQUEST", "缺少 task_id")
        task_id = task_id.strip()
        ip = self.client_address[0]
        actions = self.console.actions

        if path == "/api/actions/resend_pdf":
            result = actions.resend_pdf(task_id, ip=ip)
        elif path == "/api/actions/regenerate_short_link":
            kind = payload.get("kind") or "pdf"
            result = actions.regenerate_short_link(task_id, kind=str(kind), ip=ip)
            result["url"] = f"http://{self.console.host}:{self.console.port}{result['path']}"
        elif path == "/api/actions/reconcile_unknown":
            result = actions.reconcile_unknown(
                task_id,
                conclusion=str(payload.get("conclusion") or ""),
                evidence=str(payload.get("evidence") or ""),
                ip=ip,
            )
        elif path == "/api/actions/backfill":
            artifacts_raw = payload.get("artifacts")
            if not isinstance(artifacts_raw, Mapping) or not artifacts_raw:
                return self._error(HTTPStatus.BAD_REQUEST, "CONSOLE_BAD_REQUEST", "缺少 artifacts")
            artifacts = {
                str(kind): decode_base64(data, kind=str(kind))
                for kind, data in artifacts_raw.items()
            }
            result = actions.backfill(task_id, artifacts, ip=ip)
        else:                                                        # pragma: no cover - 路由已限定
            return self._not_found()
        return self._send_json({"ok": True, "result": result})

    # --- POST 会话绑定 ------------------------------------------------------

    def _run_binding_action(self, path: str) -> None:
        if not self._origin_allowed():
            return self._error(HTTPStatus.FORBIDDEN, "CONSOLE_ORIGIN_FORBIDDEN", "来源不被允许")
        payload = self._read_json()
        ip = self.client_address[0]
        actions = self.console.actions

        if path == "/api/chat-bindings/save":
            org_ids = payload.get("org_ids")
            if not isinstance(org_ids, list):
                return self._error(
                    HTTPStatus.BAD_REQUEST, "CONSOLE_BAD_REQUEST", "org_ids 必须是数组"
                )
            result = actions.chat_binding_save(
                chat_type=str(payload.get("chat_type") or ""),
                chat_id=payload.get("chat_id"),
                user_id=payload.get("user_id"),
                org_ids=org_ids,
                ip=ip,
            )
        elif path == "/api/chat-bindings/remove":
            org_id = payload.get("org_id")
            if not isinstance(org_id, str) or not org_id.strip():
                return self._error(
                    HTTPStatus.BAD_REQUEST, "CONSOLE_BAD_REQUEST", "缺少 org_id"
                )
            result = actions.chat_binding_remove(
                chat_type=str(payload.get("chat_type") or ""),
                chat_id=payload.get("chat_id"),
                user_id=payload.get("user_id"),
                org_id=org_id.strip(),
                ip=ip,
            )
        elif path == "/api/chat-bindings/clear":
            result = actions.chat_binding_clear(
                chat_type=str(payload.get("chat_type") or ""),
                chat_id=payload.get("chat_id"),
                user_id=payload.get("user_id"),
                ip=ip,
            )
        elif path == "/api/chat-bindings/scope-all":
            result = actions.chat_binding_scope_all(
                chat_type=str(payload.get("chat_type") or ""),
                chat_id=payload.get("chat_id"),
                confirm=payload.get("confirm") is True,
                ip=ip,
            )
        elif path == "/api/chat-bindings/alias":
            alias = payload.get("alias")
            if not isinstance(alias, str):
                return self._error(
                    HTTPStatus.BAD_REQUEST, "CONSOLE_BAD_REQUEST", "alias 必须是字符串"
                )
            result = actions.chat_alias_set(
                chat_type=str(payload.get("chat_type") or ""),
                chat_id=payload.get("chat_id"),
                user_id=payload.get("user_id"),
                alias=alias,
                ip=ip,
            )
        elif path == "/api/chat-bindings/alias-clear":
            result = actions.chat_alias_clear(
                chat_type=str(payload.get("chat_type") or ""),
                chat_id=payload.get("chat_id"),
                user_id=payload.get("user_id"),
                ip=ip,
            )
        else:                                                        # pragma: no cover - 路由已限定
            return self._not_found()
        return self._send_json({"ok": True, "result": result})

    # --- POST 单位库 --------------------------------------------------------

    def _run_org_action(self, path: str) -> None:
        if not self._origin_allowed():
            return self._error(HTTPStatus.FORBIDDEN, "CONSOLE_ORIGIN_FORBIDDEN", "来源不被允许")
        payload = self._read_json()
        ip = self.client_address[0]
        actions = self.console.actions

        if path == "/api/orgs/save":
            result = actions.org_save(
                org_id=payload.get("org_id"),
                seller_name=payload.get("seller_name"),
                seller_tax_no=payload.get("seller_tax_no"),
                login_phone=payload.get("login_phone"),
                password=payload.get("password"),
                default_invoice_type=payload.get("default_invoice_type"),
                ip=ip,
            )
        elif path == "/api/orgs/status":
            result = actions.org_set_status(
                org_id=payload.get("org_id"),
                status=payload.get("status"),
                ip=ip,
            )
        elif path == "/api/orgs/delete":
            result = actions.org_delete(
                org_id=payload.get("org_id"),
                confirm=payload.get("confirm") is True,
                ip=ip,
            )
        elif path == "/api/orgs/bind-sessions":
            result = actions.org_bind_sessions(
                org_id=payload.get("org_id"),
                sessions=payload.get("sessions"),
                ip=ip,
            )
        elif path == "/api/orgs/reveal-password":
            result = actions.org_reveal_password(
                org_id=payload.get("org_id"),
                ip=ip,
            )
        else:                                                        # pragma: no cover - 路由已限定
            return self._not_found()
        return self._send_json({"ok": True, "result": result})

    # --- 请求体 -------------------------------------------------------------

    def _read_json(self) -> dict[str, Any]:
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            raise AppError(
                "CONSOLE_BAD_REQUEST",
                "请求体必须是 application/json",
                doc_ref="§2.10",
                exit_code=2,
            )
        raw_length = self.headers.get("Content-Length")
        try:
            length = int(raw_length or 0)
        except ValueError as exc:
            raise AppError("CONSOLE_BAD_REQUEST", "Content-Length 不合法", doc_ref="§2.10", exit_code=2) from exc
        if length > MAX_BODY_BYTES:
            raise AppError(
                "CONSOLE_BODY_TOO_LARGE",
                f"请求体超过 {MAX_BODY_BYTES // (1024 * 1024)}MB 上限",
                doc_ref="§2.10",
                exit_code=2,
            )
        raw = self.rfile.read(length) if length else b""
        if not raw:
            return {}
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise AppError("CONSOLE_BAD_REQUEST", "请求体不是合法 JSON", doc_ref="§2.10", exit_code=2) from exc
        if not isinstance(parsed, dict):
            raise AppError("CONSOLE_BAD_REQUEST", "请求体必须是 JSON 对象", doc_ref="§2.10", exit_code=2)
        return parsed

    # --- 短链 ---------------------------------------------------------------

    def _serve_short_link(self, code: str) -> None:
        target = self.console.reader.short_link(code)
        if target is None:
            return self._error(HTTPStatus.NOT_FOUND, "CONSOLE_LINK_NOT_FOUND", "短链不存在、已撤销或已过期")
        root = Path(self.console.reader.archive_path).resolve()
        path = (root / str(target["rel_path"])).resolve()
        if root not in path.parents and path != root:
            return self._error(HTTPStatus.NOT_FOUND, "CONSOLE_LINK_NOT_FOUND", "短链目标越界")
        try:
            data = path.read_bytes()
        except OSError:
            return self._error(HTTPStatus.NOT_FOUND, "CONSOLE_LINK_NOT_FOUND", "产物文件不存在")
        kind = str(target["kind"])
        self._send(
            HTTPStatus.OK,
            data,
            CONTENT_TYPES.get(kind, "application/octet-stream"),
            {
                "Content-Disposition": f'inline; filename="{target["task_id"]}.{kind}"',
                "Content-Security-Policy": "default-src 'none'",
            },
        )


class ConsoleServer:
    """看板进程：只读查询 + 四个白名单动作；与主业务进程完全独立。"""

    def __init__(
        self,
        *,
        settings: Any,
        clock: Clock | None = None,
        token: str | None = None,
        logger: logging.Logger | None = None,
        session_ttl_seconds: int = SESSION_TTL_SECONDS,
        throttle: LoginThrottle | None = None,
    ) -> None:
        self.settings = settings
        self.clock = clock or SystemClock()
        self.logger = logger or logging.getLogger("app.console")
        self.token = OneTimeToken(token)
        self.session_ttl_seconds = session_ttl_seconds
        self.sessions = SessionStore(ttl_seconds=session_ttl_seconds)
        self.throttle = throttle or LoginThrottle()
        self.reader = ConsoleReader(
            db_path=Path(settings.runtime_db_path),
            archive_path=Path(settings.archive_path),
            tenant_id=settings.tenant_id,
            settings=settings,
            clock=self.clock,
        )
        self.actions = ConsoleActions(
            db_path=Path(settings.runtime_db_path), settings=settings, clock=self.clock
        )
        self.httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.host = DEFAULT_HOST
        self.port = 0

    # --- 生命周期 -----------------------------------------------------------

    def verify_schema(self) -> None:
        path = Path(self.settings.runtime_db_path)
        if not path.is_file():
            raise AppError(
                "CONSOLE_DB_MISSING",
                f"运行库不存在：{path}（先启动主业务进程，或跑 python -m app.cli migrate）",
                doc_ref="§2.10",
                exit_code=2,
            )
        try:
            tables = self.reader.table_names()
        except sqlite3.Error as exc:
            raise AppError(
                "CONSOLE_DB_UNREADABLE", f"运行库无法读取：{exc}", doc_ref="§2.10", exit_code=2
            ) from exc
        required = {
            "invoice_task",
            "state_transition",
            "audit_event",
            "pending_notify",
            "health_snapshot",
            "backup_run",
            "runtime_flag",
            "msg_ledger",
        }
        missing = sorted(required - tables)
        if missing:
            raise AppError(
                "CONSOLE_SCHEMA_OUTDATED",
                "运行库缺少看板所需表：" + "、".join(missing) + "；先跑 python -m app.cli migrate",
                doc_ref="§2.10",
                exit_code=2,
            )
        if "chat_org_binding" not in tables:
            raise AppError(
                "CONSOLE_SCHEMA_OUTDATED",
                "运行库缺少 chat_org_binding（迁移 0004）：先跑 python -m app.cli migrate",
                doc_ref="§2.10",
                exit_code=2,
            )
        if "console_short_link" not in tables:
            raise AppError(
                "CONSOLE_SCHEMA_OUTDATED",
                "运行库缺少 console_short_link（迁移 0003）：先跑 python -m app.cli migrate",
                doc_ref="§2.10",
                exit_code=2,
            )
        org_columns = self.reader.table_columns("org_catalog")
        missing_org = sorted({"login_phone", "password_cipher", "enabled"} - org_columns)
        if missing_org:
            raise AppError(
                "CONSOLE_SCHEMA_OUTDATED",
                "运行库 org_catalog 缺少单位库字段（"
                + "、".join(missing_org)
                + "，迁移 0005）：先跑 python -m app.cli migrate",
                doc_ref="§2.10",
                exit_code=2,
            )
        if "chat_alias" not in tables:
            raise AppError(
                "CONSOLE_SCHEMA_OUTDATED",
                "运行库缺少 chat_alias（迁移 0006）：先跑 python -m app.cli migrate",
                doc_ref="S9",
                exit_code=2,
            )
        if "chat_last_message" not in tables:
            raise AppError(
                "CONSOLE_SCHEMA_OUTDATED",
                "运行库缺少 chat_last_message（迁移 0007）：先跑 python -m app.cli migrate",
                doc_ref="S9",
                exit_code=2,
            )

    def bind(self, host: str = DEFAULT_HOST, port: int = DEFAULT_PORT) -> "ConsoleServer":
        bind_host = normalize_host(host)
        self.verify_schema()
        httpd = ThreadingHTTPServer((bind_host, int(port)), _Handler)
        httpd.daemon_threads = True
        httpd.console = self                        # type: ignore[attr-defined]
        self.httpd = httpd
        self.host = str(httpd.server_address[0])
        self.port = int(httpd.server_address[1])
        return self

    def start(self, host: str = DEFAULT_HOST, port: int = 0) -> "ConsoleServer":
        """后台线程启动（测试与嵌入式使用）。``port=0`` 取随机端口。"""
        self.bind(host, port)
        assert self.httpd is not None
        self._thread = threading.Thread(
            target=self.httpd.serve_forever, name="invoice-console", daemon=True
        )
        self._thread.start()
        self.logger.info("console listening http://%s:%s (loopback only)", self.host, self.port)
        return self

    def serve_forever(self) -> None:
        if self.httpd is None:
            raise RuntimeError("未绑定端口：先调用 bind()")
        self.logger.info("console listening http://%s:%s (loopback only)", self.host, self.port)
        try:
            self.httpd.serve_forever()
        finally:
            self.httpd.server_close()
            self.httpd = None

    def stop(self) -> None:
        httpd = self.httpd
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
            self.httpd = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

"""看板单测的公共装配（不属于被测代码）。

测试数据一律是合成数据：购方税号是虚构的，PDF 是 ``%PDF-1.4`` 头 + 一行说明。
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request

from app.clock import iso
from app.console.auth import LoginThrottle
from app.console.server import ConsoleServer
from tests.skeleton_support import clock, frame

TOKEN = "TEST-ONLY-TOKEN"
BUYER_TAX_NO = "91330100MA2TEST01X"


def order_text(amount_yuan: int) -> str:
    return f"给杭州测试贸易有限公司（税号 {BUYER_TAX_NO}）开一张 {amount_yuan} 元的数电普票，服务费"


def synthetic_pdf(tag: str) -> bytes:
    return (
        "%PDF-1.4\n"
        f"% 合成票样（无真实发票数据）tag={tag}\n"
        "1 0 obj<< /Type /Catalog >>endobj\n"
        "trailer<< /Root 1 0 R >>\n"
        "%%EOF\n"
    ).encode("utf-8")


def _drive_to_confirm(app, org_id: str, *, msgid: str, amount: int) -> str:
    result = app.gateway.ingest(frame(order_text(amount), msgid=msgid))
    assert result.accepted and result.task_id, result
    task_id = result.task_id
    ticket = app.pipeline.issue_ticket(
        task_id, org_id=org_id, source="private_chat", issued_by="system", user_id="zhangsan"
    )
    app.pipeline.redeem_ticket(ticket["ticket_id"], redeemed_by="zhangsan")
    app.pipeline.quote(task_id)
    app.pipeline.draft(task_id)
    app.pipeline.request_confirm(task_id)
    return task_id


def need_org_task(app, *, msgid: str = "msg-console-need-org", amount: int = 900) -> dict:
    result = app.gateway.ingest(frame(order_text(amount), msgid=msgid))
    assert result.accepted and result.task_id, result
    return app.pipeline.task(result.task_id)


def succeeded_task(
    app,
    org_id: str,
    *,
    msgid: str = "msg-console-ok",
    amount: int = 1000,
    invoice_no: str = "SYNTH-CONSOLE-1",
    archive: bool = True,
) -> dict:
    task_id = _drive_to_confirm(app, org_id, msgid=msgid, amount=amount)
    app.state_machine.advance(
        task_id,
        "SUBMITTING",
        event="confirm",
        by="zhangsan",
        patch={
            "confirmed_by": "zhangsan",
            "confirmed_at": iso(clock().now()),
            "remote_task_file": f"RTF-{invoice_no}",
            "remote_request_id": f"req-{invoice_no}",
        },
    )
    app.state_machine.advance(
        task_id,
        "SUCCEEDED",
        event="submit_ok",
        by="system",
        patch={"invoice_no": invoice_no, "invoice_date": "2026-12-27"},
    )
    if archive:
        app.pipeline.archive_artifacts(task_id, {"pdf": synthetic_pdf(task_id)}, by="ops")
    return app.pipeline.task(task_id)


def unknown_task(app, org_id: str, *, msgid: str = "msg-console-unknown", amount: int = 1200) -> dict:
    task_id = _drive_to_confirm(app, org_id, msgid=msgid, amount=amount)
    app.state_machine.advance(task_id, "SUBMITTING", event="confirm", by="zhangsan")
    app.state_machine.advance(
        task_id,
        "UNKNOWN",
        event="no_receipt",
        by="system",
        patch={"remote_task_file": "RTF-UNKNOWN", "remote_request_id": "req-unknown"},
    )
    return app.pipeline.task(task_id)


def start_console(
    app,
    *,
    token: str = TOKEN,
    throttle: LoginThrottle | None = None,
    session_ttl_seconds: int = 3600,
) -> ConsoleServer:
    server = ConsoleServer(
        settings=app.settings,
        clock=app.clock,
        token=token,
        throttle=throttle or LoginThrottle(base_delay=0, max_delay=0),
        session_ttl_seconds=session_ttl_seconds,
    )
    return server.start(port=0)


class Client:
    """极简 HTTP 客户端（标准库），用来验证真实 socket 行为。"""

    def __init__(self, server: ConsoleServer) -> None:
        self.server = server
        self.cookie: str | None = None

    def url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.server.port}{path}"

    def call(
        self,
        path: str,
        *,
        method: str = "GET",
        body=None,
        cookie: str | None = None,
        content_type: str = "application/json",
        headers: dict | None = None,
    ):
        data = None
        if body is not None:
            data = body if isinstance(body, (bytes, bytearray)) else json.dumps(body).encode("utf-8")
        request = urllib.request.Request(self.url(path), data=data, method=method)
        if data is not None:
            request.add_header("Content-Type", content_type)
        if cookie:
            request.add_header("Cookie", cookie)
        for name, value in (headers or {}).items():
            request.add_header(name, value)
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, dict(response.headers), response.read()
        except urllib.error.HTTPError as exc:
            return exc.code, dict(exc.headers), exc.read()

    def json(self, path: str, **kwargs):
        status, headers, body = self.call(path, **kwargs)
        payload = json.loads(body) if body else {}
        return status, headers, payload

    def login(self, token: str = TOKEN):
        status, headers, _ = self.call("/api/session", method="POST", body={"token": token})
        if status == 200:
            raw = headers.get("Set-Cookie") or ""
            self.cookie = raw.split(";", 1)[0]
        return status, headers

    def get(self, path: str, cookie: str | None = None):
        return self.json(path, cookie=cookie or self.cookie)

    def post(self, path: str, body, cookie: str | None = None):
        return self.json(path, method="POST", body=body, cookie=cookie or self.cookie)

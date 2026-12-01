"""``depfix serve``: the webhook endpoint for the hosted GitHub App.

A small threaded HTTP server from the standard library. It is meant to sit
behind a TLS-terminating load balancer or reverse proxy; it serves only

* ``POST /webhooks/github`` -- signed GitHub App deliveries, and
* ``GET /healthz`` -- liveness, which also checks the database.
"""

from __future__ import annotations

import json
import logging
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from sqlalchemy import text

from depfix.hosted.webhooks import SignatureError, handle_delivery
from depfix.storage import get_engine, session_scope

logger = logging.getLogger(__name__)

#: GitHub caps webhook payloads at 25 MB.
MAX_BODY_BYTES = 25 * 1024 * 1024


def make_handler(secret: str) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "depfix"
        sys_version = ""

        def _reply(self, status: int, payload: dict) -> None:
            data = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, fmt: str, *args: object) -> None:
            logger.info("%s %s", self.address_string(), fmt % args)

        def do_GET(self) -> None:
            if self.path != "/healthz":
                self._reply(404, {"error": "not found"})
                return
            try:
                with get_engine().connect() as conn:
                    conn.execute(text("SELECT 1"))
            except Exception as exc:
                self._reply(503, {"ok": False, "error": type(exc).__name__})
                return
            self._reply(200, {"ok": True})

        def do_POST(self) -> None:
            if self.path != "/webhooks/github":
                self._reply(404, {"error": "not found"})
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = -1
            if length < 0 or length > MAX_BODY_BYTES:
                self._reply(413, {"error": "body too large"})
                return
            body = self.rfile.read(length)
            try:
                with session_scope() as session:
                    handled = handle_delivery(
                        session, secret=secret, headers=dict(self.headers.items()), body=body
                    )
            except SignatureError as exc:
                logger.warning("rejected delivery: %s", exc)
                self._reply(401, {"error": "invalid signature"})
                return
            except (ValueError, UnicodeDecodeError):
                self._reply(400, {"error": "invalid payload"})
                return
            except Exception:
                logger.exception("webhook handling failed")
                # 500 makes GitHub show the failure; it can be redelivered.
                self._reply(500, {"error": "internal error"})
                return
            self._reply(202, handled.as_dict())

    return Handler


def serve(host: str, port: int, secret: str) -> None:
    if not secret:
        raise SystemExit("GITHUB_WEBHOOK_SECRET is required for depfix serve")
    httpd = ThreadingHTTPServer((host, port), make_handler(secret))
    logger.info("depfix serve listening on %s:%d", host, port)
    try:
        httpd.serve_forever()
    finally:
        httpd.server_close()

"""Vercel Python function for the Telegram webhook.

GET is the health check. POST hands the request to `sre_agent.webhook`, which
holds all the logic. Stdlib HTTP only: with no framework in pyproject, Vercel
turns each api/*.py file into a function and picks up the `handler` class.
"""

import json
import logging
import os
from http.server import BaseHTTPRequestHandler
from pathlib import Path

from sre_agent import health
from sre_agent.config import Config, load_config
from sre_agent.webhook import MissingEnvError, WebhookDeps, build_webhook_deps, handle_webhook

logging.basicConfig(level=logging.INFO, format="%(message)s")
# httpx logs every request URL at INFO and Telegram URLs carry the bot token.
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("sre_agent.api")

IMPORT_MODE = "installed"  # Vercel installs the project from pyproject (task 3)
MAX_BODY_BYTES = 64 * 1024  # Telegram updates are a few KB
CONFIG_PATH = Path(__file__).resolve().parent.parent / "config.yaml"

# Built once per cold start, only after a successful build: a deploy that is
# missing an env var keeps answering 503 until it is fixed and redeployed.
_cache: tuple[Config, WebhookDeps] | None = None


def _get_deps() -> tuple[Config, WebhookDeps]:
    global _cache
    if _cache is None:
        config = load_config(CONFIG_PATH)
        _cache = (config, build_webhook_deps(config, os.environ))
    return _cache


class handler(BaseHTTPRequestHandler):  # noqa: N801  # Vercel requires this lowercase name
    def _send(self, status: int, body: bytes = b"", content_type: str | None = None) -> None:
        self.send_response(status)
        if content_type:
            self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def do_GET(self) -> None:
        body = json.dumps(health.status(IMPORT_MODE)).encode()
        self._send(200, body, "application/json")

    def do_POST(self) -> None:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length < 0:
            self._send(400)
            return
        if length > MAX_BODY_BYTES:
            self._send(413)
            return
        try:
            config, deps = _get_deps()
        except MissingEnvError as exc:
            # The name only, never the value. 503 so a broken deploy cannot look healthy.
            log.error("webhook: misconfigured, missing env %s", exc.name)
            self._send(503)
            return
        except Exception as exc:
            log.error("webhook: misconfigured, %s", type(exc).__name__)
            self._send(503)
            return
        body = self.rfile.read(length) if length else b""
        resp = handle_webhook(dict(self.headers.items()), body, deps, config)
        self._send(resp.status, resp.body)

    def _method_not_allowed(self) -> None:
        self.send_response(405)
        self.send_header("Allow", "GET, POST")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_PUT(self) -> None:
        self._method_not_allowed()

    def do_DELETE(self) -> None:
        self._method_not_allowed()

    def do_PATCH(self) -> None:
        self._method_not_allowed()

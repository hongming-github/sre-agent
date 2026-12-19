"""Vercel Python function for the Telegram webhook (spike: health check only).

Stdlib only on purpose: with no framework in pyproject, Vercel turns each api/*.py file into a
function and picks up the `handler` class.
"""

import json
import sys
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from types import ModuleType


def _import_health() -> tuple[ModuleType, str]:
    # The spike's question: does Vercel install the project's own package from pyproject?
    # If not, fall back to the bundled src/ directory and record which path worked.
    try:
        from sre_agent import health

        return health, "installed"
    except ImportError:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
        from sre_agent import health

        return health, "sys.path"


_health, IMPORT_MODE = _import_health()


class handler(BaseHTTPRequestHandler):  # noqa: N801  # Vercel requires this lowercase name
    def do_GET(self) -> None:
        body = json.dumps(_health.status(IMPORT_MODE)).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _method_not_allowed(self) -> None:
        # The real webhook (POST) arrives in task 20.
        self.send_response(405)
        self.send_header("Allow", "GET")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self) -> None:
        self._method_not_allowed()

    def do_PUT(self) -> None:
        self._method_not_allowed()

    def do_DELETE(self) -> None:
        self._method_not_allowed()

    def do_PATCH(self) -> None:
        self._method_not_allowed()

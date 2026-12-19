import importlib.util
import io
import json
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

API_FILE = Path(__file__).resolve().parent.parent / "api" / "telegram.py"


def load_module() -> ModuleType:
    # Load by path: api/ is deliberately not a package, Vercel treats each file as a function.
    spec = importlib.util.spec_from_file_location("api_telegram", API_FILE)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeRequest:
    """Minimal socket stand-in: BaseHTTPRequestHandler reads via makefile()."""

    def __init__(self, raw: bytes) -> None:
        self.raw = raw
        self.out = io.BytesIO()

    def makefile(self, mode: str, *_args: Any, **_kwargs: Any) -> io.BytesIO:
        return io.BytesIO(self.raw) if "r" in mode else self.out

    def sendall(self, data: bytes) -> None:
        self.out.write(data)


def call(module: ModuleType, method: str) -> tuple[int, dict[str, str], bytes]:
    request = FakeRequest(f"{method} /api/telegram HTTP/1.1\r\nHost: x\r\n\r\n".encode())
    module.handler(request, ("127.0.0.1", 0), object())
    head, _, body = request.out.getvalue().partition(b"\r\n\r\n")
    lines = head.decode().split("\r\n")
    status = int(lines[0].split()[1])
    headers = dict(line.split(": ", 1) for line in lines[1:])
    return status, headers, body


def test_get_returns_health_json(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VERCEL_REGION", "sin1")
    status, headers, body = call(load_module(), "GET")
    assert status == 200
    assert headers["Content-Type"] == "application/json"
    payload = json.loads(body)
    assert payload["service"] == "sre-agent"
    assert payload["region"] == "sin1"
    assert payload["import_mode"] in {"installed", "sys.path"}


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "PATCH"])
def test_other_methods_are_405(method: str) -> None:
    status, _, _ = call(load_module(), method)
    assert status == 405

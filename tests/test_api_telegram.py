import importlib.util
import io
import json
from collections.abc import Mapping
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from sre_agent.webhook import WebhookDeps, WebhookResponse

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


def call(
    module: ModuleType,
    method: str,
    body: bytes = b"",
    headers: dict[str, str] | None = None,
    content_length: str | None = None,
) -> tuple[int, dict[str, str], bytes]:
    hdrs = {"Host": "x", **(headers or {})}
    if method == "POST":
        hdrs["Content-Length"] = content_length if content_length is not None else str(len(body))
    head = "".join(f"{k}: {v}\r\n" for k, v in hdrs.items())
    raw = f"{method} /api/telegram HTTP/1.1\r\n{head}\r\n".encode() + body
    request = FakeRequest(raw)
    module.handler(request, ("127.0.0.1", 0), object())
    out, _, resp_body = request.out.getvalue().partition(b"\r\n\r\n")
    lines = out.decode().split("\r\n")
    status = int(lines[0].split()[1])
    resp_headers = dict(line.split(": ", 1) for line in lines[1:])
    return status, resp_headers, resp_body


def test_get_returns_health_json(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VERCEL_REGION", "sin1")
    status, headers, body = call(load_module(), "GET")
    assert status == 200
    assert headers["Content-Type"] == "application/json"
    payload = json.loads(body)
    assert payload["service"] == "sre-agent"
    assert payload["region"] == "sin1"
    assert payload["import_mode"] == "installed"


@pytest.mark.parametrize("method", ["PUT", "DELETE", "PATCH"])
def test_other_methods_are_405(method: str) -> None:
    status, _, _ = call(load_module(), method)
    assert status == 405


ALL_ENV = {
    "SRE_GITHUB_TOKEN": "gh",
    "TELEGRAM_BOT_TOKEN": "1:t",
    "TELEGRAM_CHAT_ID": "42",
    "SRE_DATABASE_URL": "postgresql://u:p@h/db",
    "TELEGRAM_WEBHOOK_SECRET": "right-secret",
}


def set_env(monkeypatch: pytest.MonkeyPatch, **overrides: str | None) -> None:
    for name, value in {**ALL_ENV, **overrides}.items():
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)


def test_post_without_secret_is_403_and_merges_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    set_env(monkeypatch)
    status, _, body = call(load_module(), "POST", b'{"update_id": 0}')
    assert status == 403
    assert body == b""


def test_post_with_secret_reaches_handle_webhook(monkeypatch: pytest.MonkeyPatch) -> None:
    set_env(monkeypatch)
    module = load_module()
    seen: dict[str, Any] = {}

    def fake_handle(
        headers: Mapping[str, str], body: bytes, deps: WebhookDeps, _config: Any
    ) -> WebhookResponse:
        seen["secret"] = {k.lower(): v for k, v in headers.items()}[
            "x-telegram-bot-api-secret-token"
        ]
        seen["body"] = body
        seen["deps"] = deps
        return WebhookResponse(200, b"ok")

    monkeypatch.setattr(module, "handle_webhook", fake_handle)
    status, _, body = call(
        module, "POST", b'{"update_id": 0}', {"X-Telegram-Bot-Api-Secret-Token": "right-secret"}
    )
    assert (status, body) == (200, b"ok")
    assert seen["secret"] == "right-secret"
    assert seen["body"] == b'{"update_id": 0}'
    assert seen["deps"].chat_id == 42


def test_deps_are_built_once_per_cold_start(monkeypatch: pytest.MonkeyPatch) -> None:
    set_env(monkeypatch)
    module = load_module()
    builds: list[int] = []
    real = module.build_webhook_deps

    def counting(*args: Any) -> WebhookDeps:
        builds.append(1)
        return real(*args)  # type: ignore[no-any-return]

    monkeypatch.setattr(module, "build_webhook_deps", counting)
    call(module, "POST", b"{}")
    call(module, "POST", b"{}")
    assert len(builds) == 1


def test_oversized_body_is_413_before_anything_else(monkeypatch: pytest.MonkeyPatch) -> None:
    set_env(monkeypatch)
    status, _, _ = call(load_module(), "POST", b"", content_length=str(64 * 1024 + 1))
    assert status == 413


@pytest.mark.parametrize("length", ["abc", "-5"])
def test_bad_content_length_is_400(monkeypatch: pytest.MonkeyPatch, length: str) -> None:
    set_env(monkeypatch)
    status, _, _ = call(load_module(), "POST", b"", content_length=length)
    assert status == 400


@pytest.mark.parametrize("missing", sorted(ALL_ENV))
def test_misconfigured_env_is_503_for_every_post(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, missing: str
) -> None:
    set_env(monkeypatch, **{missing: None})
    caplog.set_level("INFO")
    module = load_module()
    headers = {"X-Telegram-Bot-Api-Secret-Token": "right-secret"}
    assert call(module, "POST", b'{"update_id": 0}', headers)[0] == 503
    assert call(module, "POST", b'{"update_id": 0}')[0] == 503  # even without the secret
    assert missing in caplog.text
    assert "right-secret" not in caplog.text


def test_empty_webhook_secret_is_503(monkeypatch: pytest.MonkeyPatch) -> None:
    set_env(monkeypatch, TELEGRAM_WEBHOOK_SECRET="")
    assert call(load_module(), "POST", b"{}")[0] == 503


def test_vercel_json_allows_30_seconds_and_keeps_exclusions() -> None:
    config = json.loads((API_FILE.parent.parent / "vercel.json").read_text("utf-8"))
    function = config["functions"]["api/**/*.py"]
    assert function["maxDuration"] == 30
    assert "scripts/**" in function["excludeFiles"]

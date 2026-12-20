"""Tests for scripts/setup_webhook.py (plan task 20): fakes only, no network."""

import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

_PATH = Path(__file__).resolve().parent.parent / "scripts" / "setup_webhook.py"
_spec = importlib.util.spec_from_file_location("setup_webhook", _PATH)
assert _spec is not None
assert _spec.loader is not None
setup_webhook: Any = importlib.util.module_from_spec(_spec)
sys.modules["setup_webhook"] = setup_webhook
_spec.loader.exec_module(setup_webhook)

TOKEN = "123456:BOT-token-value"
URL = "https://example.test/api/telegram"
INFO = {
    "url": URL,
    "pending_update_count": 0,
    "allowed_updates": ["callback_query"],
    "last_error_message": "Wrong response from the webhook: 503",
}


class Harness:
    def __init__(self, probe_statuses: list[int], set_webhook_ok: bool = True) -> None:
        self.probe_statuses = list(probe_statuses)
        self.set_webhook_ok = set_webhook_ok
        self.requests: list[httpx.Request] = []
        self.clipboard: list[str] = []
        self.prompts: list[str] = []
        self.http = httpx.Client(transport=httpx.MockTransport(self._route))

    def _route(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.host == "api.telegram.org":
            if request.url.path.endswith("/setWebhook"):
                return httpx.Response(
                    200 if self.set_webhook_ok else 400,
                    json={"ok": self.set_webhook_ok, "result": True},
                )
            return httpx.Response(200, json={"ok": True, "result": INFO})
        status = self.probe_statuses.pop(0) if self.probe_statuses else 200
        return httpx.Response(status)

    def _input(self, prompt: str = "") -> str:
        self.prompts.append(prompt)
        return ""

    def run(self, argv: list[str] | None = None) -> int:
        return int(
            setup_webhook.main(
                argv or ["--url", URL],
                getpass_fn=lambda _p="": TOKEN,
                input_fn=self._input,
                copy=self.clipboard.append,
                http=self.http,
            )
        )

    def probes(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.host != "api.telegram.org"]

    def telegram(self, method: str) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.path.endswith("/" + method)]


def test_happy_path_sets_webhook_with_secret_and_allowed_updates() -> None:
    h = Harness([200])
    assert h.run() == 0
    secret = h.clipboard[0]
    body = json.loads(h.telegram("setWebhook")[0].content)
    assert body == {
        "url": URL,
        "secret_token": secret,
        "allowed_updates": ["callback_query"],
        "drop_pending_updates": True,
    }
    assert h.telegram("getWebhookInfo")


def test_generated_secret_fits_telegrams_rules() -> None:
    h = Harness([200])
    h.run()
    assert re.fullmatch(r"[A-Za-z0-9_-]{1,256}", h.clipboard[0])
    assert len(h.clipboard[0]) >= 32


def test_probe_sends_the_secret_header_and_a_non_callback_update() -> None:
    h = Harness([200])
    h.run()
    probe = h.probes()[0]
    assert probe.method == "POST"
    assert str(probe.url) == URL
    assert probe.headers["X-Telegram-Bot-Api-Secret-Token"] == h.clipboard[0]
    assert json.loads(probe.content) == {"update_id": 0}
    # The probe happens before setWebhook.
    assert h.requests.index(probe) < h.requests.index(h.telegram("setWebhook")[0])


def test_secret_and_token_are_never_printed(capsys: pytest.CaptureFixture[str]) -> None:
    h = Harness([403, 200])
    h.run()
    captured = capsys.readouterr()
    out = captured.out + captured.err
    assert h.clipboard[0] not in out
    assert TOKEN not in out
    # The instruction names the variable only, and goes through the prompt.
    assert any("TELEGRAM_WEBHOOK_SECRET" in p for p in h.prompts)


def test_info_output_has_only_the_expected_fields(capsys: pytest.CaptureFixture[str]) -> None:
    Harness([200]).run()
    out = capsys.readouterr().out
    assert URL in out
    assert "pending_update_count" in out
    assert "Wrong response from the webhook: 503" in out
    assert "callback_query" in out


def test_403_loops_back_to_press_enter_then_succeeds(capsys: pytest.CaptureFixture[str]) -> None:
    h = Harness([403, 403, 200])
    assert h.run() == 0
    assert len(h.probes()) == 3
    assert len(h.prompts) == 3
    assert "not deployed" in capsys.readouterr().out
    assert len(h.telegram("setWebhook")) == 1


def test_three_403s_give_up_without_setting_the_webhook() -> None:
    h = Harness([403, 403, 403])
    assert h.run() == 1
    assert len(h.probes()) == 3
    assert h.telegram("setWebhook") == []
    assert h.clipboard[-1] == ""  # cleared on the way out


def test_503_says_another_env_var_is_missing(capsys: pytest.CaptureFixture[str]) -> None:
    h = Harness([503, 200])
    assert h.run() == 0
    out = capsys.readouterr().out
    assert "another environment variable" in out


def test_clipboard_is_cleared_after_success() -> None:
    h = Harness([200])
    h.run()
    assert h.clipboard[-1] == ""
    assert len(h.clipboard) == 2


def test_set_webhook_failure_is_reported_without_token(capsys: pytest.CaptureFixture[str]) -> None:
    h = Harness([200], set_webhook_ok=False)
    assert h.run() == 1
    out = capsys.readouterr().out
    assert "setWebhook" in out
    assert TOKEN not in out
    assert h.clipboard[-1] == ""


def test_network_error_does_not_leak_the_token(capsys: pytest.CaptureFixture[str]) -> None:
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("failed " + str(request.url), request=request)

    h = Harness([])
    h.http = httpx.Client(transport=httpx.MockTransport(boom))
    assert h.run() == 1
    captured = capsys.readouterr()
    assert TOKEN not in captured.out + captured.err
    assert h.clipboard[-1] == ""


def test_default_url_is_the_production_project() -> None:
    assert setup_webhook.DEFAULT_URL == "https://sre-agent-rose.vercel.app/api/telegram"


def test_pbcopy_pipes_through_stdin(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Any] = []

    board = {"v": ""}

    def fake_run(cmd: list[str], **kwargs: Any) -> Any:
        calls.append((cmd, kwargs))
        if cmd == ["pbcopy"]:
            board["v"] = kwargs["input"]
        return subprocess.CompletedProcess(cmd, 0, stdout=board["v"])

    monkeypatch.setattr(setup_webhook.subprocess, "run", fake_run)
    setup_webhook.pbcopy("value")
    cmd, kwargs = calls[0]
    assert cmd == ["pbcopy"]
    assert kwargs["input"] == "value"
    assert "value" not in cmd


def test_pbcopy_fails_loudly_when_clipboard_unreachable(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run(cmd: list[str], **_kwargs: Any) -> Any:
        return subprocess.CompletedProcess(cmd, 0, stdout="something else")

    monkeypatch.setattr(setup_webhook.subprocess, "run", fake_run)
    with pytest.raises(SystemExit, match="Terminal app"):
        setup_webhook.pbcopy("value")


def test_info_mode_is_read_only_and_never_prints_the_token(
    capsys: pytest.CaptureFixture[str],
) -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        seen.append(method)
        result = (
            {"username": "demo_bot"}
            if method == "getMe"
            else {
                "url": "https://x/api/telegram",
                "pending_update_count": 2,
                "last_error_message": "Wrong response from the webhook: 403 Forbidden",
            }
        )
        return httpx.Response(200, json={"ok": True, "result": result})

    http = httpx.Client(transport=httpx.MockTransport(handler))
    code = setup_webhook.main(["--info"], getpass_fn=lambda _: "123:SECRET", http=http)
    out = capsys.readouterr().out
    assert code == 0
    assert seen == ["getMe", "getWebhookInfo"]
    assert "@demo_bot" in out and "403 Forbidden" in out
    assert "SECRET" not in out

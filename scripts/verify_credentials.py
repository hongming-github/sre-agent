"""Manually triggered credential check (plan task 2).

Prints one line per check: `PASS <name>`, `WARN <name>: <reason>` or
`FAIL <name>: <reason>`, and exits 1 if any check failed.

This repo is public, so Actions logs are public. Output is therefore limited
to check names, HTTP status codes, fixed messages and exception class names.
Never print response bodies, headers, tokens, chat ids or env var values.
"""

import json
import os
import sys
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path

from sre_agent.config import load_config

GITHUB_API = "https://api.github.com"
TELEGRAM_API = "https://api.telegram.org"
TIMEOUT_SECONDS = 20

# (status, reason). status is "PASS", "WARN" or "FAIL"; reason is only used
# when the status is not PASS and must be a fixed message, never remote data.
Result = tuple[str, str]
PASS: Result = ("PASS", "")

ANTHROPIC_ENV = (
    "ANTHROPIC_FEDERATION_RULE_ID",
    "ANTHROPIC_ORGANIZATION_ID",
    "ANTHROPIC_SERVICE_ACCOUNT_ID",
    "ANTHROPIC_WORKSPACE_ID",
    "ANTHROPIC_IDENTITY_TOKEN_FILE",
)


def _fail(reason: str) -> Result:
    return ("FAIL", reason)


def _missing_env(names: tuple[str, ...]) -> Result | None:
    # Only the variable *name* is reported, never its value.
    for name in names:
        if not os.environ.get(name):
            return _fail(f"missing env {name}")
    return None


def _http(
    url: str, headers: dict[str, str], body: dict[str, str] | None = None
) -> tuple[int, object]:
    """Return (status, parsed JSON or None). Non-2xx is returned, not raised."""
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers = {**headers, "Content-Type": "application/json"}
    request = urllib.request.Request(url, data=data, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            status = response.status
            raw = response.read()
    except urllib.error.HTTPError as exc:
        # The body of an error response is deliberately not read.
        return exc.code, None
    try:
        return status, json.loads(raw)
    except ValueError:
        return status, None


def _expect_200(url: str, headers: dict[str, str]) -> Result:
    status, _ = _http(url, headers)
    return PASS if status == 200 else _fail(f"HTTP {status}")


def _github_headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def _dependabot_alerts(url: str, headers: dict[str, str]) -> Result:
    status, _ = _http(url, headers)
    if status == 200:
        return PASS
    if status == 403:
        # Alerts are enabled in plan task 4, so 403 is expected before then.
        return ("WARN", "403, enable alerts in task 4")
    return _fail(f"HTTP {status}")


def _telegram_ok(status: int, payload: object) -> bool:
    return status == 200 and isinstance(payload, dict) and payload.get("ok") is True


def _telegram(token_env: str, chat_env: str) -> Result:
    if (missing := _missing_env((token_env, chat_env))) is not None:
        return missing
    # The bot token is part of the URL; exceptions from urllib can include the
    # URL, which is why the runner reduces every exception to its class name.
    base = f"{TELEGRAM_API}/bot{os.environ[token_env]}"
    status, payload = _http(f"{base}/getMe", {})
    if not _telegram_ok(status, payload):
        return _fail(f"getMe HTTP {status}")
    status, payload = _http(
        f"{base}/sendMessage",
        {},
        {
            "chat_id": os.environ[chat_env],
            "text": "sre-agent credential check: Telegram OK",
        },
    )
    if not _telegram_ok(status, payload):
        return _fail(f"sendMessage HTTP {status}")
    return PASS


def _openai() -> Result:
    if (missing := _missing_env(("OPENAI_API_KEY",))) is not None:
        return missing
    # Listing models is free; no completion is requested.
    return _expect_200(
        "https://api.openai.com/v1/models",
        {"Authorization": f"Bearer {os.environ['OPENAI_API_KEY']}"},
    )


def _claude(model: str) -> Result:
    if (missing := _missing_env(ANTHROPIC_ENV)) is not None:
        return missing
    # Imported here so the other checks run without the anthropic package.
    import anthropic

    try:
        # No explicit credentials: the SDK does the Workload Identity
        # Federation exchange from the ANTHROPIC_* env vars.
        client = anthropic.Anthropic()
        client.messages.create(
            model=model,
            max_tokens=5,
            messages=[{"role": "user", "content": "Reply with OK"}],
        )
    except anthropic.APIStatusError as exc:
        return _fail(f"{type(exc).__name__} HTTP {exc.status_code}")
    return PASS


def _run(name: str, check: Callable[[], Result]) -> bool:
    """Print one result line; return True if it was not a failure."""
    try:
        status, reason = check()
    except Exception as exc:
        # Only the class name: messages can contain URLs (bot token) or bodies.
        status, reason = "FAIL", type(exc).__name__
    print(f"{status} {name}" if status == "PASS" else f"{status} {name}: {reason}", flush=True)
    return status != "FAIL"


def main() -> int:
    cfg = load_config(Path(__file__).resolve().parent.parent / "config.yaml")
    ok = True

    token = os.environ.get("SRE_GITHUB_TOKEN")
    if not token:
        # Without a token every GitHub call would just 401, so skip them.
        ok &= _run("github", lambda: _fail("missing env SRE_GITHUB_TOKEN"))
    else:
        headers = _github_headers(token)
        for repo in cfg.repos:
            base = f"{GITHUB_API}/repos/{repo.owner}/{repo.name}"
            prefix = f"github:{repo.name}"
            ok &= _run(f"{prefix}:repo", lambda b=base: _expect_200(b, headers))
            ok &= _run(
                f"{prefix}:dependabot-alerts",
                lambda b=base: _dependabot_alerts(f"{b}/dependabot/alerts?per_page=1", headers),
            )
            for path in ("actions/runs", "deployments", "pulls"):
                label = path.split("/")[0]
                ok &= _run(
                    f"{prefix}:{label}",
                    lambda b=base, p=path: _expect_200(f"{b}/{p}?per_page=1", headers),
                )
        first = cfg.repos[0]
        # Plan task 13a depends on code search working with a fine-grained token.
        search = f"{GITHUB_API}/search/code?q=repo:{first.owner}/{first.name}+import&per_page=1"
        ok &= _run("github:code-search", lambda: _expect_200(search, headers))

    ok &= _run(
        "telegram",
        lambda: _telegram("TELEGRAM_BOT_TOKEN", cfg.telegram.chat_id_env),
    )
    ok &= _run("openai", _openai)
    ok &= _run("claude", lambda: _claude(cfg.llm.model))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())

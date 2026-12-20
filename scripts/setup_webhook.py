"""Register the Telegram webhook (plan task 20). Run once by the owner, locally.

    uv run python scripts/setup_webhook.py [--url https://.../api/telegram]

Steps:
  1. Ask (hidden input) for the bot token.
  2. Generate the webhook secret and copy it to the clipboard (never printed).
  3. You paste it into Vercel as TELEGRAM_WEBHOOK_SECRET (Production) and redeploy.
  4. The script POSTs a harmless update with the secret to the deployed URL: 200
     means the deploy has it. 403 means not deployed yet, 503 means another
     environment variable is missing; fix it and press Enter again (3 tries).
  5. setWebhook (secret_token, callback_query only, pending updates dropped),
     then getWebhookInfo, printing url, pending count, last error, allowed updates.
  6. The clipboard is cleared.

Neither the bot token nor the secret is ever printed.
"""

import argparse
import getpass
import json
import secrets
import subprocess
import sys
from collections.abc import Callable
from typing import Any

import httpx

DEFAULT_URL = "https://sre-agent-rose.vercel.app/api/telegram"
SECRET_HEADER = "X-Telegram-Bot-Api-Secret-Token"
MAX_PROBES = 3
ALLOWED_UPDATES = ["callback_query"]


class SetupError(Exception):
    """User-facing failure. The message never contains the token, the URL of a bot call or a body."""


def pbcopy(text: str) -> None:
    """Copy to the macOS clipboard and check it landed (some embedded terminals cannot)."""
    subprocess.run(["pbcopy"], input=text, text=True, check=False)
    if text:
        got = subprocess.run(["pbpaste"], capture_output=True, text=True, check=False).stdout
        if got != text:
            raise SystemExit(
                "FAIL the clipboard is not reachable from this terminal; "
                "run the script in the macOS Terminal app instead"
            )


def new_secret() -> str:
    # token_urlsafe uses A-Za-z0-9_- only, which is Telegram's allowed charset; 43 chars here.
    return secrets.token_urlsafe(32)


def probe(http: httpx.Client, url: str, secret: str) -> int:
    """POST an update with no callback_query. Returns the status, 0 on a network error."""
    try:
        resp = http.post(url, headers={SECRET_HEADER: secret}, json={"update_id": 0}, timeout=30.0)
    except httpx.HTTPError:
        return 0
    return resp.status_code


def telegram_call(http: httpx.Client, token: str, method: str, body: dict[str, Any]) -> Any:
    try:
        resp = http.post(f"https://api.telegram.org/bot{token}/{method}", json=body, timeout=30.0)
    except httpx.HTTPError:
        raise SetupError(f"{method}: no response from Telegram") from None
    try:
        data = resp.json()
    except ValueError:
        raise SetupError(f"{method}: unreadable response (status {resp.status_code})") from None
    if resp.status_code != 200 or not isinstance(data, dict) or data.get("ok") is not True:
        raise SetupError(f"{method}: Telegram refused (status {resp.status_code})")
    return data.get("result")


def _wait_until_deployed(
    http: httpx.Client, url: str, secret: str, input_fn: Callable[[str], str]
) -> bool:
    for attempt in range(1, MAX_PROBES + 1):
        input_fn(
            "Paste the secret into Vercel → Project sre-agent → Settings → Environment "
            "Variables as TELEGRAM_WEBHOOK_SECRET (Production), redeploy, then press Enter: "
        )
        status = probe(http, url, secret)
        if status == 200:
            print("PASS the deployment accepts the secret")
            return True
        if status == 403:
            print(
                f"FAIL ({attempt}/{MAX_PROBES}) 403: the secret is not deployed yet "
                "(variable missing, not Production, or no redeploy)"
            )
        elif status == 503:
            print(
                f"FAIL ({attempt}/{MAX_PROBES}) 503: another environment variable is missing "
                "(SRE_GITHUB_TOKEN, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, SRE_DATABASE_URL)"
            )
        else:
            print(f"FAIL ({attempt}/{MAX_PROBES}) unexpected answer, status {status}")
    return False


def _print_info(client: httpx.Client, token: str) -> int:
    try:
        me = telegram_call(client, token, "getMe", {})
        info = telegram_call(client, token, "getWebhookInfo", {})
    except SetupError as exc:
        print(f"FAIL {exc}")
        return 1
    me = me if isinstance(me, dict) else {}
    info = info if isinstance(info, dict) else {}
    print(f"bot: @{me.get('username')}")
    for key in ("url", "pending_update_count", "last_error_date", "last_error_message"):
        print(f"{key}: {info.get(key)}")
    print(f"allowed_updates: {json.dumps(info.get('allowed_updates'))}")
    return 0


def main(
    argv: list[str] | None = None,
    *,
    getpass_fn: Callable[[str], str] = getpass.getpass,
    input_fn: Callable[[str], str] = input,
    copy: Callable[[str], None] = pbcopy,
    http: httpx.Client | None = None,
) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    ap.add_argument("--url", default=DEFAULT_URL, help=f"webhook URL (default {DEFAULT_URL})")
    ap.add_argument(
        "--info", action="store_true", help="read-only: print the bot name and webhook status"
    )
    args = ap.parse_args(argv)

    client = http or httpx.Client()
    token = getpass_fn("Telegram bot token (hidden): ").strip()
    if not token:
        print("FAIL no token given")
        return 1
    if args.info:
        return _print_info(client, token)
    secret = new_secret()
    try:
        copy(secret)
        print("The webhook secret is on your clipboard (it is not shown).")
        if not _wait_until_deployed(client, args.url, secret, input_fn):
            print("FAILED: the deployment never accepted the secret; webhook not changed")
            return 1
        telegram_call(
            client,
            token,
            "setWebhook",
            {
                "url": args.url,
                "secret_token": secret,
                "allowed_updates": ALLOWED_UPDATES,
                "drop_pending_updates": True,
            },
        )
        print("PASS setWebhook")
        info = telegram_call(client, token, "getWebhookInfo", {})
    except SetupError as exc:
        print(f"FAIL {exc}")
        return 1
    finally:
        copy("")  # clear the clipboard whatever happened
    info = info if isinstance(info, dict) else {}
    print(f"url: {info.get('url')}")
    print(f"pending_update_count: {info.get('pending_update_count')}")
    if info.get("last_error_message"):
        print(f"last_error_message: {info['last_error_message']}")
    print(f"allowed_updates: {json.dumps(info.get('allowed_updates'))}")
    print("OK: webhook registered; clipboard cleared")
    return 0


if __name__ == "__main__":
    sys.exit(main())

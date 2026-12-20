import json
from collections.abc import Callable

import httpx
import pytest

from sre_agent.actions import TelegramReplies
from sre_agent.telegram import TelegramClient, TelegramError

TOKEN = "123456:SECRET-token-value"


def client_with(
    handler: Callable[[httpx.Request], httpx.Response],
) -> tuple[TelegramClient, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def wrapped(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    http = httpx.Client(transport=httpx.MockTransport(wrapped))
    return TelegramClient(TOKEN, http=http), seen


def test_send_message_returns_message_id_and_posts_payload() -> None:
    client, seen = client_with(
        lambda _: httpx.Response(200, json={"ok": True, "result": {"message_id": 77}})
    )
    payload = {"text": "hi", "parse_mode": "HTML", "disable_web_page_preview": True}
    assert client.send_message(42, payload) == 77
    request = seen[0]
    assert request.url.path == f"/bot{TOKEN}/sendMessage"
    assert str(request.url).startswith("https://api.telegram.org/")
    assert json.loads(request.content) == {"chat_id": 42, **payload}


def test_answer_callback_and_edit_message() -> None:
    client, seen = client_with(lambda _: httpx.Response(200, json={"ok": True, "result": True}))
    client.answer_callback("cb1", "done")
    client.edit_message(42, 9, "<b>x</b>")
    assert seen[0].url.path.endswith("/answerCallbackQuery")
    assert json.loads(seen[0].content) == {"callback_query_id": "cb1", "text": "done"}
    assert seen[1].url.path.endswith("/editMessageText")
    assert json.loads(seen[1].content) == {
        "chat_id": 42,
        "message_id": 9,
        "text": "<b>x</b>",
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }


def test_satisfies_telegram_replies_protocol() -> None:
    client, _ = client_with(lambda _: httpx.Response(200, json={"ok": True, "result": True}))
    replies: TelegramReplies = client
    assert replies is client


def test_http_error_status_raises_without_token_or_url() -> None:
    client, _ = client_with(lambda _: httpx.Response(401, json={"ok": False}))
    with pytest.raises(TelegramError) as info:
        client.send_message(1, {"text": "x"})
    assert info.value.method == "sendMessage"
    assert info.value.status == 401
    assert TOKEN not in str(info.value)
    assert "api.telegram.org" not in str(info.value)
    assert "SECRET" not in repr(info.value)


def test_ok_false_with_200_raises() -> None:
    client, _ = client_with(lambda _: httpx.Response(200, json={"ok": False, "error_code": 400}))
    with pytest.raises(TelegramError) as info:
        client.send_message(1, {"text": "x"})
    assert info.value.status == 400


def test_network_error_hides_token_everywhere() -> None:
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("failed connecting to " + str(request.url), request=request)

    client, _ = client_with(boom)
    with pytest.raises(TelegramError) as info:
        client.send_message(1, {"text": "x"})
    assert info.value.status == 0
    assert TOKEN not in str(info.value)
    # No chained cause: a traceback printed by a logger would show the URL.
    assert info.value.__cause__ is None
    assert info.value.__suppress_context__ is True


def test_non_json_body_raises() -> None:
    client, _ = client_with(lambda _: httpx.Response(200, text="<html>"))
    with pytest.raises(TelegramError):
        client.send_message(1, {"text": "x"})


def test_missing_message_id_raises() -> None:
    client, _ = client_with(lambda _: httpx.Response(200, json={"ok": True, "result": {}}))
    with pytest.raises(TelegramError):
        client.send_message(1, {"text": "x"})


def test_remove_buttons_sends_an_empty_keyboard() -> None:
    client, seen = client_with(lambda _: httpx.Response(200, json={"ok": True, "result": True}))
    client.remove_buttons(42, 9)
    assert seen[0].url.path.endswith("/editMessageReplyMarkup")
    assert json.loads(seen[0].content) == {
        "chat_id": 42,
        "message_id": 9,
        "reply_markup": {"inline_keyboard": []},
    }


def test_remove_buttons_error_hides_token() -> None:
    client, _ = client_with(lambda _: httpx.Response(400, json={"ok": False}))
    with pytest.raises(TelegramError) as info:
        client.remove_buttons(42, 9)
    assert info.value.method == "editMessageReplyMarkup"
    assert TOKEN not in str(info.value)


def test_send_document_uploads_multipart_and_returns_message_id() -> None:
    client, seen = client_with(
        lambda _: httpx.Response(200, json={"ok": True, "result": {"message_id": 9}})
    )
    assert client.send_document(42, "summary.md", b"# hello", "x" * 2000) == 9
    request = seen[0]
    assert request.url.path == f"/bot{TOKEN}/sendDocument"
    assert request.headers["content-type"].startswith("multipart/form-data")
    body = request.content
    assert b'name="chat_id"' in body and b"42" in body
    assert b'filename="summary.md"' in body and b"# hello" in body
    assert b"x" * 1024 in body and b"x" * 1025 not in body  # caption cut to 1024


def test_send_document_error_has_method_and_status_only() -> None:
    client, _ = client_with(
        lambda _: httpx.Response(400, json={"ok": False, "error_code": 400, "description": "bad"})
    )
    with pytest.raises(TelegramError) as info:
        client.send_document(42, "summary.md", b"secret case text")
    assert str(info.value) == "Telegram API call failed: method=sendDocument status=400"
    assert TOKEN not in str(info.value)
    assert "secret" not in str(info.value)


def test_send_document_without_message_id_is_an_error() -> None:
    client, _ = client_with(lambda _: httpx.Response(200, json={"ok": True, "result": True}))
    with pytest.raises(TelegramError):
        client.send_document(42, "summary.md", b"x")

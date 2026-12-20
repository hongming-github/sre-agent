"""Minimal Telegram Bot API client (sendMessage, answerCallbackQuery, editMessageText).

The bot token appears only in the URL path. Errors carry the method and the
HTTP status and nothing else: httpx exception messages contain the full URL
(token included), so they are never chained (`from None`) and never formatted.
"""

from typing import Any

import httpx

_API = "https://api.telegram.org"


class TelegramError(Exception):
    """A failed Bot API call. The message has the method and status only."""

    def __init__(self, method: str, status: int) -> None:
        super().__init__(f"Telegram API call failed: method={method} status={status}")
        self.method = method
        self.status = status  # 0 means no usable response (timeout, connection error, bad body)


class TelegramClient:
    def __init__(
        self, token: str, *, http: httpx.Client | None = None, timeout_seconds: float = 15.0
    ) -> None:
        self._token = token
        self._http = http or httpx.Client(timeout=timeout_seconds)
        self._timeout = timeout_seconds

    def _call(self, method: str, body: dict[str, Any], files: dict[str, Any] | None = None) -> Any:
        url = f"{_API}/bot{self._token}/{method}"
        try:
            if files is None:
                resp = self._http.post(url, json=body, timeout=self._timeout)
            else:  # multipart: fields go in `data`, the file in `files`
                resp = self._http.post(url, data=body, files=files, timeout=self._timeout)
        except httpx.HTTPError:
            raise TelegramError(method, 0) from None
        try:
            data = resp.json()
        except ValueError:
            raise TelegramError(
                method, resp.status_code if resp.status_code != 200 else 0
            ) from None
        if resp.status_code != 200 or not isinstance(data, dict) or data.get("ok") is not True:
            code = data.get("error_code") if isinstance(data, dict) else None
            status = resp.status_code if resp.status_code != 200 else (code or 0)
            raise TelegramError(method, int(status))
        return data.get("result")

    def send_message(self, chat_id: int | str, payload: dict[str, Any]) -> int:
        """Send a message; `payload` comes from TelegramMessage.payload(). Returns message_id."""
        result = self._call("sendMessage", {"chat_id": chat_id, **payload})
        message_id = result.get("message_id") if isinstance(result, dict) else None
        if not isinstance(message_id, int):
            raise TelegramError("sendMessage", 0)
        return message_id

    def send_document(
        self, chat_id: int | str, filename: str, content: bytes, caption: str = ""
    ) -> int:
        """Send a file (multipart upload). Returns message_id. Caption is cut to Telegram's 1024."""
        body: dict[str, Any] = {"chat_id": str(chat_id)}
        if caption:
            body["caption"] = caption[:1024]
        result = self._call(
            "sendDocument", body, {"document": (filename, content, "text/markdown")}
        )
        message_id = result.get("message_id") if isinstance(result, dict) else None
        if not isinstance(message_id, int):
            raise TelegramError("sendDocument", 0)
        return message_id

    def answer_callback(self, callback_query_id: str, text: str) -> None:
        self._call("answerCallbackQuery", {"callback_query_id": callback_query_id, "text": text})

    def edit_message(self, chat_id: int, message_id: int, text: str) -> None:
        self._call(
            "editMessageText",
            {
                "chat_id": chat_id,
                "message_id": message_id,
                "text": text,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            },
        )

    def remove_buttons(self, chat_id: int, message_id: int) -> None:
        """Drop the inline keyboard but keep the message text."""
        self._call(
            "editMessageReplyMarkup",
            {
                "chat_id": chat_id,
                "message_id": message_id,
                "reply_markup": {"inline_keyboard": []},
            },
        )

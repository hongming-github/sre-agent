"""Thin GitHub REST client: auth, pagination, errors. No business logic.

Callers (collector, ci, later the callback) decide what the data means; this
module only moves JSON and text. An `httpx.Client` can be injected so tests run
over `httpx.MockTransport`.
"""

import time
from collections.abc import Callable
from typing import Any
from urllib.parse import urljoin

import httpx

from sre_agent.config import GitHub


class GitHubError(Exception):
    """A failed GitHub call.

    Carries only the status and path. The message deliberately omits the token
    and the response body: error text ends up in logs and Telegram messages,
    and a body can echo request data.
    """

    def __init__(self, status: int, path: str) -> None:
        super().__init__(f"GitHub API request failed: status={status} path={path}")
        self.status = status  # 0 means no response (timeout, connection error)
        self.path = path


class GitHubClient:
    def __init__(
        self,
        token: str,
        settings: GitHub | None = None,
        *,
        http: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.time,  # epoch seconds, for x-ratelimit-reset
    ) -> None:
        self._sleep = sleep
        self._clock = clock
        self._settings = settings or GitHub()
        self._token = token
        self._base = self._settings.api_url.rstrip("/")
        # Headers are sent per request, not set on the client, so a redirect to
        # another host (job logs) can never carry the token along.
        self._http = http or httpx.Client(timeout=self._settings.timeout_seconds)

    def _headers(self, *, auth: bool = True) -> dict[str, str]:
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": self._settings.api_version,
        }
        if auth:
            headers["Authorization"] = f"Bearer {self._token}"
        return headers

    def _rate_limit_wait(self, resp: httpx.Response) -> float | None:
        """Seconds to wait if `resp` is a rate-limit response, else None.

        A plain 403 (permissions) has neither header and is not a rate limit.
        """
        if resp.status_code not in (403, 429):
            return None
        retry_after = resp.headers.get("retry-after")
        if retry_after is not None:
            try:
                return max(0.0, float(retry_after))
            except ValueError:
                return None
        if resp.headers.get("x-ratelimit-remaining") == "0":
            try:
                return max(0.0, float(resp.headers["x-ratelimit-reset"]) - self._clock())
            except (KeyError, ValueError):
                return None
        return None

    def _request(
        self, url: str, path: str, params: dict[str, Any] | None = None, *, auth: bool = True
    ) -> httpx.Response:
        retries = 0
        while True:
            resp = self._request_once(url, path, params, auth=auth)
            wait = self._rate_limit_wait(resp)
            if (
                wait is None
                or retries >= self._settings.rate_limit_retries
                or wait > self._settings.rate_limit_max_wait_seconds
            ):
                return resp
            retries += 1
            self._sleep(wait)

    def _request_once(
        self, url: str, path: str, params: dict[str, Any] | None = None, *, auth: bool = True
    ) -> httpx.Response:
        try:
            return self._http.get(
                url,
                params=params,
                headers=self._headers(auth=auth),
                timeout=self._settings.timeout_seconds,
                follow_redirects=False,
            )
        except httpx.HTTPError as exc:
            raise GitHubError(0, path) from exc

    def _send(self, method: str, path: str, body: dict[str, Any]) -> Any:
        try:
            resp = self._http.request(
                method,
                self._base + path,
                json=body,
                headers=self._headers(),
                timeout=self._settings.timeout_seconds,
                follow_redirects=False,
            )
        except httpx.HTTPError as exc:
            raise GitHubError(0, path) from exc
        if resp.status_code not in (200, 201):  # 201: created (comments)
            raise GitHubError(resp.status_code, path)
        try:
            return resp.json()
        except ValueError:
            # The write succeeded; an unreadable body must not look like a failure
            # (a merge that happened would be reported as failed).
            return {}

    def put_json(self, path: str, body: dict[str, Any]) -> Any:
        return self._send("PUT", path, body)

    def patch_json(self, path: str, body: dict[str, Any]) -> Any:
        return self._send("PATCH", path, body)

    def post_json(self, path: str, body: dict[str, Any]) -> Any:
        return self._send("POST", path, body)

    def get_json(self, path: str, params: dict[str, Any] | None = None) -> Any:
        resp = self._request(self._base + path, path, params)
        if resp.status_code != 200:
            raise GitHubError(resp.status_code, path)
        return resp.json()

    def get_paged(
        self, path: str, params: dict[str, Any] | None = None, *, items_key: str | None = None
    ) -> list[Any]:
        """All items across pages. `items_key` unwraps `{"total_count": n, key: [...]}` bodies."""
        items: list[Any] = []
        url: str | None = self._base + path
        query: dict[str, Any] | None = {"per_page": self._settings.per_page, **(params or {})}
        while url is not None:
            resp = self._request(url, path, query)
            if resp.status_code != 200:
                raise GitHubError(resp.status_code, path)
            body = resp.json()
            items.extend(body[items_key] if items_key else body)
            url = self._next_link(resp, path)
            query = None  # the next URL already carries its query string
        return items

    def _next_link(self, resp: httpx.Response, path: str) -> str | None:
        link = resp.links.get("next")
        if link is None:
            return None
        url = urljoin(self._base + "/", link["url"])
        # A Link header pointing off-host would receive our token.
        if not url.startswith(self._base + "/"):
            raise GitHubError(resp.status_code, path)
        return url

    def get_text(self, path: str) -> str:
        """GET a text resource, following one redirect (job logs) without the token."""
        resp = self._request(self._base + path, path)
        if resp.status_code in (301, 302, 303, 307, 308):
            location = resp.headers.get("Location")
            if not location:
                raise GitHubError(resp.status_code, path)
            resp = self._request(location, path, auth=False)
        if resp.status_code != 200:
            raise GitHubError(resp.status_code, path)
        return resp.text

"""GitHubClient tests over httpx.MockTransport; no network.

Behaviour comes from the REST docs, https://docs.github.com/en/rest :
- pagination via the Link header: https://docs.github.com/en/rest/using-the-rest-api/using-pagination-in-the-rest-api
- job logs: https://docs.github.com/en/rest/actions/workflow-jobs#download-job-logs-for-a-workflow-run
  (302 with a Location header to a short-lived download URL)
"""

import json

import httpx
import pytest

from sre_agent.config import GitHub
from sre_agent.github import GitHubClient, GitHubError

TOKEN = "ghp_not_a_real_token"


def make(transport: httpx.MockTransport) -> GitHubClient:
    return GitHubClient(TOKEN, GitHub(), http=httpx.Client(transport=transport))


def test_sends_auth_accept_and_version_headers() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"ok": True})

    assert make(httpx.MockTransport(handler)).get_json("/repos/o/r") == {"ok": True}
    h = seen[0].headers
    assert h["authorization"] == f"Bearer {TOKEN}"
    assert h["accept"] == "application/vnd.github+json"
    assert h["x-github-api-version"] == "2022-11-28"
    assert str(seen[0].url) == "https://api.github.com/repos/o/r"


def test_paged_follows_link_next_and_sets_per_page() -> None:
    urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        urls.append(str(request.url))
        if request.url.params.get("page") == "2":
            return httpx.Response(200, json=[{"n": 3}])
        link = '<https://api.github.com/repositories/1/pulls?per_page=100&page=2>; rel="next"'
        return httpx.Response(200, json=[{"n": 1}, {"n": 2}], headers={"Link": link})

    items = make(httpx.MockTransport(handler)).get_paged("/repos/o/r/pulls", {"state": "open"})
    assert [i["n"] for i in items] == [1, 2, 3]
    assert "per_page=100" in urls[0] and "state=open" in urls[0]
    assert len(urls) == 2


def test_paged_unwraps_items_key() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"total_count": 1, "workflow_runs": [{"id": 1}]})

    client = make(httpx.MockTransport(handler))
    assert client.get_paged("/repos/o/r/actions/runs", items_key="workflow_runs") == [{"id": 1}]


def test_paged_refuses_next_link_on_another_host() -> None:
    # The token must never be sent anywhere but the API host.
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        return httpx.Response(
            200, json=[], headers={"Link": '<https://evil.example/x>; rel="next"'}
        )

    with pytest.raises(GitHubError):
        make(httpx.MockTransport(handler)).get_paged("/repos/o/r/pulls")
    assert calls == ["api.github.com"]


def test_error_has_status_and_path_but_no_token_or_body() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"message": "SECRET-BODY-TEXT"})

    with pytest.raises(GitHubError) as exc:
        make(httpx.MockTransport(handler)).get_json("/repos/o/r/dependabot/alerts")
    assert exc.value.status == 403
    assert exc.value.path == "/repos/o/r/dependabot/alerts"
    text = str(exc.value)
    assert "403" in text and "/repos/o/r/dependabot/alerts" in text
    assert TOKEN not in text and "SECRET-BODY-TEXT" not in text


def test_transport_failure_becomes_github_error() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("boom")

    with pytest.raises(GitHubError) as exc:
        make(httpx.MockTransport(handler)).get_json("/x")
    assert exc.value.status == 0


def test_get_text_follows_redirect_without_sending_the_token() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.host == "api.github.com":
            return httpx.Response(302, headers={"Location": "https://blob.example/log.txt?sig=1"})
        return httpx.Response(200, text="line1\nline2\n")

    assert make(httpx.MockTransport(handler)).get_text("/repos/o/r/actions/jobs/1/logs") == (
        "line1\nline2\n"
    )
    assert "authorization" not in seen[1].headers


def test_get_text_without_redirect_returns_body() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="direct")

    assert make(httpx.MockTransport(handler)).get_text("/x") == "direct"


def test_get_text_error_status() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(410)

    with pytest.raises(GitHubError) as exc:
        make(httpx.MockTransport(handler)).get_text("/repos/o/r/actions/jobs/1/logs")
    assert exc.value.status == 410


# -- writes: PUT / PATCH / POST ------------------------------------------------


@pytest.mark.parametrize(
    ("verb", "status"), [("put", 200), ("patch", 200), ("post", 201), ("post", 200)]
)
def test_write_verbs_send_json_and_auth(verb: str, status: int) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(status, json={"sha": "abc"})

    client = make(httpx.MockTransport(handler))
    result = getattr(client, f"{verb}_json")("/repos/o/r/x", {"k": "v"})
    assert result == {"sha": "abc"}
    assert seen[0].method == verb.upper()
    assert json.loads(seen[0].content) == {"k": "v"}
    assert seen[0].headers["authorization"] == f"Bearer {TOKEN}"
    assert seen[0].headers["accept"] == "application/vnd.github+json"


@pytest.mark.parametrize("verb", ["put", "patch", "post"])
@pytest.mark.parametrize("status", [302, 404, 405, 409, 422, 500])
def test_write_verbs_raise_on_error_status_without_body_or_token(verb: str, status: int) -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(status, text=f"secret body {TOKEN}", headers={"Location": "http://x"})

    client = make(httpx.MockTransport(handler))
    with pytest.raises(GitHubError) as err:
        getattr(client, f"{verb}_json")("/repos/o/r/x", {})
    assert err.value.status == status
    assert err.value.path == "/repos/o/r/x"
    assert TOKEN not in str(err.value) and "secret body" not in str(err.value)


@pytest.mark.parametrize("verb", ["put", "patch", "post"])
def test_write_verbs_map_transport_error_to_status_zero(verb: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("boom", request=request)

    client = make(httpx.MockTransport(handler))
    with pytest.raises(GitHubError) as err:
        getattr(client, f"{verb}_json")("/repos/o/r/x", {})
    assert err.value.status == 0


# ------------------------------------------------------------- rate limits


class Sleeper:
    def __init__(self) -> None:
        self.waits: list[float] = []

    def __call__(self, seconds: float) -> None:
        self.waits.append(seconds)


def limited(
    responses: list[httpx.Response], *, now: float = 1000.0, settings: GitHub | None = None
) -> tuple[GitHubClient, Sleeper, list[httpx.Request]]:
    seen: list[httpx.Request] = []
    queue = list(responses)

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return queue.pop(0)

    sleeper = Sleeper()
    client = GitHubClient(
        TOKEN,
        settings or GitHub(),
        http=httpx.Client(transport=httpx.MockTransport(handler)),
        sleep=sleeper,
        clock=lambda: now,
    )
    return client, sleeper, seen


def test_retry_after_then_success() -> None:
    client, sleeper, seen = limited(
        [httpx.Response(429, headers={"retry-after": "7"}), httpx.Response(200, json={"ok": 1})]
    )
    assert client.get_json("/search/code") == {"ok": 1}
    assert sleeper.waits == [7.0]
    assert len(seen) == 2


def test_ratelimit_reset_then_success_on_403() -> None:
    headers = {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1030"}
    client, sleeper, _ = limited(
        [httpx.Response(403, headers=headers), httpx.Response(200, json={"ok": 1})], now=1000.0
    )
    assert client.get_json("/search/code") == {"ok": 1}
    assert sleeper.waits == [30.0]


def test_plain_403_is_not_retried() -> None:
    client, sleeper, seen = limited([httpx.Response(403)])
    with pytest.raises(GitHubError) as err:
        client.get_json("/repos/o/r")
    assert err.value.status == 403
    assert sleeper.waits == [] and len(seen) == 1


def test_403_with_remaining_quota_is_not_retried() -> None:
    headers = {"x-ratelimit-remaining": "5", "x-ratelimit-reset": "1030"}
    client, sleeper, _ = limited([httpx.Response(403, headers=headers)])
    with pytest.raises(GitHubError):
        client.get_json("/repos/o/r")
    assert sleeper.waits == []


def test_wait_longer_than_max_raises_without_sleeping() -> None:
    client, sleeper, seen = limited([httpx.Response(429, headers={"retry-after": "66"})])
    with pytest.raises(GitHubError) as err:
        client.get_json("/search/code")
    assert err.value.status == 429
    assert sleeper.waits == [] and len(seen) == 1


def test_retries_exhausted_raises() -> None:
    limit = httpx.Response(429, headers={"retry-after": "1"})
    client, sleeper, seen = limited([limit, limit, limit, httpx.Response(200, json={})])
    with pytest.raises(GitHubError) as err:
        client.get_json("/search/code")
    assert err.value.status == 429
    assert sleeper.waits == [1.0, 1.0] and len(seen) == 3


def test_zero_retries_disables_waiting() -> None:
    client, sleeper, _ = limited(
        [httpx.Response(429, headers={"retry-after": "1"})],
        settings=GitHub(rate_limit_retries=0),
    )
    with pytest.raises(GitHubError):
        client.get_json("/search/code")
    assert sleeper.waits == []


def test_paged_and_text_gets_also_wait_out_a_rate_limit() -> None:
    client, sleeper, _ = limited(
        [httpx.Response(429, headers={"retry-after": "2"}), httpx.Response(200, json=[{"n": 1}])]
    )
    assert client.get_paged("/repos/o/r/pulls") == [{"n": 1}]
    assert sleeper.waits == [2.0]

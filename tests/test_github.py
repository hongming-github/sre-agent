"""GitHubClient tests over httpx.MockTransport; no network.

Behaviour comes from the REST docs, https://docs.github.com/en/rest :
- pagination via the Link header: https://docs.github.com/en/rest/using-the-rest-api/using-pagination-in-the-rest-api
- job logs: https://docs.github.com/en/rest/actions/workflow-jobs#download-job-logs-for-a-workflow-run
  (302 with a Location header to a short-lived download URL)
"""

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

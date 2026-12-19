import pytest

from sre_agent.github import GitHubError
from sre_agent.retry import make_retry


def test_returns_first_success_without_sleeping() -> None:
    sleeps: list[float] = []
    retry = make_retry(3, 2.0, sleeps.append)
    assert retry(lambda: 5) == 5
    assert sleeps == []


def test_retries_with_doubling_backoff_then_succeeds() -> None:
    sleeps: list[float] = []
    calls = {"n": 0}

    def flaky() -> str:
        calls["n"] += 1
        if calls["n"] < 3:
            raise GitHubError(502, "/x")
        return "ok"

    assert make_retry(3, 2.0, sleeps.append)(flaky) == "ok"
    assert sleeps == [2.0, 4.0]


def test_gives_up_after_attempts_and_raises_last_error() -> None:
    sleeps: list[float] = []

    def always() -> None:
        raise GitHubError(500, "/x")

    with pytest.raises(GitHubError):
        make_retry(3, 1.0, sleeps.append)(always)
    assert sleeps == [1.0, 2.0]  # no sleep after the final attempt


@pytest.mark.parametrize("status", [401, 404, 422])
def test_client_errors_are_not_retried(status: int) -> None:
    sleeps: list[float] = []
    calls = {"n": 0}

    def bad() -> None:
        calls["n"] += 1
        raise GitHubError(status, "/x")

    with pytest.raises(GitHubError):
        make_retry(3, 1.0, sleeps.append)(bad)
    assert calls["n"] == 1 and sleeps == []


@pytest.mark.parametrize("status", [0, 403, 429, 503])
def test_transient_statuses_are_retried(status: int) -> None:
    calls = {"n": 0}

    def bad() -> None:
        calls["n"] += 1
        raise GitHubError(status, "/x")

    with pytest.raises(GitHubError):
        make_retry(2, 1.0, lambda _: None)(bad)
    assert calls["n"] == 2

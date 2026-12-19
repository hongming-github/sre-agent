"""Retry with exponential backoff for GitHub calls (PRD failure modes)."""

from collections.abc import Callable
from typing import Protocol, TypeVar

from sre_agent.github import GitHubError

T = TypeVar("T")

# 0: no response (timeout, connection). 403/429: rate limit. 5xx: GitHub trouble.
# Other 4xx (bad token, not found, validation) will not change on a second try.
_TRANSIENT_CLIENT_STATUSES = frozenset({403, 429})


class Retry(Protocol):
    def __call__(self, op: Callable[[], T], /) -> T: ...


def _retryable(error: GitHubError) -> bool:
    return error.status == 0 or error.status >= 500 or error.status in _TRANSIENT_CLIENT_STATUSES


def make_retry(attempts: int, base_seconds: float, sleep: Callable[[float], None]) -> Retry:
    """`attempts` includes the first try; the wait doubles after each failure."""

    def retry(op: Callable[[], T]) -> T:
        delay = base_seconds
        for attempt in range(1, attempts + 1):
            try:
                return op()
            except GitHubError as exc:
                if attempt == attempts or not _retryable(exc):
                    raise
                sleep(delay)
                delay *= 2
        raise AssertionError("unreachable: attempts >= 1")  # pragma: no cover

    return retry

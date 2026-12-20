"""Guard tests. Update shape follows the Telegram Bot API `Update` / `CallbackQuery`:
https://core.telegram.org/bots/api#callbackquery (message is the bot's own message the
button sits on; from is the user who pressed it)."""

from typing import Any

import pytest

from sre_agent.callback import encode_callback
from sre_agent.config import Config, RepoRef
from sre_agent.guard import Allowed, Callback, Denied, PRSnapshot, check_pr, check_update
from sre_agent.models import CiState, CiStatus

SECRET = "s3cret-token-value"
CHAT = 424242
SHA = "0123456789abcdef0123456789abcdef01234567"
OTHER_SHA = "fedcba9876543210fedcba9876543210fedcba98"

CONFIG = Config.model_validate(
    {
        "repos": [{"owner": "o", "name": "a"}, {"owner": "o", "name": "b"}],
        "llm": {
            "prices": {
                "claude-haiku-5-5": {"input_per_mtok_usd": 0.1, "output_per_mtok_usd": 0.5},
                "gpt-6.2-sol": {"input_per_mtok_usd": 2.0, "output_per_mtok_usd": 10.0},
            }
        },
    }
)


def make_update(
    data: str | None = None,
    chat_id: int = CHAT,
    user_id: int = CHAT,
    action: str = "a",
    repo_index: int = 1,
    pr_number: int = 7,
) -> dict[str, Any]:
    return {
        "update_id": 1001,
        "callback_query": {
            "id": "cbq-1",
            "from": {"id": user_id, "is_bot": False, "first_name": "Owner"},
            "message": {
                "message_id": 77,
                "date": 1766102400,
                "chat": {"id": chat_id, "type": "private", "first_name": "Owner"},
                "text": "PR #7",
            },
            "chat_instance": "ci-1",
            "data": data if data is not None else f"{action}:{repo_index}:{pr_number}:{SHA}",
        },
    }


def callback(action: str = "a") -> Callback:
    result = check_update(make_update(action=action), SECRET, SECRET, CHAT, CONFIG)
    assert isinstance(result, Callback)
    return result


def snapshot(**changes: Any) -> PRSnapshot:
    base: dict[str, Any] = {
        "repo": "o/b",
        "number": 7,
        "state": "open",
        "merged": False,
        "author_login": "dependabot[bot]",
        "head_sha": SHA,
    }
    return PRSnapshot.model_validate(base | changes)


def ci(state: CiState = "green", sha: str = SHA) -> CiStatus:
    return CiStatus(head_sha=sha, state=state)


# -- check_update -------------------------------------------------------------


def test_valid_update_becomes_callback() -> None:
    result = check_update(make_update(), SECRET, SECRET, CHAT, CONFIG)
    assert result == Callback(
        action="a",
        repo=RepoRef(owner="o", name="b"),
        pr_number=7,
        sha=SHA,
        telegram_user_id=CHAT,
        callback_query_id="cbq-1",
        message_id=77,
    )


def test_reject_action_parsed() -> None:
    assert callback("r").action == "r"


@pytest.mark.parametrize("header", [None, "", "wrong", SECRET + "x"])
def test_bad_secret(header: str | None) -> None:
    result = check_update(make_update(), header, SECRET, CHAT, CONFIG)
    assert isinstance(result, Denied)
    assert result.reason == "bad_secret"
    assert SECRET not in result.detail


def test_empty_configured_secret_denies_everything() -> None:
    result = check_update(make_update(), "", "", CHAT, CONFIG)
    assert isinstance(result, Denied) and result.reason == "bad_secret"


def test_secret_checked_before_anything_else() -> None:
    result = check_update({"garbage": 1}, "wrong", SECRET, CHAT, CONFIG)
    assert isinstance(result, Denied) and result.reason == "bad_secret"


def test_non_ascii_header_is_denied_not_raised() -> None:
    result = check_update(make_update(), "sécret", SECRET, CHAT, CONFIG)
    assert isinstance(result, Denied) and result.reason == "bad_secret"


@pytest.mark.parametrize(
    "update",
    [
        {},
        {"update_id": 1, "message": {"text": "hi"}},
        {"callback_query": "nope"},
        {"callback_query": {"id": "x", "data": "a"}},  # no from / message
    ],
)
def test_not_a_callback(update: dict[str, Any]) -> None:
    result = check_update(update, SECRET, SECRET, CHAT, CONFIG)
    assert isinstance(result, Denied) and result.reason == "not_a_callback"


def test_missing_data_is_not_a_callback() -> None:
    update = make_update()
    del update["callback_query"]["data"]
    result = check_update(update, SECRET, SECRET, CHAT, CONFIG)
    assert isinstance(result, Denied) and result.reason == "not_a_callback"


def test_wrong_chat() -> None:
    result = check_update(make_update(chat_id=999), SECRET, SECRET, CHAT, CONFIG)
    assert isinstance(result, Denied) and result.reason == "wrong_chat"


def test_wrong_user_in_right_chat() -> None:
    result = check_update(make_update(user_id=999), SECRET, SECRET, CHAT, CONFIG)
    assert isinstance(result, Denied) and result.reason == "wrong_chat"


def test_malformed_callback_data() -> None:
    result = check_update(make_update(data="nonsense"), SECRET, SECRET, CHAT, CONFIG)
    assert isinstance(result, Denied) and result.reason == "malformed_callback"


def test_repo_index_out_of_range() -> None:
    update = make_update(data=encode_callback("a", 2, 7, SHA))
    result = check_update(update, SECRET, SECRET, CHAT, CONFIG)
    assert isinstance(result, Denied) and result.reason == "repo_not_allowlisted"


# -- check_pr -----------------------------------------------------------------


def test_approve_happy_path() -> None:
    cb = callback("a")
    assert check_pr(cb, snapshot(), ci()) == Allowed(callback=cb)


def test_reject_happy_path() -> None:
    cb = callback("r")
    assert check_pr(cb, snapshot(), ci()) == Allowed(callback=cb)


@pytest.mark.parametrize("changes", [{"repo": "o/a"}, {"number": 8}])
def test_pr_mismatch(changes: dict[str, Any]) -> None:
    result = check_pr(callback(), snapshot(**changes), ci())
    assert isinstance(result, Denied) and result.reason == "pr_mismatch"


@pytest.mark.parametrize(
    "changes",
    [{"merged": True, "state": "closed"}, {"state": "closed"}, {"merged": True}],
)
def test_pr_not_open(changes: dict[str, Any]) -> None:
    result = check_pr(callback(), snapshot(**changes), ci())
    assert isinstance(result, Denied) and result.reason == "pr_not_open"


def test_author_not_dependabot() -> None:
    result = check_pr(callback(), snapshot(author_login="mallory"), ci())
    assert isinstance(result, Denied) and result.reason == "author_not_dependabot"


def test_sha_mismatch_when_new_commit_pushed() -> None:
    result = check_pr(callback(), snapshot(head_sha=OTHER_SHA), ci(sha=OTHER_SHA))
    assert isinstance(result, Denied) and result.reason == "sha_mismatch"


@pytest.mark.parametrize("state", ["red", "pending", "missing_smoke"])
def test_approve_needs_green(state: CiState) -> None:
    result = check_pr(callback("a"), snapshot(), ci(state=state))
    assert isinstance(result, Denied) and result.reason == "checks_not_green"


def test_approve_needs_ci_for_same_sha() -> None:
    result = check_pr(callback("a"), snapshot(), ci(sha=OTHER_SHA))
    assert isinstance(result, Denied) and result.reason == "checks_not_green"


@pytest.mark.parametrize("state", ["red", "pending", "missing_smoke"])
def test_reject_allowed_whatever_ci(state: CiState) -> None:
    cb = callback("r")
    assert check_pr(cb, snapshot(), ci(state=state, sha=OTHER_SHA)) == Allowed(callback=cb)


def test_reject_still_refused_on_other_rules() -> None:
    result = check_pr(callback("r"), snapshot(author_login="mallory"), ci())
    assert isinstance(result, Denied) and result.reason == "author_not_dependabot"


# -- mergeability -------------------------------------------------------------------


def test_approve_denied_when_pr_has_conflicts() -> None:
    result = check_pr(callback("a"), snapshot(mergeable=False), ci())
    assert isinstance(result, Denied) and result.reason == "not_mergeable"


@pytest.mark.parametrize("mergeable", [True, None])
def test_approve_allowed_when_mergeable_or_not_computed_yet(mergeable: bool | None) -> None:
    cb = callback("a")
    assert check_pr(cb, snapshot(mergeable=mergeable), ci()) == Allowed(callback=cb)


def test_reject_allowed_on_conflicting_pr() -> None:
    cb = callback("r")
    assert check_pr(cb, snapshot(mergeable=False), ci()) == Allowed(callback=cb)


def test_not_mergeable_comes_after_sha_mismatch_and_before_checks_not_green() -> None:
    stale = check_pr(
        callback("a"), snapshot(mergeable=False, head_sha=OTHER_SHA), ci(sha=OTHER_SHA)
    )
    assert isinstance(stale, Denied) and stale.reason == "sha_mismatch"
    red = check_pr(callback("a"), snapshot(mergeable=False), ci(state="red"))
    assert isinstance(red, Denied) and red.reason == "not_mergeable"

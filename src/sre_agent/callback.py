"""callback_data format shared by the Telegram formatter and the guard.

"<action>:<repo_index>:<pr_number>:<sha>". Telegram caps callback_data at 64
bytes, so the repo is an index into config.repos and the sha is the only
free-form part (40 hex chars).
"""

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict

Action = Literal["a", "r"]  # approve, reject

_MAX_BYTES = 64  # Telegram: callback_data is 1-64 bytes
_SHA = re.compile(r"[0-9a-f]{40}")
# ASCII only (str.isdigit accepts other scripts); no leading zero, so one number has one spelling.
_NUMBER = re.compile(r"(?:0|[1-9][0-9]*)")


class CallbackData(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    action: Action
    repo_index: int
    pr_number: int
    sha: str


def encode_callback(action: Action, repo_index: int, pr_number: int, sha: str) -> str:
    data = f"{action}:{repo_index}:{pr_number}:{sha}"
    assert len(data.encode("utf-8")) < _MAX_BYTES, f"callback_data too long: {len(data)}"
    return data


def decode_callback(data: str) -> CallbackData | None:
    if len(data.encode("utf-8")) > _MAX_BYTES:
        return None
    parts = data.split(":")
    if len(parts) != 4:
        return None
    action, repo_index, pr_number, sha = parts
    if action not in ("a", "r"):
        return None
    if not (_NUMBER.fullmatch(repo_index) and _NUMBER.fullmatch(pr_number)):
        return None
    if int(pr_number) == 0 or not _SHA.fullmatch(sha):  # PR numbers start at 1
        return None
    return CallbackData(
        action=action, repo_index=int(repo_index), pr_number=int(pr_number), sha=sha
    )

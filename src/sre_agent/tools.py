"""Read-only repo tools for the explainer (ADR 0005).

`RepoTools` is bound to one allowlisted repo and one commit when constructed.
The tool methods take no repo or ref argument, so nothing the model sends can
address another repo or another commit. Failures are returned as `ToolOutput`
with `is_error=True`, never raised: the loop feeds them back to the model.
"""

import base64
import binascii
import fnmatch
import re
from collections.abc import Callable, Mapping, Sequence
from typing import Any
from urllib.parse import quote

from pydantic import BaseModel, ConfigDict

from sre_agent.config import Config, RepoRef
from sre_agent.github import GitHubClient, GitHubError
from sre_agent.llm import ToolSpec

_SHA = re.compile(r"[0-9a-f]{40}")
_REGULAR_MODES = frozenset({"100644", "100755"})  # git file modes; 120000 is a symlink

# Qualifiers that could point the search at another repo or owner. `fork:` is
# stripped too so a query cannot ask for forks. A leading "-" is the negated form.
_SCOPE_QUALIFIER = re.compile(
    r"(?<!\w)-?(?:repo|org|user|owner|fork)\s*:\s*(?:\"[^\"]*\"|\S*)", re.IGNORECASE
)
# Boolean operators and parentheses could re-bind our appended `repo:` qualifier
# (`a OR b repo:x`), so the model's query is reduced to plain terms.
_BOOLEAN = re.compile(r"\b(?:OR|AND|NOT)\b|[()]")

TOOL_SPECS: tuple[ToolSpec, ...] = (
    ToolSpec(
        name="search_code",
        description=(
            "Search the code of the repository under analysis for a term. Returns matching "
            "file paths only; use read_file to see the code. Searches the default branch."
        ),
        input_schema={
            "type": "object",
            "properties": {"query": {"type": "string", "description": "Search terms."}},
            "required": ["query"],
            "additionalProperties": False,
        },
    ),
    ToolSpec(
        name="read_file",
        description=(
            "Read one file (or list one directory) of the repository under analysis, at the "
            "pull request's head commit. Lines are numbered so you can cite file:line."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Path relative to the repo root."}
            },
            "required": ["path"],
            "additionalProperties": False,
        },
    ),
)


class ToolOutput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    content: str
    is_error: bool


def _ok(content: str) -> ToolOutput:
    return ToolOutput(content=content, is_error=False)


def _error(content: str) -> ToolOutput:
    return ToolOutput(content=content, is_error=True)


def canonical_path(path: str) -> str:
    """One spelling per file: no empty or '.' segments, no trailing '/', root as '.'.

    GitHub (and httpx) resolve `.env/` and `.env/.` to `.env`, so the refused list has
    to see the same spelling as the request. '..' is rejected separately.
    """
    return "/".join(part for part in path.split("/") if part not in ("", ".")) or "."


def is_refused_path(path: str, globs: Sequence[str]) -> bool:
    """True if `path` matches a refused glob, by full path or by basename.

    fnmatch's `*` also matches `/`, so `*.pem` covers `certs/server.pem`. A glob
    starting with `**/` is also tried without it, so `**/*secret*` covers a
    top-level `secrets.yaml`. Case-insensitive: `KEY.PEM` is as sensitive as `key.pem`.
    """
    lowered = canonical_path(path).lower()
    candidates = (lowered, lowered.rsplit("/", 1)[-1])
    for glob in globs:
        glob = glob.lower()
        patterns = (glob, glob.removeprefix("**/"))
        if any(fnmatch.fnmatchcase(c, p) for c in candidates for p in patterns):
            return True
    return False


def _bad_path(path: str) -> str | None:
    if not path:
        return "path is empty"
    if path.startswith("/"):
        return "path must be relative to the repo root"
    if "\\" in path:
        return "backslashes are not allowed in paths"
    if any(ord(ch) < 0x20 for ch in path):
        return "control characters are not allowed in paths"
    if ".." in path.split("/"):
        return "'..' is not allowed in paths"
    return None


class RepoTools:
    def __init__(self, client: GitHubClient, config: Config, repo: RepoRef, head_sha: str) -> None:
        if repo not in config.repos:
            raise ValueError(f"repo {repo.owner}/{repo.name} is not in the allowlist")
        if not _SHA.fullmatch(head_sha):
            raise ValueError("head_sha must be 40 lowercase hex characters")
        self._client = client
        self._repo = repo
        self._sha = head_sha
        self._globs = config.explainer.refused_path_globs
        self._max_file_bytes = config.explainer.max_file_bytes
        self._max_results = config.explainer.max_search_results
        self._regular_files: frozenset[str] | None = None  # filled by the first file read

    def search_code(self, query: str) -> ToolOutput:
        # GitHub code search only indexes the default branch, not the PR's head
        # commit. Accepted in the plan: Dependabot PRs only touch manifests and
        # lockfiles, and read_file reads at the head SHA.
        terms = _BOOLEAN.sub(" ", _SCOPE_QUALIFIER.sub(" ", query))
        terms = " ".join(terms.split())
        if not terms:
            return _error("query is empty after removing repo/org/user qualifiers")
        q = f"{terms} repo:{self._repo.owner}/{self._repo.name}"
        try:
            body = self._client.get_json("/search/code", {"q": q, "per_page": 100})
        except GitHubError as exc:
            return _error(f"code search failed (GitHub status {exc.status})")
        paths: list[str] = []
        full_name = f"{self._repo.owner}/{self._repo.name}".lower()
        for item in body.get("items", []):
            # The repo: qualifier shares a string with the model's terms, so the scope is
            # checked on the response too. A hit without a repository is dropped.
            if str((item.get("repository") or {}).get("full_name", "")).lower() != full_name:
                continue
            path = item["path"]
            if path not in paths and not is_refused_path(path, self._globs):
                paths.append(path)
        if not paths:
            return _ok("no matches")
        return _ok("\n".join(paths[: self._max_results]))

    def read_file(self, path: str) -> ToolOutput:
        problem = _bad_path(path)
        if problem:
            return _error(problem)
        path = canonical_path(path)
        if is_refused_path(path, self._globs):
            return _error(f"refused: {path} may hold secrets")
        api_path = f"/repos/{self._repo.owner}/{self._repo.name}/contents/{quote(path, safe='/')}"
        try:
            body = self._client.get_json(api_path, {"ref": self._sha})
        except GitHubError as exc:
            if exc.status == 404:
                return _error(f"not found: {path}")
            return _error(f"read failed (GitHub status {exc.status})")
        if isinstance(body, list):
            return self._listing(path, body)
        return self._file(path, body)

    def _listing(self, path: str, entries: list[dict[str, Any]]) -> ToolOutput:
        lines = [f"directory {path}:"]
        for entry in entries:
            if is_refused_path(entry["path"], self._globs):
                continue
            lines.append(entry["name"] + ("/" if entry["type"] == "dir" else ""))
        return _ok("\n".join(lines))

    def _load_regular_files(self) -> frozenset[str]:
        """Paths of the regular files at the pinned commit; one request per RepoTools.

        The contents API follows a symlink to a file in the repo and answers as if it were
        that file, so a harmless name could stand for a refused one. The git tree keeps the
        real mode. A path below a symlinked directory is not in the tree at all, and neither
        is one cut off by a truncated tree: both are refused.
        """
        if self._regular_files is None:
            tree = self._client.get_json(
                f"/repos/{self._repo.owner}/{self._repo.name}/git/trees/{self._sha}",
                {"recursive": "1"},
            )
            self._regular_files = frozenset(
                entry["path"] for entry in tree["tree"] if entry["mode"] in _REGULAR_MODES
            )
        return self._regular_files

    def _file(self, path: str, body: dict[str, Any]) -> ToolOutput:
        # The contents API returns encoding "none" and no content for files over
        # 1 MB, and a non-"file" type for submodules and for symlinks that leave the repo.
        if body.get("type") != "file" or body.get("encoding") != "base64":
            return _error(f"cannot read {path}: not a regular file or too large")
        try:
            regular = path in self._load_regular_files()
        except GitHubError as exc:
            return _error(f"read failed (GitHub status {exc.status})")
        if not regular:
            return _error(f"refused: {path} is not a regular file (symlink?)")
        try:
            data = base64.b64decode(body["content"])
            data.decode("utf-8")
        except (binascii.Error, UnicodeDecodeError):
            return _error(f"refused: {path} is binary")
        total = len(data)
        # errors="ignore" drops a character cut in half by the byte limit.
        text = data[: self._max_file_bytes].decode("utf-8", errors="ignore")
        numbered = "\n".join(f"{n}: {line}" for n, line in enumerate(text.splitlines(), 1))
        if not numbered:
            return _ok("(empty file)")
        if total > self._max_file_bytes:
            numbered += f"\n[truncated: showing the first {self._max_file_bytes} of {total} bytes]"
        return _ok(numbered)

    def dispatch(self, name: str, arguments: Mapping[str, Any]) -> ToolOutput:
        """Run a tool by name. Never raises: bad calls become error outputs."""
        method: Callable[[str], ToolOutput]
        if name == "search_code":
            key, method = "query", self.search_code
        elif name == "read_file":
            key, method = "path", self.read_file
        else:
            return _error(f"unknown tool {name!r}")
        if set(arguments) != {key}:
            return _error(f"{name} takes exactly one argument: {key}")
        value = arguments[key]
        if not isinstance(value, str):
            return _error(f"{key} must be a string")
        return method(value)

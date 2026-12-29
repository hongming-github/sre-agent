"""RepoTools tests over a faked GitHub API.

Response shapes (checked 2026-12-19):
- Code search: https://docs.github.com/en/rest/search/search#search-code (items[].path)
- Repository contents: https://docs.github.com/en/rest/repos/contents#get-repository-content
  (file: encoding "base64" + content with newlines; directory: a list of entries)
"""

import base64
import inspect
from pathlib import Path
from typing import Any

import httpx
import pytest

from github_fakes import fake_client, json_ok
from sre_agent.config import Config, RepoRef, load_config
from sre_agent.llm import ToolSpec
from sre_agent.tools import TOOL_SPECS, RepoTools, ToolOutput, is_refused_path

CONFIG: Config = load_config(Path(__file__).resolve().parent.parent / "config.yaml")
REPO = RepoRef(owner="hongming-github", name="WhatToEat")
SHA = "0123456789abcdef0123456789abcdef01234567"
CONTENTS = f"/repos/{REPO.owner}/{REPO.name}/contents/"
TREE = f"/repos/{REPO.owner}/{REPO.name}/git/trees/{SHA}"
FULL_NAME = f"{REPO.owner}/{REPO.name}"


def b64(data: bytes) -> str:
    # GitHub wraps base64 content at 60 characters with newlines.
    raw = base64.b64encode(data).decode()
    return "\n".join(raw[i : i + 60] for i in range(0, len(raw), 60)) + "\n"


def file_body(data: bytes) -> dict[str, Any]:
    return {"type": "file", "size": len(data), "encoding": "base64", "content": b64(data)}


def tree_route(modes: dict[str, str]) -> Any:
    entries = [{"path": p, "mode": m, "type": "blob"} for p, m in modes.items()]
    return lambda _r: json_ok({"tree": entries, "truncated": False})


def tools_for(routes: dict[str, Any]) -> tuple[RepoTools, list[str]]:
    """Every file with a contents route is a regular file unless the test routes TREE itself."""
    files = {p.removeprefix(CONTENTS): "100644" for p in routes if p.startswith(CONTENTS)}
    client, seen = fake_client({TREE: tree_route(files), **routes})
    return RepoTools(client, CONFIG, REPO, SHA), seen


def search_route(paths: list[str], captured: list[httpx.Request] | None = None) -> Any:
    def route(request: httpx.Request) -> httpx.Response:
        if captured is not None:
            captured.append(request)
        items = [{"path": p, "repository": {"full_name": FULL_NAME}} for p in paths]
        return json_ok({"total_count": len(paths), "items": items})

    return route


# --- construction ---------------------------------------------------------


def test_cannot_construct_for_repo_outside_allowlist() -> None:
    client, _ = fake_client({})
    with pytest.raises(ValueError, match="allowlist"):
        RepoTools(client, CONFIG, RepoRef(owner="evil", name="x"), SHA)


@pytest.mark.parametrize("sha", ["", "main", "ABCDEF" * 6 + "abcd", "0123456789abcdef", "g" * 40])
def test_cannot_construct_with_bad_sha(sha: str) -> None:
    client, _ = fake_client({})
    with pytest.raises(ValueError, match="head_sha"):
        RepoTools(client, CONFIG, REPO, sha)


def test_tool_methods_take_no_repo_or_sha_argument() -> None:
    for name, arg in (("search_code", "query"), ("read_file", "path")):
        params = list(inspect.signature(getattr(RepoTools, name)).parameters)
        assert params[1:] == [arg]


def test_no_tool_input_can_address_another_repo() -> None:
    tools, seen = tools_for({})
    for name, args in (
        ("read_file", {"path": "a.txt", "repo": "evil/x"}),
        ("read_file", {"path": "a.txt", "ref": "main"}),
        ("search_code", {"query": "foo", "owner": "evil"}),
    ):
        assert tools.dispatch(name, args).is_error
    assert seen == []


def test_path_that_looks_like_another_repo_stays_inside_ours() -> None:
    tools, seen = tools_for(
        {CONTENTS + "repos/evil/x/contents/a": lambda _r: json_ok(file_body(b"x"))}
    )
    tools.read_file("repos/evil/x/contents/a")
    assert seen == [f"{CONTENTS}repos/evil/x/contents/a?ref={SHA}", f"{TREE}?recursive=1"]


# --- search_code ------------------------------------------------------------


def test_search_hit_returns_paths_and_scopes_query_to_repo() -> None:
    captured: list[httpx.Request] = []
    tools, _ = tools_for({"/search/code": search_route(["proxy.ts", "src/app/page.tsx"], captured)})
    out = tools.search_code("middleware")
    assert not out.is_error
    assert out.content.splitlines() == ["proxy.ts", "src/app/page.tsx"]
    assert captured[0].url.params["q"] == "middleware repo:hongming-github/WhatToEat"


def test_search_no_match_is_clear_not_error() -> None:
    tools, _ = tools_for({"/search/code": search_route([])})
    out = tools.search_code("zzz")
    assert not out.is_error
    assert "no matches" in out.content.lower()


def test_search_drops_refused_paths_and_caps_results() -> None:
    paths = [".env", "certs/a.pem", *[f"src/f{i}.ts" for i in range(30)]]
    tools, _ = tools_for({"/search/code": search_route(paths)})
    lines = tools.search_code("x").content.splitlines()
    assert lines == [f"src/f{i}.ts" for i in range(CONFIG.explainer.max_search_results)]


def test_search_drops_hits_from_other_repos_and_without_a_repo() -> None:
    items = [
        {"path": "evil.ts", "repository": {"full_name": "evil/x"}},
        {"path": "unknown.ts"},
        {"path": "ours.ts", "repository": {"full_name": FULL_NAME.upper()}},
    ]
    tools, _ = tools_for({"/search/code": lambda _r: json_ok({"items": items})})
    assert tools.search_code("x").content == "ours.ts"


def test_search_all_results_refused_reads_as_no_matches() -> None:
    tools, _ = tools_for({"/search/code": search_route([".env"])})
    out = tools.search_code("x")
    assert not out.is_error and "no matches" in out.content.lower()


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("foo repo:evil/x org:evil", "foo"),
        ("foo REPO:evil/x Org:evil USER:bob", "foo"),
        ("foo -repo:evil/x", "foo"),
        ("repo:evil/x foo user:me", "foo"),
        ("foo OR repo:evil/x", "foo"),
        ("middleware path:src", "middleware path:src"),
    ],
)
def test_search_strips_scope_qualifiers(query: str, expected: str) -> None:
    captured: list[httpx.Request] = []
    tools, _ = tools_for({"/search/code": search_route(["a.ts"], captured)})
    tools.search_code(query)
    assert captured[0].url.params["q"] == f"{expected} repo:hongming-github/WhatToEat"


def test_search_query_of_only_qualifiers_is_error_without_request() -> None:
    tools, seen = tools_for({"/search/code": search_route([])})
    assert tools.search_code("repo:evil/x").is_error
    assert seen == []


def test_search_github_error_gives_status_only() -> None:
    tools, _ = tools_for({"/search/code": lambda _r: httpx.Response(403, text="secret body")})
    out = tools.search_code("x")
    assert out.is_error
    assert "403" in out.content and "secret body" not in out.content


# --- read_file ----------------------------------------------------------------


def test_read_file_numbers_lines_and_pins_ref() -> None:
    tools, seen = tools_for(
        {CONTENTS + "src/app/page.tsx": lambda _r: json_ok(file_body(b"a\nb\n"))}
    )
    out = tools.read_file("src/app/page.tsx")
    assert out == ToolOutput(content="1: a\n2: b", is_error=False)
    assert seen == [f"{CONTENTS}src/app/page.tsx?ref={SHA}", f"{TREE}?recursive=1"]


@pytest.mark.parametrize(
    "path",
    ["", "/etc/passwd", "a\\b", "../x", "a/../../x", "a/..", "..", "a\x00b", "src/../.env"],
)
def test_read_file_rejects_bad_paths_before_any_request(path: str) -> None:
    tools, seen = tools_for({})
    assert tools.read_file(path).is_error
    assert seen == []


@pytest.mark.parametrize(
    "path",
    [
        ".env",
        "apps/web/.env.local",
        "certs/server.pem",
        "config/secrets.yaml",
        "secrets.yaml",
        "KEY.PEM",
        # Other spellings GitHub resolves to the same file.
        ".env/",
        ".env/.",
        "./.env",
        "apps//web/.env.local/",
        "certs/server.pem/.",
        "prod.env",
        "apps/web/.npmrc",
        ".envrc",
        ".netrc",
        "aws/credentials",
        "credentials.json",
        "gcp/my-service-account-1.json",
        "cert.p12",
    ],
)
def test_read_file_refuses_secret_paths_before_any_request(path: str) -> None:
    tools, seen = tools_for({})
    out = tools.read_file(path)
    assert out.is_error and "refused" in out.content
    assert seen == []


def test_is_refused_path_allows_normal_files() -> None:
    globs = CONFIG.explainer.refused_path_globs
    assert not is_refused_path("src/app/page.tsx", globs)
    assert not is_refused_path("package.json", globs)
    assert not is_refused_path("src/env.ts", globs)
    assert not is_refused_path("src/credentials.ts", globs)
    assert is_refused_path("deploy/id_rsa.pub", globs)


def test_read_file_truncates_oversized_file_and_says_so() -> None:
    limit = CONFIG.explainer.max_file_bytes
    line = b"x" * 49 + b"\n"
    data = line * (limit // len(line) + 50)
    tools, _ = tools_for({CONTENTS + "big.txt": lambda _r: json_ok(file_body(data))})
    out = tools.read_file("big.txt")
    assert not out.is_error
    assert f"[truncated: showing the first {limit} of {len(data)} bytes]" in out.content
    last_numbered = [ln for ln in out.content.splitlines() if ln[:1].isdigit()][-1]
    assert int(last_numbered.split(":")[0]) <= limit // len(line) + 1


def test_read_file_truncation_never_splits_a_character() -> None:
    limit = CONFIG.explainer.max_file_bytes
    data = ("é" * limit).encode()  # 2 bytes each, so an odd limit would cut mid-character
    tools, _ = tools_for({CONTENTS + "u.txt": lambda _r: json_ok(file_body(data))})
    out = tools.read_file("u.txt")
    assert not out.is_error and "\ufffd" not in out.content and "truncated" in out.content


def test_read_file_directory_returns_listing_without_refused_entries() -> None:
    listing = [
        {"name": "page.tsx", "type": "file", "path": "src/app/page.tsx"},
        {"name": "api", "type": "dir", "path": "src/app/api"},
        {"name": ".env", "type": "file", "path": "src/app/.env"},
    ]
    tools, _ = tools_for({CONTENTS + "src/app": lambda _r: json_ok(listing)})
    out = tools.read_file("src/app")
    assert not out.is_error
    assert out.content.splitlines() == ["directory src/app:", "page.tsx", "api/"]


def test_read_file_404_is_tool_error() -> None:
    tools, _ = tools_for({CONTENTS + "nope.ts": lambda _r: httpx.Response(404, json={})})
    out = tools.read_file("nope.ts")
    assert out.is_error and "not found" in out.content


def test_read_file_other_github_error_has_status_only() -> None:
    tools, _ = tools_for({CONTENTS + "a.ts": lambda _r: httpx.Response(500, text="boom")})
    out = tools.read_file("a.ts")
    assert out.is_error and "500" in out.content and "boom" not in out.content


def test_read_file_binary_refused() -> None:
    tools, _ = tools_for({CONTENTS + "logo.png": lambda _r: json_ok(file_body(b"\x89PNG\xff\xfe"))})
    out = tools.read_file("logo.png")
    assert out.is_error and "binary" in out.content


def test_read_file_too_large_for_contents_api_is_error() -> None:
    body = {"type": "file", "size": 5_000_000, "encoding": "none", "content": ""}
    tools, _ = tools_for({CONTENTS + "huge.json": lambda _r: json_ok(body)})
    assert tools.read_file("huge.json").is_error


def test_read_file_symlink_is_error() -> None:
    tools, _ = tools_for(
        {CONTENTS + "l": lambda _r: json_ok({"type": "symlink", "target": "../x"})}
    )
    assert tools.read_file("l").is_error


@pytest.mark.parametrize(
    "modes",
    [
        {"notes.txt": "120000", ".env": "100644"},  # symlink: contents answers with the target
        {"other.txt": "100644"},  # below a symlinked directory, or cut from a truncated tree
    ],
)
def test_read_file_refuses_what_the_tree_does_not_list_as_a_regular_file(
    modes: dict[str, str],
) -> None:
    tools, _ = tools_for(
        {
            CONTENTS + "notes.txt": lambda _r: json_ok(file_body(b"TOKEN=abc")),
            TREE: tree_route(modes),
        }
    )
    out = tools.read_file("notes.txt")
    assert out.is_error and "refused" in out.content and "TOKEN" not in out.content


def test_read_file_tree_failure_is_error_without_content() -> None:
    tools, _ = tools_for(
        {
            CONTENTS + "a.ts": lambda _r: json_ok(file_body(b"code")),
            TREE: lambda _r: httpx.Response(500, text="boom"),
        }
    )
    out = tools.read_file("a.ts")
    assert out.is_error and "500" in out.content and "code" not in out.content


def test_tree_is_fetched_once_for_several_reads() -> None:
    tools, seen = tools_for(
        {CONTENTS + p: lambda _r: json_ok(file_body(b"x")) for p in ("a.ts", "b.ts")}
    )
    assert not tools.read_file("a.ts").is_error
    assert not tools.read_file("b.ts").is_error
    assert seen.count(f"{TREE}?recursive=1") == 1


@pytest.mark.parametrize("path", ["src/app/page.tsx", "./src/app/page.tsx", "src//app/page.tsx/"])
def test_read_file_requests_one_spelling(path: str) -> None:
    tools, seen = tools_for({CONTENTS + "src/app/page.tsx": lambda _r: json_ok(file_body(b"x"))})
    assert not tools.read_file(path).is_error
    assert seen[0] == f"{CONTENTS}src/app/page.tsx?ref={SHA}"


def test_read_file_path_is_url_encoded() -> None:
    captured: list[httpx.Request] = []

    def route(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return json_ok(file_body(b"x"))

    tools, _ = tools_for({CONTENTS + "a b/c#d?e.ts": route})
    assert not tools.read_file("a b/c#d?e.ts").is_error
    assert captured[0].url.query.decode() == f"ref={SHA}"


# --- specs and dispatch ----------------------------------------------------------


def test_tool_specs_are_neutral_objects_with_schemas() -> None:
    assert [s.name for s in TOOL_SPECS] == ["search_code", "read_file"]
    for spec in TOOL_SPECS:
        assert isinstance(spec, ToolSpec)
        assert spec.input_schema["type"] == "object"
        assert spec.input_schema["additionalProperties"] is False
        assert len(spec.input_schema["required"]) == 1
        assert "repo" not in spec.input_schema["properties"]


def test_dispatch_routes_valid_calls() -> None:
    tools, _ = tools_for({"/search/code": search_route(["a.ts"])})
    assert tools.dispatch("search_code", {"query": "x"}).content == "a.ts"


@pytest.mark.parametrize(
    ("name", "args"),
    [
        ("delete_repo", {}),
        ("read_file", {}),
        ("read_file", {"path": "a", "extra": 1}),
        ("read_file", {"path": 5}),
        ("search_code", {"query": None}),
        ("search_code", {"query": ["a"]}),
        ("search_code", {}),
    ],
)
def test_dispatch_bad_calls_are_error_outputs_not_exceptions(
    name: str, args: dict[str, Any]
) -> None:
    tools, seen = tools_for({})
    assert tools.dispatch(name, args).is_error
    assert seen == []

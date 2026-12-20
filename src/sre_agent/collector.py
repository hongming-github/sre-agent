"""Collect Dependabot security PRs and the alerts they fix.

For each allowlisted repo: list open PRs authored by dependabot[bot], list open
Dependabot alerts, and pair them.

Matching (a PR is a *security* PR only if it matches at least one alert):
1. Package and versions come from the PR title. Dependabot titles look like
   "Bump X from A to B", "Bump X from A to B in /dir" and
   "build(deps): bump X from A to B"; X may be scoped ("@next/env"). Group
   updates ("Bump the npm group ...") do not name one package and are skipped.
2. An alert matches when its package name equals X (case-insensitive,
   ecosystem-agnostic), and:
   - if the PR body mentions GHSA ids, the alert's GHSA id is one of them;
   - if the title has "in /dir", the alert's manifest lives under dir
     (a repo can have the same package at several paths);
   - if the alert's first patched version and the PR's target version both parse
     as semver, patched <= target (a PR that does not reach the patched version
     does not fix the alert). Unparseable versions are not filtered on.
3. A PR with no matching alert is not an error: it is returned in `skipped`
   and logged once, so the daily run can count it.
"""

import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, cast

from sre_agent.config import RepoRef
from sre_agent.github import GitHubClient
from sre_agent.models import Advisory, Relationship, Scope, SecurityPR, Severity

logger = logging.getLogger(__name__)

DEPENDABOT_LOGIN = "dependabot[bot]"

# Optional conventional-commit prefix ("build(deps): ", "chore(deps-dev): ").
_TITLE_RE = re.compile(
    r"^(?:[a-z-]+(?:\([^)]*\))?!?:\s*)?bump\s+(?P<package>\S+)\s+from\s+(?P<from>\S+)"
    r"\s+to\s+(?P<to>\S+?)(?:\s+in\s+(?P<dir>\S+))?\s*$",
    re.IGNORECASE,
)
# Real ids use a restricted alphabet; matching any alphanumerics is simpler and still exact.
_GHSA_RE = re.compile(r"GHSA(?:-[0-9a-z]{4}){3}", re.IGNORECASE)
# Needs major.minor at least, so date-like or free-form identifiers do not parse.
_SEMVER_RE = re.compile(r"^v?(\d+)\.(\d+)(?:\.(\d+))?(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$")


@dataclass(frozen=True)
class ParsedTitle:
    package: str
    from_version: str
    to_version: str
    directory: str | None


@dataclass(frozen=True)
class SkippedPR:
    repo: str
    pr_number: int
    title: str
    reason: str  # "title_unparseable" | "no_matching_alert"


@dataclass(frozen=True)
class RepoCollection:
    repo: str
    open_dependabot_prs: int
    matched: tuple[SecurityPR, ...]
    skipped: tuple[SkippedPR, ...]


def parse_dependabot_title(title: str) -> ParsedTitle | None:
    m = _TITLE_RE.match(title.strip())
    if m is None:
        return None
    return ParsedTitle(m["package"], m["from"], m["to"], m["dir"])


def _parse_semver(version: str) -> tuple[tuple[int, int, int], tuple[str, ...] | None] | None:
    m = _SEMVER_RE.match(version.strip())
    if m is None:
        return None
    core = (int(m[1]), int(m[2]), int(m[3] or 0))
    return core, (tuple(m[4].split(".")) if m[4] else None)


def _prerelease_key(pre: tuple[str, ...] | None) -> tuple[Any, ...]:
    # Semver: a release outranks any prerelease of it; numeric identifiers rank
    # below alphanumeric ones and compare as numbers.
    if pre is None:
        return (1,)
    return (0, *((0, int(p), "") if p.isdigit() else (1, 0, p) for p in pre))


def semver_le(a: str, b: str) -> bool | None:
    """a <= b by semver precedence, or None if either side is not parseable."""
    pa, pb = _parse_semver(a), _parse_semver(b)
    if pa is None or pb is None:
        return None
    return (pa[0], _prerelease_key(pa[1])) <= (pb[0], _prerelease_key(pb[1]))


def _norm(name: str) -> str:
    return name.casefold()


def _scope(value: str | None) -> Scope | None:
    return cast(Scope, value) if value in ("runtime", "development") else None


def _relationship(value: str | None) -> Relationship | None:
    # GitHub also reports "unknown" and "inconclusive": no information, not a third state.
    return cast(Relationship, value) if value in ("direct", "transitive") else None


def _parse_dt(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def _alert_matches(alert: dict[str, Any], parsed: ParsedTitle) -> bool:
    if _norm(alert["dependency"]["package"]["name"]) != _norm(parsed.package):
        return False
    if parsed.directory and parsed.directory != "/":
        manifest = alert["dependency"].get("manifest_path") or ""
        if not manifest.startswith(parsed.directory.strip("/") + "/"):
            return False
    vuln = alert.get("security_vulnerability") or {}
    patched = (vuln.get("first_patched_version") or {}).get("identifier")
    return not (patched and semver_le(patched, parsed.to_version) is False)


def _advisories(alerts: list[dict[str, Any]]) -> tuple[Advisory, ...]:
    """One Advisory per GHSA id; duplicates (same advisory in several manifests) merge."""
    by_ghsa: dict[str, list[dict[str, Any]]] = {}
    for alert in alerts:
        by_ghsa.setdefault(alert["security_advisory"]["ghsa_id"], []).append(alert)
    result = []
    for ghsa, group in by_ghsa.items():
        adv = group[0]["security_advisory"]
        vuln = group[0].get("security_vulnerability") or {}
        cves = [adv["cve_id"]] if adv.get("cve_id") else []
        cves += [i["value"] for i in adv.get("identifiers", []) if i.get("type") == "CVE"]
        scopes = {_scope(a["dependency"].get("scope")) for a in group} - {None}
        rels = {_relationship(a["dependency"].get("relationship")) for a in group} - {None}
        result.append(
            Advisory(
                ghsa_id=ghsa,
                cve_ids=tuple(dict.fromkeys(cves)),
                severity=cast(Severity, adv["severity"]),  # validated by the model
                summary=adv.get("summary", ""),
                description=adv.get("description") or "",
                vulnerable_range=vuln.get("vulnerable_version_range", ""),
                patched_version=(vuln.get("first_patched_version") or {}).get("identifier"),
                published_at=_parse_dt(adv.get("published_at")),
                # Worst case wins when the same advisory hits several manifests.
                scope="runtime" if "runtime" in scopes else ("development" if scopes else None),
                relationship="direct" if "direct" in rels else ("transitive" if rels else None),
            )
        )
    return tuple(result)


def collect_repo(client: GitHubClient, repo: RepoRef) -> RepoCollection:
    slug = f"{repo.owner}/{repo.name}"
    pulls = client.get_paged(f"/repos/{slug}/pulls", {"state": "open"})
    dependabot_prs = [p for p in pulls if (p.get("user") or {}).get("login") == DEPENDABOT_LOGIN]
    alerts = client.get_paged(f"/repos/{slug}/dependabot/alerts", {"state": "open"})

    matched: list[SecurityPR] = []
    skipped: list[SkippedPR] = []

    def skip(pr: dict[str, Any], reason: str) -> None:
        skipped.append(SkippedPR(slug, pr["number"], pr["title"], reason))
        logger.info("skipped dependabot PR repo=%s pr=%d reason=%s", slug, pr["number"], reason)

    for pr in dependabot_prs:
        parsed = parse_dependabot_title(pr["title"])
        if parsed is None:
            skip(pr, "title_unparseable")
            continue
        ghsa_in_body = {m.upper() for m in _GHSA_RE.findall(pr.get("body") or "")}
        hits = [a for a in alerts if _alert_matches(a, parsed)]
        # GHSA ids in the body narrow the match only when they name one of these alerts:
        # bodies also carry upstream release notes that cite unrelated advisories.
        cited = [a for a in hits if a["security_advisory"]["ghsa_id"].upper() in ghsa_in_body]
        if cited:
            hits = cited
        if not hits:
            skip(pr, "no_matching_alert")
            continue
        matched.append(
            SecurityPR(
                repo=slug,
                pr_number=pr["number"],
                head_sha=pr["head"]["sha"],
                package=parsed.package,
                ecosystem=hits[0]["dependency"]["package"]["ecosystem"],
                from_version=parsed.from_version,
                to_version=parsed.to_version,
                pr_opened_at=datetime.fromisoformat(pr["created_at"]),
                advisories=_advisories(hits),
            )
        )
    return RepoCollection(slug, len(dependabot_prs), tuple(matched), tuple(skipped))


def collect(client: GitHubClient, repos: Sequence[RepoRef]) -> list[RepoCollection]:
    """Collect every repo in the given (config) order."""
    return [collect_repo(client, repo) for repo in repos]

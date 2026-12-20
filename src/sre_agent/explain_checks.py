"""Output checks for the explainer (plan task 13c).

The model's words are only trusted as far as they match what the system knows:
ids and versions must come from the collected facts (or from a file the model
actually read), and cited evidence must point into a file a tool returned.
Each check returns a short reason that is safe to log and show, or None.
"""

import re
from dataclasses import dataclass

from sre_agent.models import Evidence, Explanation, SecurityPR

_CVE = re.compile(r"CVE-\d{4}-\d{4,}", re.IGNORECASE)
_GHSA = re.compile(r"GHSA-[0-9a-z]{4}-[0-9a-z]{4}-[0-9a-z]{4}", re.IGNORECASE)
_VERSION = re.compile(r"\b\d+\.\d+\.\d+(?:-[0-9A-Za-z.]+)?\b")
_NUMBERED_LINE = re.compile(r"^(\d+): ", re.MULTILINE)
_UNSAFE = re.compile(r"[^\w./@+\-]")


@dataclass(frozen=True)
class ReadFile:
    text: str
    line_count: int


def read_file_from_output(content: str) -> ReadFile | None:
    """Interpret a successful read_file output; None if it is a directory listing."""
    if content.startswith("directory "):
        return None
    numbers = [int(n) for n in _NUMBERED_LINE.findall(content)]
    return ReadFile(text=content, line_count=max(numbers, default=0))


def normalise_dir(path: str) -> str:
    """One spelling for a directory path: no './' prefix, no trailing '/', root as '.'."""
    while path.startswith("./"):
        path = path[2:]
    path = path.rstrip("/")
    return path or "."


def drop_directory_citations(
    explanation: Explanation, dirs_listed: set[str]
) -> tuple[tuple[Evidence, ...], int]:
    """Evidence minus items that cite a directory the model listed; and how many were dropped."""
    kept = tuple(e for e in explanation.evidence if normalise_dir(e.path) not in dirs_listed)
    return kept, len(explanation.evidence) - len(kept)


def _safe(value: str, limit: int = 80) -> str:
    # Model-chosen text goes into a reason that reaches logs: keep it plain and short.
    return _UNSAFE.sub("?", value)[:limit]


def _fact_versions(pr: SecurityPR) -> set[str]:
    texts: list[str | None] = [pr.from_version, pr.to_version]
    for advisory in pr.advisories:
        # The description is shown to the model, so numbers quoted from it are not invented.
        texts += [advisory.vulnerable_range, advisory.patched_version, advisory.description]
    return {v for t in texts if t for v in _VERSION.findall(t)}


def check_explanation(
    explanation: Explanation, pr: SecurityPR, files_read: dict[str, ReadFile]
) -> str | None:
    texts = [explanation.summary, *(e.note for e in explanation.evidence)]
    joined = "\n".join(texts)

    known_ids = {i.casefold() for i in (*pr.ghsa_ids, *pr.cve_ids)}
    for advisory in pr.advisories:
        found_in_text = (*_CVE.findall(advisory.description), *_GHSA.findall(advisory.description))
        known_ids.update(i.casefold() for i in found_in_text)
    for found in (*_CVE.findall(joined), *_GHSA.findall(joined)):
        if found.casefold() not in known_ids:
            return f"invented_id {found}"

    allowed = _fact_versions(pr)
    for file in files_read.values():
        allowed.update(_VERSION.findall(file.text))
    for version in _VERSION.findall(joined):
        if version not in allowed:
            return f"invented_version {_safe(version)}"

    for evidence in explanation.evidence:
        cited = files_read.get(evidence.path)
        if cited is None:
            return f"unread_file {_safe(evidence.path)}"
        if evidence.line > cited.line_count:
            return f"line_out_of_range {_safe(evidence.path)}:{evidence.line}"
    return None

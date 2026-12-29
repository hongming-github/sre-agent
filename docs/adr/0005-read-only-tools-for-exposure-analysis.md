# ADR 0005: Give the LLM read-only repo tools for exposure analysis; merge stays deterministic

Status: Accepted
Date: 2026-12-19
Supersedes: ADR 0003

## Context
ADR 0003 gave the model no tools, so it only saw Dependabot's fields (package, versions, runtime/dev scope, direct/transitive). That is not enough for the question that matters most: is this site actually exposed? Example: the Next.js middleware authorization bypass (CVE-2025-29927) is serious for WhatToEat, whose whole login gate lives in `proxy.ts`, and close to irrelevant for a site with no middleware, even though all three sites run the same Next.js version. What to look for in the code differs per advisory (middleware, `next/image`, Server Actions, ...), so a fixed grep cannot do it.

The real danger in this system is a state-changing action, not reading.

## Decision
The explainer becomes a bounded tool loop with two read-only tools:
- `search_code(query)`: search within the PR's repo.
- `read_file(path)`: read a file at the PR's head SHA.

Limits: both tools are scoped to the single repo of the PR being explained and to its head SHA, via the GitHub API with the existing PAT; paths matching `.env*`, `*.pem`, `*.key` and similar are refused; at most 8 tool calls and a token budget per PR (values in `config.yaml`). When a limit is hit, the model must answer with what it has and mark the verdict as incomplete.

Unchanged from ADR 0003: no state-changing tools; merge happens only in the callback after my tap and all deterministic checks; CVE/GHSA ids and versions in the output are fact-checked against collected data; on error the raw facts are sent.

Rejected:
- Keep no tools (ADR 0003): exposure verdict would be a guess from metadata.
- Deterministic pre-fetch (grep for imports of the package): tells you the package is used, not whether the vulnerable feature is.
- Clone the repo into the Actions runner and give a shell: far wider surface than two API calls.

## Consequences
- Exposure verdicts can cite the file and line that make the site exposed or not.
- Cost per PR rises to roughly 30k input and 1.5k output tokens, about US$0.004 on Claude Haiku 5.5 (corrected 2026-12-19; an earlier estimate used Haiku 4.5 prices); negligible at a few PRs a month.
- Injection in advisory text can steer which files the model reads; the result only reaches my own Telegram, so the impact is a misleading message. The refused-path list keeps secrets out even then.
- The explainer is harder to test: needs fake tool results and eval cases where the same advisory has different verdicts per repo.

## Update 2026-12-29: tool hardening
A security review found gaps between this decision and the code:
- The refused list compared the path as the model wrote it, but GitHub resolves `.env/` and `.env/.` to `.env`. Paths are now reduced to one spelling before the check and the request, and the list covers more credential files.
- The contents API follows symlinks. `read_file` now returns content only for paths the git tree at the head SHA lists as regular files (one extra request per PR).
- `search_code` also drops hits whose repository is not the bound one, instead of relying on the query alone.
- `not_exposed` needs at least one successful tool call; otherwise the run falls back with `no_lookup`.

# ADR 0003: The LLM has no tools; merge is gated by deterministic checks only

Status: Superseded by ADR 0005
Date: 2026-12-19

## Context
Inputs to the explanation (advisory text, PR body, release notes) are written by third parties and may carry prompt injection. The only dangerous action in the system is merging a change into a production branch.

## Decision
The LLM call is a pure function: delimited facts in, JSON explanation out, no tool access. The model cannot trigger, suggest into, or influence a merge. A merge happens only in the callback, after my tap, and only if every check passes: Telegram secret token, my chat id, repo in allowlist, PR open, author `dependabot[bot]`, head SHA equal to the SHA embedded in the button, required checks green. The explanation is post-checked so CVE/GHSA ids and versions match the input; on mismatch or model failure the raw facts are sent instead.

Rejected:
- Letting an agent loop call GitHub tools and decide: more "agentic", but turns an injection into a possible merge.

## Consequences
- Worst case from injection is a misleading explanation, which the fact check and the visible raw facts limit.
- Less impressive as "agent autonomy"; the design story is about where autonomy is deliberately withheld.
- Phase 1.5 auto-fix will need its own ADR, since it gives a model write access to code.

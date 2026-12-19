# ADR 0004: Keep notification state on the PR itself, no database

Status: Superseded by ADR 0006
Date: 2026-12-19

## Context
The daily job must not resend the same PR every day unless its head SHA or CI result changed. The callback must know which SHA I approved.

## Decision
After notifying, the job writes a hidden marker comment on the PR (`<!-- sre-agent: sha=<sha> ci=<state> -->`). Next run compares current state to the latest marker. The approved SHA travels in the Telegram button's `callback_data` (action, repo index, PR number, full SHA, under the 64-byte limit).

Rejected:
- Vercel KV / Upstash / SQLite: extra service and secret for a few bits of state.
- Actions cache or artifact: not guaranteed to persist, invisible to me.

## Consequences
- No storage infrastructure; state is visible on the PR and survives everything.
- The PAT needs PR write (already needed for merge).
- Deleting the marker comment causes one resend, which is acceptable.

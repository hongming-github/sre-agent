# ADR 0006: Store state and history in Supabase Postgres

Status: Accepted
Date: 2026-12-19
Supersedes: ADR 0004

## Context
ADR 0004 kept only "already notified" state, as a hidden PR comment. The owner wants the history for later analysis: time from advisory to deployed fix and where it stalls, how often the exposure verdict was right, cost and tool calls per PR, approve/reject decisions. PR comments cannot answer these. The owner already uses Supabase (Exam-Preparation: Auth + Postgres).

## Decision
Use a Supabase Postgres database, schema `sre`, as the source of truth for state and as an append-mostly event log. Initial tables: `security_prs`, `notifications`, `llm_runs`, `approvals`, `deployments`. Access through a dedicated Postgres role granted only on schema `sre`, connection string stored in GitHub Actions secrets and Vercel env; the service role key is not used. Schema changes go through versioned SQL migrations in the repo.

Failure rule: the callback writes the `approvals` row before merging; if that write fails, it does not merge and replies with the reason (no action without an audit record). If the daily job cannot reach the database, it sends "daily run failed" instead of notifying, to avoid duplicate spam.

Project placement (decided 2026-12-19): a dedicated free Supabase project `sre-agent` in the owner's free organization, region Southeast Asia (Singapore) `ap-southeast-1`. The sre-agent Vercel project pins its function region to `sin1` in `vercel.json` (Vercel's default for new projects is `iad1`), so the approval callback, the only path where the owner waits, sits next to the database. The daily job runs on GitHub-hosted runners in the US and pays cross-Pacific latency per query, which is acceptable for a batch job nobody waits on. The owner had one existing project (Exam-Preparation), so this uses the second free slot. Data API disabled (the agent connects to Postgres directly with the limited role), GitHub integration not connected. (Amended 2026-12-19: migrations are run by the owner with `scripts/setup_database.py`, not from CI, so no admin database credential is stored in GitHub for a public repo; schema changes are rare. CI only runs them against a throwaway Postgres.)

Rejected:
- Keep PR comments (ADR 0004): no history across PRs, no analysis.
- SQLite in the repo or an Actions artifact: Vercel callback cannot write to it reliably.
- A new provider (Neon, Turso): one more account when Supabase is already in use.

## Connection details (2026-12-19)
- Everything connects through the Supabase session pooler (port 5432, user `sre_agent.<project_ref>`): GitHub-hosted runners are IPv4-only and the free direct connection is IPv6. The transaction pooler (6543) is avoided because it does not support prepared statements.
- `extensions.pg_stat_statements` and `pg_stat_statements_info` are readable by every role (the extension grants them to PUBLIC); a role without `pg_read_all_stats` sees only its own query texts. Accepted as harmless; nothing else outside `sre` is readable by `sre_agent`.

## Consequences
- History is queryable with SQL; an analysis view or dashboard becomes possible later (not in Phase 1).
- One more dependency on the critical path of both the daily job and the callback; database downtime blocks merges by design.
- Free-tier projects pause after a period of inactivity; the daily job's writes keep it active. (Amended 2026-12-26: no longer true since the job moved to twice a week on 2026-12-20; Supabase sent a pause warning. `keepalive.yml` now runs a few reads every day. Supabase publishes no exact threshold and does not say whether pooler connections count, so another warning means this is not enough.)
- This uses the organization's second free project slot; a third Supabase project later would need a paid plan or pausing one.
- Tests need a real Postgres for the store adapter (local container in CI).

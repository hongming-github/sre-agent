-- 0001_init: schema `sre`, the five history tables, and the limited role
-- `sre_agent` (ADR 0006). Applied by `python -m sre_agent.migrate` as the
-- owner/admin connection, in one transaction. Plain text + CHECK constraints
-- instead of enum types so a new value is one small migration, not a type
-- rewrite.

create schema if not exists sre;

-- security_prs: one row per Dependabot security PR. Source of truth for state
-- ("already seen", open/merged/closed) and the anchor for every other table.
-- advisory_published_at -> pr_opened_at -> merged_at (with deployments) gives
-- time from advisory to deployed fix.
create table sre.security_prs (
    id                    bigint generated always as identity primary key,
    repo                  text        not null,  -- 'owner/name'
    pr_number             integer     not null,
    head_sha              text        not null,  -- latest seen head
    package               text        not null,
    ecosystem             text        not null,
    from_version          text,
    to_version            text,
    severity              text        not null
        check (severity in ('low', 'medium', 'high', 'critical')),
    ghsa_ids              text[]      not null default '{}',
    cve_ids               text[]      not null default '{}',
    scope                 text
        check (scope in ('runtime', 'development')),
    relationship          text
        check (relationship in ('direct', 'transitive')),
    advisory_published_at timestamptz,
    pr_opened_at          timestamptz not null,
    state                 text        not null default 'open'
        check (state in ('open', 'merged', 'closed')),
    first_seen_at         timestamptz not null default now(),
    updated_at            timestamptz not null default now(),
    merged_at             timestamptz,
    closed_at             timestamptz,
    unique (repo, pr_number)
);

-- notifications: every message the agent sends. The newest row per PR drives
-- dedupe (send again only if the SHA or CI state changed). Rows with a null
-- security_pr_id are the daily-failed and heartbeat messages.
create table sre.notifications (
    id                  bigint generated always as identity primary key,
    security_pr_id      bigint references sre.security_prs (id),
    kind                text        not null
        check (kind in ('approval_request', 'ci_failed', 'fallback',
                        'daily_failed', 'heartbeat')),
    head_sha            text,
    ci_state            text
        check (ci_state in ('green', 'red', 'pending', 'missing_smoke')),
    telegram_message_id bigint,
    sent_at             timestamptz not null default now()
);
create index notifications_last_per_pr
    on sre.notifications (security_pr_id, sent_at desc);

-- llm_runs: one row per explainer or eval run, for cost per PR, tool calls,
-- verdict accuracy and fallback rate. Eval runs have no PR.
create table sre.llm_runs (
    id                 bigint generated always as identity primary key,
    security_pr_id     bigint references sre.security_prs (id),
    eval_case          text,
    head_sha           text,
    purpose            text           not null
        check (purpose in ('explain', 'eval')),
    provider           text           not null,
    model              text           not null,
    tool_calls         integer        not null default 0 check (tool_calls >= 0),
    input_tokens       integer        not null default 0 check (input_tokens >= 0),
    output_tokens      integer        not null default 0 check (output_tokens >= 0),
    cache_read_tokens  integer        not null default 0 check (cache_read_tokens >= 0),
    cache_write_tokens integer        not null default 0 check (cache_write_tokens >= 0),
    cost_usd           numeric(10, 6) not null default 0 check (cost_usd >= 0),
    verdict            text,          -- exposure verdict as emitted by the model
    complete           boolean        not null,
    fallback           boolean        not null default false,
    fallback_reason    text,
    duration_ms        integer        check (duration_ms >= 0),
    created_at         timestamptz    not null default now(),
    check (purpose = 'eval' or security_pr_id is not null)
);
create index llm_runs_by_pr on sre.llm_runs (security_pr_id, created_at);

-- approvals: the audit record. Written BEFORE any merge (ADR 0006); the
-- callback then updates merge_result. One decision per PR head SHA, which is
-- what makes double Approve idempotent and Approve-after-Reject detectable.
create table sre.approvals (
    id               bigint generated always as identity primary key,
    security_pr_id   bigint      not null references sre.security_prs (id),
    head_sha         text        not null,
    decision         text        not null
        check (decision in ('approve', 'reject')),
    telegram_user_id bigint      not null,
    decided_at       timestamptz not null default now(),
    merge_result     text        not null default 'pending'
        check (merge_result in ('pending', 'merged', 'refused', 'failed')),
    refusal_reason   text,
    merge_sha        text,
    updated_at       timestamptz not null default now(),
    unique (security_pr_id, head_sha)
);
create index approvals_by_decided_at on sre.approvals (decided_at);

-- deployments: production deployment outcome of a merged PR, written by the
-- deploy report (task 16) and updated while still building.
create table sre.deployments (
    id                   bigint generated always as identity primary key,
    security_pr_id       bigint      not null references sre.security_prs (id),
    merge_sha            text        not null,
    vercel_deployment_id text,
    url                  text,
    state                text        not null
        check (state in ('building', 'success', 'failed')),
    created_at           timestamptz not null default now(),
    finished_at          timestamptz,
    unique (security_pr_id, merge_sha)
);

-- Limited role. NOLOGIN here: the owner runs `alter role sre_agent login
-- password '...'` by hand (task 9c), so no password ever lives in a file.
-- The DO block makes re-runs and pre-existing roles safe.
do $$
begin
    if not exists (select 1 from pg_roles where rolname = 'sre_agent') then
        create role sre_agent nologin;
    end if;
end
$$;

-- USAGE: needed to resolve objects inside the schema. Nothing is granted on
-- any other schema (public, auth, ...); the role gets no access there.
grant usage on schema sre to sre_agent;

-- SELECT/INSERT/UPDATE only: the agent reads state, appends events and
-- updates statuses. No DELETE or TRUNCATE, so a bug or leaked connection
-- string cannot erase history.
grant select, insert, update on
    sre.security_prs, sre.notifications, sre.llm_runs,
    sre.approvals, sre.deployments
    to sre_agent;

-- Sequences back the identity columns; explicit grant so inserts never fail
-- on sequence permissions.
grant usage, select on all sequences in schema sre to sre_agent;

-- Migration bookkeeping is the owner's business: the role must not read or
-- forge applied versions. (The runner creates the table before this file
-- runs, and default privileges below only affect tables created later.)
revoke all on sre.schema_migrations from sre_agent;

-- Future tables created by the migration owner in sre get the same grants,
-- so a later migration cannot silently leave the agent without access.
alter default privileges in schema sre
    grant select, insert, update on tables to sre_agent;
alter default privileges in schema sre
    grant usage, select on sequences to sre_agent;

-- Resolve unqualified names to sre for every connection of this role.
alter role sre_agent set search_path = sre;

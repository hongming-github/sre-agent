# HANDOFF

Last updated: 2026-12-19

## State
- PRD approved: docs/prd.md (all Open Questions assumptions confirmed by owner).
- Plan written: docs/plan.md, ADRs in docs/adr/.
- 2026-12-19: owner chose read-only tools for the LLM. ADR 0005 supersedes 0003; plan task 13 split into 13a/13b/13c, task 21 adds cross-repo and injection cases; PRD criterion 10 and agent section updated.
- 2026-12-19: owner chose Supabase for state and history (ADR 0006 supersedes 0004) and a provider-neutral LLM interface with a Claude vs OpenAI eval (ADR 0007). Plan adds tasks 9a/9b/9c (migrations, store, apply) and 13p (LLM interface); task 21 runs both models. Cost estimate corrected to about US$0.004 per PR (earlier figure used Haiku 4.5 prices).
- Supabase project `sre-agent` created by owner (ap-southeast-1).
- Task 1 local part done 2026-12-19: uv project, `config.yaml` + typed loader (`src/sre_agent/config.py`), 15 tests, CI workflow. ruff, mypy strict, pytest all pass locally. Review fixes: repos and refused globs are tuples (order immutable at runtime), stale ADR reference removed from config.yaml comment.
- Not done in task 1: nothing committed, GitHub repo not created, CI never run on GitHub. Waiting for owner approval to create the public repo and push.

## Next
- Owner approves: first commit, create public GitHub repo `hongming-github/sre-agent`, push, confirm CI green. That closes task 1.
- Then task 2 (owner creates credentials) and task 4 (enable Dependabot on the three site repos, needs owner approval).
- Idea for later (not in plan): enable Dependabot on sre-agent itself (uv + github-actions), and pin CI actions to commit SHAs.

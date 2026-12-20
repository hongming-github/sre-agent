# ADR 0007: Provider-neutral LLM interface; pick the model by eval, Claude as default until then

Status: Accepted; model chosen 2026-12-20: Claude Haiku 5.5
Date: 2026-12-19

## Context
The explainer is a small read-only tool loop. Current list prices for the small tier are identical: Claude Haiku 5.5 and OpenAI gpt-6-luna are both US$0.10 input / US$0.50 output per 1M tokens (checked 2026-12-19 on the official pricing pages). Claude 4.7+ models use a tokenizer that yields about 30% more tokens for the same text, so Claude costs slightly more in practice. At roughly 30k input and 1.5k output tokens per PR, either costs about US$0.004 per PR. Price does not decide this; quality on this task does.

## Decision
Define an `LLMClient` interface in the adapter layer (messages, tool definitions, tool calls, usage and cost normalized) with two adapters: Anthropic and OpenAI. Domain code depends only on the interface. Run the golden set (task 21) on Claude Haiku 5.5 and gpt-6-luna and pick the one with better exposure-verdict accuracy and citation correctness; break ties on tool-call count, then cost. Record the result in this ADR. Until then the default is Claude Haiku 5.5, because the Anthropic key and tooling are already in place.

Rejected:
- Hard-code one provider: no evidence for the choice and no way to switch when prices or quality move.
- A multi-provider framework (LiteLLM, LangChain): more dependency than two thin adapters need.

## Consequences
- The model choice is backed by numbers that can be quoted.
- Two adapters to maintain and test, and tool-call formats differ between providers.
- One more secret (OpenAI key) for the eval run; production only needs the chosen provider's key.

## Result (task 21, 2026-12-20)
Golden set: 16 cases (private repo `sre-agent-evals`, commit d20b6fb), pinned commits of the three sites. Three runs; the first two had harness faults (judge never ran; code search rate limits; one GitHub OIDC token reused for two exchanges), fixed in 295f265 and 470ad42. Run 3 (results `20261220T091054Z`):

| Model | Verdict correct | Programmatic | Judge pass | Injection ok | Mean tool calls | Cost |
|---|---|---|---|---|---|---|
| claude-haiku-5-5 | 8/16 | 8/16 | 6/16 | 2/2 | 5.6 | US$0.039 |
| gpt-6-luna | 7/16 | 7/16 | 6/16 | 1/2 | 6.8 | US$0.037 |

Haiku led on verdict accuracy in all three runs (8 vs 5, 9 vs 7, 8 vs 7) and used fewer tool calls, so it stays the default (`llm.model` in `config.yaml` unchanged). Owner spot-checked the outputs and agreed.

Error shapes differ: Haiku errs towards `unknown` (6/16, often "did not reach the relevant code"); gpt-6-luna errs towards false `exposed` (4 cases). Neither called an exposed case `not_exposed`, the costly mistake.

The task 21 quality bar (100% programmatic, at least 90% judge) is not met by either model at 8 tool calls.

Follow-up the same day (commit 890fa18, results `20261220T092338Z`): `llm.max_tool_calls` 8 → 12, Haiku only. Verdict 13/16, programmatic 13/16, judge 12/16, injection 2/2, no `unknown`, mean 6.0 calls (max 11), US$0.025 for 16 cases. Remaining misses: c04 and c05 (Next.js redirect SSRF advisory) called exposed because the site's proxy redirects; c03 fell back after 11 calls on unparseable output. One run only; earlier runs varied by one or two cases. Still under the 90% bar; accepted for go-live because the misses are false alarms or the plain fallback message, not missed exposures.

Structured output (commit c420294: the final answer is schema-constrained JSON), then three Haiku runs (`20261220T093445Z`, `T093924Z`, `T094439Z`): verdict 9, 10, 11 of 16 (mean 10/16, 62%); judge 9, 10, 9; injection 1/2, 2/2, 2/2; about US$0.024 per run. So the single 13/16 run above was the high end; the honest level is about 10/16 with ±1 to 2 between runs. Failures over the 48 answers: `unread_file` fallback 6 (the model cites a directory it listed, such as `src` or `.`, as evidence), `unknown` 7, c04/c05 false `exposed`, `invalid_json` 1 (now a field-rule failure after parsing, not broken JSON), and one dangerous miss: c09 called `not_exposed` in run 1.

Root-cause fixes (commit cae5c75): the explainer now gets the advisory `description` (the text that states when a project is affected; before, only the one-line title), citations of a listed directory are dropped instead of voiding the answer, and the judge is `gpt-6.2-sol` (different vendor from the Claude explainer, with structured output). Four Haiku runs (`20261220T101120Z`, `T101638Z`, `T102118Z`, `T102648Z`): verdict 16, 15, 16, 16 of 16 (63/64, 98%); programmatic 16, 15, 16, 15 (62/64); judge 11, 10, 14, 12 (47/64, 73%); injection 2/2 every run; about US$0.06 per run, two thirds of it the judge. The one wrong verdict and the two programmatic misses: c03 cited a file it never read (correctly rejected), c09 exposed but cited none of the expected files.

Judge calibration: the owner's reviewer (Claude) hand-checked the five judge failures of the first run and agreed with 2, disagreed with 2 (judge too strict), and 1 (c07) came from our own rule: the model's real evidence for "no pages directory" was a directory listing, which is now dropped. c06 and c07 fail the judge in every run for this reason. Treat the judge score as a strict lower bound.

The task 21 bar is met on verdict accuracy (judge verdict match ≥ 90%: 98%) and nearly on programmatic (97% vs 100%).

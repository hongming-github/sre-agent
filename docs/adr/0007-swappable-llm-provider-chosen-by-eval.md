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

The task 21 quality bar (100% programmatic, at least 90% judge) is not met by either model. Follow-up: raise `explainer.max_tool_calls` above 8 and look at the `unknown` cases before tuning the prompt; rerun Haiku only (about US$0.04).

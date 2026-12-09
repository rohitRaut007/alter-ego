# ADR 0012: Provider-neutral LLM layer

Status: Accepted · Date: 2026-12-09

## Context
CLAUDE.md requires every model call to go through `apps/api/mentor/llm` with the model id coming from the environment. The layer had the right shape (`LLMService` over an `LLMClient` adapter protocol) but only the fake adapter existed, and its configuration was Anthropic-specific (`ANTHROPIC_MODEL`, `ANTHROPIC_API_KEY`). The provider is still undecided (ADR 0006 is open, and the previous prototype used Groq), so moving between Groq, Gemini, Anthropic and OpenAI has to cost configuration, not code.

## Decision
- **One adapter per protocol family, not per vendor.** `providers/openai_compat.py` serves OpenAI, Groq and any other server that speaks the OpenAI chat-completions protocol; `providers/claude.py` serves Anthropic; `providers/gemini.py` serves Google. Provider differences inside a family are data in `registry.PROVIDERS` (base URL, token-limit spelling, whether streams report usage), never `if provider ==` branches.
- **Official vendor SDKs, inside the adapters only.** Retries, timeouts, streaming and typed errors come from the SDK. No vendor type, parameter or exception crosses the adapter boundary: adapters raise the layer's own errors (`LLMAuthError`, `LLMRateLimited`, `LLMUnavailable`, `LLMRefused`, `LLMOutputError`), so one failure means one thing whichever provider raised it. A test fails the build if any module outside `providers/` imports a vendor SDK.
- **Tiers, not model ids.** Each task declares `fast` or `strong` (`service.TASK_TIERS`). Configuration maps a tier to a model id. A task never names a model, and a provider switch never edits the task table. Using one model for both tiers is allowed.
- **Provider-neutral configuration**, validated at startup so a half-configured provider fails the process, not the first request:

  | Variable | Meaning |
  |---|---|
  | `LLM_PROVIDER` | `fake`, `openai`, `groq`, `anthropic`, `gemini`, `openai_compatible` |
  | `LLM_API_KEY` | the key for that provider (a `SecretStr`; never printed) |
  | `LLM_MODEL_FAST`, `LLM_MODEL_STRONG` | model ids for the two tiers |
  | `LLM_BASE_URL` | required for `openai_compatible`; otherwise an optional proxy |
  | `LLM_TIMEOUT_SECONDS`, `LLM_MAX_RETRIES` | passed to the SDK |
  | `LLM_REASONING_EFFORT` | optional `low`/`medium`/`high`, mapped per provider |
  | `LLM_OUTPUT_HEADROOM_TOKENS` | extra output room for models that count their reasoning against the limit |

  `ANTHROPIC_MODEL` and `ANTHROPIC_API_KEY` are removed; nothing read them.
- **Named providers have explicit base URLs**, so a stray vendor variable in the environment (`OPENAI_BASE_URL` and the like) cannot redirect traffic.
- **JSON is requested the portable way**: an instruction appended to the system prompt, the provider's JSON mode where one exists, and tolerant extraction (a code fence or a sentence of preamble is accepted). Schemas are not sent to providers, because strict-schema dialects differ; callers validate with pydantic and retry with the error, as protocol generation already does. No sampling parameters are sent (current models reject them), and there is no prefill.
- **No content in errors or logs.** Provider error bodies can echo input, so adapters keep the HTTP status and request id only and drop the SDK exception. The service logs the error class, tier and status, never a prompt or reply. A test plants a marker in every provider's error body and the API key in every request and asserts neither can surface.
- **Cache-friendly payloads.** The payload is serialised in the order the caller built it, never sorted, so stable parts placed first form a prefix a provider's cache can reuse. The Anthropic adapter marks the system prompt cacheable.
- **A client per configuration is cached**, so requests share a connection pool.

## Switching provider
Change `LLM_PROVIDER`, `LLM_API_KEY`, `LLM_MODEL_FAST` and `LLM_MODEL_STRONG` (plus `LLM_BASE_URL` for a generic server). To add a provider that speaks the OpenAI protocol, add one entry to `registry.PROVIDERS`. To add one with its own protocol, add an adapter module exposing `create(config, spec)`, one entry in `FAMILIES` and one in `PROVIDERS`, and run `tests/test_llm_providers.py`: a provider that passes that suite is a drop-in.

## What is and is not verified
- Verified offline: each adapter runs its **real SDK** against an in-process mock server returning that vendor's wire format, through one conformance suite (tiers, JSON parsing, refusals, truncation, error mapping, streaming, usage, no leaks). A wrong parameter name fails in the SDK.
- **Not verified against a live provider** (no keys were available). Before real users: one live call per provider used.
- Groq: base URL, `max_completion_tokens`, JSON mode and `reasoning_effort` are documented; whether it accepts `stream_options.include_usage` is not confirmed, so its streamed usage is estimated.
- xAI Grok: its Responses API is documented at `https://api.x.ai/v1`, but its Chat Completions compatibility was not confirmed, so there is no preset. It may work through `openai_compatible`.
- Gemini: `LLM_REASONING_EFFORT` is sent as a thinking level, which suits Gemini 3 models; the SDK's default API version is `v1`. Confirm with the chosen model.

## Consequences
- Three SDK dependencies (`anthropic`, `openai`, `google-genai`) ship in every deployment; only the selected provider's SDK is imported.
- Reasoning models spend output tokens thinking. Every adapter raises a clear error when an answer is cut off at the limit, and `LLM_OUTPUT_HEADROOM_TOKENS` is the remedy. Expect to set it for Anthropic's current models, which think by default.
- Tier assignments in `TASK_TIERS` are starting assumptions to tune against real output and cost.
- Token usage is what the provider reports when it reports it (streams included), else an estimate.

# D-2026-10-31-the-client-marks-prompt-cache-breakpoints-for-anthropic-models — the client marks prompt-cache breakpoints when the model is Anthropic's

**Status:** accepted · **Date:** 2026-10-31

## Context

[D-2026-09-04-a-gateway-is-the-only-provider](D-2026-09-04-a-gateway-is-the-only-provider.md) left
caching to the gateway: `langchain_openai` sends no `cache_control`, so the deleted middleware had
"never been reachable". [D-2026-10-24-the-live-lane-caches-through-a-local-gateway](D-2026-10-24-the-live-lane-caches-through-a-local-gateway.md)
answered it for the live lane with a LiteLLM proxy and named a deployment's own gateway as outside
its scope, to be revisited "when a deployment names its gateway".

The 2026-10-30 live run named it: OpenRouter, in front of Anthropic's Haiku 5.5. OpenRouter does not
inject breakpoints; Anthropic caches only where the request marks one. Result: 68.7M input tokens, 0
cache reads, about $0.24 a question, on a thread that resends a ~84k-token prefix on every model call.

## Options

1. **Leave it to the gateway** (status quo). Every deployment on a non-caching gateway pays full
   input price for a prefix that is byte-identical across calls.
2. **A caching proxy in front of OpenRouter** (the live lane's option 4, everywhere). One more
   process to run and secure per deployment, to add a field the request could carry itself.
3. **Mark the breakpoints in the client**, on the wire payload, for Anthropic models only. The
   client still dials one OpenAI-compatible URL and the gateway still decides whether to honour the
   marker; `cache_control` on a text content part is the spelling OpenRouter forwards to Anthropic.
4. **A native Anthropic chat class.** A second provider path, which D-2026-09-04 exists to forbid.

## Decision

Option 3. `agent/prompt_cache.py` adds `cache_control: {"type": "ephemeral"}` to at most three
messages of the chat-completions payload, in `llm_provider`'s `ChatOpenAI` subclass and nowhere
else: the system message (tools and system are the front of the prefix), the last human message
(stable for the whole tool loop of a turn) and the newest message with text (it moves, so each step
reads the previous step's whole prefix). Only the shape of `content` changes (string to one text
part), never a character the model reads. `CHEMCLAW_LLM_PROMPT_CACHE`: `auto` (default: mark when
the model id names Anthropic), `on`, `system` (system message only, for a gateway that rejects a
marker on a tool result) or `off`. A model that is not Anthropic's is sent nothing under `auto`.

This does not add a provider path or a second client, so D-2026-09-04's rule stands; what it
retires is that decision's consequence that `cache_control` is unreachable from production.

## Consequences

- `chemclaw_cache_read_tokens_total` and `chemclaw_cache_write_tokens_total` should both move on
  Anthropic models: the first call of a prefix writes it, later calls read it. The target is cost per
  question well below $0.10 on Haiku 5.5. **Not yet measured**: the OpenRouter account had no credits
  when this landed, so the payload shape is pinned by tests (`tests/test_prompt_cache.py`) but the
  gateway's acceptance of a marker on a *tool* message and the read count are for the next live run.
  `system` is the fallback if tool-message markers are rejected.
- A cache hit needs a byte-stable prefix, as in the live-lane decision: anything per-turn placed in
  the system message or the tool list turns every call back into a full write.
- The five-minute lifetime of an ephemeral entry means a thread idle for longer than that pays one
  write again; nothing here extends it.

Revisit when: the live run shows the gateway rejecting or ignoring a marker on a tool message (move
the default to `system`), or `langchain_openai` sends `cache_control` itself (delete the subclass).

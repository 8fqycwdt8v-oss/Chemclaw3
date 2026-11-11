"""Prompt-cache breakpoints for Anthropic models reached through an OpenAI-compatible gateway.

Anthropic caches a request's *prefix* only where the request marks a breakpoint (`cache_control`).
The client here is `ChatOpenAI`, which knows nothing of that, and the middleware that does
(`AnthropicPromptCachingMiddleware`) no-ops on it — so a 2026-10-30 live run sent 68.7M input
tokens with zero cache reads, about $0.24 a question on Haiku 5.5. The gateway (OpenRouter)
forwards a `cache_control` object on a *text content part* to Anthropic, so the marking is done on
the wire payload, in `llm_provider`'s subclass, and nowhere else.

Where the breakpoints go (Anthropic allows four; this uses at most three):

1. **The system message.** Tools, then system, are the front of the prefix; this one marker caches
   both and is identical on every call of every turn of a deployment.
2. **The last human message.** Stable for the whole tool loop of one turn, so a turn of many tool
   calls keeps a cache entry even when one step adds more content blocks than Anthropic's
   20-block lookback from the moving marker below can bridge (a fan-out of parallel calls does).
3. **The last message with text**, whatever its role (usually a tool result). It moves forward each
   step, so the previous step's whole prefix is read from cache and only the new step is written.

Pure functions over wire-format message dicts, so they are testable without a gateway and cannot
touch what the model is told: only the *shape* of a `content` (string to one text part) changes,
never its characters.
"""

from typing import Any, Final

#: The marker Anthropic reads. `ephemeral` is its only type (5-minute lifetime, refreshed on a hit).
CACHE_CONTROL: Final[dict[str, str]] = {"type": "ephemeral"}

#: `auto` marks when the model id names an Anthropic model; `on` marks whatever the model id says
#: (a gateway that fronts Anthropic under another name); `system` marks only the system message
#: (the narrowest form, for a gateway that rejects markers on later messages); `off` marks nothing.
MODES: Final[tuple[str, ...]] = ("auto", "on", "system", "off")


def is_anthropic_model(model: str) -> bool:
    """Whether a model id is Anthropic's: OpenRouter's `anthropic/...` or any id with `claude`."""
    lowered = model.strip().lower()
    return lowered.startswith("anthropic/") or "claude" in lowered


def breakpoints_for(mode: str, model: str) -> str:
    """What to mark for this mode and model: `"all"`, `"system"` or `"none"`.

    Raises:
        ValueError: `mode` is not one of `MODES`; a typo in a deployment must not silently disable
            the cache.
    """
    if mode not in MODES:
        raise ValueError(f"llm_prompt_cache must be one of {', '.join(MODES)}; got {mode!r}")
    if mode == "off":
        return "none"
    if mode == "system":
        return "system"
    if mode == "on" or is_anthropic_model(model):
        return "all"
    return "none"


def _has_text(message: dict[str, Any]) -> bool:
    """Whether a message carries a non-empty text a marker can sit on."""
    content = message.get("content")
    if isinstance(content, str):
        return bool(content.strip())
    if isinstance(content, list):
        return any(
            isinstance(part, dict)
            and part.get("type") == "text"
            and str(part.get("text", "")).strip()
            for part in content
        )
    return False


def _marked(message: dict[str, Any]) -> dict[str, Any]:
    """A copy of `message` whose last text part carries the marker; the input is not touched."""
    content = message["content"]
    if isinstance(content, str):
        parts: list[Any] = [{"type": "text", "text": content, "cache_control": dict(CACHE_CONTROL)}]
    else:
        parts = [dict(part) if isinstance(part, dict) else part for part in content]
        for index in range(len(parts) - 1, -1, -1):
            part = parts[index]
            if (
                isinstance(part, dict)
                and part.get("type") == "text"
                and str(part.get("text", "")).strip()
            ):
                part["cache_control"] = dict(CACHE_CONTROL)
                break
    return {**message, "content": parts}


def with_cache_breakpoints(
    messages: list[dict[str, Any]], *, where: str = "all"
) -> list[dict[str, Any]]:
    """`messages` with cache breakpoints on the system message, the last human message and the tail.

    Args:
        messages: Wire-format chat messages (`{"role": ..., "content": ...}`). Not mutated.
        where: `"all"` for the three breakpoints above, `"system"` for the system message only,
            `"none"` for no change.

    Returns:
        A new list; messages that gain a marker are copies, the rest are the same objects. An empty
        or marker-free input comes back equal. A message whose text is empty is skipped, because
        Anthropic rejects a text block that is empty and marked.
    """
    if where == "none" or not messages:
        return list(messages)
    chosen: set[int] = set()
    system_indexes = [
        i for i, m in enumerate(messages) if m.get("role") == "system" and _has_text(m)
    ]
    if system_indexes:
        # The last of the leading system messages: everything up to it is one stable front.
        leading = [
            i for i in system_indexes if all(messages[j].get("role") == "system" for j in range(i))
        ]
        if leading:
            chosen.add(leading[-1])
    if where == "all":
        human = [i for i, m in enumerate(messages) if m.get("role") == "user" and _has_text(m)]
        if human:
            chosen.add(human[-1])
        tail = [i for i, m in enumerate(messages) if _has_text(m)]
        if tail:
            chosen.add(tail[-1])
    return [_marked(m) if i in chosen else m for i, m in enumerate(messages)]

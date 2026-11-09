"""Prompt-cache breakpoints reach the wire for Anthropic models, and only for them.

Asserted on the request payload the client would send, because `ChatOpenAI` ignores what it does not
know and an attribute on the client proves nothing about the wire (the reason `test_llm_effort`
reads the payload too). The 2026-10-30 live run had zero cache reads on 68.7M input tokens because
nothing marked a breakpoint; these tests are what keeps it from regressing to that.
"""

import copy
from typing import Any

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from chemclaw.agent.llm_provider import build_chat_model
from chemclaw.agent.prompt_cache import (
    CACHE_CONTROL,
    breakpoints_for,
    is_anthropic_model,
    with_cache_breakpoints,
)
from chemclaw.core.config import settings


def _markers(messages: list[dict[str, Any]]) -> list[int]:
    """Indexes of the messages that carry a `cache_control` on some content part."""
    found = []
    for index, message in enumerate(messages):
        content = message.get("content")
        if isinstance(content, list) and any(
            isinstance(part, dict) and "cache_control" in part for part in content
        ):
            found.append(index)
    return found


def _thread() -> list[dict[str, Any]]:
    return [
        {"role": "system", "content": "You are the agent."},
        {"role": "user", "content": "first question"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "a", "type": "function"}]},
        {"role": "tool", "tool_call_id": "a", "content": "result one"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "b", "type": "function"}]},
        {"role": "tool", "tool_call_id": "b", "content": "result two"},
    ]


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("anthropic/claude-haiku-5.5", True),
        ("Anthropic/Claude-Opus-5", True),
        ("claude-sonnet-5-5", True),
        ("openai/gpt-5", False),
        ("gpt-oss", False),
        ("mock", False),
    ],
)
def test_an_anthropic_model_is_recognised_by_its_id(model: str, expected: bool) -> None:
    """OpenRouter's `anthropic/...` and any bare `claude` id; nothing else."""
    assert is_anthropic_model(model) is expected


@pytest.mark.parametrize(
    ("mode", "model", "expected"),
    [
        ("auto", "anthropic/claude-haiku-5.5", "all"),
        ("auto", "gpt-oss", "none"),
        ("on", "gpt-oss", "all"),
        ("system", "anthropic/claude-haiku-5.5", "system"),
        ("off", "anthropic/claude-haiku-5.5", "none"),
    ],
)
def test_the_mode_decides_what_is_marked(mode: str, model: str, expected: str) -> None:
    """`auto` follows the model id; `on`, `system` and `off` do not."""
    assert breakpoints_for(mode, model) == expected


def test_an_unknown_mode_is_refused_not_read_as_off() -> None:
    """A typo in a deployment must not silently turn the cache off."""
    with pytest.raises(ValueError, match="llm_prompt_cache"):
        breakpoints_for("autp", "anthropic/claude-haiku-5.5")


def test_a_tool_loop_gets_three_breakpoints_system_last_human_and_tail() -> None:
    """The stable front, the turn's own anchor, and the moving end that earns the reads."""
    marked = with_cache_breakpoints(_thread())

    assert _markers(marked) == [0, 1, 5]
    system = marked[0]["content"]
    assert system == [
        {"type": "text", "text": "You are the agent.", "cache_control": CACHE_CONTROL}
    ]
    assert marked[5]["content"][0]["text"] == "result two", "the characters are untouched"


def test_the_input_is_not_mutated() -> None:
    """The caller's messages are LangChain-built dicts it may reuse on the retry."""
    thread = _thread()
    before = copy.deepcopy(thread)
    with_cache_breakpoints(thread)
    assert thread == before


def test_a_message_with_no_text_cannot_carry_the_tail_marker() -> None:
    """Anthropic rejects an empty text block that is marked, so the tail walks back to text."""
    thread = _thread() + [
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c", "type": "function"}]}
    ]
    assert _markers(with_cache_breakpoints(thread)) == [0, 1, 5]


def test_list_content_marks_only_the_last_text_part() -> None:
    """A multi-part message keeps its parts; the marker sits on the last text one."""
    thread: list[dict[str, Any]] = [
        {"role": "system", "content": "s"},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "look at this"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
                {"type": "text", "text": "and this"},
            ],
        },
    ]
    parts = with_cache_breakpoints(thread)[1]["content"]
    assert [("cache_control" in part) for part in parts] == [False, False, True]
    assert parts[1]["image_url"]["url"].startswith("data:image/png")


def test_system_only_marks_the_system_message_and_none_marks_nothing() -> None:
    """The narrow form for a gateway that rejects markers later in the thread."""
    assert _markers(with_cache_breakpoints(_thread(), where="system")) == [0]
    assert _markers(with_cache_breakpoints(_thread(), where="none")) == []


def test_a_thread_without_a_system_message_still_marks_its_tail() -> None:
    """A subagent or helper call may carry none; the tail still earns the reads."""
    assert _markers(with_cache_breakpoints(_thread()[1:])) == [0, 4]


def test_an_empty_thread_is_returned_unchanged() -> None:
    """Nothing to mark, nothing to fail."""
    assert with_cache_breakpoints([]) == []


def _model(monkeypatch: pytest.MonkeyPatch, model: str, mode: str = "auto") -> Any:
    monkeypatch.setattr(settings, "llm_base_url", "http://internal-llm.invalid/v1")
    monkeypatch.setattr(settings, "llm_model", model)
    monkeypatch.setattr(settings, "llm_prompt_cache", mode)
    return build_chat_model()


_LC_THREAD = [
    SystemMessage(content="You are the agent."),
    HumanMessage(content="first question"),
    AIMessage(content="", tool_calls=[{"id": "a", "name": "t", "args": {}}]),
    ToolMessage(content="result one", tool_call_id="a"),
]


def test_an_anthropic_model_sends_markers_on_the_wire(monkeypatch: pytest.MonkeyPatch) -> None:
    """The payload `ChatOpenAI` would post carries the breakpoints, as OpenRouter's text parts."""
    payload = _model(monkeypatch, "anthropic/claude-haiku-5.5")._get_request_payload(_LC_THREAD)

    assert _markers(payload["messages"]) == [0, 1, 3]
    assert payload["messages"][3]["role"] == "tool"
    assert payload["messages"][3]["tool_call_id"] == "a"


def test_another_model_is_never_sent_a_marker_under_auto(monkeypatch: pytest.MonkeyPatch) -> None:
    """An endpoint that has never heard of `cache_control` must not be handed one."""
    payload = _model(monkeypatch, "openai/gpt-5")._get_request_payload(_LC_THREAD)

    assert _markers(payload["messages"]) == []
    assert payload["messages"][0]["content"] == "You are the agent."


def test_off_turns_the_markers_off_for_an_anthropic_model(monkeypatch: pytest.MonkeyPatch) -> None:
    """The way out if a gateway rejects them."""
    model = _model(monkeypatch, "anthropic/claude-haiku-5.5", mode="off")
    assert _markers(model._get_request_payload(_LC_THREAD)["messages"]) == []


def test_on_marks_a_gateway_that_hides_the_vendor_in_the_model_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A deployment fronting Anthropic under its own name opts in explicitly."""
    payload = _model(monkeypatch, "internal-large", mode="on")._get_request_payload(_LC_THREAD)
    assert _markers(payload["messages"]) == [0, 1, 3]


def test_bound_tools_and_the_failover_keep_the_markers(monkeypatch: pytest.MonkeyPatch) -> None:
    """The agent binds tools and may fail over; both wrap the same subclass, so both mark."""
    monkeypatch.setattr(settings, "llm_fallback_base_url", "http://fallback.invalid/v1")
    wrapped = _model(monkeypatch, "anthropic/claude-haiku-5.5")
    primary = wrapped.runnable
    fallback = wrapped.fallbacks[0]
    for member in (primary, fallback):
        assert _markers(member._get_request_payload(_LC_THREAD)["messages"]) == [0, 1, 3]

"""A declared large context window raises the conversation budget; nothing else does.

The defaults (119,300 budget, 111,600 clear trigger) are derived for a 128k window. On a 1M-window
model they cleared tool results on 84 of 227 turns of the 2026-10-30 live run, so 17 of 30 corpus
answers said results had "dropped out of view". `Settings._budgets_follow_a_large_window` sizes both
from the declared `llm_context_window_tokens` when the operator states neither; these tests pin
that, and that an explicit number is never overridden.
"""

import pytest

from chemclaw.core.config import Settings

_ONE_M = 1_048_576
_ENV_PREFIX = "CHEMCLAW_"


def _settings(monkeypatch: pytest.MonkeyPatch, **env: str) -> Settings:
    """A `Settings` read from exactly these variables (no `.env`, no ambient CHEMCLAW_*)."""
    import os

    for name in list(os.environ):
        if name.startswith(
            ("CHEMCLAW_LLM_CONTEXT", "CHEMCLAW_AGENT_CONTEXT", "CHEMCLAW_AGENT_TOOL")
        ):
            monkeypatch.delenv(name)
    for name, value in env.items():
        monkeypatch.setenv(_ENV_PREFIX + name, value)
    return Settings(_env_file=None)  # type: ignore[call-arg]


def test_no_declared_window_keeps_the_128k_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    """Undeclared means the smallest target window, so the shipped numbers stand."""
    result = _settings(monkeypatch)
    assert result.agent_context_token_budget == 119_300
    assert result.agent_tool_result_clear_trigger == 111_600


def test_a_128k_window_keeps_the_defaults_too(monkeypatch: pytest.MonkeyPatch) -> None:
    """The defaults were derived for exactly this window; declaring it changes nothing."""
    result = _settings(monkeypatch, LLM_CONTEXT_WINDOW_TOKENS="128000")
    assert result.agent_context_token_budget == 119_300
    assert result.agent_tool_result_clear_trigger == 111_600


def test_a_one_million_window_gets_a_budget_that_does_not_clear_at_128k(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The live run's case: 0.4 of the window, and the trigger below it in the defaults' ratio."""
    result = _settings(monkeypatch, LLM_CONTEXT_WINDOW_TOKENS=str(_ONE_M))

    assert result.agent_context_token_budget == int(_ONE_M * 0.4)
    assert result.agent_context_token_budget > 3 * 111_600
    assert result.agent_tool_result_clear_trigger < result.agent_context_token_budget
    ratio = result.agent_tool_result_clear_trigger / result.agent_context_token_budget
    assert ratio == pytest.approx(111_600 / 119_300, abs=1e-4)
    # The reply still fits: budget + max reply tokens is inside the window.
    assert result.agent_context_token_budget + result.llm_max_tokens < _ONE_M


def test_an_explicit_budget_is_never_overridden(monkeypatch: pytest.MonkeyPatch) -> None:
    """The operator's number wins; the trigger then follows it rather than staying at 111,600."""
    result = _settings(
        monkeypatch,
        LLM_CONTEXT_WINDOW_TOKENS=str(_ONE_M),
        AGENT_CONTEXT_TOKEN_BUDGET="200000",
    )
    assert result.agent_context_token_budget == 200_000
    assert result.agent_tool_result_clear_trigger == pytest.approx(
        200_000 * 111_600 / 119_300, abs=2
    )


def test_an_explicit_trigger_is_never_overridden(monkeypatch: pytest.MonkeyPatch) -> None:
    """Setting the trigger alone keeps it, and the budget still follows the window."""
    result = _settings(
        monkeypatch,
        LLM_CONTEXT_WINDOW_TOKENS=str(_ONE_M),
        AGENT_TOOL_RESULT_CLEAR_TRIGGER="300000",
    )
    assert result.agent_tool_result_clear_trigger == 300_000
    assert result.agent_context_token_budget == int(_ONE_M * 0.4)


def test_the_fraction_is_a_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    """A deployment that wants a leaner thread on a big window says so in one number."""
    result = _settings(
        monkeypatch,
        LLM_CONTEXT_WINDOW_TOKENS=str(_ONE_M),
        AGENT_CONTEXT_WINDOW_FRACTION="0.25",
    )
    assert result.agent_context_token_budget == int(_ONE_M * 0.25)


def test_the_budget_never_leaves_no_room_for_the_reply(monkeypatch: pytest.MonkeyPatch) -> None:
    """A large fraction is capped at `window - llm_max_tokens`, so the provider limit holds."""
    result = _settings(
        monkeypatch,
        LLM_CONTEXT_WINDOW_TOKENS="200000",
        AGENT_CONTEXT_WINDOW_FRACTION="0.9",
        LLM_MAX_TOKENS="8192",
    )
    assert result.agent_context_token_budget + 8192 <= 200_000

"""A refused budget says whose budget it was: this conversation's, or the person's account.

A surface needs the difference to lock one conversation (a new one helps) or the whole composer
(nothing in the account helps until the window rolls).
"""

import json
from typing import Any

import pytest
from fastapi.testclient import TestClient

from chemclaw.api.auth import Principal, require_principal
from chemclaw.api.routes.turns import BUDGET_SCOPE_HEADER
from chemclaw.core.config import settings
from chemclaw.spend.limits import BudgetExceeded, BudgetTracker, ThreadTooLong
from tests.test_service import _app, _FakeAgent


async def test_the_session_cap_is_session_scoped_and_the_user_cap_is_account_scoped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The tracker's own scope names ('session', 'user') map onto the wire's two."""
    monkeypatch.setattr(settings, "budget_enabled", True)
    tracker = BudgetTracker()

    monkeypatch.setattr(settings, "budget_max_turns_per_session", 1)
    monkeypatch.setattr(settings, "budget_max_turns_per_user", 0)
    tracker.record("s-1", "u-1", 10)
    with pytest.raises(BudgetExceeded) as session_refusal:
        await tracker.check("s-1", "u-1")
    assert session_refusal.value.scope == "session"

    monkeypatch.setattr(settings, "budget_max_turns_per_session", 0)
    monkeypatch.setattr(settings, "budget_max_turns_per_user", 1)
    with pytest.raises(BudgetExceeded) as account_refusal:
        await tracker.check("s-2", "u-1")
    assert account_refusal.value.scope == "account"


def test_a_thread_over_its_size_ceiling_is_session_scoped() -> None:
    """A conversation that is too long is a conversation problem; another one is the remedy."""
    assert ThreadTooLong("too long").scope == "session"
    assert BudgetExceeded("plain").scope == "session"


@pytest.mark.parametrize(
    ("cap", "expected"),
    [
        ("budget_max_turns_per_session", "session"),
        ("budget_max_tokens_per_session", "session"),
        ("budget_max_turns_per_user", "account"),
        ("budget_max_tokens_per_user", "account"),
    ],
)
async def test_each_cap_names_its_scope_whether_it_counts_turns_or_tokens(
    monkeypatch: pytest.MonkeyPatch, cap: str, expected: str
) -> None:
    """All four caps map onto the wire's two scopes: the user's are the account's."""
    monkeypatch.setattr(settings, "budget_enabled", True)
    for other in (
        "budget_max_turns_per_session",
        "budget_max_tokens_per_session",
        "budget_max_turns_per_user",
        "budget_max_tokens_per_user",
    ):
        monkeypatch.setattr(settings, other, 0)
    monkeypatch.setattr(settings, cap, 1)
    tracker = BudgetTracker()
    tracker.record("s-1", "u-1", 10)
    with pytest.raises(BudgetExceeded) as refusal:
        await tracker.check("s-1", "u-1")
    assert refusal.value.scope == expected


def _post(client: TestClient, session_id: str) -> Any:
    return client.post(f"/sessions/{session_id}/messages", json={"message": "again"})


@pytest.mark.parametrize(
    ("cap", "expected"),
    [
        ("budget_max_turns_per_session", "session"),
        ("budget_max_tokens_per_session", "session"),
        ("budget_max_turns_per_user", "account"),
        ("budget_max_tokens_per_user", "account"),
    ],
)
def test_the_429_names_its_scope_in_a_header_and_keeps_its_detail_a_string(
    monkeypatch: pytest.MonkeyPatch, cap: str, expected: str
) -> None:
    """Additive: clients reading `detail` are unchanged; `X-Budget-Scope` carries the new fact."""
    monkeypatch.setattr(settings, "budget_enabled", True)
    for other in (
        "budget_max_turns_per_session",
        "budget_max_tokens_per_session",
        "budget_max_turns_per_user",
        "budget_max_tokens_per_user",
    ):
        monkeypatch.setattr(settings, other, 0)
    monkeypatch.setattr(settings, cap, 1)
    app = _app(_FakeAgent())
    app.dependency_overrides[require_principal] = lambda: Principal(oid="scope-u", upn="u@corp")
    with TestClient(app) as client:
        session_id = client.post("/sessions").json()["session_id"]
        # Booked directly: whether the fake agent meters tokens is not what this is about.
        app.state.budget.record(session_id, "scope-u", 10)

        refused = _post(client, session_id)

        assert refused.status_code == 429
        assert refused.headers[BUDGET_SCOPE_HEADER] == expected
        assert isinstance(refused.json()["detail"], str)
        assert "Retry-After" not in refused.headers, "a budget is not a rate: nothing to wait"
        if expected == "account":
            # The account window refuses a brand new conversation too, and says so.
            fresh = _post(client, client.post("/sessions").json()["session_id"])
            assert fresh.status_code == 429 and fresh.headers[BUDGET_SCOPE_HEADER] == "account"


def test_the_error_event_carries_the_scope_only_for_a_budget() -> None:
    """The field is `None` everywhere else, so no other error reads as a budget."""
    from chemclaw.api.events import ErrorEvent

    assert json.loads(ErrorEvent(message="x").model_dump_json())["scope"] is None
    event = ErrorEvent(message="x", code="budget_exhausted", scope="account")
    assert json.loads(event.model_dump_json())["scope"] == "account"

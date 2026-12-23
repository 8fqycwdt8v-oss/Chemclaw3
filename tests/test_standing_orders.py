"""A standing order acts unsupervised, and only inside what its owner signed for.

`D-2026-12-22-a-standing-order-is-autonomy-a-chemist-signed` makes arriving data start an agent
turn with its owner's **full** write surface and no plan gate. Four claims carry that, and each is
pinned here because each one failing is a different kind of harm:

1. **The surface really is unnarrowed** — if `step_profile` subtracted anything, the feature would
   quietly be option 2 (pre-declared work) while the ADR claimed option 3.
2. **The bounds really bind** — an order past its cap, past its expiry or disabled must not fire,
   and the cap must hold against two sweeps racing on one row.
3. **The cursor moves only with a counted fire** — the same statement, so a crash cannot advance
   the watermark without paying for it, and cannot skip an arrival.
4. **The turn is told what it is** — a prompt that does not say "nobody will review this" is a
   prompt for a different situation.

The Postgres-backed halves skip without a database (`tests/pg.py`); the rest are pure.
"""

from datetime import UTC, datetime, timedelta

import pytest
from pydantic import SecretStr

from chemclaw.agent import standing_orders
from chemclaw.agent.authz import READ_ONLY_TOOLS, STATE_CHANGING_TOOLS, side_effecting_tools
from chemclaw.core.config import settings
from chemclaw.core.identity_context import reset_current_identity, set_current_identity
from chemclaw.core.role_claim import sign_roles
from chemclaw.durable.standing_order import (
    STANDING_ORDER_KIND,
    ArrivedRecord,
    OrderFire,
    _entitlement_stop,
    _prompt,
    _report,
    _side_effecting_tool_names,
)
from chemclaw.durable.template_activities import AgentStepResult, step_profile
from tests.pg import migrated_db_or_skip


def _fire(**overrides: object) -> OrderFire:
    """One fire, with the fields a prompt or report test needs and defaults for the rest."""
    fields: dict[str, object] = {
        "order_id": 7,
        "owner": "chemist-1",
        "instruction": "triage any new degradant run and record what it means",
        "scope": "project PRJ-114",
        "records": [ArrivedRecord(reaction_id="deg-001", source="eln-json", project="PRJ-114")],
        "total_matched": 1,
        "new_cursor": datetime(2026, 12, 22, tzinfo=UTC),
        "write_tools": [],
        "fires_left": 2,
        "max_fires": 3,
    }
    fields.update(overrides)
    return OrderFire.model_validate(fields)


# --- 1. the surface is not narrowed -------------------------------------------------------------


def test_declaring_every_side_effecting_tool_subtracts_nothing() -> None:
    """The whole decision, in one assertion: an order's turn keeps its owner's full write surface.

    `step_profile` computes `advertised − (side_effecting − declared)`. A standing order declares
    the entire side-effecting set, so the subtraction is empty and the profile is the advertised
    surface. If this ever narrows, the ADR's option 3 has silently become option 2.
    """
    narrowed = step_profile(None, [])
    unnarrowed = step_profile(None, _side_effecting_tool_names())
    assert unnarrowed.tool_names is not None
    # The control: with nothing declared, the writes really are taken away — so this test is not
    # passing because `step_profile` narrows nothing for anybody (lessons rule 15).
    assert narrowed.tool_names is not None
    assert set(narrowed.tool_names) < set(unnarrowed.tool_names)
    assert side_effecting_tools() & set(unnarrowed.tool_names)


def test_the_harness_is_off_so_no_plan_gate_blocks_the_fired_turn() -> None:
    """A fired turn has no plan to approve, which is why creating the order is the approval."""
    assert step_profile(None, _side_effecting_tool_names()).harness_enabled is False


def test_the_three_tools_are_classified() -> None:
    """Signing advance consent is a state change; reading what you signed is not.

    `tests/test_authz.py` holds the two sets to a partition of the registry, so an unclassified
    tool fails there. This states the direction each one belongs in.
    """
    assert {"create_standing_order", "cancel_standing_order"} <= STATE_CHANGING_TOOLS
    assert "list_standing_orders" in READ_ONLY_TOOLS
    assert "list_standing_orders" not in STATE_CHANGING_TOOLS


# --- 4. the turn is told what it is ---------------------------------------------------------------


def test_the_prompt_says_nobody_will_review_what_the_turn_does() -> None:
    """The one sentence that distinguishes this prompt from a chat turn's."""
    text = _prompt(_fire())
    assert "Nobody is here" in text
    assert "nobody will approve a plan" in text
    assert "triage any new degradant run" in text
    assert "reaction-deg-001" in text


def test_the_prompt_names_what_it_left_out() -> None:
    """A clamped batch says so: "20 of 4,000" must never reach the model as "20"."""
    text = _prompt(_fire(total_matched=4000))
    assert "4000 new records matched" in text
    assert "the next sweep carries them" in text.replace("\n", " ")


def test_the_report_carries_a_partial_outcome_rather_than_hiding_it() -> None:
    """A turn stopped by its cap produced a partial account, and the owner is told so."""
    report = _report(
        _fire(), AgentStepResult(answer="started two xTB jobs", outcome="spend_capped")
    )
    assert "started two xTB jobs" in report
    assert "'spend_capped'" in report or "spend_capped" in report
    assert "partial" in report
    assert "cancel_standing_order(7)" in report


def test_the_report_of_an_answered_turn_claims_nothing_partial() -> None:
    """The control for the test above: a complete turn's account carries no partial notice."""
    report = _report(_fire(), AgentStepResult(answer="recorded one note", outcome="answered"))
    assert "partial" not in report


# --- the entitlement claim ------------------------------------------------------------------------


def _order(**overrides: object) -> standing_orders.StandingOrder:
    """One stored order, defaulted live."""
    fields: dict[str, object] = {
        "id": 1,
        "owner": "chemist-1",
        "instruction": "do the thing",
        "max_fires": 3,
        "expires_at": datetime.now(UTC) + timedelta(days=1),
        "cursor": datetime.now(UTC) - timedelta(days=1),
    }
    fields.update(overrides)
    return standing_orders.StandingOrder.model_validate(fields)


def test_an_order_whose_signed_roles_do_not_verify_is_stopped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A tampered or re-keyed order stops with a reason, rather than running under fewer roles.

    Discovered here, where a sentence can be written to its owner, instead of as a wall of refusals
    inside a turn that already spent a fire.
    """
    monkeypatch.setattr(settings, "entra_required", True)
    stop = _entitlement_stop(_order(roles=["chemist"], role_claim="not-the-signature"))
    assert stop is not None
    assert stop.order_id == 1
    assert "no longer verify" in stop.reason


def test_a_correctly_signed_order_is_not_stopped(monkeypatch: pytest.MonkeyPatch) -> None:
    """The control: a claim signed for this actor and these roles passes.

    Without it the test above would pass just as well against a function that stopped everything.
    """
    monkeypatch.setattr(settings, "entra_required", True)
    # A real signing key, so the control actually exercises verification. Skipping instead (which
    # an earlier version of this test did when `role_claim_secret` was empty) left the test above
    # unguarded: it would pass against an `_entitlement_stop` that stopped every order.
    monkeypatch.setattr(settings, "role_claim_secret", SecretStr("test-signing-key"))
    roles = ["chemist"]
    claim = sign_roles("chemist-1", roles)
    assert claim, "signing is configured, so a claim must be produced"
    assert _entitlement_stop(_order(roles=roles, role_claim=claim)) is None
    # And the same key still refuses a claim signed for somebody else, so verification is bound to
    # the actor rather than merely to the roles.
    other = sign_roles("chemist-2", roles)
    assert _entitlement_stop(_order(roles=roles, role_claim=other)) is not None


def test_authorization_being_open_does_not_stop_an_unsigned_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In dev every order is signed with no roles; refusing those would make this untestable."""
    monkeypatch.setattr(settings, "entra_required", False)
    assert _entitlement_stop(_order(roles=["chemist"], role_claim="")) is None


# --- 2 and 3. the bounds bind, and the cursor moves with its fire ----------------------------


async def test_only_live_orders_are_swept() -> None:
    """Expired, spent and disabled orders are not read by the sweep — asserted against a live one.

    One statement does all three exclusions (`_SELECT_LIVE`), so each needs its own row to be sure
    the clause is not passing by excluding everything.
    """
    await migrated_db_or_skip()
    now = datetime.now(UTC)
    live = await standing_orders.create(
        "chemist-live",
        [],
        "act on new runs",
        scope_project=None,
        scope_source=None,
        scope_terms="",
        max_fires=3,
        expires_at=now + timedelta(days=7),
        max_records=5,
    )
    expired = await standing_orders.create(
        "chemist-expired",
        [],
        "act on new runs",
        scope_project=None,
        scope_source=None,
        scope_terms="",
        max_fires=3,
        expires_at=now - timedelta(seconds=1),
        max_records=5,
    )
    spent = await standing_orders.create(
        "chemist-spent",
        [],
        "act on new runs",
        scope_project=None,
        scope_source=None,
        scope_terms="",
        max_fires=1,
        expires_at=now + timedelta(days=7),
        max_records=5,
    )
    assert await standing_orders.spend_fire(spent, now)
    stopped = await standing_orders.create(
        "chemist-stopped",
        [],
        "act on new runs",
        scope_project=None,
        scope_source=None,
        scope_terms="",
        max_fires=3,
        expires_at=now + timedelta(days=7),
        max_records=5,
    )
    await standing_orders.disable(stopped, "cancelled")

    swept = {order.id for order in await standing_orders.live_orders()}
    assert live in swept
    assert expired not in swept
    assert spent not in swept
    assert stopped not in swept


async def test_a_fire_advances_the_cursor_and_spends_consent_together() -> None:
    """One statement, so a crash cannot move the watermark without counting what it cost."""
    await migrated_db_or_skip()
    now = datetime.now(UTC)
    order_id = await standing_orders.create(
        "chemist-cursor",
        [],
        "act on new runs",
        scope_project=None,
        scope_source=None,
        scope_terms="",
        max_fires=2,
        expires_at=now + timedelta(days=7),
        max_records=5,
    )
    moved_to = now + timedelta(minutes=5)
    assert await standing_orders.spend_fire(order_id, moved_to)
    after = next(o for o in await standing_orders.for_owner("chemist-cursor") if o.id == order_id)
    assert after.fires_used == 1
    assert after.cursor == moved_to
    assert after.last_fired_at is not None


async def test_the_fire_cap_holds_against_a_second_sweep() -> None:
    """The cap is re-asked in the UPDATE, so two sweeps on one order cannot overspend it."""
    await migrated_db_or_skip()
    now = datetime.now(UTC)
    order_id = await standing_orders.create(
        "chemist-cap",
        [],
        "act on new runs",
        scope_project=None,
        scope_source=None,
        scope_terms="",
        max_fires=1,
        expires_at=now + timedelta(days=7),
        max_records=5,
    )
    assert await standing_orders.spend_fire(order_id, now)
    # The second sweep: refused, and the cursor does not move again.
    assert not await standing_orders.spend_fire(order_id, now + timedelta(hours=1))
    after = next(o for o in await standing_orders.for_owner("chemist-cap") if o.id == order_id)
    assert after.fires_used == 1


async def test_an_order_is_deleted_only_by_its_owner() -> None:
    """Another person's id deletes nothing: owner-scoped in SQL, so a 404 and never a 403."""
    await migrated_db_or_skip()
    order_id = await standing_orders.create(
        "chemist-owner",
        [],
        "act on new runs",
        scope_project=None,
        scope_source=None,
        scope_terms="",
        max_fires=2,
        expires_at=datetime.now(UTC) + timedelta(days=7),
        max_records=5,
    )
    assert not await standing_orders.remove_by_id("someone-else", order_id)
    assert await standing_orders.for_owner("chemist-owner")
    assert await standing_orders.remove_by_id("chemist-owner", order_id)
    assert not await standing_orders.for_owner("chemist-owner")


async def test_the_cursor_starts_now_so_an_order_never_acts_on_the_standing_corpus() -> None:
    """An order reaches forward only. A cursor of zero would make its first fire the whole ELN."""
    await migrated_db_or_skip()
    before = datetime.now(UTC) - timedelta(seconds=5)
    order_id = await standing_orders.create(
        "chemist-floor",
        [],
        "act on new runs",
        scope_project=None,
        scope_source=None,
        scope_terms="",
        max_fires=2,
        expires_at=datetime.now(UTC) + timedelta(days=7),
        max_records=5,
    )
    stored = next(o for o in await standing_orders.for_owner("chemist-floor") if o.id == order_id)
    assert stored.cursor > before


# --- the creating tool's refusals -------------------------------------------------------------


async def test_creating_an_order_is_refused_and_stores_nothing_when_the_sweep_is_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no sweep, an order is a promise nobody keeps — so it is not written at all.

    Unlike `watch_for`, which keeps the row: a watch that starts reporting later is harmless, and an
    order that starts *acting* when an operator flips a flag months on is not.
    """
    await migrated_db_or_skip()
    monkeypatch.setattr(settings, "standing_orders_enabled", False)
    token = set_current_identity("chemist-off", frozenset())
    try:
        answer = await standing_orders.create_standing_order("do the thing", 2, 7.0)
    finally:
        reset_current_identity(token)
    assert "turned off" in answer
    assert not await standing_orders.for_owner("chemist-off")


async def test_an_order_cannot_be_signed_past_the_deployments_ceilings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Consent to unboundedly many turns, or to turns months away, is what the ceilings refuse."""
    await migrated_db_or_skip()
    monkeypatch.setattr(settings, "standing_orders_enabled", True)
    monkeypatch.setattr(settings, "standing_order_max_fires_ceiling", 5)
    monkeypatch.setattr(settings, "standing_order_max_days", 30.0)
    token = set_current_identity("chemist-ceiling", frozenset())
    try:
        too_many = await standing_orders.create_standing_order("do the thing", 50, 7.0)
        too_long = await standing_orders.create_standing_order("do the thing", 2, 400.0)
        empty = await standing_orders.create_standing_order("   ", 2, 7.0)
        fine = await standing_orders.create_standing_order("do the thing", 2, 7.0)
    finally:
        reset_current_identity(token)
    assert "past what one order may be signed for" in too_many
    assert "past what one order may be signed for" in too_long
    assert "no instruction" in empty
    # The control: inside the ceilings one order is signed, so the refusals above are the ceilings
    # biting and not the tool refusing everything.
    assert "signed" in fine
    assert len(await standing_orders.for_owner("chemist-ceiling")) == 1


def test_the_delivery_kind_is_its_own() -> None:
    """A reader tells "something was done for you" from a digest without reading the body."""
    from chemclaw.deliver.message import Message

    assert STANDING_ORDER_KIND == "standing-order"
    assert STANDING_ORDER_KIND in Message.model_fields["kind"].annotation.__args__  # type: ignore[union-attr]

"""The sweep that makes arriving data act: one agent turn per standing order, unsupervised.

Every other job on `background-jobs` ingests, indexes, evicts or reports. This one *reasons and
acts*: for each live order (`agent/standing_orders.py`) it reads the reaction records that arrived
since the order's cursor, and where any match it runs one ordinary agent turn as the order's owner
— with the owner's **whole** write surface, choosing its own tools, including every durable
launcher (D-2026-12-22-a-standing-order-is-autonomy-a-chemist-signed).

`durable/check_in.py` runs no model because "a Schedule has none [no `StepIdentity`] to give, so
synthesizing one would be the system acting as a chemist on a timer". That reasoning is not
overturned here, it is answered: the identity is not synthesized. It is the one a named chemist
signed into the order, with the roles they held, bound to them by an HMAC. What a Schedule supplies
is the clock, never the principal.

Three bounds hold the shape, and each is enforced here rather than described:

1. **The turn is metered and capped like a chat turn**, because it runs through
   `template_activities.run_agent_step` — the same activity a template's `agent` step uses, so the
   surface, the audit chain, the heartbeat and `turn_costs` are not a second implementation.
2. **The cursor advances only after the answer is delivered** (`spend_fire`), so a crash re-fires
   rather than skipping an arrival, and the order's fire cap bounds what a re-fire can cost.
3. **A fire is one turn**, never a loop: an order wanting ten things done spends ten fires across
   ten arrivals. Nothing persists between fires but the cursor.
"""

import logging
from datetime import datetime, timedelta

from pydantic import BaseModel, Field
from temporalio import activity, workflow

with workflow.unsafe.imports_passed_through():
    from chemclaw.agent import standing_orders
    from chemclaw.core import db
    from chemclaw.core.config import settings
    from chemclaw.core.ids import stable_hash
    from chemclaw.durable.deliver_message import OutboundMessage, deliver_best_effort
    from chemclaw.durable.digest import digest_channel
    from chemclaw.durable.notify import notify_session_best_effort
    from chemclaw.durable.publish import queue_wait_timeout
    from chemclaw.durable.registry import ActivityClass, durable_activity, durable_workflow
    from chemclaw.durable.retry import retry_for
    from chemclaw.durable.template_activities import (
        AgentStepInput,
        AgentStepResult,
        StepIdentity,
        run_agent_step,
    )
    from chemclaw.kg.search import query_terms

logger = logging.getLogger(__name__)

#: The `session_events` kind and `Message.kind` a fire's report travels under. Distinct from
#: `DIGEST_KIND` and `CHECK_IN_KIND` so a reader can tell "something landed", "your own work is
#: blocked" and "something was *done* for you" apart without reading the body.
STANDING_ORDER_KIND = "standing-order"

#: Characters of one record's body carried into the turn's prompt. The turn can read any record in
#: full with its own tools; the prompt only has to say what arrived and give it the ids.
_BODY_PREVIEW_CHARS = 600

#: Arrivals one order's query may scan before the clamp. A bulk corpus landing under a narrow order
#: must not scan the whole table, and the count beside it says how many matched in total.
_SCAN_LIMIT = 500

# Arrivals matching one order, newest cursor last. `first_seen`, not `last_seen`: an amended entry
# is not an arrival (the upsert preserves `first_seen`). The project and source narrowings are
# `IS NULL OR =`, so an unnarrowed order reads every source without a second statement. Term
# matching is a conjunction of `ILIKE`s over the body, built from `query_terms`, so the `LIMIT`
# applies to rows that already match rather than to candidates.
_ARRIVALS = """
    SELECT reaction_id, source, coalesce(project, ''), performed_at, first_seen,
           left(body, %(chars)s), length(body)
      FROM reaction_records
     WHERE first_seen > %(cursor)s
       AND (%(project)s::text IS NULL OR project = %(project)s)
       AND (%(source)s::text IS NULL OR source = %(source)s)
       AND retracted_at IS NULL
     ORDER BY first_seen
     LIMIT %(limit)s
"""


class ArrivedRecord(BaseModel):
    """One record that arrived under an order, as the fired turn is told about it."""

    reaction_id: str
    source: str
    project: str = ""
    performed_at: str = ""
    #: The head of the body. The turn reads the record in full with its own tools if it needs to.
    preview: str = ""
    #: Characters the preview left out, so truncation is never silent.
    dropped: int = 0


class OrderFire(BaseModel):
    """One order's matched arrivals and everything the turn it fires needs, resolved off-workflow.

    Built in an activity because all of it is a live read — the orders table, the corpus, and which
    tools exist — and a workflow that read any of it would make replay depend on the worker's disk
    and the moment it ran.
    """

    order_id: int
    owner: str
    roles: list[str] = Field(default_factory=list)
    role_claim: str = ""
    instruction: str
    scope: str = ""
    records: list[ArrivedRecord] = Field(default_factory=list)
    #: How many arrivals matched before the clamp, so "20 of 4,000" never reads as "20".
    total_matched: int = 0
    #: The watermark this fire consumes up to: the newest `first_seen` it carries.
    new_cursor: datetime
    #: Every side-effecting tool on the surface. Passed as the step's *declared* writes, which is
    #: what makes `step_profile` subtract nothing — the decision this module exists for.
    write_tools: list[str] = Field(default_factory=list)
    #: Fires the order has left including this one, for the prompt and the report.
    fires_left: int = 0
    max_fires: int = 0


class OrderStop(BaseModel):
    """An order the sweep is turning off, and the reason its owner will read."""

    order_id: int
    owner: str
    reason: str


class SweepPlan(BaseModel):
    """What one sweep will do: the fires it may start, and the orders it is stopping."""

    fires: list[OrderFire] = Field(default_factory=list)
    stops: list[OrderStop] = Field(default_factory=list)
    #: Orders that matched nothing. Counted only so the run's log line can say "looked, found
    #: nothing" rather than being indistinguishable from "did not look".
    quiet: int = 0


def _prompt(fire: OrderFire) -> str:
    """What the fired turn is handed: its task, what arrived, and that nobody will review it.

    The last part is not decoration. This turn has the full write surface and no plan gate, so the
    model has to know that what it does lands without anyone checking first, and that a
    knowledge note it writes is a claim a chemist will read as the system's answer.
    """
    lines = [
        "You are running on a standing order — work a chemist consented to in advance, not a "
        "question somebody is waiting on right now. Nobody is here, nobody will approve a plan, "
        "and what you do takes effect.",
        "",
        f"The chemist ({fire.owner}) asked for this, in their words:",
        f"    {fire.instruction}",
        "",
        f"It applies to: {fire.scope}.",
        "",
    ]
    if fire.total_matched > len(fire.records):
        lines.append(
            f"{fire.total_matched} new records matched; the {len(fire.records)} oldest are below. "
            "The rest are not lost — they stay ahead of this order's cursor and the next sweep "
            "carries them, if the order has fires left."
        )
    else:
        lines.append(f"{len(fire.records)} new record(s) matched:")
    lines.append("")
    for record in fire.records:
        where = f"{record.source}"
        if record.project:
            where += f", project {record.project}"
        if record.performed_at:
            where += f", run {record.performed_at}"
        lines.append(f"- reaction-{record.reaction_id} ({where})")
        if record.preview:
            trailer = f" […{record.dropped} more character(s)]" if record.dropped else ""
            lines.append(f"  {record.preview}{trailer}")
    lines += [
        "",
        "Read what you need with your own tools; the previews above are a head, not the record. "
        "Then do what the order asks.",
        "",
        "Three things this situation demands of you, beyond the order itself:",
        "- **Do the smaller thing when the data does not carry the larger one.** An order asking "
        "for a conclusion from two runs does not become a conclusion because it was asked for.",
        "- **Say what you did and why, in your answer.** It is the only account a chemist gets: "
        "they will read it hours from now, without this context, and decide whether to trust what "
        "you changed.",
        "- **A calculation whose answer sits inside xTB's error bar decides nothing.** Say so and "
        "propose the experiment instead of launching more of them.",
        "",
        f"This order has {fire.fires_left} of {fire.max_fires} fire(s) left after this one.",
    ]
    return "\n".join(lines)


def _report(fire: OrderFire, result: AgentStepResult) -> str:
    """The account delivered to the owner: what the order was, what arrived, what the turn did."""
    lines = [
        f"Standing order {fire.order_id} fired and acted for you, unsupervised.",
        "",
        f"What you asked for: {fire.instruction}",
        f"Scope: {fire.scope}",
        f"What arrived: {len(fire.records)} record(s)"
        + (f" of {fire.total_matched} matching" if fire.total_matched > len(fire.records) else "")
        + " — "
        + ", ".join(f"reaction-{record.reaction_id}" for record in fire.records),
        "",
        "What it did:",
        result.answer or "(the turn produced no answer)",
    ]
    notice = result.notice() if hasattr(result, "notice") else ""
    if notice:
        lines += ["", notice]
    if result.outcome != "answered":
        lines += [
            "",
            f"The turn ended as {result.outcome!r} rather than answering, so treat the account "
            "above as partial.",
        ]
    lines += [
        "",
        f"{fire.fires_left} of {fire.max_fires} fire(s) remain. "
        f"`cancel_standing_order({fire.order_id})` stops it.",
    ]
    return "\n".join(lines)


@durable_activity("background", ActivityClass.IO)
@activity.defn
async def plan_standing_orders() -> SweepPlan:
    """Which orders fire this sweep, with what, and which stop — every live read in one place.

    An order is stopped here, rather than left to fail later, when it is signed with no verifiable
    entitlements on a deployment that requires them: its turn would be refused tool by tool and
    the chemist would get an account full of refusals instead of a reason.

    Bounded three ways: `standing_order_max_fires_per_sweep` across the deployment,
    `standing_order_max_records` per fire, and `_SCAN_LIMIT` per order's query.
    """
    orders = await standing_orders.live_orders()
    plan = SweepPlan()
    if not orders:
        return plan
    write_tools = _side_effecting_tool_names()
    for order in orders:
        if len(plan.fires) >= settings.standing_order_max_fires_per_sweep:
            # The rest keep their cursors and are read again next sweep: a deployment-wide brake,
            # not a loss.
            break
        stop = _entitlement_stop(order)
        if stop is not None:
            plan.stops.append(stop)
            continue
        fire = await _match_arrivals(order, write_tools)
        if fire is None:
            plan.quiet += 1
            continue
        plan.fires.append(fire)
    return plan


def _side_effecting_tool_names() -> list[str]:
    """Every side-effecting tool on the surface — the step's *declared* writes, so none is removed.

    `step_profile` computes `advertised − (side_effecting − declared)`, so declaring the whole
    side-effecting set leaves the advertised surface intact. Going through that one function rather
    than around it keeps a single place deciding what a governed turn may reach: this module widens
    its argument, never the mechanism.
    """
    from chemclaw.agent.authz import side_effecting_tools

    return sorted(side_effecting_tools())


def _entitlement_stop(order: standing_orders.StandingOrder) -> OrderStop | None:
    """An order whose signed entitlements cannot be verified, where that matters; else `None`.

    Only under `entra_required`: with authorization open (dev), an order signed with no roles is
    the normal case and refusing it would make the feature untestable. The claim is checked here,
    where a reason can be written, rather than discovered as a wall of refusals mid-turn.
    """
    from chemclaw.core.role_claim import verified_roles

    if not settings.entra_required:
        return None
    if order.roles and not verified_roles(order.owner, order.roles, order.role_claim):
        return OrderStop(
            order_id=order.id,
            owner=order.owner,
            reason=(
                "the entitlements this order was signed with no longer verify against its owner "
                "(the signing key was rotated, or the row was changed). It is stopped rather than "
                "run with fewer permissions than it was signed for; sign a new order."
            ),
        )
    return None


async def _match_arrivals(
    order: standing_orders.StandingOrder, write_tools: list[str]
) -> OrderFire | None:
    """The arrivals matching one order, clamped, or `None` when nothing matched.

    Term matching is a conjunction over the body, the same "every term must appear" rule
    `kg/search.query_terms` states for notes, so a chemist phrases a scope the way they phrase a
    search. An order with no terms matches every arrival in its project and source.
    """
    terms = query_terms(order.scope_terms) if order.scope_terms else []
    clause = "".join(f" AND body ILIKE %(term{i})s" for i in range(len(terms)))
    params: dict[str, object] = {
        "cursor": order.cursor,
        "project": order.scope_project,
        "source": order.scope_source,
        "chars": _BODY_PREVIEW_CHARS,
        "limit": _SCAN_LIMIT,
    }
    for index, term in enumerate(terms):
        # `%` and `_` in a term would otherwise be wildcards; a chemist's term is a literal.
        escaped = term.replace("\\", "\\\\").replace("%", r"\%").replace("_", r"\_")
        params[f"term{index}"] = f"%{escaped}%"
    statement = _ARRIVALS.replace("     ORDER BY first_seen", f"{clause}\n     ORDER BY first_seen")
    async with db.connection(settings.postgres_dsn, operation="standing_order_match") as conn:
        cursor = await conn.execute(statement, params)
        rows = await cursor.fetchall()
    if not rows:
        return None
    clamp = min(order.max_records, settings.standing_order_max_records)
    carried = rows[:clamp]
    records = [
        ArrivedRecord(
            reaction_id=str(row[0]),
            source=str(row[1]),
            project=str(row[2]),
            performed_at=row[3].isoformat() if row[3] else "",
            preview=str(row[5]),
            dropped=max(int(row[6]) - len(str(row[5])), 0),
        )
        for row in carried
    ]
    return OrderFire(
        order_id=order.id,
        owner=order.owner,
        roles=list(order.roles),
        role_claim=order.role_claim,
        instruction=order.instruction,
        scope=order.describe_scope(),
        records=records,
        total_matched=len(rows),
        # Only as far as what this fire carries: the records past the clamp stay ahead of the
        # cursor and the next sweep reads them.
        new_cursor=carried[-1][4],
        write_tools=write_tools,
        fires_left=max(order.fires_left - 1, 0),
        max_fires=order.max_fires,
    )


@durable_activity("background", ActivityClass.IO)
@activity.defn
async def settle_standing_order(fire: OrderFire) -> bool:
    """Count this fire and advance the order's cursor — after the account was delivered, not before.

    Returns whether the order still held a fire to spend; False means another sweep or an operator
    spent or stopped it while this turn ran, in which case the account is already delivered and
    only the count is contested.
    """
    return await standing_orders.spend_fire(fire.order_id, fire.new_cursor)


@durable_activity("background", ActivityClass.IO)
@activity.defn
async def stop_standing_order(stop: OrderStop) -> None:
    """Disable one order in place, keeping the reason a chemist will read on the row."""
    await standing_orders.disable(stop.order_id, stop.reason)
    logger.info("standing_order.stopped id=%s reason=%s", stop.order_id, stop.reason)


@durable_workflow("background")
# Fails rather than parks, as `CheckInWorkflow` does: under SKIP a run that never ends suppresses
# every later sweep, and an operator reads the failure off `ScheduleHealth.last_outcome`.
@workflow.defn(failure_exception_types=[Exception])
class StandingOrderWorkflow:
    """Fire each live standing order whose data arrived, one turn apiece."""

    @workflow.run
    async def run(self) -> int:
        """Fire every due order; return how many turns ran.

        Ordering within one fire is the whole safety argument: the turn runs, its account is
        delivered, and only then is the cursor advanced and the fire counted. A crash anywhere
        before the settle re-fires the same arrivals, which the fire cap pays for; a crash after
        it has already told the chemist.
        """
        timeout = timedelta(seconds=settings.standing_order_timeout_seconds)
        plan = await workflow.execute_activity(
            plan_standing_orders,
            start_to_close_timeout=timeout,
            schedule_to_start_timeout=queue_wait_timeout(),
            retry_policy=retry_for(plan_standing_orders),
        )
        for stop in plan.stops:
            await workflow.execute_activity(
                stop_standing_order,
                stop,
                start_to_close_timeout=timeout,
                schedule_to_start_timeout=queue_wait_timeout(),
                retry_policy=retry_for(stop_standing_order),
            )
            await self._tell(
                stop.owner,
                f"Standing order {stop.order_id} was stopped and fired nothing: {stop.reason}",
                f"Standing order {stop.order_id} stopped",
                {"order_id": stop.order_id, "reason": stop.reason},
            )
        fired = 0
        for fire in plan.fires:
            result = await self._fire(fire, timeout)
            await self._tell(
                fire.owner,
                _report(fire, result),
                f"Standing order {fire.order_id} acted for you",
                {
                    "order_id": fire.order_id,
                    "records": [record.reaction_id for record in fire.records],
                    "outcome": result.outcome,
                    "fires_left": fire.fires_left,
                },
            )
            await workflow.execute_activity(
                settle_standing_order,
                fire,
                start_to_close_timeout=timeout,
                schedule_to_start_timeout=queue_wait_timeout(),
                retry_policy=retry_for(settle_standing_order),
            )
            fired += 1
        workflow.logger.info(
            "standing orders: %d fired, %d stopped, %d matched nothing",
            fired,
            len(plan.stops),
            plan.quiet,
        )
        return fired

    async def _fire(self, fire: OrderFire, timeout: timedelta) -> AgentStepResult:
        """Run one order's turn through the governed agent-step activity.

        The same activity a template's `agent` step uses, so metering, audit, the heartbeat and the
        identity bracket are not reimplemented here. What differs is the argument:
        `write_tools` carries the whole side-effecting set, so `step_profile` subtracts nothing and
        the turn holds its owner's full surface.

        A result recorded by an older worker may be a bare `str` (see `AgentStepResult`), so it is
        normalised here rather than at each reader.
        """
        answer = await workflow.execute_activity(
            run_agent_step,
            AgentStepInput(
                prompt=_prompt(fire),
                # The default agent, not a narrowed profile: an order's instruction is not known in
                # advance, so nothing here can say which specialist it needs.
                profile=None,
                write_tools=fire.write_tools,
                identity=StepIdentity(
                    actor=fire.owner,
                    roles=fire.roles,
                    # Its own correlation id, derived from the order and the watermark, so every
                    # audit row of one fire joins and a replay derives the same one.
                    correlation_id=stable_hash(
                        f"standing-order:{fire.order_id}:{fire.new_cursor.isoformat()}"
                    ),
                    # No conversation: an order is the person's, not a chat's. The account reaches
                    # them through their mailbox instead.
                    session_id="",
                ),
                step_id=f"order-{fire.order_id}",
                template=f"standing-order-{fire.order_id}",
            ),
            start_to_close_timeout=timeout,
            schedule_to_start_timeout=queue_wait_timeout(),
            # The activity beats; without this the beat is unobserved and a worker that died
            # mid-turn stays invisible for the whole start-to-close. Same setting a template's
            # `agent` step uses, because it is the same activity.
            heartbeat_timeout=timedelta(seconds=settings.template_step_heartbeat_timeout_seconds),
            retry_policy=retry_for(run_agent_step),
        )
        if isinstance(answer, str):
            return AgentStepResult(answer=answer, outcome="answered" if answer else "empty_answer")
        return AgentStepResult.model_validate(answer)

    async def _tell(self, owner: str, body: str, subject: str, payload: dict[str, object]) -> None:
        """Put the account in the owner's mailbox, and send the channel copy.

        Both halves, for the reason the digest sends both: the mailbox is the durable handover that
        `GET /digests` claims, and the channel copy reaches a chemist who closed the tab. Neither
        failing may fail the sweep — the turn has already acted, and losing the account is bad but
        re-running the turn to re-send it would be worse.
        """
        await notify_session_best_effort(digest_channel(owner), STANDING_ORDER_KIND, payload)
        await deliver_best_effort(
            OutboundMessage(recipient=owner, subject=subject, body=body, kind=STANDING_ORDER_KIND)
        )

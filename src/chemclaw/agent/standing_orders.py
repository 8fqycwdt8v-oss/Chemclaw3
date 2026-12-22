"""Standing orders: a chemist's advance consent for arriving data to act without them.

A subscription (`agent/subscriptions.py`) tells someone that something landed. An order *does
something about it*: the sweep (`durable/standing_order.py`) runs one ordinary agent turn as the
order's owner, with their full write surface, which chooses its own tools — including every durable
launcher. The plan gate cannot stand in front of that turn, because nobody is there to approve a
plan, so creating the order is the approval
(D-2026-12-22-a-standing-order-is-autonomy-a-chemist-signed).

That is why every bound is mandatory and why none of them lives in prose: `max_fires` and
`expires_at` are `NOT NULL`, the cursor starts at `now()` so an order never acts on the corpus that
predates it, and `owner` is the one authorization fact the row carries. The stored `roles` are an
audit snapshot; the sweep re-reads the live role set, so a revoked entitlement stops an order that
a stale snapshot would have kept running.
"""

import logging
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
from psycopg.rows import TupleRow
from pydantic import BaseModel, Field

from chemclaw.agent.authz import require_actor
from chemclaw.agent.framing import defang
from chemclaw.core import db
from chemclaw.core.config import settings
from chemclaw.core.identity_context import get_current_roles
from chemclaw.core.role_claim import sign_roles
from chemclaw.core.tool_registry import tool

logger = logging.getLogger(__name__)

_COLUMNS = (
    "id, owner, roles, role_claim, instruction, scope_project, scope_source, scope_terms, "
    "max_fires, fires_used, expires_at, cursor, max_records, enabled, disabled_reason, "
    "created_at, last_fired_at"
)

_INSERT = """
INSERT INTO standing_orders
    (owner, roles, role_claim, instruction, scope_project, scope_source, scope_terms,
     max_fires, expires_at, cursor, max_records)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, now(), %s)
RETURNING id
"""

_SELECT_OWNER = f"SELECT {_COLUMNS} FROM standing_orders WHERE owner = %s ORDER BY id"

# The sweep's read. `enabled` is the partial index; expiry and the cap are re-asked in SQL rather
# than trusted from a previous pass, because a sweep may run hours after the one that read them.
_SELECT_LIVE = f"""
SELECT {_COLUMNS} FROM standing_orders
 WHERE enabled AND expires_at > now() AND fires_used < max_fires
 ORDER BY id
"""

# Both halves of one fire, in one statement: the cursor moves and the consent is spent together, so
# a crash between them cannot advance the watermark without counting what it cost. `fires_used` is
# re-checked here too, so two sweeps racing on one order cannot overspend it.
_SPEND_FIRE = """
UPDATE standing_orders
   SET cursor = %s, fires_used = fires_used + 1, last_fired_at = now()
 WHERE id = %s AND enabled AND fires_used < max_fires
"""

_DISABLE = """
UPDATE standing_orders
   SET enabled = FALSE, disabled_reason = %s
 WHERE id = %s AND enabled
"""

_DELETE_ID = "DELETE FROM standing_orders WHERE owner = %s AND id = %s"


class StandingOrder(BaseModel):
    """One order: what it asks for, what it may still spend, and how far it has read."""

    id: int
    owner: str
    #: The entitlements the fired turn carries, and the HMAC binding them to `owner`. Verified
    #: by `role_claim.verified_roles` before any role is granted; an empty claim grants none.
    roles: list[str] = Field(default_factory=list)
    role_claim: str = ""
    instruction: str
    scope_project: str | None = None
    scope_source: str | None = None
    scope_terms: str = ""
    max_fires: int
    fires_used: int = 0
    expires_at: datetime
    #: The `reaction_records.first_seen` watermark this order has read up to.
    cursor: datetime
    max_records: int = 20
    enabled: bool = True
    disabled_reason: str = ""
    created_at: datetime | None = None
    last_fired_at: datetime | None = None

    @property
    def fires_left(self) -> int:
        """Turns this order may still fire before its consent is spent."""
        return max(self.max_fires - self.fires_used, 0)

    def describe_scope(self) -> str:
        """The scope as a chemist reads it back — for a confirmation and for the mailbox."""
        parts = []
        if self.scope_project:
            parts.append(f"project {self.scope_project}")
        if self.scope_source:
            parts.append(f"source {self.scope_source}")
        if self.scope_terms:
            parts.append(f"matching {self.scope_terms!r}")
        return ", ".join(parts) if parts else "every new reaction record"


@asynccontextmanager
async def _connection() -> AsyncIterator[psycopg.AsyncConnection[TupleRow]]:
    """Borrow a connection with the configured per-statement timeout (as `subscriptions` does)."""
    async with db.connection(settings.postgres_dsn) as conn:
        yield conn


def _row(values: TupleRow) -> StandingOrder:
    """Map one selected row onto the model; the column list is `_COLUMNS`, in order."""
    return StandingOrder(
        id=values[0],
        owner=values[1],
        roles=list(values[2] or []),
        role_claim=values[3] or "",
        instruction=values[4],
        scope_project=values[5],
        scope_source=values[6],
        scope_terms=values[7] or "",
        max_fires=values[8],
        fires_used=values[9],
        expires_at=values[10],
        cursor=values[11],
        max_records=values[12],
        enabled=values[13],
        disabled_reason=values[14] or "",
        created_at=values[15],
        last_fired_at=values[16],
    )


async def create(
    owner: str,
    roles: Sequence[str],
    instruction: str,
    *,
    scope_project: str | None,
    scope_source: str | None,
    scope_terms: str,
    max_fires: int,
    expires_at: datetime,
    max_records: int,
) -> int:
    """Store one order and return its id. The cursor is `now()`, set by the database.

    `roles` is signed here, against `owner`, so the fired turn's entitlements cannot be lifted
    onto another person's order by anyone who can write the row.

    By the database, not by this process: the watermark is compared against
    `reaction_records.first_seen`, which is also a server clock, and a client clock that runs behind
    would make an order act on records that arrived before it was signed.
    """
    async with _connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                _INSERT,
                (
                    owner,
                    list(roles),
                    sign_roles(owner, roles),
                    instruction,
                    scope_project,
                    scope_source,
                    scope_terms,
                    max_fires,
                    expires_at,
                    max_records,
                ),
            )
            row = await cur.fetchone()
        await conn.commit()
    if row is None:  # pragma: no cover - RETURNING on a successful INSERT always has a row
        raise RuntimeError("the standing order was not stored")
    return int(row[0])


async def for_owner(owner: str) -> list[StandingOrder]:
    """Every order `owner` has, live or stopped — a stopped one says why it stopped."""
    return await _fetch(_SELECT_OWNER, (owner,))


async def live_orders() -> list[StandingOrder]:
    """Every order still enabled, unexpired and inside its fire cap: what the sweep iterates."""
    return await _fetch(_SELECT_LIVE, ())


async def _fetch(sql: str, params: tuple[Any, ...]) -> list[StandingOrder]:
    """Run one order query and map its rows."""
    async with _connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(sql, params)
            rows = await cur.fetchall()
    return [_row(values) for values in rows]


async def spend_fire(order_id: int, cursor: datetime) -> bool:
    """Count one fire and advance the watermark, together. False when the order no longer may fire.

    Called *after* the turn's answer is delivered, never before: a crash re-fires rather than
    silently skipping an arrival, and the fire cap bounds what a re-fire can cost. False means
    another sweep spent the order's last fire, or an operator disabled it, while this turn ran —
    in which case this turn's answer has already been delivered and only the count is contested.
    """
    async with _connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(_SPEND_FIRE, (cursor, order_id))
            spent = cur.rowcount > 0
        await conn.commit()
    return spent


async def disable(order_id: int, reason: str) -> None:
    """Stop an order in place, with the reason a chemist will read. Idempotent."""
    async with _connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(_DISABLE, (reason, order_id))
        await conn.commit()


async def remove_by_id(owner: str, order_id: int) -> bool:
    """Delete one of `owner`'s orders; False when they hold no such order.

    Owner-scoped in the statement, so another person's id deletes nothing.
    """
    async with _connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(_DELETE_ID, (owner, order_id))
            removed = cur.rowcount > 0
        await conn.commit()
    return removed


@tool
async def create_standing_order(
    instruction: str,
    max_fires: int,
    days: float,
    project: str = "",
    source: str = "",
    terms: str = "",
) -> str:
    """Let new lab data start work on this chemist's behalf while they are not here.

    **This is the one tool that gives away a decision.** Everything else in this system acts because
    a person asked in a conversation. An order says: when a reaction record matching this scope
    lands, run a turn as me, and let it do what it judges necessary — record knowledge, start a
    calculation, open a campaign, ask a colleague. Nobody approves that turn's plan, because nobody
    is there. **Saying yes to this tool is saying yes to every turn it will fire.**

    So tell the chemist, in the same breath, what they are agreeing to: the instruction as the turn
    will read it, the scope, how many turns, and until when. If any of those is not what they meant,
    do not create it. If they asked only to be *told* when something lands, they want `watch_for`,
    which notifies and acts on nothing.

    An order never reaches backwards: it acts on records arriving after it is signed, never on the
    corpus. An amended entry is not an arrival. A fire is one turn, not a loop — an order that
    wants ten things done spends ten of its fires.

    Args:
        instruction: What to do when data matches, in the chemist's own words. The fired turn reads
            this as its task, so it should name an outcome rather than a tool.
        max_fires: How many turns this order may ever fire. Required, and the honest number is
            small: a chemist who wants more signs another order after reading what the first did.
        days: How long the order stands before it expires, in days.
        project: Narrow to one ELN project (optional).
        source: Narrow to one data source (optional).
        terms: Narrow to records matching these key terms, phrased as `gather_evidence` is
            (optional).

    Returns:
        Confirmation naming the id, the bounds and the scope — or the reason it was refused.
        Refused when `max_fires` or `days` is past this deployment's ceiling, when the instruction
        is empty, and when the deployment has standing orders turned off, in which case nothing is
        stored: an order nothing will evaluate is a promise nobody keeps.
    """
    owner = require_actor()
    if not settings.standing_orders_enabled:
        return (
            "This deployment has standing orders turned off "
            "(CHEMCLAW_STANDING_ORDERS_ENABLED), so nothing would ever evaluate one and nothing "
            "was stored. Say so plainly: acting on arriving data is not available here. A watch "
            "(`watch_for`) still reports new knowledge without acting on it."
        )
    asked = instruction.strip()
    if not asked:
        return "An order with no instruction would fire a turn with no task. Nothing was stored."
    if max_fires > settings.standing_order_max_fires_ceiling:
        return (
            f"{max_fires} turns is past what one order may be signed for "
            f"({settings.standing_order_max_fires_ceiling}). Nothing was stored. Sign a smaller "
            "order, read what it did, and sign another."
        )
    if days > settings.standing_order_max_days:
        return (
            f"{days:g} days is past what one order may be signed for "
            f"({settings.standing_order_max_days:g}). Nothing was stored: consent given now for an "
            "arrival months away is consent to a system nobody remembers configuring."
        )
    expires_at = datetime.now(UTC) + timedelta(days=days)
    order_id = await create(
        owner,
        sorted(get_current_roles()),
        asked,
        scope_project=project.strip() or None,
        scope_source=source.strip() or None,
        scope_terms=terms.strip(),
        max_fires=max_fires,
        expires_at=expires_at,
        max_records=settings.standing_order_max_records,
    )
    stored = StandingOrder(
        id=order_id,
        owner=owner,
        instruction=asked,
        scope_project=project.strip() or None,
        scope_source=source.strip() or None,
        scope_terms=terms.strip(),
        max_fires=max_fires,
        expires_at=expires_at,
        cursor=datetime.now(UTC),
    )
    logger.info(
        "standing_order.created id=%s owner=%s fires=%s expires=%s",
        order_id,
        owner,
        max_fires,
        expires_at.date(),
    )
    # The instruction and scope echo the model's own arguments, so they are the same untrusted span
    # `list_standing_orders` neutralises; they simply reach the prompt a turn earlier.
    return (
        f"Standing order {order_id} signed: on {stored.describe_scope()}, up to {max_fires} "
        f"turn(s) will run as this chemist until {expires_at.date()}, each doing what it judges "
        f"this needs: {defang(asked)!r}. Nobody approves those turns. "
        f"`cancel_standing_order({order_id})` stops it."
    )


@tool
async def list_standing_orders() -> list[StandingOrder]:
    """List this chemist's standing orders: what each may still do, and why a stopped one stopped.

    Returns:
        Every order, live and stopped. `fires_used` against `max_fires` is what the order has
        already spent acting unsupervised; `disabled_reason` says why one is no longer running.
    """
    # `instruction`, the scope fields and `disabled_reason` are model- or source-written free text
    # that re-enters a prompt in later turns, so they are defanged here. Not in `for_owner`, which
    # the sweep also reads and which writes no prompt — the sweep needs the instruction verbatim,
    # because it is the turn's task.
    return [
        order.model_copy(
            update={
                "instruction": defang(order.instruction),
                "scope_terms": defang(order.scope_terms),
                "scope_project": defang(order.scope_project) if order.scope_project else None,
                "scope_source": defang(order.scope_source) if order.scope_source else None,
                "disabled_reason": defang(order.disabled_reason),
            }
        )
        for order in await for_owner(require_actor())
    ]


@tool
async def cancel_standing_order(order_id: int) -> str:
    """Stop one standing order for good, so it fires no further turns.

    Args:
        order_id: The order's id (see `list_standing_orders`).

    Returns:
        Confirmation, or a note that this chemist holds no such order. A turn already running when
        the order is cancelled finishes; nothing after it starts.
    """
    owner = require_actor()
    if not await remove_by_id(owner, order_id):
        return f"No standing order {order_id} belongs to this chemist; nothing was changed."
    logger.info("standing_order.cancelled id=%s owner=%s", order_id, owner)
    return f"Standing order {order_id} is deleted; it will fire nothing further."

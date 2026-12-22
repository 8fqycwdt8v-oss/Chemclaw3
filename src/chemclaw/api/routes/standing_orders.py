"""A chemist's standing orders over HTTP: see what may act for them, and stop it.

`create_standing_order` signs one from a turn, because what to act on is what a conversation
decides. These routes are the other half: **a person must be able to see and revoke advance
consent without asking the agent that holds it.** Owner-scoped by construction — every statement is
keyed on the caller's `oid`, so another person's id is a 404, never a 403.

`DELETE` is a hard delete, like `DELETE /projects/{id}`: an order is the person's own instrument,
not a record of the science. What a fired turn did survives it, in the audit trail, the knowledge
it wrote and the mailbox account.
"""

from datetime import datetime

from fastapi import FastAPI, HTTPException, Response
from pydantic import BaseModel

from chemclaw.agent import standing_orders
from chemclaw.api.deps import CurrentUser
from chemclaw.core.config import settings


class StandingOrderOut(BaseModel):
    """One order as its owner reads it back: what it may still do, and why a stopped one stopped."""

    id: int
    instruction: str
    scope: str
    max_fires: int
    fires_used: int
    expires_at: datetime
    enabled: bool
    disabled_reason: str
    created_at: datetime | None
    last_fired_at: datetime | None


class StandingOrdersOut(BaseModel):
    """The caller's orders, oldest first, and whether this deployment fires any of them.

    `standing_orders_enabled` false means no sweep exists (`CHEMCLAW_STANDING_ORDERS_ENABLED`): the
    rows are inert, so a surface must not show them as live work.
    """

    orders: list[StandingOrderOut]
    standing_orders_enabled: bool


def _out(order: standing_orders.StandingOrder) -> StandingOrderOut:
    """Project one stored order onto the wire; `roles` and `role_claim` never leave the server."""
    return StandingOrderOut(
        id=order.id,
        instruction=order.instruction,
        scope=order.describe_scope(),
        max_fires=order.max_fires,
        fires_used=order.fires_used,
        expires_at=order.expires_at,
        enabled=order.enabled,
        disabled_reason=order.disabled_reason,
        created_at=order.created_at,
        last_fired_at=order.last_fired_at,
    )


async def list_standing_orders(principal: CurrentUser) -> StandingOrdersOut:
    """The caller's own standing orders, live and stopped."""
    return StandingOrdersOut(
        orders=[_out(order) for order in await standing_orders.for_owner(principal.oid)],
        standing_orders_enabled=settings.standing_orders_enabled,
    )


async def delete_standing_order(order_id: int, principal: CurrentUser) -> Response:
    """Delete one of the caller's orders. 404 for an id the caller does not hold.

    A turn already running when this lands finishes — it holds no reference to the row — and
    nothing after it starts.
    """
    if not await standing_orders.remove_by_id(principal.oid, order_id):
        raise HTTPException(status_code=404, detail="no such standing order")
    return Response(status_code=204)


def register(app: FastAPI) -> None:
    """Attach this module's routes to `app` — called once, by `create_app` only."""
    app.get("/standing-orders")(list_standing_orders)
    app.delete("/standing-orders/{order_id}", status_code=204)(delete_standing_order)

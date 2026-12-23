"""Standing orders: the one capability that lets arriving data act without a person present.

Off by default. Declaring that a deployment *could* act unattended and binding that capability into
it are separate decisions (D-2026-09-20), and this one spends a chemist's compute and model budget
while they sleep, so the switch ships false and `durable/schedules.py` creates no Schedule without
it (D-2026-12-22-a-standing-order-is-autonomy-a-chemist-signed).

The numbers here bound the *deployment's* exposure; an order's own `max_fires`, `expires_at` and
`max_records` bound what one chemist consented to. Both apply, the smaller winning.
"""

from pydantic import Field
from pydantic_settings import BaseSettings


class StandingOrderSettings(BaseSettings):
    """What an unattended, self-directed turn may cost here, and whether it runs at all."""

    # The switch. With it false no `standing-orders` Schedule exists, so no order is ever
    # evaluated — and `create_standing_order` says so rather than writing a row that promises
    # action nobody will take
    # (`D-2026-09-15-a-watch-that-nothing-evaluates-is-a-promise-a-deployment-cannot-keep`).
    standing_orders_enabled: bool = False
    # Cadence of the sweep. Hourly: an order reacts to data that arrived, and the ELN sync that
    # brings it in is itself hourly by default (`eln_sync_schedule_minutes`), so a faster sweep
    # mostly finds nothing. Deliberately not minutes: a fired turn is a chat turn's cost, and a
    # tight loop over a busy corpus is the failure mode this cadence prevents.
    standing_order_schedule_minutes: float = Field(default=60.0, gt=0)
    # Orders one sweep may fire, across every owner. The deployment-wide brake: ten orders that all
    # match a bulk backfill would otherwise start ten turns in one pass. The rest wait for the next
    # sweep, their cursors unadvanced.
    standing_order_max_fires_per_sweep: int = Field(default=5, ge=1)
    # Records one fire may carry into its turn, whatever an order asked for. A bulk corpus landing
    # under an order must not put ten thousand ids in one prompt; the turn is told the count was
    # clamped, so "20 of 4,000 new runs" never reads as "20 new runs".
    standing_order_max_records: int = Field(default=20, ge=1)
    # Wall clock for one fired turn's activity. A standing order's turn has the full write surface,
    # so it can launch durable work and wait on none of it: the ceiling bounds the reasoning, not
    # what it started.
    standing_order_timeout_seconds: float = Field(default=600.0, gt=0)
    # The ceiling on any order's `max_fires`, applied when one is created. An order is advance
    # consent, and consent to an unbounded number of future turns is what this refuses; a chemist
    # who wants more signs another order and reads what the first one did first.
    standing_order_max_fires_ceiling: int = Field(default=50, ge=1)
    # The ceiling on how far ahead an order may be signed, in days. The same argument: consent given
    # in March for an October arrival is consent to a system nobody remembers configuring.
    standing_order_max_days: float = Field(default=90.0, gt=0)

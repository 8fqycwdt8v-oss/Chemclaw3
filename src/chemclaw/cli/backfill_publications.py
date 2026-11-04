"""Queue results that were computed before a results store was attached.

    python -m chemclaw.cli.backfill_publications --dry-run   # what would be queued
    python -m chemclaw.cli.backfill_publications             # queue it
    python -m chemclaw.cli.backfill_publications --requeue   # also retry rows that gave up

With tenancy enabled the outbox rows are a tenant's: `--tenant <id>` or `--all-tenants`, and with
neither the command refuses. Idempotent (the outbox's identity index) and safe while live. Rows with
no projector, or from a superseded calculation epoch, are skipped, and a superseded-epoch row a sink
already holds is flagged `status = superseded` there; rows a projector cannot read are reported
separately, since they need a code change. `--dry-run` projects too, so its counts match.
"""

import argparse
import asyncio
import functools
import logging

from chemclaw.core.logging import configure_logging
from chemclaw.core.tenancy import TenantError
from chemclaw.core.tenant_cli import add_tenant_flags, for_chosen_tenants, refusal
from chemclaw.publish.backfill import (
    backfill_cached,
    backfill_jobs,
    mark_superseded,
    requeue_failed,
)
from chemclaw.publish.registry import publishing_enabled
from chemclaw.science.calc.store import CALCULATION_EPOCH

logger = logging.getLogger(__name__)


async def _run(args: argparse.Namespace) -> int:
    """Do the walk and report it."""
    if not publishing_enabled() and not args.dry_run:
        logger.error(
            "no result sink is enabled (CHEMCLAW_RESULT_SINKS is empty), so nothing would be "
            "queued. Enable one, or pass --dry-run to see what a backfill would cover."
        )
        return 1

    if args.requeue:
        reset = await requeue_failed(dry_run=args.dry_run)
        logger.info(
            "%d retired publication(s) %s the queue",
            reset,
            "would return to" if args.dry_run else "returned to",
        )

    flagged = await mark_superseded(dry_run=args.dry_run, current_epoch=CALCULATION_EPOCH)
    logger.info(
        "%d already-queued row(s) from a superseded calculation epoch %s flagged superseded",
        flagged,
        "would be" if args.dry_run else "were",
    )

    total_queued = total_failed = 0
    cached = functools.partial(backfill_cached, current_epoch=CALCULATION_EPOCH)
    for label, walk in (("calculation cache", cached), ("job records", backfill_jobs)):
        counts = await walk(dry_run=args.dry_run, batch=args.batch)
        total_queued += counts.queued
        total_failed += counts.failed
        # Row counts and the record count on separate lines: one row can decompose into several
        # records.
        logger.info(
            "%s: %d row(s) seen = %d %s + %d skipped (no projector in this release, or a "
            "superseded calculation epoch) + "
            "%d unreadable by this release's projector",
            label,
            counts.seen,
            counts.queued,
            "would be queued" if args.dry_run else "queued",
            counts.skipped,
            counts.failed,
        )
        logger.info(
            "%s: those %d row(s) %s %d scientific record(s)",
            label,
            counts.queued,
            "would produce" if args.dry_run else "produced",
            counts.records,
        )
    if total_failed:
        # WARNING: unlike a skip this is a defect in this release that recurs every pass.
        # `outbox.project_payload` already logged each row with its traceback.
        logger.warning(
            "%d row(s) have a projector in this release that could not read them, counted above "
            "as unreadable and queued nowhere. Nothing is lost — neither source table is ever "
            "pruned, so a release that reads them re-runs this walk — but no pass will cover them "
            "until the projector changes. The calc refs are on the projection failures above.",
            total_failed,
        )
    if args.dry_run:
        logger.info("dry run: nothing was written. %d row(s) would be queued.", total_queued)
    return 0


def main(argv: list[str] | None = None) -> int:
    """Parse arguments and run the backfill."""
    parser = argparse.ArgumentParser(
        prog="python -m chemclaw.cli.backfill_publications",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="report what would be queued, write nothing"
    )
    parser.add_argument(
        "--requeue",
        action="store_true",
        help="also return publications that exhausted their attempts to the queue",
    )
    parser.add_argument(
        "--batch", type=int, default=500, help="rows read per round trip (default: 500)"
    )
    add_tenant_flags(parser, all_tenants=True)
    args = parser.parse_args(argv)
    configure_logging()
    try:
        statuses = asyncio.run(for_chosen_tenants(args, lambda _tenant: _run(args)))
    except TenantError as exc:
        return refusal(exc)
    return max(statuses.values())


if __name__ == "__main__":  # pragma: no cover - entry point
    raise SystemExit(main())

"""Closing a job's launch rows from inside the workflow that ran it.

A workflow that ends without writing a job record or a push-back to a session (a report that
failed, a memory-synthesis run, a cancelled queued call) would leave its `job_launches` rows open
until a reconcile found the run over. `close_launches_now` is the one call a workflow makes at its
end, and `close_launches_on_end` the wrapper a workflow's `run` goes through.

Replay: the activity is scheduled only behind `workflow.patched`, so a history recorded before it
existed replays unchanged. The activity raises when the database cannot be written, so the
activity's retry policy gets to try again; a workflow whose retries are spent only logs it, because
a failure to close never changes how the run ended (the read-time reconcile closes the row).
"""

import asyncio
from collections.abc import Awaitable
from datetime import timedelta
from typing import TypeVar

from pydantic import BaseModel, Field
from temporalio import activity, workflow
from temporalio.exceptions import ActivityError, is_cancelled_exception

with workflow.unsafe.imports_passed_through():
    from chemclaw.agent.job_launches import EndedState, close_launches_strict
    from chemclaw.core.config import settings
    from chemclaw.durable.publish import light_write_queue_wait_timeout
    from chemclaw.durable.registry import ActivityClass, durable_activity
    from chemclaw.durable.retry import retry_for

_T = TypeVar("_T")

#: The patch marker; changing it re-opens the replay question for every history that has it.
_PATCH = "close-job-launches"


class LaunchClosing(BaseModel):
    """The typed argument of `close_job_launches`: which job ended and how."""

    job_id: str = Field(min_length=1)
    state: EndedState


def own_run_id(job_id: str) -> str:
    """The run the calling activity belongs to when it is run `job_id`'s own, else `""`.

    The closers that run as activities of the job's workflow (`record_job`, the push-back activity,
    `close_job_launches`) name their run with it, so a late close of an earlier run cannot end a
    relaunch. An activity of another workflow (a child's) or code outside any activity gets `""`,
    which closes the job's open rows without naming a run.
    """
    try:
        info = activity.info()
    except RuntimeError:
        return ""
    return (info.workflow_run_id or "") if info.workflow_id == job_id else ""


@durable_activity("background", ActivityClass.IO)
@activity.defn
async def close_job_launches(closing: LaunchClosing) -> None:
    """End the open launches of the workflow's own run; a database failure raises, to be retried.

    See `agent.job_launches.close_launches_strict`.
    """
    await close_launches_strict(closing.job_id, closing.state, run_id=own_run_id(closing.job_id))


async def close_launches_now(state: EndedState) -> None:
    """Close this workflow's launches as `state`. Never raises, cancellation included.

    Named on the background queue, the only one that serves the activity, whichever queue the
    calling workflow runs on.
    """
    if not workflow.patched(_PATCH):
        return
    try:
        await workflow.execute_activity(
            close_job_launches,
            LaunchClosing(job_id=workflow.info().workflow_id, state=state),
            task_queue=settings.background_task_queue,
            start_to_close_timeout=timedelta(seconds=settings.job_record_timeout_seconds),
            schedule_to_start_timeout=light_write_queue_wait_timeout(),
            retry_policy=retry_for(close_job_launches),
        )
    except (ActivityError, asyncio.CancelledError):
        workflow.logger.warning("could not close the launches of %s", workflow.info().workflow_id)


async def close_launches_on_end(work: Awaitable[_T], *, on_success: bool) -> _T:
    """Await `work`, then close this workflow's launches as it ended.

    `on_success=False` for a workflow whose success already closes them with a guaranteed write (a
    job record); its failure and cancellation always do. `on_success=True` where the success write
    is best effort or absent: the close is idempotent and touches only rows still running.
    """
    try:
        result = await work
    except (Exception, asyncio.CancelledError) as exc:
        # Not `BaseException`: the SDK raises one into a workflow that is being evicted from the
        # worker's cache, and no activity may be scheduled while it unwinds.
        await close_launches_now("cancelled" if is_cancelled_exception(exc) else "failed")
        raise
    if on_success:
        await close_launches_now("completed")
    return result

"""A workflow that ends without a job record closes its launch rows itself.

The registry's closers cover a run that writes a job record or pushes to a session; these are the
ends that do neither: a report or tournament that fails, a memory-synthesis run (every end), a
queued call that is cancelled. Real workflows run on a local Temporal server with the real
`close_job_launches` activity and the registry on Postgres; only the work activities are scripted.
"""

import asyncio
import threading
from typing import Any

import pytest
from langchain_core.messages import HumanMessage
from temporalio import activity
from temporalio.client import Client, WorkflowFailureError
from temporalio.exceptions import ApplicationError
from temporalio.worker import Worker

from chemclaw.agent import job_launches
from chemclaw.agent.job_launches import PostgresJobLaunchStore
from chemclaw.agent.session_store import PostgresHistoryProvider, SessionOwnerStore
from chemclaw.connectors.queued_call import QueuedToolCall
from chemclaw.connectors.queued_workflow import QueuedToolWorkflow
from chemclaw.connectors.queues import interactive_queue
from chemclaw.core import db
from chemclaw.core.config import settings
from chemclaw.durable.hypothesis_tournament import HypothesisTournamentWorkflow, TournamentRequest
from chemclaw.durable.launch_close import close_job_launches
from chemclaw.durable.memory_jobs import CampaignSynthesisWorkflow, resolve_notes_per_run
from chemclaw.durable.notify import SessionEventInput
from chemclaw.durable.orchestrator import resolve_fan_out_limit
from chemclaw.durable.report_workflow import (
    DevelopmentReportWorkflow,
    ReportSectionWorkflow,
)
from chemclaw.retrieval.harness import ReportRequest, ReportSection
from tests.pg import migrated_db_or_skip
from tests.temporal_env import pydantic_client, start_local_env_or_skip

pytestmark = pytest.mark.usefixtures("leaves_no_conversations")


@pytest.fixture(autouse=True)
async def durable_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    """The registry on Postgres, as the worker process has it."""
    await migrated_db_or_skip()
    monkeypatch.setattr(job_launches, "job_launch_store", lambda: PostgresJobLaunchStore())


async def _open_launch(job_id: str) -> str:
    """A conversation with one open launch of `job_id` (run unknown, so any run may close it)."""
    session_id = f"closer-{job_id}"
    await SessionOwnerStore().record(session_id, "alice")
    await PostgresHistoryProvider().save_messages(session_id, [HumanMessage(content="hi")])
    await PostgresJobLaunchStore().register(job_id, session_id, "alice", "calc", "", "")
    return session_id


async def _state(job_id: str) -> str:
    async with db.connection(settings.postgres_dsn) as conn:
        cursor = await conn.execute("SELECT state FROM job_launches WHERE job_id = %s", (job_id,))
        row = await cursor.fetchone()
    assert row is not None
    return str(row[0])


async def _run(workflows: list[Any], activities: list[Any], body: Any) -> Any:
    """Run `body(client)` against a worker on the background queue serving `activities`."""
    env = await start_local_env_or_skip()
    async with env:
        client: Client = pydantic_client(env)
        async with Worker(
            client,
            task_queue=settings.background_task_queue,
            workflows=workflows,
            activities=[close_job_launches, *activities],
        ):
            return await body(client)


def _scripted(name: str, result: Any = None, *, fail: bool = False) -> Any:
    """An activity under `name` that answers `result` or fails without a retry."""

    @activity.defn(name=name)
    async def fake(*args: Any) -> Any:
        if fail:
            raise ApplicationError("scripted failure", non_retryable=True)
        return result

    return fake


async def test_a_failed_memory_synthesis_closes_its_launch_as_failed() -> None:
    """Nothing else would: the run writes no job record and pushes nothing."""
    job = "closer-memory-fail"
    await _open_launch(job)

    async def body(client: Client) -> None:
        with pytest.raises(WorkflowFailureError):
            await client.execute_workflow(
                CampaignSynthesisWorkflow.run, id=job, task_queue=settings.background_task_queue
            )

    await _run(
        [CampaignSynthesisWorkflow],
        [_scripted("build_campaign_notes_activity", fail=True)],
        body,
    )
    assert await _state(job) == "failed"


async def test_a_finished_memory_synthesis_closes_its_launch_as_completed() -> None:
    """A run that returns a list of note references is a success, not an unknown."""
    job = "closer-memory-ok"
    await _open_launch(job)

    async def body(client: Client) -> Any:
        return await client.execute_workflow(
            CampaignSynthesisWorkflow.run, id=job, task_queue=settings.background_task_queue
        )

    result = await _run(
        [CampaignSynthesisWorkflow],
        [
            _scripted("build_campaign_notes_activity", []),
            resolve_notes_per_run,
            resolve_fan_out_limit,
        ],
        body,
    )
    assert result == []
    assert await _state(job) == "completed"


async def test_a_report_that_fails_closes_its_launch_as_failed() -> None:
    """The report pushes to the session only on success; a failure used to leave the row open."""
    job = "closer-report-fail"
    await _open_launch(job)
    request = ReportRequest(
        title="t",
        requested_by="alice",
        sections=[ReportSection(heading="h", query="q", memory_layer="evidence")],
    )

    async def body(client: Client) -> None:
        with pytest.raises(WorkflowFailureError):
            await client.execute_workflow(
                DevelopmentReportWorkflow.run,
                request,
                id=job,
                task_queue=settings.background_task_queue,
            )

    await _run(
        [DevelopmentReportWorkflow, ReportSectionWorkflow],
        [
            _scripted("retrieve_section", fail=True),
            _scripted("record_report_note", fail=True),
            resolve_fan_out_limit,
        ],
        body,
    )
    assert await _state(job) == "failed"


async def test_a_hypothesis_tournament_that_fails_closes_its_launch_as_failed() -> None:
    """The tournament records itself only on success; a failure used to leave the row open."""
    job = "closer-tournament-fail"
    await _open_launch(job)

    async def body(client: Client) -> None:
        with pytest.raises(WorkflowFailureError):
            await client.execute_workflow(
                HypothesisTournamentWorkflow.run,
                TournamentRequest(question="why?", requested_by="alice"),
                id=job,
                task_queue=settings.background_task_queue,
            )

    await _run([HypothesisTournamentWorkflow], [_scripted("resolve_field_limits", fail=True)], body)
    assert await _state(job) == "failed"


async def test_a_cancelled_queued_call_closes_its_launch_as_cancelled() -> None:
    """The queued workflow caught `Exception` only, so a cancel left its launch open."""
    job = "closer-queued-cancel"
    session_id = await _open_launch(job)
    gate = threading.Event()
    notified: list[tuple[str, str]] = []

    @activity.defn(name="call_queued_tool")
    async def held(
        call: QueuedToolCall, actor: str = "", correlation_id: str = "", session_id: str = ""
    ) -> dict[str, Any]:
        while not gate.is_set():
            await asyncio.sleep(0.05)
        return {}

    @activity.defn(name="record_session_event_activity")
    async def sink(event: SessionEventInput) -> None:
        notified.append((event.session_id, event.kind))

    env = await start_local_env_or_skip()
    async with env:
        client = pydantic_client(env)
        async with (
            Worker(
                client,
                task_queue=interactive_queue("closer-probe"),
                workflows=[QueuedToolWorkflow],
                activities=[held],
            ),
            Worker(
                client,
                task_queue=settings.background_task_queue,
                activities=[close_job_launches, sink],
            ),
        ):
            call = QueuedToolCall(
                connector="closer-probe",
                tool="heavy",
                arguments={},
                call_timeout_seconds=30,
                queue_timeout_seconds=30,
            )
            handle = await client.start_workflow(
                QueuedToolWorkflow.run,
                call,
                id=job,
                task_queue=interactive_queue("closer-probe"),
            )
            await handle.signal(QueuedToolWorkflow.detach, session_id)
            await asyncio.sleep(0.5)
            await handle.cancel()
            with pytest.raises(WorkflowFailureError):
                await handle.result()
            gate.set()
    assert await _state(job) == "cancelled"
    assert (session_id, "job_failed") in notified, "the detached session was not told"

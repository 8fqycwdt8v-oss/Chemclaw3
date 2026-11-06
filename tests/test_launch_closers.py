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


class _FlakyStore(PostgresJobLaunchStore):
    """The real registry whose `close` fails its first `failures` calls, as a restart would."""

    def __init__(self, failures: int) -> None:
        super().__init__()
        self.failures = failures
        self.attempts = 0

    async def close(self, job_id: str, state: Any, run_id: str = "") -> int:
        self.attempts += 1
        if self.attempts <= self.failures:
            raise ConnectionError("the database restarted")
        return await super().close(job_id, state, run_id)


async def test_the_closing_activity_raises_when_the_database_cannot_be_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Swallowed inside the activity, a database blip could never reach the retry policy."""
    from temporalio.testing import ActivityEnvironment

    from chemclaw.durable.launch_close import LaunchClosing

    flaky = _FlakyStore(failures=1)
    monkeypatch.setattr(job_launches, "job_launch_store", lambda: flaky)
    with pytest.raises(ConnectionError):
        await ActivityEnvironment().run(
            close_job_launches, LaunchClosing(job_id="closer-raises", state="failed")
        )


async def test_a_close_that_fails_at_first_is_retried_until_the_row_is_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The close activity runs under its retry policy, so a short outage costs nothing."""
    job = "closer-retried"
    await _open_launch(job)
    flaky = _FlakyStore(failures=2)
    monkeypatch.setattr(job_launches, "job_launch_store", lambda: flaky)
    monkeypatch.setattr(settings, "io_retry_initial_seconds", 0.1)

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
    assert flaky.attempts == 3
    assert await _state(job) == "failed"


async def test_a_finished_report_closes_its_launch_without_relying_on_the_push_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The completion push is best effort; the workflow's own close on success is certain."""
    from chemclaw.durable import report_workflow
    from tests.conftest import FakeWriter
    from tests.test_report_workflow import _FakeRetriever

    job = "closer-report-ok"
    await _open_launch(job)
    monkeypatch.setattr(report_workflow, "default_retrievers", lambda: [_FakeRetriever()])
    monkeypatch.setattr(report_workflow, "default_writer", lambda: FakeWriter())
    request = ReportRequest(
        title="t",
        requested_by="alice",
        sections=[ReportSection(heading="Yield", query="yield trend", memory_layer="episodic")],
    )

    async def body(client: Client) -> None:
        await client.execute_workflow(
            DevelopmentReportWorkflow.run,
            request,
            id=job,
            task_queue=settings.background_task_queue,
        )

    await _run(
        [DevelopmentReportWorkflow, ReportSectionWorkflow],
        [
            report_workflow.retrieve_section,
            report_workflow.record_report_note,
            report_workflow.propose_report,
            resolve_fan_out_limit,
        ],
        body,
    )
    assert await _state(job) == "completed"


@pytest.mark.parametrize(
    ("module", "workflow_class", "request_type"),
    [
        ("chemclaw.durable.report_workflow", "DevelopmentReportWorkflow", ReportRequest),
        (
            "chemclaw.durable.hypothesis_tournament",
            "HypothesisTournamentWorkflow",
            TournamentRequest,
        ),
    ],
)
async def test_the_two_workflows_with_a_best_effort_success_write_close_on_success(
    monkeypatch: pytest.MonkeyPatch, module: str, workflow_class: str, request_type: Any
) -> None:
    """Their own success write (a push, a run record) can fail without failing the run."""
    import importlib

    mod = importlib.import_module(module)
    seen: list[bool] = []

    async def spy(work: Any, *, on_success: bool) -> None:
        seen.append(on_success)
        work.close()

    monkeypatch.setattr(mod, "close_launches_on_end", spy)
    instance = getattr(mod, workflow_class)()
    sample = (
        ReportRequest(
            title="t",
            requested_by="a",
            sections=[ReportSection(heading="h", query="q", memory_layer="evidence")],
        )
        if request_type is ReportRequest
        else TournamentRequest(question="q", requested_by="a")
    )
    await instance.run(sample)
    assert seen == [True]

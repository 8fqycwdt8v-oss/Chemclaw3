"""Every place a durable job is launched registers it for the conversation that asked.

The registry is only as good as its eight call sites (`agent/durable_tools.py` three times,
`connectors/jobs.py` fresh and rejoined, `connectors/queued.py`, `templates/registry.py` fresh and
rejoined), so each is driven through its public launcher with a fake Temporal client and the row it
leaves is read back from Postgres: which job, which kind, which run, whose conversation. A rejoin
of a run that is not running writes nothing.
"""

import uuid
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import pytest
from langchain_core.messages import HumanMessage
from temporalio.client import WorkflowExecutionStatus
from temporalio.exceptions import WorkflowAlreadyStartedError

import chemclaw.agent.durable_tools as durable_tools
from chemclaw.agent import job_launches
from chemclaw.agent.job_launches import PostgresJobLaunchStore
from chemclaw.agent.session_store import PostgresHistoryProvider, SessionOwnerStore
from chemclaw.connectors import queued as queued_module
from chemclaw.connectors.jobs import build_job_tool, job_workflow_id
from chemclaw.connectors.queued import queued_workflow_id
from chemclaw.core import db
from chemclaw.core.bounded import BoundedLru
from chemclaw.core.config import settings
from chemclaw.core.identity_context import reset_current_identity, set_current_identity
from chemclaw.core.session_context import reset_current_session_id, set_current_session_id
from chemclaw.retrieval.harness import ReportSection
from chemclaw.templates.registry import build_template_tool
from tests.pg import migrated_db_or_skip
from tests.test_connector_jobs import _SPEC, _alaunch
from tests.test_templates import _template

pytestmark = pytest.mark.usefixtures("leaves_no_conversations")


_ACTOR = "alice-sites"


class _Handle:
    """A workflow handle: the id, the run a fresh start created, and a scripted description."""

    def __init__(
        self,
        workflow_id: str,
        run_id: str,
        status: WorkflowExecutionStatus,
        *,
        fresh: bool,
    ) -> None:
        self.id = workflow_id
        self.result_run_id: str | None = run_id if fresh else None
        self._run_id = run_id
        self._status = status

    async def describe(self) -> Any:
        return SimpleNamespace(status=self._status, run_id=self._run_id)


class _Client:
    """A Temporal client that starts runs, or says the id is already taken."""

    def __init__(
        self, *, already: bool = False, status: WorkflowExecutionStatus | None = None
    ) -> None:
        self.already = already
        self.status = status or WorkflowExecutionStatus.RUNNING
        self.run_id = f"run-{uuid.uuid4().hex[:6]}"

    async def start_workflow(self, run: Any, *args: Any, **kwargs: Any) -> _Handle:
        if self.already:
            raise WorkflowAlreadyStartedError(str(kwargs["id"]), "Workflow")
        return _Handle(str(kwargs["id"]), self.run_id, self.status, fresh=True)

    def get_workflow_handle(self, workflow_id: str, **_kwargs: Any) -> _Handle:
        return _Handle(workflow_id, self.run_id, self.status, fresh=False)


@pytest.fixture
async def conversation(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    """A conversation Alice owns, on the durable registry, with her turn bound as the ambient."""
    await migrated_db_or_skip()
    session_id = f"sites-{uuid.uuid4().hex[:8]}"
    await SessionOwnerStore().record(session_id, _ACTOR)
    await PostgresHistoryProvider().save_messages(session_id, [HumanMessage(content="hi")])
    monkeypatch.setattr(job_launches, "job_launch_store", lambda: PostgresJobLaunchStore())
    monkeypatch.setattr(job_launches, "_CHECKED", BoundedLru(8))
    session = set_current_session_id(session_id)
    identity = set_current_identity(_ACTOR, frozenset())
    yield session_id
    reset_current_identity(identity)
    reset_current_session_id(session)


def _use(monkeypatch: pytest.MonkeyPatch, module: str, client: _Client) -> None:
    """Make `module`'s `connect()` return `client`."""

    async def _connect() -> _Client:
        return client

    monkeypatch.setattr(f"{module}.connect", _connect)


async def _launch_rows(session_id: str) -> list[tuple[str, str, str, str, str]]:
    """`(job_id, kind, run_id, actor, state)` of the conversation's launches."""
    async with db.connection(settings.postgres_dsn) as conn:
        cursor = await conn.execute(
            "SELECT job_id, kind, run_id, actor, state FROM job_launches WHERE session_id = %s "
            "ORDER BY started_at",
            (session_id,),
        )
        return [tuple(row) for row in await cursor.fetchall()]


async def test_a_development_report_is_registered_with_its_run(
    conversation: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The report launcher leaves a `report` row for the asking conversation."""
    client = _Client()
    _use(monkeypatch, "chemclaw.agent.durable_tools", client)
    sections = [ReportSection(heading="Route", query="what is known", memory_layer="evidence")]
    job_id = await durable_tools.request_development_report("Nitration route", sections)
    assert await _launch_rows(conversation) == [
        (job_id, "report", client.run_id, _ACTOR, "running")
    ]


async def test_a_report_that_was_already_started_writes_nothing(
    conversation: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The existing run is returned without announcing a start, so no row is added for it."""
    _use(monkeypatch, "chemclaw.agent.durable_tools", _Client(already=True))
    sections = [ReportSection(heading="Route", query="what is known", memory_layer="evidence")]
    await durable_tools.request_development_report("Nitration route", sections)
    assert await _launch_rows(conversation) == []


async def test_memory_synthesis_is_registered_with_its_run(
    conversation: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The memory-synthesis launcher leaves a `memory-synthesis` row."""
    client = _Client()
    _use(monkeypatch, "chemclaw.agent.durable_tools", client)
    job_id = await durable_tools.synthesize_memory("campaign", SimpleNamespace(tool_call_id="c"))  # type: ignore[arg-type]
    assert await _launch_rows(conversation) == [
        (job_id, "memory-synthesis", client.run_id, _ACTOR, "running")
    ]


async def test_a_hypothesis_tournament_is_registered_with_its_run(
    conversation: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The tournament launcher leaves a `hypotheses` row."""
    client = _Client()
    _use(monkeypatch, "chemclaw.agent.durable_tools", client)
    job_id = await durable_tools.rank_competing_hypotheses("Why does the yield drop?")
    assert await _launch_rows(conversation) == [
        (job_id, "hypotheses", client.run_id, _ACTOR, "running")
    ]


async def test_a_connector_job_is_registered_fresh_and_when_rejoined_while_running(
    conversation: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fresh start and a rejoin of a running run each leave the row, with the run's id."""
    tool = build_job_tool("calc", _SPEC)
    wanted = job_workflow_id("calc", "run_calculation", {"smiles": "CCO"})

    fresh = _Client()
    _use(monkeypatch, "chemclaw.connectors.jobs", fresh)
    assert await _alaunch(tool, smiles="CCO") == wanted
    assert await _launch_rows(conversation) == [
        (wanted, "run_calculation", fresh.run_id, _ACTOR, "running")
    ]

    rejoin = _Client(already=True)
    _use(monkeypatch, "chemclaw.connectors.jobs", rejoin)
    assert await _alaunch(tool, smiles="CCO") == wanted
    (row,) = await _launch_rows(conversation)
    assert row[2] == rejoin.run_id, "the rejoin did not register the run it joined"


async def test_a_connector_job_rejoined_after_it_ended_writes_nothing(
    conversation: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A finished run never emits the end that would close a row, so none is written."""
    _use(
        monkeypatch,
        "chemclaw.connectors.jobs",
        _Client(already=True, status=WorkflowExecutionStatus.COMPLETED),
    )
    await _alaunch(build_job_tool("calc", _SPEC), smiles="CCO")
    assert await _launch_rows(conversation) == []


async def test_a_template_run_is_registered_fresh_and_when_rejoined_while_running(
    conversation: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fresh and rejoined template launches both register under the `<family>:<name>` kind."""
    tool = build_template_tool(_template())
    monkeypatch.setattr("chemclaw.templates.registry.require_actor", lambda: _ACTOR)

    fresh = _Client()
    _use(monkeypatch, "chemclaw.templates.registry", fresh)
    job_id = await tool(params={})
    ((row_job, kind, run_id, actor, state),) = await _launch_rows(conversation)
    assert (row_job, run_id, actor, state) == (job_id, fresh.run_id, _ACTOR, "running")
    assert kind.endswith(":probe")

    rejoin = _Client(already=True)
    _use(monkeypatch, "chemclaw.templates.registry", rejoin)
    await tool(params={})
    ((_, _, run_id, _, _),) = await _launch_rows(conversation)
    assert run_id == rejoin.run_id


async def test_a_template_rejoined_after_it_ended_writes_nothing(
    conversation: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The not-still-running path leaves no row."""
    monkeypatch.setattr("chemclaw.templates.registry.require_actor", lambda: _ACTOR)
    _use(
        monkeypatch,
        "chemclaw.templates.registry",
        _Client(already=True, status=WorkflowExecutionStatus.FAILED),
    )
    await build_template_tool(_template())(params={})
    assert await _launch_rows(conversation) == []


async def test_a_queued_call_that_outlasts_the_wait_is_registered(
    conversation: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Detaching a queued call to a job leaves the row; a call that answered in time leaves none."""
    client = _Client()
    _use(monkeypatch, "chemclaw.connectors.queued", client)
    monkeypatch.setattr(queued_module, "require_actor", lambda: _ACTOR)

    async def _timeout(*args: Any, **kwargs: Any) -> Any:
        raise TimeoutError

    async def _detached(handle: Any, session_id: str) -> bool:
        return True

    monkeypatch.setattr(queued_module, "_wait_reporting", _timeout)
    monkeypatch.setattr(queued_module, "_detach", _detached)
    await queued_module.dispatch_queued(
        "calc", "heavy", {"smiles": "CCCC"}, inline_wait=0.01, call_timeout=10
    )
    ((job_id, kind, run_id, _, state),) = await _launch_rows(conversation)
    assert (kind, run_id, state) == ("heavy", client.run_id, "running")
    assert job_id == queued_workflow_id("calc", "heavy", {"smiles": "CCCC"})

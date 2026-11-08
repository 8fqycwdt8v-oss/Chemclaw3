"""The running-job registry: who launched what, where it ends, and the reconcile behind it.

The context-reading entry point (`register_launch`) is held against a recording store; everything
about rows (run identity, dedupe, the closers) runs on Postgres against the real schema (skipped
without a database, `tests/pg.py`).
"""

import asyncio
import dataclasses
import logging
from types import SimpleNamespace
from typing import Any

import psycopg
import pytest
from langchain_core.messages import HumanMessage
from temporalio.client import WorkflowExecutionStatus
from temporalio.testing import ActivityEnvironment

from chemclaw.agent import job_launches
from chemclaw.agent.job_launches import (
    NoLaunchStore,
    OpenRun,
    PostgresJobLaunchStore,
    RunOutcome,
    close_launches,
    reconcile,
    register_launch,
)
from chemclaw.agent.session_events import record_session_event
from chemclaw.agent.session_store import PostgresHistoryProvider, SessionOwnerStore
from chemclaw.core import db
from chemclaw.core.bounded import BoundedLru
from chemclaw.core.config import settings
from chemclaw.core.errors import SubsystemUnavailableError
from chemclaw.core.identity_context import reset_current_identity, set_current_identity
from chemclaw.core.plan_context import reset_current_plan_link, set_current_plan_link
from chemclaw.core.session_context import reset_current_session_id, set_current_session_id
from chemclaw.durable.notify import SessionEventInput, record_session_event_activity
from tests.pg import migrated_db_or_skip

pytestmark = pytest.mark.usefixtures("leaves_no_conversations")


_RUNNING = WorkflowExecutionStatus.RUNNING


class _RecordingStore:
    """A registry that remembers what it was asked, for the tests of the entry point alone."""

    def __init__(self) -> None:
        self.registered: list[tuple[Any, ...]] = []
        self.closed: list[tuple[Any, ...]] = []
        self.learned: list[tuple[str, str, str]] = []
        self.events: list[str] = []

    async def register(self, *args: Any) -> None:
        self.events.append("register")
        self.registered.append(args)

    async def learn_run(self, job_id: str, session_id: str, run_id: str) -> None:
        self.learned.append((job_id, session_id, run_id))

    async def close(self, *args: Any) -> int:
        self.closed.append(args)
        return 1


class _Handle:
    """A workflow handle as `register_launch` reads it: an id, a run id and a description."""

    def __init__(
        self,
        job_id: str,
        *,
        result_run_id: str | None = "run-1",
        status: WorkflowExecutionStatus | None = _RUNNING,
        run_id: str = "run-1",
        error: Exception | None = None,
    ) -> None:
        self.id = job_id
        self.result_run_id = result_run_id
        self.described = 0
        self.events: list[str] | None = None
        self._status = status
        self._run_id = run_id
        self._error = error

    async def describe(self) -> Any:
        self.described += 1
        if self.events is not None:
            self.events.append("describe")
        if self._error is not None:
            raise self._error
        return SimpleNamespace(status=self._status, run_id=self._run_id)


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> _RecordingStore:
    """A recording registry, installed as the one `register_launch` writes to."""
    fresh = _RecordingStore()
    monkeypatch.setattr(job_launches, "job_launch_store", lambda: fresh)
    return fresh


def _turn(session_id: str | None, actor: str | None, plan_step: str = "") -> Any:
    """Bind a turn's ambient session, actor and plan step; returns the undo."""
    session = set_current_session_id(session_id)
    identity = set_current_identity(actor or "", frozenset()) if actor is not None else None
    plan = set_current_plan_link(plan_step, "h")

    def undo() -> None:
        reset_current_plan_link(plan)
        if identity is not None:
            reset_current_identity(identity)
        reset_current_session_id(session)

    return undo


async def test_a_launch_is_attributed_to_the_turns_session_actor_plan_step_and_run(
    store: _RecordingStore,
) -> None:
    """The row names whose turn started the job, in which conversation, for which plan step."""
    undo = _turn("s-1", "alice", "screen bases")
    try:
        await register_launch(_Handle("job-1"), "calc")
    finally:
        undo()
    assert store.registered == [("job-1", "s-1", "alice", "calc", "screen bases", "run-1")]


async def test_nothing_is_written_without_a_session_an_actor_or_a_job(
    store: _RecordingStore,
) -> None:
    """A launch outside a turn has no conversation to attribute to."""
    for session_id, actor, job_id in (
        (None, "alice", "job-1"),
        ("s-1", None, "job-1"),
        ("s-1", "alice", ""),
    ):
        undo = _turn(session_id, actor)
        try:
            await register_launch(_Handle(job_id), "calc")
        finally:
            undo()
    assert store.registered == []


async def test_a_process_with_no_session_database_writes_and_probes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no database to name there is nothing to list, so nothing is kept or asked."""
    job_launches.job_launch_store.cache_clear()
    monkeypatch.setattr(settings, "session_store_dsn", "")
    monkeypatch.setattr(settings, "postgres_dsn", "")
    try:
        assert isinstance(job_launches.job_launch_store(), NoLaunchStore)
        handle = _Handle("job-1")
        undo = _turn("s-1", "alice")
        try:
            await register_launch(handle, "calc")
        finally:
            undo()
        assert handle.described == 0, "a registry nobody reads cost a Temporal call"
        assert await close_launches("job-1", "completed") == 0
    finally:
        job_launches.job_launch_store.cache_clear()


async def test_a_worker_on_the_in_process_session_store_still_gets_the_durable_registry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`CHEMCLAW_SESSION_STORE=memory` is the shipped default and says nothing about Postgres.

    A worker's push-backs and job records go to the database whatever the store kind, so its
    closers must too; keyed on the kind, they would silently never close a row.
    """
    job_launches.job_launch_store.cache_clear()
    monkeypatch.setattr(settings, "session_store", "memory")
    monkeypatch.setattr(settings, "postgres_dsn", "postgresql://u:p@db.invalid/x")
    monkeypatch.setattr(settings, "session_store_dsn", "")
    try:
        assert isinstance(job_launches.job_launch_store(), job_launches.PostgresJobLaunchStore)
    finally:
        job_launches.job_launch_store.cache_clear()


async def test_a_registry_that_cannot_be_written_does_not_fail_the_launch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The bookkeeping costs a sidebar glyph, never the calculation."""

    class _Broken:
        async def register(self, *args: Any) -> None:
            raise ConnectionError("down")

        async def close(self, *args: Any) -> int:
            raise ConnectionError("down")

    monkeypatch.setattr(job_launches, "job_launch_store", lambda: _Broken())
    undo = _turn("s-1", "alice")
    try:
        await register_launch(_Handle("job-1"), "calc")  # does not raise
    finally:
        undo()
    assert await close_launches("job-1", "completed") == 0


async def test_a_rejoined_run_learns_its_run_id_from_the_description(
    store: _RecordingStore,
) -> None:
    """A handle fetched by id carries no run id; the registry asks for it."""
    handle = _Handle("job-1", result_run_id=None, run_id="run-7")
    handle.events = store.events
    undo = _turn("s-1", "alice")
    try:
        await register_launch(handle, "calc")
    finally:
        undo()
    assert store.registered[0][-1] == "", "the insert waited for a Temporal call"
    assert store.events == ["register", "describe"], "the row must exist before Temporal is asked"
    assert store.learned == [("job-1", "s-1", "run-7")]


async def test_a_run_found_over_at_registration_is_closed_on_the_spot(
    store: _RecordingStore,
) -> None:
    """The run ended before its row existed, so no closer had anything to close."""
    undo = _turn("s-1", "alice")
    try:
        await register_launch(
            _Handle("job-1", status=WorkflowExecutionStatus.COMPLETED, run_id="run-1"), "calc"
        )
        await register_launch(
            _Handle("job-2", status=WorkflowExecutionStatus.TIMED_OUT, run_id="run-2"), "calc"
        )
    finally:
        undo()
    assert store.closed == [("job-1", "completed", "run-1"), ("job-2", "failed", "run-2")]


async def test_a_run_that_cannot_be_described_is_registered_and_left_open(
    store: _RecordingStore,
) -> None:
    """Temporal being slow or down costs the probe, never the row."""
    undo = _turn("s-1", "alice")
    try:
        await register_launch(_Handle("job-1", error=ConnectionError("down")), "calc")
    finally:
        undo()
    assert len(store.registered) == 1 and store.closed == []


class _Answers:
    """Scripted `status_of`: a run key to an outcome or an exception, counting asks."""

    def __init__(self, answers: dict[str, Any]) -> None:
        self.answers = answers
        self.asked: list[tuple[str, str]] = []

    async def __call__(self, job_id: str, run_id: str) -> RunOutcome:
        self.asked.append((job_id, run_id))
        answer = self.answers[job_id]
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, float):
            await asyncio.sleep(answer)
            return RunOutcome(None, run_id)
        return answer  # type: ignore[no-any-return]


@pytest.fixture
def fresh_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    """An empty memory of what reconcile asked, and room for a pass of many runs."""
    monkeypatch.setattr(job_launches, "_CHECKED", BoundedLru(64))
    monkeypatch.setattr(settings, "launch_reconcile_max_per_pass", 99)


async def test_reconcile_closes_what_temporal_says_ended_and_leaves_the_rest(
    store: _RecordingStore, fresh_checks: None
) -> None:
    """Each ended outcome closes its run; open, unreachable and unreadable ones stay open."""
    status_of = _Answers(
        {
            "done": RunOutcome("completed", "r"),
            "failed": RunOutcome("failed", "r"),
            "stopped": RunOutcome("cancelled", "r"),
            "gone": RunOutcome("unknown", ""),
            "going": RunOutcome(None, "r"),
            "down": SubsystemUnavailableError("broker unreachable"),
            "odd": ValueError("an arbitrary error is not 'no such job'"),
        }
    )
    runs = [OpenRun(job_id, "r") for job_id in status_of.answers]

    closed = await reconcile(runs, status_of)

    assert {run.job_id: state for run, state in closed.items()} == {
        "done": "completed",
        "failed": "failed",
        "stopped": "cancelled",
        "gone": "unknown",
    }
    assert sorted(store.closed) == sorted(
        [
            ("done", "completed", "r"),
            ("failed", "failed", "r"),
            ("stopped", "cancelled", "r"),
            ("gone", "unknown", "r"),
        ]
    )


async def test_an_unexpected_error_is_logged_but_a_slow_or_down_broker_is_not(
    store: _RecordingStore, fresh_checks: None, caplog: pytest.LogCaptureFixture
) -> None:
    """Both leave the row open; only a failure nobody expected is a warning."""
    caplog.set_level(logging.DEBUG, logger=job_launches.logger.name)
    status_of = _Answers({"down": SubsystemUnavailableError("x"), "odd": RuntimeError("boom")})
    await reconcile([OpenRun("down", "r"), OpenRun("odd", "r")], status_of)
    warned = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warned) == 1 and "odd" in warned[0]
    assert store.closed == []


async def test_a_slow_broker_leaves_rows_open_and_the_pass_costs_one_timeout(
    store: _RecordingStore, fresh_checks: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Many runs asked at once, none answering: the pass ends at the timeout, not at their sum."""
    monkeypatch.setattr(settings, "launch_reconcile_timeout_seconds", 0.2)
    status_of = _Answers({f"slow-{n}": 30.0 for n in range(8)})
    started = asyncio.get_running_loop().time()
    closed = await reconcile([OpenRun(f"slow-{n}", "r") for n in range(8)], status_of)
    elapsed = asyncio.get_running_loop().time() - started
    assert closed == {} and store.closed == []
    assert len(status_of.asked) == 8
    assert elapsed < 1.0, f"eight slow asks took {elapsed:.2f}s: they ran one after the other"


async def test_reconcile_asks_about_a_run_at_most_once_per_interval_and_a_bounded_number(
    store: _RecordingStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A polled endpoint cannot turn into a Temporal describe per job per read."""
    monkeypatch.setattr(job_launches, "_CHECKED", BoundedLru(64))
    status_of = _Answers(
        {f"j-{n}": RunOutcome(None, "r") for n in range(settings.launch_reconcile_max_per_pass + 3)}
    )
    runs = [OpenRun(job_id, "r") for job_id in status_of.answers]
    limit = settings.launch_reconcile_max_per_pass
    clock = [1000.0]
    await reconcile(runs, status_of, clock=lambda: clock[0])
    assert len(status_of.asked) == limit

    status_of.asked.clear()
    clock[0] += 1.0
    await reconcile(runs, status_of, clock=lambda: clock[0])
    assert {job for job, _ in status_of.asked} == {run.job_id for run in runs[limit:]}, (
        "the second pass re-asked runs it had just asked about"
    )

    status_of.asked.clear()
    clock[0] += settings.launch_reconcile_interval_seconds
    await reconcile(runs[:1], status_of, clock=lambda: clock[0])
    assert status_of.asked == [(runs[0].job_id, "r")]


async def test_the_reconcile_interval_follows_the_setting(
    store: _RecordingStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A shorter `launch_reconcile_interval_seconds` lets the same run be asked again sooner."""
    monkeypatch.setattr(job_launches, "_CHECKED", BoundedLru(64))
    monkeypatch.setattr(settings, "launch_reconcile_interval_seconds", 5.0)
    status_of = _Answers({"j-0": RunOutcome(None, "r")})
    runs = [OpenRun("j-0", "r")]
    clock = [1000.0]
    await reconcile(runs, status_of, clock=lambda: clock[0])
    clock[0] += 4.0
    await reconcile(runs, status_of, clock=lambda: clock[0])
    assert len(status_of.asked) == 1, "asked again inside the configured interval"
    clock[0] += 1.0
    await reconcile(runs, status_of, clock=lambda: clock[0])
    assert len(status_of.asked) == 2, "not asked again once the configured interval passed"


def test_the_memory_of_asked_runs_is_sized_by_the_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(job_launches, "_CHECKED", None)
    monkeypatch.setattr(settings, "launch_checked_runs_max", 2)
    memory = job_launches._checked()
    for n in range(5):
        memory.put(OpenRun(f"j-{n}", "r"), 0.0)
    assert len(memory) == 2


# --- The durable store, against the real schema ---------------------------------------------


async def _session(session_id: str, owner: str) -> None:
    """A conversation that exists (a launch has a foreign key to its ownership row)."""
    await SessionOwnerStore().record(session_id, owner)
    await PostgresHistoryProvider().save_messages(session_id, [HumanMessage(content="hi")])


async def _rows(job_id: str) -> list[tuple[Any, ...]]:
    async with db.connection(settings.postgres_dsn) as conn:
        cursor = await conn.execute(
            "SELECT session_id, actor, state, ended_at IS NULL FROM job_launches "
            "WHERE job_id = %s ORDER BY session_id",
            (job_id,),
        )
        return list(await cursor.fetchall())


async def test_the_durable_registry_writes_only_for_a_conversation_it_knows() -> None:
    """A launch from a session with no ownership row writes nothing and fails nothing."""
    await migrated_db_or_skip()
    pg = PostgresJobLaunchStore()
    await pg.register("pg-job-unknown", "no-such-session", "alice", "calc", "")
    assert await _rows("pg-job-unknown") == []


async def test_the_durable_registry_dedupes_a_shared_run_and_closes_it_for_every_requester() -> (
    None
):
    """One (job, session) pair is one row; another conversation has its own; a close ends both."""
    await migrated_db_or_skip()
    await _session("pg-s-a", "alice")
    await _session("pg-s-b", "bob")
    pg = PostgresJobLaunchStore()
    await pg.register("pg-job-shared", "pg-s-a", "alice", "calc", "step one")
    await pg.register("pg-job-shared", "pg-s-a", "alice", "calc", "step one")
    await pg.register("pg-job-shared", "pg-s-b", "bob", "calc", "")

    assert await _rows("pg-job-shared") == [
        ("pg-s-a", "alice", "running", True),
        ("pg-s-b", "bob", "running", True),
    ]
    assert await pg.close("pg-job-shared", "completed") == 2
    assert await pg.close("pg-job-shared", "failed") == 0, "a closed launch is closed once"
    assert await _rows("pg-job-shared") == [
        ("pg-s-a", "alice", "completed", False),
        ("pg-s-b", "bob", "completed", False),
    ]

    await pg.register("pg-job-shared", "pg-s-a", "alice", "calc", "")
    assert (await _rows("pg-job-shared"))[0] == ("pg-s-a", "alice", "running", True)


async def test_a_job_outcome_pushed_to_a_session_closes_the_launches_of_that_job(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`record_session_event` of `job_completed`/`job_failed` ends every launch of the job."""
    await migrated_db_or_skip()
    await _session("pg-s-c", "alice")
    await _session("pg-s-d", "bob")
    pg = PostgresJobLaunchStore()
    monkeypatch.setattr(job_launches, "job_launch_store", lambda: pg)
    for job_id, kind, state in (
        ("pg-job-ok", "job_completed", "completed"),
        ("pg-job-bad", "job_failed", "failed"),
    ):
        await pg.register(job_id, "pg-s-c", "alice", "calc", "")
        await pg.register(job_id, "pg-s-d", "bob", "calc", "")
        await record_session_event("pg-s-c", kind, {"job_id": job_id})
        assert {row[2] for row in await _rows(job_id)} == {state}
    # Any other kind of push says nothing about a job ending.
    await pg.register("pg-job-open", "pg-s-c", "alice", "calc", "")
    await record_session_event("pg-s-c", "exhibit", {"job_id": "pg-job-open"})
    assert (await _rows("pg-job-open"))[0][2] == "running"


async def test_the_job_record_activity_ends_the_launches_with_the_runs_outcome(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`record_job` is where every wrapper workflow ends; a cancelled run reads `cancelled`."""
    from chemclaw.durable import job_record
    from chemclaw.durable.job_record import JobRecord, NullJobRecordSink

    await migrated_db_or_skip()
    await _session("pg-s-e", "alice")
    pg = PostgresJobLaunchStore()
    monkeypatch.setattr(job_launches, "job_launch_store", lambda: pg)
    monkeypatch.setattr(job_record, "default_job_record_sink", lambda: NullJobRecordSink())
    for job_id, record_state, expected in (
        ("pg-rec-ok", "completed", "completed"),
        ("pg-rec-bad", "failed", "failed"),
        ("pg-rec-off", "cancelled", "cancelled"),
    ):
        await pg.register(job_id, "pg-s-e", "alice", "calc", "")
        await job_record.record_job(
            JobRecord(
                job_id=job_id,
                connector="c",
                job="j",
                requested_by="alice",
                state=record_state,
            )
        )
        assert (await _rows(job_id))[0][2] == expected


async def test_the_table_refuses_an_open_row_with_an_end_time() -> None:
    """The table's own check: an open row has no end and an ended row has one."""
    await migrated_db_or_skip()
    await _session("pg-s-f", "alice")
    pg = PostgresJobLaunchStore()
    await pg.register("pg-job-check", "pg-s-f", "alice", "calc", "")
    async with db.connection(settings.postgres_dsn) as conn:
        with pytest.raises(psycopg.errors.CheckViolation, match="job_launches_open_has_no_end"):
            await conn.execute(
                "UPDATE job_launches SET ended_at = now() WHERE job_id = 'pg-job-check'"
            )


def _in_run(job_id: str, run_id: str) -> ActivityEnvironment:
    """An activity context of workflow `job_id`'s run `run_id`, as a closer sees its own run."""
    env = ActivityEnvironment()
    env.info = dataclasses.replace(env.info, workflow_id=job_id, workflow_run_id=run_id)
    return env


async def _states(job_id: str) -> dict[str, str]:
    """`{session_id: state}` of a job's rows."""
    return {row[0]: row[2] for row in await _rows(job_id)}


@pytest.fixture
async def pg(monkeypatch: pytest.MonkeyPatch) -> PostgresJobLaunchStore:
    """The durable registry, installed as the process's own."""
    await migrated_db_or_skip()
    durable = PostgresJobLaunchStore()
    monkeypatch.setattr(job_launches, "job_launch_store", lambda: durable)
    monkeypatch.setattr(job_launches, "_CHECKED", BoundedLru(64))
    return durable


async def test_a_relaunch_behind_a_row_nothing_closed_is_a_new_start(
    pg: PostgresJobLaunchStore,
) -> None:
    """The earlier run was never closed; the same id starts again.

    The row is refreshed, so the stream (which follows `seq`) announces a start, and the same run
    registering twice is not one.
    """
    await _session("pg-s-relaunch", "alice")
    await pg.register("pg-job-relaunch", "pg-s-relaunch", "alice", "calc", "", "run-1")
    async with db.connection(settings.postgres_dsn) as conn:
        await conn.execute(
            "UPDATE job_launches SET started_at = now() - interval '1 hour' WHERE job_id = %s",
            ("pg-job-relaunch",),
        )
        await conn.commit()
    first = await _full_row("pg-job-relaunch")

    await pg.register("pg-job-relaunch", "pg-s-relaunch", "alice", "calc", "", "run-1")
    assert await _full_row("pg-job-relaunch") == first, "the same run registering again changed it"

    await pg.register("pg-job-relaunch", "pg-s-relaunch", "bob", "screen", "step 2", "run-2")
    second = await _full_row("pg-job-relaunch")
    assert second["run_id"] == "run-2" and second["state"] == "running"
    assert second["seq"] > first["seq"], "no new seq, so the stream never saw a start"
    assert second["started_at"] > first["started_at"]
    assert (second["actor"], second["kind"], second["plan_step"]) == ("bob", "screen", "step 2")


async def test_a_late_close_of_an_earlier_run_does_not_end_the_relaunch(
    pg: PostgresJobLaunchStore,
) -> None:
    """Run 1's closers, arriving after run 2 registered, close nothing; run 2's own close does."""
    await _session("pg-s-late", "alice")
    await pg.register("pg-job-late", "pg-s-late", "alice", "calc", "", "run-1")
    await pg.register("pg-job-late", "pg-s-late", "alice", "calc", "", "run-2")

    assert await pg.close("pg-job-late", "failed", "run-1") == 0
    assert await _states("pg-job-late") == {"pg-s-late": "running"}
    assert await pg.close("pg-job-late", "completed", "run-2") == 1
    assert await _states("pg-job-late") == {"pg-s-late": "completed"}


async def test_a_close_that_names_no_run_and_a_row_that_knows_none_close_as_before(
    pg: PostgresJobLaunchStore,
) -> None:
    """The two documented fallbacks: the operator's cancel, and a registrant Temporal never told."""
    await _session("pg-s-fallback", "alice")
    await pg.register("pg-job-fb-a", "pg-s-fallback", "alice", "calc", "", "run-1")
    await pg.register("pg-job-fb-b", "pg-s-fallback", "alice", "calc", "", "")
    assert await pg.close("pg-job-fb-a", "cancelled", "") == 1
    assert await pg.close("pg-job-fb-b", "failed", "run-9") == 1


async def test_each_closer_names_its_own_run_so_a_late_one_cannot_end_a_relaunch(
    pg: PostgresJobLaunchStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The job record, the push-back writer and the reconcile leave run 2 open when run 1 is late.

    Each closes it when run 2 reports its own end.
    """
    from chemclaw.durable import job_record
    from chemclaw.durable.job_record import JobRecord, NullJobRecordSink

    monkeypatch.setattr(job_record, "default_job_record_sink", lambda: NullJobRecordSink())
    await _session("pg-s-closers", "alice")
    job = "pg-job-closers"
    record = JobRecord(job_id=job, connector="c", job="j", requested_by="alice", state="failed")

    await pg.register(job, "pg-s-closers", "alice", "calc", "", "run-2")
    await _in_run(job, "run-1").run(job_record.record_job, record)
    await _in_run(job, "run-1").run(
        record_session_event_activity,
        SessionEventInput(session_id="pg-s-closers", kind="job_failed", payload={"job_id": job}),
    )
    await reconcile([OpenRun(job, "run-1")], _Answers({job: RunOutcome("failed", "run-1")}))
    assert await _states(job) == {"pg-s-closers": "running"}

    await _in_run(job, "run-2").run(job_record.record_job, record)
    assert await _states(job) == {"pg-s-closers": "failed"}

    await pg.register(job, "pg-s-closers", "alice", "calc", "", "run-3")
    await _in_run(job, "run-3").run(
        record_session_event_activity,
        SessionEventInput(session_id="pg-s-closers", kind="job_completed", payload={"job_id": job}),
    )
    assert await _states(job) == {"pg-s-closers": "completed"}

    await pg.register(job, "pg-s-closers", "alice", "calc", "", "run-4")
    await reconcile([OpenRun(job, "run-4")], _Answers({job: RunOutcome("cancelled", "run-4")}))
    assert await _states(job) == {"pg-s-closers": "cancelled"}


async def test_every_closer_ends_a_shared_run_in_every_conversation(
    pg: PostgresJobLaunchStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One run, two requesting conversations: whichever closer fires, both rows end."""
    from chemclaw.durable import job_record
    from chemclaw.durable.job_record import JobRecord, NullJobRecordSink

    monkeypatch.setattr(job_record, "default_job_record_sink", lambda: NullJobRecordSink())
    await _session("pg-s-multi-a", "alice")
    await _session("pg-s-multi-b", "bob")

    async def both(job: str) -> None:
        await pg.register(job, "pg-s-multi-a", "alice", "calc", "", "run-1")
        await pg.register(job, "pg-s-multi-b", "bob", "calc", "", "run-1")

    await both("pg-multi-record")
    await job_record.record_job(
        JobRecord(job_id="pg-multi-record", connector="c", job="j", requested_by="a")
    )
    await both("pg-multi-push")
    await record_session_event("pg-s-multi-a", "job_completed", {"job_id": "pg-multi-push"})
    await both("pg-multi-reconcile")
    await reconcile(
        [OpenRun("pg-multi-reconcile", "run-1")],
        _Answers({"pg-multi-reconcile": RunOutcome("completed", "run-1")}),
    )
    for job in ("pg-multi-record", "pg-multi-push", "pg-multi-reconcile"):
        assert set((await _states(job)).values()) == {"completed"}, job


async def test_the_push_back_writer_closes_on_the_database_it_was_given(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`record_session_event(dsn=…)` writes its row there and closes the launch there too."""
    await migrated_db_or_skip()
    await _session("pg-s-dsn", "alice")
    await PostgresJobLaunchStore().register("pg-job-dsn", "pg-s-dsn", "alice", "calc", "", "run-1")

    def _not_the_default() -> None:
        raise AssertionError("the close went to the process's own registry, not the given dsn")

    monkeypatch.setattr(job_launches, "job_launch_store", _not_the_default)
    await record_session_event(
        "pg-s-dsn", "job_completed", {"job_id": "pg-job-dsn"}, dsn=settings.postgres_dsn
    )
    assert await _states("pg-job-dsn") == {"pg-s-dsn": "completed"}


async def test_a_launch_that_finished_before_its_row_existed_is_closed_by_registering(
    pg: PostgresJobLaunchStore,
) -> None:
    """The register-after-finish race: the run's closers ran first and found no row.

    The probe after the insert sees the run is over and closes it; a run still going stays open.
    """
    await _session("pg-s-race", "alice")
    undo = _turn("pg-s-race", "alice")
    try:
        done = _Handle("pg-job-race-done", status=WorkflowExecutionStatus.COMPLETED)
        going = _Handle("pg-job-race-going")
        await register_launch(done, "calc")
        await register_launch(going, "calc")
    finally:
        undo()
    assert await _states("pg-job-race-done") == {"pg-s-race": "completed"}
    assert await _states("pg-job-race-going") == {"pg-s-race": "running"}


async def test_reconcile_asks_only_about_runs_open_past_the_grace_period(
    pg: PostgresJobLaunchStore,
) -> None:
    """A fresh row belongs to a wrapper that is about to write its own record: not asked about."""
    from chemclaw.agent.activity import ActivityReader, reconcile_open_launches

    await _session("pg-s-grace", "alice")
    await pg.register("pg-job-fresh", "pg-s-grace", "alice", "calc", "", "run-1")
    await pg.register("pg-job-old", "pg-s-grace", "alice", "calc", "", "run-1")
    async with db.connection(settings.postgres_dsn) as conn:
        await conn.execute(
            "UPDATE job_launches SET started_at = now() - interval '10 minutes' "
            "WHERE job_id = 'pg-job-old'"
        )
        await conn.commit()
    status_of = _Answers(
        {"pg-job-fresh": RunOutcome("failed", "run-1"), "pg-job-old": RunOutcome("failed", "run-1")}
    )

    assert await reconcile_open_launches(ActivityReader(), "alice", status_of) == 1

    assert status_of.asked == [("pg-job-old", "run-1")]
    assert await _states("pg-job-fresh") == {"pg-s-grace": "running"}
    assert await _states("pg-job-old") == {"pg-s-grace": "failed"}


async def test_another_persons_launches_are_not_asked_about(pg: PostgresJobLaunchStore) -> None:
    """The caller's reconcile reaches their own conversations' runs and nobody else's."""
    from chemclaw.agent.activity import ActivityReader, reconcile_open_launches

    await _session("pg-s-theirs", "bob")
    await pg.register("pg-job-theirs", "pg-s-theirs", "bob", "calc", "", "run-1")
    async with db.connection(settings.postgres_dsn) as conn:
        await conn.execute(
            "UPDATE job_launches SET started_at = now() - interval '1 hour' "
            "WHERE job_id = 'pg-job-theirs'"
        )
        await conn.commit()
    status_of = _Answers({"pg-job-theirs": RunOutcome("failed", "run-1")})
    assert await reconcile_open_launches(ActivityReader(), "alice", status_of) == 0
    assert status_of.asked == []


async def _full_row(job_id: str) -> dict[str, Any]:
    async with db.connection(settings.postgres_dsn) as conn:
        cursor = await conn.execute(
            "SELECT run_id, state, seq, started_at, actor, kind, plan_step, ended_at "
            "FROM job_launches WHERE job_id = %s",
            (job_id,),
        )
        row = await cursor.fetchone()
    assert row is not None
    keys = ("run_id", "state", "seq", "started_at", "actor", "kind", "plan_step", "ended_at")
    return dict(zip(keys, row, strict=True))


# --- one mapping, one narrow closer type, a closer that can be retried --------------------------


@pytest.mark.parametrize(
    ("recorded", "expected"),
    [
        ("completed", "completed"),
        ("cancelled", "cancelled"),
        ("failed", "failed"),
        ("a state a later build invents", "failed"),
        ("", "failed"),
    ],
)
def test_a_finished_records_state_reads_one_way_everywhere(recorded: str, expected: str) -> None:
    """A record exists only for a run that ended, so nothing it says leaves the run open."""
    assert job_launches.ended_state_of_record(recorded) == expected


def test_a_closer_cannot_be_asked_to_write_running() -> None:
    """`running` with an end time violates the table's check; the closers' type excludes it."""
    from typing import get_args

    assert "running" not in get_args(job_launches.EndedState)
    every = {value for arm in get_args(job_launches.LaunchState) for value in get_args(arm)}
    assert every == {"running", *get_args(job_launches.EndedState)}


async def test_the_strict_close_raises_where_the_best_effort_one_swallows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A retrying caller needs the failure; a caller whose job has finished must not get one."""

    class _Down:
        async def close(self, *args: Any) -> int:
            raise ConnectionError("down")

    monkeypatch.setattr(job_launches, "job_launch_store", lambda: _Down())
    with pytest.raises(ConnectionError):
        await job_launches.close_launches_strict("job-1", "failed")
    assert await close_launches("job-1", "failed") == 0


def test_the_memory_of_asked_runs_holds_more_than_a_reconcile_pass_can_open() -> None:
    """Evicting a run before its interval is up would re-describe it on every read."""
    assert settings.launch_checked_runs_max > 100 * settings.activity_open_runs_max

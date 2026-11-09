"""`GET /activity` and the user event stream `GET /events`, over the real schema.

What these routes promise is about SQL and about whose rows a statement may touch, so they run on
Postgres (skipped without it, `tests/pg.py`): a person sees the conversations they own or were let
into and nothing else, the stream reads without consuming (the model's own claim of the same rows is
untouched), and a cursor resumes it.
"""

import asyncio
import json
import uuid
from collections.abc import AsyncIterator, Iterator, MutableMapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import httpx
import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from langchain_core.messages import HumanMessage

from chemclaw.agent import activity as activity_module
from chemclaw.agent import job_launches, projects
from chemclaw.agent.activity import ActivityReader, Changes, changes_page, cursor_floor_span
from chemclaw.agent.job_launches import PostgresJobLaunchStore, RunOutcome
from chemclaw.agent.session_events import claim_unconsumed, record_session_event
from chemclaw.agent.session_members import SessionMemberStore, session_member_store
from chemclaw.agent.session_queue import SessionTurnQueue
from chemclaw.agent.session_store import (
    PostgresHistoryProvider,
    SessionOwnerStore,
    SessionTurnClaims,
)
from chemclaw.api import app as front_door
from chemclaw.api.app import create_app
from chemclaw.api.auth import Principal, require_principal
from chemclaw.api.rate_limit import reset_limiter
from chemclaw.api.routes import activity as routes_activity
from chemclaw.api.routes import streams as routes_streams
from chemclaw.api.routes.activity import (
    _window,
    format_cursor,
    parse_cursor,
    resume_position,
    start_cursor,
    user_event_frames,
)
from chemclaw.core import db
from chemclaw.core.bounded import BoundedLru
from chemclaw.core.config import settings
from chemclaw.durable.connector_job import ConnectorJobInput, ConnectorJobResult, job_record_for
from chemclaw.durable.job_record import JobRecord
from chemclaw.durable.job_record_store import PostgresJobRecordSink
from chemclaw.durable.template_job import TemplateRunInput, run_summary, template_job_record
from chemclaw.templates.manifest import Template
from tests.pg import migrated_db_or_skip
from tests.served import ServerThread

pytestmark = pytest.mark.usefixtures("leaves_no_conversations")


_RUN = uuid.uuid4().hex[:8]
_ALICE = Principal(oid=f"alice-act-{_RUN}", upn="alice@corp", roles=frozenset())
_BOB = Principal(oid=f"bob-act-{_RUN}", upn="bob@corp", roles=frozenset())
_CAROL = Principal(oid=f"carol-act-{_RUN}", upn="carol@corp", roles=frozenset())


def _no_connectors(_profile: str | None = None) -> list[Any]:
    """No connectors: these routes never run a turn, and dialling a fleet would be a hang."""
    return []


@pytest.fixture
def durable(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Process-wide stores on Postgres, as a durable deployment has them, and cleared after."""
    monkeypatch.setattr(settings, "session_store", "postgres")
    for factory in (session_member_store, job_launches.job_launch_store, projects.project_store):
        factory.cache_clear()
    monkeypatch.setattr(job_launches, "_CHECKED", BoundedLru(64))
    yield
    for factory in (session_member_store, job_launches.job_launch_store, projects.project_store):
        factory.cache_clear()


def _app() -> FastAPI:
    """The front door over the real session store; nothing here posts a message."""
    return create_app(
        owner_store=SessionOwnerStore(),
        turn_claims=SessionTurnClaims(),
        connector_factory=_no_connectors,
        graph_factory=lambda *args, **kwargs: None,
    )


def _client(app: FastAPI, principal: Principal) -> TestClient:
    """A client whose requests arrive as `principal`."""
    app.dependency_overrides[require_principal] = lambda: principal
    return TestClient(app)


def _sid(label: str) -> str:
    """A session id no other test (or run) shares."""
    return f"{label}-{_RUN}"


async def _conversation(session_id: str, owner: str) -> None:
    """A session that exists and has been spoken in."""
    await SessionOwnerStore().record(session_id, owner)
    await PostgresHistoryProvider().save_messages(session_id, [HumanMessage(content="hello")])


async def _launch(job_id: str, session_id: str, actor: str, kind: str = "calc") -> None:
    await PostgresJobLaunchStore().register(job_id, session_id, actor, kind, "step")


async def _pending(request_id: str, session_id: str, **fields: Any) -> None:
    """One open question in a session."""
    row = {
        "kind": "measurement",
        "subject": "yields for plate 3",
        "asked_of": "",
        "requested_by": "someone",
        **fields,
    }
    async with db.connection(settings.postgres_dsn) as conn:
        await conn.execute(
            "INSERT INTO pending_requests (request_id, kind, subject, asked_of, requested_by, "
            "session_id, due_at) VALUES (%s, %s, %s, %s, %s, %s, now() + interval '1 day')",
            (
                request_id,
                row["kind"],
                row["subject"],
                row["asked_of"],
                row["requested_by"],
                session_id,
            ),
        )
        await conn.commit()


async def _sessions_of(client: TestClient) -> dict[str, dict[str, Any]]:
    body = client.get("/activity").json()
    assert body["durable"] is True, "the Postgres session store says its snapshot is a record"
    return {row["session_id"]: row for row in body["sessions"]}


# --- GET /activity ----------------------------------------------------------------------------


async def test_a_person_sees_their_own_live_conversations_and_nobody_elses(durable: None) -> None:
    """Alice's running job appears for Alice; Bob and a stranger see nothing of it."""
    await migrated_db_or_skip()
    mine, theirs = _sid("act-mine"), _sid("act-theirs")
    await _conversation(mine, _ALICE.oid)
    await _conversation(theirs, _BOB.oid)
    await _launch(f"job-{mine}", mine, _ALICE.oid)
    await _launch(f"job-{theirs}", theirs, _BOB.oid)
    app = _app()

    seen = await _sessions_of(_client(app, _ALICE))
    assert mine in seen and theirs not in seen
    assert seen[mine]["owned"] is True
    (running,) = seen[mine]["jobs_running"]
    assert running["job_id"] == f"job-{mine}" and running["state"] == "running"
    assert seen[mine]["jobs_finished"] == []

    bob = await _sessions_of(_client(app, _BOB))
    assert theirs in bob and mine not in bob
    assert await _sessions_of(_client(app, _CAROL)) == {}


async def test_a_member_sees_a_shared_conversation_until_they_are_removed(durable: None) -> None:
    """Membership is read per request: a shared session shows to its member, as not theirs."""
    await migrated_db_or_skip()
    shared = _sid("act-shared")
    await _conversation(shared, _ALICE.oid)
    await _launch(f"job-{shared}", shared, _ALICE.oid)
    await SessionTurnClaims().claim(shared, f"holder-{_RUN}", 60.0, actor=_ALICE.oid)
    members = SessionMemberStore()
    await members.add(shared, _BOB.oid)
    app = _app()

    bob = await _sessions_of(_client(app, _BOB))
    assert bob[shared]["owned"] is False
    assert bob[shared]["turn_running"] is True
    assert len(bob[shared]["jobs_running"]) == 1

    await members.remove(shared, _BOB.oid)
    assert shared not in await _sessions_of(_client(app, _BOB))


async def test_the_callers_own_queued_messages_are_listed_and_nobody_elses(durable: None) -> None:
    """A ticket shows to its sender with its place in line, and to nobody else."""
    await migrated_db_or_skip()
    shared = _sid("act-queue")
    await _conversation(shared, _ALICE.oid)
    await SessionMemberStore().add(shared, _BOB.oid)
    queue = SessionTurnQueue()
    first = await queue.enqueue(shared, _ALICE.oid, capacity=5, lease_seconds=60)
    second = await queue.enqueue(shared, _BOB.oid, capacity=5, lease_seconds=60)
    app = _app()

    alice = (await _sessions_of(_client(app, _ALICE)))[shared]["queued"]
    bob = (await _sessions_of(_client(app, _BOB)))[shared]["queued"]
    assert [(t["ticket"], t["position"]) for t in alice] == [(first, 0)]
    assert [(t["ticket"], t["position"]) for t in bob] == [(second, 1)]


async def test_finished_jobs_respect_since_and_are_split_from_running_ones(durable: None) -> None:
    """A job that ended before `since` is not reported; one after is, under `jobs_finished`."""
    await migrated_db_or_skip()
    sid = _sid("act-since")
    await _conversation(sid, _ALICE.oid)
    for job in ("old", "new", "live"):
        await _launch(f"{job}-{sid}", sid, _ALICE.oid)
    pg = PostgresJobLaunchStore()
    await pg.close(f"old-{sid}", "completed")
    await pg.close(f"new-{sid}", "failed")
    async with db.connection(settings.postgres_dsn) as conn:
        await conn.execute(
            "UPDATE job_launches SET ended_at = now() - interval '3 hours' WHERE job_id = %s",
            (f"old-{sid}",),
        )
        await conn.commit()
    client = _client(_app(), _ALICE)

    row = (await _sessions_of(client))[sid]
    assert [j["job_id"] for j in row["jobs_running"]] == [f"live-{sid}"]
    assert [j["job_id"] for j in row["jobs_finished"]] == [f"new-{sid}"]
    assert row["jobs_finished"][0]["state"] == "failed"

    widened = client.get(
        "/activity", params={"since": (datetime.now(UTC) - timedelta(hours=5)).isoformat()}
    ).json()
    both = {j["job_id"] for s in widened["sessions"] for j in s["jobs_finished"]}
    assert {f"old-{sid}", f"new-{sid}"} <= both


def test_the_activity_windows_follow_the_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """The default window and the furthest `since` are operator settings, not constants."""
    now = datetime(2026, 11, 5, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(settings, "activity_default_window_seconds", 600.0)
    monkeypatch.setattr(settings, "activity_max_window_seconds", 7200.0)
    assert _window(None, now) == now - timedelta(minutes=10)
    assert _window(now - timedelta(days=30), now) == now - timedelta(hours=2)
    monkeypatch.setattr(settings, "activity_default_window_seconds", 86_400.0)
    assert _window(None, now) == now - timedelta(hours=2), "the default outran the maximum"


def test_the_shipped_activity_limits_are_unchanged() -> None:
    """Promoting the limits to `Settings` moved them without moving a default."""
    fields = type(settings).model_fields
    shipped = {
        "projects_max_per_user": 200,
        "activity_default_window_seconds": 3600.0,
        "activity_max_window_seconds": 7 * 86_400.0,
        "activity_stream_max_seconds": 900.0,
        "activity_reconcile_every_polls": 10,
        "activity_changes_lookback": 200,
        "activity_snapshot_max_sessions": 200,
        "activity_snapshot_max_jobs_per_session": 20,
        "activity_open_runs_max": 50,
        "activity_awaiting_reported_max": 1024,
        "launch_reconcile_after_seconds": 120.0,
        "launch_reconcile_max_per_pass": 5,
        "launch_reconcile_timeout_seconds": 3.0,
        "launch_reconcile_interval_seconds": 60.0,
        "launch_checked_runs_max": 16_384,
    }
    assert {name: fields[name].default for name in shipped} == shipped
    assert (changes_page(), cursor_floor_span()) == (400, 2000)


def test_the_lookback_setting_sizes_the_page_and_the_floor(monkeypatch: pytest.MonkeyPatch) -> None:
    """Page and floor stay above the lookback whatever the operator sets."""
    monkeypatch.setattr(settings, "activity_changes_lookback", 7)
    assert (changes_page(), cursor_floor_span()) == (14, 70)


async def test_the_reconcile_cadence_follows_the_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    """A stream reconciles the person's launches every `activity_reconcile_every_polls` polls."""
    asked: list[int] = []

    class _Quiet:
        async def tail(self) -> tuple[int, int]:
            return (0, 0)

        async def open_at_tail(self, *_: Any) -> tuple[tuple[int, int], Changes]:
            return (0, 0), Changes([], [], 0, 0)

        async def changes(self, *_: Any) -> Changes:
            return Changes([], [], 0, 0)

    async def count(*_: Any) -> None:
        asked.append(len(asked))

    monkeypatch.setattr(routes_activity, "reconcile_open_launches", count)
    monkeypatch.setattr(settings, "activity_reconcile_every_polls", 3)

    async def never(*_: Any) -> Any:
        return None

    frames = user_event_frames(
        _ALICE.oid,
        [],
        None,
        reader=cast(ActivityReader, _Quiet()),
        poll_seconds=0,
        max_polls=7,
        status_of=never,
    )
    _ = [frame async for frame in frames]
    assert len(asked) == 3, "polls 0, 3 and 6 reconcile and no other"


def test_since_is_clamped_into_the_last_seven_days_and_never_the_future() -> None:
    """A client closed for a month, or with a clock ahead, asks a well-formed question."""
    now = datetime(2026, 11, 5, 12, 0, tzinfo=UTC)
    assert _window(None, now) == now - timedelta(hours=1)
    assert _window(now - timedelta(days=30), now) == now - timedelta(days=7)
    assert _window(now + timedelta(days=2), now) == now
    assert _window(datetime(2026, 11, 5, 9, 0), now) == datetime(2026, 11, 5, 9, 0, tzinfo=UTC)


async def test_the_awaiting_count_is_what_the_caller_may_answer(durable: None) -> None:
    """Routed to somebody else, or the caller's own approval request: not counted."""
    await migrated_db_or_skip()
    sid = _sid("act-await")
    await _conversation(sid, _ALICE.oid)
    await SessionMemberStore().add(sid, _BOB.oid)
    await _pending(f"open-{sid}", sid)
    await _pending(f"to-alice-{sid}", sid, asked_of=_ALICE.oid)
    await _pending(f"to-carol-{sid}", sid, asked_of=_CAROL.oid)
    await _pending(f"own-approval-{sid}", sid, kind="approval", requested_by=_ALICE.oid)
    app = _app()

    assert (await _sessions_of(_client(app, _ALICE)))[sid]["awaiting"] == 2
    # Bob may answer Alice's approval request (separation of duties refuses only its requester).
    assert (await _sessions_of(_client(app, _BOB)))[sid]["awaiting"] == 2


async def test_a_running_job_that_temporal_says_has_ended_is_closed_on_read(
    durable: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cancel runs no workflow code; the read asks Temporal about an old open row."""
    await migrated_db_or_skip()
    sid = _sid("act-reconcile")
    await _conversation(sid, _ALICE.oid)
    await _launch(f"gone-{sid}", sid, _ALICE.oid)
    await _launch(f"going-{sid}", sid, _ALICE.oid)
    async with db.connection(settings.postgres_dsn) as conn:
        await conn.execute(
            "UPDATE job_launches SET started_at = now() - interval '1 hour' WHERE session_id = %s",
            (sid,),
        )
        await conn.commit()

    async def run_state(job_id: str, run_id: str = "") -> RunOutcome:
        return RunOutcome("cancelled" if job_id.startswith("gone") else None, run_id)

    monkeypatch.setattr(front_door, "run_state", run_state)
    row = (await _sessions_of(_client(_app(), _ALICE)))[sid]

    assert [j["job_id"] for j in row["jobs_running"]] == [f"going-{sid}"]
    assert [(j["job_id"], j["state"]) for j in row["jobs_finished"]] == [
        (f"gone-{sid}", "cancelled")
    ]
    async with db.connection(settings.postgres_dsn) as conn:
        cursor = await conn.execute(
            "SELECT state FROM job_launches WHERE job_id = %s", (f"gone-{sid}",)
        )
        assert (await cursor.fetchone()) == ("cancelled",), "the close was written, not only shown"


async def test_the_conversation_list_carries_the_running_flags(durable: None) -> None:
    """`GET /sessions` says whether a turn runs and how many jobs, per row."""
    await migrated_db_or_skip()
    sid = _sid("act-list")
    await _conversation(sid, _ALICE.oid)
    await _launch(f"a-{sid}", sid, _ALICE.oid)
    await _launch(f"b-{sid}", sid, _ALICE.oid)
    await SessionTurnClaims().claim(sid, f"holder-list-{_RUN}", 60.0, actor=_ALICE.oid)

    rows = _client(_app(), _ALICE).get("/sessions").json()
    (row,) = [r for r in rows if r["session_id"] == sid]
    assert row["turn_running"] is True and row["jobs_running"] == 2


def test_an_in_process_deployment_answers_an_empty_snapshot() -> None:
    """With no durable session store there is no conversation list to read, as `GET /sessions`."""
    app = create_app(connector_factory=_no_connectors, graph_factory=lambda *a, **k: None)
    body = _client(app, _ALICE).get("/activity").json()
    assert body["sessions"] == []
    assert body["durable"] is False, "an empty list here is 'cannot tell', not 'nothing running'"


# --- the user event stream --------------------------------------------------------------------


async def _collect(
    actor: str,
    start: tuple[int, int] | None,
    polls: int,
    *,
    only: str | None = None,
    routes: Sequence[str] = (),
) -> list[tuple[str, dict[str, Any], str | None]]:
    """The frames `user_event_frames` yields over `polls` polls, as `(event, data, id)`.

    A stream resumed from a cursor replays a short lookback, so a test that names the conversation
    it is about passes `only` and sees that conversation's frames (and `stream_ready`) alone.
    """
    out = []
    frames: AsyncIterator[dict[str, str]] = user_event_frames(
        actor, routes, start, reader=ActivityReader(), poll_seconds=0, max_polls=polls
    )
    async for frame in frames:
        data = json.loads(frame["data"])
        if only is None or frame["event"] == "stream_ready" or data.get("session_id") == only:
            out.append((frame["event"], data, frame.get("id")))
    return out


async def test_a_new_stream_starts_at_now_and_reports_changes_with_their_session(
    durable: None,
) -> None:
    """History is not replayed; a launch and its outcome arrive as frames with the session id."""
    await migrated_db_or_skip()
    sid = _sid("ev-fresh")
    await _conversation(sid, _ALICE.oid)
    await _launch(f"before-{sid}", sid, _ALICE.oid)
    await PostgresJobRecordSink().record(
        JobRecord(
            job_id=f"job-{sid}",
            connector="xtb",
            job="optimise",
            requested_by=_ALICE.oid,
            session_id=sid,
            summary="ΔG = -12.3 kJ/mol",
        )
    )
    reader = ActivityReader()
    stream = user_event_frames(_ALICE.oid, [], None, reader=reader, poll_seconds=0, max_polls=3)

    ready = await anext(stream)
    assert ready["event"] == "stream_ready" and ready["id"] == json.loads(ready["data"])["cursor"]

    await _launch(f"job-{sid}", sid, _ALICE.oid, kind="optimise")
    started = await anext(stream)
    assert started["event"] == "job_started"
    assert json.loads(started["data"])["session_id"] == sid
    assert json.loads(started["data"])["job_id"] == f"job-{sid}"

    await PostgresJobLaunchStore().close(f"job-{sid}", "completed")
    done = await anext(stream)
    body = json.loads(done["data"])
    assert done["event"] == "job_completed" and body["session_id"] == sid
    assert body["summary"] == {
        "job_id": f"job-{sid}",
        "connector": "xtb",
        "job": "optimise",
        "summary": "ΔG = -12.3 kJ/mol",
    }
    # Nothing before the stream opened was replayed.
    remaining = [frame async for frame in stream]
    assert remaining == []


def _template_run(session_id: str) -> TemplateRunInput:
    """A template run for `session_id`, built the way the launcher builds one."""
    template = Template.model_validate(
        {
            "name": "probe",
            "summary": "Do the thing.",
            "steps": [{"id": "one", "kind": "tool", "tool": "screen_hazards", "arguments": {}}],
        }
    )
    return TemplateRunInput(template=template, requested_by=_ALICE.oid, session_id=session_id)


async def _completed_frame(sid: str, job_id: str, start: tuple[int, int]) -> dict[str, Any]:
    """The `job_completed` frame the user stream sends for `job_id`, read from `start`."""
    frames = await _collect(_ALICE.oid, start, polls=1, only=sid)
    (done,) = [d for e, d, _ in frames if e == "job_completed" and d["job_id"] == job_id]
    return done


async def test_a_reports_completion_carries_the_links_its_push_back_carried(
    durable: None,
) -> None:
    """A report writes no job record; its artefact and note links come from the push-back row."""
    await migrated_db_or_skip()
    sid, other = _sid("ev-report"), _sid("ev-report-shared")
    await _conversation(sid, _ALICE.oid)
    await _conversation(other, _ALICE.oid)
    job_id = f"report-{sid}"
    start = await ActivityReader().tail()
    await _launch(job_id, sid, _ALICE.oid, kind="report")
    await _launch(job_id, other, _ALICE.oid, kind="report")
    pushed = {
        "job_id": job_id,
        "job": "report",
        "summary": "Drafted 'Route scouting' with 3 section(s); recorded as abc123.",
        "note_id": "report-route-scouting",
        "note_ref": "abc123",
        "exhibit_id": "xb-0123456789abcdef",
    }
    # Written the way the workflow's activity writes it: the push, then the close it implies.
    await record_session_event(sid, "job_completed", pushed)

    assert (await _completed_frame(sid, job_id, start))["summary"] == pushed
    # The run is shared, but the artefact lives in the conversation that started it: a conversation
    # that was told nothing is handed no link.
    assert (await _completed_frame(other, job_id, start))["summary"] == {"job_id": job_id}


async def test_a_template_completion_carries_template_and_degraded_before_its_push_lands(
    durable: None,
) -> None:
    """A template closes with its record, then pushes; the frame can come between the two."""
    await migrated_db_or_skip()
    sid = _sid("ev-template")
    await _conversation(sid, _ALICE.oid)
    job_id = f"tpl-{sid}"
    start = await ActivityReader().tail()
    await _launch(job_id, sid, _ALICE.oid, kind="probe")
    summary = run_summary("probe", 1, {"one": "no solvent model"})
    await PostgresJobRecordSink().record(
        template_job_record(
            job_id, _template_run(sid), {"one": "ok"}, summary, {"one": "no solvent model"}
        )
    )
    await PostgresJobLaunchStore().close(job_id, "completed")

    assert (await _completed_frame(sid, job_id, start))["summary"] == {
        "job_id": job_id,
        "template": "probe",
        "summary": summary,
        "degraded": {"one": "no solvent model"},
    }


async def test_a_clean_template_completion_has_no_degraded_key(durable: None) -> None:
    """The key is present only when something ran without, as in the push-back."""
    await migrated_db_or_skip()
    sid = _sid("ev-template-clean")
    await _conversation(sid, _ALICE.oid)
    job_id = f"tpl-{sid}"
    start = await ActivityReader().tail()
    await _launch(job_id, sid, _ALICE.oid, kind="probe")
    summary = run_summary("probe", 1, {})
    await PostgresJobRecordSink().record(
        template_job_record(job_id, _template_run(sid), {"one": "ok"}, summary)
    )
    await PostgresJobLaunchStore().close(job_id, "completed")

    frame = await _completed_frame(sid, job_id, start)
    assert frame["summary"] == {"job_id": job_id, "template": "probe", "summary": summary}


async def test_a_connector_completion_carries_its_record_and_then_its_push(durable: None) -> None:
    """Before the push lands the frame is built from the record; with the push it is the push."""
    await migrated_db_or_skip()
    sid = _sid("ev-connector")
    await _conversation(sid, _ALICE.oid)
    job_id = f"calc-{sid}"
    start = await ActivityReader().tail()
    await _launch(job_id, sid, _ALICE.oid, kind="calc")
    job = ConnectorJobInput(
        connector="xtb",
        job="optimise",
        workflow="OptimiseWorkflow",
        task_queue="connector-xtb",
        payload={},
        rationale="why the tests run it",
        requested_by=_ALICE.oid,
        session_id=sid,
        correlation_id="corr-1",
    )
    result = ConnectorJobResult(summary="ΔG = -12.3 kJ/mol", data={"energy": -12.3})
    await PostgresJobRecordSink().record(job_record_for(job_id, job, result))
    await PostgresJobLaunchStore().close(job_id, "completed")
    from_record = {
        "job_id": job_id,
        "connector": "xtb",
        "job": "optimise",
        "summary": "ΔG = -12.3 kJ/mol",
    }

    assert (await _completed_frame(sid, job_id, start))["summary"] == from_record
    # The workflow pushes the same four keys once its record is written.
    await record_session_event(sid, "job_completed", from_record)
    assert (await _completed_frame(sid, job_id, start))["summary"] == from_record


async def test_each_ending_that_is_not_a_success_is_a_job_failed_frame_with_its_outcome(
    durable: None,
) -> None:
    """A cancel, an unknown end and a failure are `job_failed`, told apart by `outcome`."""
    await migrated_db_or_skip()
    sid = _sid("ev-fail")
    await _conversation(sid, _ALICE.oid)
    start = await ActivityReader().tail()
    for label, state in (("c", "cancelled"), ("u", "unknown"), ("f", "failed")):
        await _launch(f"{label}-{sid}", sid, _ALICE.oid)
        await PostgresJobLaunchStore().close(f"{label}-{sid}", state)  # type: ignore[arg-type]

    frames = await _collect(_ALICE.oid, start, polls=1, only=sid)
    ended = {
        data["job_id"].split("-")[0]: (data["outcome"], data["reason"])
        for event, data, _ in frames
        if event == "job_failed"
    }
    assert ended == {
        "c": ("cancelled", "the job was cancelled"),
        "u": ("unknown", "the job ended and left no record of how"),
        "f": ("failed", "the job failed"),
    }


async def test_a_stream_never_carries_another_persons_conversations(durable: None) -> None:
    """Bob's launches, outcomes and questions are invisible to Alice's stream."""
    await migrated_db_or_skip()
    theirs = _sid("ev-bob")
    await _conversation(theirs, _BOB.oid)
    start = await ActivityReader().tail()
    await _launch(f"b-{theirs}", theirs, _BOB.oid)
    await PostgresJobLaunchStore().close(f"b-{theirs}", "completed")
    await _pending(f"q-{theirs}", theirs)
    await record_session_event(
        theirs, "awaiting-answer", {"request_id": f"q-{theirs}", "subject": "secret"}
    )

    alice = await _collect(_ALICE.oid, start, polls=2, only=theirs)
    assert [event for event, _, _ in alice] == ["stream_ready"]
    bob = await _collect(_BOB.oid, start, polls=2, only=theirs)
    assert {event for event, _, _ in bob} >= {"job_completed", "awaiting_answer"}


async def test_membership_is_evaluated_per_poll_so_a_removed_member_stops_receiving(
    durable: None,
) -> None:
    """The SQL joins membership on every read; there is no list cached for the connection's life."""
    await migrated_db_or_skip()
    sid = _sid("ev-member")
    await _conversation(sid, _ALICE.oid)
    members = SessionMemberStore()
    await members.add(sid, _BOB.oid)
    start = await ActivityReader().tail()
    await _launch(f"m1-{sid}", sid, _ALICE.oid)
    before = await _collect(_BOB.oid, start, polls=1, only=sid)
    assert any(e == "job_started" for e, _, _ in before)

    await members.remove(sid, _BOB.oid)
    await _launch(f"m2-{sid}", sid, _ALICE.oid)
    later = await _collect(_BOB.oid, start, polls=1, only=sid)
    assert not any(d.get("job_id") == f"m2-{sid}" for _, d, _ in later), (
        "a removed member kept receiving the conversation's changes"
    )


async def test_resuming_from_a_cursor_replays_what_came_after_and_never_skips(
    durable: None,
) -> None:
    """A frame's cursor is a place to resume from: later changes arrive, none is lost."""
    await migrated_db_or_skip()
    sid = _sid("ev-resume")
    await _conversation(sid, _ALICE.oid)
    start = await ActivityReader().tail()
    await _launch(f"r1-{sid}", sid, _ALICE.oid)
    first = await _collect(_ALICE.oid, start, polls=1, only=sid)
    (started,) = [f for f in first if f[0] == "job_started"]
    cursor = parse_cursor(started[2] or "")

    # While the client is away: the job ends, and a second launches.
    await PostgresJobLaunchStore().close(f"r1-{sid}", "completed")
    await _launch(f"r2-{sid}", sid, _ALICE.oid)

    resumed = await _collect(_ALICE.oid, cursor, polls=1, only=sid)
    got = [(e, d.get("job_id")) for e, d, _ in resumed if e != "stream_ready"]
    assert ("job_completed", f"r1-{sid}") in got
    assert ("job_started", f"r2-{sid}") in got
    assert format_cursor(*cursor) == started[2]


async def test_reading_the_stream_consumes_nothing_and_a_consumed_row_is_still_readable(
    durable: None,
) -> None:
    """The model runner's claim and the per-session stream keep working beside the cursor read."""
    await migrated_db_or_skip()
    sid = _sid("ev-claim")
    await _conversation(sid, _ALICE.oid)
    start = await ActivityReader().tail()
    await _pending(f"q1-{sid}", sid)
    await record_session_event(sid, "awaiting-answer", {"request_id": f"q1-{sid}", "subject": "s"})
    await record_session_event(sid, "job_completed", {"job_id": f"j-{sid}"})

    frames = await _collect(_ALICE.oid, start, polls=1, only=sid)
    assert [e for e, _, _ in frames if e == "awaiting_answer"] == ["awaiting_answer"]
    assert [d["session_id"] for e, d, _ in frames if e == "awaiting_answer"] == [sid]

    # The stream claimed nothing: both rows are still there for their own consumers.
    assert [e.kind for e in await claim_unconsumed(sid, kinds=("awaiting-answer",))] == [
        "awaiting-answer"
    ]
    assert [e.kind for e in await claim_unconsumed(sid, kinds=("job_completed",))] == [
        "job_completed"
    ]
    # And a row the runner has already consumed is still readable by a cursor older than it.
    again = await _collect(_ALICE.oid, start, polls=1, only=sid)
    assert any(e == "awaiting_answer" for e, _, _ in again)


async def test_a_repeated_awaiting_state_is_one_frame_and_a_new_state_another(
    durable: None,
) -> None:
    """Reminders of an unchanged question collapse; the expiry is news."""
    await migrated_db_or_skip()
    sid = _sid("ev-await")
    await _conversation(sid, _ALICE.oid)
    start = await ActivityReader().tail()
    await _pending(f"r-{sid}", sid)
    for state in ("waiting", "waiting", "expired"):
        await record_session_event(
            sid, "awaiting-answer", {"request_id": f"r-{sid}", "state": state, "subject": "s"}
        )

    frames = await _collect(_ALICE.oid, start, polls=2, only=sid)
    states = [d["state"] for e, d, _ in frames if e == "awaiting_answer"]
    assert states == ["waiting", "expired"]


async def test_the_user_stream_route_refuses_a_bad_cursor_and_a_second_slot(durable: None) -> None:
    """422 for text this service did not mint; the stream cap's 429 is marked as such."""
    await migrated_db_or_skip()
    app = _app()
    client = _client(app, _ALICE)
    assert client.get("/events", params={"after": "nonsense"}).status_code == 422
    assert client.get("/events", headers={"Last-Event-ID": "1-2-3"}).status_code == 422

    app.state.event_streams[_ALICE.oid] = settings.service_max_event_streams_per_user
    refused = client.get("/events")
    assert refused.status_code == 429
    # The cap is told apart from the rate limiter's 429 by its own header, and carries no
    # `Retry-After`: waiting does not clear it, closing one of the caller's streams does.
    assert refused.headers[routes_activity.STREAM_CAP_HEADER] == "1"
    assert "Retry-After" not in refused.headers
    assert refused.json()["detail"] == routes_activity.STREAM_CAP_DETAIL
    # Counted against the same ledger the per-session streams use, as one slot.
    assert app.state.event_streams == {_ALICE.oid: settings.service_max_event_streams_per_user}


class _SpyReader(ActivityReader):
    """An `ActivityReader` that records the lower bounds each poll asked for."""

    def __init__(self) -> None:
        super().__init__()
        self.asked: list[tuple[int, int]] = []

    async def changes(
        self, actor: str, routes: Sequence[str], after_event: int, after_seq: int
    ) -> Any:
        self.asked.append((after_event, after_seq))
        return await super().changes(actor, routes, after_event, after_seq)


async def test_a_quiet_persons_position_follows_the_global_high_water_mark(durable: None) -> None:
    """Rows that are not the caller's still move the position, so a poll never rescans the gap.

    Without it a person with no activity keeps the position their stream opened at, and every poll
    would range-scan everything every other person has written since.
    """
    await migrated_db_or_skip()
    busy = _sid("ev-busy")
    await _conversation(busy, _BOB.oid)
    spy = _SpyReader()
    stream = user_event_frames(_CAROL.oid, [], None, reader=spy, poll_seconds=0, max_polls=3)
    await anext(stream)  # stream_ready: the position is the tail at open
    opened_event, opened_seq = await spy.tail()

    for n in range(5):
        await _launch(f"busy-{n}-{busy}", busy, _BOB.oid)
        await record_session_event(busy, "awaiting-answer", {"request_id": f"q{n}-{busy}"})
    new_event, new_seq = await spy.tail()
    assert new_event > opened_event and new_seq > opened_seq

    assert [frame async for frame in stream] == [], "Carol saw somebody else's conversation"
    first, second, third = spy.asked
    lookback = settings.activity_changes_lookback
    assert first == (opened_event - lookback, opened_seq - lookback)
    assert second[0] >= new_event - lookback and second[1] >= new_seq - lookback, (
        f"the position stayed at the stream's opening ({second} vs high {(new_event, new_seq)})"
    )
    assert third >= second


async def test_a_cancel_request_closes_nothing_and_the_run_decides_how_it_ends(
    durable: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cancel is cooperative: until the run ends, its launches are still running.

    A run that ignores the request and completes is `completed`, not `cancelled` for ever; one
    that honours it is closed as cancelled by its own closer. No frame announces an outcome the
    run has not reached.
    """
    await migrated_db_or_skip()
    sid = _sid("act-cancel")
    await _conversation(sid, _ALICE.oid)
    await _launch(f"cancel-{sid}", sid, _ALICE.oid)
    await _launch(f"ignored-{sid}", sid, _ALICE.oid)
    start = await ActivityReader().tail()

    async def cancel_job(job_id: str) -> bool:
        return not job_id.startswith("nope-")

    monkeypatch.setattr(front_door, "cancel_job", cancel_job)
    client = _client(_app(), _ALICE)

    assert client.delete(f"/jobs/cancel-{sid}").status_code == 202
    assert client.delete(f"/jobs/ignored-{sid}").status_code == 202
    assert client.delete(f"/jobs/nope-{sid}").status_code == 404, "an unknown job is a 404"

    row = (await _sessions_of(client))[sid]
    assert sorted(j["job_id"] for j in row["jobs_running"]) == [f"cancel-{sid}", f"ignored-{sid}"]
    assert row["jobs_finished"] == []
    told = await _collect(_ALICE.oid, start, polls=1, only=sid)
    assert [e for e, _, _ in told if e == "job_failed"] == [], "an outcome was announced early"

    # The runs end: one honours the cancel, the other finishes anyway.
    await PostgresJobLaunchStore().close(f"cancel-{sid}", "cancelled")
    await PostgresJobLaunchStore().close(f"ignored-{sid}", "completed")
    row = (await _sessions_of(client))[sid]
    assert {(j["job_id"], j["state"]) for j in row["jobs_finished"]} == {
        (f"cancel-{sid}", "cancelled"),
        (f"ignored-{sid}", "completed"),
    }


# --- who may be told of a question -----------------------------------------------------------


async def test_a_question_reaches_only_the_people_who_could_answer_it(durable: None) -> None:
    """The frame names the subject and whom it was asked of, so it follows `GET /activity`'s rule.

    Unrouted questions go to every member; a routed one only to its addressee (by id or by a role
    the caller holds); and an approval never to the person who requested it.
    """
    await migrated_db_or_skip()
    sid = _sid("ev-answerable")
    await _conversation(sid, _ALICE.oid)
    await SessionMemberStore().add(sid, _BOB.oid)
    await SessionMemberStore().add(sid, _CAROL.oid)
    start = await ActivityReader().tail()
    asked = {
        "open": {},
        "to-carol": {"asked_of": _CAROL.oid},
        "to-role": {"asked_of": "chemists"},
        "approval": {"kind": "approval", "requested_by": _ALICE.oid},
    }
    for name, fields in asked.items():
        await _pending(f"{name}-{sid}", sid, **fields)
        await record_session_event(
            sid,
            "awaiting-answer",
            {
                "request_id": f"{name}-{sid}",
                "subject": "secret",
                "asked_of": fields.get("asked_of"),
            },
        )

    async def told(actor: str, routes: Sequence[str] = ()) -> set[str]:
        frames = await _collect(actor, start, polls=1, only=sid, routes=routes)
        return {
            d["request_id"].removesuffix(f"-{sid}") for e, d, _ in frames if e == "awaiting_answer"
        }

    assert await told(_ALICE.oid) == {"open"}, "the owner was told of a question for someone else"
    assert await told(_BOB.oid) == {"open", "approval"}
    assert await told(_BOB.oid, ["chemists"]) == {"open", "approval", "to-role"}
    assert await told(_CAROL.oid) == {"open", "to-carol", "approval"}


# --- the cursor's range ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("start", "tail", "expected"),
    [
        ((50, 60), (100, 100), (50, 60)),
        ((500, 60), (100, 100), (100, 60)),
        ((50, 600), (100, 100), (50, 100)),
        ((0, 0), (100, 100), (0, 0)),
        ((0, 0), (10_000, 5_000), (10_000 - cursor_floor_span(), 5_000 - cursor_floor_span())),
        ((0, 4_999), (10_000, 5_000), (10_000 - cursor_floor_span(), 4_999)),
        ((7, 7), (0, 0), (0, 0)),
    ],
)
def test_a_resume_position_is_clamped_into_the_readable_range(
    start: tuple[int, int], tail: tuple[int, int], expected: tuple[int, int]
) -> None:
    """Each counter on its own: not past the tail, not further behind it than the floor."""
    assert resume_position(start, tail) == expected


async def test_a_cursor_ahead_of_the_tail_does_not_freeze_the_stream(durable: None) -> None:
    """The cursor came from a database that has since been restored: it is moved, and said so."""
    await migrated_db_or_skip()
    sid = _sid("ev-ahead")
    await _conversation(sid, _ALICE.oid)
    tail = await ActivityReader().tail()
    ahead = (tail[0] + 10_000, tail[1] + 10_000)
    stream = user_event_frames(
        _ALICE.oid, [], ahead, reader=ActivityReader(), poll_seconds=0, max_polls=2
    )

    ready = await anext(stream)
    assert json.loads(ready["data"])["cursor"] == format_cursor(*tail) != format_cursor(*ahead)

    await _launch(f"ahead-{sid}", sid, _ALICE.oid)
    started = await _next_of(stream, sid)
    assert started["job_id"] == f"ahead-{sid}", "the stream stayed behind a cursor from the future"


async def test_a_cursor_far_behind_starts_at_the_floor_not_at_the_beginning(
    durable: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Resuming from `0-0` does not replay (or scan) the whole history; `stream_ready` says so."""
    await migrated_db_or_skip()
    monkeypatch.setattr(settings, "activity_changes_lookback", 2)
    sid = _sid("ev-floor")
    await _conversation(sid, _ALICE.oid)
    for n in range(cursor_floor_span() + 4):
        await _launch(f"floor-{n:02d}-{sid}", sid, _ALICE.oid)

    frames = await _collect(_ALICE.oid, (0, 0), polls=1, only=sid)

    (ready,) = [d for e, d, _ in frames if e == "stream_ready"]
    assert ready["cursor"] != "0-0"
    told = [d["job_id"] for e, d, _ in frames if e == "job_started"]
    assert f"floor-00-{sid}" not in told
    assert len(told) <= changes_page(), f"the resume read {len(told)} launches past the floor"


# --- late commits ------------------------------------------------------------------------------


async def _next_of(stream: AsyncIterator[dict[str, str]], session_id: str) -> dict[str, Any]:
    """The next job frame of `session_id`, skipping the replayed lookback of other conversations."""
    async for frame in stream:
        data = json.loads(frame["data"])
        if frame["event"].startswith("job_") and data.get("session_id") == session_id:
            return {"event": frame["event"], **data}
    raise AssertionError(f"the stream ended without a job frame for {session_id}")


async def _insert_launch_uncommitted(conn: Any, job_id: str, session_id: str) -> None:
    """A launch row written in a transaction the caller commits later."""
    await conn.execute(
        "INSERT INTO job_launches (job_id, session_id, actor, kind) VALUES (%s, %s, %s, 'calc')",
        (job_id, session_id, _ALICE.oid),
    )


async def test_a_launch_committed_after_a_later_one_is_still_delivered_within_the_lookback(
    durable: None,
) -> None:
    """A sequence value is taken before its row commits, so seq 8 can appear after seq 9."""
    await migrated_db_or_skip()
    sid = _sid("ev-straggler")
    await _conversation(sid, _ALICE.oid)
    start = await ActivityReader().tail()
    stream = user_event_frames(
        _ALICE.oid, [], start, reader=ActivityReader(), poll_seconds=0, max_polls=4
    )
    await anext(stream)
    async with (
        db.connection(settings.postgres_dsn) as slow,
        db.connection(settings.postgres_dsn) as fast,
    ):
        await _insert_launch_uncommitted(slow, f"late-{sid}", sid)
        await _insert_launch_uncommitted(fast, f"early-{sid}", sid)
        await fast.commit()
        first = await _next_of(stream, sid)
        assert first["job_id"] == f"early-{sid}"
        await slow.commit()
        second = await _next_of(stream, sid)
    assert second["job_id"] == f"late-{sid}", "the straggler was never delivered"


async def test_a_launch_committed_further_behind_than_the_lookback_is_lost_to_the_stream(
    durable: None,
) -> None:
    """The documented limit: `GET /activity` is the authority a client re-reads after a gap."""
    await migrated_db_or_skip()
    sid = _sid("ev-lost")
    await _conversation(sid, _ALICE.oid)
    start = await ActivityReader().tail()
    stream = user_event_frames(
        _ALICE.oid, [], start, reader=ActivityReader(), poll_seconds=0, max_polls=3
    )
    await anext(stream)
    async with (
        db.connection(settings.postgres_dsn) as slow,
        db.connection(settings.postgres_dsn) as fast,
    ):
        await _insert_launch_uncommitted(slow, f"lost-{sid}", sid)
        await fast.execute(
            "SELECT count(nextval('job_launches_seq')) FROM generate_series(1, %s)",
            (settings.activity_changes_lookback + 50,),
        )
        await _insert_launch_uncommitted(fast, f"kept-{sid}", sid)
        await fast.commit()
        assert (await _next_of(stream, sid))["job_id"] == f"kept-{sid}"
        await slow.commit()
        rest = [json.loads(f["data"]).get("job_id") async for f in stream]
        assert f"lost-{sid}" not in rest
    states = await _sessions_of(_client(_app(), _ALICE))
    assert any(j["job_id"] == f"lost-{sid}" for j in states[sid]["jobs_running"]), (
        "the activity snapshot is where the lost launch is found"
    )


async def test_the_models_claim_and_the_stream_running_together_lose_and_repeat_nothing(
    durable: None,
) -> None:
    """The runner destructively claims the same rows the stream reads, concurrently."""
    await migrated_db_or_skip()
    sid = _sid("ev-race")
    await _conversation(sid, _ALICE.oid)
    start = await ActivityReader().tail()
    ids = [f"race-{n}-{sid}" for n in range(20)]
    for request_id in ids:
        await _pending(request_id, sid)
        await record_session_event(
            sid, "awaiting-answer", {"request_id": request_id, "subject": "s"}
        )

    claimed, frames = await asyncio.gather(
        claim_unconsumed(sid, kinds=("awaiting-answer",)),
        _collect(_ALICE.oid, start, polls=2, only=sid),
    )

    assert sorted(e.payload["request_id"] for e in claimed) == sorted(ids)
    streamed = [d["request_id"] for e, d, _ in frames if e == "awaiting_answer"]
    assert sorted(streamed) == sorted(ids), "the stream lost or repeated a question"


# --- the cursor's grammar ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("0-0", (0, 0)),
        ("12-34", (12, 34)),
        ("  5-6\n", (5, 6)),
        ("999999999999999999-1", (999999999999999999, 1)),
    ],
)
def test_a_cursor_this_service_mints_parses(raw: str, expected: tuple[int, int]) -> None:
    """Both counters, up to eighteen digits, surrounding whitespace ignored."""
    assert parse_cursor(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "-1-1",
        "1-",
        "-",
        "1-2-3",
        "1_0-2",
        "0x1-2",
        "1 -2",
        "１-２",
        "1000000000000000000-1",
        "a-b",
    ],
)
def test_text_that_is_not_a_cursor_is_refused(raw: str) -> None:
    """Nothing but two plain decimal counters; a 19-digit one would overflow a bigint compare."""
    with pytest.raises(ValueError, match="not an events cursor"):
        parse_cursor(raw)


def test_the_header_beats_the_query_parameter_and_a_blank_header_is_absent() -> None:
    """`Last-Event-ID` is what a reconnecting `EventSource` sends; `after` is the fallback."""
    assert start_cursor("5-6", "7-8") == (5, 6)
    assert start_cursor(None, "7-8") == (7, 8)
    assert start_cursor("", "7-8") == (7, 8)
    assert start_cursor(None, None) is None
    with pytest.raises(ValueError, match="not an events cursor"):
        start_cursor("garbage", "7-8")


async def test_a_refused_cursor_takes_no_slot(durable: None) -> None:
    """The cursor is read before the stream slot is taken, so a bad one cannot leak a slot."""
    await migrated_db_or_skip()
    app = _app()
    client = _client(app, _ALICE)
    for _ in range(settings.service_max_event_streams_per_user + 2):
        assert client.get("/events", params={"after": "nonsense"}).status_code == 422
    assert app.state.event_streams == {}


# --- the route over a real socket --------------------------------------------------------------


async def _read_frames(url: str, count: int, *, until_closed: bool = False) -> list[dict[str, str]]:
    """The first `count` SSE frames of a stream (or all of them, if the server ends it)."""
    frames: list[dict[str, str]] = []
    current: dict[str, str] = {}
    async with httpx.AsyncClient(timeout=10) as http, http.stream("GET", url) as response:
        assert response.status_code == 200, response.status_code
        async for line in response.aiter_lines():
            if line.startswith(":"):
                continue  # a ping
            if not line:
                if current:
                    frames.append(current)
                    current = {}
                    if not until_closed and len(frames) >= count:
                        return frames
                continue
            name, _, value = line.partition(": ")
            current[name] = value
    return frames


async def _slots_released(app: FastAPI, actor: str) -> bool:
    """Whether `actor` holds no stream slot, allowing the server a moment to notice the close."""
    for _ in range(100):
        if not app.state.event_streams.get(actor):
            return True
        await asyncio.sleep(0.05)
    return False


async def test_a_dropped_user_stream_gives_its_slot_back(durable: None) -> None:
    """The slot is held while the stream is served and returned however it ends."""
    await migrated_db_or_skip()
    app = _app()
    app.dependency_overrides[require_principal] = lambda: _ALICE
    with ServerThread(app) as server:
        url = f"http://127.0.0.1:{server.port}/events"
        (ready,) = await _read_frames(url, 1)
        assert ready["event"] == "stream_ready"
        assert await _slots_released(app, _ALICE.oid), "a closed stream kept its slot"


async def test_a_database_failure_mid_stream_ends_it_with_a_retryable_error(
    durable: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The client gets `storage_unavailable` (retryable) and the slot comes back."""
    await migrated_db_or_skip()

    async def broken(self: ActivityReader, *args: Any) -> Any:
        raise ConnectionError("the pool is gone")

    monkeypatch.setattr(ActivityReader, "changes", broken)
    app = _app()
    app.dependency_overrides[require_principal] = lambda: _ALICE
    with ServerThread(app) as server:
        frames = await _read_frames(f"http://127.0.0.1:{server.port}/events", 2, until_closed=True)
        assert [f["event"] for f in frames] == ["stream_ready", "error"]
        error = json.loads(frames[1]["data"])
        assert (error["code"], error["retryable"]) == ("storage_unavailable", True)
        assert await _slots_released(app, _ALICE.oid)


def test_an_in_process_deployment_refuses_the_event_stream_with_501_and_takes_no_slot() -> None:
    """No conversation list to follow: 501 (not an open stream that idles), before any slot."""
    app = create_app(connector_factory=_no_connectors, graph_factory=lambda *a, **k: None)
    client = _client(app, _ALICE)
    for _ in range(settings.service_max_event_streams_per_user + 2):
        refused = client.get("/events", params={"after": "3-4"})
        assert refused.status_code == 501
        assert "durable session store" in refused.json()["detail"]
    assert app.state.event_streams == {}


def test_the_rate_limiters_429_keeps_retry_after_and_never_the_stream_cap_marker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The rate limiter's 429 on `/events` carries `Retry-After`, never the cap's marker."""
    monkeypatch.setattr(settings, "service_rate_limit_per_minute", 60.0)
    monkeypatch.setattr(settings, "service_rate_limit_burst", 1.0)
    reset_limiter()
    # No principal override: the limit is spent in the real `require_principal`.
    client = TestClient(
        create_app(connector_factory=_no_connectors, graph_factory=lambda *a, **k: None)
    )
    assert client.get("/events").status_code == 501  # spends the one token
    limited = client.get("/events")
    assert limited.status_code == 429
    assert int(limited.headers["Retry-After"]) >= 1
    assert routes_activity.STREAM_CAP_HEADER not in limited.headers
    reset_limiter()


# --- ended runs are found on every read that lists them ---------------------------------------


async def _age(job_id: str) -> None:
    """Make a launch old enough for the reconcile to ask about it."""
    async with db.connection(settings.postgres_dsn) as conn:
        await conn.execute(
            "UPDATE job_launches SET started_at = now() - interval '1 hour' WHERE job_id = %s",
            (job_id,),
        )
        await conn.commit()


def _temporal_says(monkeypatch: pytest.MonkeyPatch, ended: dict[str, str]) -> list[str]:
    """Answer the reconcile's status calls from `ended`; returns the job ids it asked about."""
    asked: list[str] = []

    async def run_state(job_id: str, run_id: str = "") -> RunOutcome:
        asked.append(job_id)
        state = ended.get(job_id)
        return RunOutcome(state, run_id) if state else RunOutcome(None, run_id)  # type: ignore[arg-type]

    monkeypatch.setattr(front_door, "run_state", run_state)
    return asked


async def test_the_event_stream_finds_a_run_that_ended_unseen_and_says_so(
    durable: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Someone who only keeps the stream open (never `GET /activity`) still hears of a terminate."""
    await migrated_db_or_skip()
    sid = _sid("ev-reconcile")
    await _conversation(sid, _ALICE.oid)
    start = await ActivityReader().tail()
    await _launch(f"term-{sid}", sid, _ALICE.oid)
    await _age(f"term-{sid}")
    _temporal_says(monkeypatch, {f"term-{sid}": "failed"})

    stream = user_event_frames(
        _ALICE.oid,
        [],
        start,
        reader=ActivityReader(),
        poll_seconds=0,
        status_of=front_door.run_state,
        max_polls=2,
    )
    frames = [json.loads(f["data"]) | {"event": f["event"]} async for f in stream]

    ours = [(f["event"], f["job_id"]) for f in frames if f.get("session_id") == sid]
    assert ("job_failed", f"term-{sid}") in ours


async def test_the_conversation_lists_do_not_show_an_ended_run_as_running(
    durable: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`jobs_running` is a bare count, so both lists close what Temporal says ended.

    The close runs after the response, so the read that triggered it still shows the stored count
    and the next one shows the result.
    """
    await migrated_db_or_skip()
    own, shared = _sid("list-own"), _sid("list-shared")
    await _conversation(own, _ALICE.oid)
    await _conversation(shared, _BOB.oid)
    await SessionMemberStore().add(shared, _ALICE.oid)
    for sid in (own, shared):
        await _launch(f"gone-{sid}", sid, _BOB.oid if sid == shared else _ALICE.oid)
        await _launch(f"going-{sid}", sid, _BOB.oid if sid == shared else _ALICE.oid)
        await _age(f"gone-{sid}")
        await _age(f"going-{sid}")
    _temporal_says(monkeypatch, {f"gone-{own}": "failed", f"gone-{shared}": "cancelled"})
    client = _client(_app(), _ALICE)

    client.get("/sessions")
    client.get("/sessions/shared")
    (mine,) = [r for r in client.get("/sessions").json() if r["session_id"] == own]
    (theirs,) = [r for r in client.get("/sessions/shared").json() if r["session_id"] == shared]

    assert mine["jobs_running"] == 1 and theirs["jobs_running"] == 1


@pytest.mark.parametrize("outage", ["raises", "hangs", "no-database-read"])
async def test_a_temporal_outage_leaves_the_conversation_lists_and_activity_at_200(
    durable: None, monkeypatch: pytest.MonkeyPatch, outage: str
) -> None:
    """The reconcile is a courtesy to the read: whatever it hits, the answer is still the read's."""
    await migrated_db_or_skip()
    sid = _sid(f"outage-{outage}")
    await _conversation(sid, _ALICE.oid)
    await _launch(f"open-{sid}", sid, _ALICE.oid)
    await _age(f"open-{sid}")

    async def broken(job_id: str, run_id: str = "") -> RunOutcome:
        if outage == "hangs":
            await asyncio.sleep(60)
        raise ConnectionError("temporal is down")

    async def no_runs(*args: Any) -> Any:
        raise ConnectionError("the pool is gone")

    monkeypatch.setattr(front_door, "run_state", broken)
    monkeypatch.setattr(settings, "launch_reconcile_timeout_seconds", 0.2)
    if outage == "no-database-read":
        monkeypatch.setattr(ActivityReader, "open_runs", no_runs)
    client = _client(_app(), _ALICE)

    started = asyncio.get_running_loop().time()
    listed = client.get("/sessions")
    shared = client.get("/sessions/shared")
    activity = client.get("/activity")
    elapsed = asyncio.get_running_loop().time() - started

    assert (listed.status_code, shared.status_code, activity.status_code) == (200, 200, 200)
    (row,) = [r for r in listed.json() if r["session_id"] == sid]
    assert row["jobs_running"] == 1, "the run is still open: nothing closed it"
    assert elapsed < 10, "a hung broker held the read for longer than the reconcile's own bound"


async def test_a_shared_conversation_row_says_whether_a_turn_runs_and_how_many_jobs(
    durable: None,
) -> None:
    """The owner's turn and jobs show on the member's `GET /sessions/shared` row, and not before."""
    await migrated_db_or_skip()
    sid = _sid("list-shared-flags")
    await _conversation(sid, _BOB.oid)
    await SessionMemberStore().add(sid, _ALICE.oid)
    client = _client(_app(), _ALICE)

    def row() -> dict[str, Any]:
        return next(r for r in client.get("/sessions/shared").json() if r["session_id"] == sid)

    assert (row()["turn_running"], row()["jobs_running"]) == (False, 0)
    await SessionTurnClaims().claim(sid, f"holder-shared-{_RUN}", 60.0, actor=_BOB.oid)
    await _launch(f"sh-a-{sid}", sid, _BOB.oid)
    await _launch(f"sh-b-{sid}", sid, _BOB.oid)
    assert (row()["turn_running"], row()["jobs_running"]) == (True, 2)


# --- what the snapshot is bounded by -----------------------------------------------------------

_DANA = Principal(oid=f"dana-act-{_RUN}", upn="dana@corp", roles=frozenset())


async def _touch(session_id: str, hours_ago: int) -> None:
    """Date a conversation's last activity."""
    async with db.connection(settings.postgres_dsn) as conn:
        await conn.execute(
            "UPDATE session_owners SET updated_at = now() - make_interval(hours => %s) "
            "WHERE session_id = %s",
            (hours_ago, session_id),
        )
        await conn.commit()


async def test_the_snapshot_keeps_an_old_conversation_with_the_callers_own_job_and_caps_jobs(
    durable: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Past the newest N conversations the caller's own running job still brings one back.

    A job somebody else launched there does not, a quiet recent conversation is not listed, and a
    conversation with more running jobs than the cap shows the newest few.
    """
    await migrated_db_or_skip()
    monkeypatch.setattr(settings, "activity_snapshot_max_sessions", 2)
    monkeypatch.setattr(settings, "activity_snapshot_max_jobs_per_session", 2)
    busy, quiet, old_mine, old_theirs = (
        _sid("snap-busy"),
        _sid("snap-quiet"),
        _sid("snap-old-mine"),
        _sid("snap-old-theirs"),
    )
    for sid, hours in ((busy, 1), (quiet, 2), (old_mine, 30), (old_theirs, 40)):
        await _conversation(sid, _DANA.oid)
        await _touch(sid, hours)
    for n in range(3):
        await _launch(f"snap-{n}-{busy}", busy, _DANA.oid)
        async with db.connection(settings.postgres_dsn) as conn:
            await conn.execute(
                "UPDATE job_launches SET started_at = now() - make_interval(secs => %s) "
                "WHERE job_id = %s",
                (30 - n, f"snap-{n}-{busy}"),
            )
            await conn.commit()
    await _launch(f"snap-mine-{old_mine}", old_mine, _DANA.oid)
    await _launch(f"snap-theirs-{old_theirs}", old_theirs, "someone-else")

    rows = await _sessions_of(_client(_app(), _DANA))

    assert set(rows) == {busy, old_mine}, set(rows)
    assert [j["job_id"] for j in rows[busy]["jobs_running"]] == [
        f"snap-2-{busy}",
        f"snap-1-{busy}",
    ], "the newest two launches, newest first"
    assert [j["job_id"] for j in rows[old_mine]["jobs_running"]] == [f"snap-mine-{old_mine}"]


async def test_an_expired_turn_lease_and_an_expired_ticket_are_not_activity(durable: None) -> None:
    """A lapsed claim is no turn and a lapsed ticket no place in line; live ones before count."""
    await migrated_db_or_skip()
    sid = _sid("snap-lapsed")
    await _conversation(sid, _DANA.oid)
    await SessionTurnClaims().claim(sid, f"holder-lapsed-{_RUN}", 0.05, actor=_DANA.oid)
    queue = SessionTurnQueue()
    # The ticket that lapses is queued before the others and is still in the table when the
    # snapshot runs (a lapsed ticket is swept by the next enqueue, which comes before it lapses).
    lapsing = await queue.enqueue(sid, "ahead-lapsing", capacity=9, lease_seconds=0.5)
    live = await queue.enqueue(sid, "ahead-live", capacity=9, lease_seconds=60)
    mine = await queue.enqueue(sid, _DANA.oid, capacity=9, lease_seconds=60)
    assert lapsing < live < mine
    await asyncio.sleep(0.8)

    row = (await _sessions_of(_client(_app(), _DANA)))[sid]

    assert row["turn_running"] is False
    assert [(t["ticket"], t["position"]) for t in row["queued"]] == [(mine, 1)], (
        "the position must count the live ticket ahead and not the lapsed one"
    )
    quiet_one = _sid("snap-lapsed-only")
    await _conversation(quiet_one, _DANA.oid)
    await SessionTurnClaims().claim(quiet_one, f"holder-gone-{_RUN}", 0.05, actor=_DANA.oid)
    await asyncio.sleep(0.3)
    assert quiet_one not in await _sessions_of(_client(_app(), _DANA)), "a lapsed claim is listed"


async def test_an_owner_who_is_also_listed_as_a_member_appears_once(durable: None) -> None:
    """The reach is a union, so a duplicate membership cannot duplicate the conversation."""
    await migrated_db_or_skip()
    sid = _sid("snap-dup")
    await _conversation(sid, _DANA.oid)
    await _launch(f"snap-dup-{sid}", sid, _DANA.oid)
    async with db.connection(settings.postgres_dsn) as conn:
        await conn.execute(
            "INSERT INTO session_members (session_id, actor) VALUES (%s, %s)", (sid, _DANA.oid)
        )
        await conn.commit()
    body = _client(_app(), _DANA).get("/activity").json()
    assert [r["session_id"] for r in body["sessions"]].count(sid) == 1
    rows = _client(_app(), _DANA).get("/sessions").json()
    assert [r["session_id"] for r in rows].count(sid) == 1


# --- a third person sees nothing of two others, of any kind -----------------------------------


async def test_a_third_person_gets_nothing_of_anothers_conversations_from_either_read(
    durable: None,
) -> None:
    """Alice's and Bob's launches, outcomes, questions and artefacts reach Carol by no route."""
    await migrated_db_or_skip()
    start = await ActivityReader().tail()
    sids = {}
    for owner in (_ALICE, _BOB):
        sid = sids[owner.oid] = _sid(f"third-{owner.oid[:3]}")
        await _conversation(sid, owner.oid)
        await _launch(f"third-run-{sid}", sid, owner.oid)
        await _launch(f"third-done-{sid}", sid, owner.oid)
        await PostgresJobLaunchStore().close(f"third-done-{sid}", "completed")
        await _pending(f"third-q-{sid}", sid)
        await record_session_event(
            sid, "awaiting-answer", {"request_id": f"third-q-{sid}", "subject": "secret"}
        )
        await record_session_event(
            sid,
            "exhibit",
            {
                "exhibit_id": f"x-{sid}",
                "revision": 1,
                "kind": "table",
                "title": "secret",
                "op": "created",
                "author_kind": "human",
                "author": owner.oid,
            },
        )

    carol = _client(_app(), _CAROL)
    snapshot = carol.get("/activity").text
    stream = await _collect(_CAROL.oid, start, polls=2)
    shown = snapshot + json.dumps(stream)

    for sid in sids.values():
        assert sid not in shown, f"Carol was shown conversation {sid}"
    # The positive control: each owner does see their own, on the same reads.
    alice_stream = await _collect(_ALICE.oid, start, polls=2, only=sids[_ALICE.oid])
    assert {e for e, _, _ in alice_stream} >= {
        "job_started",
        "job_completed",
        "awaiting_answer",
        "exhibit",
    }


# --- per-connection state is bounded -----------------------------------------------------------


def test_the_memory_of_reported_questions_is_bounded_and_forgetting_only_repeats(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stream open for days remembers at most the cap; an evicted question is merely re-sent."""
    monkeypatch.setattr(settings, "activity_awaiting_reported_max", 3)
    memory = routes_streams.new_awaiting_memory()
    for n in range(50):
        assert routes_streams.first_report_of(memory, f"r{n}", "waiting")
    assert len(memory) == 3
    assert not routes_streams.first_report_of(memory, "r49", "waiting")  # still remembered
    assert routes_streams.first_report_of(memory, "r49", "expired")  # a change is always news
    assert routes_streams.first_report_of(memory, "r0", "waiting")  # forgotten: sent again
    assert routes_streams.first_report_of(memory, "", "waiting")  # no id, no memory
    assert len(memory) == 3


def test_the_user_stream_remembers_a_bounded_number_of_questions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`_frames` writes through the bounded memory, whatever number of questions one poll brings."""
    monkeypatch.setattr(settings, "activity_awaiting_reported_max", 4)
    memory = routes_streams.new_awaiting_memory()
    events = [
        activity_module.EventRow(
            n, "s", "awaiting-answer", {"request_id": f"r{n}", "state": "waiting", "subject": "x"}
        )
        for n in range(1, 41)
    ]
    changes = activity_module.Changes(events, [], 40, 0)
    frames = routes_activity._frames(changes, routes_activity._Position(0, 0), memory)
    assert len(frames) == 40 and len(memory) == 4


# --- the list reads degrade, never fail --------------------------------------------------------


@pytest.mark.parametrize("which", ["sessions", "shared", "project"])
async def test_a_list_whose_flags_cannot_be_read_answers_200_with_quiet_rows(
    durable: None,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    which: str,
) -> None:
    """A pod ahead of its migrations (a missing table) costs the glyphs, not the navigation."""
    await migrated_db_or_skip()
    sid = _sid(f"flags-{which}")
    owner = _BOB.oid if which == "shared" else _ALICE.oid
    await _conversation(sid, owner)
    if which == "shared":
        await SessionMemberStore().add(sid, _ALICE.oid)
    app = _app()
    client = _client(app, _ALICE)
    path, params = "/sessions", {}
    if which == "shared":
        path = "/sessions/shared"
    if which == "project":
        project = (await projects.PostgresProjectStore().create(_ALICE.oid, "p", "", None)).id
        await projects.PostgresProjectStore().place(_ALICE.oid, sid, project)
        params = {"project": project}
    await _launch(f"running-{sid}", sid, owner)
    monkeypatch.setattr(
        activity_module,
        "_FLAGS",
        "SELECT 1 FROM a_table_no_migration_made WHERE actor = %s AND session_id = ANY(%s)",
    )
    caplog.set_level("ERROR", logger=activity_module.logger.name)

    answer = client.get(path, params=params)

    assert answer.status_code == 200
    (row,) = [r for r in answer.json() if r["session_id"] == sid]
    assert (row["turn_running"], row["jobs_running"]) == (False, 0)
    assert any(
        "conversation_flags" in r.getMessage() or "flags" in r.getMessage() for r in caplog.records
    )


async def _first_byte_and_end(app: FastAPI, path: str) -> tuple[float, float]:
    """Seconds until the response body is complete, and until the app has returned entirely."""
    loop = asyncio.get_running_loop()
    started = loop.time()
    sent: list[float] = []
    delivered = False

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: MutableMapping[str, Any]) -> None:
        nonlocal delivered
        if message["type"] == "http.response.body" and not message.get("more_body"):
            sent.append(loop.time() - started)
            delivered = True

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [(b"host", b"test")],
        "client": ("127.0.0.1", 1),
        "server": ("test", 80),
        "scheme": "http",
    }
    await app(scope, receive, send)
    assert delivered
    return sent[0], loop.time() - started


async def test_a_hung_broker_does_not_hold_the_conversation_list_back(
    durable: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reconcile of a listed page runs after the response, so its timeout is not the list's."""
    await migrated_db_or_skip()
    sid = _sid("hang-list")
    await _conversation(sid, _ALICE.oid)
    await _launch(f"open-{sid}", sid, _ALICE.oid)
    await _age(f"open-{sid}")

    async def hangs(job_id: str, run_id: str = "") -> RunOutcome:
        await asyncio.sleep(60)
        raise AssertionError("unreachable")

    monkeypatch.setattr(front_door, "run_state", hangs)
    monkeypatch.setattr(settings, "launch_reconcile_timeout_seconds", 1.5)
    app = _app()
    app.dependency_overrides[require_principal] = lambda: _ALICE

    answered, finished = await _first_byte_and_end(app, "/sessions")

    assert finished >= 1.4, "the test never exercised the hung status call"
    assert answered < finished - 1.0, f"the list waited {answered:.2f}s on a hung broker"


# --- the snapshot's job list --------------------------------------------------------------------


async def test_a_long_running_job_is_not_hidden_behind_newer_finished_ones(
    durable: None,
) -> None:
    """The per-session cap keeps running launches first; only finished rows are cut."""
    await migrated_db_or_skip()
    sid = _sid("act-cap-running")
    await _conversation(sid, _ALICE.oid)
    await _launch(f"long-{sid}", sid, _ALICE.oid)
    for n in range(settings.activity_snapshot_max_jobs_per_session + 5):
        await _launch(f"quick-{n:02d}-{sid}", sid, _ALICE.oid)
        await PostgresJobLaunchStore().close(f"quick-{n:02d}-{sid}", "completed")

    row = (await _sessions_of(_client(_app(), _ALICE)))[sid]

    assert [j["job_id"] for j in row["jobs_running"]] == [f"long-{sid}"]
    assert len(row["jobs_finished"]) == settings.activity_snapshot_max_jobs_per_session - 1


class _Recording:
    """A connection that remembers the statements it was asked to run, and runs them."""

    def __init__(self, inner: Any, log: list[str]) -> None:
        self._inner, self._log = inner, log

    async def execute(self, query: Any, *args: Any, **kwargs: Any) -> Any:
        self._log.append(str(query))
        return await self._inner.execute(query, *args, **kwargs)


async def test_every_activity_read_runs_with_the_jit_off(
    durable: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A busy person's snapshot crosses the JIT threshold; compiling costs more than it saves."""
    await migrated_db_or_skip()
    statements: list[str] = []
    real = ActivityReader._connection

    def recording(self: ActivityReader) -> Any:
        manager = real(self)

        class _Wrapped:
            async def __aenter__(self) -> Any:
                return _Recording(await manager.__aenter__(), statements)

            async def __aexit__(self, *exc: Any) -> Any:
                return await manager.__aexit__(*exc)

        return _Wrapped()

    monkeypatch.setattr(ActivityReader, "_connection", recording)
    reader = ActivityReader()
    since = datetime.now(UTC) - timedelta(hours=1)

    reads = {
        "snapshot": reader.snapshot(_ALICE.oid, [], since),
        "flags": reader.flags(_ALICE.oid, ["x"]),
        "open_runs": reader.open_runs(_ALICE.oid),
        "tail": reader.tail(),
        "changes": reader.changes(_ALICE.oid, [], 0, 0),
        "open_at_tail": reader.open_at_tail(_ALICE.oid, []),
    }
    for name, read in reads.items():
        statements.clear()
        await read
        assert statements and statements[0] == "SET LOCAL jit = off", name


async def test_the_settings_take_effect_in_the_transaction_the_read_runs_in(
    durable: None,
) -> None:
    """A `SET LOCAL` outside a transaction would be sent and silently do nothing."""
    await migrated_db_or_skip()
    reader = ActivityReader()
    async with reader._read() as conn:
        assert (await (await conn.execute("SHOW jit")).fetchone()) == ("off",)
    async with reader._read(repeatable=True) as conn:
        assert (await (await conn.execute("SHOW transaction_isolation")).fetchone()) == (
            "repeatable read",
        )
        assert (await (await conn.execute("SHOW jit")).fetchone()) == ("off",)


async def test_a_new_stream_reads_its_start_under_one_snapshot(
    durable: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The tail and the rows it accounts for come from one repeatable-read transaction."""
    await migrated_db_or_skip()
    statements: list[str] = []
    real = ActivityReader._connection

    def recording(self: ActivityReader) -> Any:
        manager = real(self)

        class _Wrapped:
            async def __aenter__(self) -> Any:
                return _Recording(await manager.__aenter__(), statements)

            async def __aexit__(self, *exc: Any) -> Any:
                return await manager.__aexit__(*exc)

        return _Wrapped()

    monkeypatch.setattr(ActivityReader, "_connection", recording)
    await ActivityReader().open_at_tail(_ALICE.oid, [])
    assert "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ" in statements
    assert statements.index("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ") < min(
        i for i, s in enumerate(statements) if "max(id)" in s
    )


async def test_a_row_that_commits_after_the_streams_snapshot_is_news_even_below_the_tail(
    durable: None,
) -> None:
    """A launch seq is taken before its row commits: one below the tail can appear afterwards."""
    await migrated_db_or_skip()
    sid = _sid("ev-open-race")
    await _conversation(sid, _ALICE.oid)
    stream = user_event_frames(
        _ALICE.oid, [], None, reader=ActivityReader(), poll_seconds=0, max_polls=4
    )
    async with (
        db.connection(settings.postgres_dsn) as slow,
        db.connection(settings.postgres_dsn) as fast,
    ):
        await _insert_launch_uncommitted(slow, f"slow-{sid}", sid)
        await _insert_launch_uncommitted(fast, f"fast-{sid}", sid)
        await fast.commit()
        ready = await anext(stream)
        assert ready["event"] == "stream_ready"
        await slow.commit()
        arrived = await _next_of(stream, sid)
    assert arrived["job_id"] == f"slow-{sid}", "the late commit was counted as already seen"


# --- the stream's lifetime and its failures ----------------------------------------------------


async def test_a_user_stream_ends_at_its_age_cap_and_the_reconnect_is_a_new_request(
    durable: None,
) -> None:
    """The identity was read once at connect; past the cap the stream stops so it is read again."""
    await migrated_db_or_skip()
    ticks = iter([0.0, 899.0, 901.0])
    stream = user_event_frames(
        _ALICE.oid,
        [],
        None,
        reader=ActivityReader(),
        poll_seconds=0,
        max_seconds=900.0,
        clock=lambda: next(ticks),
    )
    events = []
    with pytest.raises(routes_activity.StreamIdentityExpired):
        async for frame in stream:
            events.append(frame["event"])
    assert events == ["stream_ready"], "the stream ran a poll past the cap"
    assert next(ticks, None) is None, "the cap was not checked once per poll"


def test_the_stream_lifetime_cap_is_a_quarter_hour() -> None:
    assert settings.activity_stream_max_seconds == 15 * 60


async def _drain(frames: AsyncIterator[dict[str, str]]) -> list[dict[str, Any]]:
    return [json.loads(f["data"]) async for f in routes_activity.guarded_frames(frames, "cid-1")]


async def _raising(exc: BaseException) -> AsyncIterator[dict[str, str]]:
    yield {"event": "stream_ready", "data": json.dumps({"type": "stream_ready"})}
    raise exc


@pytest.mark.parametrize(
    ("exc", "code", "retryable"),
    [
        (routes_activity.StreamIdentityExpired(), "stream_lagged", True),
        (ConnectionError("pool gone"), "storage_unavailable", True),
        (TimeoutError("slow"), "storage_unavailable", True),
        (psycopg.errors.UndefinedTable("no table"), "storage_unavailable", True),
        (psycopg.OperationalError("connection lost"), "storage_unavailable", True),
        (psycopg.errors.QueryCanceled("statement timeout"), "storage_unavailable", True),
        (psycopg.errors.DataError("a row this build cannot read"), "internal", False),
        (psycopg.errors.IntegrityError("duplicate"), "internal", False),
        (ValueError("a row this build cannot read"), "internal", False),
        (KeyError("payload"), "internal", False),
    ],
)
async def test_a_stream_failure_is_retryable_only_when_a_retry_could_help(
    exc: BaseException, code: str, retryable: bool, caplog: pytest.LogCaptureFixture
) -> None:
    """A deterministic bad row must not become an endless reconnect loop."""
    caplog.set_level("ERROR", logger=routes_activity.logger.name)
    frames = await _drain(_raising(exc))
    error = frames[-1]
    assert (error["code"], error["retryable"], error["correlation_id"]) == (
        code,
        retryable,
        "cid-1",
    )
    logged_as_error = [r for r in caplog.records if r.levelname == "ERROR"]
    assert bool(logged_as_error) == (code == "internal")


# --- the indexes the reads rely on -------------------------------------------------------------


async def test_the_activity_read_indexes_exist() -> None:
    await migrated_db_or_skip()
    async with db.connection(settings.postgres_dsn) as conn:
        cursor = await conn.execute(
            "SELECT indexname FROM pg_indexes WHERE schemaname = current_schema() "
            "AND indexname = ANY(%s)",
            (
                [
                    "job_launches_running_idx",
                    "job_launches_actor_ended_idx",
                    "pending_requests_waiting_session_idx",
                ],
            ),
        )
        found = {row[0] for row in await cursor.fetchall()}
    assert len(found) == 3, found

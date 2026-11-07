"""What the caller's conversations are doing: a snapshot (`GET /activity`) and one stream per user.

`GET /activity` is the authority: every conversation the caller owns or was let into that has a turn
running, a message of theirs queued, a job running or finished since `since`, or a question waiting.
`GET /events` is the notification channel over the same data: ONE server-sent stream per person,
resumed by `Last-Event-ID`, carrying job starts and outcomes, open questions and artefact writes
for all of the caller's conversations. It reads `session_events` and `job_launches` without
claiming anything, so the per-conversation stream and the model's next-turn claim are unaffected.
It is at-least-once and a hint: a client that reconnects after a gap re-reads `GET /activity`. A
deployment with no durable session store has no conversation list: `GET /activity` answers an empty
one with `durable: false` (as `GET /sessions` does) and `GET /events` is a 501.
"""

import asyncio
import logging
import re
import time
from collections.abc import AsyncIterator, Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal

import psycopg
from fastapi import FastAPI, HTTPException, Query, Request
from sse_starlette.sse import EventSourceResponse

from chemclaw.agent.activity import (
    CHANGES_LOOKBACK,
    CURSOR_FLOOR_SPAN,
    ActivityJob,
    ActivityReader,
    Changes,
    LaunchChange,
    reconcile_open_launches,
)
from chemclaw.agent.job_launches import StatusOf
from chemclaw.agent.session_events import SessionEvent
from chemclaw.agent.session_store import SessionOwnerStore
from chemclaw.api import app as front_door
from chemclaw.api.deps import CurrentUser
from chemclaw.api.events import (
    TURN_EVENT_REF,
    ErrorCode,
    ErrorEvent,
    JobCompletedEvent,
    JobFailedEvent,
    JobStartedEvent,
    StreamReadyEvent,
    sse_frame,
)
from chemclaw.api.routes.pending import routing_identities
from chemclaw.api.routes.streams import (
    SlotBoundEventStream,
    awaiting_event,
    awaiting_key,
    exhibit_event,
    first_report_of,
    new_awaiting_memory,
    newest_per_state,
    spread_poll_interval,
)
from chemclaw.api.schemas import (
    ActivityJobOut,
    ActivityOut,
    ActivityQueuedOut,
    SessionActivityOut,
)
from chemclaw.api.state import state, take_event_stream_slot
from chemclaw.core.bounded import BoundedLru
from chemclaw.core.config import settings
from chemclaw.core.errors import SubsystemUnavailableError
from chemclaw.core.identity_context import get_current_correlation_id
from chemclaw.core.metrics import METRICS
from chemclaw.durable.awaiting import AWAITING_KIND
from chemclaw.durable.template_job import TEMPLATE_JOB_FAMILY
from chemclaw.exhibits.models import PUSH_KIND as EXHIBIT_PUSH_KIND

logger = logging.getLogger(__name__)

#: How far back `jobs_finished` looks when the caller names no `since`.
ACTIVITY_DEFAULT_WINDOW = timedelta(hours=1)
#: The furthest back `since` may reach; an older value is clamped, not refused, so a client that
#: was closed for a weekend asks the same question as one closed for an hour.
ACTIVITY_MAX_WINDOW = timedelta(days=7)

#: A poll in this many reconciles the actor's open launches against Temporal. With the shipped poll
#: interval that is every few tens of seconds, under the reconcile's own per-run rate limit, so
#: most passes ask nothing.
RECONCILE_EVERY_POLLS = 10

#: How long one user stream stays open. The caller's identity and roles are read once, when the
#: stream opens, so the stream ends (with a retryable error frame) at this age and the reconnect
#: (`Last-Event-ID`) is authenticated afresh: a person who left a group or whose token was revoked
#: is cut off within this time. `Principal` carries no token expiry to end it sooner.
USER_STREAM_MAX_SECONDS = 15 * 60

#: The header, and the `detail`, of the 429 for the per-user stream cap. The rate limiter's 429 on
#: the same route carries `Retry-After`; this one never does, so a client tells them apart by that.
STREAM_CAP_HEADER = "X-Chemclaw-Stream-Cap"
STREAM_CAP_DETAIL = "event stream cap reached"

# `<newest session_events id>-<newest job_launches seq>`: both counters in one opaque token, the
# SSE `id:` of every frame and the value `Last-Event-ID` carries back.
_CURSOR = re.compile(r"^([0-9]{1,18})-([0-9]{1,18})$")


class StreamIdentityExpired(Exception):
    """A user stream reached `USER_STREAM_MAX_SECONDS`; its client reconnects to be re-checked."""


def format_cursor(event_id: int, seq: int) -> str:
    """The cursor token for a stream position."""
    return f"{event_id}-{seq}"


def parse_cursor(raw: str) -> tuple[int, int]:
    """A cursor token's `(event id, launch seq)`; `ValueError` for text not minted here."""
    match = _CURSOR.fullmatch(raw.strip())
    if match is None:
        raise ValueError("not an events cursor")
    return int(match.group(1)), int(match.group(2))


def start_cursor(last_event_id: str | None, after: str | None) -> tuple[int, int] | None:
    """The cursor a stream request resumes from: the header, else `after`, else none (start now).

    The header wins because it is what a reconnecting `EventSource` sends and `after` is the
    fallback for a client that cannot set it; a blank value counts as absent. `ValueError` for a
    cursor this service did not mint.
    """
    raw = last_event_id or after
    return parse_cursor(raw) if raw else None


def _window(since: datetime | None, now: datetime) -> datetime:
    """The lower bound for finished jobs: `since` clamped into `[now - 7 days, now]`."""
    if since is None:
        return now - ACTIVITY_DEFAULT_WINDOW
    if since.tzinfo is None:
        since = since.replace(tzinfo=UTC)
    return min(max(since, now - ACTIVITY_MAX_WINDOW), now)


def _job_out(job: ActivityJob) -> ActivityJobOut:
    """A launch as the wire shape."""
    return ActivityJobOut(
        job_id=job.job_id,
        kind=job.kind,
        plan_step=job.plan_step,
        started_at=job.started_at,
        ended_at=job.ended_at,
        state=job.state,
    )


async def get_activity(
    request: Request,
    principal: CurrentUser,
    since: Annotated[
        datetime | None,
        Query(
            description="Report jobs that finished at or after this instant (ISO-8601). Defaults "
            "to the last hour; clamped to the last seven days and to now."
        ),
    ] = None,
) -> ActivityOut:
    """The caller's conversations that have something live or recent, in one answer.

    A conversation is listed when a turn is running on it (whoever sent it), the caller has a
    message queued in it, a job launched from it is running or ended since `since`, or a question
    in it waits on the caller. Scoped to conversations the caller owns or was let into; nothing of
    anyone else's appears. A deployment with the in-process session store has no conversation list
    and answers an empty one with `durable: false`, as `GET /sessions` does.
    """
    now = datetime.now(UTC)
    window = _window(since, now)
    owners = state(request).session_owners
    if not isinstance(owners, SessionOwnerStore):
        return ActivityOut(since=window, generated_at=now, durable=False, sessions=[])
    reader = ActivityReader()
    # Before the read, so the answer already shows what Temporal says has ended. A cancel, terminate
    # or timeout runs no workflow code, so only this closes those launches.
    await reconcile_open_launches(reader, principal.oid, front_door.run_state)
    rows = await reader.snapshot(principal.oid, routing_identities(principal), window)
    sessions = [
        SessionActivityOut(
            session_id=row.session_id,
            title=row.title,
            owned=row.owner == principal.oid,
            updated_at=row.updated_at,
            turn_running=row.turn_running,
            queued=[
                ActivityQueuedOut(ticket=t.ticket, enqueued_at=t.enqueued_at, position=t.position)
                for t in row.queued
            ],
            jobs_running=[_job_out(j) for j in row.jobs if j.state == "running"],
            jobs_finished=[_job_out(j) for j in row.jobs if j.state != "running"],
            awaiting=row.awaiting,
        )
        for row in rows
    ]
    return ActivityOut(since=window, generated_at=now, durable=True, sessions=sessions)


#: A launch's end state as the frame's `outcome`; any other end state reads as a failure.
_OUTCOME: dict[str, Literal["failed", "cancelled", "unknown"]] = {
    "cancelled": "cancelled",
    "unknown": "unknown",
}
#: The words of a `job_failed` frame whose launch has no failure reason of its own.
_DEFAULT_REASON = {
    "failed": "the job failed",
    "cancelled": "the job was cancelled",
    "unknown": "the job ended and left no record of how",
}


def _completion_summary(change: LaunchChange) -> dict[str, object]:
    """The `summary` of a completion frame: what the conversation's own push-back carried.

    That is the payload `GET /sessions/{id}/events` sends, so a surface renders both alike: a
    report's `exhibit_id`, `note_id` and `note_ref`, a template's `template` and `degraded`. The
    push can lag the launch's close (a connector or template run closes with its record, then
    pushes) or be gone; the frame then carries the same keys from the job's record, where it has
    one. A report has none, and its close follows its push.
    """
    if change.pushed:
        return {**change.pushed, "job_id": change.job_id}
    summary: dict[str, object] = {"job_id": change.job_id}
    if change.connector == TEMPLATE_JOB_FAMILY:
        summary["template"] = change.job
    else:
        if change.connector:
            summary["connector"] = change.connector
        if change.job:
            summary["job"] = change.job
    if change.summary:
        summary["summary"] = change.summary
    if change.degraded:
        summary["degraded"] = change.degraded
    return summary


def _launch_frame(change: LaunchChange) -> JobStartedEvent | JobCompletedEvent | JobFailedEvent:
    """The event a launch's current state is: started while running, else its outcome.

    The outcome words come from the job's record when it has one; a run closed by the reconcile (or
    whose record was not written) carries none, and the frame says so rather than inventing a
    summary.
    """
    if change.state == "running":
        return JobStartedEvent(
            job_id=change.job_id,
            kind=change.kind,
            plan_step=change.plan_step,
            session_id=change.session_id,
        )
    if change.state == "completed":
        return JobCompletedEvent(
            job_id=change.job_id, summary=_completion_summary(change), session_id=change.session_id
        )
    outcome = _OUTCOME.get(change.state, "failed")
    reason = change.failure_reason or _DEFAULT_REASON[outcome]
    return JobFailedEvent(
        job_id=change.job_id, reason=reason, outcome=outcome, session_id=change.session_id
    )


class _Position:
    """A stream's place in the two counters it follows, and what it has already sent.

    Rows are re-read from `CHANGES_LOOKBACK` behind the position because a counter value can become
    visible after a higher one; `sent_*` is what stops that re-read repeating a frame within this
    connection. Only values still inside the lookback are kept, so the sets stay bounded.
    """

    def __init__(self, event_id: int, seq: int) -> None:
        """Start at `(event_id, seq)`, having sent nothing."""
        self.event_id = event_id
        self.seq = seq
        self.sent_events: set[int] = set()
        self.sent_launches: set[int] = set()

    def cursor(self) -> str:
        """The token for this position."""
        return format_cursor(self.event_id, self.seq)

    def advance(self, changes: Changes) -> None:
        """Move past everything in `changes` and forget what fell out of the lookback."""
        self.event_id = max(self.event_id, changes.next_event)
        self.seq = max(self.seq, changes.next_seq)
        self.sent_events = {i for i in self.sent_events if i > self.event_id - CHANGES_LOOKBACK}
        self.sent_launches = {i for i in self.sent_launches if i > self.seq - CHANGES_LOOKBACK}


def resume_position(start: tuple[int, int], tail: tuple[int, int]) -> tuple[int, int]:
    """Where a stream resumed from cursor `start` actually reads from, given the current `tail`.

    Each counter is clamped into `[tail - CURSOR_FLOOR_SPAN, tail]`. A value past the tail (a
    cursor from a database that was restored, or one made up) would otherwise freeze that half of
    the stream until the counter caught up; a value far behind it (`0-0`) would make every poll
    scan the whole history.
    """
    return (
        max(min(start[0], tail[0]), tail[0] - CURSOR_FLOOR_SPAN, 0),
        max(min(start[1], tail[1]), tail[1] - CURSOR_FLOOR_SPAN, 0),
    )


async def user_event_frames(
    actor: str,
    routes: Sequence[str],
    start: tuple[int, int] | None,
    *,
    reader: ActivityReader,
    poll_seconds: float,
    status_of: StatusOf | None = None,
    max_polls: int | None = None,
    max_seconds: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> AsyncIterator[dict[str, str]]:
    """The user stream's frames: a `stream_ready`, then every change in the actor's conversations.

    `start` is a cursor to resume from, replaying the lookback (a client deduplicates; a missed
    frame is worse), or `None` for a new connection, which starts at the tail and replays nothing.
    A resume cursor outside the readable range is moved into it (`resume_position`), and the
    `stream_ready` cursor then differs from the one sent: that is the signal to re-read
    `GET /activity`. Each frame's `id:` is the position after it. `routes` are the names a
    question can be asked of the actor under. With `status_of`, the actor's launches that Temporal
    says have ended are closed every `RECONCILE_EVERY_POLLS` polls, and the closes arrive as
    frames. `max_polls` bounds the loop for tests. Past `max_seconds` on `clock` the stream raises
    `StreamIdentityExpired` before reading again, so the caller can end it for a re-authenticated
    reconnect.

    A new connection reads the tail and the rows already visible under one snapshot
    (`ActivityReader.open_at_tail`): those are history; a row that commits afterwards is news even
    when its id is below the tail.
    """
    opened = clock()
    if start is None:
        tail, seen = await reader.open_at_tail(actor, routes)
        position = _Position(*tail)
        position.sent_events.update(e.id for e in seen.events)
        position.sent_launches.update(c.seq for c in seen.launches)
    else:
        position = _Position(*resume_position(start, await reader.tail()))
    yield sse_frame(
        StreamReadyEvent(cursor=position.cursor()),
        event_id=position.cursor(),
    )
    awaiting_reported = new_awaiting_memory()
    polls = 0
    while max_polls is None or polls < max_polls:
        if max_seconds is not None and clock() - opened >= max_seconds:
            raise StreamIdentityExpired
        if status_of is not None and polls % RECONCILE_EVERY_POLLS == 0:
            await reconcile_open_launches(reader, actor, status_of)
        changes = await reader.changes(
            actor, routes, position.event_id - CHANGES_LOOKBACK, position.seq - CHANGES_LOOKBACK
        )
        for frame in _frames(changes, position, awaiting_reported):
            yield frame
        position.advance(changes)
        polls += 1
        if max_polls is None or polls < max_polls:
            await asyncio.sleep(poll_seconds)


def _frames(
    changes: Changes, position: _Position, awaiting_reported: BoundedLru[str, str]
) -> list[dict[str, str]]:
    """The frames for the rows in `changes` not yet sent on this connection, in cursor order."""
    frames: list[dict[str, str]] = []
    new_events = [e for e in changes.events if e.id not in position.sent_events]
    position.sent_events.update(e.id for e in new_events)
    batch = [
        SessionEvent(session_id=e.session_id, kind=e.kind, payload=e.payload, event_id=e.id)
        for e in new_events
    ]
    for pushed in newest_per_state(batch):
        cursor = format_cursor(pushed.event_id or position.event_id, position.seq)
        if pushed.kind == AWAITING_KIND:
            request_id, state_now = awaiting_key(pushed)
            if first_report_of(awaiting_reported, request_id, state_now):
                frames.append(awaiting_event(pushed.payload, pushed.session_id, event_id=cursor))
        elif pushed.kind == EXHIBIT_PUSH_KIND:
            exhibit = exhibit_event(pushed.payload, pushed.session_id)
            if exhibit is not None:
                frames.append(sse_frame(exhibit, event_id=cursor))
    for change in changes.launches:
        if change.seq in position.sent_launches:
            continue
        position.sent_launches.add(change.seq)
        frames.append(
            sse_frame(_launch_frame(change), event_id=format_cursor(position.event_id, change.seq))
        )
    return frames


async def user_events(
    request: Request,
    principal: CurrentUser,
    after: Annotated[
        str | None,
        Query(description="A cursor to resume from, for a client that cannot send Last-Event-ID."),
    ] = None,
) -> EventSourceResponse:
    """ONE server-sent stream of everything that happens in the caller's conversations.

    Job starts and outcomes (`job_started`, `job_completed`, `job_failed`), open questions
    (`awaiting_answer`) and artefact writes (`exhibit`), each carrying its `session_id`; the first
    frame is `stream_ready`. Every frame's `id:` is a cursor; reconnecting with `Last-Event-ID`
    (or `?after=`) resumes from there and may repeat a recent frame, never skip one still stored.
    Without a cursor it starts at "now". It claims nothing, so the per-conversation stream and the
    model's own pickup of results are unaffected. It is a notification: the state to render is
    `GET /activity`. Holds one slot of `service_max_event_streams_per_user`: 429 past it, marked by
    `X-Chemclaw-Stream-Cap` and without `Retry-After`. 501 on a deployment with no durable session
    store, where there is nothing to follow.
    """
    try:
        start = start_cursor(request.headers.get("last-event-id"), after)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="not an events cursor") from exc
    # Before the slot: a deployment with no durable store has nothing to follow, and saying so is
    # the signal a client needs to fall back to the per-conversation streams.
    if not isinstance(state(request).session_owners, SessionOwnerStore):
        raise HTTPException(
            status_code=501,
            detail="the event stream needs a durable session store; this deployment has none",
        )
    correlation_id = get_current_correlation_id() or ""
    release_slot = take_event_stream_slot(state(request).event_streams, principal.oid)
    if release_slot is None:
        METRICS.increment("chemclaw_event_streams_rejected_total")
        # No `Retry-After`, unlike the rate limiter's 429 on this route: a client that reads that
        # header as "slow down" must not read this as the same thing. This cap clears when one of
        # the caller's own streams closes, so the machine-readable marker is a header of its own.
        raise HTTPException(
            status_code=429,
            detail=STREAM_CAP_DETAIL,
            headers={STREAM_CAP_HEADER: "1"},
        )

    frames = user_event_frames(
        principal.oid,
        routing_identities(principal),
        start,
        reader=ActivityReader(),
        poll_seconds=spread_poll_interval(),
        status_of=front_door.run_state,
        max_seconds=USER_STREAM_MAX_SECONDS,
    )
    handed_off = False
    try:
        response = SlotBoundEventStream(
            guarded_frames(frames, correlation_id),
            release=release_slot,
            ping=settings.service_sse_ping_seconds,
            send_timeout=settings.service_sse_send_timeout_seconds,
            session_id="(user stream)",
        )
        handed_off = True
        return response
    finally:
        if not handed_off:
            release_slot()


#: What a stream failure is called to the client. A lost connection, a statement timeout, a missing
#: table during a rollout or an unreachable broker is worth retrying; an identity that has aged out
#: is retried to be re-checked; anything else (a `DataError` from a bad row, a programming error) is
#: a fault in the stream's own code or data, where an automatic reconnect would meet it again.
_RETRYABLE_STORAGE_FAULTS = (
    psycopg.OperationalError,
    psycopg.errors.UndefinedTable,
    ConnectionError,
    TimeoutError,
    SubsystemUnavailableError,
)


async def guarded_frames(
    frames: AsyncIterator[dict[str, str]], correlation_id: str
) -> AsyncIterator[dict[str, str]]:
    """`frames`, ending in an `error` frame (never an exception) when they stop.

    `StreamIdentityExpired` -> `stream_lagged`, retryable: the stream is simply reopened (the
    reconnect re-runs authentication). A database or broker fault -> `storage_unavailable`,
    retryable, counted as an outage. Any other exception -> `internal`, not retryable, logged as an
    error with its trace: a bad row would otherwise reconnect and fail in a loop. `Exception` only,
    so a client disconnect is not reported as a fault.
    """
    message: str
    code: ErrorCode
    retryable: bool
    try:
        async for frame in frames:
            yield frame
        return
    except StreamIdentityExpired:
        message, code, retryable = (
            "The event stream was renewed; reconnect to resume.",
            "stream_lagged",
            True,
        )
    except _RETRYABLE_STORAGE_FAULTS as exc:
        METRICS.increment("chemclaw_db_unavailable_total")
        logger.warning("user event stream ended: %s", exc)
        message, code, retryable = (
            "The connection to the event stream was lost; reconnect to resume.",
            "storage_unavailable",
            True,
        )
    except Exception:
        logger.exception("user event stream failed")
        message, code, retryable = (
            "The event stream failed; read the activity list instead.",
            "internal",
            False,
        )
    yield sse_frame(
        ErrorEvent(message=message, code=code, retryable=retryable, correlation_id=correlation_id)
    )


def register(app: FastAPI) -> None:
    """Attach this module's routes to `app` — called once, by `create_app` only.

    App decorators, not an `APIRouter`; see `chemclaw/api/routes/jobs.py`'s `register`.
    """
    app.get("/activity")(get_activity)
    app.get(
        "/events",
        responses={
            200: {
                "description": "One SSE frame per change in any of the caller's conversations. The "
                "first is `stream_ready`; its `cursor` is where this connection reads from, and "
                "when it differs from the cursor sent the client re-reads `GET /activity`.",
                "content": {"text/event-stream": {"schema": {"$ref": TURN_EVENT_REF}}},
            },
            429: {
                "description": "Either the request rate limit (`Retry-After`, seconds) or the "
                "caller already holds the most event streams allowed, shared with the "
                "per-conversation streams (`X-Chemclaw-Stream-Cap: 1`, no `Retry-After`). A cap "
                "refusal clears when one of the caller's own streams closes, so waiting does not "
                "help.",
                "headers": {
                    "Retry-After": {"schema": {"type": "string"}, "description": "Seconds."},
                    STREAM_CAP_HEADER: {
                        "schema": {"type": "string"},
                        "description": "`1` on the stream-cap refusal only.",
                    },
                },
            },
            501: {
                "description": "This deployment has no durable session store, so there is no "
                "conversation list to follow. The per-conversation streams "
                "(`GET /sessions/{id}/events`) need Postgres for their mailbox too; this refusal "
                "is the signal that this route is not available here."
            },
        },
    )(user_events)

"""What a person's conversations are doing right now, read from the durable stores.

Two readers over the same tables, for the two ways a surface asks:

- `snapshot` answers "what is live or recent" in one bounded statement, over the sessions the
  person owns or was let into: a turn running, their own queued messages, running and recently ended
  jobs (`job_launches`), and how many open questions wait on them. It is the authority.
- `changes` answers "what happened after this cursor" for the user event stream: new rows of
  `session_events` of the kinds a person watches, and launches whose `seq` moved. It never claims or
  consumes anything, so the model runner's destructive claim of `session_events` and the per-session
  push-back stream are untouched; consumed rows stay readable until the retention sweep removes
  them (never, at the shipped `retention_session_events_days = 0`).

Every read joins through `session_owners`/`session_members` for the caller, so a person sees
sessions that are theirs and nothing else (`session_turns` and `job_launches` carry no person to
filter by on their own). `reconcile_open_launches` is the one write here: it closes launches whose
run Temporal reports ended, for the reads that list them. Every read runs with the JIT off: the
snapshot's planner cost for a busy person crosses the threshold that turns it on, and compiling
costs more than the statement. Postgres-backed; a deployment with the
in-process store has no conversation list to read and gets none (`GET /sessions` answers the same).
"""

import logging
from collections.abc import AsyncIterator, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import datetime
from typing import Any, NamedTuple

import psycopg
from psycopg.rows import TupleRow

from chemclaw.agent.job_launches import (
    RECONCILE_AFTER_SECONDS,
    OpenRun,
    StatusOf,
    reconcile,
)
from chemclaw.agent.session_store import _session_connection, _session_dsn
from chemclaw.core.metrics_bridge import degraded
from chemclaw.durable.awaiting import AWAITING_KIND

logger = logging.getLogger(__name__)

#: Most sessions a snapshot examines by recency. Sessions older than the newest N are still
#: included when the person has something queued or a job of their own in the window.
SNAPSHOT_MAX_SESSIONS = 200
#: Most job rows reported per session; a conversation with more running is not a case to enumerate.
SNAPSHOT_MAX_JOBS_PER_SESSION = 20
#: How many ids/sequence values behind the cursor a poll re-reads. A value is assigned before its
#: row commits, so a lower one can become visible after a higher one has been read; the stream
#: deduplicates what it already sent.
CHANGES_LOOKBACK = 200
#: Rows one `changes` read returns per table; a larger backlog arrives over the next polls. Above
#: the lookback, so a full page always reaches past the rows the lookback re-reads and the position
#: moves.
CHANGES_PAGE = 2 * CHANGES_LOOKBACK

#: Most open runs one `open_runs` read returns: enough that a person's runs the reconcile has just
#: asked about do not hide the ones it has not, few enough to read cheaply.
OPEN_RUNS_MAX = 50

#: Event kinds the user stream reports from `session_events`. Job outcomes come from
#: `job_launches` instead: a push-back row is addressed to one conversation, a launch to each.
USER_STREAM_EVENT_KINDS = (AWAITING_KIND, "exhibit")

#: How far behind the newest counter value a resumed stream may start. A cursor older than this
#: (a client away for a long while, or one that sent `0-0`) starts here instead, so a resume never
#: scans more than a bounded range of `session_events` and `job_launches`; the client learns of it
#: from `stream_ready` carrying a different cursor than it sent.
CURSOR_FLOOR_SPAN = 10 * CHANGES_LOOKBACK


class QueuedTicket(NamedTuple):
    """One of the caller's own messages waiting in a session's line."""

    ticket: int
    enqueued_at: datetime
    position: int


class ActivityJob(NamedTuple):
    """A job a session launched: running, or ended inside the window."""

    job_id: str
    kind: str
    plan_step: str
    started_at: datetime
    ended_at: datetime | None
    state: str


class SessionActivity(NamedTuple):
    """One session's live and recent activity, as the caller may see it."""

    session_id: str
    owner: str | None
    title: str | None
    updated_at: datetime | None
    turn_running: bool
    queued: tuple[QueuedTicket, ...]
    jobs: tuple[ActivityJob, ...]
    awaiting: int


class SessionFlags(NamedTuple):
    """The three facts a conversation list row carries beside its name."""

    turn_running: bool
    jobs_running: int
    project_id: str | None


#: A row's flags when none could be read for it: no turn, no job, not filed.
QUIET_FLAGS = SessionFlags(turn_running=False, jobs_running=0, project_id=None)


class LaunchChange(NamedTuple):
    """A launch whose state moved, joined to the finished job's record where there is one."""

    seq: int
    job_id: str
    session_id: str
    kind: str
    plan_step: str
    state: str
    summary: str
    job: str
    connector: str
    failure_reason: str
    #: The `job_completed` payload this conversation's push-back carried for the job, if one is
    #: still stored: the one place a report's artefact and note links exist.
    pushed: dict[str, Any] | None
    #: The record's `result.degraded` (steps a template ran without), if it has one.
    degraded: dict[str, Any] | None


class EventRow(NamedTuple):
    """One `session_events` row of a kind the user stream reports."""

    id: int
    session_id: str
    kind: str
    payload: dict[str, Any]


class Changes(NamedTuple):
    """What a `changes` read found, in cursor order, and where the next read should start.

    `next_event` and `next_seq` are the position reached: the high-water mark read before the page
    when the page was short (everything up to it that is visible has been returned, including the
    other people's rows this caller never sees), else the last row returned.
    """

    events: list[EventRow]
    launches: list[LaunchChange]
    next_event: int
    next_seq: int


# The sessions the caller may reach: owned, or admitted to. A UNION (not UNION ALL) so a session
# the owner also lists as a member appears once.
_MINE = (
    "SELECT o.session_id, o.owner, o.title, o.updated_at FROM session_owners o "
    "WHERE o.owner = %(actor)s "
    "UNION "
    "SELECT o.session_id, o.owner, o.title, o.updated_at FROM session_members m "
    "JOIN session_owners o ON o.session_id = m.session_id WHERE m.actor = %(actor)s"
)  # fmt: skip
_MINE_IDS = (
    "SELECT session_id FROM session_owners WHERE owner = %(actor)s "
    "UNION SELECT session_id FROM session_members WHERE actor = %(actor)s"
)

# One statement. `cand` is the newest N of the caller's sessions plus any older one where they have
# a queued message or launched a job in the window (those are found by the caller's own rows, via
# the `sender` and `actor` indexes). The outer WHERE keeps only a session with something to say.
# `session_turns` has no tenant column and names no person, so it is reached only through `cand`.
# Open questions follow `routes/pending._may_answer`: unrouted, or routed to one of the caller's
# names, and never the caller's own approval request. A session's job cap takes running launches
# first, so a long run is never hidden behind newer finished ones.
_SNAPSHOT = f"""
WITH mine AS ({_MINE}),
recent AS (
    SELECT * FROM mine ORDER BY updated_at DESC NULLS LAST LIMIT %(cap)s
),
own_activity AS (
    SELECT m.* FROM mine m WHERE m.session_id IN (
        SELECT session_id FROM job_launches
         WHERE actor = %(actor)s AND (state = 'running' OR ended_at >= %(since)s)
        UNION
        SELECT session_id FROM session_turn_queue
         WHERE sender = %(actor)s AND lease_until > now()
    )
),
cand AS (SELECT * FROM recent UNION SELECT * FROM own_activity),
detail AS (
    SELECT c.session_id, c.owner, c.title, c.updated_at,
        EXISTS (SELECT 1 FROM session_turns t WHERE t.session_id = c.session_id
                 AND t.expires_at > now() AND t.actor IS NOT NULL) AS turn_running,
        COALESCE((SELECT json_agg(json_build_object(
                    'ticket', q.ticket, 'enqueued_at', q.enqueued_at,
                    'position', (SELECT count(*) FROM session_turn_queue a
                                  WHERE a.session_id = q.session_id AND a.ticket < q.ticket
                                    AND a.lease_until > now())) ORDER BY q.ticket)
                    FROM session_turn_queue q
                   WHERE q.session_id = c.session_id AND q.sender = %(actor)s
                     AND q.lease_until > now()), '[]'::json) AS queued,
        COALESCE((SELECT json_agg(json_build_object(
                    'job_id', j.job_id, 'kind', j.kind, 'plan_step', j.plan_step,
                    'started_at', j.started_at, 'ended_at', j.ended_at, 'state', j.state)
                    ORDER BY j.started_at DESC)
                    FROM (SELECT * FROM job_launches x WHERE x.session_id = c.session_id
                             AND (x.state = 'running' OR x.ended_at >= %(since)s)
                           ORDER BY (x.state = 'running') DESC, x.started_at DESC
                           LIMIT %(jobs)s) j), '[]'::json) AS jobs,
        (SELECT count(*) FROM pending_requests r
          WHERE r.session_id = c.session_id AND r.state = 'waiting'
            AND (r.asked_of = '' OR r.asked_of = ANY(%(routes)s))
            AND NOT (r.kind = 'approval' AND r.requested_by = %(actor)s)) AS awaiting
    FROM cand c
)
SELECT session_id, owner, title, updated_at, turn_running, queued, jobs, awaiting
FROM detail
WHERE turn_running OR awaiting > 0 OR json_array_length(queued) > 0 OR json_array_length(jobs) > 0
ORDER BY updated_at DESC NULLS LAST, session_id
"""

# The list row's three facts for a page of the caller's sessions: one probe per session on three
# indexed lookups.
_FLAGS = """
SELECT s.session_id,
    EXISTS (SELECT 1 FROM session_turns t WHERE t.session_id = s.session_id
             AND t.expires_at > now() AND t.actor IS NOT NULL),
    (SELECT count(*) FROM job_launches j WHERE j.session_id = s.session_id AND j.state = 'running'),
    (SELECT p.project_id FROM session_placement p
      WHERE p.actor = %s AND p.session_id = s.session_id)
FROM unnest(%s::text[]) AS s(session_id)
"""

# A question's frame names its subject, who it was asked of and when it falls due, so it goes only
# to a person who could answer it, by the rule `GET /activity` counts and `GET /pending` lists:
# unrouted, or routed to one of the caller's names, and never the caller's own approval request.
# No condition on the request's state: it moving to answered or expired is news to anyone who could
# have answered it. A question whose row is gone is not shown to anyone.
# The question is looked up per event row by its primary key (a lateral probe that runs only for the
# `awaiting` kind), so the plan cannot turn into a scan of `pending_requests` when the planner's
# statistics are stale.
_EVENTS_AFTER = f"""
SELECT e.id, e.session_id, e.kind, e.payload FROM session_events e
LEFT JOIN LATERAL (
    SELECT 1 AS answerable FROM pending_requests r
     WHERE e.kind = %(awaiting)s AND r.request_id = e.payload->>'request_id'
       AND (r.asked_of = '' OR r.asked_of = ANY(%(routes)s))
       AND NOT (r.kind = 'approval' AND r.requested_by = %(actor)s)
     LIMIT 1) q ON true
WHERE e.id > %(after)s AND e.id <= %(high)s AND e.kind = ANY(%(kinds)s)
  AND e.session_id IN ({_MINE_IDS})
  AND (e.kind <> %(awaiting)s OR q.answerable IS NOT NULL)
ORDER BY e.id LIMIT %(limit)s
"""
# `job_records` is joined by the job id for the outcome's words; absent for a run whose record was
# not written (or has not been yet), which the frame tolerates. A completed launch also reads the
# newest completion push-back addressed to its own conversation (`session_events`, index 140): a
# report run writes no record, and the push is what carries its links. Only the record's
# `degraded` is selected out of `result`, never the whole blob.
_LAUNCHES_AFTER = f"""
SELECT l.seq, l.job_id, l.session_id, l.kind, l.plan_step, l.state,
       COALESCE(r.summary, ''), COALESCE(r.job, ''), COALESCE(r.connector, ''),
       COALESCE(r.failure_reason, ''),
       CASE WHEN l.state = 'completed' THEN (
           SELECT e.payload FROM session_events e
            WHERE e.kind = 'job_completed' AND e.session_id = l.session_id
              AND e.payload ->> 'job_id' = l.job_id
            ORDER BY e.id DESC LIMIT 1) END,
       CASE WHEN l.state = 'completed' THEN r.result -> 'degraded' END
FROM job_launches l LEFT JOIN job_records r ON r.job_id = l.job_id
WHERE l.seq > %(after)s AND l.seq <= %(high)s AND l.session_id IN ({_MINE_IDS})
ORDER BY l.seq LIMIT %(limit)s
"""
# The runs the caller's conversations hold open past the grace period, oldest first. Grouped by run
# because a shared run has one row per requesting conversation and one answer closes them all.
_OPEN_RUNS = f"""
SELECT l.job_id, l.run_id FROM job_launches l
WHERE l.state = 'running' AND l.started_at < now() - make_interval(secs => %(grace)s)
  AND l.session_id IN ({_MINE_IDS})
  AND (%(sessions)s::text[] IS NULL OR l.session_id = ANY(%(sessions)s))
GROUP BY l.job_id, l.run_id ORDER BY min(l.started_at) LIMIT %(limit)s
"""
_JIT_OFF = "SET LOCAL jit = off"
_REPEATABLE_READ = "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"
_TAIL = (
    "SELECT (SELECT COALESCE(max(id), 0) FROM session_events), "
    "(SELECT COALESCE(max(seq), 0) FROM job_launches)"
)


def _queued(raw: list[dict[str, Any]]) -> tuple[QueuedTicket, ...]:
    """The queue column's JSON as tickets."""
    return tuple(
        QueuedTicket(int(t["ticket"]), _timestamp(t["enqueued_at"]), int(t["position"]))
        for t in raw
    )


def _jobs(raw: list[dict[str, Any]]) -> tuple[ActivityJob, ...]:
    """The jobs column's JSON as launches."""
    return tuple(
        ActivityJob(
            str(j["job_id"]),
            str(j["kind"]),
            str(j["plan_step"]),
            _timestamp(j["started_at"]),
            _timestamp(j["ended_at"]) if j["ended_at"] else None,
            str(j["state"]),
        )
        for j in raw
    )


def _timestamp(value: str | datetime) -> datetime:
    """A `timestamptz` that came back through `json_build_object` as ISO text, or as a datetime."""
    return value if isinstance(value, datetime) else datetime.fromisoformat(value)


class ActivityReader:
    """The durable reads behind `GET /activity`, `GET /events` and the conversation list's flags."""

    def __init__(self) -> None:
        """Bind to the session-store database (falling back to the shared `postgres_dsn`)."""
        self._dsn = _session_dsn()

    def _connection(self) -> AbstractAsyncContextManager[psycopg.AsyncConnection[TupleRow]]:
        """Borrow a connection on this reader's database."""
        return _session_connection(self._dsn)

    @asynccontextmanager
    async def _read(
        self, *, repeatable: bool = False
    ) -> AsyncIterator[psycopg.AsyncConnection[TupleRow]]:
        """A connection with the JIT off for its transaction, and one snapshot when asked."""
        async with self._connection() as conn:
            await conn.execute(_JIT_OFF)
            if repeatable:
                await conn.execute(_REPEATABLE_READ)
            yield conn

    async def snapshot(
        self, actor: str, routes: Sequence[str], since: datetime
    ) -> list[SessionActivity]:
        """The caller's sessions with something live or recent, newest first (see `_SNAPSHOT`)."""
        params = {
            "actor": actor,
            "routes": [actor, *routes],
            "since": since,
            "cap": SNAPSHOT_MAX_SESSIONS,
            "jobs": SNAPSHOT_MAX_JOBS_PER_SESSION,
        }
        async with self._read() as conn:
            cursor = await conn.execute(_SNAPSHOT, params)
            rows = await cursor.fetchall()
        return [
            SessionActivity(
                session_id=row[0],
                owner=row[1],
                title=row[2],
                updated_at=row[3],
                turn_running=bool(row[4]),
                queued=_queued(row[5]),
                jobs=_jobs(row[6]),
                awaiting=int(row[7]),
            )
            for row in rows
        ]

    async def flags(self, actor: str, session_ids: Sequence[str]) -> dict[str, SessionFlags]:
        """Each of `session_ids`' turn, running-job count and the caller's own project."""
        if not session_ids:
            return {}
        async with self._read() as conn:
            cursor = await conn.execute(_FLAGS, (actor, list(session_ids)))
            return {
                str(row[0]): SessionFlags(bool(row[1]), int(row[2]), row[3])
                for row in await cursor.fetchall()
            }

    async def open_runs(
        self, actor: str, session_ids: Sequence[str] | None = None
    ) -> list[OpenRun]:
        """Runs the caller's conversations (or just `session_ids`) have held open past the grace."""
        async with self._read() as conn:
            cursor = await conn.execute(
                _OPEN_RUNS,
                {
                    "actor": actor,
                    "grace": RECONCILE_AFTER_SECONDS,
                    "sessions": list(session_ids) if session_ids is not None else None,
                    "limit": OPEN_RUNS_MAX,
                },
            )
            return [OpenRun(row[0], row[1]) for row in await cursor.fetchall()]

    async def tail(self) -> tuple[int, int]:
        """`(newest session_events id, newest job_launches seq)`: where a fresh stream starts."""
        async with self._read() as conn:
            return await self._tail_on(conn)

    @staticmethod
    async def _tail_on(conn: psycopg.AsyncConnection[TupleRow]) -> tuple[int, int]:
        """The tail, read on `conn`."""
        row = await (await conn.execute(_TAIL)).fetchone()
        return (int(row[0]), int(row[1])) if row else (0, 0)

    async def open_at_tail(
        self, actor: str, routes: Sequence[str]
    ) -> tuple[tuple[int, int], Changes]:
        """The tail and what the caller can already see up to it, both from one snapshot.

        A fresh stream starts at the tail and must not repeat history, yet a row whose id was taken
        before the tail but that commits after it is news. Reading both under one repeatable-read
        snapshot makes "already visible" mean exactly the rows the tail accounts for, so such a row
        is not counted as seen and arrives on the next poll (inside the lookback).
        """
        async with self._read(repeatable=True) as conn:
            tail = await self._tail_on(conn)
            seen = await self._changes_on(
                conn, actor, routes, tail[0] - CHANGES_LOOKBACK, tail[1] - CHANGES_LOOKBACK
            )
        return tail, seen

    async def changes(
        self, actor: str, routes: Sequence[str], after_event: int, after_seq: int
    ) -> Changes:
        """What moved after the cursor, in the caller's sessions only. Reads, never claims.

        The high-water marks are read first and bound both pages, so the position can advance past
        rows that are not the caller's: without that a quiet person's position would stay where
        their stream opened and every poll would scan everything written since.
        """
        async with self._read() as conn:
            return await self._changes_on(conn, actor, routes, after_event, after_seq)

    async def _changes_on(
        self,
        conn: psycopg.AsyncConnection[TupleRow],
        actor: str,
        routes: Sequence[str],
        after_event: int,
        after_seq: int,
    ) -> Changes:
        """`changes` on a connection the caller opened."""
        high_event, high_seq = await self._tail_on(conn)
        events = await conn.execute(
            _EVENTS_AFTER,
            {
                "actor": actor,
                "after": max(after_event, 0),
                "high": high_event,
                "kinds": list(USER_STREAM_EVENT_KINDS),
                "awaiting": AWAITING_KIND,
                "routes": [actor, *routes],
                "limit": CHANGES_PAGE,
            },
        )
        event_rows = [EventRow(r[0], r[1], r[2], r[3] or {}) for r in await events.fetchall()]
        launches = await conn.execute(
            _LAUNCHES_AFTER,
            {
                "actor": actor,
                "after": max(after_seq, 0),
                "high": high_seq,
                "limit": CHANGES_PAGE,
            },
        )
        launch_rows = [LaunchChange(*r) for r in await launches.fetchall()]
        return Changes(
            event_rows,
            launch_rows,
            high_event if len(event_rows) < CHANGES_PAGE else event_rows[-1].id,
            high_seq if len(launch_rows) < CHANGES_PAGE else launch_rows[-1].seq,
        )


async def page_flags(actor: str, session_ids: Sequence[str]) -> dict[str, SessionFlags]:
    """A page of the conversation list's flags; empty (every row quiet) when they cannot be read.

    The flags decorate a list whose own rows were already read, so a database that cannot answer
    this statement (a migration this build expects not yet applied, a statement timeout) costs the
    glyphs, never the list. Counted and logged as a degradation.
    """
    try:
        return await ActivityReader().flags(actor, session_ids)
    except Exception as exc:
        degraded(
            logger,
            "conversation_flags",
            "could not read the running flags of %d conversations of %s (%s); the list shows them "
            "quiet",
            len(session_ids),
            actor,
            exc,
        )
        return {}


async def reconcile_open_launches(
    reader: ActivityReader,
    actor: str,
    status_of: StatusOf,
    session_ids: Sequence[str] | None = None,
) -> int:
    """Close the caller's launches that Temporal says have ended; how many runs were closed.

    Bounded (`job_launches.reconcile`) and never raises: it runs inside reads whose own answer must
    not depend on the broker or on this bookkeeping. `session_ids` limits it to a page of the
    conversation list.
    """
    try:
        runs = await reader.open_runs(actor, session_ids)
        return len(await reconcile(runs, status_of)) if runs else 0
    except Exception:
        logger.warning("could not reconcile the launches of %s", actor, exc_info=True)
        return 0

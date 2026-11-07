"""The registry of durable jobs a conversation has running.

`job_records` keeps what a run produced once it has ended and holds one `session_id`, the latest
requester's, so a *running* job had no row and a run several conversations asked for belonged to
one of them. `job_launches` has one row per (job, requesting conversation): `register_launch`
writes it where a launch is announced to the turn, and the run's end closes the rows of that run.

A row is closed by the wrapper workflow's job record (`durable/job_record.record_job`), the session
push-back writer (`session_events.record_session_event`), a workflow's own failure and cancel paths
(`durable/launch_close.py`), and `reconcile`, which
asks Temporal about an open row that has outlived a grace period: the only way to learn of a
terminate, a timeout or a lost worker, which run no workflow code.

Invariants: a launch is registered only with both a session and an actor, so a row always names
whose turn started it; registering never fails the launch (a registry that cannot be written costs a
sidebar glyph, not a calculation); a row stands for one run (`run_id`), and a closer that names a
run ends only that run's rows, so a late close of an earlier run cannot end a relaunch; a deployment
with no session-store database keeps no registry (`NoLaunchStore`).

Registering is insert-then-probe: the row is written first and the run's status read after, so a run
that ended before the row existed (its closers found nothing to close) is closed here, and any end
after the insert finds the row. The one gap left is a run whose last step has committed but whose
status has not yet turned terminal; `reconcile` closes that row on its next pass.
"""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Sequence
from functools import cache
from typing import Literal, NamedTuple, Protocol

from chemclaw.agent.session_store import _session_connection, _session_dsn
from chemclaw.core.bounded import BoundedLru
from chemclaw.core.errors import SubsystemUnavailableError
from chemclaw.core.identity_context import get_current_actor
from chemclaw.core.metrics_bridge import degraded
from chemclaw.core.plan_context import get_current_plan_link
from chemclaw.core.session_context import get_current_session_id

logger = logging.getLogger(__name__)

#: How a run ended, as a launch row records it. The only values a closer may write: the table's
#: `job_launches_open_has_no_end` check refuses an ended row without `ended_at` and a running one
#: with it, so `close` takes this narrower type and never `running`.
EndedState = Literal["completed", "failed", "cancelled", "unknown"]
LaunchState = EndedState | Literal["running"]

#: How long an open row is trusted before `reconcile` asks Temporal about it: past the time a
#: wrapper workflow takes to write its record after the run ends.
RECONCILE_AFTER_SECONDS = 120.0
#: Most (job, run) pairs one reconcile pass asks Temporal about, so a read stays cheap.
RECONCILE_MAX_PER_PASS = 5
#: Bound on one Temporal status call. The calls of a pass run together, so this is also the bound on
#: the whole pass. A slower answer leaves the row open for the next pass.
RECONCILE_TIMEOUT_SECONDS = 3.0
#: Least time between two asks about one run, so a polled endpoint does not describe a long run on
#: every read.
RECONCILE_INTERVAL_SECONDS = 60.0

# Keyed by the member names of Temporal's `WorkflowExecutionStatus`, which this layer reads
# structurally and does not import. `CONTINUED_AS_NEW` is deliberately absent (the run is open):
# none of the workflows a launch registers continues as new under its job id; the one that does
# (`connectors/bo`) is a child of the wrapper, under another id.
_ENDED: dict[str, EndedState] = {
    "COMPLETED": "completed",
    "FAILED": "failed",
    "TIMED_OUT": "failed",
    "TERMINATED": "failed",
    "CANCELED": "cancelled",
}


class _ExecutionStatus(Protocol):
    """A Temporal execution status: all that is read of it is its name."""

    @property
    def name(self) -> str:
        """The enum member's name, e.g. `COMPLETED`."""
        ...


def launch_state_of(status: _ExecutionStatus | None) -> EndedState | None:
    """How a Temporal execution status reads in the registry; `None` while the run is open."""
    return _ENDED.get(status.name) if status is not None else None


def ended_state_of_record(state: str) -> EndedState:
    """How a finished job record's `state` reads in the registry.

    A record exists only for a run that ended, so any state but a clean finish or a cancel is a
    failure, including one this build does not know. The one mapping every closer and the status
    probe share.
    """
    if state == "completed":
        return "completed"
    return "cancelled" if state == "cancelled" else "failed"


class RunOutcome(NamedTuple):
    """What Temporal says about one run: how it ended (`None` while open or unknown) and its id.

    `run_id` is `""` when the answer did not carry one (the run left Temporal's history).
    """

    state: EndedState | None
    run_id: str


class OpenRun(NamedTuple):
    """One run a registry row is still open for; `run_id` `""` when the row never learned it."""

    job_id: str
    run_id: str


#: Asks Temporal how the named run is doing; the status-only call `reconcile` is given.
StatusOf = Callable[[str, str], Awaitable[RunOutcome]]


class _Description(Protocol):
    """The two fields of a workflow description a launch reads."""

    @property
    def status(self) -> _ExecutionStatus | None:
        """Where the execution is."""
        ...

    @property
    def run_id(self) -> str:
        """The run this description is of."""
        ...


class LaunchHandle(Protocol):
    """A started or rejoined workflow, as `register_launch` needs it (Temporal's handle)."""

    @property
    def id(self) -> str:
        """The workflow id, which is the job id."""
        ...

    @property
    def result_run_id(self) -> str | None:
        """The run a fresh start created; `None` on a handle fetched by id (a rejoin)."""
        ...

    async def describe(self) -> _Description:
        """The execution's current status and run id."""
        ...


class JobLaunchStore(Protocol):
    """The launch registry."""

    async def register(
        self, job_id: str, session_id: str, actor: str, kind: str, plan_step: str, run_id: str = ""
    ) -> None:
        """Record that `session_id` is running run `run_id` of `job_id`; see `_REGISTER`."""
        ...

    async def close(self, job_id: str, state: EndedState, run_id: str = "") -> int:
        """End the open rows of `job_id` (of run `run_id`, when named) as `state`; rows ended."""
        ...

    async def learn_run(self, job_id: str, session_id: str, run_id: str) -> None:
        """Name the run an open row stands for; see `_LEARN_RUN`."""
        ...


# One statement. The conflict arm reopens an ended row (a relaunch after a failed run reuses the
# workflow id) and refreshes an open one whose run is not this run (a relaunch behind a row nothing
# closed), so the stream sees a new start either way; an open row of the same run is left alone, so
# a second requester of one running job in one conversation changes nothing. A row or a request
# with no run id (`''`) cannot tell runs apart and is treated as the same run, except that a request
# which learned the run replaces a row that did not.
# `SELECT … FROM session_owners` writes no row for a conversation the registry does not know,
# instead of failing the launch on the foreign key.
_REGISTER = (
    "INSERT INTO job_launches (job_id, session_id, actor, kind, plan_step, run_id) "
    "SELECT %(job)s, o.session_id, %(actor)s, %(kind)s, %(step)s, %(run)s "
    "FROM session_owners o WHERE o.session_id = %(session)s "
    "ON CONFLICT (job_id, session_id) DO UPDATE SET "
    "actor = EXCLUDED.actor, kind = EXCLUDED.kind, plan_step = EXCLUDED.plan_step, "
    "run_id = EXCLUDED.run_id, started_at = now(), ended_at = NULL, state = 'running', "
    "seq = nextval('job_launches_seq') "
    "WHERE job_launches.state <> 'running' "
    "OR (EXCLUDED.run_id <> '' AND job_launches.run_id <> EXCLUDED.run_id)"
)
# The open rows of the job across conversations (a shared run ends for all of its requesters),
# limited to the named run. The two `''` arms are the job-wide fallbacks: a close that does not know
# its run (a push-back written outside the run's own activities), and a row that never learned its
# run.
_CLOSE = (
    "UPDATE job_launches SET state = %(state)s, ended_at = now(), "
    "seq = nextval('job_launches_seq') "
    "WHERE job_id = %(job)s AND state = 'running' "
    "AND (%(run)s = '' OR run_id = '' OR run_id = %(run)s)"
)

# Names the run an open row stands for once Temporal has said which run a rejoined handle is on: a
# row registered without one, or one a closer of the current run would otherwise never match (left
# by an earlier run nothing closed). It moves neither `started_at` nor `seq`.
_LEARN_RUN = (
    "UPDATE job_launches SET run_id = %(run)s "
    "WHERE job_id = %(job)s AND session_id = %(session)s AND state = 'running' "
    "AND run_id <> %(run)s"
)


class PostgresJobLaunchStore:
    """`job_launches`, on the session-store database."""

    def __init__(self, dsn: str | None = None) -> None:
        """Bind to `dsn`, else the session-store database (falling back to `postgres_dsn`)."""
        self._dsn = dsn or _session_dsn()

    async def register(
        self, job_id: str, session_id: str, actor: str, kind: str, plan_step: str, run_id: str = ""
    ) -> None:
        """Record the launch; see `_REGISTER`."""
        async with _session_connection(self._dsn) as conn:
            await conn.execute(
                _REGISTER,
                {
                    "job": job_id,
                    "actor": actor,
                    "kind": kind,
                    "step": plan_step,
                    "run": run_id,
                    "session": session_id,
                },
            )
            await conn.commit()

    async def close(self, job_id: str, state: EndedState, run_id: str = "") -> int:
        """End the open rows of `job_id`; see `_CLOSE`."""
        async with _session_connection(self._dsn) as conn:
            cursor = await conn.execute(_CLOSE, {"state": state, "job": job_id, "run": run_id})
            await conn.commit()
            return cursor.rowcount

    async def learn_run(self, job_id: str, session_id: str, run_id: str) -> None:
        """Name the run of an open row; see `_LEARN_RUN`."""
        async with _session_connection(self._dsn) as conn:
            await conn.execute(_LEARN_RUN, {"run": run_id, "job": job_id, "session": session_id})
            await conn.commit()


class NoLaunchStore:
    """The registry of a process with no session-store database: there is nothing to list.

    `GET /activity` and `GET /events` read the durable stores, so a registry kept in this process
    would only hold rows nobody reads and never evict them.
    """

    async def register(
        self, job_id: str, session_id: str, actor: str, kind: str, plan_step: str, run_id: str = ""
    ) -> None:
        """Nothing is kept."""

    async def close(self, job_id: str, state: EndedState, run_id: str = "") -> int:
        """Nothing was open."""
        return 0

    async def learn_run(self, job_id: str, session_id: str, run_id: str) -> None:
        """Nothing is kept."""


@cache
def job_launch_store() -> JobLaunchStore:
    """The registry this process gets: durable wherever a session-store database is configured.

    The choice follows the DSN, as the push-back writer's (`session_events`) does, not
    `CHEMCLAW_SESSION_STORE`: a worker keeps the in-process session store by default yet writes its
    push-backs to Postgres, so a registry keyed on the store kind would leave its rows open for
    ever. `NoLaunchStore` is only for a process with no database to name.
    """
    if _session_dsn():
        return PostgresJobLaunchStore()
    return NoLaunchStore()


async def _probe(handle: LaunchHandle) -> RunOutcome:
    """The run's current outcome, `RunOutcome(None, "")` when Temporal cannot be asked in time."""
    try:
        description = await asyncio.wait_for(handle.describe(), RECONCILE_TIMEOUT_SECONDS)
    except Exception:
        logger.debug("could not describe launched job %s", handle.id, exc_info=True)
        return RunOutcome(None, "")
    return RunOutcome(launch_state_of(description.status), description.run_id)


async def register_launch(handle: LaunchHandle, kind: str) -> None:
    """Record that the turn in flight started (or rejoined) the job `handle` names. Never raises.

    Reads the session, actor and plan step from the ambient turn context, exactly as the launch
    announcement (`core.turn_signals.record_job_started`) reads the plan step, so a caller passes
    only what it knows. Outside a turn (no session or no actor) there is no conversation to
    attribute the job to and nothing is written. The row is written first and the run's status read
    after (see the module docstring), and a run found already over is closed on the spot.
    """
    session_id = get_current_session_id()
    actor = get_current_actor()
    job_id = handle.id
    store = job_launch_store()
    if not session_id or not actor or not job_id or isinstance(store, NoLaunchStore):
        return
    plan_step, _ = get_current_plan_link()
    # A rejoined handle does not know its run, and asking Temporal before the insert would hold the
    # tool call for a probe's timeout; the row is written with no run and the probe after it
    # (which a rejoin needs anyway) closes it under the run it learned.
    run_id = handle.result_run_id or ""
    try:
        await store.register(job_id, session_id, actor, kind, plan_step, run_id)
    except Exception as exc:
        degraded(
            logger,
            "job_launch_register",
            "could not register job %s for session %s (%s); it will not show as running there",
            job_id,
            session_id,
            exc,
        )
        return
    outcome = await _probe(handle)
    if outcome.state is not None:
        await close_launches(job_id, outcome.state, run_id=outcome.run_id or run_id)
    elif outcome.run_id and outcome.run_id != run_id:
        try:
            await store.learn_run(job_id, session_id, outcome.run_id)
        except Exception:
            logger.debug("could not record the run of launched job %s", job_id, exc_info=True)


async def close_launches_strict(
    job_id: str, state: EndedState, *, run_id: str = "", dsn: str | None = None
) -> int:
    """End the open launches of `job_id` as `state`; raises when the database cannot be written.

    `run_id` limits the close to that run's rows (and rows that never learned theirs); without it
    every open row of the job ends. `dsn` closes on that database instead of the process's own
    registry, for a writer that was given one. For a caller that can retry (the closing activity);
    everything else calls `close_launches`.
    """
    if not job_id:
        return 0
    store = PostgresJobLaunchStore(dsn) if dsn else job_launch_store()
    return await store.close(job_id, state, run_id)


async def close_launches(
    job_id: str, state: EndedState, *, run_id: str = "", dsn: str | None = None
) -> int:
    """`close_launches_strict` that never raises: `0` when the close cannot be written.

    For the writers whose own work has already finished (the job record, the push-back): a failure
    leaves the row open for the read-time reconcile, so it is logged and counted rather than raised
    into a job that already ended.
    """
    try:
        return await close_launches_strict(job_id, state, run_id=run_id, dsn=dsn)
    except Exception as exc:
        degraded(
            logger,
            "job_launch_close",
            "could not close the launches of job %s (%s); a later activity read reconciles them",
            job_id,
            exc,
        )
        return 0


#: Runs remembered as recently asked about. Above what a busy deployment holds open at once, so a
#: pass does not forget a run before its interval is up; the memory is per process, so a deployment
#: of N replicas asks Temporal about one run up to N times per interval.
CHECKED_RUNS_MAX = 16384
_CHECKED: BoundedLru[OpenRun, float] = BoundedLru(CHECKED_RUNS_MAX)


async def reconcile(
    runs: Sequence[OpenRun],
    status_of: StatusOf,
    *,
    clock: Callable[[], float] | None = None,
) -> dict[OpenRun, EndedState]:
    """Close the launches of those of `runs` that Temporal says have ended; `{run: state}`.

    Asks at most `RECONCILE_MAX_PER_PASS` distinct runs, none more than once per
    `RECONCILE_INTERVAL_SECONDS`, all at once, each bounded by `RECONCILE_TIMEOUT_SECONDS` (so a
    pass costs one timeout at worst). Per answer: an ended outcome closes that run's rows with it;
    "no such run and no record of one" arrives as `unknown`, since nothing will ever close it; a
    run still open, a slow answer and an unreachable broker all leave the rows open. The close is
    `close_launches`, so a database failure leaves them for the next pass.
    """
    now = (clock or time.monotonic)()
    due: list[OpenRun] = []
    for run in dict.fromkeys(runs):
        if len(due) >= RECONCILE_MAX_PER_PASS:
            break
        last = _CHECKED.get(run)
        if last is not None and now - last < RECONCILE_INTERVAL_SECONDS:
            continue
        _CHECKED.put(run, now)
        due.append(run)
    answers = await asyncio.gather(*(_ended_state(run, status_of) for run in due))
    closed: dict[OpenRun, EndedState] = {}
    for run, outcome in zip(due, answers, strict=True):
        if outcome is not None:
            await close_launches(run.job_id, outcome, run_id=run.run_id)
            closed[run] = outcome
    return closed


async def _ended_state(run: OpenRun, status_of: StatusOf) -> EndedState | None:
    """How `run` ended per Temporal, or `None` while it is open or cannot be asked."""
    try:
        outcome = await asyncio.wait_for(
            status_of(run.job_id, run.run_id), RECONCILE_TIMEOUT_SECONDS
        )
    except (TimeoutError, SubsystemUnavailableError):
        # A slow or unreachable broker is expected and says nothing about the run.
        logger.debug("reconcile: no answer for job %s in time", run.job_id)
        return None
    except Exception:
        logger.warning("reconcile: could not read the status of job %s", run.job_id, exc_info=True)
        return None
    return outcome.state

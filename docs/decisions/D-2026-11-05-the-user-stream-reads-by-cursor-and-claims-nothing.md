# D-2026-11-05-the-user-stream-reads-by-cursor-and-claims-nothing — one stream per person reads session events by cursor and takes job outcomes from a launch registry

**Status:** accepted · **Date:** 2026-11-05 · **Decided by:** the owner (full backend support for a multi-conversation surface); the options below are the implementer's

## Context

A chemist works in several conversations at once and needs to see which are answering, calculating,
finished or waiting on them. The front door could not say:

- `GET /sessions/{id}/events` **claims** `session_events` rows (at-most-once), and the model's next
  turn claims the same `job_completed`/`job_failed` rows (`api/runner._with_pushed_job_results`). A
  browser tab watching a session and the model compete for one row, so even a watched session could
  lose a completion. The stream also costs one of five per-user slots per conversation watched.
- A job is attributed to one conversation: `job_records.session_id` holds the latest requester's,
  because identical requests rejoin one workflow. Only a finished run is recorded; a running one has
  no row anywhere.
- Rows the runner has claimed are *consumed*, not deleted: `durable/retention.py` removes consumed
  rows only when `retention_session_events_days` is set, and the shipped value is 0 (off). A cursor
  read therefore still sees them.

## Options

1. **Widen the per-session stream to every session.** One claim per session per tab stays; the
   competition with the model and the five-slot cap get worse, not better.
2. **A user stream that claims** (`consumed_at`) rows of the user's sessions. Fixes the slot count and
   makes the model lose rows to the UI, the opposite of the goal.
3. **A user stream that reads by cursor and claims nothing, with job outcomes from a new
   `job_launches` registry.** `GET /events` pages `session_events` by id and `job_launches` by a change
   sequence, both restricted in SQL to the caller's owned and admitted sessions on every poll; the
   cursor travels as the SSE `id:` and returns as `Last-Event-ID`. Job frames come from launch rows (one
   per requesting conversation), not from `session_events`, whose push-back is addressed to one.
4. **Write a new `session_events` kind per transition for the stream to claim.** Nothing claims the
   new kinds and retention prunes only consumed rows, so they would grow without bound.

## Decision

**Option 3.** `GET /events` is one slot of `service_max_event_streams_per_user`, resumable, at-least-once
and a notification: it re-reads a short lookback (a sequence value can become visible after a higher
one) and deduplicates inside a connection; `GET /activity` is the authority a client re-reads after a
gap. A fresh connection starts at the tail and replays nothing. The per-session stream and the model
runner's claim are unchanged and still destructive.

`job_launches` is written where a launch is announced to the turn (`register_launch`, beside each
`record_job_started`) and closed by whichever ends the run: the run's record
(`durable/job_record.record_job`), the job's push-back (`session_events.record_session_event`), the
workflow's own failure and cancel paths (`durable/launch_close.py`, for the workflows that write
neither), or the operator's cancel (`DELETE /jobs/{id}`). A run that none of them sees end (terminate,
timeout, a lost worker) is reconciled against Temporal by a **status-only** read of its description
(`durable_tools.run_state`: never the result, never decoded), for the caller's own open rows older
than two minutes: on `GET /activity`, every tenth poll of `GET /events`, and the conversation lists.
`unknown` means Temporal has no history of the id and there is no job record either.

**A row stands for one run.** `run_id` (migration 139) is Temporal's run id; every closer names the run
it knows (an activity of the job's own workflow reads it from its context, the reconcile from the
row), so a late close of an earlier run cannot end a relaunch, and a relaunch behind a row nothing
closed is a new start (new `seq`, so the stream announces it). A close that names no run (the
operator's cancel) and a row that never learned its run fall back to ending every open row of the job.

**Registering is insert-then-probe**, not "start the run, then write the row": the run's status is read
once after the insert and a run already over is closed on the spot. Options for the race (a job that
finishes before its row exists, so its closers find nothing): (a) insert before `start_workflow` and
delete the row if the start is refused, which leaves rows for runs that never started when the process
dies between the two and knows no run id; (b) the probe, which costs one Temporal `describe` per
launch and leaves only the instant between a run's last write and its terminal status, which the
reconcile closes. (b) was chosen.

**Client contract.** Frames are at-least-once; a client deduplicates by `job_id` + `type` for job
frames, `request_id` (+ `state`) for `awaiting_answer`, and the exhibit id + revision for `exhibit`. A
resumed stream clamps each cursor counter into `[tail - 10 x lookback, tail]` and the first frame,
`stream_ready`, carries the position actually used: **when its `cursor` differs from the one sent, re-read
`GET /activity`** (the cursor was from the future, or older than the readable range). A question's frame
goes only to people who could answer it, by the rule `GET /activity` counts with.

**What a frame carries.** A completed launch's `summary` is the payload the conversation's own
push-back carried (`session_events`, kind `job_completed`, newest row for that conversation and job;
index 140), so `GET /events` and `GET /sessions/{id}/events` render alike: a report's `exhibit_id`,
`note_id` and `note_ref` (a report run writes no `job_records` row, so the push is the only place
they exist), a template's `template` and `degraded`. A conversation that was told nothing gets no
link, which is also what keeps a shared run's artefact (it lives in the starting conversation) from
being handed to a session that cannot open it. A connector or template run closes its launch with
its record and pushes afterwards, so a frame can come first; it is then built from the record with
the same keys. `job_failed` gains `outcome` (`failed`, `cancelled`, `unknown`; default `failed`) from
the launch state, so the user's own cancel is not shown as a failed calculation; the
per-conversation stream cannot tell them apart and sends `failed`. Both are additive on a contract
version (2.1.0) that has not been published, so the version stays.

**Refusals.** `GET /events` is 501 on a deployment with no durable session store (before a slot is
taken), not an open stream that idles: the client needs the signal to stop expecting it. The
per-conversation streams do not need that store to be *in-process* either: their mailbox
(`session_events`) is read from `session_store_dsn` or `postgres_dsn` whatever `session_store` says,
so they deliver wherever a Postgres is reachable, and 501 here only says that the user stream is not
available. `GET /activity` stays an empty 200 there, as `GET /sessions` is, because the UI polls it
as its authority and an error would turn a documented "nothing to list" into a failure; its
`durable: false` (`true` on the Postgres session store) is how a client tells "nothing is running"
from "this deployment cannot tell" (additive, on the same unpublished 2.1.0). The stream
cap's 429 carries `X-Chemclaw-Stream-Cap: 1` and no `Retry-After`; the rate limiter's 429 on the same
route keeps `Retry-After`. A client that reads a 429 without `Retry-After` as an exhausted budget
must check the marker first: the cap clears when the caller closes one of its own streams.

## Consequences

- A cursor older than an operator-set `retention_session_events_days` window may have gaps; the client
  re-reads `GET /activity`. At the shipped setting there are none.
- `job_launches` is bounded by the conversations kept (it cascades from `session_owners`) and is
  erased with a leaver (`leaver._ERASE`).
- `GET /events` holds one of the same per-user slots as the per-conversation streams
  (`service_max_event_streams_per_user`, default 5; 429 past it), so three tabs each holding `/events`
  and a conversation stream are six and the sixth is refused. A client should share one `/events`
  connection per browser rather than one per tab.
- Cost: a quiet stream is one bounded two-table read per poll interval, plus a reconcile pass every
  tenth poll that asks Temporal about at most five runs, each at most once a minute.
- A launch committed more than the lookback behind a later one is missed by the stream and found by
  `GET /activity`, which is why a client re-reads it after any gap.
- Reconcile on the read routes is per process: `_CHECKED` (a bounded LRU) lets each process ask
  Temporal about a run at most once a minute, so N replicas ask up to N times per run per minute, each
  pass at most five runs and one timeout (3 s) wide. It never fails the read: a Temporal outage, a
  hung broker or an unreadable open-runs query is logged and the list or snapshot is answered as the
  tables say (a run Temporal ended is then shown running until the next successful pass).
- The two counters are global sequences. Under row-level security the tail a stream starts from, the
  `stream_ready` cursor and every frame `id:` are the newest values *the tenant can see*, never
  another tenant's. A gap between two of a tenant's own values still reflects that something was
  written elsewhere in between: an accepted, very weak side channel (it shows that writes happened,
  not whose or what), cheaper than a per-tenant counter, which would need a new table and a lock on
  every write.
- Per-connection memory is bounded: the sent sets are pruned to the lookback, and the memory of each
  question's reported state is an LRU of `AWAITING_REPORTED_MAX`; forgetting a question costs one
  repeated frame.
- Tests: `tests/test_activity.py` (non-destructive read, consumed rows readable, cursor resume and
  clamping, stragglers, isolation, membership per poll), `tests/test_job_launches.py` (run identity,
  closers, reconcile), `tests/test_launch_sites.py` (each launch site), `tests/test_launch_closers.py`
  (the workflows' own ends), `tests/test_tenancy_leak.py` (the stream read as each tenant).

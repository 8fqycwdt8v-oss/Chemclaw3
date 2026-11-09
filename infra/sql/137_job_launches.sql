-- Which durable jobs a conversation has running, so a surface can list them
-- (`GET /activity`, `GET /events`).
--
-- **Until now only finished runs were recorded.** `job_records` (001-era, `durable/job_record.py`)
-- is written when a run ends, keyed by the workflow id, and holds one `session_id`: the latest
-- requester's. A running job therefore had no row at all, and a run several conversations asked for
-- (identical requests rejoin one workflow) was attributed to only one of them. This table has a row
-- per (job, requesting conversation), written at launch and closed when the run ends.
--
-- **Primary key `(job_id, session_id)`.** The job id is the workflow id, which excludes the
-- requester, so a shared run is one job and several launches; each requesting conversation sees it
-- as its own. A relaunch after a failed run reuses the workflow id and reopens the row in place
-- (`agent/job_launches.py`), including a row the earlier run never got to close; which run a row
-- stands for is `run_id` (139), so a late close from the earlier run cannot end the later one.
--
-- **`seq` is the change counter the user event stream pages by.** Every insert, reopen and close
-- takes the next value of `job_launches_seq`, so "what changed since the cursor" is one indexed
-- range read. A sequence value is assigned before commit, so a reader may see seq 8 before seq 7;
-- the stream re-reads a short lookback for that reason (`agent/activity.py`).
--
-- **`state`** is `running` until the run ends, then how it ended. The closers are the wrapper
-- workflow's job record, the session push-back writer, the workflows' own failure and cancel paths
-- and the operator's cancel. A run none of them sees end (terminated, timed out, a worker lost
-- mid-run, a closer whose database write failed) is reconciled against Temporal
-- (`agent/job_launches.reconcile`): on `GET /activity`, on the user event stream and on the
-- conversation lists, for the caller's own open rows older than a grace period and a few per pass.
-- An open row can therefore outlive its run by the grace period plus a poll, not forever, and not
-- by "one `GET /activity`" for a person who never calls it.
--
-- **Cascades from `session_owners`**, like `session_members` (110): deleting, expiring or erasing a
-- conversation takes its launches with it. `actor` is the person whose turn launched it, with no
-- default (a new table has no row a default could make a claim about).
CREATE SEQUENCE IF NOT EXISTS job_launches_seq;

CREATE TABLE IF NOT EXISTS job_launches (
    job_id     TEXT        NOT NULL,
    session_id TEXT        NOT NULL REFERENCES session_owners (session_id) ON DELETE CASCADE,
    actor      TEXT        NOT NULL,
    kind       TEXT        NOT NULL,
    plan_step  TEXT        NOT NULL DEFAULT '',
    started_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    ended_at   TIMESTAMPTZ,
    state      TEXT        NOT NULL DEFAULT 'running',
    seq        BIGINT      NOT NULL DEFAULT nextval('job_launches_seq'),
    PRIMARY KEY (job_id, session_id),
    CONSTRAINT job_launches_state_known
        CHECK (state IN ('running', 'completed', 'failed', 'cancelled', 'unknown')),
    CONSTRAINT job_launches_open_has_no_end
        CHECK ((state = 'running') = (ended_at IS NULL))
);

-- The reads: a conversation's running and recent jobs (`GET /activity`), the stream's "changed since
-- the cursor", and an erasure's "every launch this person made".
CREATE INDEX IF NOT EXISTS job_launches_session_idx ON job_launches (session_id, started_at DESC);
CREATE INDEX IF NOT EXISTS job_launches_seq_idx ON job_launches (seq);
CREATE INDEX IF NOT EXISTS job_launches_actor_idx ON job_launches (actor);

SELECT chemclaw_scope_table('job_launches');

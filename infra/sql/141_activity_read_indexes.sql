-- Indexes for the reads behind `GET /sessions`, `GET /activity` and `GET /projects`.
--
-- Each is the access path of a statement that otherwise visits the whole table for every
-- conversation it examines (checked with EXPLAIN on a small migrated schema; a plan that does not
-- use an index at that size is not evidence of one at scale, so only paths a statement takes here
-- are added):
--
--   job_launches_running_idx            `agent/activity._FLAGS` (running count per listed
--                                       conversation), `_OPEN_RUNS` and the snapshot's job list:
--                                       `session_id = $1 AND state = 'running'`. Holds only the
--                                       rows still open, so it stays small however many have ended.
--   job_launches_actor_ended_idx        the snapshot's "which of my conversations ran a job since
--                                       …": `actor = $1 AND ended_at >= $2`, OR'd with the running
--                                       arm above.
--   pending_requests_waiting_session_idx  the snapshot's open-question count per conversation:
--                                       `session_id = $1 AND state = 'waiting'`.
--
-- `session_placement (actor, project_id)` was measured and left out: the primary key serves
-- `actor = $1`, and the project's conversation page is served by `session_placement_project_idx`
-- (the planner chose it at 2,500 filings over 25 projects, with and without a composite).
--
-- `CREATE INDEX` takes `SHARE` on its table for the build, inside the migration's one transaction
-- (`infra/sql/README.md`, *Migrations that lock a hot table*, has the pre-build recipe).
CREATE INDEX IF NOT EXISTS job_launches_running_idx
    ON job_launches (session_id) WHERE state = 'running';
CREATE INDEX IF NOT EXISTS job_launches_actor_ended_idx
    ON job_launches (actor, ended_at);
CREATE INDEX IF NOT EXISTS pending_requests_waiting_session_idx
    ON pending_requests (session_id) WHERE state = 'waiting';

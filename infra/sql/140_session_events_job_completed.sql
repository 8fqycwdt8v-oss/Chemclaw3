-- The completion a conversation was told of, found by job (`GET /events`).
--
-- `GET /events` builds a `job_completed` frame from the launch row and fills its `summary` with the
-- payload the per-conversation push-back carried for that conversation (`session_events`, kind
-- `job_completed`): the artefact and note links of a report, the degraded steps of a template. A
-- report run writes no `job_records` row, so that push is the only place its links exist. The read
-- is "the newest such row of this session for this job", per completed launch on a page.
--
-- Without this index it would scan every row of the session's mailbox (the only index on
-- `(session_id, ...)` is partial on unconsumed rows, and a claimed push is consumed). Partial on the
-- one kind, so it stays small: a handful of completions per conversation.
CREATE INDEX IF NOT EXISTS session_events_job_completed_idx
    ON session_events (session_id, (payload ->> 'job_id'), id)
    WHERE kind = 'job_completed';

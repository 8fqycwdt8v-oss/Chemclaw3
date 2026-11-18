-- Projects: a person's own folders for their conversations (`/projects`, `PATCH /sessions/{id}`).
--
-- **A project belongs to one person and is invisible to everybody else.** `projects.owner` is the
-- Entra object id of its creator; every route reads and writes only the caller's rows, and a
-- project id that is not the caller's is a 404, not a 403, so ids are no oracle.
--
-- **Placement is per person, not per conversation.** `session_placement` is keyed
-- `(actor, session_id)`: a member of a shared conversation files it in *their* project without
-- touching the owner's filing or anyone else's, and the owner's rename (the title) is the only
-- thing the two share. The foreign key `(actor, project_id) -> projects (owner, id)` makes a
-- cross-person placement impossible in the database rather than only in the route: a row can only
-- name a project its own actor owns.
--
-- **Deleting a project unplaces its conversations and deletes none**: the composite foreign key
-- cascades the placement rows away, and the conversations (and their other members' placements)
-- are untouched. A cascade runs with the table owner's privileges, so the runtime role's DELETE on
-- `session_placement` serves only an explicit "move out of any project".
--
-- **A conversation's placement cascades from `session_owners`**, so deleting or erasing the
-- conversation removes everybody's placement of it.
--
-- `archived_at` hides a project without unplacing anything; `position` orders a person's projects
-- (a client-assigned small integer, not a dense rank). Lengths are bounded at the door
-- (`api/schemas.py`) and the per-person count by `PROJECTS_MAX_PER_USER` in `agent/projects.py`,
-- enforced under a per-owner advisory lock; neither is a setting. The CHECKs here are the backstop
-- for a writer that is not the route.
CREATE TABLE IF NOT EXISTS projects (
    id          TEXT        PRIMARY KEY,
    owner       TEXT        NOT NULL,
    name        TEXT        NOT NULL,
    color       TEXT        NOT NULL DEFAULT '',
    position    INTEGER     NOT NULL DEFAULT 0,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    archived_at TIMESTAMPTZ,
    CONSTRAINT projects_name_bounded CHECK (char_length(name) BETWEEN 1 AND 200),
    CONSTRAINT projects_color_bounded CHECK (char_length(color) <= 32),
    CONSTRAINT projects_owner_id_key UNIQUE (owner, id)
);

CREATE INDEX IF NOT EXISTS projects_owner_idx ON projects (owner, position, created_at);

CREATE TABLE IF NOT EXISTS session_placement (
    actor      TEXT        NOT NULL,
    session_id TEXT        NOT NULL REFERENCES session_owners (session_id) ON DELETE CASCADE,
    project_id TEXT        NOT NULL,
    placed_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (actor, session_id),
    FOREIGN KEY (actor, project_id) REFERENCES projects (owner, id) ON DELETE CASCADE
);

-- "Which conversations are in this project" (`GET /sessions?project=`) and a session's erasure.
CREATE INDEX IF NOT EXISTS session_placement_project_idx ON session_placement (project_id);
CREATE INDEX IF NOT EXISTS session_placement_session_idx ON session_placement (session_id);

SELECT chemclaw_scope_table('projects');
SELECT chemclaw_scope_table('session_placement');

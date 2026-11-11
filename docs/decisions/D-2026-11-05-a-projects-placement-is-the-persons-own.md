# D-2026-11-05-a-projects-placement-is-the-persons-own — a project is one person's folder and filing a conversation in it is per person, enforced by a composite key

**Status:** accepted · **Date:** 2026-11-05 · **Decided by:** the owner (projects are server-backed)

## Context

Chemists group conversations by project. The grouping must follow them across browsers, so it lives on
the server. A conversation can be shared (`session_members`): the owner and members each want to file
it under their own project, and none of them may see or alter another's folders or filing.

## Options

1. **A `project_id` column on `session_owners`.** One filing per conversation, set by the owner. A
   member cannot file a shared conversation without changing the owner's, and a project would have to
   be visible to every member of its conversations.
2. **`projects(owner, …)` plus `session_placement(actor, session_id, project_id)`**, with the route
   checking that the project is the caller's. Per-person filing, but only the route stops a placement
   in somebody else's project.
3. **Option 2 with a composite foreign key `(actor, project_id) -> projects(owner, id)`.** The database
   refuses a cross-person placement whatever a route does, and the same key makes deleting a project
   unplace its conversations by cascade.

## Decision

**Option 3.** `PATCH /sessions/{id}` takes `title` (owner only) and `project_id` (the caller's own filing);
a request that asks for something its sender may not do is refused whole. A project that is not the
caller's is a 404, like an unknown one. Names, colours and the number of projects per person are
bounded at the door (`agent/projects.py`, `api/schemas.py`). `GET /sessions?project=` lists the
conversations the caller filed there, owned or shared. Deleting a project never deletes a conversation.
The per-person count is held under a per-owner advisory lock in the creating transaction, and a
filing needs access to the conversation (route and store); removing a member removes their filing.

## Consequences

- Tables `projects` and `session_placement` (migration 138); both are tenant-scoped, erased with a
  leaver, and `session_placement` cascades from the conversation.
- Tests: `tests/test_projects.py`.

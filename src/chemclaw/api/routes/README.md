# `chemclaw.api.routes` — the front door's routes, one module per resource

The front door's routes, split by resource (R3.2). **No count is written here** — the live number
is whatever `tests/test_route_auth_coverage.py` walks on the built app. The split is behavior-preserving, and the seam that makes it safe
is **`app.state`, not lexical capture**: every route reads the process's live structures through
`chemclaw.api.state.state(request)`, so nothing observable moved when the handlers left the
factory. `create_app` remains the only factory — each module exposes plain handlers plus one
`register(app)` that attaches them with the app's own decorators, and no module builds an app.
(Not `APIRouter` + `include_router`: since FastAPI 0.139 inclusion is lazy — `app.routes` would
hold opaque `_IncludedRouter` nodes, hiding every route from the tests that walk the table by
type — and a standalone router's routes carry no `dependency_overrides_provider`, which silently
disables `app.dependency_overrides`.)

| module | routes |
|---|---|
| `ops.py` | `GET /healthz`, `GET /readyz`, `GET /metrics` (the three deliberately unauthenticated probes), plus `GET /schedules` — operator surfaces, not chemist ones |
| `sessions.py` | `POST/GET /sessions` (`?project=` lists one project's), `PATCH /sessions/{id}` (rename: owner; file in one's own project: anyone in it), `GET /sessions/{id}/messages`, `DELETE /sessions/{id}`, `POST /sessions/{id}/fork`, `POST /sessions/{id}/attachments`, `GET /profiles` — creating, listing, reading, branching and deleting conversations |
| `members.py` | `GET /sessions/{id}/members`, `PUT/DELETE /sessions/{id}/members/{actor}`, `GET /sessions/shared` — who besides its owner may reach a session (`D-2026-09-27-in-a-shared-session-the-sender-governs`). Admitting is the owner's, removing is the owner's or a member leaving, and a member's turns run as the member. **Answers 403 to a member asking for an owner's act**, beside the session gate's 404 for a stranger, because a member already knows the session exists |
| `turns.py` | `POST /sessions/{id}/messages` — the SSE turn stream, the one route with real concurrency machinery (admission, leases, budget) — `POST /sessions/{id}/turn/stop`, which is how a chemist ends one, and `GET /sessions/{id}/queue` / `DELETE /sessions/{id}/queue/{ticket}`, the line of messages waiting for the running turn (`agent/session_queue.py`) |
| `streams.py` | `GET /sessions/{id}/events` — the job push-back stream and its per-user/per-pod caps — `GET /digests`, the same machinery over the cross-session digest feed, and `GET /check-ins`, the caller's own blocked work as the check-in sweep left it |
| `activity.py` | `GET /activity` — the caller's conversations with a turn running, a queued message, a running or just-finished job or a waiting question, in one bounded query — and `GET /events`, ONE resumable SSE stream per person over `session_events` and `job_launches` that claims nothing (`D-2026-11-05-the-user-stream-reads-by-cursor-and-claims-nothing`). It reuses `streams.py`'s slot ledger and response class; a deployment without the durable store answers an empty snapshot with `durable: false` and refuses the stream with 501 |
| `projects.py` | `GET/POST /projects`, `PATCH/DELETE /projects/{id}` — a person's own folders, invisible to everybody else (a stranger's id is a 404). Filing a conversation is `PATCH /sessions/{id}` (`D-2026-11-05-a-projects-placement-is-the-persons-own`) |
| `results.py` | `GET /sessions/{id}/tool-results/{ref}` — the full text of what one tool returned, which the 200-character `ToolResultEvent.preview` cannot carry. Session-scoped so it reuses `resolve_session` rather than inventing an auth story for a bare `/tool-results/{ref}` |
| `plan.py` | `GET/POST /sessions/{id}/plan[...]` — the pre-execution harness-plan gate (D-137/D-167) — plus `GET /plans/pending`, the cross-session inbox of plans nobody has decided, which is the only one of the three not addressed by a session id because it is what finds the session |
| `pending.py` | `GET /pending`, `POST /pending/{id}/answer` — the questions an agent asked a chemist and is waiting on, addressed by request rather than by session for the same reason `/plans/pending` is |
| `protocols.py` | `GET /protocols[...]`, `GET /protocols/{id}/diff`, `GET /protocols/{id}/run-sheet.csv`, `POST /protocols/{id}/revisions`, `POST /protocols/{id}/status` — the design revision surface. **The two write routes answer a stranger 403 rather than 404**, because a protocol is not owner-scoped the way a session is; worth knowing before reading their gate as an inconsistency (a session route answers 403 only to a *member* asking for an owner's act, never to a stranger) |
| `exhibits.py` | `GET/POST /sessions/{id}/exhibits`, `GET /sessions/{id}/exhibits/{xid}[/revisions,/diff,/export.{fmt}]`, `POST /sessions/{id}/exhibits/{xid}/revisions`, `GET /exhibits` — the artefacts beside the chat (`D-2026-10-02-an-artefact-is-part-of-the-answer-not-an-effect`). Session-scoped through the session gate, so the owner and a member may read and revise and a stranger gets 404; a stale revision is 409 `stale_revision` naming the head, and a person's write is pushed to the session's other tabs on `GET /sessions/{id}/events` |
| `calc_artifacts.py` | `GET /calc-artifacts/content?ref=` — one stored calculation by-product's bytes, as the attachment a geometry artefact's `source` points at. `CurrentUser`-gated, not owner-scoped, for `notes.py`'s reason: the calculation cache is shared and an artifact has no owner. 413 above `calc_artifact_max_download_bytes`, judged from the recorded size before the blob is read |
| `notes.py` | `GET /notes/{id}` — one knowledge note as the `NoteView` `expand_note` returns, so a citation chip resolves to the note it cites. `CurrentUser`-gated, not owner-scoped: the graph has no owner |
| `jobs.py` | `GET/DELETE /jobs[...]` — the durable-run surface over `job_records` |
| `workflows.py` | `GET /workflows`, `GET/DELETE /workflows/{name}`, `POST /workflows/{name}/approval` — a chemist's own composed workflows, and the standing approval that lets one launch durable jobs. **Routes and deliberately not agent tools**, for `plan.py`'s reason: a model must never authorize its own plan, and the guarantee is obtained by not building the tool. Owner-scoped, so somebody else's name is a 404 rather than a 403 |
| `watches.py` | `GET /watches`, `DELETE /watches/{id}` — a chemist's own standing queries (`agent/subscriptions.py`) and whether digests evaluate them. Seeing and stopping only: saving stays the `watch_for` tool. Owner-scoped in the statement, so somebody else's id is a 404 |
| `skills.py` | `GET/POST /skills/mine`, `GET/DELETE /skills/mine/{name}` — a chemist's own skills: judgment that reshapes their turns and nobody else's. **Routes and deliberately not agent tools**, for `plan.py`'s and `workflows.py`'s reason and one stronger: a skill is injected into the prompt with no citation trail, so `skills/backends.SkillsReadOnlyRefusal` refuses every write a turn could attempt and this is the only way in. Owner-scoped by construction — no parameter names whose tier is touched, so there is no authorization decision here to get wrong — and a 503 rather than an empty list when the deployment keeps no store |
| `org_skills.py` | `GET/POST /skills/org`, `GET/DELETE /skills/org/{name}`, `GET /skills/org/{name}/versions`, `POST /skills/org/{name}/revert` — the organisation's tier (`skills/store.py`). **Open to read, closed to change**: the reads take any authenticated caller, because the people a shared tier acts on must be able to see it; the writes take the privileged role, and a refusal is a 403 plus `record_refusal`. A revert names a body the store already holds |
| `proposals.py` | `GET /proposals`, `POST /proposals/{kind}/{name}` — the human gate on a change to what the agent *does*. The agent proposes with `propose_skill`; nothing it can call decides, which is `plan.py`'s reason and `skills.py`'s. Owner-scoped by construction. A decision binds to the `content_hash` the person was shown, so a proposal superseded between the read and the click is a 404 rather than a decision about a document nobody read — the control `plan_approvals` gets from keying on `plan_hash`. Accepting writes the skill inside the decision, and refuses with the same 409 `POST /skills/mine` gives at `agent_local_skills_max`, leaving the proposal open |

`caching.py` holds no route. It is the conditional-GET policy the two *read* routes above share —
`results.py` and `notes.py` — and it exists because the caching header a surface asked for
(`public, max-age=31536000, immutable`) is wrong on both of them, in two different ways its module
docstring sets out. One module rather than two header literals, so the two routes cannot drift into
disagreeing policies.

`skill_http.py` holds no route either. It is the one translation the three skill-writing surfaces —
`skills.py`, `org_skills.py` and `proposals.py` — share: a `SkillRefused` as 409 or 422, and a
missing store as a 503 rather than an empty tier. It was four copies of the one and three of the
other, and a status code that drifted on one surface would give a refusal two meanings.

Two conventions to keep, both enforced by tests rather than asked for:

- **Every route outside the three probes takes `CurrentUser`** (`chemclaw.api.deps`), directly or
  through a resource gate like `CurrentSession` — `tests/test_route_auth_coverage.py` walks the
  built app's dependency trees and pins the open set to exactly `/healthz`, `/readyz`, `/metrics`.
- **Collaborators the test suite patches on `chemclaw.api.app` are read through that module at
  call time** (`from chemclaw.api import app as front_door` … `front_door.job_status(...)`), never
  imported into a route module by name. The suite's seam is the front-door module
  (`monkeypatch.setattr("chemclaw.api.app.job_status", …)`), and a name imported here would be a
  private binding a patch could no longer reach. The import is circular on purpose and safe: both
  sides bind module objects and dereference attributes only at call time.

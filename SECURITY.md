# Security posture

This documents what Chemclaw enforces today, what is gated on live infrastructure, and how to
deploy it safely. For the design rationale see `docs/decisions/` D-043, D-044, D-047, D-052 and
`D-2026-08-20-a-tenant-is-a-jwks-document-and-an-issuer-string`; D-045 and D-046 designed the
outbound workload-identity and On-Behalf-Of exchanges, which were later deleted (see "Transport
identity" below).

## What is enforced

- **Front-door authentication (Entra OIDC).** Every non-health request to the run service carries an
  Entra-issued token that `api/auth.py::validate_token` verifies: RS256 signature against the
  tenant JWKS, **audience** (`entra_audience` — the confused-deputy guard, since the front door is
  both an OAuth client and a protected resource), issuer, and a required `exp`. The claims become a
  `Principal` (`oid`/`upn`/roles) that attributes and authorizes every backend action.
- **The reject-if-absent rule.** Every *user-triggered* durable workflow is user-specific:
  `agent/authz.py::require_actor` returns the turn's Entra `oid` and, under enforcement, **rejects a
  trigger with no authenticated user** before any durable work starts. The `oid` is stamped into the
  workflow payload (`requested_by`), never inferred later.
- **One authorization gate for expensive actions.** `agent/authz.py::authorize_trigger(action)` is
  the single place a costly calculation or BO trigger is checked: a job a connector manifest declares
  `expensive: true`, or an action named in `entra_expensive_actions`, runs only for a caller holding
  one of `entra_privileged_roles` — and an empty role set refuses everyone rather than admitting
  them. The manifest declaration is the source; `entra_expensive_actions` adds to it for anything
  outside a bundle. This holds even when the harness plans
  autonomously — an autonomously-planned todo cannot launch a job outside the requesting user's
  entitlements.
- **Role-scoped skills.** `skills/access.py::RoleScopedSkills` hides a gated skill
  (`skill_role_gates`: skill → allowed roles) from a caller holding none of its roles (D-052).
- **Ambient identity, one carrier.** The runner stamps the validated identity into
  `src/chemclaw/core/identity_context.py` (a task-local `contextvar`); audit, the authz gate, job attribution,
  and skill scoping all read it there, so concurrent turns never cross identities.
- **The audit trail.** `src/chemclaw/agent/audit.py` logs every agent tool call once (correlation id, actor,
  truncated args, outcome, latency) via a single middleware, with an optional append-only Postgres
  `audit_events` sink (default log-only).
- **Provenance, not pre-approval, on knowledge.** Anything the agent generates (job results,
  notes, reports, distilled playbooks) enters the knowledge graph directly, stamped
  `created_by: agent` and served beside its own citations, and is corrected by a `contradicts`
  edge or a supersession rather than reviewed before it lands
  (`D-2026-09-05-the-gate-follows-behaviour-not-knowledge`). **What this is not**: it is not a
  control that stops a wrong machine-written claim being served — it is what makes one visible as
  machine-written and reversible once seen. The line that remains is on *behaviour*: a skill
  changes every later answer with no citation trail, so **no agent path writes one at all** —
  `skills/backends.SkillsReadOnlyRefusal` and `skills/backends.PermittedStoreBackend` refuse
  every write through the skills surface, on all three tiers alike. They differ in *who* may write,
  never in whether a turn may, and who that is follows the blast radius
  (`D-2026-09-20-a-behaviour-change-is-gated-by-its-blast-radius`). `skills/` is git-resident, so a
  change to it is an ordinary reviewed commit by a person with push rights. The organisation's tier
  acts on every turn in this deployment and changes through `POST /skills/org`, which takes the
  privileged role `entra_privileged_roles` names — the same set that guards every write tool — and
  refuses with a 403 that is recorded on `chemclaw_authz_refusals_total`. A chemist's own skills
  change through `POST /skills/mine`, a route they call, and reach nobody else's turns
  (`D-2026-09-18-a-skill-a-chemist-keeps-is-behaviour-they-approved`). Stated as the refusal rather
  than as "an admin reviews it", because the refusal is the part this system implements; the review
  is the repository's, and a deployment that grants push rights widely has weakened it without any
  code changing. The personal tier has no review at all and earns that by its blast radius — one
  person's turns — plus the route that lists, reads and removes what is acting on them. The
  organisation's tier has a role gate *and* open reads for the same reason read the other way: it
  acts on people who did not approve it, so all of them can see what it says and what it replaced.
- **Transport identity (non-Entra bridges).** Identity rides *inside* the workflow payload, so the
  transports are authenticated separately: Temporal by mTLS (`temporal_tls_*`) or a Cloud API key,
  and every MCP endpoint by a mounted bearer token (F4-T6). No backend component mints an outbound
  Entra token of its own: the workload-identity-federation and On-Behalf-Of exchanges written for
  F4-T2/F4-T4 were deleted, having never acquired a caller. What that guarantee rested on holds
  anyway and more simply — there is no client secret at rest because there is no outbound token
  exchange at all.
- **A long-lived stream renews its identity.** `GET /events` reads the caller's principal and roles
  once, when it opens, and `Principal` carries no token expiry, so the stream ends after
  `activity_stream_max_seconds` (15 minutes) and the reconnect authenticates again; a revoked token or a
  removed role takes effect within that time. Every poll still scopes its rows to the sessions the
  caller owns or was admitted to, so membership changes are immediate
  (`D-2026-11-05-the-user-stream-reads-by-cursor-and-claims-nothing`).
- **The read-only MCP face** (`CHEMCLAW_COMPONENT=mcp-face`, `api/mcp_face.py`) exposes this
  system as a tool to another agent. It is **off by default** in the chart (`mcpFace.enabled`), its
  whole authorization is one bearer token named by `mcp_face_token_env` (an unset variable refuses
  every call), and it advertises only tools derived from `agent.authz.READ_ONLY_TOOLS`, so nothing
  reachable through it can launch a job, write a note or settle a wait. Publishing it outside the
  cluster is a separate opt-in from the front door's Route.

## Data handling & logging (PII in the audit trail)

The audit trail records **who ran what**: alongside the actor's Entra `oid`, it stores each tool
call's *arguments*, which are user free text (a chemist's message, a confirmed-answer payload) and so
may contain PII or confidential chemistry. This is intentional — the trail exists to be an
attributable "who did what to which inputs" record — but it has data-handling consequences:

- **Bounded, not omitted.** `agent_audit_max_arg_chars` (default 200) caps how much of each argument
  is stored, so a record cannot balloon, but the excerpt is still real user content.
- **Two sinks.** The stdlib log is always written; the append-only Postgres `audit_events` sink is
  optional. A deployment's **log retention, access control, and PII policy must cover both** — the
  audit trail is subject to the same data-protection rules as any store of user content.
- **Client-facing surfaces do not leak it.** Turn errors return a generic, session-keyed message
  (the detail is logged server-side only), token-validation failures return a generic 401, and
  upstream response bodies are bounded before they reach a log — so the trail is the *deliberate*
  place user content is retained, not an accidental one. An **unreachable tenant JWKS answers 503**,
  not 401: it is our outage rather than the caller's bad credential, and reporting it as a rejected
  token both misinforms the user and files a dependency failure under "someone is probing us".

## Accepted exposures

Two reads are authenticated but **not owner-scoped**, and that is a decision rather than an
oversight. Both are recorded here rather than only in a route docstring, because an accepted
data-exposure decision belongs where a reviewer looks for one.

- **`GET /jobs` lists every finished durable run's `rationale` and `summary`, and `GET /jobs/{id}`
  returns its full result, to any authenticated principal.** The listing is the cross-project
  learning D-004/KM-9 argues for — "have we run this before, and why" — and the agent's own
  `find_past_jobs` is unscoped on the same grounds, so withholding it from a chemist while the
  agent reads it on their behalf would be a distinction without a difference.

  The payload is not scoped either, and the reason is mechanical rather than a policy preference:
  `job_workflow_id` hashes `[connector, job, payload]` and **deliberately excludes the requester**
  (D-011 — never compute twice), so two chemists asking for the same calculation join *one* run.
  `job_records` then has one row for it, and its upsert sets `requested_by = EXCLUDED.requested_by`
  precisely so the row does not contradict itself. `requested_by` is therefore "who last asked",
  not an owner — scoping the result on it would withhold a run's answer from a chemist who
  requested that very run. `cancel_durable_job` makes the same argument out loud and is gated on a
  privileged role for it.

  What this means in practice: **a `rationale` is written for colleagues to read.** It is where a
  chemist says why they are running something — programme names, compound codes, project
  reasoning — and every authenticated principal can read it. Only connector jobs are recorded this
  way; a development *report*, whose content depends on the requester's document-share
  entitlements, is not in `job_records` at all and its workflow id is keyed on the actor and their
  roles, so it can be neither listed nor derived by anyone else.

- **`GET /healthz`, `GET /readyz` and `GET /metrics` are unauthenticated** (a kubelet and a scrape
  have no identity). `/readyz` reports how many connectors are unhealthy and never which;
  `/metrics` carries a declared label allowlist — it does name which connector is unhealthy
  (`chemclaw_connector_unhealthy`), and carries no session id, user or turn content. The front
  door's `/metrics` is on the same port as the chat API, so the Route publishes it on the external
  host; a NetworkPolicy selects peers, not paths, and cannot hide it. The residual exposure is
  operational reconnaissance, and `route.ipWhitelist` is the control for a deployment that will not
  accept it.

## Front-door hardening

The browser-facing run service sets `Content-Security-Policy`, `X-Content-Type-Options: nosniff`,
`X-Frame-Options: DENY`, and HSTS (config-gated by `service_security_headers`, default on); bounds
each chat message (`service_max_message_chars`) and the live-session cache
(`service_max_live_sessions`); and **refuses to start** if it would run unauthenticated
(`entra_required=false`) on a non-loopback bind — `service_allow_insecure=true` is the explicit,
named opt-out (SEC-2). It does not serve an OpenAPI schema,
Swagger or ReDoc page: all three are plain routes no dependency can gate, and the schema alone
documents every route, parameter and model the service has.
See `docs/archive/audit/` for the audit that added these.

## The enforcement switch

`entra_required` gates enforcement centrally:

- **`entra_required=true`** (every real deployment): a missing/invalid token is a 401, `require_actor`
  rejects an absent user, and `authorize_trigger` applies. Set the tenant/client/audience alongside.
- **`entra_required=false`** (local dev only, no tenant): a fixed dev `Principal` stands in, the
  authz gates are open, and user-triggered workflows attribute to `service_actor_id`. **Never run a
  shared or exposed deployment in this mode.** The testing CLI's `--admin` bypass (`src/chemclaw/cli/chat.py`)
  is a dev-only convenience and inherits this caveat.

The raw LLM inference credential is the one deliberate exception to Entra: it is a single generic API
key (the model call is not a user-scoped resource), not a per-user token.

## Live edges still open

The enforced identity chain has run end to end: token validation against a real JWKS document and
issuer (the `Chemclaw3_mock` tenant, `D-2026-08-20-a-tenant-is-a-jwks-document-and-an-issuer-string`),
and on a local kind cluster (`make kind-up` in its `oidc-mock` auth mode, `deploy/kind/README.md`)
sign-in enforced over https, Postgres TLS, Temporal mTLS against a self-hosted broker, and the
chart's NetworkPolicies on a CNI that enforces them. What still needs a real environment, and must be
validated in a staging tenant/cluster before production (`docs/planning/BACKLOG.md`, "Gated on
infrastructure this environment does not have"):

- Browser sign-in against a real Entra tenant (the one unproven hop is browser → tenant).
- A real OpenShift cluster: the Route, the security context constraints and the cluster's own
  monitoring stack.
- A shared Temporal broker or a Temporal Cloud API key, rather than the lane's own broker.

## Autonomy note

`harness_autonomy` defaults to `plan_only` (approval-first: the agent presents a plan before
executing). `execute` lets the agent work through its todo list autonomously, chaining tool calls —
including durable/expensive jobs — without a human turn between them, bounded by
`harness_max_loop_iterations`. Expensive actions remain gated by `authorize_trigger`, but review the
exposure and entitlements before enabling `execute` for anything beyond a single trusted operator.

## Reporting

This is a research prototype, not a published product. Report a suspected vulnerability privately to
the maintainers rather than opening a public issue.

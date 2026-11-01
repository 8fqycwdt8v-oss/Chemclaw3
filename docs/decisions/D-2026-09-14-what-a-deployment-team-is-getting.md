# D-2026-09-14-what-a-deployment-team-is-getting — the production-readiness record for `Chemclaw3`

## Status

Accepted. This is the repository's readiness record: what is **enforced**, what is **bounded**,
what is **measured**, and what is **explicitly accepted** as unbounded or unproven.

## How to read it, and why it is written this way

**Every clause names the test that holds it.** A clause with no test was rewritten as an accepted
risk or deleted — that rule is the document, not a preface to it. This repository's own history is
of prose outrunning its commit: `mcp_servers/calc/` was asserted deleted across four ADRs while
still dispatchable, `audit_events.agent` was documented as naming the agent beside the human on
every row it had never once carried, and the runbook described a `trivy` gate that ran nowhere.
This is the document most likely to be believed without checking, so it is the one that may claim
least.

Three things it deliberately does **not** do. It states no counts that live in a test — a ceiling, a
skip count, a prefix size, how many labelled pairs a probe set holds — because a number in prose is
a claim about one commit
(`D-2026-09-03-a-number-in-prose-is-a-claim-about-a-commit`), and every one of those has gone stale
inside a day at least once here. The measured figures in §3 are the exception and are *not* that
shape: a benchmark score and a live run's readings describe one execution somebody can repeat, and
each names the ADR or the target that produced it. **Where that execution's own record is not in
this tree, the row says so** — repeatable and reproduced-here are different claims, and a row
carrying figures nobody here can re-derive owes a reader the difference
(`D-2026-09-14-a-pinned-figure-is-a-control-only-if-it-can-go-stale`). It makes no claim about `Chemclaw3-mcp`, `Chemclaw3_ui` or
`Chemclaw3_mock` beyond what a test in *this* tree reads out of them. And it does not grade: there
is no "ready / not ready" verdict, because that judgement belongs to whoever is accepting the risks
in the fourth section, and a verdict here would let them skip reading it.

## 1. Enforced — the system refuses

| Claim | Held by |
| --- | --- |
| Under `entra_required`, the production app runs against a **real HTTP JWKS with nothing patched**: a token failing any one check, one signed by an unpublished key, and one naming an unpublished `kid` are each refused, and one chemist's session is invisible to another | `tests/test_entra_end_to_end.py` |
| Every route requires a principal except a named allowlist, the allowlist is exactly the open routes, and an enforced app has **no** ungatable surface at all | `tests/test_route_auth_coverage.py` |
| `require_actor` rejects an absent user rather than running the call as nobody | `tests/test_authz.py::test_require_actor_rejects_absent_user`, `tests/test_tool_authz.py` |
| An expensive job is refused for a requester without the entitlement, including a template step launched by another step | `tests/test_authz.py`, `tests/test_template_job_step.py` |
| A plan-gated tool cannot be called under an unapproved plan | `tests/test_plan_gate.py` |
| The skills tree is read-only to the agent, and a role-refused skill is absent from the listing, unreadable by path, unreachable by glob or grep, and refuses without saying whether it exists | `tests/test_skill_backend.py::test_the_skills_tree_is_read_only`, `tests/test_skill_access.py` |
| `audit_events` is INSERT-only by grant, and the migration ledger is never granted a write verb | `tests/test_database_privileges.py` |
| The grants the runtime role really holds are the matrix the grant file declares, materialised and read back | `tests/test_runtime_ddl_privilege.py` |
| The chart refuses to render until a release states its egress posture, its retention posture and its Temporal namespace | `tests/test_deploy_chart.py` |
| A NetworkPolicy selects peers rather than paths, and every workload an Ingress-typed rule must select is selected | `tests/test_deploy_chart.py` |
| The process refuses to start in the configurations that would silently open a gate — an exposed bind without `entra_required`, a loopback gateway not declared as one, and the rest of that set | `tests/test_config.py` |
| An identity header does not survive a cross-origin redirect: the hook strips everything it stamps, trace context included | `tests/test_connector_identity.py` |
| Every connector this repository hosts authenticates its own `/mcp`; a declared `token_env` that is unset refuses | `tests/test_connector_identity.py` |
| Layering: import direction between packages, and which third-party stack a package may import | `tests/test_layering.py`, `tests/test_third_party_layering.py` |
| A migration is additive; a rollback re-applies its own grant file | `tests/test_migrations_are_additive.py`, `tests/test_database_privileges.py` |
| The dependency closure carries no known vulnerability, blocking, in both workflows | `Makefile::deps-audit`, `tests/test_deploy_chart.py::test_the_dependency_audit_gates_every_pull_request_and_the_local_gate` |
| The built image carries no fixable HIGH/CRITICAL, blocking, on pull requests too | `.github/workflows/image.yml`, `tests/test_deploy_chart.py::test_every_supply_chain_gate_the_runbook_names_actually_runs` |

## 2. Bounded — a ceiling exists and something enforces it

| Claim | Held by |
| --- | --- |
| A model request is bounded: the thread is compacted against a **billed**-token budget that charges the request's own prefix unconditionally | `tests/test_compaction.py` |
| That prefix cannot grow silently: it is observed off the compiled graph with connectors bound, and ratcheted | `tests/test_context_floor.py` |
| A single tool result is bounded head-and-tail, with a notice naming itself as system text | `tests/test_tool_result_size.py` |
| A turn cannot loop forever: a first-party `before_model` counter, so the number that enforces and the number that records are one number | `tests/test_langgraph_agent.py`, `tests/test_middleware_order.py` |
| A turn cannot *spend* without limit either, which is the different question the iteration cap cannot answer: the ceiling is enforced in `before_model`, counted in a `TurnTotal` channel so a fan-out shares one budget rather than getting one each, and metered off the provider's own bill — and `agent_max_turn_billed_tokens` **ships on** | `tests/test_spend_cap.py` |
| Concurrent turns cannot pile onto the model endpoint: each takes a permit, the overshoot at the boundary never exceeds the cap, and the wait is reported on the stream | `tests/test_concurrency_claims.py`, `tests/test_service.py` |
| A session's stream count is bounded per user and per process | `tests/test_service.py`, `tests/test_session_events.py` |
| Every dispatched activity bounds its queue wait, and one nobody polls fails instead of waiting for ever | `tests/test_activity_queue_bound.py` |
| A connector request has a wall-clock bound, and the calculation backend's own process group is killed on timeout | `tests/test_connector_transport.py` |
| The fleet's Postgres connection demand is bounded by the chart's own arithmetic, refused at render if exceeded | `tests/test_deploy_chart.py` |
| Retention sweeps delete by declared window, and a deletion cannot orphan a message pair | `tests/test_retention.py`, `tests/test_message_pairing.py` |
| A note prune cannot act on a corpus newer than the one this pod holds | `tests/test_note_index_external.py` |
| A published SSE contract cannot change without the fixture and the OpenAPI document changing with it | `tests/test_event_contract.py` |
| A workflow history written by the previous release still replays | `tests/test_workflow_replay.py` |
| A state channel a hook writes is one the graph declares | `tests/test_state_channels.py` |
| Every shape upstream never promised is asserted in one file, each naming the module that would break — and two of them assert an *absence*, so upstream fixing something turns the workaround red | `tests/test_upstream_surface.py` |

## 3. Measured — a number somebody can reproduce

| Measurement | Where |
| --- | --- |
| **ChemBench: the full system scores 62/100; the same model under the toolless control arm scores 74/100** — 12 points worse, with 20 answers naming no option against 10. **The variable is the system prompt, not the tools**: that control arm replaces the default prose wholesale, and the three-arm run behind that correction held one variable at a time. **That run's own figures are not reproducible from this tree**: it was a review session's, against a gateway this environment cannot reach (HTTP 400, credit balance too low), and no transcripts of it are committed. The published pair is `make live-benchmark`'s and the vendored corpus is keyed, so both halves are one run away for anybody with a balance: `data/evals/profiles/tools-removed.yaml` is the arm that varies only the tools, and `infra/live/processes.sh` already registers it | `D-2026-09-14-a-number-somebody-else-can-produce` as corrected by `D-2026-09-14-tools-were-never-the-variable`, `make live-benchmark` |
| Tool use helps about a third of the time and hurts about a quarter, on this repository's own probes — measured against the same control arm, so it carries the same confound and is queued for a re-run | `D-2026-09-04-tools-help-a-third-of-the-time-and-hurt-a-quarter`, `D-2026-09-14-tools-were-never-the-variable` |
| Retrieval recall over the labelled (query, note) pairs the probe set declares — how many there are is what `tests/test_probe_coverage.py` counts, not a figure here | `make live-probes`, `tests/test_probe_coverage.py` |
| A turn's cost ratio, over turns the system really ran | `make live-turn-cost` |
| The request prefix, observed off the wire rather than re-derived | `tests/test_context_floor.py` |
| Mutation scores for the invariant-bearing modules the mutation job selects, on a schedule — which modules and how many is that job's own list | `.github/workflows/mutants.yml`, `make mutant-results` |
| **The four-tier stack starts and serves, against a real model gateway.** 2026-09-14: `make live-infra`, `make live-up` with `CHEMCLAW_LLM_BASE_URL` naming a gateway, then 331 probes — Postgres, Temporal, four workers, the connector fleet and the front door up; 26 distinct tools exercised across the fleet and core | `make live-probes`. That run's transcripts are no longer in this tree; `make live-probes` writes a fresh set under the gitignored `.live/` directory |
| **All four repositories run together.** 2026-09-14: fifteen processes up and answering readiness — `Chemclaw3_mock`'s two, `Chemclaw3-mcp`'s six, this repository's six, `Chemclaw3_ui`'s two. Read back: front door `/readyz` 200, UI SPA 200, `reaction_records` 2103, `session_messages` 1245. Each fleet credential is *enforced* rather than declared, which is what every "credential accepted" line in that lane is | `infra/live/e2e-full-stack/up.sh` |

**The ChemBench number is stated first because it is the only figure in this document that somebody
outside this family produced the questions for, and it is the one that does not flatter the
system.** It is not a defect: a closed-book chemistry question has no evidence in any corpus this
deployment holds, and the agent is told not to answer without evidence, so it declines — which is
the behaviour a process chemist should want and a benchmark scores as wrong. It is stated anyway,
because a readiness record that omits the one external number is exactly the failure this
programme has spent ten waves correcting. What it means for a deployment: **this system is worth
deploying for the work it can cite, and it is measurably worse than the bare model at work it
cannot.**

**What that 12-point gap is the price of has been corrected, and the correction is the reason this
row names two ADRs.** The control arm does not only drop the tools, it replaces the whole system
prompt, so the published pair attributed a prompt effect to the tool surface — the same defect the
benchmark's own ADR opens with, one level up. `data/evals/profiles/tools-removed.yaml` is the arm
that varies only the tools, and it is unmeasured here because re-running the benchmark needs a
gateway balance this environment does not have. The sentence above survives the correction: the gap
is the price of grounding. What changes is that grounding is an *instruction*, and a deployment
that wants the model's closed-book score back changes the prompt rather than the tool surface.

## 4. Accepted — unbounded, unproven, or out of reach

Each of these is a real gap and none is mitigated by anything in this repository. **Three different
kinds of answer appear in the right-hand column and the difference matters**: a `BACKLOG.md` "Deferred"
row with a trigger (work a *condition* unblocks), a `BACKLOG.md` open row with an anchor (work somebody can
start), or — for some of them — neither, because the answer is a setting, a credential or a tenant
rather than work in this tree. A row whose answer is "set it" is not tracked in a register and
saying so is the point: nothing here is left implied, including which gaps have no ticket.

| Accepted | Why it is accepted, and what would close it |
| --- | --- |
| **No cluster has ever run this.** No registry has received a push, no `helm upgrade` has touched a namespace, no `databricks bundle` has reached a workspace. The pipelines exist and every claim they make *about this tree* is checked (`tests/test_jenkins_delivery.py`); nothing here is evidence about somebody's infrastructure | `BACKLOG.md`, "Push-to-registry + `helm upgrade` rollout, run". A namespace, a registry and their credentials |
| **Retention is off in the shipped configuration.** Every `retention_*_days` defaults to 0, so a deployment that states no posture keeps every durable row for the deployment's lifetime. The chart refuses to render without a posture, which makes it a decision rather than a default | State `retention.windows` or `retention.unboundedGrowthAccepted` at release |
| **The browser → tenant hop is unproven.** `tests/test_entra_end_to_end.py` runs the production app against a real HTTP JWKS with nothing patched; what it cannot do is drive MSAL against `login.microsoftonline.com`, and mocking that is mocking a login UI rather than a key set | A real tenant |
| **Nothing has ever run two background workers against one `background-jobs` queue.** `workers.background.replicas` stays 1, and the reason is now that **nobody has driven two** rather than that two are known to break: the prune half became revision-bounded (`D-2026-09-14-a-prune-needs-the-corpus-two-pods-disagree-about`) and the re-embedding half became a content hash, so two clones of one commit agree about every note (`D-2026-09-16-a-fingerprint-that-names-a-checkout-is-not-a-fingerprint-of-a-note`). What is left is an argument about four mechanisms that nobody has observed with two workers polling | `BACKLOG.md`, and the live Temporal edge it needs |
| **The `github-actions` dependency closure is audited by nothing.** Actions are pinned by commit, which bounds *what runs* and says nothing about whether it is vulnerable. Measured 2026-09-14: all four actions in use carry zero advisories, so a gate today would be a control with nothing behind it | `BACKLOG.md`, with the OSV query shape named. Trigger: the first advisory on an action here |
| **Two of the four deployables have no chart.** `Chemclaw3_ui` and every `Chemclaw3-mcp` server are deployed by `oc set image` against a Deployment an operator created; a release cannot create one or move a port, a probe, a limit or an env var. The release now says so where it bites | `BACKLOG.md`, deferred. One real namespace, and the repository that owns the component |
| **The prefix this system really sends is this repository's ratchet plus what the sibling fleet serves**, and the second half goes stale on somebody else's merge schedule. `SERVED_ELSEWHERE_ALLOWANCE` is the bound; the check skips, loudly, without a sibling checkout | `tests/test_context_floor.py`, `tests/conftest.py::_report_sibling_skips` |
| **A cache miss on one key in different processes still computes twice.** Single-flighting is per process | `BACKLOG.md`, deferred with its trigger |
| **`propose_report` is registered twice**, deliberately, until `background-jobs` drains | `BACKLOG.md`, deferred, with the `temporal workflow list` query that makes "drained" observable |
| **`note_proposed` is still accepted by this repository's own probe reader**, deliberately, until every deployment sends the new name | `BACKLOG.md`, deferred |
| **A Postgres that accepts the socket and stops answering is not bounded by `/readyz`** — upstream in origin, and `api/routes/ops.py` claimed otherwise until it was measured with `docker pause` | `BACKLOG.md`, with the measurement |
| **No probe *score* has been produced on a real gateway.** The lane ran (above) and the credential's balance was exhausted **17 probes in**: the gateway answered HTTP 400 "credit balance is too low", so 315 of 331 booked `internal`, 15 answered, 1 was empty, and the judge pass failed for the same reason. The 20 recall-scored probes read 0.0 — and that is the refusal, **not** the corpus: `make live-infra` ran first and `note_index` holds 39 rows. What the run does prove is that the stack serves and that a gateway refusal degrades into a failed turn with an error code on the stream rather than into a hang | A credential with balance. Nothing in the tree changes |
| **A local `pytest` run with no database is not evidence about the durable layer.** The Postgres-backed set skips and still prints green; the run's own epilogue counts them and names what it is therefore not evidence about | `tests/conftest.py`'s terminal epilogue. Start the daemon |

## 5. What this document is not

It is not an argument that the system is ready. It is the four lists a person who has to decide
that would otherwise have to assemble by reading the tree, and the fourth list is the one that
decides it.

## What keeps it true

- Every test this record names **anywhere in it, §4 included**, exists —
  `tests/test_readiness_record.py::test_every_test_the_readiness_record_names_exists` resolves
  every `tests/…` path, and every `::function` where one is named, against the tree. A rename
  cannot retire a clause in silence, and a clause written against a test nobody wrote fails rather
  than reading as a control. What it cannot check is whether a clause *fairly describes* what its
  test proves — that is a review matter, like an ADR's prose, and the preamble says so.
- `tests/test_readiness_record.py::test_the_record_still_carries_all_four_sections` — a record that
  keeps "enforced / bounded / measured" and loses "accepted" reads as a stronger claim than the
  original while being strictly less honest.
- `tests/test_readiness_record.py::test_a_claim_about_a_shipped_default_agrees_with_the_setting`
  — a row stating what a setting ships as is checked against the setting. Two §4 rows went
  stale in two days because another session *closed* them, which is staleness in the
  reassuring direction: a record that understates what it has reads as honest until
  somebody re-derives it.
- `tests/test_readiness_record.py::test_the_external_benchmark_number_is_still_in_it` — the one
  figure nobody here chose the questions for is the one a later edit would drop.
- `tests/test_backlog_register.py` and `tests/test_decision_log.py` hold the two registers §4
  points at.

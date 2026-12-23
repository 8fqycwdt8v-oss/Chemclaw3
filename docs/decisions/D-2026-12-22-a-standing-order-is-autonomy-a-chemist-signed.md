# D-2026-12-22-a-standing-order-is-autonomy-a-chemist-signed — arriving data may start an unsupervised agent turn with a full write surface, but only under a standing order whose owner, scope, count and expiry were fixed in advance

**Status:** proposed · **Date:** 2026-12-22 · Supersedes in part
[`D-2026-10-21-a-job-ending-may-wake-a-follow-up-turn`](D-2026-10-21-a-job-ending-may-wake-a-follow-up-turn.md)
(its read-only bound on an event-woken turn) and the stance recorded in `durable/check_in.py`
(that a timer has no identity to act under).

## Context

Nothing in this system decides to do anything. Every durable launch begins at a human message:
`require_actor()` refuses a user-triggered workflow with no authenticated user, and the plan gate
puts a person in front of every side-effecting tool. What runs unattended is ingestion, indexing,
labelling, eviction and retention — `durable/schedules.py` fires fourteen jobs and not one of them
reasons.

Two mechanisms were built right up to the line and deliberately stopped there:

- `durable/check_in.py` runs no model, because "an agent step needs a `StepIdentity`, and a
  Schedule has none to give, so synthesizing one would be the system acting as a chemist on a
  timer".
- `D-2026-10-21` accepted event-woken reasoning on a job ending, pinned to the launcher's identity,
  and capped it at **read-only plus `propose_resubmission`**: "the follow-up turn can never
  launch". `durable/follow_up.py` is not built (plan item W14).

So a Suzuki screen lands in `reaction_records` at 02:00 and nothing looks at it until a chemist
asks. The owner's request is for the system to act on arriving data on its own.

The constraint that shapes every option: an agent turn that launches work must act **as** someone.
`authorize_tool`, `authorize_trigger` and the per-actor budget all read the ambient identity, and
`turn_costs` books spend against a principal. There is no representable turn with no actor, and
building one would mean deleting authorization rather than configuring it.

## Options

1. **Status quo** — arriving data reaches a chemist through a digest (`watch_for`, knowledge-graph
   notes only) and reaches the model only appended to their next message. No autonomy.
2. **Capped auto-launch of a pre-declared template** — a watch names one template in
   `data/templates/`, its inputs derived from the matching record, with a run cap. The system
   starts work but chooses none of it: a template author fixed the steps.
3. **Standing orders** — a chemist declares a trigger, an instruction in their own words, and
   bounds; arriving data that matches fires **one ordinary agent turn** with that chemist's full
   write surface, which chooses its own tools, including every durable launcher. Consent is given
   once, at creation, for a bounded population of future turns.
4. **A standing supervisor agent** watching all data and all jobs, acting on its own judgement for
   whoever it concerns. Retired by name in
   `D-2026-08-12-a-supervisor-that-holds-every-tool-has-no-reason-to-delegate`; it also acts for no
   one in particular, so no budget and no entitlement set apply to it.

## Decision

**Option 3.** Option 4 stays retired, and for the same reason as before: it has no principal. The
difference between 4 and 3 is not how much the agent may do — in 3 it may do everything its owner
may do — but whether a named person bounded it in advance.

A standing order is a row carrying:

- **`owner`** — the actor every fired turn runs as. Fixed at creation.
- **`instruction`** — what the chemist wants done, in prose. Not a template, not a tool list: the
  turn reads it as its task and chooses its own tools.
- **`scope`** — which arriving records match: project, source, and free-text terms matched as
  `gather_evidence` matches.
- **`max_fires`**, **`expires_at`** — the population of turns consented to. Both required; an order
  with no ceiling is unrepresentable.
- **`enabled`**, **`fires_used`**, **`cursor`** — the kill switch, the count spent, and the
  `reaction_records.first_seen` watermark.

**The write surface is full, and that is the decision.** A template's `agent` step is read-only by
default and strips every side-effecting tool it did not declare; a standing order's turn is not
narrowed. It may record knowledge, launch an xTB or CREST job, start a BO campaign, open a durable
wait on a colleague. This is what distinguishes the option from 2, and it is the thing the ADR
exists to authorize.

**Four bounds make that defensible, and none is optional:**

1. **Identity is the owner's, and the entitlements are the ones they signed with.** The turn runs
   as `owner`, carrying the roles held at creation beside a `role_claim` HMAC
   (`core/role_claim.py`), bound to that actor and verified before any role is granted — the same
   mechanism every durable launch already uses, because a workflow payload is relayed data.

   **This is the weakest bound, and it is weak in a specific way: that claim has no expiry.** There
   is no live role source to consult. Roles reach this system only in a token (`api/auth.py`
   reads them from the `roles` claim); there is no directory lookup, no stored role set, and
   nothing a background worker can ask. An earlier draft of this ADR said authorization would
   "re-read the live role set at fire time" and that a revoked entitlement would stop an order.
   That is not implementable here and the sentence was false.

   So an order signed today keeps its signer's entitlements until it expires, even if those
   entitlements are revoked tomorrow. What substitutes for revocation is **time and count**:
   `standing_order_max_days` (90) and `standing_order_max_fires_ceiling` (50) are the real
   expression of "this consent does not outlive the person's standing", which is why they are
   mandatory and why the ceiling is not a year. Beside them: the owner cancels, an operator
   disables the row or clears the flag, and rotating `role_claim_secret` invalidates every
   outstanding claim at once — the one immediate, deployment-wide revocation that does exist.
2. **Spend is the owner's.** Every fire is metered as a chat turn is (`turn_costs`, the per-turn
   loop and billed-token caps) and charged to the owner's budget window, so an order competes with
   its owner's own conversations rather than running beside them for free.
3. **The plan gate is off, so creation is the approval.** The gate exists to put a person in front
   of a side-effecting tool, and there is no person at 02:00. The consent does not disappear; it
   moves to the order, which is why scope, count and expiry are mandatory and why creating one is
   itself a plan-gated, `STATE_CHANGING_TOOLS` act. A chemist approving `create_standing_order` is
   approving every turn it will ever fire.
4. **Nothing happens silently.** Each fire writes its instruction, what matched, what the turn did
   and what it spent into the owner's mailbox, under its own `session_events` kind — the discipline
   of `D-2026-08-27-a-digest-nobody-can-read-is-not-delivered`.

**It ships off.** `CHEMCLAW_STANDING_ORDERS_ENABLED` defaults to `false` and the Schedule is not
created without it (`D-2026-09-16-a-setting-that-ships-off-is-a-feature-nobody-has` is the standard
this has to meet before the default moves: both halves spent, and a reader for what it produces).

## Consequences

- A deployment that turns this on has a system that spends its chemists' compute and model budget
  while they sleep, and writes into the knowledge graph without anyone reading the claim first.
  That is the capability asked for; the bounds above are what keep it attributable, affordable and
  stoppable, not what make it safe to ignore.
- `kg/record.py` writes `created_by: agent` already, and knowledge is corrected rather than
  pre-approved, so an autonomous note is not a new kind of object in the record. An autonomous
  *launch* is.
- A fire is one turn, not a loop: an order that wants ten things done does ten fires across ten
  arrivals, each counted. There is no durable state between fires beyond the cursor.
- An amended ELN entry does not re-fire: the cursor is `first_seen`, which the upsert preserves.
- New: `infra/sql/142_standing_orders.sql`, `agent/standing_orders.py` (store and the three tools),
  `durable/standing_order.py` (the sweep and the fired turn), `api/routes/standing_orders.py` (list,
  disable, delete), a `standing-orders` Schedule, and `reaction_records(first_seen)` indexed.
- **No per-person revocation.** Clearing a chemist's entitlements does not stop their outstanding
  orders; only cancelling the rows, rotating `role_claim_secret` (deployment-wide) or waiting for
  expiry does. A real revocation path needs a role source this system does not have, and is a
  backlog row rather than a thing this ADR pretends to deliver.
- **Creating an order is an expensive action; cancelling one is not.**
  `create_standing_order` joins `CORE_EXPENSIVE_ACTIONS`, so it is gated on every deployment
  whether or not one is configured — it hands out standing authority for up to `max_fires`
  unsupervised turns, which is more than any single launcher spends. `cancel_standing_order` is
  deliberately left ungated: revoking authority must never wait on an approved plan or a role.
- **Every turn in the system pays for this surface.** The three tool schemas cost a measured 780
  tokens of the per-request prefix, which is more headroom than the ceiling had. `CEILINGS` rises
  by that 780, and with it `PREFIX_BOUND`, `agent_context_token_budget`,
  `agent_tool_result_clear_trigger` and `agent_context_prefix_basis`. The window did not move, so
  the margin under the smallest model this stack targets falls from 4,604 tokens to 3,824: that
  margin is what paid for the capability, on every turn, including the turns of deployments that
  leave standing orders off. Turning the surface off would want withholding the three tools, which
  this change does not do.
- Held by: `tests/test_standing_orders.py` (an order fires once per matching arrival, stops at its
  cap and its expiry, is refused when its owner lost the entitlement, and books spend to its owner),
  `tests/test_schedules.py` (the Schedule appears only with the flag and is in the prune namespace),
  `tests/test_authz.py` (the three tools are classified), and the plan-gate test over
  `create_standing_order`.

Revisit when: a fired turn is measured doing something its owner would not have approved, or the
mailbox shows a deployment ignoring what fires produce — either makes creation-time consent the
wrong unit, and sends this back to option 2.

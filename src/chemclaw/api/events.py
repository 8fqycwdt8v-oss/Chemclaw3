"""The turn event contract: one typed schema every surface shares.

A turn streams its plan, tool calls, tokens, launched jobs, approval prompts and answer. A
discriminated union on `type` lets every surface render the same events; the app serializes each as
one SSE frame via `model_dump_json()`.
"""

from typing import Annotated, Literal

from pydantic import BaseModel, Field, TypeAdapter

from chemclaw.agent.verifier import AnswerCheck
from chemclaw.core.turn_signals import RefusalReason
from chemclaw.exhibits.models import ExhibitKind


class QueuedEvent(BaseModel):
    """The turn was accepted but is waiting for a free admission permit (D-166).

    Admission control sheds rather than queues *indefinitely*, but it does wait — up to
    `service_turn_admission_timeout_seconds` — and that wait used to happen before the response
    existed, so a busy front door was indistinguishable from a dead one for its whole duration.
    This is the first event of a turn that had to wait, and only of such a turn: the common case
    takes its permit without blocking and never emits it.

    **It also reports the other wait a turn can have: its place in the session's line**
    (`D-2026-10-01-a-queued-message-waits-in-its-senders-request`). A message sent while another
    participant's turn runs no longer answers 409; it waits for that turn to end, and this event
    says so each time its place changes. The two waits are told apart by `ticket`:

    - `ticket` and `position` are `None` for the admission wait — the process is busy, the client
      has nothing to decide, and the next event says which way it went;
    - `ticket` is set for a place in the session's line, and `position` is how many messages are
      ahead of it (0 = next, waiting only for the running turn to end). `ticket` is what
      `DELETE /sessions/{id}/queue/{ticket}` takes to withdraw the message before it runs.
    """

    type: Literal["queued"] = "queued"
    ticket: int | None = None
    position: int | None = None


class TurnStartedEvent(BaseModel):
    """A message that waited in the session's line has taken the turn and is about to run.

    (`D-2026-10-17-a-hand-over-is-one-decision-and-the-line-names-its-turn`.) Sent once, as the
    turn's first frame, the moment the message's place became the running turn; it is for the
    message's own stream, and a participant already watching sees it too. From here the message is
    no longer in the line: `DELETE /sessions/{id}/queue/{ticket}` answers 404 and `POST
    /sessions/{id}/turn/stop` is what ends it. A withdrawal that removed the ticket first wins
    instead, and the stream ends on `queue_cancelled`; a stream carries one of the two, never both.
    A turn that never waited does not send it. `ticket` is the place the message held.
    """

    type: Literal["turn_started"] = "turn_started"
    ticket: int


class PlanEvent(BaseModel):
    """The agent's current plan/todo list (harness mode) — rendered as a checklist.

    **`plan_hash` is here because without it this event cannot be acted on.**
    `POST /sessions/{id}/plan/decision` requires the hash of the exact plan the human was shown —
    that binding is the whole of D-167's fix, so a plan which changed after being displayed cannot
    be approved by a decision aimed at the old one. A client watching the stream had the todo list
    and not the hash, so the only way to answer the plan it had just rendered was a second
    `GET /sessions/{id}/plan` round trip — which races the very change the binding exists to catch:
    between the render and the fetch the agent may have revised the plan, and the client would then
    post back a hash for a plan its user never saw.

    Produced by `plan_gate.plan_identity`, the same function the gate consults and the decision
    route records against. Not a second hashing rule: an approval valid under one spelling and
    unrecognised under the other would be a *durable* row that outlives the turn that wrote it.

    Always a non-empty string here, and that is a property of the emitter rather than of this model
    — `plan_identity` returns `None` for an empty plan (hashing "nothing" yields a constant every
    session in every deployment also proposes), and `graph_stream` does not emit an empty plan.

    **`scope` is here for the same reason, one decision later.** A plan approval authorizes the
    tools its steps declared and nothing else
    (`D-2026-09-12-an-approval-that-names-no-tool-authorizes-every-tool`), so the scope is the half
    of what a person is deciding about that the steps do not say — that ADR puts it in as many
    words: *"a surface that rendered the steps alone would be collecting a yes to something it had
    not displayed"*. It was added to `GET /sessions/{id}/plan` only, and D-167 had already put
    `plan_hash` on the stream precisely so that a client would not need that fetch — so the route
    carrying the scope is the one a card rendered from the stream never calls, and the chemist was
    shown the steps of a plan whose authorization they could not see. Not a gate bypass: the scope
    is part of the plan identity, so a widening rewrite changes `plan_hash` and the decision 409s.
    It is non-disclosure, which is the failure the ADR names.

    Both fields are the *same* read of the *same* steps as the fetch route's — `plan_identity` and
    `plan_scope.declared_scope` over `_plan_steps(update)`, the two functions
    `routes/plan._read_plan` calls — because a stream and a route disagreeing about what a plan
    authorizes is a surface that cannot be believed either way.
    """

    type: Literal["plan"] = "plan"
    todos: list[str]
    # Defaulted so older stored events parse. Empty means "predates the hash": fetch the plan, never
    # treat it as matching.
    plan_hash: str = ""
    # Defaulted likewise. `[]` is ambiguous between "declares nothing" and "predates this field"; an
    # event with a hash and no scope is the former.
    scope: list[str] = []


# Which agent raised an event, when it was not the one the chemist is talking to. Empty means the
# main agent, which keeps the field additive. The only other value is `"subagent"`: the graph
# namespace carries no name, so a surface must read this as "not the main agent", never as an
# identity. Only events a helper can raise carry it.
_AGENT_FIELD = Field(
    default="",
    description="The specialist that raised this event; empty for the main agent.",
)


class ToolCallEvent(BaseModel):
    """A single tool invocation in the turn's trace (name + a short argument preview).

    Emitted when the call is *issued* — as soon as its arguments are complete — not when it
    returns (D-159). The difference is the whole dead-air window: an inline calc job waits up to
    `inline_wait_seconds` and an MCP tool up to its `request_timeout`, and until this moved, none
    of that was visible. A working twenty-second calculation and a hung server looked identical.
    """

    type: Literal["tool_call"] = "tool_call"
    tool: str
    arguments: str = ""
    agent: str = _AGENT_FIELD


class TokenEvent(BaseModel):
    """One streamed chunk of assistant text: the answer, or a specialist's working prose.

    **The attribution is load-bearing here in a way it is not on the other events.** `api/runner`
    concatenates this stream into the turn's final answer and into the durable transcript, so an
    unattributed specialist chunk is not a mislabelled trace line — it is another agent's working
    notes spliced into the answer a chemist reads, interleaved with the supervisor's own text in
    whatever order the two happened to produce it. The runner therefore concatenates only the
    unattributed ones, and a surface rendering a timeline can still show the marked chunks as work
    from below the root.

    Dropping a specialist's tokens outright was the other candidate and is worse: it makes the
    delegation silent for the entire time it runs, which is the longest part of a delegated turn.
    """

    type: Literal["token"] = "token"
    text: str
    agent: str = _AGENT_FIELD


class JobStartedEvent(BaseModel):
    """An async (Temporal calc/BO) job was launched; the UI shows "job started (id …)"."""

    type: Literal["job_started"] = "job_started"
    job_id: str
    # What kind of durable job this is ("calc", "report", "campaign"), so a surface can label it
    # without parsing the id. Defaulted so the field is additive for any existing consumer.
    kind: str = "job"
    # The plan step the launch served (the todo's content), so a surface can badge it. Empty when
    # not launched from a plan step.
    plan_step: str = ""
    #: The conversation this frame belongs to, filled on the push-back streams (`GET
    #: /sessions/{id}/events`, `GET /events`) where one connection can carry several conversations;
    #: `""` on a turn's own stream, which is already one conversation's.
    session_id: str = ""


class ToolQueuedEvent(BaseModel):
    """A queued tool call is waiting for a compute slot (`queued`), or has just got one (`running`).

    Emitted while the turn waits on a tool the connector's manifest queues
    (`connectors/queued.py`): once when the call is still waiting after the first poll, again when
    the waiting count moves, and once when a worker picks it up. The card for the open `tool_call`
    of the same `tool` is what it annotates. `waiting` is the broker's approximate backlog on that
    connector's queue — how many calls are waiting, not a strict place in line — and `None` where
    the broker could not say.
    """

    type: Literal["tool_queued"] = "tool_queued"
    tool: str
    job_id: str
    state: Literal["queued", "running"]
    waiting: int | None = None


class JobCompletedEvent(BaseModel):
    """An async job finished and pushed its result back to the session (F3-T3, no polling)."""

    type: Literal["job_completed"] = "job_completed"
    job_id: str
    summary: dict[str, object] = {}
    #: The conversation this frame belongs to, filled on the push-back streams (`GET
    #: /sessions/{id}/events`, `GET /events`) where one connection can carry several conversations;
    #: `""` on a turn's own stream, which is already one conversation's.
    session_id: str = ""


class JobFailedEvent(BaseModel):
    """An async job failed after its turn ended, and the asker is told rather than left waiting.

    The counterpart `JobCompletedEvent` had no opposite, so a job that was announced as running and
    then failed produced exactly nothing on this channel — the promise stood indefinitely and the
    failure was reachable only by polling `get_durable_job_status` with an id the chemist would have
    had to keep. `reason` is the innermost message in Temporal's failure chain, because the outer
    ones say "Child Workflow execution failed" and the inner one says what actually went wrong.
    """

    type: Literal["job_failed"] = "job_failed"
    job_id: str
    reason: str = ""
    #: How the job ended, so a surface does not call the chemist's own cancel a failed calculation:
    #: `failed`, `cancelled` (it was stopped), or `unknown` (Temporal reports it over but nothing
    #: says how). Set from the launch registry on `GET /events`; the per-conversation push-back
    #: stream cannot tell the three apart and always sends `failed`.
    outcome: Literal["failed", "cancelled", "unknown"] = "failed"
    #: The conversation this frame belongs to, filled on the push-back streams (`GET
    #: /sessions/{id}/events`, `GET /events`) where one connection can carry several conversations;
    #: `""` on a turn's own stream, which is already one conversation's.
    session_id: str = ""


class QuestionEvent(BaseModel):
    """The agent needs the chemist to disambiguate before it can answer well (gap AGT-5).

    `_INSTRUCTIONS` tells the agent to "say plainly when the data is silent", but there was no
    contract for it to *ask*. An ambiguous question ("what did we get on the Suzuki?") therefore
    produced a best-guess sweep across every matching campaign — both worse and more expensive than
    asking which one. `options` are concrete choices when the agent can enumerate them, so a
    surface can render buttons instead of free text.
    """

    type: Literal["question"] = "question"
    question: str
    options: list[str] = []


class NoteRecordedEvent(BaseModel):
    """A note was written into the knowledge graph (gap RCH-4).

    A note write returns its reference into the *model's* context, so without this the chemist
    never learns their contribution landed. This carries the reference back to the surface that
    produced it.

    Recorded, not proposed: nothing reviews a note
    (`D-2026-09-14-the-reader-lands-first-and-the-name-follows`). The literal is an SSE
    discriminator `Chemclaw3_ui` switches on, so renaming it is a reader-first deploy.
    """

    type: Literal["note_recorded"] = "note_recorded"
    note_id: str
    reference: str


class ApprovalRequestEvent(BaseModel):
    """The turn ended holding a plan a human has not approved, so a surface can offer the decision.

    **Only the plan shape exists.** `approval_id` is always empty and the field is kept because it
    is what says so: the event once documented a second shape carrying the handle of a durable
    interaction hold (`POST /approvals/{id}/decision`, D-032), and that whole surface was deleted in
    `D-2026-08-27-a-hold-nothing-can-open-is-not-a-hold` because nothing in `src/` could ever open
    one. A plan approval is answered by `POST /sessions/{id}/plan/decision` and enforced by
    `agent.plan_gate`, not by a hold — the two were never the same mechanism, and collapsing them
    is what let a producerless feature look live for as long as it did.
    """

    type: Literal["approval_request"] = "approval_request"
    prompt: str
    #: Always `""`. See the class docstring: a non-empty value would name a hold that cannot exist.
    approval_id: str = ""


class AwaitingAnswerEvent(BaseModel):
    """A workflow has stopped and is waiting for an answer only a person can give.

    `request_external_input`, a BO campaign pausing at the bench for measured yields, and the
    connector-job path all open one of these; `GET /pending` lists them and
    `POST /pending/{id}/answer` releases whatever is waiting. What was missing was any way for the
    *asking* to reach a browser.

    **The row existed and nothing delivered it.** `AwaitAnswerWorkflow._push` has always written an
    `awaiting-answer` row into `session_events`, and `GET /sessions/{id}/events` claimed
    `("job_completed", "job_failed")` — so the notification was written, never claimed, and aged
    out under retention. The only trace a chemist got was the
    `record_job_started(handle.id, "awaiting")` beside it, which arrives as a `job_started` of a
    kind no surface recognises: an ask rendered as a durable job that ran for seven days and then
    silently expired.

    **Both pushes come through here, and `state` tells them apart.** The workflow notifies on
    open and on every reminder with `state="waiting"`, and once more with `state="expired"` when the
    deadline passes unanswered — "told, not silently abandoned", as that call site puts it. The two
    differ in exactly three fields — the open adds `kind`, `asked_of` and `due_at` — and share the
    rest, `subject` included. An
    expiry carries fewer fields than an open (no `kind`, no `asked_of`, no `due_at`), which is why
    every field but `request_id` has a default — `state`'s default is `waiting`, the value the open
    push carries: a model that required them would fail validation on exactly the outcome nobody is
    watching for.

    **It is a notification, not the record.** `GET /pending` is authoritative — it filters to what
    the caller may actually answer, and this stream is scoped to one session — so a client should
    read that rather than accumulate these. What this buys is *when*: the difference between a
    campaign that waits until somebody thinks to check an inbox and one that says so.
    """

    type: Literal["awaiting_answer"] = "awaiting_answer"
    request_id: str
    #: `waiting` on the open and on every reminder; `expired` when the deadline passed unanswered. A
    #: repeated state is collapsed per connection.
    state: str = "waiting"
    subject: str = ""
    #: The service's own vocabulary for what kind of answer is wanted (`measurement`, …). One of
    #: the three fields only the open push carries.
    kind: str = ""
    #: An object id, a UPN, or an entitlement. Advisory routing, never a control — `GET /pending`
    #: is what decides who may answer. Empty means "anyone entitled to".
    asked_of: str = ""
    #: ISO-8601, and empty on an expiry — the deadline it names has already passed.
    due_at: str = ""
    #: How many times the workflow has re-notified. `0` is the first ask.
    reminders: int = 0
    #: The conversation the question was asked in, so a surface that listens to every conversation
    #: at once (`GET /events`) can say which one needs the person. `""` where the push did not name
    #: one.
    session_id: str = ""


class StreamReadyEvent(BaseModel):
    """The user stream (`GET /events`) is open; `cursor` is where it is reading from.

    Sent once, first, with the SSE `id:` set to the same cursor, so a client that reconnects before
    any other frame arrived resumes from the position this connection started at rather than from
    "now" and losing what happened in between. Carries no news; a surface ignores it.
    """

    type: Literal["stream_ready"] = "stream_ready"
    cursor: str


class CapabilityDegradedEvent(BaseModel):
    """A capability did not come up, so this turn answers with fewer tools (REV-6).

    The turn is not failed by this and must not be: an unreachable connector costs its tools, not
    the conversation. But the chemist has no other way to tell. The model does not know a tool is
    missing — it reasons from the surface it was given — so an answer assembled without the ELN
    reads exactly like one assembled with it, and "the ELN says nothing about that batch" and "the
    ELN was unreachable" arrive as the same sentence. This event is the difference between them.

    Emitted before the first token, so a surface can mark the answer as partial while it streams
    rather than retroactively.

    **`connectors` is not only connectors, and a reader must not assume the name resolves in the
    registry.** The durable execution layer rides in the same list as `durable-jobs (Temporal)`
    when the broker is unreachable — it is not a bundle, it is every bundle's jobs at once, but
    what a surface does with the name is identical (say this capability is missing this turn), and
    a second event type carrying one more unreachable capability would be a contract change for no
    additional meaning. The name is prefixed so it cannot be mistaken for a bundle.
    """

    type: Literal["capability_degraded"] = "capability_degraded"
    connectors: list[str]


class AnswerEvent(BaseModel):
    """The turn's final assembled answer (the complete text, after the token stream).

    `review_required` is the routing signal a thin UI shows a review affordance on (and a future
    durable hold, D-032, keys off the same flag). **Two independent checks can raise it, each
    behind its own knob**, so it is not a function of `confidence` alone:

    - `verifier_enabled` (plan F10-B) — `confidence` carries the aggregate citation-faithfulness
      score in [0, 1] against what *this turn's tools returned*, `unsupported_claims` lists what
      the evidence did not support, and the flag is set when `confidence` falls below
      `verifier_confidence_threshold`.
    - `answer_shape_gate_enabled` — a deterministic scan for method-parameter shapes no tool in
      the turn produced. It sets the flag and appends what it matched to `unsupported_claims`,
      and leaves `confidence` at `None`: it found something or it did not, and that is not a
      score. So `review_required` can be `True` while `confidence is None`.

    A third condition sets the flag, and it is not a score: a verdict the LLM judge did not produce
    (`verified_by == "citation-gate"` while verification was on) means the check that earns
    confidence did not run, so the turn is routed to review with an explicit reason appended to
    `unsupported_claims` rather than a bare flag beside a high `confidence`.

    With every knob off — which is no longer the default, since `answer_shape_gate_enabled` ships
    on — the scored fields stay `None`/`False`/empty and
    `verified_by` stays `None`. **What says the checks did not run is `checks_run`, and nothing
    said it before**: those defaults are what a check *finds*, so an answer the shape gate scanned
    and cleared serialized identically to one nothing looked at (measured: the same bytes,
    character for character). `confidence`/`verified_by` are the verifier's own "did not run"; the
    shape gate had no field at all.
    """

    type: Literal["answer"] = "answer"
    text: str
    # Which honesty checks ran on this answer; `[]` means none. With the shipped defaults it
    # includes `answer-shape`. Additive and defaulted for the surfaces in `Chemclaw3_ui` and
    # `Chemclaw3_mock`; the vocabulary is imported from `agent.verifier`.
    checks_run: list[AnswerCheck] = []
    confidence: float | None = None
    unsupported_claims: list[str] = []
    review_required: bool = False
    # Which check produced `confidence`, if any; `None` means verification was off. A reviewer needs
    # to know whether a flagged answer was scored by the weaker citation gate.
    verified_by: Literal["judge", "citation-gate"] | None = None
    # Whether a review panel upheld an objection to this answer, as distinct from `review_required`.
    challenged: bool = False
    # This and `challenged` are always at their defaults since the challenge panel was removed. Kept
    # because removing a union member is a coordinated change with `Chemclaw3_ui` and
    # `Chemclaw3_mock`.
    review_hold_id: str | None = None


class ToolFailedEvent(BaseModel):
    """One tool call raised. The turn continues — this is a step that did not work, not a failure.

    Distinct from `ErrorEvent`, which ends the turn. A tool can fail and the answer still be good
    (the model routes around it), or the answer can go thin without the turn ever erroring — and
    in that second case this is the only event that says why (D-138).
    """

    type: Literal["tool_failed"] = "tool_failed"
    tool: str
    message: str
    agent: str = _AGENT_FIELD
    # Which kind of deliberate refusal this is, if any — a gate working, not a fault, so a consumer
    # must not report it as an outage. The vocabulary is `core.turn_signals`', the same table
    # `agent/audit.refusal_reason` uses. `None` is an ordinary failure. Additive, defaulted and
    # closed for the two consuming repositories.
    reason: RefusalReason | None = None
    # The provider's id for the failed call, matching its `exhibit_draft` frames, so a surface drops
    # exactly that draft. `""` when not attributed to one call.
    call_id: str = ""


class ResultValue(BaseModel):
    """One number a structured tool result returned, under the name the tool gave it.

    `numbers` beside this is a bare list, and it stays one: it feeds a grounding check that asks
    "did a tool in this turn return this figure?", where a label is irrelevant and a missed value
    is a false accusation. This feeds a *surface*, where the opposite is true — the entity rail
    could only ever say "predict_pka returned 4.76, 1.6", because pairing an unlabelled pair into
    "pKa 4.76 ± 1.6" would invent a relationship the tool never stated.

    So the label is the payload's own key path and the unit is the payload's own `unit`, or empty.
    Nothing here is prettified or inferred; `chemclaw.core.quantities.labelled_values` is where
    that rule is enforced and argued.

    Only for a result that parses as JSON. One that does not carries `numbers` and no `values`,
    which is the honest report: the figures are known, their names are not.
    """

    label: str
    value: float
    unit: str = ""


class ToolResultEvent(BaseModel):
    """What a tool call returned, as data rather than as the model's paraphrase (D-159).

    The stream carried invocations only, so a computed number reached the chemist exclusively
    through whatever the model chose to say about it — and a turn that died after a successful
    twenty-second calculation lost the value entirely, with nothing on the wire to recover it
    from. `TracePanel` in the UI even documents that constraint as an honesty rule: it says what
    was called and never implies it is showing what came back. This is what lets that change.

    Success only. A call that raised already has `ToolFailedEvent`, which carries the reason;
    emitting both for one outcome would make every consumer decide which to believe. The pair is
    exhaustive — a call ends in exactly one of them.

    `preview` is truncated the same way `ToolCallEvent.arguments` is: enough to see the value,
    never a whole evidence sweep streamed to a browser.

    `note_ids` is the machine-readable half, and it is **not** truncated — because it answers a
    different question. A grounding check asks "was this id in front of the model this turn?", and
    scoring that against the preview meant scoring 40 retrieved chunks against the first 200
    characters of them: a live run graded 19 of 36 answers as fabrication and nine of nine checked
    verdicts were false, every one an id or a number the tool really had returned
    (`docs/archive/live-grounded-2026-08-03.md`). Widening the preview would have fixed the check
    by breaking the budget it exists to keep, so the two now coexist: prose for a human, ids for a
    scorer. Bounded by the notes one call can return, which is far smaller than their text.

    `numbers` sits beside `note_ids` for that same stated reason, one step further on. Fixing the
    ids left the *figures* unfixed, and the re-run said so in the grader's own words: "the tool
    results shown are truncated previews that do not display the numerical limits", written about
    the six ICH PDEs `ich_impurity_limit` had returned in full. So the same split is applied to the
    same event — prose for a human, values for a scorer — and a consumer can now ask "did a tool in
    this turn return this figure?" of something other than the first 200 characters.

    Deduplicated, and capped by the producer at `_MAX_RESULT_NUMBERS`: a result is arbitrary text
    and the event goes to a browser, so the list must be bounded. Truncation degrades in the safe
    direction — a dropped value can only cost a figure its verification, never manufacture an
    accusation — and the producer logs what it dropped, because a silent truncation reads as
    completeness. Measured on real results the cap is far out of reach: 5 values for an ICH
    lookup, 27 for a charge table, 49 for a full electronic-properties calculation, 36 for an
    18-chunk evidence sweep.

    `result_ref` is the third thing the same split produces, and it is what closes it. `note_ids`
    and `numbers` let a scorer check *ids* and *figures* against the full result; they cannot give
    a surface the result's **shape**, so a `ScreenResult`'s severities and citations, a
    `ChargeTable`'s rows and a solvent ranking still reached the chemist as prose about them.
    This carries a reference to the stored full text — fetched from
    `GET /sessions/{id}/tool-results/{ref}` — instead of the payload, so the wire budget the preview
    exists to keep is untouched: a surface pulls the one result it decided to render, once, rather
    than every result being streamed to every consumer.

    `values` is `numbers` with the names the tool filed them under, for the surfaces that *display*
    a figure rather than check one. See `ResultValue`: the two coexist because a grounding check
    wants every value and no names, and a value strip wants names and refuses to guess them.

    `result_inline` is the small-result shortcut, and it exists because the split above is a rule
    about *large* results applied to every result. A 300-byte ICH limit or a two-field pKa costs a
    second round trip to be rendered as anything but prose, and that round trip buys nothing: the
    payload is smaller than the preview's own budget several times over. Under
    `stream_inline_result_bytes` the text rides along and a surface renders immediately; over it,
    the field is empty and the ref is how the result is reached, exactly as before. The cap is the
    control — this is not a way to stream a 40-chunk evidence sweep to a browser, and the default
    is set well below where that becomes possible.

    **Empty means "not stored", and it is one meaning with three causes** — the store is off
    (`stream_max_result_bytes` at 0), the result was over that cap, or the write failed. A consumer
    has exactly one thing to check, and none of the three ever costs the turn its answer: storing a
    trace blob is a rendering, and no rendering is worth failing a turn over
    (`chemclaw.api.tool_results`).

    **`result_cut` says the model was shown less than the tool returned**, and when it is set
    `result_ref` addresses the *full* text rather than the model's cut
    (`D-2026-09-27-a-cut-result-is-kept-for-the-chemist-not-the-model`). A result over the model's
    share of `agent_max_tool_result_chars` is cut head-and-tail before the model reads it; the full
    text is kept for the chemist, never offered back to the model. `preview`, `note_ids`, `numbers`
    and `values` stay on what the model read, because they are what a grounding check asks about.
    One case keeps `result_ref` on the cut: the full text was over `stream_max_result_bytes` (or
    its write failed), and then the fetched text is the model's own, carrying the cut's notice
    in-band — so it never reads as whole.
    """

    type: Literal["tool_result"] = "tool_result"
    tool: str
    preview: str = ""
    note_ids: list[str] = Field(default_factory=list)
    numbers: list[float] = Field(default_factory=list)
    values: list[ResultValue] = Field(default_factory=list)
    result_ref: str = ""
    result_inline: str = ""
    result_cut: bool = False
    agent: str = _AGENT_FIELD


# The closed taxonomy. Each member is a different thing for the user to do — retry, wait, fix the
# input, ask an operator — not a different origin. Beside the event because surfaces switch on it.
ErrorCode = Literal[
    "internal",
    "storage_unavailable",
    "llm_timeout",
    "turn_timeout",
    "budget_exhausted",
    # No admission permit within `service_turn_admission_timeout_seconds`: "busy, retry shortly"
    # (`retryable=True`), the opposite instruction to `budget_exhausted`.
    "at_capacity",
    "loop_cap_reached",
    # The turn reached its billed-token ceiling mid-flight; its partial answer still arrives. Unlike
    # `budget_exhausted`, which refuses before a turn starts.
    "spend_cap_reached",
    "bad_tool_arguments",
    # The conversation no longer fits the model's context window. Nothing is broken; the remedy is a
    # new session or a narrower question.
    "context_length",
    # The model gateway refused this deployment's credential (401/403) or answered 402 because its
    # account is out of credit. Only an operator can fix it (`CHEMCLAW_LLM_API_KEY`, or topping up
    # the account behind it). Never retryable.
    "llm_auth",
    # A queued message that never ran: withdrawn by its sender or the owner, its sender removed, or
    # the session deleted. Nothing failed or was spent; a surface must not render it as an error.
    "queue_cancelled",
    # One view of a turn fell a full buffer behind and was cut off; the turn and other views run on.
    # Retryable: reopen the view, or read the answer from the transcript.
    "stream_lagged",
    # The turn completed and wrote nothing. Nothing broke; a surface should suggest a narrower
    # question.
    "empty_answer",
]


class ErrorEvent(BaseModel):
    """The turn failed; the message is safe to show the user (no stack traces).

    Four of the codes say the turn was *cut off* rather than broken — `turn_timeout`,
    `budget_exhausted`, `loop_cap_reached` and `spend_cap_reached` — and they are one family: the
    turn ran into a guard, so whatever it had said is all it is going to say. The last two are the
    members that share their turn with an answer: a runaway guard — of iterations or of spend —
    stops a turn that has been streaming text all along, so it arrives after those tokens and
    *before* the `AnswerEvent` they add up to, the same "mark the answer partial while it is still
    arriving" ordering `CapabilityDegradedEvent` uses (see `chemclaw.api.runner`).
    `budget_exhausted` is not one of them despite naming a budget: it refuses a turn *before* it
    starts, so there is nothing to mark partial.

    `code` and `retryable` exist because the message alone made every failure the same failure. A
    surface could not tell a connector being down from an LLM timeout from a database outage from
    a bad tool argument — so it could offer no useful next step, and "try again" was as likely to
    be wrong as right. The set is deliberately small and closed: each member is a *different thing
    for the user to do*, not a different place the traceback came from.

    `correlation_id` is the other half. The generic message named the session, which is the id the
    user already has; the correlation id is the one the **audit trail** is keyed on
    (D-2026-07-31-the-audit-chain-is-versioned), so quoting it in a bug report is what lets an
    operator find the turn. It is not sensitive — a random per-turn hex string.
    """

    type: Literal["error"] = "error"
    message: str
    # `internal` is the default: an unclassified failure has no decided user-facing meaning.
    code: ErrorCode = "internal"
    # Whether asking again, unchanged, could plausibly succeed.
    retryable: bool = False
    correlation_id: str = ""
    #: Whose budget ran out, on `budget_exhausted` only: `session` is this conversation's own cap
    #: (a new conversation helps), `account` the person's rolling window (nothing in this account
    #: helps until it resets). `None` on every other code.
    scope: Literal["session", "account"] | None = None


class EvidenceSourceEvent(BaseModel):
    """One retrieval source reported what it contributed to a sweep (M10).

    `gather_evidence` asks every configured source at once and merges what comes back, and in the
    merged list a source that returned nothing is indistinguishable from a source nobody asked.
    That is not hypothetical: `D-2026-08-01-a-cap-that-starves-a-source` is a defect in which one
    leg contributed **zero** surviving chunks while the sweep looked healthy in aggregate, it went
    unnoticed until someone counted by hand, and both competing explanations for it turned out to
    be wrong. This is the per-branch arithmetic, emitted while the sweep runs.

    `chunks` is what the source *found*, before the cross-source cap — so a surface can tell "this
    source had nothing to say" from "this source was crowded out of the budget", which are
    different problems with different fixes.

    `failed` is the third of those, and it was missing: a branch whose retriever raises degrades to
    an empty list, so it reported `chunks=0` and became indistinguishable from a source that was
    simply asked and had nothing — the same collapse this event exists to undo, one level down.
    The distinction matters because the remedies do not overlap: a dark source is a question about
    the corpus, a broken one is a page for whoever owns the index. Additive and defaulted, because
    this shape is a contract two other repositories read (`Chemclaw3_ui`, `Chemclaw3_mock`); a
    surface that ignores it renders exactly what it rendered before.

    Emitted only where a consumer is draining the graph's custom stream — the front door is, the
    CLI and a Temporal activity are not. Those still run the same branches and record the same
    counter; they simply have no channel to say so. A surface must therefore treat the absence of
    these as "not reported", never as "no sources".
    """

    type: Literal["evidence_source"] = "evidence_source"
    source: str
    chunks: int
    failed: bool = False


class HandoffEvent(BaseModel):
    """The conversation moved from one peer agent to another, and why.

    **This event existed once, with nothing able to emit it, and that is the whole reason its
    shape is argued here rather than assumed.** `D-2026-08-26-an-attribution-nothing-can-write-is-
    not-an-attribution` deleted the machinery behind it; the member itself survived two more ADRs
    on the argument that dropping a union member is a coordinated change across `Chemclaw3_ui`,
    until `D-2026-09-07-an-event-nobody-emits-is-a-renderer-somebody-else-maintains` measured what
    keeping it had cost — a renderer, four state modules and a UI type, all maintained for an event
    that had never been sent. `tests/test_event_producers.py` is what stops the third occurrence,
    and it is satisfied here by `api/graph_stream.py` constructing this class in the same commit
    that declares it.

    **What a surface should do with it is show a boundary, not a speaker.** The chemist is talking
    to one system; the useful thing is that the answer after this point comes from an agent with a
    different surface and a different brief, which is why `reason` is on the event. That text is
    the handing model's own words, written to be read by the agent it hands to
    (`agent/handoff.py`), so it is the one account of the decision that exists — the alternative,
    inferring a reason from what the receiving agent then does, is a guess presented as a record.

    **The two agent fields are named `from_agent`/`to_agent`, and the obvious `from`/`to` pair is
    what they replaced after one measurement.** `from` is a Python keyword, so the field has to be
    spelled `from_` and carry an alias — and `sse_frame` dumps with `model_dump_json()`, which does
    **not** apply a serialization alias unless it is passed `by_alias=True`. Driven: the frame went
    out carrying `"from_"`, the name the alias existed to hide, so every surface would have parsed
    the underscore while this file claimed otherwise. Adding `by_alias=True` would fix this event
    by changing how *sixteen* others serialise, which is a contract change three repositories read.
    A field name that needs no alias is the smaller answer, and it cannot come apart.
    """

    type: Literal["handoff"] = "handoff"
    from_agent: str
    to_agent: str
    reason: str


class ExhibitEvent(BaseModel):
    """An artefact was created, revised or deleted — the header only; a surface fetches the body.

    Emitted by the turn after the `create_exhibit`/`revise_exhibit` call that wrote it (`tool_call`,
    then `tool_result`, then this), and on the push-back stream `GET /sessions/{id}/events` when a
    person creates or revises one over REST — best effort there, because a surface also refetches
    the list. `revision` is the revision that write produced; `op` says whether it was the first.
    Header only for `D-2026-08-09-a-preview-is-not-a-result`'s reason: an announcement on a stream
    is not where a document is read, and a table of two thousand rows does not belong in an SSE
    frame. "Artefact" is what a chemist reads; `exhibit` is the code name
    (`D-2026-10-02-an-artefact-is-part-of-the-answer-not-an-effect`).
    """

    type: Literal["exhibit"] = "exhibit"
    exhibit_id: str
    revision: int
    kind: ExhibitKind
    title: str
    # `deleted` only on the push-back stream, for a person's delete: `revision` is the head that was
    # removed, `author` who removed it; a surface drops the artefact.
    op: Literal["created", "revised", "deleted"]
    author_kind: Literal["agent", "human"]
    author: str
    # The tool-call id of the `create_exhibit`/`revise_exhibit` call that wrote this revision, so a
    # surface settles its draft. `""` for a person's write, a report's artefact and every `/events`
    # push.
    call_id: str = ""
    #: The conversation this frame belongs to, filled on the push-back streams (`GET
    #: /sessions/{id}/events`, `GET /events`) where one connection can carry several conversations;
    #: `""` on a turn's own stream, which is already one conversation's.
    session_id: str = ""


class ExhibitDraftEvent(BaseModel):
    """A `document` artefact while the model is still writing it — a preview, never the artefact.

    Read off the arguments of a `create_exhibit`/`revise_exhibit` call the model is still
    generating (`api/exhibit_drafts.py`), so a chemist watches a long report appear rather than a
    spinner for the minute it takes to write. `markdown` is the **whole** text so far, not a delta,
    so a dropped frame costs nothing; frames are at least `exhibit_draft_min_interval_ms` apart,
    sent only when the text grew, and stop past `exhibit_max_spec_bytes`. `done` marks the frame
    sent when the model finished the call's arguments, if the text grew after the last throttled
    frame — still not the artefact: the tool may refuse it. The authoritative state is the
    `exhibit` event that follows the call's result; a surface replaces the draft with it (by
    `call_id` → that turn's next `exhibit`, or by `exhibit_id` for a revision) and discards a draft
    no `exhibit` followed when the turn ends.

    Turn stream only: never persisted, never on `GET /sessions/{id}/events`. `kind` is `""` while
    the spec has a `markdown` and no `kind` yet; `exhibit_id` is `""` on a create; `title` is the
    create's title and `""` on a revision, which takes none. A revision by `edits` streams nothing.
    """

    type: Literal["exhibit_draft"] = "exhibit_draft"
    call_id: str
    op: Literal["create", "revise"]
    exhibit_id: str = ""
    kind: Literal["document", ""] = ""
    title: str = ""
    markdown: str
    done: bool = False


# The closed set of events a turn can emit. New surfaces switch on `type`; adding an event is a new
# class here plus one branch in the runner and the UI — never a bespoke per-surface stream.
Event = (
    QueuedEvent
    | TurnStartedEvent
    | PlanEvent
    | ToolCallEvent
    | TokenEvent
    | JobStartedEvent
    | ToolQueuedEvent
    | JobCompletedEvent
    | JobFailedEvent
    | AwaitingAnswerEvent
    | StreamReadyEvent
    | CapabilityDegradedEvent
    | NoteRecordedEvent
    | ApprovalRequestEvent
    | QuestionEvent
    | AnswerEvent
    | ToolFailedEvent
    | ToolResultEvent
    | EvidenceSourceEvent
    | HandoffEvent
    | ExhibitEvent
    | ExhibitDraftEvent
    | ErrorEvent
)


def sse_frame(event: Event, *, event_id: str | None = None) -> dict[str, str]:
    """One turn event as the `dict` sse-starlette writes as a single SSE frame.

    `event:` from the discriminant, `data:` from `model_dump_json()` — the frame shape every surface
    parses, defined once for every route that streams. `event_id` becomes the frame's SSE `id:`, the
    cursor a resumable stream (`GET /events`) is re-opened from; absent, the frame has none.
    """
    frame = {"event": event.type, "data": event.model_dump_json()}
    if event_id is not None:
        frame["id"] = event_id
    return frame


#: The union with its discriminator declared, for validating a frame and for the published schema.
#: `Event` stays a plain union so annotations and `typing.get_args` keep working; serialisation is
#: `model_dump_json()` on the member and is untouched by this.
TURN_EVENT_ADAPTER: TypeAdapter[Event] = TypeAdapter(Annotated[Event, Field(discriminator="type")])

#: The name the union is published under in the OpenAPI document's `components.schemas`.
TURN_EVENT_SCHEMA = "TurnEvent"
TURN_EVENT_REF = f"#/components/schemas/{TURN_EVENT_SCHEMA}"


def event_schemas() -> dict[str, object]:
    """Every OpenAPI component this union needs, keyed by component name.

    The SSE body is `text/event-stream`, which FastAPI cannot describe, so the union is merged into
    the published document for the UI's generated types. The union component is a `oneOf` with a
    `discriminator` on `type`; each frame's SSE `event:` name equals that `type`.

    Returns:
        The union's own component plus every member component it references.
    """
    schema = TURN_EVENT_ADAPTER.json_schema(ref_template="#/components/schemas/{model}")
    components: dict[str, object] = dict(schema.pop("$defs", {}))
    components[TURN_EVENT_SCHEMA] = schema
    return components

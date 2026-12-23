# `infra/sql/` — the schema

**Responsibility:** every table this system has, in ordered `.sql` files applied by
`chemclaw.core.migrate` against a `schema_migrations` ledger with per-file checksums (D-034). The
schema is **forward-only and additive** — no migration may drop, rename, truncate or delete
(D-2026-08-04-the-schema-only-goes-forward, enforced per file by
`tests/test_migrations_are_additive.py`). New SQL is a new numbered file; an applied file is never
edited, because the ledger flags the changed checksum as drift (`MigrationError`).

**Adding one.** Write `NNN_<what>.sql` with the next free number (`ls infra/sql | tail`), apply it
with `make db-migrate`, and add or extend its table's row below in the same commit —
`tests/test_schema_inventory.py` fails otherwise. `make db-migrate` runs `python -m
chemclaw.core.migrate` (every not-yet-applied file, in filename order, in one transaction, under an
advisory lock, as `CHEMCLAW_POSTGRES_MIGRATION_DSN` or else the runtime DSN) and then `python -m
chemclaw.agent.message_migration`, the stored-message conversion that lives in layer 1. Then
`make db-grants`.

That check asks **three** questions, because destroying data, ending the rollback and being
replayable are different things with different answers
(D-2026-08-08-a-rollback-that-is-not-a-schema-step,
D-2026-09-09-a-pattern-that-enumerates-covers-what-it-enumerated). Destroying data is refused
outright. Leaving the *previous image* unable to write — `SET NOT NULL` on an existing column, a
dropped or replaced key, an `ALTER COLUMN … TYPE` — is refused unless the migration is listed in
`_REVIEWED_ROLLBACK_BREAKS` with the statements read and an ADR saying what an operator does instead
of "deploy the previous image". Two registers sit beside it for what a pattern cannot reach: a
column whose *meaning* the previous image must honour (`_REVIEWED_SEMANTIC_BREAKS`, judged rather
than matched — the guard reads statements, and a lease and a comment are the same eleven tokens),
and an `ADD CONSTRAINT` that neither a `DROP CONSTRAINT IF EXISTS` precedes nor a `pg_constraint`
probe guards (the form `108` uses, which a replay leaves validated), since it aborts a *replay*
rather than a rollback (`_REVIEWED_REPLAY_BREAKS`).

**All three are listed at the foot of this file**, and `tests/test_schema_inventory.py` checks those
lists against the registers in both directions. No count is given with them, because a count is what
went stale.

`grants/` is not part of that set and is invisible to the runner's non-recursive glob by
construction. See the note at the bottom.

## The tables

One row per table. **Written by** names the module that owns its writes — the store, not every
caller. **Disposal** is what bounds its growth, and a blank there means nothing does. The register
of record is `durable/retention.py`'s `_NOT_PRUNED`, which names **every** table in this schema and
what bounds it — including, in its own words, the ones where nothing does and no decision is on
file.

`tests/test_schema_inventory.py` checks this table against the SQL on disk, because an inventory
nobody verifies is read, believed, and wrong. It checks the **set** of tables in both directions,
and the **Migration** column against the statements that name each table. **Written by** and **Disposal** stay unchecked on purpose — they are
judgements, and a test for them would be a second copy of the answer.

A cell lists **every** migration that touches the table, oldest first, so a row answers "when did
this last change shape". Two files may share a number — `037` is both `037_bo_suggestion_provenance.sql`
and `037_document_index.sql`, and `043` both `043_session_listing.sql` and
`043_session_message_shape.sql` — and the cell says the number once; the ledger tracks whole filenames, so
the pair applies in filename order and neither shadows the other.

| Table | Migration | Written by | Disposal |
| --- | --- | --- | --- |
| `schema_migrations` | 000 | `core/migrate.py` | never — the ledger is the record of its own work, and the runtime role cannot write it at all |
| `calculation_results` | 001 (+019 `compute_seconds`, 024 indexes, 048 `structure_id`, 090 `epoch`, 131 `tenant_id` and its policy) | `science/calc/postgres_store.py` | **refused**: evicting a cached result silently converts a hit into a recomputation, potentially an hours-long CREST search (D-011). Bounded by cost policy, not by a clock |
| `calculation_claims` | 125 (+131 `tenant_id` and its policy) | `science/calc/flight.py` | a claim per key being computed, deleted when the holder persists the result, fails to a waiter or is cancelled. **Not swept on a clock**: a live row is a computation somebody is waiting on. A crashed holder's row lapses (database clock) and the next claim on its key replaces it in place; a `failed` row is replaced the same way. The residue is at most one row, key and a capped error text, per distinct key whose last attempt died and was never asked for again (D-011 extended: a result being computed elsewhere is awaited, not recomputed) |
| `molecule_fingerprints` | 002 (+004, 046 index, 084 scan-order index, 094 `definition` in the key, 131 `tenant_id` and its policy) | `science/fingerprints/store.py` | — |
| `reaction_fingerprints` | 003 (+004, 046 index, 063 `source` + `(source, id)` key, 094 `definition` in the key, 131 `tenant_id` and its policy) | `science/fingerprints/store.py` | — |
| `reaction_labels` | 051, 086, 091 (+131 `tenant_id` and its policy, 135 `withheld`) | `science/labels/store.py` | derived and rebuildable: drop it and re-run the corpus drain plus the label backfill. **135 adds `withheld`**: a row the app role cannot delete — its ELN entry withdrawn, or amended to name a species without its structure — stays and answers no facet; the ingest keeps the flag in step with the entry, and a pre-135 image does not (`docs/guides/runbook.md`, *What is still broken after a successful rollback*) |
| `reaction_species` | 051 (+131 `tenant_id` and its policy) | `science/labels/store.py` | derived and rebuildable; a species the source amended away is deleted with its reaction's record phase |
| `corpus_molecules` | 054 (+131 `tenant_id` and its policy) | `ingest/labels/corpus.py` | derived and rebuildable: refilled by re-draining the corpus |
| `corpus_reactions` | 071 (+094 key, 131 `tenant_id` and its policy) | `ingest/labels/corpus.py` | derived and rebuildable: refilled by re-draining the corpus |
| `corpus_cursors` | 072 (+131 `tenant_id` and its policy) | `ingest/labels/cursor.py` | — (one row per append-only corpus source; deleting a row is the supported way to force a full re-walk) |
| `audit_events` | 006 (+010, 011, 026, 044, 045, 059, 131 `tenant_id` and its policy) | `agent/audit_store.py` | **refused**: the trail is the record of who ran what, and disposing of it is a policy decision for whoever owns that record rather than an age cutoff in a cleanup job. `prev_hash`/`row_hash`/`chain_version` are retired columns, unwritten, at their defaults |
| `sync_cursors` | 007 (+131 `tenant_id` and its policy) | `ingest/eln/cursor.py` | — (one row per ingest source; bounded by the source count) |
| `session_messages` | 008 (+022, 026, 043, 046 `message_shape` check, 067 `message_original`, 098 the ambient's partial index, 109 `actor`/`agent`, 118 `turn_status`, 126 `dry_run`/`resumed_at`, 127 `question_id`, 131 `tenant_id` and its policy) | `agent/session_store.py` | `durable/retention.py`, per session through the pairing closure (D-145). The in-line compaction on write this row used to name went with the engine that needed it. `message_original` needs no disposal of its own: it dies with its row, and its population cannot grow — nothing has written a `maf`-shaped row since M6, so the set that can ever carry one was fixed then (D-2026-08-27-a-conversion-that-cannot-be-rolled-back-is-not-a-pre-upgrade-step). An operator who has trusted the conversion may `SET message_original = NULL` to reclaim it, which is the deliberate act of giving up the rollback. **098 adds an index rather than a column**: the `stated`-quote ambient reads this table once per turn on the answer path, and on a busy database it planned `Index Scan Backward using session_messages_pkey` and discarded **120,020** rows to return 20 — O(table) per turn — because Postgres has no statistics for the expression `message->>'type'`. The partial index makes the quotable rows directly addressable: 0 discarded, 14.8 ms to 0.036 ms, and no measurable write cost (162 -> 161 us/row) because it covers only a minority of the table (D-2026-09-14-two-of-three-bets-are-no-ops-and-the-index-is-free). **109 adds who wrote each row** — `actor`, the person it was written for, and `agent`, the agent that wrote it (`NULL` when the chemist did) — in the two names `audit_events` spells the same pair in, backfilled from `session_owners` and the row's own speaker label and never invented (D-2026-09-27-an-author-is-a-person-and-an-agent). Both die with the row; an erasure reaches a row by its `actor` as well as through its session. **118 adds `turn_status`** on the question a turn opens, which is now written *ahead* of the turn (`running`) and settled when it ends (`done`/`failed`/`stopped`), or marked `interrupted` by whichever process next touches the session once the turn's `session_turns` lease lapsed with no live owner — so a turn whose process died mid-turn shows in the transcript the question its checkpoint already holds, rather than vanishing from it (D-2026-10-03-a-turn-is-written-ahead-and-an-interrupted-one-says-so). Its partial index holds only the questions in flight; **its build blocks the table's writes** — see *Migrations that lock a hot table* below. **126 adds `dry_run` and `resumed_at`, 127 `question_id`** on the same question rows (nullable, no default, nothing else reads them): a turn whose pod died between two steps is resumed from its checkpoint by its sender's next attach, as the dry run it was (`dry_run`), finding its question in the thread by the id the server minted (`question_id`) and at most once (`resumed_at`, which is also the instant that moves the question's covering claim — D-2026-10-09-a-turn-whose-pod-died-resumes-until-it-has-acted). Both die with the row |
| `session_events` | 009 (+014, 028, 131 `tenant_id` and its policy, 140 the completion-by-job index) | `agent/session_events.py` | `durable/retention.py`, **consumed rows only** — an undelivered push-back must outlive the window that would have destroyed it — except an artefact push (`kind = 'exhibit'`), a notification whose source of truth is the artefact list, pruned after `exhibit_push_retention_hours` whether consumed or not |
| `note_index` | 012 (+035, 039, 099, 128 `kg_tenant_id`/`kg_note_id`, 131 `tenant_id` and its policy) | `retrieval/vector_index.py` | derived and rebuildable (`make reindex`, which now also heals a model change); rows for notes deleted from the corpus **are** pruned, bounded by the corpus revision the row was built from (099) so a pod with an older checkout cannot retire what it has not fetched. **128 adds `kg_tenant_id` and `kg_note_id`**, an indexed nullable `MATCH FULL` key to `kg_notes` that nothing writes yet: the expand step of moving the index from a per-pod checkout to the notes' own rows, so the corpus fingerprint and revision columns can stop being read in a later release without a rewrite (D-2026-10-14-the-notes-live-in-postgres-and-git-leaves-the-knowledge-path). **The vector is in `embedding` (1536) or, for any other `embedding_dim`, in a sibling `embedding_<N>` with its own HNSW index**: `130_embedding_width_columns.sql` defines `ensure_embedding_width`, which `core/migrate.py` calls on every run with the configured width (a no-op when the column exists), and `make reembed` moves rows into the new column (`make reembed RECLAIM=1` empties the old one, the point of no return for rolling back; both hold ACCESS EXCLUSIVE on the two tables for the index build when a column is created, see *Migrations that lock a hot table*) (D-2026-10-15-an-embedding-width-is-a-column-not-a-rewrite) |
| `kg_notes` | 128 (+129 `search_text` and its trigram index, 131 `tenant_id` and its policy) | `kg/postgres_store.py` (`put`); nothing selects it as the store yet, the repository stays the system of record until the flip | **refused**: knowledge is corrected by `supersede` and a closed `valid_to`, never aged out, and a deleted note would leave every link that cites it dangling. One row per note id, so the bound is the corpus. Every key leads with `tenant_id` (default `'default'`, no policy yet). The frontmatter is JSONB; `content_sha` is the digest of the canonical redacted render, not the file fingerprint `note_index` holds |
| `kg_note_revisions` | 128 (+131 `tenant_id` and its policy) | `kg/postgres_store.py` | **refused, and INSERT-only by grant**: the history that replaces the repository log as the audit trail, one row per revision of a note, bounded by how often notes are edited |
| `kg_edges` | 128 (+131 `tenant_id` and its policy) | `kg/postgres_store.py` | derived from the note that asserts them and re-derived when it is revised; cascades from `kg_notes` |
| `session_owners` | 013 (+021, 043, 046 index, 092 sort key, 131 `tenant_id` and its policy) | `agent/session_store.py` | `durable/retention.py`, **last** and only once nothing is left to reopen: past the conversation window, no session-scoped row anywhere, no live turn lease (`D-2026-08-27-a-session-nobody-can-reopen-is-disposable`). The row is what makes a session reopenable *and* what every session-scoped sweep starts from, so it is disposed of behind everything it keys, never in front of it |
| `user_preferences` | 015 (+131 `tenant_id` and its policy) | `agent/preferences.py` | — |
| `predictions` | 016 (+131 `tenant_id` and its policy) | `science/calc/calibration.py` | — |
| `subscriptions` | 017 (+029, 131 `tenant_id` and its policy) | `agent/subscriptions.py` | deleted on unsubscribe |
| `session_turns` | 018 (+121 `actor`, +122 `admitted`) | `agent/session_store.py` | released at turn end, and a lease keyed by `session_id` is overwritten in place rather than duplicated, so it does not accumulate. The lease a crashed worker never released is swept with its session's `session_owners` row, in the same transaction; a **live** lease is never touched. **121 records the turn's sender** (`actor`), so a replica that does not hold the turn applies the stop route's sender-or-owner rule before asking the holder to stop it (D-2026-10-04-a-running-turn-is-reached-through-postgres-from-any-replica). **122 adds `admitted`**, set by the admission statement under an advisory lock when the turn takes one of the deployment's concurrent-turn slots (`service_fleet_max_concurrent_turns`, `service_max_concurrent_turns_per_actor`); the slot is the lease, so it is freed by the release or by the lease lapsing (D-2026-10-08-limits-and-bookkeeping-live-in-postgres) |
| `session_members` | 110 (+131 `tenant_id` and its policy) | `agent/session_members.py` | cascades from its session's `session_owners` row, so it goes with the session (delete, retention, the owner's erasure); a member's own rows are erased with them. Who the owner let into a conversation — reach, never authority (D-2026-09-27-in-a-shared-session-the-sender-governs) |
| `session_turn_queue` | 113 (+131 `tenant_id` and its policy) | `agent/session_queue.py` | a lease per waiting message, deleted when it runs, is withdrawn or its sender is erased; a lapsed one is swept by the next enqueue on its session, and the whole line cascades from its session's `session_owners` row. Order only — no message text and no roles (D-2026-10-01-a-queued-message-waits-in-its-senders-request) |
| `job_launches` | 137 (tenant_id and its policy applied by `chemclaw_scope_table` in the same file; +139 `run_id`, 141 the running and actor/ended read indexes) | `agent/job_launches.py` | cascades from its session's `session_owners` row; one row per (job, requesting conversation), closed in place when the run ends (`durable/job_record.record_job`, the session push-back writer, a workflow's own failure and cancel paths, the operator's cancel, or a reconcile against Temporal on the activity reads), so it is bounded by the conversations kept. What is running, for `GET /activity` and `GET /events` — never the record of what ran, which stays `job_records` |
| `projects` | 138 (tenant_id and its policy applied by `chemclaw_scope_table` in the same file) | `agent/projects.py` | deleted by its owner (`DELETE /projects/{id}`, which unplaces its conversations and deletes none) or erased with them; bounded per person by the project cap (`PROJECTS_MAX_PER_USER` in `agent/projects.py`) |
| `standing_orders` | 142 (tenant_id and its policy applied by `chemclaw_scope_table` in the same file) | `agent/standing_orders.py` | deleted by its owner (`DELETE /standing-orders/{id}`, `cancel_standing_order`) or erased with them; an order that reaches `max_fires`, passes `expires_at` or whose owner lost the entitlement it needs is disabled in place with `disabled_reason`, never deleted, so "why did this stop" is answered by the row. Per person, not per session: an order outlives the conversation that signed it |
| `session_placement` | 138 (tenant_id and its policy applied by `chemclaw_scope_table` in the same file) | `agent/projects.py` | cascades from its session's `session_owners` row and from its project, so it goes with either; a person's own filing of a conversation, never shared with the conversation's other members |
| `session_turn_remotes` | 121 (+134 `request_tenant`) | `agent/turn_remotes.py` | a lease per request another replica addresses to a running turn (follow it, stop it), withdrawn by its asker when the view or the stop ends; a lapsed one — its asker died — is swept by the holder's next poll, and the whole set cascades from its session's `session_owners` row. `actor` is the asker, erased by actor (D-2026-10-04-a-running-turn-is-reached-through-postgres-from-any-replica) |
| `session_turn_frames` | 121 (+134 `tenant_id` and its policy) | `agent/turn_remotes.py` | a followed turn's frames in transit between two replicas, deleted by the asker as it reads them and by cascade from `session_turn_remotes` when its request goes; bounded by one poll's worth of a view's output |
| `session_exhibits` | 115 (+116 the `geometry` kind, +117 `html`, 131 `tenant_id` and its policy) | `exhibits/store.py` | `durable/retention.py` on `retention_session_exhibits_days`, dated by the last revision; deleted with its session (`delete_session`) and by an owner's erasure, as `session_messages` is. The header of an artefact — its head revision, title and who wrote the head — so a listing is one query (D-2026-10-02-an-artefact-is-part-of-the-answer-not-an-effect). **No foreign key to `session_owners`**, so all three disposals are code's: a pre-115 image rolled back to deletes, erases and forgets sessions without their artefacts, silently — the runbook's *Roll back a release* row gives the clean-up |
| `session_attachments` | 120 (+131 `tenant_id` and its policy, +136 `image`) | `agent/attachments.py` | `durable/retention.py` on the conversation's window (`retention_session_messages_days`), dated by `created_at`; deleted with its session (`delete_session`) and by an erasure — by session for a leaver's own sessions and by `uploaded_by` in anybody else's, as `session_messages` is by `actor`. The parsed text of a file uploaded to a conversation, readable from every front-door replica (D-2026-10-04-an-upload-is-session-state-not-pod-state); before 120 it lived in the memory of the pod that took the upload. A PNG or JPEG upload keeps its bytes in `image` (at most `attachment_max_image_bytes`) for the structure reader, with a one-line description in `body`, and the bound clears both (D-2026-11-01-an-image-upload-keeps-its-bytes-for-the-structure-reader). Bounded per session by `attachment_max_per_session` and `attachment_store_max_bytes`: past either, the oldest row's `body` is cleared and `evicted_at` stamped, and the row stays so a later turn can say the file was dropped rather than never sent. A dropped row is a name and a size, and those accumulate one per upload until the conversation's window takes them. **No foreign key to `session_owners`**, for `session_exhibits`' reason — the runbook's *Roll back a release* row gives the clean-up a pre-120 image leaves |
| `session_exhibit_revisions` | 115 (+119 `chemist_figures`, 131 `tenant_id` and its policy) | `exhibits/store.py` | cascades from `session_exhibits`; **INSERT-only by grant** — a revision is what a chemist's edit to an agent's draft *is*, so a credential that could UPDATE one could rewrite the correction it exists to record. **119 records the figures a person's revision introduced**, written with the row, so an agent revision's grounding check reads a set rather than re-parsing every person's revision; a person's NULL row (written before 119, or by a rolled-back image) is derived from its spec and its parent's, and a fork's revision 1 records the union of its source's |
| `artifact_blobs` | 019 (+131 `tenant_id` and its policy) | `science/calc/postgres_artifacts.py` | `durable/artifact_eviction.py`, by idle window and size budget (both off by default) |
| `calculation_artifacts` | 019 (+131 `tenant_id` and its policy) | `science/calc/postgres_artifacts.py` | cascades from `artifact_blobs` |
| `plan_approvals` | 020 (+034, 095, 131 `tenant_id` and its policy) | `agent/plan_approval_store.py` | refused: kept through erasure (consumed rows are marked, not removed) |
| `plan_authors` | 110 (+131 `tenant_id` and its policy) | `agent/plan_approval_store.py` | cascades from its session's `session_owners` row as `session_members` does; erased by author. Whose turn last wrote each plan, the one person who may decide on it (D-2026-09-27-in-a-shared-session-the-sender-governs) |
| `behaviour_proposals` | 104 (+131 `tenant_id` and its policy) | `agent/behaviour_proposals.py` | refused: kept through erasure, for `plan_approvals`' reason one layer up — who decided what the agent was allowed to become. Retains the proposed document as well as the verdict, because a rejection is only evidence if the text it rejected is still there |
| `job_records` | 023 (+033, 049, 055, 057, 061, 085 search trigrams, 131 `tenant_id` and its policy) | `durable/job_record_store.py` | **refused**: the table exists because a durable run's result used to expire with Temporal's history and take a campaign's evaluation record with it (D-157) |
| `pending_requests` | 076, 079, 101 `premise_note_ids` (+131 `tenant_id` and its policy, 141 the waiting-by-session index) | `durable/pending_store.py` | **refused**: the attribution for an answer that released a durable workflow, retained for the reason `plan_approvals` is — a settled row names who asked somebody to run, review or deliver something and who answered. Bounded by how often a *person* is asked something, which is human-paced and orders below the session tables; this is not `session_events`, where one turn writes many rows |
| `pending_request_answers` | 096 (+131 `tenant_id` and its policy) | `durable/pending_store.py` | **refused**: `pending_requests`' own attribution, archived when the question is asked again so the reopen cannot blank it — the same record one hop later, so the same refusal and the same erasure columns. INSERT only: an answer moved aside must not be editable. Bounded by how often a person is asked the *same* question twice, which is human-paced twice over |
| `commitments` | 074 (+131 `tenant_id` and its policy) | `ingest/commitments/store.py` | **refused**: a mirror that converges rather than accumulating (upserted on `(source, external_id)`), bounded by the size of the portfolio it reflects. A clock cutoff would delete the delivered rows that make "what did we ship last quarter" answerable; staleness is reported by `observed_at`, not pruned |
| `effects` | 075, 078 (+131 `tenant_id` and its policy) | `durable/effect_ledger.py` | **refused**: what this system changed in a system it does *not* own, and who approved it when the change could not be undone. The change is still standing on the far side and outlives any window this could be pruned on. Bounded by how often this system acts outside itself — which no job in this repository does at all |
| `observations` | 025 (+062 index, 131 `tenant_id` and its policy) | `memory/observations.py` | stale rows retired by status, not deleted |
| `note_proposals` | 027 (+036, +058, 131 `tenant_id` and its policy) | — (retired with the PR-gate, `D-2026-09-05-the-gate-follows-behaviour-not-knowledge`; nothing writes it) | refused: kept through erasure, as the record of what was proposed and who decided it |
| `measurements` | 030 (+093 key, 131 `tenant_id` and its policy) | `science/calc/calibration.py` | — |
| `bo_campaigns` | 031 (+131 `tenant_id` and its policy) | `science/bo/campaign_record_store.py` | refused: kept through erasure |
| `bo_suggestions` | 031 (+037, 131 `tenant_id` and its policy) | `science/bo/campaign_record_store.py` | cascades from `bo_campaigns` |
| `audit_anchors` | 032 | — (retired with the audit hash chain; nothing writes it) | never — the table is empty and kept only because the schema is forward-only |
| `turn_costs` | 033 (+060 `outcome`/`error_code`/`model`/counts/`ttft_seconds`, +069 `compacted`/`context_unreducible`, +082 the knowledge dimensions, +083 those four made nullable, +087 `estimated_tokens`, +088 `turn_id` as the primary key, +105 `skills_loaded`, 131 `tenant_id` and its policy) | `spend/ledger.py` | refused: kept through erasure **082 adds what a turn looked at, cited and wrote back** — `retrieval_calls`, `capture_calls`, `answer_confidence`, `review_required`, `notes_cited`. This row could say what a turn spent and how it ended and not whether it consulted the record at all, which two reviews of the knowledge loop each had to answer with a bespoke script; none of it is recoverable afterwards, because the event stream ends with the turn and `session_messages` holds prose rather than which tool ran. **All five are nullable and must stay so**, which took 083 to finish: 082 got it right for `answer_confidence` — the verifier can be off and the answer-shape gate sets `review_required` with no score, so a 0 would read as "graded, and graded terrible" for a turn that was never graded — and wrong for the other four, whose `NOT NULL DEFAULT` backfilled every row already in the table with "answered without consulting the record", the most interesting value they can take. A separate migration rather than an edit, because `core/migrate.py` keys on a checksum of the statements. **087 adds `estimated_tokens`, and it is a separate column on purpose**: `stream_options.include_usage` reports a request's usage on the terminal chunk only, so a turn the client abandons mid-message is billed by the gateway and reported by nobody — measured, a turn killed after 12 token frames wrote 0/0 while the gateway logged a real request. The budget meters the measured tokens *plus* the estimate, because a cost guard has to bind on the whole bill; the ledger keeps them apart so an inferred number can never pass for a provider's, and so a reader can ask what fraction of this table is inference. **088 moves the primary key off `correlation_id`**, because the front door *adopts* that id off the request when the caller sends a well-formed `X-Chemclaw-Correlation-Id` — so `ON CONFLICT (correlation_id) DO UPDATE` let a client that repeats one header collapse its whole history to one row: measured, two turns of 900,000 and 1,000 input tokens left a single row reading 1,000. `turn_id` is minted per record and crosses no wire; `correlation_id` stays as an indexed, **non-unique** join column, which is what a template run's one-row-per-step writing already needed it to be (D-2026-09-06-an-id-a-caller-chooses-is-not-a-key). **105 adds `skills_loaded`, and it exists because a guard could not be written without it**: nothing distilled may count evidence it produced itself, and `chemclaw_skill_loads_total{skill}` says a skill was read but never in which turn — a Prometheus counter is not a join key. Names rather than a count, because the guard asks whether *this* skill was acting; both tiers, because a personal skill shapes a turn exactly as a reviewed one does and the personal tier is the one the agent can propose into |
| `budget_usage` | 102 (+131 `tenant_id` and its policy) | `spend/limits.py` | erased with its subject (`agent/leaver.py::_ERASE`); refused on the clock, because the table holds **one row per principal**, reset in place by the upsert's `ON CONFLICT` arm rather than appended to — so its size is the number of distinct people served and is independent of how many turns they ran, and a sweep would reclaim one row per departed user and nothing else. The window-partitioned key this replaced (`actor, window_start`) is what would have needed one (`D-2026-09-15-a-budget-a-restart-resets-is-not-a-quota`) |
| `request_buckets` | 122 | `api/rate_limit_store.py` | **UNLOGGED**: every authenticated request writes a row, and what a crash or failover discards is a full bucket, which is what a missing row means; erased with its subject (`agent/leaver.py::_ERASE`); refused on the clock, because the table holds **one row per principal**, updated in place by every authenticated request rather than appended to, so its size is the number of people served and a sweep would reclaim only departed users. A bucket idle long enough to be full is the same as no row (D-2026-10-08-limits-and-bookkeeping-live-in-postgres) |
| `document_files` | 037 (+040, 041, 131 `tenant_id` and its policy) | `ingest/documents/index.py` | `ingest/documents/sync.py`, mark-and-sweep: rows a *complete* crawl did not see are removed, so a file deleted from the share leaves the index. Never swept on an incomplete crawl — an unmounted share and an empty one look identical |
| `document_chunks` | 037 (+038, 040, 041, 131 `tenant_id` and its policy) | `ingest/documents/index.py` | cascades in effect from `document_files`: the same sweep deletes any *cutting* — `(doc_id, chunking_key)` — no remaining file row claims, and `upsert` applies the identical predicate to the documents it writes. Derived and rebuildable — dropping both tables and re-running the sync reconstructs them. The vector is in `embedding` (1536) or a sibling `embedding_<N>` for another `embedding_dim`, exactly as for `note_index` (`130_embedding_width_columns.sql`); `make reembed` walks the stale chunks in primary-key order, embeds without holding a lock and writes only where the row is still stale, moving them to the live width's column; `RECLAIM=1` later empties the old one |
| `tool_result_blobs` | 042 (+131 `tenant_id` and its policy) | `api/tool_results.py` | `durable/retention.py`, by `created_at` (`retention_tool_results_days`). 0 by default like every other window, so **an operator who has not stated one lets this grow** — and at up to a row per tool call it grows fastest of the three. It holds no record of anything (the answers are in `calculation_results` and `job_records`), so a plain age cutoff is the whole policy it needs |
| `tool_result_links` | 042 (+131 `tenant_id` and its policy) | `api/tool_results.py` | cascades from `tool_result_blobs` |
| `reaction_records` | 052 (+053, 056, 066 `retracted_at`, 068, 081 `reaction_id`, 097, 111 `tier`, 112 `species`, 114 citation-only index, 131 `tenant_id` and its policy, 142 the arrival index standing orders read by) | `ingest/eln/records.py` | **nothing bounds it, deliberately** — one row per ELN entry (~1 kB), upserted by id, so the corpus tracks the source system and an amendment overwrites rather than appends. A row is the *only* readable form of a run (D-2026-08-25), so pruning one deletes a result; a deployment mirroring a 3M-entry ELN should expect a few GB and no growth beyond what the ELN itself holds. `retracted_at` (066, reserved by 068 and **read since 097**) carries a source-reported withdrawal: the tier that would have written it was deleted on review because the readers did not honour it, and `D-2026-09-13-a-withdrawal-is-a-fact-a-source-reports` rebuilt it from those readers — the producer is a field on the exported entry, and `is_current`, `eligible()`, the unfiltered retrieval sweep and `similar_reactions` all drop a withdrawn run while `read()` and `expand_note` still serve it saying so **081 restores the bare-`reaction_id` index 056 dropped**: 052 made that column the primary key and said "the PK carries the lookup", 056 widened the key to `(ingest_source, reaction_id)` and a composite B-tree cannot answer a predicate on its second column, so every turn-time read by bare id became a full scan — measured at 500,000 rows, 38.9 ms/3,955 buffers for one `read()` and a 76.3 ms parallel seq scan for `eligible()` at the shipped depth, against 0.10 ms and 1.10 ms with the index |
| `composed_workflows` | 100 (+103 the approval columns, 131 `tenant_id` and its policy) | `templates/composed.py` | **nothing prunes it, deliberately** — one row per working procedure a chemist has asked the agent to write down, keyed `(owner, name)` so re-composing revises rather than adds. `document` is a whole `Template` as JSONB, which for a procedure of a handful of steps is a few kilobytes. Growth is bounded by `composed.MAX_PER_OWNER` (50) times the number of people, checked in `compose_workflow` before the write — the only table here whose bound is enforced by the application rather than by a sweep, because the row is a thing somebody is still using and a clock is the wrong owner of that decision. It *does* hold DELETE, unlike the refused-disposal tables around it, and **two things use it, neither of them a clock**: the owner saying so (`DELETE /workflows/{name}`, `/forget-workflow` — the other half of the cap, since re-composing over a name was otherwise the only way to make room and leaves a row whose name lies about its contents) and offboarding (`agent/leaver.py` erases a departing person's workflows, because a procedure names no result and cites no evidence and so belongs to their conversation rather than to the record). **103 adds `approved_fingerprint`/`approved_by`/`approved_at`**, which is what lets a composed workflow launch a durable job at all (`D-2026-09-15-an-approval-is-for-one-version-of-one-workflow`): the approval is keyed on the document's own hash, so re-composing lapses it with nothing having to clear it, and the three columns are written by one front-door route and by nothing the model can call |
| `experiment_protocols` | 073 (+080 `updated_at DESC`, 131 `tenant_id` and its policy) | `protocols/store.py` | **nothing prunes it, deliberately** — one header row per experiment design (a few hundred bytes), and it is the record of an experiment somebody may still run or may already have run. `durable/retention.py` states that refusal rather than implying it, and the grant is what enforces it: the runtime role has INSERT and UPDATE and no DELETE. Growth is one row per design a chemist opens, which is bounded by how much laboratory work exists. **080 adds the index the unfiltered listing needs**: 073's two both lead with a predicate column and the default `GET /protocols` has no predicate, so at 200,000 rows it measured a parallel seq scan and a sort — 2,396 buffers and 23.3 ms, against 6 buffers and 0.052 ms for the same query with a status filter |
| `experiment_protocol_status_events` | 077 (+131 `tenant_id` and its policy) | `protocols/store.py` | **nothing prunes it, and INSERT-only by grant** — one row per deliberate lifecycle move, carrying the head revision it was made against, the actor, and the chemist's own reason. It exists because the header's `status` describes the *head* and `store.advanced()` retires an `approved` or `executed` status the moment a revision lands, so nothing else can answer "which document did somebody sign off on". Growth is a handful of rows per design — bounded by how many times a person changes their mind about one experiment |
| `experiment_protocol_revisions` | 073 (+131 `tenant_id` and its policy) | `protocols/store.py` | **nothing prunes it, and INSERT-only by grant** — every revision of every design, agent-authored and human-authored alike. A revision is what an expert's correction of a generated protocol *is* (`D-2026-08-28-a-protocol-is-prescriptive-and-a-record-is-not`), so a credential that could rewrite one could erase the signal the table exists to keep, and a sweep that pruned one would delete the diff rather than a duplicate. `document` is a whole design as JSONB — kilobytes for a plate, so a heavily-revised 384-well campaign is the largest realistic row here. It cascades from `experiment_protocols`, which is itself never deleted, so the cascade is unreachable |
| `experiment_arm_results` | 107 (+108 `value` finite `CHECK`, 131 `tenant_id` and its policy) | `protocols/result_store.py` | **nothing prunes it, and INSERT-only by grant** — one row per measured outcome per arm, so a fully-read 384-well plate measuring yield and purity is 768 rows of a dozen scalars, which is small beside the design document it points at. Append-only for the reason the revisions above are, arriving from the other side: a re-measured well is a *second observation* rather than a correction, so a credential that could UPDATE one could make two disagreeing assays look like one agreeing measurement, and a sweep that pruned one would delete the evidence that they disagree (`D-2026-09-21-an-outcome-is-a-third-table-not-a-column-on-either-tier`). It cascades from `experiment_protocols`, which is itself never deleted, so the cascade is unreachable |
| `result_publications` | 050 (+089 `claimed_at`, 131 `tenant_id` and its policy) | `publish/outbox.py` | `durable/retention.py`, by `delivered_at` (`retention_result_publications_days`, 0 by default). **`state = 'delivered'` only**, and the predicate is the policy rather than an optimization: a delivered row is a receipt for a result that now lives both here and in an external store, so pruning it loses nothing — while a `pending` or `failed` row is the only record that something has **not** been published, and sweeping that on a clock would turn a results-store outage into a silent gap. **089 adds `claimed_at`, the delivery lease**: the claim spends its attempt and commits before delivering, so `SKIP LOCKED` — which excludes overlapping *transactions* — let two drains 0.3 s apart both deliver one row. A leased row stays `pending`, which is true of it, so the exhausted-row reaper handles a claimer that died holding one and no second timer exists to be forgotten |
| `ingest_rejections` | 065 (+131 `tenant_id` and its policy) | `ingest/rejections.py` | **self-bounding, and the only table whose disposal is its own writer's**: at most 1,000 rows per source, the least recently refused evicted in the same transaction as a write (D-2026-08-27-a-refused-record-is-a-question-somebody-will-ask). A corpus with one systematically broken field is exactly the case that would otherwise write a row per record per run, and it is the case where the newest refusals are the informative ones. No retention sweep touches it |
| `structures` | 047 (+131 `tenant_id` and its policy) | `science/calc/postgres_structures.py` | **refused**: a row is the geometry a `structure_id` names, and that address is handed to chemists, written into notes and taken as an argument by the next calculation (D-2026-08-21). Pruning it would break a handle rather than reclaim anything — the same coordinates are inside the `calculation_results` payload one table over, which D-011 already refuses to prune. Rows are a few kB and deduplicated by content |
| `deployment_id` | 132 | `core/migrate.py` stamps it (the owning principal); the runtime role reads it in `core/deployment.py`'s startup check | never — one row by construction (a `CHECK` admits the key once); an operator re-stamps it after a release is renamed |
| `tenants` | 131 (+132 `deployment_id`, the one release that serves a tenant) | `cli/tenants.py` (an operator's command, run under the owning principal; the runtime role reads) | never — one row per tenant an operator registered, so the bound is the tenant count; a tenant with rows is never deleted. **Global**: it defines the tenancy and carries no policy (D-2026-10-15-tenancy-is-a-column-and-a-policy-switched-on-by-the-operator) |

## Three things the shape of this table will not tell you

**Six tables in this database are not in the table above, and cannot be.** `checkpoints`,
`checkpoint_blobs`, `checkpoint_writes` and `checkpoint_migrations` are created by
`AsyncPostgresSaver.setup()` (`agent/checkpointer.py`); `store` and `store_migrations` by
`AsyncPostgresStore.setup()` (`agent/scratchpad.py`), which also creates `store_vectors` and
`vector_migrations` when it is built with an `index_config` — this deployment builds it without one,
so those two do not exist here. None is created by a file in this directory, so
`tests/test_schema_inventory.py` — which pins the table to exactly what the migrations create —
would call a row for them a phantom. That absence is not free: they hold every session's turn
state, they are the tables nobody reviews because they appear in no migration, and nothing disposed
of them for as long as they existed. `durable/retention.py` now prunes the checkpoints by **thread**
(`retention_checkpoints_days`) — a checkpoint chains to its parent, so a thread expires whole when
its newest checkpoint does — and `agent/leaver.py` erases them per actor. `checkpoint_migrations` is
the checkpointer's own version ledger and is never touched, the standing `schema_migrations` has.

Being outside this directory also kept them outside `grants/app_privileges.sql`, and that one was a
live second-deploy outage rather than a documentation gap: the reconciliation opens with
`REVOKE ALL ON ALL TABLES IN SCHEMA public`, which reaches these too and strips even the owning
role's own DML, while the enumerated re-grants below named none of them. A first install survives
it — the tables do not exist yet when the file runs — and the *second* `helm upgrade` takes every
turn down at its first checkpoint write. They are now granted explicitly, each guarded on its own
existence, and `tests/test_database_privileges.py` derives the same set from the installed
distributions so a table upstream adds in a minor bump fails the check instead of inheriting
`GRANT SELECT` and being found as a write outage.

**Foreign keys are few, and each is an `ON DELETE CASCADE` where the cascade is load-bearing**:
`calculation_artifacts` → `artifact_blobs`, `bo_suggestions` → `bo_campaigns`, `tool_result_links`
→ `tool_result_blobs`, `experiment_protocol_revisions`/`experiment_protocol_status_events`/
`experiment_arm_results` → `experiment_protocols`, `session_members`/`plan_authors`/
`session_turn_queue` → `session_owners`, and `session_exhibit_revisions` → `session_exhibits`.
Everything else is associated by a shared id with no constraint — including `session_messages`,
`session_events`, `session_turns` and `session_exhibits` — which is why pruning one of them does not
touch the others and why the **Disposal** column has to be read per row rather than per subsystem.

**`grants/` is applied by `make db-grants`, not by `make db-migrate`.** The migration set runs each
file exactly once, tracked by checksum, which is right for a schema change and wrong for a grant: a
grant is a reconciliation between a schema that keeps growing and a runtime role that may be created
at any point, so run-once semantics would leave every later table ungranted and break the
application on first use of it. It re-runs on every deploy, after the migrations, and no-ops where
no `chemclaw_app` role exists (D-2026-08-05-append-only-by-grant-not-by-contract).

## Tenancy

`131_tenancy.sql` gives every tenant-scoped table a `tenant_id` column and a `tenant_isolation`
policy (`USING` and `WITH CHECK`: `tenant_id = current_setting('app.tenant', true)`), and nothing
else changes: the policies are created **disabled**. `tenancy_enabled` (default false) makes the
migrator call `chemclaw_apply_tenancy(true)` on every run, which widens the keys below and then
runs `ENABLE` and `FORCE ROW LEVEL SECURITY`; with the setting false it disables them again, and
refuses while more than one tenant is registered. A table already in the requested state is not
touched. The column's default is the connection's `app.tenant` (`'default'` where none is set), so
no `INSERT` names the tenant; `core/db.connection()` sets it from the ambient tenant on every borrow.

**Global tables**, with no column and no policy, each for a reason `tests/test_tenancy_inventory.py`
holds: `schema_migrations`, `deployment_id` (the release that owns the database) and `tenants`
(it defines the tenancy), `session_turns`, `session_turn_remotes` and `request_buckets` (fleet
coordination: ceilings and the requests a holder polls count across tenants and hold leases and
holder ids, not content), and the retired `audit_anchors`. `session_turn_frames` is scoped (134): a
frame is a tenant's answer text, and the holder writes it bound to the tenant its request records
in `session_turn_remotes.request_tenant`. LangGraph's tables (`checkpoints*`, `store*`) are
global too: a thread id or a namespace beginning with the actor, reached only after the session or
the actor has been resolved through a scoped table.

**Keys that gain `tenant_id`, last,** when tenancy is switched on, because a hash two tenants can
both produce would otherwise collide, and so would a person moved from one tenant to another: the
primary keys of `artifact_blobs`, `bo_campaigns`, `budget_usage`, `calculation_artifacts`,
`calculation_claims`, `calculation_results`, `composed_workflows`, `corpus_molecules`,
`measurements`, `molecule_fingerprints`, `note_index`, `observations`, `structures`,
`tool_result_blobs` and `user_preferences`, and the constraints `predictions_identity` and
`result_publications_identity` (unique indexes in 016 and 050, adopted as constraints by 131 without
a rebuild). 133 adds the keys a data source or a person supplies: `commitments`, `corpus_cursors`,
`corpus_reactions`, `document_chunks` (a content hash), `document_files`, `ingest_rejections`,
`reaction_fingerprints`, `reaction_labels`, `reaction_records`, `reaction_species`, `sync_cursors`
and the protocol tables (`experiment_protocols`, `experiment_protocol_revisions`: a design id hashes
the ask and its owner), the constraints `note_proposals_version_unique` and
`behaviour_proposals_version_unique`, and the expression index `subscriptions_identity`, rebuilt
with the tenant. The foreign keys that point at them (`calculation_artifacts`, `bo_suggestions`,
`tool_result_links`, the protocol children) are re-created over the wider key, `NOT VALID` and then
`VALIDATE`d. The stores name these keys by constraint
(`ON CONFLICT ON CONSTRAINT calculation_results_pkey`) or by no target, which is the same statement
under either key. `tests/test_tenancy_inventory.py` makes every other key say why it stays narrow. A deployment that switched tenancy on cannot go back to an image before 131: that image's
`ON CONFLICT (key)` no longer matches a constraint.

**Switching it on takes `ACCESS EXCLUSIVE` on every scoped table** for the catalogue change, and on
the keyed ones rebuilds the key (a heap scan, longer than the lock wait for a large
`molecule_fingerprints` or `note_index`). Pre-build the new key outside the transaction under the
name the function looks for, and it changes with no scan:

    CREATE UNIQUE INDEX CONCURRENTLY molecule_fingerprints_tenant_key
        ON molecule_fingerprints (id, definition, tenant_id);

A running release whose tenancy is off sees nothing once the policies are forced, so the switch is
made in a window: set the setting on every component, run the migration, restart. A logical dump
needs a role with `BYPASSRLS`; a physical backup (`make restore-drill`) is unaffected.

## Migrations that lock a hot table

`core/migrate.py` applies the whole set in **one transaction** with `lock_timeout` set from
`CHEMCLAW_PG_MIGRATION_LOCK_TIMEOUT_SECONDS` (5 s shipped), so `CREATE INDEX CONCURRENTLY` is not
available to a migration — Postgres refuses it inside a transaction block — and a statement that
needs a lock queues behind in-flight writes and aborts the whole run when the wait passes the
timeout. `059` and `098` carry their own measurements and recipes in their headers. **`118` does
not**, and an applied file is never edited, so its reading is here.

**`137_job_launches.sql` and `138_projects.sql` add foreign keys to `session_owners`**, which every turn updates (`updated_at`). Creating a table with `REFERENCES session_owners` takes `SHARE ROW EXCLUSIVE` on it, held to the end of the migration transaction: writes to `session_owners` queue for the length of the run, reads are unaffected. The new tables are empty, so the key checks scan nothing; the hold is the whole migration's duration, not the statement's. Plan the window as for the others below (a quiet moment, or a raised lock timeout). There is no pre-build form of a foreign key.

**`140_session_events_job_completed.sql` builds one partial index on `session_events`** (`SHARE`: blocks every push-back insert for the build, which scans the whole table). Pre-build it on a live database, outside any transaction:

**`142_standing_orders.sql` builds one index on `reaction_records`** (`reaction_records_first_seen`, `SHARE`: blocks every ELN-sync upsert for the build, which scans the whole table). A corpus of a few 10⁴ rows builds in seconds, but the sync runs hourly and holds its write transaction per chunk, so pre-build it on a busy deployment:

    CREATE INDEX CONCURRENTLY IF NOT EXISTS reaction_records_first_seen
        ON reaction_records (first_seen);

The migration's `IF NOT EXISTS` then finds it and does nothing. The new table itself takes no lock worth planning: it references nothing.

    CREATE INDEX CONCURRENTLY IF NOT EXISTS session_events_job_completed_idx
        ON session_events (session_id, (payload ->> 'job_id'), id)
        WHERE kind = 'job_completed';

**`141_activity_read_indexes.sql` builds three** (`SHARE` on each of `job_launches` and `pending_requests`, which take a write per launch and per question). `job_launches` is new in 137 and small, so only `pending_requests` is worth a pre-build; the recipe is the same for all three:

    CREATE INDEX CONCURRENTLY IF NOT EXISTS job_launches_running_idx
        ON job_launches (session_id) WHERE state = 'running';
    CREATE INDEX CONCURRENTLY IF NOT EXISTS job_launches_actor_ended_idx
        ON job_launches (actor, ended_at);
    CREATE INDEX CONCURRENTLY IF NOT EXISTS pending_requests_waiting_session_idx
        ON pending_requests (session_id) WHERE state = 'waiting';

As for `118`, check that no pre-built index of 140 or 141 is **invalid** before the migration runs (`SELECT indisvalid FROM pg_index WHERE indexrelid = '<name>'::regclass;`; `false` -> `DROP INDEX CONCURRENTLY <name>;` and build again), because the migration's `IF NOT EXISTS` would skip an invalid one silently.

**`131_tenancy.sql` takes `ACCESS EXCLUSIVE` on every scoped table, and holds each to the end of the transaction.** The column is added with a constant default (no rewrite) and the policy is a catalogue row, so it is milliseconds per table; two `CREATE INDEX` statements build on `experiment_protocols` and `job_records` (`SHARE`, blocks their writes for the build). Nothing is rebuilt until tenancy is switched on; see *Tenancy*.

**`130_embedding_width_columns.sql` takes two, on `note_index` and `document_chunks` together**, only when the configured `embedding_dim` has no column yet: `ACCESS EXCLUSIVE` on both up front, held for the HNSW builds (a heap scan of each table whatever the vectors hold, so the hold grows with row count at roughly the per-million-row rate below and blocks reads as well as writes). The file's header gives the pre-build recipe.

**`126_session_message_resume.sql` takes one:** two nullable `ADD COLUMN`s (and 127 a third), metadata-only, `ACCESS EXCLUSIVE` for milliseconds like `118`'s first statement, with no index to build; the recipe below for waiting out the lock applies.

**`118_session_message_turn_status.sql` takes two locks on `session_messages`**, the table every turn
writes to — twice per turn since the question is written ahead of it:

- `ALTER TABLE … ADD COLUMN turn_status TEXT` — nullable, no default, so it rewrites nothing and
  holds its lock for milliseconds, but the lock is `ACCESS EXCLUSIVE`: it waits for every in-flight
  transaction on the table, and every read and write queues behind *it* while it waits.
- `CREATE INDEX … session_messages_running_turn_idx … WHERE turn_status = 'running'` — `SHARE`, which
  blocks every INSERT for the build. The build scans the whole table even though the index holds
  only the questions in flight.

Measured on this repository's Postgres image, a `session_messages`-shaped table of **1,012,000 rows
/ 441 MB** (one 12,000-row session plus 1,000,000 rows across 300 others, 250-character payloads,
`VACUUM ANALYZE`, a host under heavy unrelated load): the `ADD COLUMN` took **3 ms**; two runs of
four index builds took **1.77, 1.34, 0.73, 0.62 s** and **0.68, 0.43, 0.30, 0.30 s** — ~0.3-1.8 s per
million rows, the spread being the host — for an index of a few pages. What the index buys, on the same
table: `mark_interrupted` — run on every turn's start, every transcript read and every reattach
that finds nothing running — read a 12,000-row session through `(session_id, id)` in **5.8 ms /
857 buffers** without it and **0.25 ms / 2 buffers** with it; an INSERT batch of 2,000 rows
measured no cost from it (29 ms with, 71 ms without — noise in the direction of none).
`latest_turn_status` needs no index of its own (0.06 ms backwards over `(session_id, id)`).

So the build is short and what can fail the deploy is **the lock wait**, as `098` measured for its
own `CREATE INDEX IF NOT EXISTS` (which opens the table with `ShareLock` before it checks the name,
so a pre-built index removes the build and not the wait). On a deployment taking continuous turns:

1. Optionally pre-build the index on the live database, outside any transaction — it shortens
   the window the migration holds the lock and is free:

       CREATE INDEX CONCURRENTLY IF NOT EXISTS session_messages_running_turn_idx
           ON session_messages (session_id) WHERE turn_status = 'running';

   It needs the column, so it can only follow the `ADD COLUMN` — which is metadata-only and may be
   run by hand first (`ALTER TABLE session_messages ADD COLUMN IF NOT EXISTS turn_status TEXT;`,
   under a short `SET lock_timeout`, retried until it gets its moment).

   A `CONCURRENTLY` build that fails part-way leaves an **invalid** index under that name, and
   `118`'s `IF NOT EXISTS` would then skip it silently, leaving an index the planner never uses.
   Check before running the migration, and drop and rebuild an invalid one:

       SELECT indisvalid FROM pg_index
        WHERE indexrelid = 'session_messages_running_turn_idx'::regclass;
       -- false → DROP INDEX CONCURRENTLY session_messages_running_turn_idx; then build again
2. Then plan for the lock either way: a quiet moment, or a raised
   `CHEMCLAW_PG_MIGRATION_LOCK_TIMEOUT_SECONDS` for the upgrade. The migration hook Job
   self-heals only within its `backoffLimit`.

## What a rollback and a replay cannot assume

Both lists below are checked against `tests/test_migrations_are_additive.py`'s registers, in both
directions, by `tests/test_schema_inventory.py`. Read them before a `helm rollback`, and before
re-running the migrations against a database that already carries the schema. Each entry names the
ADR carrying the reading behind it.

### Migrations that end "deploy the previous image"

- `041_document_chunk_identity.sql` — `SET NOT NULL` on `document_files.chunking_key` and
  `document_chunks.chunking_key`, plus a replaced primary key. The previous image's file writes and
  its `ON CONFLICT` on the old key both fail (D-2026-08-08-a-rollback-that-is-not-a-schema-step).
- `056_reaction_record_identity.sql` — the `reaction_records` key widens to
  `(ingest_source, reaction_id)` (D-2026-08-26-a-transcription-is-keyed-by-its-source).
- `058_note_proposal_superseded.sql` — flagged for the `DROP CONSTRAINT` text and reviewed as **not**
  a break: the drop-and-re-add *widens* the state `CHECK`, and the previous image writes only states
  it already allowed (D-2026-08-27-the-gate-tells-the-truth-about-what-it-pushed).
- `063_reaction_fingerprint_source.sql` — the `reaction_fingerprints` key gains `source`
  (D-2026-08-27-a-fingerprint-is-keyed-by-its-source).
- `088_turn_cost_identity.sql` — the `turn_costs` primary key moves off `correlation_id` onto
  `turn_id`, so the previous image's `ON CONFLICT (correlation_id)` no longer plans
  (D-2026-09-06-an-id-a-caller-chooses-is-not-a-key).
- `089_result_publication_lease.sql` — **judged, not matched.** One nullable column, additive by
  every pattern, and the previous image keeps writing the table — *without the lease*. A pre-089
  pod's claim ignores `claimed_at` and re-claims a row a new-pod drain is mid-delivering, spending
  an attempt on a delivery already in flight. Quiesce publishing for the duration of the rollback;
  afterwards `UPDATE result_publications SET attempts = 0, claimed_at = NULL WHERE state =
  'pending';` returns double-spent attempts, and also resurrects any genuinely exhausted row
  (D-2026-09-09-a-pattern-that-enumerates-covers-what-it-enumerated).
- `091_reaction_label_confidence_precision.sql` — flagged for the `ALTER COLUMN … TYPE` text and
  reviewed as **not** a break: the conversion *widens* `reaction_labels.confidence` from `REAL` to
  `DOUBLE PRECISION`, every stored value survives it exactly, and the previous image writes a Python
  float into the column as before. A *narrowing* conversion is a different matter and may not be
  exempted at all — it destroys data, which the guard's other bucket refuses outright
  (D-2026-09-09-a-pattern-that-enumerates-covers-what-it-enumerated).

- `092_session_owners_updated_at.sql` — **judged, not matched.** One nullable column, additive by
  every pattern, and it does not end the rollback: the pre-092 image derives the sidebar's sort key
  from `max(session_messages.created_at)` and ignores the column entirely. What it does not do is
  *maintain* it, so a session taking its first turn during the rollback window comes back with
  `updated_at IS NULL` and is missing from `GET /sessions` until it is spoken in again. Re-run the
  migration's own backfill by hand to restore it
  (D-2026-09-09-a-sort-key-a-page-cannot-prune-is-a-scan).
- `093_measurement_source.sql` — the `measurements` primary key gains `source`, the fourth table to
  be keyed that way after 051, 056 and 063. Nothing is destroyed by restoring the previous image —
  the widening added a column to the key rather than removing information — but a row written under
  the new key whose `source` is not `chemist-reported` is unreachable to the old reader's
  two-column lookup. Run the migration forward again
  (D-2026-09-09-a-measurement-is-keyed-by-who-measured-it).
- `094_fingerprint_definition_identity.sql` — the `definition` joins the primary key on
  `molecule_fingerprints`, `reaction_fingerprints` and `corpus_reactions`, so a superseded
  generation is *shelved* rather than deleted. Unlike 056, 063 and 093 this one stops the previous
  image writing at all: its `ON CONFLICT (id)` / `(source, id)` no longer plans against the widened
  key, so every fingerprint and corpus-reaction write fails with `InvalidColumnReference`. Roll
  forward, or re-add the old key by hand
  (D-2026-09-09-a-definition-change-shelves-a-row-it-does-not-delete).
- `106_drop_the_index_nobodys_query_uses.sql` — flagged for the `DROP INDEX` text and reviewed as
  **not** a break, which is the over-flag the pattern's own comment predicts: it cannot tell a
  unique index (whose drop breaks `ON CONFLICT`'s arbiter inference) from a plain one (whose drop
  costs a plan). This is a plain GIN index on `turn_costs.skills_loaded`, named by no `ON CONFLICT`
  and read through by nothing — the containment query `105` created it for was never written, and
  the column's one reader scans the corpus in a single pass. The previous image writes exactly as
  before; re-running `105` restores the index
  (D-2026-09-18-a-control-that-names-a-module-is-a-claim-about-where-somebody-put-the-code).
- `116_exhibit_geometry_kind.sql` — flagged for the `DROP CONSTRAINT` text; the drop-and-re-add
  *widens* `session_exhibits`' kind `CHECK`, so the previous image's writes all still pass. What it
  loses is reading a `geometry` artefact written before the rollback: its spec model refuses the
  kind, so the listing shows the artefact and opening or exporting it fails. Roll forward
  (D-2026-10-03-a-geometry-artefact-cites-the-calc-store-it-does-not-copy).
- `117_exhibit_html_kind.sql` — the same widening for the `html` kind, flagged and reviewed the
  same way. The previous image cannot open or export an `html` artefact, nor a revision that binds
  a value (a binding is JSON in the existing `spec` column, so it needs no migration of its own and
  is listed here only because it shares the consequence). Roll forward
  (D-2026-10-03-model-written-html-runs-in-an-opaque-origin-the-backend-never-serves).
### Migrations that are not re-runnable, and the recipe for each

Re-running the whole set is how a restored database whose `schema_migrations` ledger is older than
its tables is recovered. Two files abort that run — the runner sends everything in one transaction,
so nothing after the failure applies either. Apply the recipe first; both were verified end to end,
after which every tracked file replays clean against a fully populated database. A count is
not written here: the sentence is about the two recipes, not about how many files there are.

- `046_review_hardening_indexes.sql` — `ADD CONSTRAINT session_messages_shape_known` with no drop
  above it, so a replay aborts with `DuplicateObject: constraint "session_messages_shape_known" for
  relation "session_messages" already exists`. The constraint is `NOT VALID`, so re-adding it costs
  no table scan. Run first:
  `ALTER TABLE session_messages DROP CONSTRAINT IF EXISTS session_messages_shape_known;`
- `058_note_proposal_superseded.sql` — it *does* drop first, without `IF EXISTS`, so it replays
  against a restore and aborts against a database built by hand without that constraint:
  `UndefinedObject: constraint "note_proposals_state_known" of relation "note_proposals" does not
  exist`. The recipe puts the constraint back so the bare drop finds one, and re-adds the
  *post*-058 form — identical to what the file itself re-adds, so it cannot fail on data 058
  already permits, where the pre-058 form would reject any row already holding `superseded`.
  Both recipes are unconditional and idempotent: run them without first working out which arm
  the database is in. Run first:
  `ALTER TABLE note_proposals DROP CONSTRAINT IF EXISTS note_proposals_state_known; ALTER TABLE note_proposals ADD CONSTRAINT note_proposals_state_known CHECK (state IN ('open', 'merged', 'rejected', 'failed', 'superseded'));`

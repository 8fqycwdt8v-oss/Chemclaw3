-- The runtime principal's privileges (D-2026-08-05-append-only-by-grant-not-by-contract).
--
-- `006_audit_events.sql` calls that table "append-only by contract", and until this file the
-- contract had no enforcement of any kind: no GRANT, no REVOKE, no trigger and no second role in
-- any of the 36 migrations. One DSN with full DDL and DML was mounted on every pod, so the
-- credential that runs a chat turn could also rewrite the audit trail whose whole purpose is to
-- record what that turn did. A hash chain (011) and signed anchors (032) detected that afterwards;
-- nothing prevented it. Those are gone now, so this file is the whole of the guarantee.
--
-- **Not a numbered migration, and the distinction is load-bearing.** `infra/sql/*.sql` is applied
-- exactly once per file and tracked by checksum, which is right for a schema change and wrong for
-- this in two ways at once: a deployment that creates its runtime role *after* the first
-- `db-migrate` would never have the grants applied, and every table added by a later migration
-- would ship ungranted and break the application on first use. A grant is a *reconciliation*
-- against a role that may appear at any time, over a schema that keeps growing — so it lives
-- outside the numbered set (the runner globs `infra/sql/*.sql`, not subdirectories) and
-- `make db-grants` re-applies it on every deploy, after the migrations.
--
-- The matrix below is exactly the verbs `src/` executes and nothing more.
-- `tests/test_database_privileges.py` derives that set from the SQL literals in `src/` and fails
-- if the two disagree in *either* direction — so this is a declaration checked against the live
-- surface, not a second, drifting definition of what the application does.
--
-- No-ops when the role does not exist, so a single-principal deployment (a dev database, CI,
-- `make up`) runs this and is unaffected: splitting the principal is a deployment's opt-in, and a
-- script that failed without it would make the split mandatory for everyone.
DO $$
DECLARE
    app_role CONSTANT TEXT := 'chemclaw_app';
    app_oid OID;
    drift TEXT;
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = app_role) THEN
        RAISE NOTICE 'role % does not exist; this deployment runs a single database principal '
                     '(see D-2026-08-05-append-only-by-grant-not-by-contract)', app_role;
        RETURN;
    END IF;

    -- Start from nothing rather than from whatever an earlier release left behind, so this file
    -- states the whole matrix: re-running it after a verb is *removed* from the code narrows the
    -- grant instead of leaving the old one standing.
    --
    -- **That narrowing is the file's cost as well as its point, and it is not free**
    -- (D-2026-09-09-a-grant-set-that-contracts-is-not-a-pre-upgrade-step). The reconciliation runs
    -- from a `pre-upgrade` hook, so a release that drops a verb revokes it while the *previous*
    -- release's pods are still the only thing serving. Measured on `7654cfb0`, which dropped
    -- `note_proposals` from the writer list in the same commit that deleted its writer:
    -- `note_proposals INSERT` read `t` under release N and `f` after release N+1's hook, and the
    -- role met `permission denied for table note_proposals`. `migrate-job.yaml` justified its hook
    -- point with the opposite claim — that this reconciliation is additive — which is true of
    -- `infra/sql/*.sql` and false of this file. The window is a rollout; `pre-rollback` on that Job
    -- closes the other one, where an older image comes back against a newer ACL and stays there.
    EXECUTE format('REVOKE ALL ON ALL TABLES IN SCHEMA public FROM %I', app_role);
    EXECUTE format('REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM %I', app_role);
    EXECUTE format('GRANT USAGE ON SCHEMA public TO %I', app_role);

    -- **CREATE, and it is the one privilege here that is not about a row.** The eight tables
    -- LangGraph creates for itself (granted at the bottom of this file) are created *by the
    -- application*, on first use, in the process that takes the turn — `AsyncPostgresSaver.setup()`
    -- and `AsyncPostgresStore.setup()`. Under PostgreSQL 15+ `PUBLIC` no longer holds `CREATE` on
    -- schema `public`, so a role created the way `docs/guides/runbook.md` describes cannot issue
    -- that DDL, `checkpointer()` has no fallback when `session_store = postgres`, and **every turn
    -- fails on a fresh split-principal install** — measured end to end on a database migrated and
    -- granted by the runbook's own steps: `InsufficientPrivilege: permission denied for schema
    -- public`, from both setups.
    --
    -- **Pre-creating the tables in a numbered migration does not remove the need**, which is why
    -- this is a grant and not an `infra/sql/086_*.sql`. Postgres checks the schema ACL *before* it
    -- checks existence, so `CREATE TABLE IF NOT EXISTS` on a table that already exists still raises
    -- `permission denied for schema public` (measured, PostgreSQL 16.15) — and both setups issue
    -- exactly that statement unconditionally on **every process start**: upstream's
    -- `AsyncPostgresSaver.setup()` executes `MIGRATIONS[0]` before it reads the version ledger, and
    -- `AsyncPostgresStore.setup()` does the same inside `_get_version`. So the privilege is needed
    -- for the life of the deployment, not once at install.
    --
    -- The cost is stated rather than hidden: the runtime role may create objects in `public`. It
    -- still cannot read, write or drop anything it does not own — every table privilege in this
    -- file is enumerated below, and `audit_events` stays INSERT-only. What is given up is "the app
    -- role creates nothing", which was never true anyway: `D-2026-08-16-a-revoke-reaches-tables-
    -- the-grants-never-name` measured `owner of checkpoints: chemclaw_app` on a working
    -- deployment. The narrower posture — the runtime's own schema in a schema of its own, or a
    -- migrator-side `setup()` so the app never issues DDL — needs a decision and code outside this
    -- file. **That decision is taken, and it is to keep this grant**:
    -- `D-2026-09-07-the-app-is-its-own-migrator-for-the-tables-it-owns`. This sentence used to
    -- close on "it is recorded, not silently taken here" and nothing recorded it, which is a
    -- comment asserting a control exists — the shape this repository keeps deleting.
    --
    -- What that ADR measured, so nobody has to again: the own-schema posture **works** (setup()
    -- succeeds with CREATE revoked on public, tables landing in the app's schema, because
    -- upstream's DDL is unqualified and follows `search_path`) but relocates the app's DDL rather
    -- than removing it, at the price of a role-level `search_path` that every unqualified
    -- statement in `src/` then depends on; and the migrator-side posture needs the runtime to
    -- *decline* to call `setup()`, whose failure mode on a langgraph bump is a migration nobody
    -- applies and nothing reports. `agent/checkpointer.py::_setup_once` — an advisory lock, polled
    -- rather than held because a held wait deadlocks against `CREATE INDEX CONCURRENTLY` — is the
    -- evidence about which posture this system actually operates: the app is deliberately the
    -- migrator for the eight tables it owns.
    --
    -- The ADR's argument rests on there being no *first-party* DDL anywhere, and
    -- `tests/test_database_privileges.py
    -- ::test_the_only_ddl_a_runtime_process_issues_is_upstreams_setup` is what makes that premise
    -- fail loudly rather than quietly stop being true.
    EXECUTE format('GRANT CREATE ON SCHEMA public TO %I', app_role);

    -- Read is uniform: every table the application reads, it may read. The interesting half is
    -- write, below.
    EXECUTE format('GRANT SELECT ON ALL TABLES IN SCHEMA public TO %I', app_role);

    -- Append-only, and by grant rather than by convention. INSERT with no UPDATE and no DELETE is
    -- the whole of the trail's integrity claim: the credential that writes a row cannot rewrite or
    -- remove it. A per-row hash chain and signed anchors used to sit on top of this and made
    -- tampering *detectable*; they were built for a regulated deployment, have been removed, and
    -- this grant is what always did the preventing.
    --
    -- `audit_anchors` is deliberately absent. The table still exists — the schema is forward-only —
    -- but the code that wrote it went with the chain, and a grant nobody exercises is a privilege
    -- that only matters when someone else exercises it. `tests/test_database_privileges.py` derives
    -- this matrix from the SQL the code actually issues and fails in *both* directions, which is
    -- what caught the grant outliving its writer.
    EXECUTE format('GRANT INSERT ON audit_events TO %I', app_role);

    -- Insert and upsert, no delete. These include the three tables `durable/retention.py`
    -- explicitly refuses to prune, each for a stated reason (the cache is bounded by cost policy
    -- rather than by a clock, D-011; a job record is the durable evaluation record D-157 exists to
    -- keep). Withholding DELETE makes those refusals enforced rather than merely intended.
    --
    -- `behaviour_proposals` sits beside `plan_approvals` for the same reason both need UPDATE and
    -- neither needs DELETE: a proposal's row is written once and its *decision* is the one field
    -- that changes afterwards, exactly as a plan approval's `consumed_at` is. It is retained rather
    -- than pruned (`durable/retention.py::_NOT_PRUNED`), so withholding DELETE is what makes that
    -- refusal enforced rather than intended — the sentence this comment block already makes about
    -- the three tables above.
    --
    -- **`note_proposals` was here and is not any more.** The PR-gate that wrote it is gone
    -- (`D-2026-09-05-the-gate-is-deleted-not-dormant`) and the table is retired rather than
    -- dropped, because it holds real sign-offs an erasure request must still find. A retired
    -- table the application can still INSERT and UPDATE is a privilege nobody uses, which is the
    -- one that matters when somebody else finds it — so the grant is withdrawn while the rows
    -- stay readable.
    EXECUTE format(
        'GRANT INSERT, UPDATE ON '
        'calculation_results, calculation_artifacts, job_records, '
        'bo_campaigns, measurements, predictions, observations, '
        'pending_requests, effects, '
        'reaction_records, experiment_protocols, '
        'plan_approvals, behaviour_proposals, sync_cursors, turn_costs, '
        'molecule_fingerprints, reaction_fingerprints, reaction_labels, corpus_molecules, '
        'corpus_reactions, corpus_cursors, '
        'kg_notes, '
        'tool_result_links TO %I', app_role);

    -- `composed_workflows` takes DELETE beside the two, and two things use it: the owner
    -- forgetting one (`DELETE /workflows/{name}`, `/forget-workflow`) and offboarding.
    -- UPDATE because re-composing under the same name revises one working procedure rather than
    -- adding a second (the row is keyed `(owner, name)` and the store upserts it). DELETE because
    -- `chemclaw.agent.leaver` erases a departing person's workflows: a procedure names no result
    -- and cites no evidence, so it belongs to their conversation with this system rather than to
    -- the record of what they did to the science, and an erasure that left it would be the partial
    -- kind that reads as complete.
    EXECUTE format('GRANT INSERT, UPDATE, DELETE ON composed_workflows TO %I', app_role);
    -- `tool_result_links` joins that list and `tool_result_blobs` the full-DML one below, even
    -- though retention deletes only the blob: a cascading delete is performed with the referencing
    -- table's owner privileges, not the deleting role's, so the link rows go without DELETE ever
    -- being granted on them. Withholding it is not a formality — it is what keeps "the sweep
    -- deletes blobs and links follow" the only way a link row can disappear.
    -- Insert only: written once and never revised. `bo_suggestions` is a campaign's history, and
    -- the sequence *is* the history (031), so an UPDATE would rewrite it. A geometry is the same
    -- shape one table over: `structures` is content-addressed, so the key *is* the content and a
    -- row has nothing an update could correct (D-2026-08-21).
    --
    -- `chemclaw.cli.rekey_campaigns` does UPDATE `bo_suggestions` and DELETE from `bo_campaigns`,
    -- and is deliberately absent from this matrix: it is an operator's one-off re-key run beside
    -- `make db-migrate` under the owning principal, and granting a chat turn those verbs for the
    -- life of the deployment is exactly what the withholding above is for.
    -- `tests/test_database_privileges.py` names the module and this reason.
    -- `experiment_protocol_revisions` joins them for the same reason and it is load-bearing rather
    -- than tidy: a revision is what an expert's edit to a generated protocol *is*, so a credential
    -- that could UPDATE one could rewrite the correction it exists to record. The header row
    -- (`experiment_protocols`) is upsertable above because its `head_revision`/`status` genuinely
    -- move; the revisions themselves never do.
    -- `experiment_protocol_status_events` is the same argument about a sign-off rather than a
    -- draft: a credential that could UPDATE an approval row could rewrite who approved what, and
    -- one that could DELETE it could make an approval that happened disappear. The header's
    -- `status` is the mutable projection; these rows are the record it is projected from.
    --
    -- `pending_request_answers` is the strongest case in this list and it is here for the reason the
    -- table exists (`D-2026-09-13-an-answer-is-archived-so-the-question-can-be-asked-again`): it
    -- holds an answer that was moved aside precisely so a reopen could not blank it, so a credential
    -- able to UPDATE or DELETE one would undo the move. The application writes it once, from
    -- `pending_store.open_request`, and never reads it back to revise it.
    -- `experiment_arm_results` is the third of the same family and the argument is the clearest of
    -- them: it holds what a designed arm actually produced, and a re-measured well is a *second*
    -- observation rather than a correction of the first. A credential that could UPDATE one could
    -- make two disagreeing assays look like one agreeing measurement, which is precisely the
    -- evidence the append-only shape exists to keep; one that could DELETE could make a failed
    -- plate disappear from the record that says which designs were ever run.
    -- `session_exhibit_revisions` is the protocol revisions' argument about an artefact: a chemist's
    -- edit to what the agent drafted is a new row, and a credential that could UPDATE one could
    -- rewrite the correction it exists to record. It disappears only behind its header, by cascade,
    -- which runs with the referencing table's owner privileges — the `tool_result_links` shape.
    EXECUTE format(
        'GRANT INSERT ON bo_suggestions, structures, experiment_protocol_revisions, '
        'experiment_protocol_status_events, pending_request_answers, experiment_arm_results, '
        'session_exhibit_revisions, kg_note_revisions TO %I',
        app_role
    );

    -- Insert, delete, and now a narrow update. The row is still written once by its creator
    -- (`ON CONFLICT DO NOTHING`, first writer wins), and offboarding removes a departed person's
    -- ownership rows along with the sessions they key (`chemclaw.agent.leaver`), which is the
    -- DELETE. The UPDATE is `set_title_if_absent`: a session is named after its opening question,
    -- and that name is not known until the first turn arrives, so it cannot be part of the insert.
    -- Guarded by `title IS NULL` in the statement itself, so the privilege is wider than the write
    -- — SQL has no column-level "only while null" — which is the usual shape and the reason this
    -- group is still spelled out on its own line rather than folded into the full-DML list below.
    EXECUTE format('GRANT INSERT, UPDATE, DELETE ON session_owners TO %I', app_role);
    -- An artefact's header (`115_session_exhibits.sql`): INSERT on create, UPDATE because the head
    -- revision, the title and the agent's read mark move with each revision, and DELETE because an
    -- artefact is conversation — a session delete, an erasure and the retention sweep remove it
    -- with the transcript, and its revisions follow by cascade.
    EXECUTE format('GRANT INSERT, UPDATE, DELETE ON session_exhibits TO %I', app_role);
    -- A session's uploaded working files (`120_session_attachments.sql`): INSERT on upload, UPDATE
    -- because the per-session bound drops the oldest by clearing its text and stamping `evicted_at`
    -- (the name stays, so the tools can say the file was dropped rather than never sent), and DELETE
    -- because an upload is conversation — a session delete, an erasure and the retention sweep
    -- remove it with the transcript.
    EXECUTE format('GRANT INSERT, UPDATE, DELETE ON session_attachments TO %I', app_role);

    -- The knowledge graph's notes (`128_kg_notes.sql`), written by `kg/postgres_store.py` in one
    -- transaction per note. `kg_notes` takes INSERT and UPDATE above (a revision replaces the
    -- current row; the history is the next table), and no DELETE: a note is corrected by a later
    -- one, never removed. `kg_note_revisions` is INSERT-only above for the reason the protocol
    -- revisions are: the history is the audit trail. `kg_edges` takes INSERT and DELETE and no
    -- UPDATE: a revision deletes the note's edges and inserts the ones its new content asserts.
    EXECUTE format('GRANT INSERT, DELETE ON kg_edges TO %I', app_role);

    -- A shared session's two tables (`110_shared_sessions.sql`). `session_members` takes INSERT and
    -- DELETE and no UPDATE: the owner admits and removes somebody, and a membership has nothing to
    -- revise. `plan_authors` takes all three: the author is an upsert (last writer wins), and an
    -- erasure removes a departing person's authorship from sessions somebody else owns. Both also
    -- go by cascade behind their session's ownership row, which needs no grant of its own.
    EXECUTE format('GRANT INSERT, DELETE ON session_members TO %I', app_role);
    EXECUTE format('GRANT INSERT, UPDATE, DELETE ON plan_authors TO %I', app_role);
    -- `session_turn_queue` (`113_session_turn_queue.sql`) takes all three, each for one write: a
    -- sender joins the line (INSERT), a waiter refreshes its lease each time it asks for its place
    -- (UPDATE), and a ticket leaves when it runs, is withdrawn, lapses or its sender is erased
    -- (DELETE). A session's whole line also goes by cascade behind its ownership row.
    EXECUTE format('GRANT INSERT, UPDATE, DELETE ON session_turn_queue TO %I', app_role);
    -- `session_turn_remotes` and `session_turn_frames` (`121_session_turn_remotes.sql`): a replica
    -- asks the holder of a running turn to follow or stop it (INSERT), refreshes its request while
    -- it waits and the holder writes its answer onto it (UPDATE), and the request is withdrawn or
    -- swept when it ends (DELETE); the holder relays frames (INSERT) that the asker consumes by
    -- deleting them (DELETE). Both also go by cascade behind their session's ownership row.
    EXECUTE format('GRANT INSERT, UPDATE, DELETE ON session_turn_remotes TO %I', app_role);
    EXECUTE format('GRANT INSERT, DELETE ON session_turn_frames TO %I', app_role);

    -- `calculation_claims` (`125_calculation_claims.sql`): a pod claims a calculation miss before
    -- computing it (INSERT), refreshes its lease while it computes, takes a lapsed claim over and
    -- records a failure for its waiters (UPDATE), and removes the claim when the result is
    -- persisted or the work is abandoned (DELETE).
    EXECUTE format('GRANT INSERT, UPDATE, DELETE ON calculation_claims TO %I', app_role);

    -- The running-job registry and a person's project folders (`137_job_launches.sql`,
    -- `138_projects.sql`). A launch is inserted, reopened and closed in place; DELETE is the erasure
    -- of a leaver's launches (`agent/leaver.py`). Projects and placements are created, renamed,
    -- moved and removed by their owner through `/projects` and `PATCH /sessions/{id}`.
    EXECUTE format('GRANT INSERT, UPDATE, DELETE ON job_launches TO %I', app_role);

    -- Standing orders (`142_standing_orders.sql`): a chemist signs one (INSERT), the sweep spends a
    -- fire and advances the cursor, and a failed entitlement check disables it in place (UPDATE),
    -- and the owner cancels one or a leaver's orders go with them (DELETE).
    EXECUTE format('GRANT INSERT, UPDATE, DELETE ON standing_orders TO %I', app_role);
    EXECUTE format('GRANT INSERT, UPDATE, DELETE ON projects, session_placement TO %I', app_role);

    -- `budget_usage` holds all three for three distinct writes, and none of them is a retention
    -- sweep. INSERT and UPDATE are the two arms of one upsert (`api/budget_store.py::_BOOK`): a
    -- principal's first turn in a window inserts the row, every later one updates it in place,
    -- and the window's reset is an arm of that same UPDATE rather than a delete-and-reinsert —
    -- which is what keeps a concurrent booking from observing the row missing. The DELETE is
    -- offboarding's (`chemclaw.agent.leaver`), the same reason `session_owners` above holds one.
    -- `durable/retention.py` refuses this table on the clock, so offboarding is the *only* thing
    -- that ever removes a row, and the grant is that narrow by intent rather than by accident.
    EXECUTE format('GRANT INSERT, UPDATE, DELETE ON budget_usage TO %I', app_role);

    -- `request_buckets` (`122_shared_limits.sql`): a principal's first request inserts the bucket,
    -- every later one updates it in place (the two arms of `api/rate_limit_store.py::_SPEND`), and
    -- DELETE is offboarding's (`chemclaw.agent.leaver`). No retention sweep takes it: a row is one
    -- person, so the table is bounded by the people served.
    EXECUTE format('GRANT INSERT, UPDATE, DELETE ON request_buckets TO %I', app_role);

    -- `commitments` is a **mirror**, which is why it holds DELETE where the tables it used to sit
    -- beside do not. Those withhold it so a retention refusal is enforced rather than intended; a
    -- mirror's job is the opposite — to converge on a source this system does not own — and a
    -- commitment the portfolio export no longer carries has been withdrawn. Leaving the row is
    -- what loses information, because `outstanding()` then reports work nobody is doing with a
    -- freshness stamp that reads current. Nothing is destroyed that the source still holds.
    --
    -- The DELETE is `commitment_sync.sweep_withdrawn`, mark-and-sweep against
    -- `activity.info().started_time`, and it is guarded twice in code: an adapter must declare
    -- `snapshot`, and an *empty* answer never sweeps, because an export returning nothing is
    -- likelier broken than a programme with nothing committed. No shipped adapter declares it, so
    -- this privilege is granted ahead of any code that exercises it — deliberately, because the
    -- alternative is a site enabling the flag and meeting `InsufficientPrivilege` at the sweep.
    EXECUTE format('GRANT INSERT, UPDATE, DELETE ON commitments TO %I', app_role);

    -- The result outbox joins this group and exercises all three verbs: INSERT on enqueue, UPDATE
    -- to mark a row delivered or to count a failed attempt, and DELETE because retention prunes
    -- *delivered* rows. That last one is the difference between this table and the two next to it
    -- that refuse pruning: a delivered row is a receipt for something that now lives in two
    -- places, so keeping every one forever would be a third copy of every result this deployment
    -- has ever computed. A pending or failed row is never pruned - it is the only record that
    -- something has *not* been published.
    --
    -- Full DML, because the application genuinely deletes from these: the retention sweep prunes
    -- conversation history and spent mailbox rows, artifact eviction reclaims cold blobs, a turn
    -- claim is released, a subscription is removed, a preference is unset. The two document tables
    -- join them because the share index is derived from a filesystem it does not own: a file
    -- deleted from the share has to leave the index, or a chemist keeps being cited a document
    -- nobody can open.
    --
    -- `note_index` joins them on that same argument, and moved here from the insert/update list
    -- above when `reindex_notes` gained a prune (D-2026-08-25). It is derived from the Git note
    -- tree exactly as the document tables are derived from the share, and until then a note deleted
    -- from the tree left its row — and, once the dense half can live in an external store, its
    -- vector — behind forever.
    --
    -- `reaction_species` joins them one level down: an amended entry that removed a charge leaves a
    -- higher ordinal behind, and without the DELETE the label index keeps answering "this reaction
    -- used TEA" from a species the current record no longer has. `reaction_labels` itself stays in
    -- the insert/update group above — a reaction is never unrecorded, only re-recorded.
    --
    -- `ingest_rejections` is the one table whose DELETE is not a retention sweep's and not a
    -- derived index's: the ledger bounds *itself*, evicting the least recently refused row of a
    -- source inside the same transaction that writes a new one
    -- (D-2026-08-27-a-refused-record-is-a-question-somebody-will-ask). A corpus with one
    -- systematically broken field would otherwise write a row per record per run, and no sweep
    -- runs often enough to be the answer to that. The eviction is one of two DELETEs any code
    -- issues against it; the other withdraws a refusal once its record is stored
    -- (`ingest/rejections.forget_refusals`), because a row naming a record the corpus now holds is
    -- a false answer to "why is there no such record".
    EXECUTE format(
        'GRANT INSERT, UPDATE, DELETE ON '
        'session_messages, session_events, session_turns, subscriptions, user_preferences, '
        'artifact_blobs, document_files, document_chunks, note_index, tool_result_blobs, '
        'reaction_species, result_publications, ingest_rejections TO %I', app_role);

    -- The tables LangGraph creates for itself, which no migration in `infra/sql` declares and which
    -- therefore fell through every enumeration above until they were named here.
    --
    -- **Why this block has to exist, and why it is guarded.** `REVOKE ALL ON ALL TABLES` two dozen
    -- lines up is indiscriminate — it reaches these too — and `GRANT SELECT ON ALL TABLES` then
    -- hands back read and nothing else. The first install survives that because the tables do not
    -- exist yet when this file runs: the app pods create them lazily, as owner, on first turn —
    -- which is a sentence about *this* file, since it is the `GRANT CREATE ON SCHEMA public` above
    -- that makes "the app pods create them" possible at all. Before that grant existed the first
    -- install did not survive: the pods could not create them, and every turn failed. The
    -- *second* `helm upgrade` re-runs this file (`migrate-job.yaml`, every release, deliberately)
    -- with the tables present, and the REVOKE materialises an ACL that strips even the owner's own
    -- DML. Every turn then fails at its first checkpoint write, and so do `agent/leaver`'s erasure
    -- and `durable/retention`'s checkpoint sweep. It is a second-deploy outage that a first deploy
    -- cannot reveal, which is exactly why it is written down here rather than left to the REVOKE.
    --
    -- Guarded on existence rather than granted unconditionally, because a fresh database really
    -- does not have them yet and a `GRANT` on a missing table aborts the whole block. That makes
    -- this the one group whose grant lands on the *second* run — the same run that first needs it.
    --
    -- The verbs are upstream's, read off the installed distributions rather than assumed:
    -- `checkpoints`/`checkpoint_writes`/`store`/`store_vectors` upsert (`ON CONFLICT … DO UPDATE`),
    -- `checkpoint_blobs` does not (`DO NOTHING`), and the three `*_migrations` version tables are
    -- append-only ledgers `setup()` writes one row into per schema step. The DELETEs are ours:
    -- retention prunes by thread and erasure clears a departed person's turn state.
    -- `tests/test_database_privileges.py` derives the same table set from upstream and fails if this
    -- list drifts from it, in either direction.
    -- Guarded **per table**, not per `setup()` group. The tables of one group are created together
    -- in practice, so a group guard would usually do — but "usually" is the wrong standard here: a
    -- `GRANT` naming a table that does not exist raises, and a raise anywhere in this block aborts
    -- the whole reconciliation, so one interrupted `setup()` would leave *every* table in this file
    -- ungranted. The vector pair genuinely is absent on this deployment (the store is built with no
    -- `index_config`), which makes the independent guard load-bearing rather than defensive.
    --
    -- The table names are spelled literally rather than looped over, so the same regex that reads
    -- every other grant in this file reads these too.
    IF to_regclass('public.checkpoints') IS NOT NULL THEN
        EXECUTE format('GRANT INSERT, UPDATE, DELETE ON checkpoints TO %I', app_role);
    END IF;
    IF to_regclass('public.checkpoint_writes') IS NOT NULL THEN
        EXECUTE format('GRANT INSERT, UPDATE, DELETE ON checkpoint_writes TO %I', app_role);
    END IF;
    IF to_regclass('public.checkpoint_blobs') IS NOT NULL THEN
        EXECUTE format('GRANT INSERT, DELETE ON checkpoint_blobs TO %I', app_role);
    END IF;
    IF to_regclass('public.checkpoint_migrations') IS NOT NULL THEN
        EXECUTE format('GRANT INSERT ON checkpoint_migrations TO %I', app_role);
    END IF;
    IF to_regclass('public.store') IS NOT NULL THEN
        EXECUTE format('GRANT INSERT, UPDATE, DELETE ON store TO %I', app_role);
    END IF;
    IF to_regclass('public.store_migrations') IS NOT NULL THEN
        EXECUTE format('GRANT INSERT ON store_migrations TO %I', app_role);
    END IF;
    IF to_regclass('public.store_vectors') IS NOT NULL THEN
        EXECUTE format('GRANT INSERT, UPDATE, DELETE ON store_vectors TO %I', app_role);
    END IF;
    IF to_regclass('public.vector_migrations') IS NOT NULL THEN
        EXECUTE format('GRANT INSERT ON vector_migrations TO %I', app_role);
    END IF;

    -- Sequences for every table the role may INSERT into (BIGSERIAL needs USAGE on its sequence).
    -- All of them rather than a list: a sequence confers no read of any table's rows, and an
    -- enumerated list would be a third place the table set is written down.
    EXECUTE format('GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO %I', app_role);

    -- `schema_migrations` is deliberately absent from every *write* GRANT above: the ledger is
    -- the migrator's record of its own work, and a runtime credential able to write it could mark
    -- a migration applied that never ran. Measured as the role: `42501` on INSERT and on UPDATE.
    --
    -- **The read reaches it, and this sentence used to deny that.** It said "absent from every
    -- GRANT above", which is false: `GRANT SELECT ON ALL TABLES IN SCHEMA public` forty lines up
    -- names no table, so it reaches the ledger like everything else, and the test guarding the
    -- claim read the *named* GRANT statements out of this file's text and therefore could not see
    -- it. That is left as it is rather than narrowed. Read is uniform here by design, the ledger
    -- holds filenames and checksums of files that ship in the image, and the threat this paragraph
    -- describes is entirely a write. A REVOKE would be a second, special-cased posture bought with
    -- nothing. `tests/test_runtime_ddl_privilege.py` now asserts both halves against the live ACL —
    -- the refusals by attempting them as the role, the read by holding this claim to it — so the
    -- next release that disagrees has to change the assertion and this sentence together.

    -- ================= what the restatement above cannot reach =================
    --
    -- Everything up to here revokes from, and grants to, the app role **by name**, which is one of
    -- the four ACL sources Postgres consults for it. The opening paragraph's claim that this file
    -- "states the whole matrix" is true of that source and false of the other three, and the gap is
    -- not academic — measured as the role, after a full reconciliation
    -- (D-2026-09-09-a-grant-set-that-contracts-is-not-a-pre-upgrade-step):
    --
    --   role membership          UPDATE/DELETE on audit_events succeed; so does DROP TABLE
    --   a write held by PUBLIC   UPDATE audit_events succeeds
    --   default privileges       every table created between two deploys comes back widened
    --
    -- The first two retire `D-2026-08-14`'s only surviving control silently: the trail's integrity
    -- claim is that the credential writing a row cannot rewrite it, and both hand that back without
    -- changing one line above. The third re-widens future tables, which is the same hazard the
    -- REVOKE at the top of this file exists to close, arriving from the one direction it cannot see.
    --
    -- The fourth check below is this file's own doing rather than an operator's, and it is a *gap*
    -- rather than a widening: `REVOKE ALL ON ALL TABLES` is indiscriminate, so a table the app role
    -- created and owns loses even its owner's DML — the eight LangGraph tables are guarded by name
    -- a few dozen lines up for exactly that reason, and nothing guards a ninth. Measured: a ninth
    -- table installs fine, survives the deploy that creates it, and dies on the *second* one, with
    -- `S/I/U/D` going from `t,t,t,t` to `t,f,f,f`.
    --
    -- **Reported, not refused, and the line is CI fails / the deploy reports.** A raise here fails
    -- the `pre-upgrade` hook and blocks the release, and the operator whose hand-grant caused it is
    -- the one person who cannot fix it from the deploy — that trades a hazard for an outage. A
    -- refusal wants an opt-out, an opt-out wants a setting, and this file is applied as plain SQL
    -- with no settings in it. So the hard half is a test — `tests/test_runtime_ddl_privilege.py`
    -- introduces each drift and fails if the reconciliation says nothing — and this half is the one
    -- that can see a live database's hand-grants, which no test in this repository can.
    -- `chemclaw.core.grants` prints these onto the deploy log rather than leaving them in a channel
    -- psycopg swallows, because a warning with no reader is the "a control exists" claim this
    -- repository keeps deleting.
    app_oid := to_regrole(app_role)::OID;
    FOR drift IN
        SELECT format(
            'role membership: %I is a member of %I and holds every privilege that role has, '
            'including the ones this file withholds', app_role, granter.rolname)
        FROM pg_auth_members AS member_of
        JOIN pg_roles AS granter ON granter.oid = member_of.roleid
        WHERE member_of.member = app_oid
        UNION ALL
        SELECT format(
            'PUBLIC holds %s on public.%I, which no REVOKE naming a role can reach',
            entry.privilege_type, rel.relname)
        FROM pg_class AS rel
        JOIN pg_namespace AS space ON space.oid = rel.relnamespace
        CROSS JOIN LATERAL aclexplode(rel.relacl) AS entry
        WHERE space.nspname = 'public'
          AND rel.relkind = 'r'
          AND entry.grantee = 0
          AND entry.privilege_type IN ('INSERT', 'UPDATE', 'DELETE', 'TRUNCATE')
        UNION ALL
        SELECT format(
            'default privileges give %s to %s on every table created from now on, so a table a '
            'later migration adds arrives already widened',
            entry.privilege_type, coalesce(beneficiary.rolname, 'PUBLIC'))
        FROM pg_default_acl AS defaults
        CROSS JOIN LATERAL aclexplode(defaults.defaclacl) AS entry
        LEFT JOIN pg_roles AS beneficiary ON beneficiary.oid = entry.grantee
        WHERE defaults.defaclobjtype = 'r'
          AND entry.privilege_type IN ('INSERT', 'UPDATE', 'DELETE', 'TRUNCATE')
          AND (entry.grantee = 0 OR entry.grantee = app_oid)
        UNION ALL
        SELECT format(
            '%I owns public.%I and cannot write it: the blanket REVOKE above strips an owner''s own '
            'DML, and this file names no verb to hand back. It installed on the deploy that created '
            'it and fails on the next one', app_role, rel.relname)
        FROM pg_class AS rel
        JOIN pg_namespace AS space ON space.oid = rel.relnamespace
        WHERE space.nspname = 'public'
          AND rel.relkind = 'r'
          AND rel.relowner = app_oid
          AND NOT has_table_privilege(app_role, rel.oid, 'INSERT')
    LOOP
        RAISE WARNING 'grant drift: %', drift;
    END LOOP;
END
$$;

# D-2026-11-06-a-person-deletes-an-artefact-outright — the owner or the creator deletes an artefact and its revisions

**Status:** accepted · **Date:** 2026-11-06

## Context

A chemist could make, revise, pin and export an artefact but never remove one. A session holds at
most `exhibit_max_per_session`, and at the cap the only way forward was to revise something else.
Artefacts are working drafts beside the chat, not records: no route writes an `AuditEvent` for
them, and retention, an erasure and a session delete already remove them outright, revisions
cascading (115). The agent reads the session's artefacts afresh every turn (`exhibit_listing`), and
a turn whose `exhibit_refs` name one that vanished runs without it (`exhibit_turn_note`).

## Options

1. **No delete** (the state before). The cap stays a wall, and a mistaken pin stays forever.
2. **A tombstone** (`deleted_at`). Keeps the revisions for a later sweep; costs a migration, a filter
   on every read query, and a soft-delete path that would be the only one in the system.
3. **A hard delete** (taken). The header row goes and its revisions cascade, as every other removal
   of an artefact already does.

## Decision

Option 3. `DELETE /sessions/{id}/exhibits/{xid}`: 204; the session's owner or the artefact's
creator only — another member gets a 403 (they can see it exists), anybody else the unknown-id 404.
It frees its place under the cap, is pushed to the session's other tabs as `op: "deleted"`, and an
append racing it either lands first (it holds the row lock) or finds no row (`UnknownExhibit`).

## Consequences

- A transcript card that names a deleted artefact has nothing to open; the UI shows it without an
  Open button, as for any artefact the list does not hold.
- A report workflow that retries its create after a person deleted the artefact creates it again
  (create-or-return by id); a retry runs within seconds, so this is accepted.
- Held by `tests/test_exhibit_routes.py` (who may delete, the cap, the push) and
  `tests/test_exhibit_store.py` (revisions go, other sessions untouched) on both stores.

Revisit when: artefacts become records (an `AuditEvent` on their writes, or a retention rule that
keeps them) — then a tombstone is the delete that keeps what a record must.

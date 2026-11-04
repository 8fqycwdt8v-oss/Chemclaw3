# D-2026-10-28-a-fingerprint-hit-is-cited-only-if-its-record-is-held — one rule decides whether a structure hit may be cited, and a hit with no record fails it

**Status:** proposed · **Date:** 2026-10-28

## Context

A fingerprint hit becomes a citation: `similar_reactions` rewrites its id to a `reaction-<source>.<id>`
note id (`note_id_for_reaction`) for the agent to pass to `expand_note`, and the draft-time precedent
check (`agent/protocol_design_tools.py::uncited_precedent`) offers it to a design as something to
cite. `expand_note` resolves that id against `reaction_records` and refuses one that has no row.

Three readers asked "may this hit be cited?" and answered it two ways:

- the retriever (`FingerprintReactionRetriever`) asked `ReactionRecordStore.servable` — held,
  structured and not withdrawn — since #648;
- `similar_reactions` and `uncited_precedent` asked `structurally_withheld` — withdrawn or
  citation-only — and kept a hit whose record is **missing**, on the reading in
  `D-2026-09-13-a-withdrawal-is-a-fact-a-source-reports` that "an unindexed record is not a
  withdrawal".

That sentence is true of `retracted()`, the positive set of withdrawals the sync and the unfiltered
retrieval leg ask for, and it is not what is at issue here: the question for a cited hit is not "was
it withdrawn" but "can the citation be followed". The gap is real, not hypothetical: `ingest_reaction`
writes the fingerprint (`_index_structure`) before the record (`record_store.record`), so between the
two writes — or after a failed second write — the index holds a hit the record store cannot expand.
Measured before the change, with the fingerprint store holding two reactions and the record store one:
`similar_reactions` returned both ids and `uncited_precedent` offered both.

## Options

1. **Keep two rules** — the retriever demands a record, the tool and the design check tolerate its
   absence. Costs: the same fingerprint row is citable through one door and not another, and a
   design can be offered a precedent it cannot expand or have checked. Buys: a tool never hides an
   index hit because of a record-store lag.
2. **One rule, `servable`, in all three; a hit with no record is dropped like a withdrawn one.**
   `structurally_withheld` loses its last caller and is deleted. Costs: during the ingest window a
   just-indexed run is not yet a precedent, and the verdict can read "no match" for it. Buys: every
   id the tools return opens, and the rule is stated once.
3. **One rule, but report the unrecorded hit** as a new coverage field beside `unsearched`. Costs a
   new payload field on `FingerprintSearch` and a count nothing can act on, for a window that closes
   by itself on the next ingest write; `unsearched` counts citation-only records, which is a
   different fact (a record that exists and has no structure), so the existing disclosure cannot
   carry it without lying.
4. **One rule the other way** — make the retriever tolerate a missing record. Rejected: it
   re-opens the defect #648 closed (evidence naming an id `expand_note` refuses), and a `[Gx]`
   citation to nothing is worse than a missing hit.

## Decision

Option 2. A structure hit is citable when its record is held, structured and not withdrawn
(`ReactionRecordStore.servable`), in `similar_reactions`, `uncited_precedent` and the retriever
alike. A hit with no record is dropped silently, as a withdrawn or citation-only one already was; no
new field is added because the condition is transient and its only honest remedy is the ingest
finishing, whereas the persistent shapes (citation-only, withdrawn) already have their own
disclosure or are deliberately silent.

`D-2026-09-13`'s sentence stands for what it governs (`retracted()` stays the positive set of
withdrawals, and the sync and the label index are untouched); this ADR narrows only the claim that a
structure *tool* should surface a hit the record store does not hold, so that ADR is not superseded.

## Consequences

- `structurally_withheld` is removed from `ReactionRecordStore` and both implementations, with its
  SQL; `servable` is the one guard, and its docstring now names the withdrawn and citation-only
  cases too. Migration comments `111` and `135` still name the old method; migrations are immutable
  and the comment is history.
- A fingerprint with no record behind it is invisible to a chemist until its record lands. If the
  fingerprint half persists (a failed record write) nothing reports it; `reaction_fingerprints`
  rows with no `reaction_records` row are the query that would.
- Held by `tests/test_rxnfp_server.py::test_a_fingerprint_hit_with_no_record_is_not_served_as_a_precedent`
  and `tests/test_protocol_design_tools.py::test_a_hit_with_no_record_is_not_offered_as_uncited_precedent`,
  each watched failing against the old guard; the Postgres form of `servable` is
  `tests/test_ord_citation_tier.py`.

Revisit when: a chemist-visible case appears of an indexed run reported as "no precedent" because its
record write lagged, or a periodic check finds `reaction_fingerprints` rows with no `reaction_records`
row; then the unrecorded count belongs in the coverage disclosure (option 3) or ingest should write
the record first.

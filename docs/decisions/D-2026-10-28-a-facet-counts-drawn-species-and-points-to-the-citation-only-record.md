# D-2026-10-28-a-facet-counts-drawn-species-and-points-to-the-citation-only-record — a facet answer counts the label index, names the citation-only records that draw the species, and says they are not in the count

**Status:** draft · **Date:** 2026-10-28 · Decided by the agent under the owner's authorisation to
decide an open `BACKLOG.md` row; the owner confirms or reverses it. Closes the row *"A citation-only
record is pointed to by a facet answer, never counted in it"*.

## Context

`D-2026-09-27-a-reaction-without-a-structure-is-citable-not-searchable` keeps a record whose source
named a species without its structure (`RecordTier.CITATION_ONLY`) out of every fingerprint,
molecule and label row, even for the species it does draw. The row asked whether a *facet* on a drawn
species — `substrate_precedent`, `workup_precedent`, the conditions tools — is the structure search
that exclusion covers, or a question the tier should join through a label row with no derivation.

Checked against `main`: the pointing half is already built. Every rxnfp facet tool carries
`CorpusCoverage.unsearched` (`connectors/rxnfp/server/tools.py::_disclosed`), which counts the
non-withdrawn citation-only records (`ReactionRecordStore.citation_only`, over `infra/sql/114`'s
partial index), text-matches the query against their drawn species, and names up to five by
citation id for `expand_note`. A label row follows its entry: `ingest_reaction` writes none for the
tier and withholds an amended entry's old one (`infra/sql/135`). Two defects remained, both in what a
reader meets first. With one labelled hit and one citation-only run drawing the same structure,
`coverage.verdict` opened *"COMPLETE: all 1 matching reaction(s) … totals over the structured
records"* and only then said a run sat outside — the order `FingerprintSearch.verdict` had already
reversed for this reason — and nowhere said the named run is in none of the answer's counts.

`record_phase` cannot take a citation-only reaction as it stands: it reads
`reaction.reaction_smiles()`, which raises `StructureNotGiven` on the tier by design, and it writes
one `SpeciesLabel` per `compounds()` entry, each with a SMILES.

## Options

1. **A facet is a property of a drawn species, and the citation-only record stays citable only; a
   facet answer points to the records that draw the queried species and says they are not counted.**
   Nothing new is indexed. Costs: a chemist asking "which ligands for Suzuki" gets the count over
   structured runs plus *"N citation-only record(s) outside"*, and must open the named ones.
   Buys: every number in an answer means exactly one thing (a count over the label index).
2. **Count it through a label row with no derivation** (`record_phase` accepting the tier: a partial
   `record_smiles`, name-only species with `smiles` NULL, `derived_role` NULL). Costs: `SpeciesLabel`
   and the species table gain a species that is not a structure; the labeller derives atom mapping
   and a named reaction from `record_smiles`, so a partial reaction turns that into inference
   (`D-2026-09-27` step 4); every facet that filters on a derived field (`species_roles`,
   `named_reaction`, `product_functional_group`, the frequency report) silently excludes the row
   while the denominator counts it. A chemist would read *"COMPLETE: all N"* for a number that omits
   exactly the runs the tier holds, which is the belief the answer must not create. Needs a
   `reaction_labels` DDL change and its verdict and skill text behind the live model-text evaluation,
   which cannot run without a gateway.
3. **Say nothing** (the state before `114`): the label index's own "COMPLETE" is read as the ELN.
   Measured on the 2026-10-02 lane to produce "no in-house data" with a run on file.

## Decision

**Option 1.** A facet is asked of drawn species with a derivation, and the citation-only tier has
neither, so it is outside the facet by what it is, not by an omission to repair. What a chemist sees:

- *No record outside:* unchanged.
- *Records outside, none drawing the query* (or the question names no structure, as in
  `reagent_frequency`): the label-index verdict, then a *"NOT SEARCHED: N citation-only ELN
  record(s)"* clause saying none is counted and the check is text only.
- *A record outside draws the query:* that clause now **leads** `CorpusCoverage.verdict` and says the
  named records are *"pointed to, NOT counted: no hit, count or frequency in this answer includes
  them"*, with their citation ids and `expand_note`; the `COMPLETE`/`PARTIAL` sentence follows.

Built: `CorpusCoverage.verdict` orders the clause first when `giving_query` is non-zero (the
`FingerprintSearch.verdict` rule), and `CitationOnlyRecords.verdict` adds the *pointed to, NOT
counted* sentence, which also reaches the molecule and reaction similarity tools. Held by
`tests/test_ord_citation_tier.py::test_a_labelled_hit_beside_a_cited_record_says_the_cited_one_is_not_counted`
(failed before: the verdict opened with `COMPLETE`).

## Consequences

- The sentences are result text, not a tool docstring, prompt block or `SKILL.md`, so
  `schema/model-text/inventory.json` does not move. They are still read by the model; no live
  evaluation of this wording has run (no gateway credential). `skills/reaction-search/SKILL.md` is
  unchanged for the same reason and already tells the model to read `unsearched` and `verdict`.
- The role of a pointed-to record is not checked: `substrate_precedent(role="ligand")` names a
  citation-only run that draws the structure in any role. The clause says it lists the structure as
  drawn and that a text check can miss spellings; it does not claim the role.
- No DDL, no ingest change, no new row in any index.

Revisit when: `science/labels/records.py::SpeciesLabel.smiles` can carry a species without a
structure (option 2's precondition) and a gateway credential exists for `make model-text-eval`, or a
chemist's question needs a role or conditions frequency over the tier that opening its named records
cannot answer.

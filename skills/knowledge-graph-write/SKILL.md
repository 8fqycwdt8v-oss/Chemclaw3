---
name: knowledge-graph-write
description: >-
  Judgment for turning a finding into a knowledge-graph note — choosing its type,
  id, and links — and recording it, knowing nobody will review it before it is read.
tools:
  - record_knowledge_note
  - record_confirmed_answer
  - suggest_next_experiment
requires:
  - record_knowledge_note
---

# Knowledge-graph write

Holds the *judgment* for adding to the knowledge graph. The capability is
`kg.record.record_note`; this skill decides *what* note to write and *how* to relate it.

**Nothing checks it after you.** A recorded note is readable by the next person immediately, so the
judgment below is the only judgment applied. Write what the evidence carries and no more.

## When to write a note

Write one when a result is worth remembering and citing later: a job result, a
confirmed relationship, a campaign narrative, a distilled playbook. Do not write a
note for a transient intermediate — those live in the calculation store, not the
graph.

## Shaping the note

- **type**: the smallest accurate kind — `compound`, `reaction`, `job-result`,
  `campaign`, `optimization-campaign`, `playbook`, `report`, `failure-mode`,
  `interaction`. For anything you are proposing be *run* rather than reporting as
  done — a set of conditions for an untried substrate, the next step in a series,
  a batch from `suggest_next_experiment` — the kind is type `experiment-proposal`:
  one type for one decision, whatever produced it. Nobody approves it; the chemist
  meets it as evidence, and the type is what tells them they are reading something
  to run rather than something that was run. It must cite the evidence it rests on.
  Eval cases are *not* graph notes — they live under `eval_case_dir`, outside the
  graph (D-014).
- **id**: stable, human-readable, unique (e.g. `reaction-suzuki-<substrate>`);
  the id is how other notes link to this one, so it should not change.
- **links**: connect the note to what it relates to with `[[wikilinks]]` in the
  body — precursors, products, the campaign it belongs to, the source experiment.
  Links are the graph's value; a note with no links is nearly invisible.
- Set `confidence` and `valid_from`/`valid_to` honestly; record the `source`.

## Recording

Every `created_by: agent` note goes through **`record_note`**, which writes it into the graph and
commits it — no branch, no review, readable at once
(`D-2026-09-05-the-gate-follows-behaviour-not-knowledge`).

What the provenance stamp buys is that a reader can tell your note from a curated one, and what
`contradicts`/`supersede` buy is that a wrong one can be corrected in place of being prevented.
Neither is a reason to write loosely: state the claim the evidence supports, cite it, and set
`confidence` honestly — an overconfident agent note is now served to the next chemist as-is.

# D-2026-10-28-a-superseded-epoch-row-is-marked-superseded-in-the-sink — a result published before an epoch bump is marked `superseded`, not given an epoch column

**Status:** draft · **Date:** 2026-10-28

## Context

`CALCULATION_EPOCH` is folded into `params_hash`, so a bump re-addresses every calculation: the
successor of a row is a different `calc_ref`. `backfill_cached` already withholds a cached row whose
recorded epoch is not the current one (`find` does the same: such a row is wrong, not old). But a
row published live before the bump is already in the result store, and it stays there beside its
successor with `calculation.status = 'valid'`: `dialect.rows_for` wrote the literal `"valid"` and
nothing ever wrote `superseded` or `invalidated`, though the shipped DDL documents all three. A
consumer filtering on `status = 'valid'` read the wrong row as current.

The successor cannot be found from the old row. The old `calc_ref` is
`calc_type@calc_version:input_hash:params_hash` and `params_hash` hashes the epoch together with the
parameters, so "same input, other `params_hash`" also matches a legitimately different
parameterisation that is still current. What does name the old row exactly is the cache: its
`calculation_results.key` is the outbox `calc_ref`, and its `epoch` column records the epoch the row
was written under (empty for rows written before migration 090, which proves nothing and is not
touched, as `find` does).

## Options

1. **Carry the epoch on `ResultRecord` and as a `calculation.epoch` column.** A contract and DDL
   change on every site's store (additive and nullable, but a new migration at each site and a
   `CONTRACT_VERSION` or schema-lag decision), and it still does not answer the consumer's
   question: a store holding `epoch = '1'` and `epoch = '2'` does not say which is current, because
   the constant lives in this repository's source, so every consumer must be told it and told
   when it moves. Old rows would stay empty and unreadable as either.
2. **Mark the old row `superseded` when its successor is published.** Needs the successor to find
   the predecessor, which cannot be derived (see Context); matching on the other columns would
   supersede a current row of a different parameterisation. Rejected as incorrect.
3. **Mark the old row `superseded` from the cache's recorded epoch, using the column that already
   exists.** `ResultRecord` gains `status: "valid" | "superseded"` (default `valid`);
   `dialect.rows_for` writes it; `backfill.mark_superseded` sets `status = "superseded"` on every
   queued or delivered outbox document whose cache row records an epoch other than the current one
   and returns it to the queue, so the sink upserts the one changed column. Run by the same
   backfill (CLI and `republish_calculations` job) that already withholds those rows. No DDL.

## Decision

Option 3. It is the only one that makes a consumer unable to read a superseded row as current
without knowing this repository's epoch: the existing, documented `status` column says it. Option 1
moves the question to the consumer; option 2 cannot be made correct. The blast radius is one record
field, one dialect line and one outbox update; sites need no migration and `CONTRACT_VERSION` stays
3 (an added field changes no published field's meaning, and the outbox identity is not touched
because the existing document is updated in place).

## Consequences

- The flag is applied when the backfill runs, so it is one operator or job step after the deploy
  that bumps the epoch (runbook, "After a `CALCULATION_EPOCH` bump"); until then the old rows read
  `valid`. A row cached before migration 090 is never flagged. Composites (`job_records`) carry no
  epoch; their `calculation_input` edges lead to the flagged parts.
- Rollback: a queued document carrying `status` is refused by the previous release
  (`extra="forbid"`), so a rollback with flagged rows still pending dead-letters them for
  `--requeue` once the release is forward again. Documents queued before this change validate
  (the field defaults to `valid`).
- Re-delivery is bounded by the number of superseded rows, once; a second pass flags nothing.
- Held by `tests/test_publish_end_to_end.py::test_a_calculation_published_before_an_epoch_bump_is_not_current_in_the_sink`
  (delivered, still-queued, current and unrecorded rows against a real store) and the two
  `status` tests in `tests/test_publish_dialect.py`.
- `invalidated` stays unwritten; a writer for it is a separate decision.

Revisit when: a consumer must tell which epoch a row was written under, rather than whether it is
still current, or a sink cannot accept a re-delivered row's changed column.

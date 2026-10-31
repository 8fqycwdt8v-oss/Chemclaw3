# D-2026-10-28-the-default-prompt-does-not-name-find-calculations — a prompt line for the molecule-level "already computed" read changed no tool call

**Status:** proposed · **Date:** 2026-10-28

## Context

The research-loop block names `find_past_jobs` (what the system has already run, by job) but never
`find_calculations` (what it already knows about one molecule, whatever job produced it); only the
`evidence` and `computation` profiles name it. The backlog row asked for one sentence in the default
block, shipped behind a live arm.

Measured on the deployed four-repo lane, agent `deepseek/deepseek-v4-flash` through OpenRouter,
the seven probes whose `expects_tools` include `find_calculations` (an-20, an-26, gr-21, gr-22,
kn-23, rp-07, rp-08), three repeats per arm, 21 turns each, no judge (the metric is mechanical: did
the turn call the tool):

| arm | turns that called `find_calculations` | per probe (3 repeats) |
| --- | ---: | --- |
| control (shipped prompt) | 9 / 21 | an-20 3, kn-23 2, rp-08 3, gr-22 1, the other three 0 |
| candidate (one new gated block after the research loop) | 9 / 21 | an-20 3, kn-23 3, rp-08 3, the other four 0 |

All 42 turns answered. The candidate was a block of about 230 characters, added to every request on a surface that binds
`find_calculations`.

## Options

1. **Add the sentence to the default research-loop block.** Costs about 230 characters on every request and a
   model-text evaluation; measured here to change no call.
2. **Leave the default prompt as it is (taken).** The tool's own description already says when to use
   it, and the three probes that call it do so with or without the line.
3. **Add it to more profiles.** Not tested; the profiles that name it are the ones built around
   computation, which is where the tool fits.

## Decision

Option 2. The sentence does not move behaviour on this model, so it does not clear the bar in
`D-2026-10-08-model-facing-text-changes-ship-behind-an-evaluation`: a batch ships only when it is not
worse, and a prefix that grows for no measured gain is worse on cost.

## Consequences

Nothing changes in the shipped text. The four probes that never call the tool (an-26, gr-21, gr-22
mostly, rp-07) are the open question: they may be answered correctly from other tools, which the
tool-selection metric cannot distinguish from a miss.

Revisit when: the production model differs from `deepseek-v4-flash` (re-run the seven probes with
`make live-probes ARGS="--no-judge --only an-20,an-26,gr-21,gr-22,kn-23,rp-07,rp-08"` against it), or
a graded run shows those four probes served worse than a peer that did call the tool.

---
name: autoresearch
description: >
  Run an autoresearch campaign: workers propose code changes inside an approved scope and budget,
  a pinned independent evaluator scores each submission, and the runner records every decision in
  an append-only ledger. Use when the user asks to start, run, inspect or recover a campaign.
---

# Autoresearch

Invoke with `/autoresearch:autoresearch [campaign or question]`, or the host's equivalent.

This skill is a stub. The worker and operator protocol lands with the runner; until then the
commands answer `not_implemented`.

Run the CLI through the `autoresearch` launcher in `scripts/` beside this file (it is also on
`PATH` where the plugin's `bin/` is). `autoresearch --help` lists the commands. Every command
that touches a campaign needs a workspace outside the target checkout: `--workspace PATH` or
`AUTORESEARCH_WORKSPACE`.

## The four standing rules

1. Work within the approved scope and budget.
2. Score an identifiable submission with an independent, pinned evaluator.
3. Promote only when the declared comparison and correctness checks pass.
4. Persist the evidence and decision before announcing a winner.

The runner enforces each rule in code; the full protocol and the operator procedures follow in a
later release.

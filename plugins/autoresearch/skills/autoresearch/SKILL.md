---
name: autoresearch
description: >
  Run an autoresearch optimization campaign: workers propose code changes inside an approved scope
  and budget, a pinned independent evaluator scores each submission, and the runner records every
  decision in an append-only ledger. Use when the user asks to optimize a metric with agent
  experiments, or to start, run, inspect, recover, report on or retro a campaign, or when you run
  as a campaign worker (`AUTORESEARCH_ATTEMPT` is set).
---

# Autoresearch

Invoke with `/autoresearch:autoresearch [campaign or question]`, or the host's equivalent.

## The launcher

Call the CLI as `autoresearch`. Where the host puts the plugin's `bin/` on `PATH`, that name
resolves; otherwise run the launcher beside this file, `scripts/autoresearch`, by its absolute
path. Inside an attempt use `"$AUTORESEARCH_BIN"`. Never search plugin caches for it.
`autoresearch --help` lists the commands; each prints one JSON object and exits non-zero on a
refusal.

Every command except `pointer` and `optimizer-random` needs a workspace outside the target checkout:
`--workspace PATH` or `AUTORESEARCH_WORKSPACE`. It holds the ledgers, evidence and git worktrees.

## The four standing rules

The runner enforces each rule in code; you do not re-check it by hand.

1. **Work within the approved scope and budget.** `autoresearch submit` rejects a change outside
   `mutable_paths` or touching protected files (exit 5); `autoresearch attempt` refuses an attempt
   the budget cannot admit (exit 7), and `autoresearch run` admits one only within the budget: it
   stops with `idle`, or closes the campaign as `budget_exhausted`.
2. **Score an identifiable submission with an independent, pinned evaluator.** `submit` pins the
   exact commit; `autoresearch evaluate` runs the profile frozen at `autoresearch init` in a clean
   evaluator worktree.
3. **Promote only when the declared comparison and correctness checks pass.** The decision step of
   `evaluate`, `run` and `autoresearch poll` promotes only a valid, checked gain above the minimum;
   ties and inconclusive results keep the incumbent.
4. **Persist the evidence and decision before announcing a winner.** Decisions are in the ledger
   before any output; `autoresearch report` reads only recorded decisions, and
   `autoresearch recover` rebuilds the same leader after a crash.

## Which role you are

If `AUTORESEARCH_ATTEMPT` is set you are a **worker**: follow the worker flow and never call an
operator command (they refuse with `operator_in_attempt`). Otherwise you are the **operator**.

The operator/worker split guards against mistakes; it is not a security boundary. A worker with a
shell runs as the operator's OS user, so it can unset `AUTORESEARCH_ATTEMPT` and call operator
commands, write the campaign ledger, evidence and artifacts in the workspace, and set git
configuration that the target checkout shares with its worktrees. Use a container or a separate OS
user when you need an enforced boundary.

## Worker flow

You run in the worktree the runner assigned; its packet gives the objective, checkpoint, scope,
evaluator and budget.

1. `"$AUTORESEARCH_BIN" status`: your attempt, the leader and your budget.
2. Edit only the allowed paths and commit. `"$AUTORESEARCH_BIN" dev-score [--workload NAME]`
   scores the working tree on development inputs; it is feedback, not a result.
3. `"$AUTORESEARCH_BIN" submit --hypothesis "<why it should help>"` submits the committed `HEAD`
   (`--commit REV` for another commit, `--artifact PATH` for a declared file). A clean exit of your
   session is not a submission.
4. Stuck on a question only the operator can answer:
   `"$AUTORESEARCH_BIN" ask --question "<question>"`, then stop.

## Operator flow

Load [references/operator.md](references/operator.md) before the first campaign: it has contract
and profile examples, budgets, policies, the command backend, segments, retros, recovery and host
notes.

1. `autoresearch init --contract PATH --repo PATH` freezes the contract and runs the baseline.
2. `autoresearch run --campaign C` runs workers until a stop reason;
   `autoresearch status --campaign C` shows progress.
3. `autoresearch pause`, `autoresearch resume` and `autoresearch cancel` (each `--campaign C`)
   steer it; `autoresearch answer --campaign C --branch B --text TEXT` answers a blocked branch.
4. `autoresearch attempt --campaign C` opens an interactive attempt; `--close ATTEMPT` ends it.
5. `autoresearch poll` advances evaluations on a command backend.
6. `autoresearch resume --campaign C --new-segment` re-establishes the baseline after the
   evaluator, workload or environment changed.
7. `autoresearch evaluate --campaign C --final` runs the leader once on the held-out inputs.
8. `autoresearch report --campaign C --format markdown` reports; `autoresearch compare` compares
   closed campaigns; `autoresearch retro --profile NAME` runs a retrospective pass.
9. `autoresearch recover --campaign C` after a crash; `autoresearch pointer` prints the section to
   paste into the target repository's instruction file.

Announce a result only from `report` or `status`, never from a worker's claim.

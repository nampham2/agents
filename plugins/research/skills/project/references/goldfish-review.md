# Goldfish review

A Goldfish is a fresh agent with no history; it reads one target, writes nothing.
Self-review never counts.

Each gate needs a current round: `spec` before the requirements confirmation; `planning` before
the planning confirmation; `design` before the first code task; `diff` on a recorded repository
worktree, before release and merge records and, per target, closure. Edit before closing; a later
edit stales the round.

1. Run `workflow <project-dir> goldfish`, `operation: open`, with `target` (`diff` adds
   `worktree`, its recorded path) and `stages`. Keep `round`, `token`, `reviewed`; report_paths
   names one reviews/ file per stage. From round 5 (8 for diff) an advisory asks about
   accepted-residual: ask the user (lightweight: standing consent).
2. Start one fresh agent per reviewer with isolated context; [task-workers.md](task-workers.md).
   Give each [goldfish-personas.md](goldfish-personas.md) whole, its persona, absolute paths to
   the target and its links; a diff brief carries the diff text. Write each returned report to its
   report_paths file. Write each rule once; fuzz first.
3. Stages: [review-risk.md](review-risk.md), which also holds the policy 0 to 2 rules.
4. Triage each finding: `FIX`, `CONTEST` (cite evidence it could read), `ESCALATE` (the
   user decides) or `DECLINE` (Nits only). Never contest a comprehension gap or change a severity.
   Commit fixes before a diff round closes.
5. Ask the user only about `ESCALATE` items and open Blockers/Majors.
6. `operation: close` with `tokens` `{"reviews/goldfish_NN": token}`, `reports`, `findings`, and a
   `confirmation` for contested or escalated Blockers/Majors. A fixed Blocker (spec, planning) or
   Blocker or Major (design, diff) gives `reaudit-required`; `open` again: the one re-audit closes
   `accepted-residual` (needs `confirmation`) if it reports one. A `commit` round is pinned:
   fixed Blockers or Majors need an `artifact`.
7. No fresh agent: `operation: waive` with `reason` and `confirmation`; waive or close first;
   editorial edits add `reuses` ([durability.md](durability.md)). Risk `low` keeps one reviewer.
8. Lightweight rules: [lightweight.md](lightweight.md).

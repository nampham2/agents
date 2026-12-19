# Goldfish review

A Goldfish is a fresh agent: it reads one target, writes nothing; self-review never
counts.

Each gate needs a current round: `spec` before the requirements confirmation, `planning` before
planning's, `design` before the first code task, `diff` on a recorded repository worktree before
release and merge records and, per target, closure. Edit before closing; a later edit stales it. At
policy 8 one round reviews spec and planning (open it for `planning`), design is on request, diff
unchanged; below 8, one round per target.

1. Run `workflow <project-dir> goldfish`, `operation: open`, with `target` (`diff` adds `worktree`,
   recorded path) and `stages`. Keep `round`, `token`, `reviewed`; report_paths names a file per
   stage. Round 5 (8 for diff) advises asking about accepted-residual (lightweight: standing
   consent).
2. Start one fresh agent per reviewer with isolated context; [task-workers.md](task-workers.md).
   Give each [goldfish-personas.md](goldfish-personas.md) whole, its persona, absolute paths to the
   target and links; a diff brief carries the diff text. Write each report to its report_paths
   file. Write each rule once; fuzz first.
3. Stages and the policy 0 to 2 rules: [review-risk.md](review-risk.md).
4. Triage each finding `FIX`, `CONTEST` (cite readable evidence), `ESCALATE` (user decides) or
   `DECLINE` (Nits only); never contest a comprehension gap or change a severity. Commit fixes
   before a diff round closes.
5. Ask the user only about `ESCALATE` items and open Blockers/Majors.
6. `operation: close` with `tokens` `{"reviews/goldfish_NN": token}`, `reports`, `findings`, and a
   `confirmation` for contested or escalated Blockers/Majors. A fixed Blocker (spec, planning) or
   Blocker/Major (design, diff) gives `reaudit-required`; reopening closes `accepted-residual`
   (needs `confirmation`) if the re-audit reports one. A pinned `commit` round's fixed
   Blockers/Majors need an `artifact`: the reviewed commit counts.
7. No fresh agent: `operation: waive` with `reason` and `confirmation`; waive or close first;
   editorial edits add `reuses` ([durability.md](durability.md)). Risk `low`: one reviewer.
8. Lightweight rules: [lightweight.md](lightweight.md).

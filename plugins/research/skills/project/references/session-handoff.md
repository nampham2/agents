# Checkpoints and fresh sessions

Use this to write a checkpoint or to recover from a handoff or interruption. One coordinator
writes at a time; a note neither launches a replacement nor transfers ownership.

## When a checkpoint is written

`handoff.md` is written on demand, never refreshed per save. Write one when stopping with a
`stop_reason` ([stopping.md](stopping.md)), under context pressure, on user request, or when a
prohibition or uncertain effect must outlive the session. `task finish --start-next` and closure
write one themselves. The file may be absent: `context` hands out `"handoff": "missing"`, and
that token lets a checkpoint create it. `resume` then builds `continue` and `move_detail` from
`project.json` and the records.

Requirements confirmation, planning agreement, task planning, execution milestones and delivery
review are checkpoints of the work, not stops. Restart only on user request or `context-pressure`.

## How

Use [`workflow checkpoint`](automation.md) with the handoff token and continuation fields (the
list is in automation.md); it returns a resume prompt. A free-text note needs `import_legacy:
true`. Keep the note short (about 600 words), link owning records instead of copying them, and
treat derived tokens as hints, not proof of freshness. A companion brief names the handoff path
and token, and carries a `Valid until` instant or an invalidation condition; on expiry or a
changed token discard it and reload the handoff. On closing, replace the brief with a closure
notice; do not copy task counts or mutable remote claims.

The note never omits unresolved ownership or essential constraints, and holds: date, reason,
session state, phase, revision, spec/design tokens, agreement/review ID; next action with file
pointers; open decisions, pending confirmation, superseded direction, unfinished reconciliation;
partial outputs, branch/commit, dirty-path ownership; worker/command handles and states,
authorization and receipt pointers, uncertain effects (or none); prior-lesson assessments and
pending staging/checks (or none/unavailable).

Before replacing a handoff or brief, preserve consequential superseded claims and corrections in
owning records with sources. With no recoverable history, keep a dated snapshot of the old note
and report any preservation failure. Never assume version control, and never initialize a
repository or commit to one for this.

## Claims

- For each mutable external fact, put provenance beside it: target, observed result, time with
  timezone, evidence pointer and the read-only command that re-checks it. Git cannot show a PR's
  state, and a receipt cannot show service health.
- Mark an unchecked or contradicted claim `UNVERIFIED` inline with the re-check and the work it
  blocks, for example `PR #5: UNVERIFIED; re-check gh pr view 5 --json state before relying on it`.
  Replace it with the result, time and pointer once checked.
- Put prohibitions, or a statement of none, in `do_not`: each with its reason, the observable
  condition that shows a violation, and what lifts it. A passing check grants no permission.
- Before yielding, check each claim for provenance or `UNVERIFIED`, each verifier for branch
  evidence or an explicit gap, and each prohibition for an observable guard. `rg -n 'UNVERIFIED'
  <paths>` finds pending re-checks; zero hits do not prove the claims true.
- Start `next` with `workflow <absolute-project-dir> resume -` and `{}` on stdin, then list the
  external re-checks the action needs.

## Handing over a verifier

State the command, its exit meanings (including pending) and the observed status; link the
script version, inputs and exercised branches. Say which path is unexercised (`UNVERIFIED: exit-0
path unexercised; only pending exit 3 observed`). A shortened test neither satisfies the real
window nor authorizes a gated action. A traceback, missing dependency or malformed output is a
checker fault with no verdict on the subject. Keep gated actions blocked until a valid pass and
the authorization both exist.

## Prepare and yield

1. Finish a small in-flight operation or preserve partial outputs and the next step.
2. Settle launched workers and commands: observe completion, or stop and confirm termination, before
   transferring write scope. Check `execution_active`; a missing handle or stale heartbeat does not
   prove termination. Active legacy ownership needs [legacy-executor.md](legacy-executor.md).
3. Save owning records and evidence first. During alignment save drafts and open questions;
   invent no agreement. Preserve consequential superseded claims in owning records.
4. Run `context <project-dir> --validate`; resolve errors or name the blocker. A `handoff_banner`
   means the note predates the state: trust `project.json` and checkpoint again.
5. Checkpoint. Mark `Session state: ready for handoff` only after validation and ownership are
   resolved, else `blocked`. If saving fails, report unsaved essentials and handles.
6. Give the project path, restart reason, blockers and this prompt, then end the turn:

   ```text
   Use the project skill to resume <absolute-project-dir> in this fresh session.
   Checkpoint: revision <N>, handoff SHA-256 <token>.
   Next: <one action or recovery blocker>.
   ```

The user opens the replacement session; if they continue here, recheck the checkpoint.

## Resume

Check a brief's expiry and token first. Start with [`workflow resume`](automation-context.md),
following pagination; with no note, read
`project.json` and the records. Inspect freshness, target changes and ownership even when tokens
match, and re-check consequential external claims; `UNVERIFIED` claims block dependent work.
For a stale or unreadable note, reconcile from records, decisions and evidence, and repair it.

Complete pending [change reconciliation](execution-changes.md) before affected execution. Missing
or draft agreement returns to its alignment step; resume interrupted interviews. Resolve native
and legacy ownership before conflicting writes; a new conversation does not terminate old
commands, and no receipt is not proof of no effect. Report discrepancies and the next action,
mark the note `working`, and continue.

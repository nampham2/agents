# Changes during execution

Use full reconciliation when feedback invalidates assignments, inputs, dependencies, authorization,
acceptance criteria or agreement, including during delivery review.

## Routine corrections

When those remain valid, apply the correction directly. Settle a worker before changing its files;
save rationale/recovery context in task findings, then rerun affected acceptance checks. No change
identifier, impact map, lesson search, task blocking or intermediate handoff is required. Refresh
the
live note at the next material checkpoint. For terminal tasks, add a new correction ID; never
rewrite
history. Reopen a delivery review as pending if its acceptance no longer covers the result. Starting
from REVIEW returns the project to EXECUTING.

## Full reconciliation

Reopen requirements/design agreement only for material scope, outcome, interface, constraint or
architecture changes. A clear user decision settles that choice; ask only about unresolved
consequences or a revised proposal not yet agreed. Preserve unaffected decisions and work.

## Contain and record the change

Stop dispatching affected tasks or accepting results against their old assignment. Identify live
workers and commands that may write affected outputs or consume invalidated inputs. Use
[task-workers.md](task-workers.md) to settle native workers and
[legacy-executor.md](legacy-executor.md) for legacy executor ownership. Observe completion or
request
a stop and confirm termination before replacing assignments or taking over files. Retain partial
outputs and actual results for assessment; completion under the old assignment is not acceptance
under the new one. Unknown ownership blocks conflicting work; unaffected work continues only when
its inputs, outputs and decisions are independent.

As soon as guarded writes are available, append a dated decision recording the feedback, its source
and qualifications, what it supersedes and what is undecided. Give a consequential change a short
identifier such as C1. Record a proposal as pending, not approved. If executor ownership prevents
saving, resolve it first and keep unsaved essentials in the response; never bypass guards.

Do not refresh `handoff.md` per step; checkpoint if stopping
([session-handoff.md](session-handoff.md)).
A mid-reconciliation checkpoint names the pending change, work that must not resume, known activity
and the next step. A `waiting` or `blocked` label does not pause tasks.

## Assess the impact and agreement

Trace the change through the specification, design, dependencies and actual artifacts, downstream
consumers included. Record a concise impact map in the decision/task notes: affected task IDs,
outputs, workers, evidence/reviews, authorization and disposition. Inspect partial changes before
deciding what to reuse.

Reassess adopted lessons affected by the new direction
([memory-operations.md](memory-operations.md)),
and search where existing lessons no longer cover it. Do not carry a lesson forward just because the
handoff listed it. Preserve unaffected assessments.

Update specification sections; retain previous decisions and append the correction. For a material
design change follow [planning-review.md](planning-review.md): create the revised draft, link its
review identifier, explain consequences and confirm the proposal before replanning or implementing.
Revisit only unresolved branches of [grill.md](grill.md). Approval of the former design is not
approval of a different one.

Block affected nonterminal tasks with the real reason while they await agreement, affected
downstream tasks included; keep independent work available. Use project `BLOCKED` only when the
whole project cannot progress, with at least one genuinely `BLOCKED` task and no `RUNNING` tasks.
Reopening alignment does not permit an illegal `EXECUTING -> ALIGNING` transition; retain the phase
when only part of the work is affected. For a whole-project return use `EXECUTING/REVIEW -> BLOCKED
-> ALIGNING` when the guards hold. If only completed tasks exist, retain the phase and record the
agreement still needed; do not invent blocked tasks.

## Reconcile the plan

After applicable agreement, reconcile affected tasks together with revision-checked updates. Record
which old assignment each replacement supersedes. Apply these rules:

| Existing work | Disposition |
| --- | --- |
| Unstarted task, same outcome | Update its scope, criteria, checks, rooted outputs and dependencies. |
| Running task, same outcome | Settle its worker/commands, inspect partial work, revise the assignment and resume only after reconciliation. |
| Nonterminal task whose outcome is withdrawn or replaced | Mark `SKIPPED` with the real reason; add a new task ID for a different outcome. Preserve its notes and outputs. |
| `DONE` or `SKIPPED` task | Keep the entire task record immutable. Add correction/replacement tasks for changed deliverables or discovered defects. |
| Downstream consumer | Update nonterminal dependencies to the revised prerequisite; add correction tasks for affected completed consumers. |

Never delete or reuse task IDs. A `RUNNING` or `DONE` task's dependencies must be `DONE`; `SKIPPED`
is not satisfied. A stopped task gaining an unfinished prerequisite stays `BLOCKED` or becomes
`TODO`, never `RUNNING`. Clear `block_reason`/`skip_reason` on leaving those statuses. Rewire
dependencies to the correction task, not the obsolete `DONE` one. Check for cycles and reconcile the
whole chain.

Review effect kind, scope, destination and authorization per changed assignment. Carry permission
forward only while it covers the action. Record new explicit authorization from actual user
instructions; otherwise leave it pending. Existing external effects and receipts remain facts:
inspect uncertain outcomes before retrying. A change of direction authorizes no deletion, rollback
or new external action. If the objective becomes a different project, use the successor guidance in
[maintenance.md](maintenance.md).

## Reconcile verification and resume

Preserve actual evidence, including former passes. Note which checks no longer establish success. On
nonterminal tasks, remove inapplicable references from the current acceptance evidence while keeping
the original log. Terminal history stays unchanged; correction tasks own new checks. Never erase
failures or relabel an old pass.

Revise criteria and commands with the plan. Rerun affected checks; reuse prior evidence only when
its scope and outputs still apply. Reopen a delivery review as `pending` if its acceptance no longer
covers the deliverable. Planning agreement and delivery review remain separate gates.

Resuming from `REVIEW`, `task ... start` moves to `EXECUTING` and preserves review state; with
`update`, include `status: EXECUTING`. Run `context <project-dir> --validate` after reconciliation.
Semantic impact and evidence applicability still need agent assessment; a valid workspace cannot
prove the direction has propagated. Issue workers updated assignments, constraints and revision;
never let a stale assignment resume.

Checkpoint if stopping, after the records and plan are saved. Include the change identifier, new and
superseded direction, task dispositions, preserved partial work, obsolete evidence and new checks,
pending agreement/authorization, worker states, revision/tokens and the exact next action. Link the
impact map. A handoff before reconciliation finishes names the remaining steps and prohibited stale
actions.

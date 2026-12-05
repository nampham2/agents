# Lightweight mode

Read this when `options.mode` is `lightweight`, or when the prompt that starts or instructs the run
asks for it. Lightweight runs a project from `start` to `DONE` with no user stop. The opt-in prompt
is the one user record, and every record that would need the user's words cites it. Normal mode
keeps its stops. Personas: [worker-personas.md](worker-personas.md). Refusal texts:
[refusals.md](refusals.md).

## Mode and opt-in

`options.mode` takes `normal` (the default) or `lightweight` at policy 7. It is the one string
option. The tool refuses `options.automated` at policy 7 and offers no automated mode. Lightweight
needs `coordinator` on.

Turn it on with the prompt that opted in, quoted verbatim:

```sh
research-project start --create --mode lightweight --opt-in-text "<prompt>"
```

Give both flags or neither. `start` without `--create` resumes a project and opts it in.
Mid-project, in any phase, send `workflow settings` with `options` `{"mode": "lightweight"}` and
`opt_in_text`. A policy-6 project moves to policy 7 first, with the prompt as its words. A project
below policy 6 cannot opt in.

The tool stores the prompt as `opt_in`: `id` (`optin-<n>`), `text`, `sha256`, `recorded_at` and
`revision`. It sets `review_risk` to `standard` and quotes the prompt in a dated decision of
`spec.md`. The same prompt again replays and writes nothing. A different or later prompt that
arrives with an old `expected_revision` after an opt-in record exists gets a stale-revision
conflict, not a migration refusal. The tool refuses blank text, `<!--` and a line that starts with
`#`.

A later prompt turns it off: `options.mode` `normal` with the user's words. Earlier records stay
valid. A turn-on through `settings` needs a new `opt_in_text`: the user's words alone do not
re-enable an old opt-in. From that revision each gate needs the user's words again. A final gate in
progress stops at its next user stop. `migrate-policy --to 7` turns `automated` into `mode` `normal`
and grants no consent.

### Trust rule

The CLI cannot tell a prompt the host sent from text you wrote. Never write an opt-in yourself.
Quote only, verbatim, the prompt that started or instructed the run. The `sha256` catches an
accidental edit, not a forgery. The spec stores the prompt, so senders keep secrets out of it. A
replayed prompt after a turn-off writes a new opt-in, because the CLI cannot tell host text from
agent text. The host must not resume a run with the prompt after a user turned lightweight off.

## Standing consent

Where a gate needs the user's words, send `{"standing": "<opt-in id>"}` and no `source` or
`response`. The forms:

- A nested `confirmation`: `{"standing": "optin-1"}`.
- `confirm`: a top-level `standing`.
- `authorize`: `"source": {"standing": "optin-1"}` inside `authorization`.
- `follow-up --agreement standing:<opt-in id>`: the tool stores a citation, not words.

The tool checks that lightweight is on and the opt-in is unchanged. It stores `source`
`standing:<id>`. Never write a `standing:` source yourself: the tool refuses it. In a `settings`
confirmation the standing form may only set mode `lightweight`. A turn-off needs the user's words. A
standing `gates` waiver is refused except `no-repository`: you approve commands but cannot waive
gates. Standing consent is not the review fallback of [review-risk.md](review-risk.md) nor the
standing answer of `decide`. `local_only` exemptions cannot occur at policy 7. The tool refuses a
new one at policy 2 and above.

## Before the project

1. Use the root of `$RESEARCH_WORKSPACE`, else the one root that `find-roots` reports, else end the
   run `blocked`.
2. One look-alike on the same repository resumes; any other match starts a new project. The new
   project lists the candidates it acknowledged.
3. Pick 1 to 5 tags from `suggest-tags`.
4. A duplicate refusal resumes the existing project.

## Stops removed and stops that stay

Lightweight removes these stops. Each record that follows cites the opt-in.

- Alignment: no grill rounds. Record the requirements, planning and alignment confirmations with
  standing consent. Choose the delivery target and the tags yourself.
- Execution: worktree, gate approval and re-approval, external and destructive authorization,
  replan, task-accept, task-change, scope change, retarget, `accept_dirty`, cancel, maintenance.
- Closure: version bump, merge, worktree keep, project commit, project-close.

`cancel` and `maintenance` still carry `confirmation: {"standing": "<opt-in id>"}`.

The tool sees no seed commit, push, draft MR, project commit or `git fetch`. Run each yourself. The
record that follows it cites the opt-in.

These stops stay:

- Worktree `remove` stays refused. Keep every worktree: record `close` with decision `keep` and
  standing consent.
- The final diff review is never waived.
- A host with no fresh agents ends the run `blocked` at the first need for one, the spec round
  included. Name the fix command.
- If `gh` or `glab` is not logged in, end the run `blocked` with the fix command.

On `context-pressure` write the checkpoint and the resume prompt; the automation agent opens the
next session. See [stopping.md](stopping.md).

## Decisions

At policy 7, `workflow decide` takes `by` `agent` and the kinds `task-change`, `replan`,
`task-accept` and `project-close`. Send 1 to 20 `evidence` pointers, a `confidence` from 0 to 1 and
a `proposer`. It takes no assessor: you rate your own confidence. Each record is a `decision` that
cites the opt-in. Normal mode records none, and its choices behave as with `automated` off. The
replan, task-change and project-close gates read the records since the last turn-off. `task-accept`
binds no gate ([modes.md](modes.md)).

## Reviews

Review risk stays `standard`, so every round is `combined`
([goldfish-review.md](goldfish-review.md)). Close each round with standing consent.

- Under standing consent every Blocker and Major is `FIX`. The tool refuses `CONTEST` and
  `ESCALATE` on one. A `Nit` may be `DECLINE`.
- Spec and planning: one combined round and at most one re-audit each. Only a Blocker forces a
  re-audit of the spec or planning. A Blocker that the re-audit still reports closes
  `accepted-residual`.
- Design: write `artifacts/architecture.md` yourself. The design round is exempt: waive it with a
  reason and standing consent. See [design-document.md](design-document.md).
- The tool refuses a waiver of the spec, planning or diff review. It refuses it with words or
  without.
- No Goldfish round and no assessor runs during execution.
- A round open at turn-on closes under the rules in force at its close.
- The final diff round is combined and has at most 3 rounds: the first and 2 re-audits. After round
  3 an open Blocker or Major closes `accepted-residual` and the project merges.
- The advisory at round 5 (8 for diff) is answered by standing consent. Stop at
  `accepted-residual` and record why.

After `finalize`, run `follow-up --agreement standing:<opt-in id>` once. One follow-up project per
source carries every residual. It stays in `ALIGNING`, and nobody starts it. Decline the reflection
follow-up items: list them in the handover and write no `Follow-up` bullets. The tool carries those
bullets into the follow-up project ([tags-and-follow-up.md](tags-and-follow-up.md)).

## Dangerous actions

Run a dangerous action with no stop. Classify it first. Record each dangerous action with
`workflow dangerous`: `category`, `action`, `evidence` (one pointer) and `undo` (the steps). `id`
and `expected_revision` are common request fields.

- Categories: `delete-outside-worktree`, `history-rewrite`, `worktree-remove`, `production-write`,
  `publish-external`, `money-or-credentials` and `scope`.
- `worktree-remove` is a ledger category that cannot occur in lightweight: remove is refused. It
  exists for the record.
- The tool refuses a blank `undo`, an unknown `category`, marker text and an unresolved pointer.
- Record scope widening with `workflow dangerous`, category `scope`, before the work starts: no tool
  event sees it.
- Cancel only when the objective is impossible or superseded. `cancel` needs a `scope` entry of the
  ledger and its `dangerous_id`.

The ledger is advisory and self-reported. `accept_dirty`, `retarget` and `maintenance` under
standing consent write no entry. `cancel` needs any earlier `scope` entry.

`finalize` renders the ledger as `## Dangerous actions` in the handover and returns it as
`dangerous_actions`. Do not write that field yourself.

## Execution, CI and delivery

- Each code task pushes at its end. The CI read replaces the spec's single push and `wait` record:
  `workflow wait` needs a `BLOCKED` task.
- At each `task finish` record `gh pr checks` (or `glab ci status`) with `record-evidence`, then
  start the next ready task. Only the merge waits for green CI. A red run adds a fix task. Targets
  `local` and `research` are never pushed.
- Gates run at `changed` scope for each task ([gates.md](gates.md)). Run the changed-scope tests of
  each task, and the full run before the merge and before project-close. A policy 7 project needs a
  passing `full` gate run on the current tree before a merge record and before it becomes `DONE`
  (R-GATE1 to R-GATE4). This holds in both modes, new normal-mode projects too. The final gate is
  not a plan-level verify task.
- Closure sequence. The version bump belongs to the last code task. Run `gate-run` at `full` after
  the bump and before `gh pr merge`: the merge record gate blocks only the record, so the full run
  comes before the host merge. Then record the merge. A trailing non-code task that changes the tree
  needs a new code task for a full run: `gate-run` refuses non-code tasks.
- Set the delivery target to `release` when the repository's `AGENTS.md` or `CLAUDE.md` requires a
  release record, else `merged` with a remote, else `local`. For `release`, bump the version as the
  repository requires and record the release.
- Merge each MR after green CI. Merge with the repository default method, read from its recent
  merges, else `squash`.
- Normal-mode batching and the merge quote: [grill.md](grill.md), [worktrees.md](worktrees.md) and
  [pull-requests.md](pull-requests.md).

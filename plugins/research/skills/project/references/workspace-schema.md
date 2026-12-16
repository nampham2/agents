# Workspace schema v4

Consult this reference for migration, unusual state repairs, and exact field/transition rules.
Routine work uses `context` and `update`; see [commands.md](commands.md). This describes the stored
format, not a requirement to read the schema or use every optional feature on each session.

## Authority and writers

`project.json` is the only authoritative source for project and task status. Markdown files contain
specification, evidence, reviews, and notes but must not duplicate canonical statuses.

One coordinator is the sole writer of `project.json`, shared Markdown records, `INDEX.md`,
`MEMORY.md`, and `POSTMORTEMS.md`. Workers own only assigned non-overlapping paths and return
results to the coordinator; see [task-workers.md](task-workers.md).
State updates use guarded task/update operations or `research-project commit` with an expected
revision; direct edits are unsupported.

`INDEX.md` is a deterministic cache generated from canonical state. A stale index is an error at
close but does not supersede `project.json`. `MEMORY.md` and `POSTMORTEMS.md` are generated the same
way and carry the same rule; see [Workspace root files](#workspace-root-files).

## Canonical v4 state

Every listed field is required except `predecessor`, `worktrees`, `tags` and the v4-only task
`reads`, `started_at` and `finished_at`
declaration:

```json
{
  "schema_version": 4,
  "project": "2026-08-28-001",
  "title": "Short project title",
  "status": "ALIGNING",
  "created": "2026-08-28T10:00:00+02:00",
  "updated": "2026-08-28T10:00:00+02:00",
  "working_directory": "/absolute/path/to/target",
  "revision": 0,
  "current_tasks": [],
  "review": {
    "cycle": 0,
    "required": false,
    "status": "not_required",
    "evidence": []
  },
  "cancellation_reason": null,
  "execution": {
    "protocol_version": 1,
    "coordinator_run": null,
    "ownership_generation": 0,
    "attempts": {}
  },
  "predecessor": "2026-08-20-001",
  "tags": ["research-plugin", "dashboard"],
  "worktrees": [
    {
      "repository": "/absolute/path/to/main-checkout",
      "path": "/absolute/path/to/main-checkout.worktrees/2026-08-28-001",
      "branch": "npham/2026-08-28-001-short-slug",
      "base_commit": "eefe8d1105560e2418d7620d5f670c2bc36d9975",
      "kind": "created",
      "role": "target",
      "status": "active",
      "recorded_at": "2026-08-28T10:05:00+02:00",
      "confirmation": {"source": "user reply 2026-08-28", "response": "yes, that path"},
      "closure": null
    }
  ],
  "tasks": [
    {
      "id": "T01",
      "name": "Produce the first deliverable",
      "status": "TODO",
      "depends_on": [],
      "reads": ["relative/path/to/input"],
      "outputs": [
        {
          "root": "target",
          "path": "relative/path/to/output",
          "required": true
        }
      ],
      "success_criteria": "Observable definition of done",
      "verification": "Command, inspection, or review that demonstrates success",
      "evidence": [],
      "effect": {
        "kind": "local_write",
        "description": "Create the requested repository file"
      },
      "authorization": {
        "required": false,
        "status": "not_required",
        "scope": null,
        "source": null,
        "authorized_at": null
      },
      "receipts": [],
      "skip_reason": null,
      "block_reason": null
    }
  ]
}
```

Unknown fields are rejected so misspellings cannot silently disable a guarantee. Timestamps must be
timezone-aware ISO-8601 values. `working_directory` must be an existing absolute directory.

`tags` is an optional v4 list of 1 to 5 distinct strings, each lowercase words joined by single
hyphens and at most 24 characters. Validation checks the form and the maximum and never requires the
field, so a project from before tags stays valid; a v3 project is closed to it. `init` and `start
--create` need 1 to 5 tags, and `tag` is the only later way to change them: see
[tags-and-follow-up.md](tags-and-follow-up.md). A launcher older than 0.37.0 rejects a project that
has `tags` and names a newer plugin as the likely cause.

`policy_version` (0 to 7) and `delivery_target` (`research`, `local`, `pr`, `merged` or
`release`) are optional v4 fields that only `workflow confirm` (kind `alignment`), `workflow
retarget` and `migrate-policy` write; `update` refuses them. Absent `policy_version` derives from
`created`: 0 before `DELIVERY_GATES_FROM`, 1 on or after it; a present one wins, and an invalid one
reads as 1. Policy 2 needs a `delivery_target` once the project leaves `ALIGNING`, and policies 0
and 1 carry none. `delivery_rules(state)` in `workspace_lib.py` is the one function every delivery
check reads. A launcher older than 0.38.0 rejects a project that has either field. Policy 3 adds
the review rules, policy 4 the durable task fields below, policy 5 the packet fields
`spec_refs` and `decision_refs`, policy 6 the mode options and fields below and policy 7 the
string option `mode`, `opt_in` and `dangerous_actions`. A new project starts at policy 7. A
launcher that predates policy 7 reads it as invalid, so update both hosts together. No command
moves a project to policy 4, 5 or 6. `migrate-policy --to 7` moves a policy-6 project to policy 7,
and the user's words are its consent (a lightweight opt-in supplies them).

`predecessor` names the project this one continues, and nothing checks that it exists. A follow-up
sets it to its finished source, and its `briefing.md` starts with `Follow-up of: <source-id>`; that
first line, not `predecessor` alone, is what marks a follow-up. A maintenance ancestor is named the
same way with no such line. See [tags-and-follow-up.md](tags-and-follow-up.md).

`revision` is a non-negative integer changed only by transactional commit. `current_tasks` is always
an array and must equal the set of tasks in `RUNNING` state.

The v4-only `execution` object is retained for compatibility with existing projects.
`protocol_version` is a positive integer; `ownership_generation` is a non-negative integer.
Fresh projects have no coordinator or attempts and create no execution store. An existing
non-null `coordinator_run` or non-empty `attempts` blocks writes: see
[legacy-executor.md](legacy-executor.md). Removing the engine does not release its old ownership.

At policy 4 every task also carries `block_generation` (times it entered BLOCKED; a `task block`
on a BLOCKED task counts too) and `assignment_counter` (times it entered RUNNING or had its name,
depends_on, outputs, success_criteria, verification, effect or reads edited). Both are
non-negative integers written by the tool; a patch that names either is refused, and below policy 4
the validator rejects them. A `research-wait` line then carries the task's `generation`, and a
`research-worker` line carries `attempt_id` and `counter`; a wait without `generation` is skipped
with a warning.

A v4 task of a project created on or after `GATES_ENFORCED_FROM` also carries `started_at`, set by
the first `task start` (a restart after `BLOCKED` keeps it), and `finished_at`, set by `task
finish`; `--start-next` stamps the successor and `--backfill` sets `finished_at` only, because both
of its commits happen at once. Both are timezone-aware ISO-8601, `finished_at` belongs only to a
`DONE` task and is never earlier than `started_at`. The task graph prefers them to evidence stamps.
A launcher older than the release that introduced them rejects a task that carries them and names a
newer plugin as the likely cause, which is why projects created earlier never gain one.

In a project that carries task stamps (schema v4 and created on or after
`GATES_ENFORCED_FROM`) a task entering `RUNNING` also carries `start_bases`, the assignment's
base: a list, sorted by `path`, of one object per recorded worktree the task writes in,
`{path, commit, changed}`. `path` is the worktree's absolute path, `commit` the commit it was at
when the assignment started, and `changed` the sorted unique paths Git reported changed there at
that moment. `task start` writes it on every assignment, and so do the other start paths (a
`--start-next` successor and a patch that sets the task `RUNNING`), so a resumed task is judged
from where it resumed. The write-scope check reads the entry for its worktree only when the task
carries `started_at` (a backfill records no start stamp, so its base is ignored): a path in
`changed` is not an outside write while that commit is the base in use, and a refusal names the
owning task.

`assignment_started_at` is the older form of the same idea, kept as a fallback: a timestamp
written with `assignment_counter` when a task entering `RUNNING` already carries `started_at`.
A project that never gained `started_at` never gains it either. The write-scope check reads
`start_bases` first (ignoring a `commit` no longer in the history), then `assignment_started_at`
(the newest commit at or before it), then `started_at`, then `gates.base_commit`; a malformed
value is ignored, never an error. A launcher older than the release that introduced either field
rejects a task that carries it.

At policy 5 a task also carries `spec_refs` (the exact `###` heading text under `## Current
specification`, at least one while the task is not `DONE` or `SKIPPED`) and `decision_refs` (IDs of
`research-entry` markers in `spec.md`); both are lists of unique strings, and an edit to either
bumps `assignment_counter`. Below policy 5 the validator rejects both. A reference that resolves to
nothing, or a heading that appears twice, is an error when the task is written and in `validate`;
a `DONE` or `SKIPPED` task is never checked. `context --worker --task` builds the packet from them.

A `research-worker` line of an `intent` event may carry `packet_sha256`, the SHA-256 of the
referenced spec sections (each stripped of trailing whitespace, joined by a blank line); it is
policy 5 only and 64 lowercase hex characters.

At policy 6 `options` has `coordinator` (default on) and `automated` (default off) and refuses
`delegating`; see [modes.md](modes.md). A `DONE` task may carry `replan`, an object with
`statement` (`none` or `changed`) and `reason` (one line, at most 200 characters), written by
`task finish`; `update` refuses it. The project has two optional fields. `automated_decisions` is
a list, in record order, of the records `workflow decide` writes: `id`, `kind`, `subject`,
`options`, `choice`, `evidence`, `confidence`, `proposer`, `assessor`, `round`, `outcome`,
`recorded`, `confirmation`, `revision`, `judged` and `automated_off`. `mode_counters` is
`{"automated_off": n, "reopens": m}`, raised by `settings` and `maintenance`; absent reads as
zero. The worker packet has the key `persona`: the absolute path of the coding worker persona for
a code task, else null.

At policy 7 `options` has `coordinator`, and `mode` (`normal` or `lightweight`, default `normal`),
and refuses `automated` and `delegating`. `migrate-policy --to 7` deletes `automated` and writes
`mode` `normal`; it carries no consent. `opt_in` is `{id, text, sha256, recorded_at, revision}`
and `lightweight` needs it and `coordinator`; [lightweight.md](lightweight.md) says how it is
written. `dangerous_actions` is a list of `{id, category, action, evidence, undo, recorded_at,
revision, standing}` written by `workflow dangerous`, and `finalize` renders it. A record that
cites the opt-in has `source` `standing:<id>`. An approved gate command may carry `scope`,
`accepts_paths` and `tests_dir` ([gates.md](gates.md)); a gate run record may carry `scope` and
`selected`. `mode_counters.automated_off` counts the turn-offs of lightweight at policy 7.

The optional v4 task `reads` list remains accepted for compatibility and input documentation;
it no longer controls automatic dispatch. At policy 5 it also names paths whose content a recorded
check fingerprints. Schema-v3 task objects remain unchanged.


## Project lifecycle

Project statuses are `ALIGNING`, `PLANNING`, `EXECUTING`, `REVIEW`, `BLOCKED`, `DONE`, and
`CANCELLED`.

At the skill level, `ALIGNING` includes mandatory requirements grill and iterative planning
review. Requirements, plan, edge cases, and effort are revisited until agent and user agree;
record the agreement and finalize the required workspace `planning.md` before task planning.
This uses specification and decision records, not a new JSON state or the delivery `review` field.
Validation warns, and never errors, when a `PLANNING`, `EXECUTING`, or `REVIEW` project has no
`planning.md`, none with a recognisable `Status: draft` or `Status: agreed` line, or one still a
draft. `BLOCKED` is reachable from `ALIGNING` and is not checked; `DONE` and `CANCELLED` stay quiet
so history remains valid. The CLI cannot verify conversational agreement. See
[planning-review.md](planning-review.md) for the document contract and resume behavior.

Allowed transitions are:

```text
ALIGNING  → ALIGNING | PLANNING | BLOCKED | CANCELLED
PLANNING  → PLANNING | EXECUTING | BLOCKED | CANCELLED
EXECUTING → EXECUTING | REVIEW | DONE | BLOCKED | CANCELLED
REVIEW    → REVIEW | EXECUTING | DONE | BLOCKED | CANCELLED
BLOCKED   → BLOCKED | ALIGNING | PLANNING | EXECUTING | CANCELLED
DONE      → DONE | PLANNING
CANCELLED → CANCELLED
```

`EXECUTING → DONE` is valid only when no review checkpoint is required. Reopening maintenance work
uses `DONE → PLANNING`; terminal historical tasks remain immutable and new tasks receive new IDs.

State coherence rules:

- `ALIGNING`, `PLANNING`, `REVIEW`, `BLOCKED`, `DONE`, and `CANCELLED` have no running tasks.
- `BLOCKED` contains at least one blocked task.
- `CANCELLED` has a non-empty `cancellation_reason` and no running tasks.
- Other statuses have a null `cancellation_reason`.
- `DONE` satisfies every completion invariant below.

### The alignment gate for new projects

A project created on or after `GATES_ENFORCED_FROM` (the release date of the release that shipped
the gate; the constant lives in `workspace_lib.py`) may not move from `ALIGNING` or `BLOCKED` to
`PLANNING` or `EXECUTING` until three facts are on record: the seven `### Current specification`
sections are filled, `planning.md` declares `Status: agreed`, and `workflow confirm` recorded
both a requirements and a planning confirmation whose review identifier appears in
`planning.md`. The refusal names each missing fact and the command that records it. Projects
created before the cutoff keep the warnings they always had, so no existing project changes shape
and no older launcher is locked out by the gate itself. Only that transition is gated: a reopen
(`DONE` to `PLANNING`) and a design revision reopened as a draft while executing go through.

What the gate proves is that the tool's confirmation path ran for the proposal the documents now
hold. It cannot prove the user agreed: the response text is the agent's, and `edit` can still write
a status by hand. That is why several independent facts are required rather than one.

## Task lifecycle and dependencies

Task statuses are `TODO`, `RUNNING`, `DONE`, `BLOCKED`, and `SKIPPED`.

```text
TODO    → TODO | RUNNING | BLOCKED | SKIPPED
RUNNING → RUNNING | TODO | DONE | BLOCKED | SKIPPED
BLOCKED → BLOCKED | TODO | RUNNING | SKIPPED
DONE    → DONE
SKIPPED → SKIPPED
```

Task IDs are unique and never reused. Dependencies reference existing task IDs, contain no
duplicates or cycles, and are hard prerequisites: every dependency of a `RUNNING` or `DONE` task
must be `DONE`. A skipped dependency is not satisfied; replan or skip downstream tasks explicitly.

Every task has non-empty `name`, `success_criteria`, and `verification` strings, even before it
starts. `BLOCKED` requires `block_reason`; `SKIPPED` requires `skip_reason`. Those fields are null
in other states.

Terminal tasks are immutable. When historical evidence is false, append a dated correction task and
decision rather than rewriting completed task history.

## Rooted outputs and evidence

Local paths are always relative, cannot contain `..`, and are rooted explicitly:

- `workspace`: relative to the project directory;
- `workspace_root`: relative to the directory holding every project — the parent of the project
  directory. Shared records belong to no single project: `INDEX.md`, `MEMORY.md`,
  `POSTMORTEMS.md`, and the topic files under `memory/` live there, and a task that rewrites one
  declares it under this root
  instead of misdeclaring it as `workspace` or leaving it undeclared. `memory-staging.md` belongs
  to its project and is declared under `workspace`, exactly like `evidence.md`;
- `target`: relative to `working_directory`;
- a recorded worktree `name`: relative to that entry's `path` (see [Recorded
  worktrees](#recorded-worktrees)). It is how a task declares work in a repository the project
  works in but does not target, and a non-prose file under it is a code output exactly as under
  `target`. A write under a recorded name owes no merge request: that name is not the delivery
  target;
- `external`: a valid HTTP(S) URL with a host or a non-empty durable identifier prefixed by
  `receipt:`, `deployment:`, `message:`, `purchase:`, `publish:`, or `commit:`. The prefix set is
  closed so a mistyped one is refused rather than accepted; `commit:<sha>` exists because landing a
  change is a delivery whose durable identifier is the commit SHA. Anything else, such as
  `bpages:<id>` or a bare page id, is refused with `invalid external reference` and this rule.
  Record a published page by its URL (`https://host/path`), or a delivery without one as
  `receipt:<id>`.

Outputs use:

```json
{"root": "target", "path": "src/example.py", "required": true}
```

Required local outputs of `DONE` tasks must exist under the selected root. Resolution rejects paths
and symlinks that escape that root.

Evidence references use:

```json
{"root": "workspace", "path": "evidence.md", "anchor": "T01"}
```

`anchor` is a non-empty string or null. Local evidence files referenced by `DONE` tasks must exist.
Every `DONE` task has at least one evidence reference. Keep evidence concise; link large logs
instead of embedding them.

## Recorded worktrees

`worktrees` (v3 and v4, optional) lists one entry per repository the project works in, written only
by `workflow <project-dir> worktree`, which reads Git before recording. `kind` is `created` (the
agent ran `git worktree add` after the user confirmed path and branch), `existing` (the target
already was a linked worktree) or `none` (the target is not a repository; `repository`, `branch`
and `base_commit` are null). `role` is `target` for the one entry that owns `working_directory` or
`additional` for further repositories. `name` (optional) makes the entry a reference root: an
output or evidence reference whose `root` is that name resolves against the entry's `path`. It is
lowercase letters, digits and hyphens, at most 64 characters, unique across the entries, never one
of `workspace`, `workspace_root`, `target` or `external`, and refused on a `kind: none` entry,
which has no repository and so could never be a code root, or on the `target` entry, whose
repository the built-in `target` word already names. It is given when the worktree is
recorded and never changes; a second record of the same path is refused first. `status` moves from
`active` to `kept` or `removed` through a `close` operation whose `closure` object stores `decision`
(`keep`, `accept_dirty`, `remove`), the `dirty` status lines observed at that moment, `observed_at`,
and the user's quoted `source` and `response`. A `keep` decision requires an empty snapshot. While a
`target` worktree stands, `working_directory` equals its `path` or a subdirectory of it; once
removed it falls back to `repository`. `finalize` refuses an `active` repository worktree or a
kept-clean one that is dirty again; a missing directory warns. A `working_directory` below the
repository records as the same subdirectory of `path`, which must exist there. Removal restores it
under `repository` when present. Gates pick the worktree by changes, then role.

Delivery records are optional fields of an entry, written only by the `pull_request`, `alpha`,
`release` and `merge` operations of `workflow <project-dir> worktree`:

- `pull_request`: `host` (`github` or `gitlab`), `url`, `number`, `recorded_at`. The URL host equals
  the host of the `origin` remote. `pr_exemption` (`reason` `no_remote` or `local_only`, `source`,
  `response`) replaces it: `no_remote` for a repository with no remote, `local_only` for a project
  that is never pushed (recorded only at policy 0 and 1; policy 2 uses target `local`, and an
  existing `local_only` entry stays valid). A local entry needs neither a `pull_request` nor a
  `pr_exemption`.
- `version_line`: `files` (`path`, `style` `pep440` or `semver`), `base` (plain `X.Y.Z`), `alpha`,
  `history` (`alpha`, `base`, `recorded_at`, `reason`), `release` (null or `version`, `recorded_at`)
  and `base_moves` (`from`, `to`, `reason`, `recorded_at`). A release on a worktree with no alpha
  record starts a release-only line: `alpha` is null, `history` is empty and `release` is set.
  While the base stays, `alpha` rises.
  When the base moves, through an `alpha` record or a `release` record with `base_moved`, the
  number restarts at 1; the validator checks that each change of base in `history` restarts at 1
  and has a `base_moves` entry. A history item without `base` was recorded before items carried
  one: such an item only has to rise. Each file holds `X.Y.ZaN` (`pep440`) or `X.Y.Z-alpha.N`
  (`semver`). `release` equals `base` and no file keeps an alpha spelling.
  `version_exemption` (`reason`, `source`, `response`; records before 0.30.0 have no `reason`)
  replaces the line for a repository with no version or a change that needs none. A `release`
  with `replaces_exemption` true moves it to `version_exemption_replaced` (`reason`, `source`,
  `response` from the exemption; `replaced_at`, `replaced_source`, `replaced_response` from the
  release); the entry then holds the release line and no `version_exemption`.
- Occupied base: when a base first appears or moves, the tool reads local Git refs and the
  workspace and refuses a base that is at or below the newest version released on main (version
  files at `origin/HEAD`, `origin/main` or `origin/master`, and version tags), or that another
  source holds: a live project's unmerged `version_line` for the same repository, another
  `origin/*` branch, another local worktree or local branch. It excludes this project's own
  record, branch and worktree, reads `0.30.0a3` and `0.30.0-alpha.3` as `0.30.0`, names each
  occupier and suggests the patch above the highest version seen. With no `origin` it skips the
  main and remote sources and says so in `notes`; `notes` also reports origin refs last fetched
  over a day ago. An `origin` with no default branch ref refuses, because main cannot be read.
- `merge`: `state` (`merged` or `declined`), `method` (`squash`, `merge`, `rebase`; null if
  declined), `evidence`, `source`, `response`, `recorded_at`, and an optional `merged_head` (the
  reviewed branch head: a full lowercase hex commit, 40 or 64 digits, only on a merged record).
  An optional `merged_commit` is the host merge commit in the same shape (for a squash merge, the
  commit on main); `merged_head` stays the reviewed head the gate compares. An optional
  `fix_commits` lists the commits after the reviewed head (non-empty, full hex, needs
  `merged_head`); a gated merge checks them by ancestry, other targets store them unchecked. A
  `pull_request` or a `local_only` `pr_exemption` can hold a merge record under any target.
  `merged` needs the release
  when a `version_line` exists. A merged record is final. `close` with `remove` needs a merged
  record when a `pull_request` exists, and a merged or declined record when a `local_only` exemption
  exists.
- `readiness` result key `merge_requirements`: one object per active repository worktree that
  awaits a merge, with `worktree` (the path), `release` (`required`, `recorded`), `merged_head`
  (`format`, `branch_head`) and `diff_round` (`owed`, `errors` from the merge gate).

The delivery gates follow `delivery_rules`. At policy 1 (created at or after `DELIVERY_GATES_FROM`)
and for targets `pr`, `merged` and `release`, `task start` refuses a task with `target` outputs
while the active target worktree lacks an MR or exemption; an alpha line is optional. Target
`research` refuses such a task always. `finalize`, `close` and an update to DONE refuse a worktree
with no MR or exemption (`pr`, `merged`, `release`, policy 1), no merge decision for its MR or
`local_only` exemption (`merged`, `release`, policy 1), or no release record or version exemption
(`release`, policy 1). Target `local` and `research` demand only the keep/remove decision. Policy 0
demands none of these at `finalize` or `close`; removing a worktree that has an MR still needs its
merged record, at every policy before 2 and under `merged` and `release`.

## Effects and authorization

Every task classifies its effect:

- `none`: read-only or reasoning work; `description` is null;
- `local_write`: reversible work within the requested target; description is required;
- `destructive`: deletion, overwrite, irreversible mutation, or similarly risky local action;
- `external`: publishing, deployment, messages, purchases, or mutations outside the local target.

Authorization has this shape:

```json
{
  "required": true,
  "status": "explicit",
  "scope": "Deploy release 42 to the staging service",
  "source": "User message dated 2026-08-28",
  "authorized_at": "2026-08-28T14:30:00+02:00"
}
```

Statuses are `not_required`, `pending`, `explicit`, `denied`, and `deferred`. Destructive and
external effects always set `required: true`. A required task cannot be `RUNNING` or `DONE` unless
status is `explicit` with non-empty scope, source, and timezone-aware timestamp. Non-required
authorization uses `not_required` and null source/timestamp.

Authorization is task- and action-specific. It does not carry across reopened work, replacement
tasks, or repeated delivery.

A completed external task also has at least one receipt:

```json
{
  "kind": "deployment",
  "value": "deployment:release-42",
  "destination": "staging/eu-west",
  "timestamp": "2026-08-28T14:35:00+02:00"
}
```

All receipt fields are non-empty and the timestamp is timezone-aware. General evidence is not a
substitute for the receipt.

## Review state

Project review contains:

- `cycle`: non-negative integer matching sequential `reviews/review_NN.md` files;
- `required`: whether successful closure depends on acceptance;
- `status`: `not_required`, `pending`, `accepted`, or `recorded`;
- `evidence`: rooted references to review or acceptance records.

`accepted` records a required checkpoint. `recorded` preserves a review imported from an older
schema without claiming acceptance. Both require a positive cycle and evidence. When review is
required, a project cannot close until status is `accepted`.

Every cycle from 1 through the current cycle has a non-empty, sanitized review file. Update the
current specification for all accepted requirement changes.

## Briefing, specification, and evidence files

`briefing.md` records the briefing step: what the user asked for, and what checking it established.
It is optional. `init --briefing` writes these five `##` sections as a skeleton:

```markdown
# Project title — briefing

## Stated requirements
## Verified facts
## Corrected assumptions
## Background
## Open questions for grill
```

Each skeleton body is one line beginning `_Not yet written`, which is how a briefing nobody has
written is distinguishable from one that is deliberately brief. From the moment a project leaves
`ALIGNING`, validation warns once per section it cannot find and once per section still holding only
that placeholder. Reworded headings are tolerated by a recogniser per section, as with the
specification headings.

These are warnings and never errors, at close as well as during execution, and a missing
`briefing.md` produces neither: the file postdates every project created before the briefing step,
so requiring it would invalidate valid history and block reopening a closed project for maintenance.
`briefing.md` is not in the list of files required non-empty at close.

The briefing is append-only in spirit: when the grill interview contradicts a fact it verified, the
correction is recorded as a dated decision in `spec.md` rather than by rewriting the briefing. Grill
reads it and does not write it.

`planning.md` records the plan the user agreed to before task planning. It is read whole with
`read <project-dir> planning` and replaced whole with `edit <project-dir> planning` under
the same content-token guard as `reflection.md`; resume context lists its token beside the other
documents. Its status line (`Status: draft` or `Status: agreed`) is what validation reads. Like the
briefing it warns and never errors, and it is not in the list of files required non-empty at close.

Legacy note: a project begun before the split keeps this document as a root `architecture.md`. The
tools read it as the planning document when no `planning.md` exists; `planning.md` wins when both
do, with a warning, and a project created after `PLANNING_SPLIT_FROM` that keeps only the root file
is told to rename it. Older markers read `kind=architecture` and still count as planning.

`artifacts/architecture.md` is the living design of a project that writes code, written by its
first task and Goldfish-reviewed before code starts ([design-document.md](design-document.md)).
Read it with `read <project-dir> architecture`; replace it whole with
`edit <project-dir> architecture`. In a
legacy layout those two refuse and point to `planning`. For a project created after
`PLANNING_SPLIT_FROM`, with a `PLANNING`, `EXECUTING` or `REVIEW` status and a code task, validation
warns when it is missing, lacks a section its `Profiles:` line requires, or lacks an
`Implementation status` row for a `DONE` code task. It is not required at close.

`handoff.md` is an on-demand continuation note, absent until a checkpoint,
`finish --start-next` or closure writes it. Read
and replace it with `read ... handoff` and guarded `edit ... handoff`; validated context exposes its
presence and content token without loading the body. It works with v3 and v4 without migration and
is not a closure requirement. Its recorded revision, source tokens, ownership observations and next
action are agent-authored data, not enforced state or authorization. Saving it neither changes
`project.json` nor releases executor ownership. Its session-state label is prose, not a lock or a
project status. Existing projects without it remain valid. Follow
[durable-context.md](durable-context.md) during work and [session-handoff.md](session-handoff.md)
when yielding to a fresh session.

`spec.md` has two non-empty sections:

```markdown
# Project title

## Current specification

The authoritative objective, audience, scope, constraints, assumptions, success criteria,
deliverables, and authorization state.

## Decision history

- YYYY-MM-DD — Decision or accepted change, with source when useful.
```

Current requirements are maintained in place; decision history is append-only. A decision written by
`workflow confirm` opens with a marker the alignment gate looks for, in the form `<!--
research-confirmation: kind=planning review_id=goldfish_NN proposal_sha256=<64 hex> -->`, where
`goldfish_NN` is the default (the latest passing planning round's id) and an explicit id wins, see
[automation.md](automation.md); the same line is appended to `planning.md` with the confirmation. A
hand-typed `kind: planning` is not one.

`evidence.md` records concise milestone evidence. Entries for commands are written by
`research-project record-evidence <project-directory> --task <id> -- <command>`, which runs the
command with no shell and appends what it observed:

~~~markdown
# Evidence

## T01 — uv run pytest -q

- Recorded: YYYY-MM-DDTHH:MM:SS+00:00
- Working directory: /path/from/project.json
- Exit code: 0 (passed)

stdout:

```
[190 line(s) elided, 10 of 200 shown]
...the first and last lines of output...
```

The block keeps the head as well as the tail of each stream, at most `2 * tail_lines` lines: the
first and the last `tail_lines`. A marker appears only when something is elided, and gives the
elided count and the kept/total count; a stream of `2 * tail_lines` lines or fewer is printed
whole, with no marker.
~~~

The exit code in the file is the process's real exit code, and a non-zero one is written down as
`FAILED`; the command itself exits non-zero and says it is not recording a pass. Prose belongs in a
separate `### T01 — notes` section below the recorded entry — outputs, limitations, why a failure
was expected — so that what a command did and what a coordinator concluded from it stay
distinguishable.
Never edit a recorded entry to make it agree with a conclusion.

At policy 5 an entry owned by a task also carries, before its first fence, `- Assignment counter:
<n>` and one `- Fingerprint: <kind> <root> <sha256 or -> <path>` line per path the task declares
(`reads` against the target, `outputs` against their root; an `external` output is skipped). Kinds
are `file`, `dir`, `missing`, `over-budget` and `unreadable`; one call hashes at most 16 MiB. A
directory hash covers regular files in it, skips links and `.git`. `task finish` and `resume` report
each cited check as `applicable`, `invalidated` (the counter moved, or a path's content, existence
or kind changed) or `needs-judgement` (no fingerprint, a run that did not pass, or a path that
could not be compared), with `dirty` paths Git reports. The report never blocks. A closure-step
entry is not classified.

Only evidence that no command produced, such as an external delivery receipt, is written by hand.

A check with no command, such as an MCP read or a query, is recorded with `research-project
record-observation`. Its entry has the same `Record ID`, anchor and `Recorded` lines, a `Source:`
line, and `- Observation: passed|FAILED (agent-attested, no process ran)` in place of `Exit code:`:

~~~markdown
## T01 — observation: BigQuery, final_feed table

- Record ID: ev-...
- Recorded: YYYY-MM-DDTHH:MM:SS+00:00
- Source: BigQuery, final_feed table
- Observation: passed (agent-attested, no process ran)

observed:
~~~

It is the agent's own account with a verdict the agent chose, so it is selectable only by
`task finish --observation`, and `--evidence` refuses it by name. A reader that requires an exit
code finds none and treats the entry as not selectable. An entry carrying both an exit code and an
observation selects as neither. The task graph counts a `FAILED` observation, reading only the part
of the entry before its first fence so that quoted text cannot be counted as an exit code.

`--task <id>` requires that the id exists in `project.json`, which is what makes a heading in this
file traceable to a task. Closure work owned by no task — the report check below is the only case
today — is recorded with `--step <name>` instead, from a fixed vocabulary the tool holds rather than
free text. The two options are mutually exclusive: a reserved task id would have weakened the
existence guard for every ordinary recording, and a free-form label would have made the heading
unverifiable. A step entry is headed `## <name> — <command>` and is otherwise identical, real exit
code included.

Because no shell is interposed, a bare `|`, `&&`, `;`, or `>` among the arguments is literal text to
the command rather than a pipeline; that argument list is refused, and `-- bash -lc '<pipeline>'` is
how to ask for a shell. The entry itself is appended under the project lock and the file replaced
atomically, so a commit validating `evidence.md` never reads a half-written file and an interrupted
append cannot destroy the entries already there.

Redact credentials, tokens, private data, and unnecessary command output from every workspace file.

## The closing report

Reports are optional deliverables, not closure requirements. Each format can be requested
independently in the lazily created `artifacts/` directory; an unspecified format
defaults to Markdown:

```text
YYYY-MM-DD-NNN/
└── artifacts/
    ├── report.md            # The plain technical record
    └── report.html          # Only when HTML is requested
```

When both are requested they carry the same findings and may share generated content; nothing in
this plugin converts between them. Each requested file carries five sections (`##` in Markdown,
`<h2>` in HTML):

```text
## Summary
## What was done
## Findings and evidence
## Limitations and what was not proven
## Open work
```

The report is addressed to a reader who was not in the session. That reader is served by neither of
the two documents that already exist: `evidence.md` is a command log, and `reflection.md` is a
post-mortem addressed to future sessions. The report cites rather than measures — every figure in it
traces to `evidence.md`, an `artifacts/` file, or a receipt — because closure is not the time to run
a new measurement.

`research-validate <project-directory> --report-format markdown|html|both` requires and checks only
the selected formats. Bare `--report` retains the legacy paired check and cannot be combined with
`--report-format`. Each checked file needs written sections. Add `--report-profile concise` for
ordinary requested reports; `execution` (the legacy default when omitted) additionally requires a
task-graph subsection under What was done. HTML checks cover tags, resources, colour tokens, themes,
and chart labels and captions. See [report-design.md](report-design.md) for the shared content
contract and [report-html.md](report-html.md) only for HTML work. Mechanical checks do not establish
that prose is true or charts look right.

Validation severities for the report:

- **Warning** — an existing report that is unreadable, still at its placeholder, or missing
  sections, reported by `--close` and by validating a project already `DONE` or `CANCELLED`.
- **Not a finding at all** — the same conditions in `ALIGNING`, `PLANNING`, `EXECUTING`, `REVIEW`,
  or `BLOCKED`. A report cannot exist before the work it reports on does, which is why this rule
  differs from the briefing's; `briefing.md` warns from the moment a project leaves `ALIGNING`.
- **No ordinary report error** — in any status, including at close. The reasoning is the one stated
  for `briefing.md` above: requiring a new file at close would invalidate valid history and block
  reopening a closed project for maintenance. `report.md` and `report.html` are not in the list of
  files required non-empty at close.

Neither an absent report, an absent counterpart, nor an omitted optional task graph produces a
warning. Explicit `--report` or `--report-format` checks report errors for missing or invalid
selected files; record the command with `record-evidence --step report`. Required report
deliverables still belong in task outputs, where the normal completion guards enforce their
existence.

If a report is requested for `CANCELLED`, its summary states the
cancellation reason and `## Open work` carries what a successor would pick up; the rule that
cancellation must never be presented as successful completion continues to bind.

## Workspace root files

Beside the project directories, a workspace root holds two generated caches and one directory of
cross-project lessons. [memory-architecture.md](memory-architecture.md) specifies the layer in full;
this section states the part that is schema.

```text
workspace/
├── INDEX.md                 # Generated: every project, from canonical state
├── MEMORY.md                # Generated: pointers into memory/, plus one into POSTMORTEMS.md
├── POSTMORTEMS.md           # Generated: one line per project post-mortem; no budget
├── memory/
│   └── <slug>.md            # One cross-project lesson; any length
└── YYYY-MM-DD-NNN/
    ├── memory-staging.md    # Candidate lessons for this project, drained at close
    └── ...
```

`MEMORY.md` and `POSTMORTEMS.md` are regenerated in full under the workspace index lock, in the same
call that regenerates `INDEX.md`. Do not edit either; each says so in its own header. `MEMORY.md`
holds the topic pointers plus one line pointing at `POSTMORTEMS.md`; `POSTMORTEMS.md` holds one line
per project directory with a readable `reflection.md`, taking its titles and statuses from
`project.json`, never from headings inside the post-mortems, because canonical titles cannot drift
from canonical state and document headings demonstrably do.

`MEMORY.md` is the only memory file with a size budget: **120 lines and 12 KB**, whichever binds
first, to keep discovery cheap when needed. Memory is consulted on demand, not read every session.
It is measured in bytes, as
`len(content.encode("utf-8"))`. A topic file has no budget at all, since nothing loads one until a
pointer says it is relevant, and neither does `POSTMORTEMS.md`, which is read only once a reader has
decided a named project is worth opening. The budgeted file therefore holds only what a person can
merge or retire: a term that grows once per project and is never retired does not belong in it.

A topic file opens with frontmatter of exactly these six fields, followed by a body of any length:

| Field | Rule |
| --- | --- |
| `name` | Non-empty slug, lowercase and hyphenated; equals the filename without `.md` |
| `description` | Non-empty single line; this is what `MEMORY.md` shows |
| `kind` | One of `preference`, `environment`, `method` |
| `scope` | Non-empty free text saying when the lesson applies |
| `sources` | Comma-separated `YYYY-MM-DD-NNN` project ids; may be empty |
| `updated` | `YYYY-MM-DD` |

Unknown and duplicated fields are rejected, as everywhere else in this schema.

Validation severities:

- **Error** — `MEMORY.md` over either budget; a topic file whose frontmatter cannot be parsed; and,
  under `--check-index`, a `MEMORY.md` or `POSTMORTEMS.md` that disagrees with regeneration.
- **Warning** — a `sources` id naming no project in the root; a legacy flat `reflection.md` in the
  root; a `memory-staging.md` still holding staged lines at close.

Two properties are load-bearing rather than incidental. First, **a malformed topic file never blocks
a commit**: generation skips what it cannot parse and reports it, so a note nobody has finished
writing cannot refuse the record of work that is finished. Memory is advisory; `project.json` is
canonical. Second, **absence is never a finding**: a root with no `MEMORY.md` and no `memory/` is
valid, and so is every project in it, with or without a `memory-staging.md`. The same holds for
`POSTMORTEMS.md`.

The memory layer itself does not add canonical fields. Schema v4 exists for execution state; memory
continues to live beside projects and remains compatible with schema v3.

## Transactional updates

Do not write `project.json` directly. Prefer `update` with a small patch; it constructs the
candidate and derives `current_tasks`. For a full candidate, starting from revision `R`, run:

```sh
research-project commit <project-dir> <candidate.json> \
  --expected-revision R
```

A candidate may advance several tasks at once; there is no one-task-per-commit rule. Finishing one
task and starting the next is one commit, so a plan of `N` tasks costs about `N + 1` commits rather
than `2N` — subject to every status in the candidate being true at the moment it is written. Adding
`--dry-run` runs every check below, takes no lock, writes nothing, and leaves the revision alone;
the usual rejection it catches is `current_tasks` disagreeing with the set of `RUNNING` task ids.

The command:

1. obtains the project lock;
2. rejects stale revisions;
3. preserves immutable identity and terminal task history;
4. enforces project and task transitions;
5. sets revision to `R + 1` and updates the timestamp;
6. validates the candidate, including close invariants for `DONE`;
7. atomically replaces `project.json`;
8. regenerates `INDEX.md`, `MEMORY.md`, and `POSTMORTEMS.md` under the workspace index lock.

On conflict, reload and reconcile. A lock directory contains `owner.json`; inspect it before
manually removing a lock believed to be stale. Never automatically steal a lock.

Four locks exist, each scoped to what it protects: `.project.lock` in a project directory,
`.index.lock` at the root for regenerating both caches, `.memory.lock` at the root for the
read-modify-write that amends a topic file, and `.follow-up-<source-id>.lock` at the root, held by
`follow-up` for one source while it checks and creates (`research-project unlock` clears a stale
one). None is reentrant, so `.memory.lock` is never held across a call that regenerates the caches.

## Compatibility and migration

The validator recognizes:

- schema v4 with the retained legacy execution fields described above;
- schema v3 with the transactional project guarantees in this document but no automatic executor;
- schema v2 with strict checks for its documented fields and a warning that concurrency and
  authorization guarantees are limited;
- schema v1 when `00_meta.yaml` and `02_task_plan.md` exist.

Migration is preview-only unless `--apply` is explicitly supplied. V2 application retains the old
state as `project.v2.json`. Pure v1 migration preserves legacy files and imports tasks as `TODO` in
an `ALIGNING` v3 project; it never guesses historical task completion.

Existing v3 projects need no upgrade for normal work or native workers. Fresh projects retain v4
without creating an execution store. The executor and its activation commands were removed in
0.17.0; old stores remain untouched. Resolve active legacy ownership before upgrading or resuming;
see [legacy-executor.md](legacy-executor.md). Never clear old execution fields to bypass guards.

Unmigrated v1 closure requires `--allow-legacy-close`, a non-empty `reflection.md`, and a clear user
warning that task completion could not be validated canonically.

## Completion invariant

A v4 or compatible v3 project may be `DONE` only when:

- it contains at least one task;
- every task is `DONE` or justified `SKIPPED`;
- dependencies are valid, acyclic, and satisfied for every completed task;
- required outputs and evidence exist under their declared roots;
- every required review is accepted with evidence;
- every authorization-required completed task has scoped explicit authorization;
- every completed external task has a durable receipt;
- `spec.md`, `evidence.md`, and `reflection.md` are present and non-empty (`briefing.md`,
  `planning.md`, `artifacts/architecture.md` and the two report files under `artifacts/` are
  deliberately not required, and warn at most);
- required specification sections and numbered review files exist;
- canonical state, local files, and the generated `INDEX.md`, `MEMORY.md`, and `POSTMORTEMS.md`
  agree.

Run both close and index validation after the transactional `DONE` commit:

```sh
research-validate <project-dir> --close --check-index
```

The validator checks structural state, local files, references, and index derivation. The
coordinator must still inspect semantic correctness, accepted feedback, the truth of authorization
sources, and the validity of external receipts.

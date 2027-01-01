# Changes

## Releases

### 0.63.0 a second plugin: autoresearch

- A second cross-host plugin, `autoresearch`, ships beside `research`: a marketplace entry, its own
  `plugin.json`, a `bin/autoresearch` wrapper for the Claude Code `PATH` and the launcher beside
  `skills/autoresearch/SKILL.md` for Pi (`package.json` `pi.skills` gains
  `./plugins/autoresearch/skills`). Install with `claude plugin install autoresearch@agents`; Pi
  exposes `/skill:autoresearch`.
- The `autoresearch` CLI runs optimization campaigns: `init` freezes a contract against a profile
  read from the base commit and pins the baseline; `run` dispatches headless workers under the
  `serial`, `fresh-starts`, `fork` (`paper` and `local-pilot` presets) or `optimizer` policy within
  four budget limits; workers `submit`, `dev-score` and `ask` with an attempt token; `evaluate`
  scores a pinned submission in a clean evaluator worktree (deterministic, or paired noisy runs with
  a bootstrap bound and a final held-out run); `status`, `pause`, `resume` (with `--new-segment`),
  `cancel`, `answer`, `attempt`, `poll`, `recover`, `report`, `compare`, `retro`, `pointer` and
  `optimizer-random` complete the contract. Every command prints one JSON object and exits with a
  class code.
- Every decision is appended to a per-campaign JSONL ledger under `flock` before it is announced;
  `recover` repairs a torn tail, stops on corruption and reconciles lost attempts and
  evaluations. A generic command backend carries evaluations that outlive the agent, with the
  evaluation id as idempotency key.
- `retro` runs bounded retrospectives: immutable overlays of prompt, handoff, search defaults and
  tools, matched incumbent and candidate arms, a canary with expand, rollback and expiry.
- The skill states the four standing rules with the command that enforces each, the worker flow
  and the operator flow; `references/operator.md` covers profiles, contracts, the onboarding test,
  budgets, policies, the optimizer protocol, the command backend, segments, retros, recovery and
  host permission notes. A doc test checks that every command the design, skill and reference name
  exists and that every YAML example parses, validates and freezes through `init`.
- The workspace comes from `--workspace` or `AUTORESEARCH_WORKSPACE` (`workspace_missing`, exit 4,
  otherwise) and is never inside the target checkout.
- The launcher sources a byte-identical copy of research's `python_select.sh`, so both plugins hold
  the same Python floor; a test pins the identity, and the launcher-floor, host-agnostic,
  bin-wrapper and version tests and the CI `python-floor` job cover both plugins.
- `docs/autoresearch/design.md` carries the source design (revision 3) with the CLI renamed from
  `ar` to `autoresearch`, a final implementation status table and the list of deviations: no
  containers, JSONL under `flock` instead of a coordinator store, one generic command backend, no
  hooks or Pi extension, no pi-autoresearch import, real pilots left to the user.
- Coverage is gated at 100 percent on both plugins' scripts.
- The shipped-skill check accepts a skill named like its plugin: the prefix of
  `/autoresearch:autoresearch` is no longer read as a bare `/autoresearch`.

### 0.62.0 less bureaucracy: one alignment confirmation and a coherent policy-8 path

- Alignment asks once: one message carries the requirements and design, the delivery target, the
  worktree path and branch, the push, the draft MR with its one approval, the merge method and the
  tags, and one `confirm` of kind `alignment` records the reply. The agent picks the 1 to 5 tags
  and names them there; the user can change them. Gate approval stays a separate step.
- `gates.md` states the order: confirm the alignment, add the tasks, record the worktree, then
  approve the gates with the user's words and `tokens.spec`. The gate hint (`gate_words`) names the
  tasks and `tokens.spec`, not the worktree. The `ALIGNING` refusal of `gates` names that next
  step. Nothing refused before is accepted now.
- `workflow settings --schema` prints the `opt_in_text` variant, which needs no `confirmation` and
  no `id`; its note says that a variant named by a bare key replaces `required`.
- The `outside-write` refusal of `task finish` names a remedy the tool accepts: revert the path or
  list it in the task's outputs, and where outputs are locked after start, skip the task and add
  one that lists the path.
- `goldfish-review.md` is rewritten around the two gates of the default path (the combined spec and
  planning round before the alignment confirmation, the diff round); the rules below policy 8 stay
  in `review-risk.md`.
- `lightweight.md` loses its copy of the standing-consent gate rule and the sentence that
  `local_only` exemptions cannot occur at policy 7 and later, with their two test pins; the rule
  stays in `gates.md`.
- `grill.md` no longer asks for a hand-written decision entry for the confirmation: `workflow
  confirm` records it.
- Lightweight mode respects a `pr` delivery target: it owes no merge or release there.
- The launchers are in `scripts/` beside `SKILL.md` (on `PATH` through the plugin `bin/`); the
  skill and its README say so.
- `task-workers.md` states that the tool records the worker events at policy 8 in coordinator
  mode; otherwise `workflow worker-event` records them.
- Coherence fixes from a fresh read of the default path: `commands.md` names `spec_refs` as
  required from policy 5 and its example lists the test file; `modes.md` states that `task finish`
  refuses a changed path outside the task's `outputs`; a worker may edit the design file when it
  is a task output; `amend` and `waive` take target `planning` at policy 8; the worktree `remove`
  refusal is scoped to automated and lightweight mode; the clean-up question waits for a merge only
  where the target owes one; routine corrections reuse the worker.
- The scenario word ceilings are lowered to the new measurements. The instruction tree went from
  41,739 words at 0.61.2 to 41,747, and nine scenario budgets have zero headroom.
- Not adopted: dropping the replan flag of `task finish` and moving the policy history out.

### 0.61.1 policy-8 opt-in: lightweight turns on at policy 8

- nRICtVSv: a project at policy 7 or later opts into lightweight mode directly, through `workflow
  settings` with `opt_in_text` and `start --create --mode lightweight --opt-in-text`. A policy-6
  project still migrates to policy 7 first and a project below policy 6 is still refused; the refusal
  now reads `an opt-in needs policy_version 6 or later`, with row R-OPT6 and `lightweight.md` updated
  to state the rules for policy 7 and later.

### 0.61.0 follow-up batch: instruction budget, review rounds, gate cache, worker events

- RZqH3Bc3: the instruction tree has a budget check (42,000 words total; 1,500 per reference except
  `workspace-schema.md` 6,000, `memory-architecture.md` 4,000, `gates.md` 3,000 and `refusals.md`
  2,100, whose table of refusal rows and next steps the mode-doc tests parse cell by cell), and
  `retire-memory --dry-run` reports a topic untouched for five project ids as `ttl_due`.
- tPPwE6sG: a replayed transition is decided before the candidate gate, the refusal names the
  document that still needs its write, and a same-ID retry that only refreshes tokens resumes when
  every journaled before-hash matches.
- nJuc3dDp: at policy 8 the design Goldfish round is off the default path (opened on request) and
  spec and planning are reviewed in one combined round; the diff round is unchanged.
- 9TR2f7ku: a passing full gate run is cached by tree, approved-command digest and tool version (a
  failure is never cached); approved commands run in parallel with deterministic combined output;
  `changed` stays the default scope.
- g4WPiSSO: at policy 8 the tool records the worker intent/completed events at task start and
  finish; a session token handle expands to the current document tokens and an edit invalidates it.
- 3yDXKAKJ: `legacy-executor.md` and the report references load only on demand, `readiness` is
  advisory output (the host keeps `gh pr checks`), and standalone action prose is trimmed.
- KcxAjPF9: a decide refusal prints the exact call, a pinned round accepts its reviewed commit as
  the artifact, the full-run check reads the recorded `head_tree`, and finish refusals print the
  gate command. The retarget failures were investigated: a stale `spec` token is the main cause.
- Policy 8: new projects start at policy 8; a project below it keeps the checks it ran under.

### 0.60.2 replay: a stale token on an already-landed write is accepted

- A guarded write whose document token is stale is now accepted when the document already holds exactly
  the text the operation would write and the state already holds its patch: it returns the fresh tokens
  and `replayed_documents`, and writes no journal, document or state.
- Every other mismatch keeps the existing document-conflict refusal and its retry payload.

### 0.60.1 decide: non-string options give a refusal, not a crash

- `workflow decide` with a gate kind (`task-change`, `replan`, `task-accept`, `project-close`) and
  an `options` list that holds objects instead of strings raised a `TypeError`. It now refuses with
  the usual "takes the options X and Y" error.

### 0.60.0 trimmed project skill: first-commit worktree flow and on-demand handoff

- `2026-12-16-001` worktree setup no longer makes an empty placeholder commit; the push and the
  draft MR follow the first real commit. `start_findings` lets the first target task start before
  the MR when at most one commit is ahead of `base_commit`; later target tasks still need the
  recorded MR, and closure and removal are unchanged.
- `handoff.md` is written on demand (checkpoint, `finish --start-next`, closure); a missing file is
  legal everywhere. `finalize`, `cancel`, `maintenance` and `reconcile` get a default next step
  through a pre-rule, and the dashboard hides the copy button when the file is absent.
  `handoff-writing.md` and `handoff-verifiers.md` are folded into `session-handoff.md`.
- `SKILL.md` goes from 156 to 140 lines and `report-execution.md` is folded into
  `report-design.md`; reference prose is tightened (references 4,796 to 4,666 lines by `wc -l`,
  2.7 percent; the 10 percent target was not reached without deleting rules).
- Compatibility: an older plugin copy still refuses the first target task until the MR is recorded,
  and worktree records no longer refresh `handoff.md`.
- `goldfish-review.md` and `grill.md` state when risk `low`, `waive` and the single alignment
  confirmation fit a small project; no new gate or mode.
- The slow gate-scope test (`TestThisRepositoryConfig`) now carries a 120 s timeout.

### 0.56.0 follow-up herd: guard residuals, the launcher's copy and the redis runbook

- uNyHNs4i: `_entry`'s final record body passes the shared record-body check; the `review_id` hint
  names the Goldfish round id (`goldfish_NN`) as `planning-review.md` does; and the briefing retitle
  runs under the project lock, reporting its own `retitle_error` instead of an incomplete journal.
- 3Dd9FvWw: `task start` records `start_bases` (per worktree: its HEAD and the paths already
  changed), refreshed on every block-and-resume; the write-scope check bases on it (falling back to
  `started_at`, then `gates.base_commit`), names the owning task, and reads the recorded change
  list only while its commit is the base.
- h2VULMnP: the ALIGNING resume advice in lightweight mode names the standing-consent path
  (`workflow confirm` under the opt-in) and still stops until the agreement is recorded.
- LWBhf3mA: `research-project` runs the plugin copy in the project's recorded `target` worktree when
  it is executable, so a project's own gate fix is used in its run; otherwise it uses the copy
  beside the launcher and says which on stderr.
- maw2cnW0: the redis change block in `home-lab`'s `data-guests.md` is corrected (root and guest
  named, rewrite first, keep and close variants, vault row, before/after checks), with its quoted
  reads recorded under `artifacts/redis-reads.md`.

### 0.55.0 follow-up herd: guards, gate scope and documents

- `2026-12-13-018` qUL3TbeX: `gate-run` keeps an addopts-declared `--cov=<dir>` scope instead of widening it with `--cov=.`.
- pBe7CJyV: `touched_complexity` grades only the task's own changes and ignores docstring-only edits.
- TjlJZMOA: `_run` is a dispatch table; `edit --force` overrides a shrink guard that refuses a drastic shrink of a document.
- u8VIAgbI: the reconcile retitle runs after the operation's guards, so a refusal leaves `briefing.md` alone.
- sEXUtcs7: a record body holding a level-1/2 heading, a backtick or a `$` outside a fence is refused.
- m0T2XLkc, x4Lgbx7c: `planning-review.md` names the review id the gate checks, and `worktrees.md` bases on `origin/main` and records the base.
- pORhB4id, msuCyP2N: the token map's contract is recorded; the empty-task resume case is pinned.
- 9YK5tuPQ, OVT5bwPh: the `confirm` result carries the gate words.
- lX6C3ubg: an `update` that changes a task's name or effect reports it.
- OEFVqbMj: recorded commands run with an allowlisted environment.
- OB1GhXOC: `task finish` refuses a change outside the task's write scope.

### 0.54.0 memory-budget and document-integrity guards

- `2026-12-13-011` item 18: a memory promotion whose pointer would push `MEMORY.md` past its
  120-line or 12 KB budget is refused with `MemoryIndexBudgetError` before either the topic file or
  the index is written, naming the budget and the current and candidate sizes. The closure replay
  stops at that entry, reports it in `skipped` and leaves the journal entry for a later promotion
  once the index has headroom.
- `2026-12-13-011` item 19: `spec.md`'s H1 is the project title. A section edit (`--section` or
  `--sections-json`) refuses a key equal to it and says to change it with `update title`; a `title`
  update re-renders the first H1 line of `spec.md` and `briefing.md` (keeping the ` — briefing`
  suffix) and inserts one when the document has none.
- `2026-12-13-011` item 20: `context`'s token map lists each existing task notes file as `tasks/T0n`,
  whatever the task's status; a task without notes is omitted. `TOKEN_DOCUMENTS` and the tokens a
  guarded write checks are unchanged.
### 0.53.2 the planning review-id documentation

- `RiV4wKbN` The planning confirmation's `review_id` is documented as it behaves: `automation.md`'s
  `confirm` row says it defaults to the latest passing planning round's id, that an explicit id
  wins, that the latest planning round must be current for the proposal digest and that the id
  must be in `planning.md`; `workspace-schema.md`'s marker example shows `review_id=goldfish_NN`
  as that default; and the `review_id` refusal hint names it too.
- The planning round example in `automation.md` is neutral, `# <review id>` with "Ask for the
  planning confirmation", so it teaches neither the `A1`/`A2` header convention nor a round
  number.
- Compatibility: no behaviour change. The version base moves to `0.53.2` because
  `2026-12-13-013` occupies `0.53.1`; every install surface reads the same version.

### 0.53.0 eight research-plugin follow-ups

- `1FGJp6zN` A full gate run is allowed on a terminal code task after a merge-up, so the merge
  record cannot rest on a run from before the merge-up; a `changed` run still needs a running task.
- `3Cmxgq6f` Guarded writes return the refreshed `tokens` of the documents they wrote, and a
  conflict carries a structured `retry` payload (the current token and the request skeleton) beside
  its message, so a retry needs no second read.
- `HzYIfgDC` `merged_head` keeps one meaning, the reviewed branch head; a squash merge's host
  commit goes in the new `merged_commit` field, validated like it. The CLI field set, the schema
  and `pull-requests.md` say which is which.
- `0Sz5UgIl` The kept block is an excerpt, not a tail, in the CLI help and the docstrings;
  `--tail-lines` keeps its name. `goldfish-review` step 7 says to waive before opening a round or to
  close it first, as the open-round guard requires.
- `P9aaWLPb` The planning confirmation's `review_id` defaults to the recorded planning round when
  the caller omits it, and an explicit id wins; with no such round it refuses instead of naming an
  id that cannot exist.
- `41UExQh4` A missing merge request is a warning at planning, not a refusal, so a target task can
  be planned before its branch and PR exist; `task start` keeps refusing without a recorded MR.
- `6nibPRtU` Diff coverage reads every full tests command's coverage report, applies each report's
  own `coverage_prefix` and unions them by path and line before counting, so a line one report
  misses and another covers counts as covered.
- `bDqHnCv1` The diff reviewer reads the diff text the coordinator renders into its brief and cites
  the commit under review; prose only, no code change.
- Compatibility: a merge record that names `merged_commit` is refused by an older plugin copy as
  an unexpected field. Update every machine before recording a squash merge.

### 0.52.0 a guarded open round and head-and-tail output

- `workflow goldfish open` refuses while the latest round of the same target and worktree is
  open: `Goldfish round 01 (spec) is open; close it first`. A second round would become the latest,
  and only the latest round can be closed, so the open one could never be closed again. `waive`
  refuses too, because a waiver appends a round as well. The documented escape stays for `open`
  only: a design or diff round at high risk whose stages are not the ladder cannot be closed as it
  stands, so a new ladder round is allowed. The gate warning now reads `... is open; close it`,
  without `or open a new round`, which is no longer a legitimate move.
- Recorded output keeps its head as well as its tail: at most `2 * tail_lines` lines, the first
  and the last `tail_lines`, with one marker line between them, `[190 line(s) elided, 10 of 200
  shown]`, giving the elided and kept/total counts. A stream of `2 * tail_lines` lines or fewer is
  printed whole, with no marker. The labels are `stdout:`, `stderr:` and `observed:` for
  `record-evidence` and `record-observation` alike; a reader that matched `(tail)` in prose must
  update.
- Compatibility: existing round files parse unchanged, and old evidence entries keep their block;
  only new entries use the new one. No new setting: `--tail-lines` already existed.

### 0.51.0 a parallel, guarded test suite and fewer git calls

- The test suite runs in parallel with pytest-xdist (`-n auto --dist loadgroup`). Local run
  without coverage: 994 s serial before, 217 to 239 s now (median 225 s, 5974 passed, 11 skipped).
  CI `Test` step: 136 to 228 s over 12 runs (median 186.5 s; 157 to 202 s on the final tree),
  against 471 s serial.
- Repository templates (`tests/templates.py`): a scratch repository is built once per worker and
  copied per test. Five lifecycle test pairs run in process instead of through a launcher. On
  macOS the session links the real `git` ahead of the `xcrun` shim (only `git`, never the Command
  Line Tools `python3` 3.9). Linux is unchanged.
- Fewer `git` spawns in shipped scripts, same results: `worktree_observation` 7 to 4,
  `current_head` 3 to 1, `changed_files` 9 to 8 when nothing changed. A serial full run starts
  22724 git children, down from 27258. Accepted notes: `current_head` on a hung git now waits up
  to twice the git timeout before it raises the same error; a failure path costs one more spawn;
  for a subdirectory `worktree_observation` still reports `is_worktree` True and the parent
  directory as the repository, an existing quirk kept unchanged and pinned by a test.
- The Chrome check is removed: `test_dashboard_browser.py`, `REQUIRE_BROWSER`, `DASHBOARD_BROWSER`
  and the CI step that looked for Chrome. The entry that announced it (0.37.1) stays as history.
  Nothing checks the dashboard page in a browser now.
- Guardrails: a per-test limit of 30 s (pytest-timeout; a test that needs more carries
  `@pytest.mark.timeout(n)`, five test functions do today), a suite budget
  (`RESEARCH_TEST_BUDGET_SECONDS`, 360 in CI, exit 1 over it, exit 4 for a bad value) and a report
  of the 10 slowest tests of 1 s or more. `log_cli` is off because xdist shows no live logs. The
  budget guards against a return toward 470 s. The 180 s CI target is not met reliably: 5 of 12
  CI runs were at or under it (1 of 4 on the final tree), and the median is 186.5 s.
- Compatibility: no change for users of the plugins. Contributors get the commands and budgets in
  the `AGENTS.md` Development block.

### 0.50.0 the version line above the delivered release

- No behaviour change. The version line moves past 0.49.0, which project 2026-12-11-002 already
  delivered and merged, so the next change starts from a free base and records its own release
  instead of an exemption.
- Compatibility: nothing to migrate; every install surface reads the same version.

### 0.49.0 one host adapter and capability prose

- The project skill names the capability it needs -- a fresh agent, a launcher, a transcript root,
  an instruction file -- and never the agent host that supplies it. A target repository's
  instruction-file names stay as examples.
- One adapter, `hosts.py`, holds each supported host's session variables, transcript root, session
  readers, resume command, config root and tool-call tally capability; the dashboard page receives
  its label and resume command from the model and names no host.
- `--transcript-dir <host>=<path>` on the commands that read transcripts, repeatable across hosts;
  `--claude-dir` and `--pi-dir` stay as aliases, and for the same host the host-specific flag wins.
  `retro batch` refuses a host it does not tally, naming the host it tallies.
- `tests/plugins/research/test_host_agnostic.py` guards the shipped Markdown and the scripts against a
  host name coming back, checks the README allowlist and the `AGENTS.md` maintenance line.

### 0.48.0 named repository roots and a diff round without a code task

- A recorded worktree entry may carry `name`: lowercase letters, digits and hyphens, at most 64
  characters, unique across the entries, never one of the four reference roots, and refused on a
  `kind: none` entry or the `target` one. That name is a reference root: an output or evidence `root` naming it
  resolves against the entry's `path`, and a non-prose file under it makes the task a code task, so
  the design gate, the gate run, the coding persona and the fingerprint lines follow it.
- The diff Goldfish round keys on a recorded repository worktree, not on a code task: it opens for
  any entry that records a repository, and the merge, release and closure of such a worktree owe it
  even when no task writes code. A project with no recorded repository worktree still refuses an
  open.
- Compatibility: an older plugin copy refuses a project record whose worktree entry carries `name`,
  as `worktree #1: unexpected fields: name; allowed: ...` with the newer-plugin hint. That is why
  this release is a minor, not a patch: update every machine before recording a name there.

### 0.47.2 the manifest validation is host-specific

- `AGENTS.md` now says the `claude plugin validate --strict` commands run where the `claude` CLI
  is installed, and that a host without it records the validation as not run, with the reason.
- The project skill's coding standard says a repository check that needs one host's tool names
  that host, runs it where the tool exists and records it as not run elsewhere with the reason.
- The standard's sentences were reworded to stay under its 600-word ceiling.

### 0.47.1 correct inherits packet references

- `correct` now copies `spec_refs` and `decision_refs` from the corrected task unless the
  replacement supplies its own, and writes no packet key below policy 5.

### 0.47.0 repository cleanup

- Removed the `dashboard` skill (`research:dashboard`, `/skill:dashboard`). This is a user-visible
  removal, hence the minor bump. The `research-dashboard` launchers and the dashboard itself stay
  and keep working.
- Removed the top-level `bin/` directory (the `install-plugin.sh` helper) and its tests.
- Removed the `docs/` directory of four historical review documents (git history keeps them) and
  the citations that named them.
- Removed the untracked `.zed/` editor settings from the repository; the path is now ignored and
  local files are kept.
- Moved the release history from the README to this file. The README now covers install, Python,
  development, versioning and checks.
- Installs now provide two skills, `project` and `retro`.

### 0.46.0 lightweight mode and changed-scope gates

- `options.mode` (`normal`, `lightweight`) at policy 7 replaces `automated`; new projects start at
  policy 7; `migrate-policy --to 7` turns `automated` into `normal` and grants no consent.
- Lightweight runs a project from start to close with no user stop: one stored opt-in
  (`start --create --mode lightweight --opt-in-text`, or `workflow settings`) is the standing
  consent every gate accepts as `{"standing": "<id>"}`; see `references/lightweight.md`.
- Dangerous actions run and are reported: the `workflow dangerous` ledger and the
  `## Dangerous actions` handover section.
- Lightweight reviews: risk standard, final diff review never waived, at most 3 rounds, an open
  Blocker merges and goes to one follow-up project.
- Gates: `scope` (`changed` or `full`), `accepts_paths`, `tests_dir`; `gate-run` selects the tests
  of what changed, and the last code task and the merge need a passing full run.
- Personas: Coordinator, Coding worker and Verifier in `worker-personas.md`; normal mode batches
  the alignment questions (delivery target, worktree, seed commit, push, draft MR, merge method)
  into one message.
- Compatibility: release 0.45.0 reports a policy-7 project as a validation error, `project:
  policy_version must be one of 0, 1, 2, 3, 4, 5, 6 (an integer), found 7`, and may add errors for
  `opt_in`, `dangerous_actions` and `options.mode`. It does not map an unknown policy to 1 and gives
  no newer-plugin hint. Update every machine before opening a policy 7 project there.

### 0.44.0 retro follow-ups for gates, worktrees and review rounds

- `merge` accepts a diff round whose reviewed head is an ancestor of the merged head, when every
  later commit is listed as a fix of that round's findings; the pinned-round close error names the
  cause (c1).
- `goldfish open` advises asking the user whether to stop at accepted-residual from the 5th round
  on one spec, plan or design target and from the 8th on one diff target, and `goldfish-review.md`
  says to write each rule once and fuzz a prototype before writing prose (c2).
- Evidence-id and operation-id lists accept a JSON array or a comma list, and a single argument
  with spaces gets an error that names zsh's lack of word splitting (c3).
- `edit` and `round` warn when their write makes a closed Goldfish round stale, naming that round;
  `goldfish-review.md` and `planning-review.md` carry the matching guidance (c4).
- `pull_request` replaces a `local_only` exemption when the request sets `replaces_exemption`
  (c5).
- The references say to record every merge and production deploy as a user step at planning time
  (c6).
- `workflow readiness` lists every merge requirement: the release record, the full-hash gate and
  the Goldfish diff gate, and the occupancy check ignores the project's own branch (c7).
- The payload word-budget test prints the per-file overage and the rule or refusal rows a trim
  deleted (c8).
- `goldfish open` and `close` advise when the branch head moved or is detached, and
  `goldfish-personas.md` says read-only includes no `git checkout` (c9).
- `worktree close` tolerates a missing recorded directory, and its refusal names the removal
  order: delivery records, the user's words, `git worktree remove`, close record (c10).
- A target worktree can be recorded from a repository subdirectory, and `gate-run` and the design
  and diff gates follow the recorded worktree (c11).
- `goldfish open` names a `reviews/` path for each reviewer report, and `close` stores a
  reviewer's Minor as Nit (c12).

### 0.43.0 quality gates, coding standard and observability

- **Quality gates.** A new project starts with a `gates` object. A gated project cannot mark a
  code task DONE until its approved lint, types and tests commands pass, the changed lines and
  branches are covered at 90% or more, each touched function has complexity 10 or less, and the
  diff adds no ignore, skip or lowered threshold. The rule holds on every commit path: `task
  finish`, backfill, `update`, `reconcile` and `correct`. The actions are `gate-discover`,
  `gate-run` and `gates` (approve or waive); see `references/gates.md`. Older projects have no
  `gates` field and see no change. `RESEARCH_NEW_PROJECT_GATES=0` turns the default off for new
  projects.
- **Limits of the gates.** They protect against honest mistakes, not against a worker who can
  write the project folder: the evidence is hashes stored beside the data. The base commit is set
  at the first approval and never moves. Only Python is scanned. `gates.md` lists the rest.
- **Coding standard.** `references/coding-standard.md` is read before the first code edit of a
  code task, delegated or not; `SKILL.md` has one pointer line. It asks for a failing-first test,
  whole-repository gates, and mutation testing on the touched functions when a tool is available.
  `worker-personas.md` points to it.
- **Observability.** Each gate run writes `observability/<task>.json`: changed files, test cases,
  diff coverage and complexity. `validate` and `research-validate` warn when a done code task of a
  gated project has no valid record, and once when a record lists no Python file.
- **Measured effect.** On six small Python fixtures, three runs per arm and one judge script
  (outside this repository), the standard raised the touched-function mutation score from 72.94 to
  86.04. Three of the six tasks account for most of the gain, and the improved workers were asked
  to run the measured quantity. It does not show a wider rise in code quality.
- **Wording trims.** To fit the word budget of `SKILL.md`, "follow both" and "explicit" were
  dropped from two sentences, with article trims in `automation.md` and `automation-context.md`.
  No rule text was removed.
- A launcher older than 0.43.0 refuses a project created by this release (`project: unexpected
  fields: gates`), so update both hosts before opening one.

### 0.42.1 refusals test and docs cleanup

- `refusals.md` is now checked against the script strings by a test: labelled Code column,
  worktree-gone row, cancel and maintenance rows, and the valid decision prefix row.
- `goldfish-review.md` pins the diff round rule; `CONDITIONAL` stays alphabetical.
- Mentions in `docs/` of current host support now name Claude Code and Pi.
- The Pi call in `task-workers.md` is checked against the pi-subagents 0.89.0 docs.

### 0.42.0 coordinator and automated modes

- **Policy 6.** Every project created from this release starts at `policy_version` 6, with two
  options: `coordinator` (on by default) and `automated` (off by default, needs `coordinator`).
  Only `workflow settings` with the user's words turns either on or off. Older projects keep their
  policy and see no change.
- **Coordinator mode.** The main agent plans, orders the workers, runs the acceptance checks and
  commits; a fresh worker runs every task except an `external` or `destructive` one. `task finish`
  needs a completed worker attempt and a replan statement (`--replan none|changed` with
  `--replan-reason`), and `--backfill` is refused. See `references/modes.md`.
- **Automated mode.** After planning the agent takes the decisions with `workflow decide`: each
  needs evidence, and `task-change`, `task-accept` and `project-close` also need an independent
  assessor; it stops for the user after the evidence rounds run out. `workflow cancel`,
  `workflow maintenance` and the delivery steps still need the user's words.
- **Coding worker persona.** A code task's worker packet names `references/worker-personas.md`
  in a `persona` key. Any other task's packet has `persona` set to null.
- **`delegating`.** Valid at policy 5 only. At policy 6 the two packet warnings follow
  `coordinator`.
- **Hosts.** Claude Code and Pi are the supported hosts. The manifest and marketplace file of
  the Codex host are deleted, so its users lose the plugin when this release merges.
- A launcher older than 0.42.0 refuses a policy-6 project, so update both hosts together before
  opening one.

### 0.41.0 worker packets and evidence applicability

- **Policy 5.** Every project created from this release starts at `policy_version` 5, with no
  opt-out: policy 4's rules plus the task fields `spec_refs` and `decision_refs`. Older projects
  keep their policy and see no change.
- **Worker packets.** A task names the specification headings and decision entries its worker
  needs. `context --worker --task` returns the complete packet with `packet_sha256`, and a worker
  records that hash on its `intent` event. A missing or unknown reference is an error when the task
  is written and when the packet is built.
- **Evidence applicability.** A recorded check carries the assignment counter and a fingerprint of
  the paths the task declares. `task finish` reports whether each cited check still applies, and
  `resume` does the same for the latest cited check of each running task: `applicable`,
  `invalidated` or `needs-judgement`. The report never blocks.
- **`delegating`.** A boolean option from policy 5, off by default. With it on the packet warns for
  a dependency that is not `DONE` and for a stale packet hash.
- A launcher older than 0.41.0 refuses a policy-5 project, so update both hosts together before
  opening one.

### 0.40.0 durable recovery events and worker attempts

- **Policy 4.** Every project created from this release starts at `policy_version` 4, with no
  opt-out: policy 3's rules plus `block_generation` and `assignment_counter` on every task. Older
  projects keep their policy and write nothing new.
- **One wait anchor.** A wait records the task's block generation, so `task block`, or entering
  BLOCKED again through `update` or `reconcile`, retires the earlier wait; editing only
  `block_reason` keeps it.
- **Worker attempts.** `worker-event` issues an `attempt_id` at `intent`. An attempt stays held
  until `completed` or `stopped`, a superseded one accepts only `stopped`, and `resume` lists held
  attempts first.
- **Log failures.** When the invocation log cannot be written, the command still succeeds and warns
  on stderr.
- A launcher older than 0.40.0 refuses a policy-4 project, so update both hosts together before
  opening one.

### 0.38.0 delivery targets decide what a project owes at closure

A project no longer owes one fixed software-delivery ritual.

- **A delivery target.** A project created from this release starts at `policy_version` 2 and
  records `delivery_target` (`research`, `local`, `pr`, `merged` or `release`) with its alignment
  confirmation; it cannot leave `ALIGNING` without one. `workflow retarget` changes it later with
  the user's words and lists the obligations gained and dropped.
- **What each target owes.** A research project has no worktree warning and refuses writes to the
  target. `local` needs no merge request. `pr` needs the MR and a diff Goldfish round at closure,
  with the merge deferred. `merged` and `release` keep today's merge and release records.
- **One rule function.** `delivery_rules(state)` replaces the creation-date test for delivery
  obligations; every check reads it. Older projects keep policy 0 or 1 and behave as before.
- **`migrate-policy`.** `research-project migrate-policy <project-dir> --to 2 --target <target>`
  previews the move and writes nothing; `--apply --expected-revision N --confirm "<words>"` applies
  it and leaves existing records in place. There is no revert command.
- **A `local_only` exemption** is no longer recorded at policy 2; an existing one stays valid.
- A launcher older than 0.38.0 rejects a project that has either new field, and every project created
  from this release carries `policy_version`, so update both hosts together.

### 0.37.1 the dashboard check in CI, one title rule, list-item fences in follow-ups

Hardening from the follow-ups of 0.37.0.

- **Dashboard check in CI.** The tag filter and wide layout are checked in headless Chrome by
  `test_dashboard_browser.py`, with a negative control. The test skips with no browser; CI sets
  `REQUIRE_BROWSER=1` and checks for Chrome first, so there it fails instead.
- **One title rule.** `validate_title` holds the rule for creation, `update`, `research-validate`
  and migration: one line by `str.splitlines()`, no `<!--`. `update` refuses any title with a line
  break, a trailing one included; creation strips the title first. A bad title put into
  `project.json` by hand makes state commands refuse the project, naming the title, until it is
  fixed by hand.
- **Follow-up reader.** `+`, `1)` and bare markers are read. A fence indented under a bullet is
  tracked as a fence, and the reader stays inside a fence whenever the heading scanner does, so a
  follow-up section never collects bullets from a later section.

### 0.37.0 project tags, a tag-aware dashboard and follow-up projects

Every new project has 1 to 5 tags. The dashboard shows and filters by them and uses a wide monitor,
and a finished project can seed one follow-up project on the user's agreement.

- **Tags.** An optional v4 `tags` list in `project.json`: lowercase words joined by hyphens, at most
  24 characters. `init` and `start --create` need `--tag` 1 to 5 times and refuse to create anything
  otherwise. `research-project suggest-tags` ranks tags used on the same repository, then on
  projects with a similar title, then words of the title. `research-project tag <dir> add|remove` is
  the only later way to change them. A launcher older than 0.37.0 rejects a project that has `tags`;
  the projects from before tags stay valid, and `tag` refuses schema v3 projects.
- **Dashboard.** A tag bar with counts that show how many projects would remain, match-all
  filtering, an `untagged` filter and removable filter chips. From 1680 pixels the header becomes a
  sticky rail and the cards use up to four columns, up to 1920 pixels; narrower screens are
  unchanged.
- **Follow-up.** `finalize` returns `follow_up`: the reflection's `## Follow-up` bullets and the
  Blocker or Major findings that a Goldfish round accepted as residual and nobody fixed.
  `research-project follow-up <dir> --title ... --agreement ...` creates one `ALIGNING` project
  beside the source, with no tasks and no worktree, and records the agreement word for word. It
  refuses a source that is not `DONE`, a second follow-up of the same source and a dangerous
  agreement.
- **Docs.** The procedures live in `references/tags-and-follow-up.md`, which `SKILL.md` points to,
  so the always-loaded text grew by 16 words.

### 0.36.0 committable workspace records

`INDEX.md`, `MEMORY.md`, `POSTMORTEMS.md` and `RETRO.md` are now derived views that a workspace can
leave untracked, so a project commit no longer rewrites a shared file. The plugin adds a read-only
`research-project doctor`, a `migrate --layout` flag and `references/records-layout.md`.

- **Views.** `context` and `workflow resume` rebuild a missing or stale view, and `rebuild-index`
  also writes `RETRO.md`. A workspace root is a directory with a project directory plus either
  `INDEX.md` or the new `.workspace-root` marker, so a fresh clone of an untracked layout works.
- **Doctor.** Six rules: a new non-LFS file over 4 MiB (error), a new file of 1-4 MiB outside
  `artifacts/large` (warning), Git LFS not configured (error), leftover `.*.tmp` files (warning), an
  incomplete layout (error), and an ignored file over 1 MiB missing from `artifacts/MANIFEST.json`
  (warning). Exit status is 0, 1 or 2. The pre-commit snippet in the reference runs it as a hook.
- **Migration.** `research-project migrate --layout WORKSPACE_DIR` previews and `--apply` writes the
  marker, the anchored ignore lines, one `.gitattributes` line that sends `artifacts/large/` to LFS,
  and stages `git rm --cached` of the four views. It never commits. Without `--layout`, `migrate`
  behaves as before.

### 0.35.0 dashboard redesign

The local dashboard (`research-dashboard`) puts what needs you first. It stays read-only, with the
same two routes and one HTML file, and adds five keys to each project row (and a `receipts` count
to each task row), so 0.34.0 launchers still read every project 0.35.0 touches.
`skills/dashboard/SKILL.md` describes the page.

- **The page.** One status bar that filters, a "Waiting on you" board grouped by reason, in-flight
  projects as cards with a labelled route line, and finished projects behind a toggle. Only the
  sections that hold a match stay on screen while a filter is on. Board rows, in-flight cards and
  the drawer have a "Resume prompt" button, and project ids copy on click. A side drawer shows one
  project in full. Light and dark themes, and a layout for phone widths.
- **Model keys.** `needs_you_reason` (the order the page used to hold in `cause()`), `agreement`,
  `goldfish` (`rounds`, `last_outcome`), `receipt_count` and `evidence_count`. `needs_you` stays and
  now covers a project whose `project.json` cannot be read. The change fingerprint also watches the
  planning file and the Goldfish rounds. `workspace_goldfish.round_numbers` is the public form of
  the round listing.

### 0.34.0 effect intents, crash-loop stop, lock liveness, waits

The `project` skill adopts the improvement points from the durable agents study (projects
2026-11-06-001 and 2026-11-06-002). No `project.json` field is added, so 0.33.0 launchers still
read every project 0.34.0 touches.

- **Effect intents.** `workflow effect` records an intent before an external or destructive effect;
  resume and context show an unresolved intent as "may have happened" until `resolve` or a receipt
  whose value is the key.
- **Crash-loop stop.** Resume stops as `blocked` after three project resumes without progress on a
  RUNNING task, counted from `invocations.jsonl` and task notes; resume stays read-only.
- **Lock liveness.** `owner.json` records host and process start time; a busy lock reports live,
  stale or unknown, and `research-project unlock` removes only an identical stale lock.
- **Workers and waits.** `unresolved_workers` entries show `silent_minutes`; `workflow wait` records
  what a BLOCKED task waits for, shown in resume, context and the dashboard and flagged when due.
- **Cheaper gates.** `goldfish waive` takes `reuses` naming the latest accepted round of the same
  target and worktree.
- **Friction fixes.** `worker-event --schema` lists required fields per event; finalize skips a
  lesson section that only names staged items; clearer external-reference refusals.
  `references/durability.md` documents all of it.

### 0.32.0 clearer refusals, local-only delivery, stricter readiness

The `project` skill implements thirteen changes from retro 2026-10-28-001. Each one makes the tool
refuse or report a case that a reference used to state only in prose.

- **Refusals.** Unknown, missing and nested field errors come from one key-set module, and
  `--schema` prints nested keys, exempt variants and `merged_head`. Task start, finish,
  `finish --start-next` and backfill share one precondition message.
- **Local-only delivery.** A worktree records a `pr_exemption` with reason `local_only` and the
  user's words. A release, a local merge record, closure and removal accept it, and a release
  replaces a version exemption.
- **Guards.** A target task planned before the draft MR or exemption is refused.
  `record-evidence` refuses an unguarded pipe in an inline script, and a pre-commit rewrite is
  recorded as its own outcome.
- **Readiness.** It lists missing delivery records, hints at recovery for a gone worktree and
  compares required checks with CI job names.
- **Smaller changes.** `commands.md` names the zsh and BSD shell pitfalls, `task finish --evidence`
  takes several ids in one flag, and `triage` skips a lesson that a topic already holds.

### 0.31.0 Goldfish review gates

The `project` skill adds an Elephant-Goldfish review, after the
[Elephant-Goldfish Model](https://github.com/google/elephant-goldfish-model) (Apache-2.0). Fresh,
read-only subagents (Goldfish) review one target; the coordinator triages their findings; the tool
records the round and refuses the next step without a current one.

- **Four gates.** `spec` before a requirements or alignment confirmation, `planning` before a
  planning or alignment confirmation, `design` before the first code task runs, and `diff` before
  a release record, before a merge record and before a no-remote worktree is closed. The design
  and diff gates apply only to a project with a code task.
- **Rounds.** `workflow <project-dir> goldfish` takes `operation` `open`, `close` or `waive`. A
  round is the managed document `reviews/goldfish_NN.md`; `project.json` gains no field. The tool
  computes the version a round covers (a content digest of the spec or plan, the design without its
  status table, or a commit) and the outcome it reaches. A fix to a Blocker or Major needs one
  re-audit; a re-audit that reports any Blocker or Major closes only as `accepted-residual`, with
  the user's words.
- **Waiver.** With no fresh subagent the review stops, and the gate passes only through a `waive`
  round that holds the user's words. A waiver replaces the round, not the checks on branch, clean
  tree, pushed upstream or merged head.
- **Diff checks.** A release needs a clean worktree on its recorded branch, a pushed upstream at
  `HEAD` when a pull request is recorded, and a round for that commit. A merge record takes
  `merged_head`, the pull request head that was merged: it must match a round, and the local branch
  head while that branch exists (a commit that builds on the branch head also passes). A no-remote
  worktree needs a round before its first closure and before every remove; if its branch is gone,
  its latest passed round stands. The tool never fetches: push first.
- **Live projects.** A gate applies to an event at or after `GOLDFISH_FROM`, which is
  `2026-10-27T12:13:54+01:00` in `workspace_lib.py`: the time the version bump began, a little
  before its commit. Earlier events count as passed and nothing re-checks them. Validation,
  `resume` and `readiness` warn, never error, about an open round, a stale spec or planning round,
  and a gate event after the instant that has no round, which is what an older launcher leaves
  behind. A stale design or diff round shows only at its gate. A closure of
  a pull-request worktree with no merge recorded only warns; only a no-remote worktree's closure
  is a gate.
- **Words.** The coordinator procedure is `references/goldfish-review.md` (300 words, the cap,
  test-enforced). Reviewer prompts are in `references/goldfish-personas.md`, read only by the
  reviewer subagents. With the pointer sentences, the `goldfish` row of `automation.md`
  (which carries the field shapes) and its name in the router, the instruction paths grow against
  0.30.4: alignment by 402 words, closure by 471, resume by 100, material change after resume by
  102, and the records branch of the default payload by 92 (the entry file by 1, to 899 of 900).
  The budgets and the 0.21.0 cap in `test_lifecycle_payloads.py` rose by exactly those amounts, by
  the user's decision. Three unrelated `SKILL.md` phrases were cut to make room: "including
  alignment" from the `commands.md` instruction, "directly" from "Apply routine corrections", and
  "through" from "Send a compact patch through stdin".

Limits, stated: the tool proves that its own path ran, not that the reviewers did, and a
hand-written round file passes a gate, as a hand-written confirmation marker does. The severity and
triage labels are the coordinator's: nothing can tell a Blocker relabelled as a Nit from an honest
Nit, and a rewrite that comes with only Nit fixes is accepted without a re-audit. The warnings for a
release, a merge or a code task started after the instant look for a passing round, not for the
version that shipped, because those records store no commit. A project from before the task stamps
that blocked a code task which had run, with no evidence, asks for a design round once when it
resumes. An older project that predates the delivery gates can still close a pull-request worktree
with no merge record; validation warns.

Compatibility: no field is added to `project.json`. A 0.30.x launcher reads a round document as
plain Markdown and enforces no Goldfish gate, so refresh the plugin before opening a project from
another host. Older projects open unchanged.

### 0.30.0 duplicate guard, optional alpha, stop reasons, planning and design documents

Six changes to the `project` skill, shipped together on one branch.

- **Duplicate guard.** `init` scores the new title against the live projects, with a higher bar
  when the working directory differs, and creates nothing on a likely match. It prints the
  candidates; `init --acknowledge-duplicates <ids>` proceeds once the user has answered, and the
  ids go into the specification history. `find-similar` runs the same score, and
  `list-projects --query` matches words, not substrings.
- **Alpha reset and occupied bases.** When the base moves, the alpha number restarts at 1. The
  tool refuses a base that main released (`origin/main` or a version tag), another live project
  holds, or another `origin/*` branch, local worktree or local branch carries, and it names each
  occupier. The check reads local refs, so run `git fetch --prune` first.
- **Optional alpha.** A project records an alpha line only for a test or experiment build. A
  repository project closes with a `release` record, whose base passes the occupancy check, or an
  exemption with a reason. An exemption and a release record exclude each other.
- **Stop reasons.** `task finish`, `task skip`, `task block` and `resume` return `continue` or one
  of six `stop_reason` values (`references/stopping.md`). A checkpoint with session `waiting`,
  `blocked` or `ready for handoff` must name one; `working` carries none.
- **Planning and design documents.** The agreement is `planning.md` (`planning` document id,
  `kind=planning` markers, `Agreed planning` link). The technical design is
  `artifacts/architecture.md`, written by the first task of a project that writes code and never
  gated. For a project created after the release instant, validation warns when a code project's
  design is missing, lacks a section its profiles require, or has no status row for a `DONE` code
  task. A project begun before the split keeps a root `architecture.md`, which the tools read as
  the planning document; the old `architecture` kind, token name, marker and checkpoint key still
  work, and a legacy project that names the design id is told to use `planning`.
  `references/architecture-review.md` is now `planning-review.md`; `design-document.md` is new.
- **Python 3.11.** The launchers need Python 3.11 or later and pick the newest on `PATH`, then
  `uv`. The `python-floor` CI job replaces the 3.9 job.

Compatibility: a 0.29.0 launcher cannot read a project that records `planning.md`, a
`stop_reason`, an `alpha` of `null` (a release-only line) or a reset alpha history. Refresh the
plugin before opening such a project from another host. Older projects open unchanged, and the
replay of validation over 119 workspace projects found no new error.

### 0.28.2 finalize stages the reflection's lessons

`workflow finalize` now appends the reflection's own lesson sections to the project's
`memory-staging.md` in the same commit that writes the reflection. Every level-two reflection
heading whose title names a lesson — one of `did not work`, `went wrong`, `got wrong`, `failure`,
`cost time`, `lesson`, `differently`, `wrong` — is staged whole and verbatim. The close returns the
titles it staged and the titles it skipped, and the triage-at-close warning is computed from the
appended content, so the next session decides promote, reflection or discard instead of leaving
those lessons in the reflection only.

- **One entry per heading.** `append_staged_section()` is the shared builder and `stage_lesson`
  now sits on it, so both paths refuse a title carrying a newline, a leading `#` or more than 120
  characters, and a body carrying a heading or nothing at all.
- **Skip, never raise.** A staged title with the same body is reported as `already staged`, a
  title with a different body as `title conflict`, and an illegal body is skipped with its reason.
  A reflection with no matched heading leaves the file byte-identical.
- **Token and replay.** The close requires the current `memory-staging` token, publishes it from
  `context --validate`, and writes the reflection and staging in one commit; replaying the same
  operation ID appends once.

### 0.28.1 refuse relative paths that resolve only in the project workspace

Every command-bearing `research-project` route — direct `record-evidence`, workflow check and
control batches, and the closure `--step` action — resolves relative path arguments against the
target working directory, and refuses an argument that fails to resolve there while resolving in
the project workspace. The refusal happens before any process starts, prints the cwd the command
would use plus the path it found on both sides, and records no evidence.

- **Both workspace roots.** A path under the project directory and a path under the workspace root
  each count as a workspace-only resolution, and one message lists every refused site.
- **Inline shell scripts.** Tokens inside `bash -c` and other inline scripts face the same rule at
  any position, including command substitution such as `$(research-validate .)`; an unbalanced
  quote falls back to whitespace splitting instead of skipping the script.
- **Workspace-aware tools.** `research-project` and `research-validate` named as a command refuse
  a relative argument that would not name the project or workspace, even when it also resolves in
  the target, and the message suggests the absolute project directory instead.
- **Paths that resolve in the target run.** Target-relative arguments, names present in both
  roots, and path-shaped prose that resolves nowhere are unchanged.

### 0.27.0 retro skill and the records it needs

`research:retro` reads the records of the projects closed since the previous retro, proposes changes
to the plugin itself by severity with evidence pointers, and records the user's accept, reject or
defer per candidate in a ledger under the workspace root. Three records make a project retro-ready.

- **Invocation log.** `research-project` and `research-validate` append one JSON line per
  project-scoped call to `<project>/invocations.jsonl`: command, action, exit, error class
  (`conflict`, `operation`, `refused`, `nonzero`, `crash`), message, duration, plugin version. The
  line is written after the command, a write failure is swallowed, and only a directory that holds
  `project.json` is written to.
- **Friction entries.** `research-project append <project> friction --kind <kind> --pointer <ref>`
  records what got in the agent's way, in seven kinds, into `<project>/friction.md`. `read <project>
  friction` returns them.
- **Retro section.** `finalize` requires a `## Retro` section of at least 120 characters in the
  reflection for a project created on or after the release instant, and warns for an older one.
  `readiness` and `research-validate --close` report the same finding under `retro`.
- **Commands.** `research-project retro batch <root> [--since <date>] [--project <id>]` returns the
  closed projects after the last run's cursor, each folded into one bounded row (layers, invocation
  failures, friction by kind, retro section, failed evidence, optional Claude Code transcript
  tallies), plus the rejected and deferred candidates of earlier runs. `research-project retro
  record <root> -` writes `retro/<id>.md` and `RETRO.md`; it is the ledger's only writer.
- **Instruction cost.** The project skill gained the friction command and the retro section rule at
  net zero words; the budgets in `test_lifecycle_payloads.py` did not move.

### 0.25.0 local dashboard

A read-only web page over the research workspace. `research-dashboard` starts it, and the
`research:dashboard` skill starts it in the background for an agent. Nothing adds a field to
`project.json`.

- **The page.** One list of every project, grouped by the day it last moved, newest first. A row
  shows the status on a five-stop rail, the repository, the task progress, and one word when the
  project waits on you. A row opens in place into the tasks, the decisions, the handoff, the
  worktrees and the merge request. Filters: status, moved since (updated or created), repository,
  search, and needs you. The page refreshes when a project file changes.
- **Claude sessions.** A project lists the session it recorded, then up to three sessions whose
  transcripts show work on it, newest first. Each has a button that copies
  `cd <directory> && claude --resume <id>`. The checkpoint in `handoff.md` now records
  `CLAUDE_CODE_SESSION_ID` and the directory, so a project touched from this release names its exact
  session. Older projects use the transcript search under `~/.claude`.
- **Command.** `research-dashboard [ROOT] [--port 8765] [--no-browser] [--claude-dir ~/.claude]`.
  The root defaults to `$RESEARCH_WORKSPACE`, else the one established root. No root or several
  roots is exit code 2. The server binds `127.0.0.1`, answers only requests that name that address,
  offers no write, and stops on Ctrl-C.
- **Constraints kept.** Standard library only, Python 3.9, no build step. The `python39-compat` CI
  job starts the server on 3.9 and requests the project list.

### 0.23.0 writing rules and advisory style findings

Project records now follow writing rules that ASD-STE100 inspired, and the validators give advice
when a living record does not. Nothing adds a field to `project.json`, so older launchers read
everything this release writes and simply give no advice.

- **Writing rules.** `references/writing-rules.md` holds 45 rules and a ten-term glossary. Thirteen
  rules come from the public list of STE rules and 32 are the project's own; each is marked. The
  file adds 774 words to every scenario that writes records. `references/writing-rules-extra.md`
  holds the preferred-word table and the STE rules the project does not apply, and is read only on
  demand. The project has no official copy of ASD-STE100, claims no compliance, and says so.
- **Advice, never a block.** For projects created on or after 2026-10-05T10:40:00Z, `research-validate`
  and `context --validate` report up to five findings per document and count the rest: sentences over
  25 words (20 for the task `verification` field and for numbered items in `handoff.md`), paragraphs
  over six sentences, preferred words, contractions, and `will`, `should` or `could`. The check reads
  the current specification, `architecture.md`, `handoff.md` and the task fields, in every status.
  It checks form only. About 40 of the 45 rules have no code check, because they need a parser.
- **Word budgets.** Each scenario budget rose by the 774 words. The alignment guard changed from
  10 percent below the 0.21.0 size to below it: alignment (repository) is 7,746 words against 7,813,
  a margin of 67 words.

### 0.22.0 one rule per transition, agreement tied to content, compact alignment

Fixes for eight findings of a review of 0.21.0, where the same transition was allowed or refused
depending on which command asked. Nothing adds a field to `project.json`, so a 0.21.0 launcher still
reads everything this release writes; it simply does not enforce the new rules. New checks judge only
the transition being committed: a task already `DONE` and a project already closed are never
re-judged.

- **Agreement is tied to content.** `workflow confirm` records a digest of the text the user agreed
  to beside its confirmation. Rewriting the specification or `architecture.md` afterwards makes the
  confirmation stale: the gate refuses `ALIGNING` to `PLANNING` and names the changed document, and
  `edit` and `round` return `stale_confirmations`. Decision history, the architecture link, the
  status word, the confirmation block and blank lines do not count as changes.
- **Finishing a task is one rule.** An `update` setting a task `DONE` is refused for a failed,
  foreign or ambiguous evidence record, as `task finish` always was. A reference the tool did not
  record cannot be judged: a warning for projects created before the cutoff, an error after it, and
  an observation-only finish must go through `task finish --observation`.
- **Closing a project is one rule.** `close` and an `update` to `DONE` refuse a recorded worktree
  with no keep or remove decision, as `finalize` did; `workflow readiness` and
  `research-validate --close` report the same finding once.
- **Worktree decisions can change.** `keep`, `accept_dirty` and `remove` may be recorded again on a
  kept worktree; the earlier decision is quoted into the decision history first, so the call needs
  the `spec` token. `accept_dirty` covers the paths dirty at that moment, and a new path is a closure
  finding. A removed worktree stays final.
- **Malformed worktree records** are findings, not a crash in validation.
- **Compact alignment.** `workflow confirm` accepts `kind: alignment`, one reply recorded against both
  document tokens, for a clear low-effort proposal. The full alignment reading path is 10.8 percent
  shorter (7,813 to 6,966 words) after removing duplicated procedure, and two pieces of guidance now
  load only when needed: `handoff-verifiers.md` and `memory-promotion.md`.
- **Tests.** The instruction budgets count every required read and a routing-drift test fails when a
  loaded reference links one that is neither counted nor classified; a complete current-project
  lifecycle runs through both launchers as subprocesses.

Compatibility: a project confirmed by 0.21.0 that has not yet left `ALIGNING` has no content digest;
0.22.0 refuses it with a message to confirm again. A project that already left `ALIGNING` is not
affected.

### 0.21.0 alignment gate and task stamps for new projects

Two changes that apply only to projects created on or after the release instant recorded in
`GATES_ENFORCED_FROM` (`workspace_lib.py`); every project that existed before it keeps the warnings
it always had, and no older launcher is locked out by the gate itself.

- **Alignment gate.** A new project may not leave `ALIGNING` (or `BLOCKED`) for `PLANNING` or
  `EXECUTING` until its seven specification sections are filled, `architecture.md` is agreed, and
  `workflow confirm` recorded both a requirements and an architecture confirmation. The refusal
  names each missing fact and the command that records it. Only that transition is gated; a reopen
  and a draft design revision mid-execution go through. It proves the tool's confirmation path ran,
  not that the user agreed.
- **Task stamps.** A new project's tasks carry `started_at` (first start; a restart after `BLOCKED`
  keeps it) and `finished_at`; `--backfill` sets `finished_at` only. The task graph prefers them to
  evidence stamps.

Compatibility: a launcher older than 0.21.0 cannot read a project whose tasks carry the stamps; it
reports the unexpected field and names a newer plugin as the likely cause. Update the plugin and
restart before resuming such a project.

### 0.20.0 validation agrees, observations, discoverability

- Standalone validation and the commit path now agree about finished work whose files moved: a
  finished task's missing required output or evidence file, and a finished project's missing working
  directory, are warnings on every path. 35 of 87 historical projects failed `research-validate` only
  for this; none do now, and no project that passed fails. A task becoming `DONE` still errors.
- A reopened project can record a new target worktree after the earlier one was removed, at a new
  path; only the latest target constrains the target root.
- `research-project record-observation` records a check with no command (an MCP read, a query) as an
  agent-attested entry, finished on only with `task finish --observation`; `--evidence` refuses it.
- `workflow <action> --schema` prints an action's allowed and required keys from the same table that
  validates it; input errors name the offending key and the action; `--help` names `research-project`.
- `list-projects` shows `created` and `updated` and takes `--older-than-days`.

Compatibility: nothing in this release adds a field an older launcher rejects. An older launcher sees
an observation entry as not selectable and refuses to finish on it.

### 0.19.0 recorder, handoff and launcher guards

Built from what 85 past projects actually tripped over:

- `record-evidence` refuses a relative path given to `research-validate` or `research-project`,
  exports `RESEARCH_PROJECT_DIR`, adds `--cwd` and `--dry-run`, and warns (without blocking) on
  evidence for a task that is not `RUNNING`, a heredoc or an unguarded pipe inside `bash -c`.
- `task finish --backfill --note` records work done before `task start` as two guarded commits.
- Handoffs gain a first-class `do_not` field, a stale-handoff banner, and a closure hint;
  `finalize` refuses a reflection that is not a post-mortem; a kept worktree can be recorded as
  removed.
- Every command warns on stderr when a cached, out-of-date plugin copy is running.
- `research-project stage` writes a triage-ready staged lesson; `promote-memory` is idempotent.

Compatibility: a handoff written with `do_not` cannot be read by an older launcher. Update the
plugin, restart Claude Code, and then resume projects.

### 0.18.1 effort scale

Effort in architecture proposals is rated low, medium or high per workstream and overall, anchored
on scope signals, and never estimated in hours or days. External waits are named as dependencies.

### 0.18.0 git worktree discipline

Every repository a project writes to gets a user-confirmed, recorded git worktree before the first
write (`workflow worktree`, `record` and `close`), and closure needs the user's commit and
keep or remove decision for each one. `project.json` gains an optional `worktrees` list; older
launchers cannot read a project that records one.

### 0.17.1 checkable handoffs

Handoffs follow the provenance, verifier-status and preservation rules in `handoff-writing.md`:
a claim the successor will rely on carries its source and observation time, and one that was not
checked is marked `UNVERIFIED` with the re-check.

### 0.17.0 execution change

Projects now use normal task execution and scoped native subagents. The automatic executor and
`run-auto`, `run-once`, `run-parallel`, and `enable-execution` commands are removed. New projects
create no `execution/` store or empty `tasks/`, `artifacts/`, or `reviews/` directories.
Existing idle v3/v4 projects remain supported without migration; historical files are untouched.
Resolve active legacy executor ownership with the previous compatible installation before upgrading.
This version preserves the ownership guard but cannot perform legacy executor recovery.


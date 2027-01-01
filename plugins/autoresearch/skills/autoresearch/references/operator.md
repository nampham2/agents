# Autoresearch operator reference

Load this file when you run a campaign as the operator. A worker never needs it. Every command
prints one JSON object on stdout (`"ok": true` or an `error` with `code`, `message`, `details`) and
a note on stderr; the exit code names the class: 0 success (a recorded reject or invalid evaluation
included), 2 usage, 3 refused, 4 configuration, 5 rejected submission, 6 ledger, 7 budget,
8 external, 9 lock timeout (`AUTORESEARCH_LOCK_TIMEOUT` seconds, default 30), 1 internal.

All commands below take the workspace from `--workspace PATH` or `AUTORESEARCH_WORKSPACE`; the
workspace is never inside the target checkout. It holds every campaign's ledger
(`campaigns/<id>/events.jsonl`), evidence, and the worker and evaluator git worktrees.

## 1. Connect a repository: profiles

A profile is committed in the target repository at `.autoresearch/profiles/<name>.yaml`. `init`
reads it from the base commit, never from the working tree, and pins its blob. `.autoresearch/`
is always protected; list any other harness files in `harness_paths`. The file name must equal
`name`. Files use a YAML subset (block and one-line flow maps and lists, quoted strings, comments;
no anchors, tags or multi-line flow) or plain JSON.

Minimal deterministic profile:

```yaml
# file: .autoresearch/profiles/bundle-bytes-v1.yaml
schema_version: 1
name: bundle-bytes-v1
mode: deterministic
entry:
  command: [python3, .autoresearch/score.py]   # argv list, or one string run by /bin/sh -c
  timeout_seconds: 300
checks:
  - {name: unit-tests, command: [python3, -m, pytest, -q], timeout_seconds: 600}
metric: {name: bytes, json_path: metrics.bytes, direction: lower}
harness_paths: [.autoresearch/]
workloads:
  search: {name: dev, path: traces/dev.jsonl}
```

Expanded noisy profile (paired latency, held-out inputs outside the repository):

```yaml
# file: .autoresearch/profiles/api-latency-v1.yaml
schema_version: 1
name: api-latency-v1
mode: paired-latency
entry:
  command: [python3, .autoresearch/bench.py]
  timeout_seconds: 900
  env: [LANG]                     # names passed through from the operator environment
checks:
  - {name: api-behavior, command: [python3, -m, pytest, -q, tests/api], timeout_seconds: 600}
  - {name: workload-completeness, command: [python3, .autoresearch/complete.py], timeout_seconds: 60}
metric:
  name: p95_ms
  json_path: metrics.p95_ms
  direction: lower
  minimum_gain: 1.0
  unit: ms
tie_policy: {candidate_order: submission_sequence}
harness_paths: [.autoresearch/]
artifacts:
  - {path: model.bin, required: false}
workloads:
  search: {name: dev-trace, path: traces/dev.jsonl}
  confirmation: {name: reserved-trace, path: /srv/autoresearch/reserved.jsonl}
  final: {name: sealed-trace, path: /srv/autoresearch/sealed.jsonl}
determinism: {baseline_repeats: 1}
measurement:
  pairs: 10
  warmup_requests: 200
  offered_load_rps: 50
  request_count: 2000
  concurrency: 8
  request_timeout_ms: 2000
  error_policy: count
  throughput_floor: {min_success_ratio: 0.99, min_rps: 45}
  quantile: {q: 0.95, method: nearest_rank}
  bootstrap: {resamples: 2000, confidence: 0.95, seed: 1}
  order_seed: 7
  block_size: 1
```

The harness runs in a clean evaluator worktree with `PATH`, `HOME`, a fresh `TMPDIR`, the names in
`entry.env`, and: `AUTORESEARCH_RESULT_FILE` (write
`{"schema_version": 1, "metrics": {"<name>": <number>}}` there), `AUTORESEARCH_WORKLOAD`,
`AUTORESEARCH_WORKLOAD_PATH`, `AUTORESEARCH_EVALUATION` and `AUTORESEARCH_ROLE`. In paired mode each
run also gets `AUTORESEARCH_PAIR` and `AUTORESEARCH_ARM` and appends one line to
`AUTORESEARCH_MEASUREMENTS_FILE`:
`{"requests_sent", "ok", "errors", "timeouts", "duration_s", "samples_ms": [...]}`. Only these
files supply a score; stdout is diagnostic. A check passes on exit 0.

## 2. Contracts

A contract freezes one campaign: objective, editable scope, profile and limits. Unknown keys are
refused. The minimal contract:

```yaml
# file: bundle.yaml
task_id: bundle-size
objective: Reduce packaged bytes while preserving behavior.
mutable_paths: [src/]
evaluation: {profile: bundle-bytes-v1}
budget: {max_trials: 8}
```

The expanded contract (values given here must equal the profile's; `minimum_gain` may only raise
it):

```yaml
# file: api-latency.yaml
schema_version: 2
task_id: api-latency
objective: Reduce successful-request p95 latency at fixed offered load.
mutable_paths: [src/]
required_checks: [api-behavior, workload-completeness]
evaluation:
  profile: api-latency-v1
  mode: paired-latency
  metric: p95_ms
  direction: lower
  minimum_gain: 1.5
  search_workload: dev-trace
  confirmation_workload: reserved-trace
  final_workload: sealed-trace
budget:
  deadline_minutes: 180
  model_token_cap: 300000
  per_attempt_tokens: 100000
  evaluator_compute_minutes: 120
  reserved_confirmation_minutes: 30
  maximum_active_workers: 1
  maximum_active_timing_runs: 1
search:
  policy: serial
  max_consecutive_branch_failures: 3
  reset_after_rejections: 3
host:
  permission: allowlist
  max_turns: 50
  timeout_minutes: 30
  git_identity: {name: autoresearch-worker, email: autoresearch@localhost}
```

Other keys: `allow_symlinks` (false), `allow_mode_changes` (true), `base` (default `HEAD` of
`--repo`), `retro_profile`, `host.name` (the default headless host, another adapter name, or `none`
for interactive or optimizer-only campaigns; `init` lists the accepted names when one is wrong),
`host.model`, `host.thinking`, `host.tools`, `host.kill_grace_seconds` (5), `host.persist_session`
(true), `host.extra_args`, and `host.plugin_dir` / `host.skill_path` to point a worker at a
working-tree copy of this plugin for a smoke test.

### Onboarding test

Before a real campaign, prove the profile:

1. `autoresearch init --contract bundle.yaml --repo /path/to/repo` runs the baseline; its
   `baseline.score` must equal the number the maintainer gets from the normal entry point.
2. `autoresearch evaluate --campaign C --repeat <baseline evaluation>` must reproduce it; a
   mismatch pauses the profile (`profile_paused`).
3. Open an interactive attempt (section 4), commit a change that breaks a required check and
   submit it: `evaluate` must record it invalid and keep the incumbent.

## 3. Budgets

`max_trials` counts attempts, retries included (one submission per attempt by default,
`search.max_submissions_per_attempt`). `model_token_cap` defaults to `per_attempt_tokens x
max_trials`; input, output and cache-write tokens are charged, cache reads and cost are recorded.
Each attempt reserves `per_attempt_tokens` and its wall time (`host.timeout_minutes`) before it
starts; the actual usage replaces the reservation, or the whole reservation stays charged when the
host reports none. `evaluator_compute_minutes` includes `reserved_confirmation_minutes` (required
in paired mode). `deadline_minutes` is wall clock from `init`. An attempt that would exceed a cap
is refused (`admission_refused`, exit 7), and `run` stops with `budget_exhausted`; an overshoot by
a running attempt is reported, never hidden. `status` shows remaining, reserved and charged.

## 4. Running a campaign

```bash
export AUTORESEARCH_WORKSPACE="$HOME/autoresearch"
autoresearch init --contract bundle.yaml --repo /path/to/repo      # prints the campaign id
autoresearch run --campaign bundle-size-20270101-001 --max-attempts 4
autoresearch status --campaign bundle-size-20270101-001
autoresearch report --campaign bundle-size-20270101-001 --format markdown --write
```

- `init` refuses before writing anything when the contract or profile is wrong; `--no-baseline`
  defers the baseline, `--campaign-id ID` names the campaign.
- `run` dispatches headless workers under the policy until a stop reason: `budget_exhausted`,
  `paused`, `cancelled`, `blocked`, `idle`, `policy_complete` or `max_attempts`. Only one `run` per
  campaign holds its run lock (`runner_active`).
- Launched from an agent tool with a timeout, start `run` detached, with `nohup` or as a background
  job, and read its output file. SIGINT, SIGTERM or SIGHUP stops `run`: it kills its live workers,
  ends their attempts `cancelled` with their usage charged, and exits 128 plus the signal number.
- `pause --campaign C [--branch B] [--reason TEXT]`, `resume --campaign C [--branch B]` and
  `cancel --campaign C [--reason TEXT]` record the intent first; a live `run` acts on it at its next
  checkpoint. Cancel kills live attempts and asks a command backend to cancel its jobs.
- A worker that asks a question blocks its branch (`run` stops with `blocked`). Read it in
  `status`, then `autoresearch answer --campaign C --branch B --text "..."` (or `--file PATH`) and
  `run` again: the branch resumes from its own tip with a recovery packet.
- Interactive attempt: `autoresearch attempt --campaign C [--branch B]` reserves an attempt,
  creates its worktree and prints `shell`, a `cd ... && export ...` line. Run the worker commands
  in a separate shell with that environment (operator commands refuse while
  `AUTORESEARCH_ATTEMPT` is set, `operator_in_attempt`), then
  `autoresearch attempt --campaign C --close <attempt> [--reason TEXT]` from the operator shell.
  Submissions from it are decided with `autoresearch evaluate --campaign C --submission S`.
- `evaluate --campaign C` takes one of `--submission S`, `--baseline`, `--repeat EVAL` or `--final`.
  `--final` runs the leader once on the final held-out workload; a second run on the same final
  set is refused (`final_used`).
- `report` prints the completion report (baseline and final confirmed scores, exact commits,
  versions, checks, spend, failed attempts, decision); `--write` also writes
  `campaigns/<id>/derived/summary.md`. `compare [--task T] [--campaign C ...]` groups closed
  campaigns by policy, host and model with median confirmed score and cost.

## 5. Policies

`search.policy` picks one scheduler:

- `serial` (default): one trunk worker; after `reset_after_rejections` rejections the next attempt
  restarts from the leader; a branch pauses after `max_consecutive_branch_failures` failures.
- `fresh-starts`: independent branches from the baseline sharing the budget, `fresh_starts.width`
  at a time.
- `fork`: a serial trunk with rounds of fresh branches. Presets: `local-pilot` (trunk to 50%, one
  two-way round of 10% per branch, then trunk) and `paper` (four starts, four-way fan-outs at 33%
  and 66%, about 6% per branch); `starts`, `width`, `fanout_at`, `branch_fraction` and
  `trunk_until` override the preset. A round freezes the leader, gives every branch the same
  packet and allocation, closes at its cutoff plus `search.round.result_grace_minutes`, records
  missing and late submissions and promotes at most one winner.
- `optimizer`: each trial asks an external optimizer for parameters, writes them to `params_file`
  (inside `mutable_paths`), commits and submits. `search.optimizer.worker: true` hands the
  parameters to a headless worker instead.

```yaml
# file: bundle-fork.yaml
task_id: bundle-fork
objective: Reduce packaged bytes while preserving behavior.
mutable_paths: [src/]
evaluation: {profile: bundle-bytes-v1}
budget: {max_trials: 12, maximum_active_workers: 2}
search:
  policy: fork
  fork: {preset: local-pilot, width: 2}
  round: {result_grace_minutes: 0}
```

```yaml
# file: bundle-optimizer.yaml
task_id: bundle-tune
objective: Tune the packer settings for fewer bytes.
mutable_paths: [src/]
evaluation: {profile: bundle-bytes-v1}
budget: {max_trials: 20}
search:
  policy: optimizer
  optimizer:
    command: builtin:random        # or an argv list of your own optimizer
    params_file: src/params.json
    seed: 0
    space:
      level: {type: int, low: 1, high: 9}
      window: {type: float, low: 0.1, high: 10.0, log: true}
      codec: {type: choice, choices: [gzip, brotli]}
host: {name: none}
```

Optimizer protocol: the command gets one JSON request on stdin per message and prints one JSON
answer (60 s timeout, exit 0). `{"protocol": "autoresearch-optimizer/1", "op": "ask", "seed", "n",
"space", "direction", "history": [{"trial", "params", "score", "status"}]}` is answered with
`{"trials": [{"params": {...}}]}`; `"op": "tell"` carries one history item as `trial` and is
answered with `{"ok": true}`. It is stateless: the whole history comes every time. An answer
outside the space ends the trial as `optimizer_invalid`. `autoresearch optimizer-random` is the
reference random search; pipe a request into it to test your own optimizer's shape.

## 6. Evaluations that outlive the agent: the command backend

Set `backend.kind: command` in the profile. The runner persists the evaluation request and its
reservation, then runs your commands with `AUTORESEARCH_EVAL_ID` (`<campaign>/<evaluation>`, the
idempotency key), `AUTORESEARCH_HANDLE`, `AUTORESEARCH_COMMIT`, `AUTORESEARCH_REF`,
`AUTORESEARCH_REPO` and `AUTORESEARCH_RESULT_FILE`. Each prints one JSON object:

- `submit`: `{"handle": "<job id>", "state": "queued"}`.
- `status`: `{"state": "queued" | "running" | "succeeded" | "failed" | "not_found" | "unknown"}`;
  a terminal answer adds `result` (the harness result object) or `result_file`, `checks`
  (`{"<name>": {"status": "pass", "exit_code": 0, "seconds": 12}}`; an unreported check fails),
  and optionally `queue_seconds`, `execution_seconds`, `billed_seconds`, `timed_out`.
- `cancel` (optional): any JSON object; the reservation stays until `status` reports the end.

A status lookup precedes every submit, so a lost response never launches a second job; an answer
the runner cannot resolve makes the evaluation `unknown` and holds its reservation. Advance
evaluations with `autoresearch poll [--campaign C]`, unattended from a scheduler, for example
`autoresearch --workspace "$HOME/autoresearch" poll` every `poll_interval_seconds`. Polling uses no
model turns; late completions are fenced and duplicates record one decision.

```yaml
# file: .autoresearch/profiles/train-loss-v1.yaml
schema_version: 1
name: train-loss-v1
mode: deterministic
entry: {command: [python3, .autoresearch/train.py], timeout_seconds: 86400}
checks:
  - {name: smoke, command: [python3, .autoresearch/smoke.py], timeout_seconds: 600}
metric: {name: loss, direction: lower, minimum_gain: 0.01}
workloads:
  search: {name: full-data, path: data/manifest.json}
backend:
  kind: command
  submit: [ci-eval, submit]
  status: [ci-eval, status]
  cancel: [ci-eval, cancel]
  poll_interval_seconds: 600
  command_timeout_seconds: 60
```

```yaml
# file: train.yaml
task_id: train-loss
objective: Lower validation loss of the full training run.
mutable_paths: [model/]
evaluation: {profile: train-loss-v1}
budget: {max_trials: 6, deadline_minutes: 10080, max_outstanding_evaluations: 2}
search: {round: {result_grace_minutes: 120}}
```

## 7. Segments

A comparison is valid only inside one segment: same evaluator, workloads and environment. When
one changes (a new profile revision, an invalid baseline, evaluator drift), the campaign pauses and
`resume` without a flag refuses (`campaign_paused`). Commit the fix, then
`autoresearch resume --campaign C --new-segment [--base REV]`: it re-resolves the profile at `REV`
(default the leader's commit), opens the next segment and establishes its baseline before any
comparison. Decisions never compare across segments.

## 8. Retrospectives

A retro profile lives in the workspace at `retro/profiles/<name>.yaml`. It names comparable work
(task-id prefixes, one evaluation profile, one repository), a task set, tolerances, an allowance
and a canary:

```yaml
# file: $AUTORESEARCH_WORKSPACE/retro/profiles/bundle-quality.yaml
schema_version: 1
name: bundle-quality
scope:
  task_family: [bundle-]
  evaluation_profile: bundle-bytes-v1
  repo: /path/to/repo
host: {max_turns: 30, timeout_minutes: 20}
task_set:
  discovery:
    - {contract: /path/to/contracts/bundle.yaml, seed: 1}
  confirmation:
    - {contract: /path/to/contracts/bundle.yaml, seed: 2, incumbent_succeeds: true}
primary_outcome: cost
tolerances:
  quality_min_gain: 0.02
  quality_max_loss: 0.0
  cost_min_saving: 0.15
  cost_max_increase: 0.10
  time_max_increase: 0.25
allowance:
  review_tokens: 200000
  experiment_trials: 16
  canary_campaigns: 4
canary: {size: 2, expiry_days: 30}
cadence: {min_interval_hours: 168, min_new_campaigns: 1}
editable: [prompt, handoff, search_defaults, tools]
```

`autoresearch retro --profile bundle-quality [--dry-run]` runs one pass: with no newly closed
campaign it stops before any worker starts. Otherwise an analysis worker proposes an overlay, the
incumbent and candidate run the task set under matched budgets, and a winner is canaried, then
expanded, rolled back or expired. An overlay may only append prompt text, choose the handoff
format, lower the search defaults and narrow the approved tools; anything else becomes a recorded
proposal for you. Overlay revisions are immutable and each campaign pins one at `init`. Schedule
the same command to run it unattended.

## 9. Recovery

After a crash, a killed runner or a suspicious ledger, run
`autoresearch recover --campaign C`. It truncates and preserves a torn ledger tail, stops on real
corruption (`ledger_corrupt`, exit 6), ends lost attempts, reconciles interrupted and backend
evaluations, rebuilds the pinned refs and derived views and lists unreproducible submissions. Then
`status` and `run` continue. `run` also reconciles stray attempts before it dispatches.

## 10. Target repository pointer

`autoresearch pointer` prints a short section for the target repository's `CLAUDE.md` (the
default) and `autoresearch pointer --for agents` the same for its `AGENTS.md`. It tells agents
there where profiles live and which four commands a campaign worker may use. Paste it yourself;
the command writes nothing.

## 11. Real-host notes

- Workers run as your OS user in linked worktrees under the workspace. This is lightweight
  isolation, and the operator/worker split guards against mistakes, not against a hostile worker.
  The scope check and the clean evaluator keep an honest worker's results trustworthy, but a worker
  with a shell can read any file your user can read, unset `AUTORESEARCH_ATTEMPT` and call operator
  commands, write the ledger, evidence and artifacts in the workspace (including a result a
  running evaluation has not recorded yet), and set git configuration that the target checkout
  shares with its worktrees. Use a container or a separate user when you need an enforced boundary.
- `host.permission: allowlist` (default) passes `host.tools` as the worker's allowed tools and turns
  permission prompts off, so a tool outside the list is denied, never prompted; an unattended
  session cannot hang on a question.
- `host.permission: bypass` skips the host's permission checks entirely. Only adapters that support
  it accept it (`init` refuses otherwise), and it is recorded in the frozen contract as a risk you
  approved. Opt in only for a disposable checkout and workspace.
- `host.extra_args` cannot carry a flag that sets permissions or tools (`init` refuses it with
  `contract_invalid`, in the `--flag=value` spelling too): choose them with `host.permission` and
  `host.tools`, so the frozen contract records what the worker may do.
- `init` records the host's `--version`; usage is read from the host's output, and a session whose
  usage cannot be read keeps its whole reservation charged.
- Real pilots spend model tokens and evaluator time: start with a small `max_trials` and check the
  first `report` before raising it.

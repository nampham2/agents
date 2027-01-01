# Autoresearch with Claude Code and Pi

**Implementation design · Revised 31 December 2026 · Proposed**

**Status:** implemented as the `autoresearch` plugin in [`plugins/autoresearch`](../../plugins/autoresearch); the runner CLI is `autoresearch` (this design's `ar`, renamed because `/usr/bin/ar` exists).

Build a runner that can answer three questions after any experiment: Which exact code ran? What independent evidence supports the result? Which decision survived a restart? Start with serial trials. Enable fresh-context branching per task once it earns its cost in a matched-budget pilot.

## Operating model and rule budget

The default is one CLI invocation, one serial worker, one clean evaluator and one local event file. The coordinator is a function in the runner. A campaign can finish with the agent offline after submission. A new task supplies an objective, editable scope, evaluator profile and spending limit. The runner resolves versions and fills in host defaults once at launch. A deterministic submission needs one authoritative evaluation. Reuse an existing result only when the exact submission, evaluator, inputs, checks and relevant environment match.

Keep **four standing rules** in the shared worker protocol. The runner enforces them in code so workers can spend their context on the experiment.

| Standing rule | What it buys |
|---|---|
| Work within the approved scope and budget. | Predictable authority and cost, including retries. |
| Score an identifiable submission with an independent, pinned evaluator. | A score another person can verify. |
| Promote only when the declared comparison and correctness checks pass. | An incumbent that survives invalid or inconclusive results. |
| Persist the evidence and decision before announcing a winner. | A single recoverable answer after interruption. |

Four is a design budget for shared obligations. Count any recurring instruction a worker or operator must remember, wherever it appears. Keep implementation details and tests beside the code. A task-specific exception lives in its profile and ends with that profile. Before adding a standing rule, identify the observed failure or opportunity, how often it occurs, and what the rule would cost every future run in time, tokens or attention. Try deleting an instruction, fixing the implementation or changing a scoped default first. Fold a proven change into an existing rule where possible. Expanding the shared budget is an explicit design decision. The retro can automatically retire redundant profile instructions.

| Activate when | Extra machinery |
|---|---|
| Task has a deterministic grader | Serial loop, clean score and compact decision record. |
| Repeat measurements vary enough to change a decision | Paired confirmation and a reserved measurement budget. |
| Concurrent branches or remote retries are enabled | Resource reservations, round closure and attempt reconciliation. |
| A cross-workload improvement is claimed | Independent confirmation on untouched workloads. |
| Closed runs accumulate and a retro allowance is configured | A bounded background retro using the same runner. |

## 1. Research basis and scope

| Source | Finding | Design consequence |
|---|---|---|
| Cai et al., *Fork-and-Flush* | Across 13 tasks, normalized mean scores were 0.78 for fork-and-flush, 0.47 for serial, and 0.54 for best-of-four. The 66.0% and 44.4% relative gains refer to this aggregate. The method had the best mean on 12 tasks. An 11-task ablation scored 0.45 for serial, 0.55 for flush only, 0.57 for fork only, and 0.71 for both. | Test branching locally. The authors used deterministic graders, GitHub Copilot CLI and budgets based on token credits. Gains on noisy latency workloads, Claude Code or Pi need separate evidence. [Paper, §§2–5](https://arxiv.org/html/2610.07447v1) |
| Karpathy, *autoresearch* | A serial agent edits training code, commits, measures validation bits per byte, and records the outcome in a TSV. Crashes have a separate status and a numeric placeholder. | Keep the inexpensive serial workflow. When importing a crash, store a null score so it can never win. [Original protocol](https://github.com/karpathy/autoresearch/blob/master/program.md) |
| Ferreira et al. | CMA-ES and TPE outperformed pure LLM agents in the fixed tuning space studied. A hybrid that exposed optimizer state to an LLM performed best in their experiments. | Include a classical optimizer when the search space is primarily numeric. [Paper](https://arxiv.org/abs/2603.24647) |
| Chen et al., *MLR-Bench* | Agents sometimes reported fabricated or invalidated results in open-ended ML tasks. | Use runner-produced evidence for decisions. Require human review for claims about scientific significance. [Paper](https://arxiv.org/abs/2505.19955) |
| Jabbarvaziri, *Remember, Don’t Re-read* | Persistent state reduced tokens by 90% and 52% on two workloads compared with rereading full history. | Give new sessions a short factual handoff and access to indexed records. Those measurements do not establish an optimal handoff for branching. [Paper](https://arxiv.org/abs/2606.14945) |
| AIDE | Tree search over code variants allows intermediate solutions to be revisited and refined. | Retain a branch’s working tip separately from its best verified submission. A full tree-search scheduler is optional. [Paper](https://arxiv.org/abs/2502.13138) · [Implementation](https://github.com/WecoAI/aideml) |

Use this design for objectives with executable checks and repeatable measurements. A faster implementation that silently changes API behavior is ineligible. A benchmark gain supports a claim about the measured workload. Claims about other workloads require independent evaluation.

## 2. Ownership and execution

```mermaid
flowchart TD
    H["Human approves objective and budget"] --> C["Coordinator"]
    C --> W["Claude Code or Pi worker"]
    W --> S["Immutable submission"]
    S --> E["Clean evaluator"]
    E --> D["Evidence and decision"]
    D --> C
    D --> R["Report and audit history"]
```

| Owner | Responsibilities |
|---|---|
| Human | Approve the objective, acceptable behavior, measurement method, budget and final use. Resolve ambiguity or a behavior tradeoff. |
| Coordinator | Freeze the contract, reserve budget, pin commits, dispatch attempts, authorize evaluations, close rounds and record decisions. |
| Worker | Explore in the assigned Git worktree, make commits, request development scores and submit candidates. May keep working from a temporary regression. |
| Evaluator | Materialize the exact submission in a clean environment. Run pinned checks and measurements. Emit structured results and raw evidence. |
| Host adapter | Launch, resume or cancel one bounded session. Report process outcome, usage and transcript location. A successful process exit does not imply a valid submission. |

### Git worktrees for Claude Code and Pi

The runner creates one linked Git worktree per active branch from the assigned commit. Launch Claude Code or Pi with that worktree as its working directory. A serial worker can keep its worktree across trials. Each parallel branch gets its own directory, index and working tip. The operator’s checkout, including any uncommitted changes, stays in place. Local edits intended for the experiment must first be included in the assigned commit.

For example, from the project repository, with the assigned full commit ID in `parent_sha`:

```bash
git worktree add --detach ../ranker-r042 "$parent_sha"
```

The worker edits, tests and commits there. At submission the runner resolves the full commit ID and pins the candidate before cleanup. A slow CI evaluation can then continue from the pinned revision after the worker exits. For a paused attempt retain its worktree and record the path for resume. Once the attempt is closed, evidence is retained and pending edits have been accounted for, remove the runner-created worktree with `git worktree remove ../ranker-r042`. If Git reports a dirty worktree, preserve it for inspection.

Use this lightweight mode for trusted local workers. Linked worktrees share ordinary refs, objects and repository configuration, and processes running as the same OS user share that user’s access. The coordinator records the authoritative leader in its ledger. When an enforced trust boundary is needed, use separate permissions for the coordinator and the existing CI evaluator. [Git worktree documentation](https://git-scm.com/docs/git-worktree)

## 3. Experiment contract

A small deterministic task can start with this contract. The named profile provides the pinned grader, checks, metric direction, tie policy and timeout. The local adapter supplies a bounded model allowance per trial. The trial cap also bounds retries. Persist the resolved contract once so subsequent runs can reproduce it.

```yaml
task_id: bundle-size
objective: Reduce packaged bytes while preserving behavior.
mutable_paths: [src/]
evaluation: {profile: bundle-bytes-v1}
budget: {max_trials: 8}
```

The following expanded contract illustrates a noisy latency pilot. Calibrate the measurement plan on the target host before adopting the numbers.

```yaml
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
  minimum_gain_ms: 1.0
  search_workload: dev-trace
  confirmation_workload: reserved-trace
  final_workload: sealed-trace
budget:
  deadline_minutes: 180
  model_token_cap: 300000
  evaluator_compute_minutes: 120
  reserved_confirmation_minutes: 30
  maximum_active_workers: 3
  maximum_active_timing_runs: 1
search:
  policy: serial
  max_consecutive_branch_failures: 3
```

At initialization, resolve all symbolic profile, workload and check names to immutable versions. Record the base commit, allowlist, evaluator and check digests, dataset and dependency digests, runtime image, hardware profile, model, reasoning settings and prompt version. For a latency campaign the measurement profile specifies warm-up, offered load, request count, concurrency, timeout and error handling, throughput floor, quantile definition, repeat count, comparison rule and tie policy. Refuse to start when any required setting is missing. Run checks and measure the baseline first. A changed evaluator, workload or environment starts a new comparison segment with a new baseline.

**In the expanded profile, four separate limits** govern elapsed time, aggregate model use, evaluator compute, and concurrency. The confirmation reserve is part of the total evaluator budget. Allocate a per-attempt limit before launch and enforce a campaign-wide cap across concurrent reservations. Meter failed attempts and retries against the same budget. Store actual consumption separately from reservations. When provider usage is unavailable, retain the conservative reservation until reconciled. Record worker-minutes as well as elapsed time. Three concurrent 25-minute sessions consume up to 75 worker-minutes.

### Connecting an existing repository

A repository can have several experiment profiles. Choose by objective: the same service might use a quick binary-size check for one campaign and a two-day traffic replay for another. Use the repository's existing contributor instructions to tell Claude or Pi how to edit, build and run development tests. Point the profile at existing commands, CI workflows or experiment services. A new task usually needs a small configuration entry. Write adapter code only when the runner cannot already submit to the backend or interpret its results.

| Layer | Repository supplies | Runner consumes |
|---|---|---|
| Development | Existing setup instructions, writable paths and suggested fast tests. The worker decides when to run them while editing. | A candidate commit and any declared artifacts. |
| Evaluation | Versioned entry point, inputs, resource requirements and result mapping. Existing systems can run several jobs or produce multiple metrics. | One result bound to the exact candidate and evaluation profile, with check outcomes, metrics, usage and evidence links. |
| Decision | An objective-specific comparison, including eligibility checks, constraints and treatment of uncertainty. | A reproducible decision against a comparable incumbent. If there is no defensible automatic comparison, present the evidence for human selection. |

**Onboarding test.** Run the profile on a known baseline through its normal entry point. Check that the runner reads the same result as the repository maintainer, that the evidence identifies the tested revision, and that a known failing check makes a submission ineligible. Pin the workflow or wrapper separately when candidate code could alter it. Reuse an existing baseline only when its input and profile identity match the current comparison.

### Evaluations that outlive the agent

The evaluator adapter exposes one operation to the core: submit an immutable candidate under an evaluation ID. A local command can return the terminal result inline. A remote backend can return a durable job handle. Only the latter needs status lookup and cancellation support where available. A scheduler callback or occasional poll advances the existing ledger; polling consumes no model turns. On completion the runner validates the result and wakes a worker only if another experiment is warranted.

| Example profile | Development feedback | Authoritative evaluation |
|---|---|---|
| Frontend bundle | Native unit tests and a local build | Build the pinned commit in a clean environment and measure emitted bytes. One synchronous result can be sufficient. |
| API latency | Unit tests and a short local load test | Schedule an hours-long paired replay on a reserved host. Use the native profiler and retain raw timing samples. |
| ML training | Small-data smoke run | Submit a full training job to the existing scheduler. Store its job handle and checkpoint references, release the agent slot, then collect metrics and evidence when the job finishes days later. |

**Durability follows the job lifetime.** Before remote submission persist the evaluation ID and budget reservation. Use that ID as the backend idempotency key or a searchable job label. On restart or a lost response, reconcile it before submitting again. If the backend cannot resolve an ambiguous launch, surface it as unknown and hold the reservation. Expose queued, running and terminal states. A delayed or missing heartbeat prompts reconciliation and never supplies a score. A duplicate completion records one decision. On cancellation, stop new work and request backend cancellation. Keep accounting until the backend confirms termination. Fence late completions against the original campaign and incumbent.

**Choose feedback frequency by cost.** For a multi-day evaluation, cap outstanding full jobs according to capacity and reserve enough compute for a final decision. Track queue wait, execution time, agent time and billed compute separately. Give the campaign a deadline long enough for queueing and execution, or explicitly close with outstanding candidates recorded as unconfirmed. Development checks may reject broken candidates early or rank finalists cheaply. A short run can replace a full evaluation only when the frozen profile explicitly accepts it as authoritative for that objective. Without a useful proxy, evaluate fewer candidates. An expensive baseline or uncertain comparison may use the entire pilot budget; report that outcome without promoting.

## 4. Submission and evaluation

1. **Identify.** In a serial run, bind the submission to the campaign, expected parent and full candidate commit ID. Add round, job and attempt identifiers when work can fan out or be retried remotely. A round parent is the common starting checkpoint. The candidate may have several intervening commits.
2. **Verify and pin.** Resolve the submitted commit in the shared repository (import it when the worker is remote), verify that it descends from the assigned parent, and pin the commit before removing any worker directory. Preserve the baseline and all submissions promised for audit. Record a manifest for required non-Git artifacts with digest and retention location. Provision credentials separately.
3. **Check the full change.** Compare the candidate tree with the round parent. Enforce the mutable-path allowlist for additions, removals, renames, file types and mode changes. Reject disallowed symlinks or submodules. Verify the trusted contract, checks, scorer and dependencies separately. A short list of protected filenames is insufficient.
4. **Evaluate cleanly.** Use a clean evaluator worktree or CI checkout at the pinned submission, the frozen runtime and only the declared artifacts. The worker’s untracked files, caches and local configuration must not affect authoritative evaluation. Run candidate code with restricted access. Keep the evaluator’s output channel, canonical Git refs, credentials, reserved data and ledger outside candidate write access.
5. **Record evidence.** The trusted harness owns the inputs and collects the observations. It writes one structured result bound to the submission and profile. Save raw measurements, check outcomes, exit status, resource use and log digests. Candidate stdout is diagnostic. Missing, duplicate, malformed or non-finite measurements invalidate the evaluation.
6. **Decide.** The coordinator verifies evidence and remaining budget, applies the mode-specific rule below and records an explicit promotion, rejection, inconclusive result or closed round with no promotion.

### Deterministic scores

Require passing checks and a finite metric under the same frozen profile. Compare the signed improvement in the declared direction against the minimum worthwhile gain. Ties with the incumbent retain the incumbent. Break equal qualifying candidate scores by a stable rule fixed at initialization, such as submission sequence. If repeat runs of a supposedly deterministic evaluator disagree, pause the profile and investigate.

### Noisy scores, including p95 latency

Use development scores to shortlist candidates. Before opening confirmation data, choose one finalist per round and freeze its commit. Use a reserved timing worker and interleave paired incumbent and finalist runs, randomizing their order within each pair. Keep warm-up and load identical. Count errors, omissions and timeouts and require the throughput floor. An apparent p95 improvement obtained by dropping slow requests fails the checks.

For example, define each pair’s gain as incumbent p95 minus finalist p95. Estimate the median paired gain and its prespecified lower confidence bound by resampling independent run pairs. Choose the number and spacing of pairs using baseline-versus-baseline variation and the target effect. If runs remain correlated, measure in independent blocks and analyze blocks. Freeze the repeat count, uncertainty method and decision threshold before seeing finalist scores. Promote only if the lower bound clears the minimum gain and all behavioral checks pass. An inconclusive result leaves the incumbent in place. Reserve enough budget to finish the chosen procedure.

Repeated confirmation queries can themselves guide search. Use fresh reserved samples across rounds where possible, limit queries, and evaluate the final selected candidate once on untouched inputs before claiming generalization. If the final result disappoints, report both scores. Reusing the final inputs for the next round requires a new untouched final set.

## 5. Search, checkpoints and fresh contexts

| Pointer | Meaning |
|---|---|
| Working tip | Latest committed state the branch may continue exploring. It can include a neutral refactor or temporary regression. |
| Best verified submission | Best eligible submission for that branch under its recorded evaluation stage. Always display whether its evidence is development or confirmation. |
| Global leader | Incumbent selected by a durable coordinator decision. Pin it and its evidence. Only a confirmed result can become leader in noisy mode. |

The serial policy starts one worker from the baseline. Each trial records a hypothesis, parent, change, submission and outcome. The worker can use a bounded sequence of changes before returning to its best checkpoint. End on budget exhaustion, cancellation, a broken evaluation profile or a human decision.

The optional fork policy freezes the leader, artifacts and remaining budget at a scheduled checkpoint. Allocate equal exploration budgets and issue the same initial prompt to fresh sessions. Close the round at its deadline. For an asynchronous backend, distinguish the submission cutoff from the result deadline. Persist admitted job handles at cutoff and decide once their results arrive or their result deadline passes. Record missing and late submissions, apply the predefined eligibility rule to timely completed work, and retain the incumbent if no finalist qualifies. Under deterministic scoring the coordinator can rank all verified candidates directly. Under noisy scoring it ranks development results and confirms one finalist. Persist losing submissions and logs before cleanup.

**Paper schedule.** Four starts from empty workspaces, followed by four-way fan-outs at 33% and 66% of the total budget. Each exploration branch received about 6% of the global budget. The paper selected using the best score along a lineage and reported the best score found across trajectories. **Local pilot.** A serial trunk and one small fork from a verified checkpoint are a separate policy. Record the width, cadence, exploration allocation and what state the winner continues from. For the pilot, continue from the promoted commit. Role-specific prompts and cross-branch advice are separate experiments. [Method and configuration](https://arxiv.org/html/2610.07447v1)

**Fresh branch packet.** Supply the objective, checkpoint ID, verified artifact manifest, constraints, evaluator contract, score stage, budget and submission interface. Offer read-only factual records on demand. Omit the previous transcript, recommended next move and assigned strategy. **Recovery packet.** When resuming the same attempt, restore its own working tip, session ID, artifacts and remaining budget. If the session is lost, record a new attempt and its actual starting context.

## 6. Ledger, evidence and crash recovery

For the single-host pilot, use one coordinator writer and one append-only JSONL ledger per campaign outside the worker worktrees. Git retains source. Store detailed evidence separately. A compact summary, index, UI and leader pointer can all be rebuilt. A Pi or Claude transcript is useful for debugging and optional for replaying a decision.

```text
campaigns/<campaign-id>/
  contract.yaml
  events.jsonl
  evidence/<evaluation-id>/result.json
  evidence/<evaluation-id>/measurements.jsonl
  evidence/<evaluation-id>/stdout.log
  artifacts/<digest>
  derived/summary.md
```

Every event has a unique ID, schema version, campaign ID, sequence and timestamp. Include the applicable segment, round, job, attempt, submission and evaluation IDs. Store the job ID across retries and allocate a new attempt ID for each execution. For a local serial run, record the resolved contract and framework revision once, then the candidate, parent, outcome, cost, evidence location and decision per trial. Record reservations, attempts, pauses and round closure when those operations occur. Retain verbose output for diagnosis on demand. Keep the measurements and artifacts needed to verify each decision. Rejection, crash and timeout records have explicit status. Failed measurements have null scores.

A promotion decision records the expected previous leader, candidate commit, evidence IDs, decision rule and reason. Persist and flush evidence and pin the candidate first. Under the coordinator lock, check the active attempt, round, current leader and duplicate decision ID. Append and durably flush the decision. Publish derived views afterward. A crash before the durable decision leaves the previous leader authoritative. A crash afterward replays to the winner. Ignore or repair only an incomplete trailing record under exclusive recovery. Stop on corruption in the middle. Preserve the damaged bytes for diagnosis.

For a durable worker pool, use the existing coordinator store as the sole authority. In one transaction check the expected leader and round, insert the unique decision and update the leader. Export JSONL for inspection. Use a unique dispatch key, reconcile ambiguous launches with the worker before redispatch, fence expired attempts, and deduplicate completion and usage events. Retain the actual cost of a late attempt even when its submission is ineligible for promotion.

| Interruption | Coordinator behavior |
|---|---|
| Worker OOM, timeout or malformed candidate output | End the attempt, stop its supervised process group, record usage and preserve evidence. Retry within the original campaign budget. Pause the branch at its failure limit. |
| Baseline invalid, evaluator drift or broken check infrastructure | Pause the campaign. Re-establish the profile and baseline before more comparisons. |
| Missing artifact during recovery | Mark the submission unreproducible, keep the incumbent and surface the missing digest. |
| Duplicate, late or stale completion | Record it once, reconcile actual usage and exclude it from a closed round or replaced attempt. |
| Pause or cancel | Persist intent before dispatching more work. Pause at a checkpoint or terminate on cancellation. Fence any late decision and report completed evidence. |
| Human input needed | Mark the branch blocked, release compute and retain its question, working tip and remaining budget. Record the reply before resuming. |

## 7. Host integration

Implement one runner with operations for initialization, dispatch, submission, evaluation, round closure, pause, recovery and reporting. The two host adapters share the same contract. Human approval covers a bounded campaign. Publication or deployment is a separate action.

| Host | Integration |
|---|---|
| Claude Code | Put the protocol in `.claude/skills/autoresearch/SKILL.md` and a short pointer in `CLAUDE.md`. Launch a new non-resumed session for a fresh branch. Use hooks for status or logging. The CLI’s `--fork-session` with resume or continue creates a new session ID while retaining prior context. [CLI](https://code.claude.com/docs/en/cli-reference) · [Skills](https://code.claude.com/docs/en/skills) · [Hooks](https://code.claude.com/docs/en/hooks-guide) |
| Pi | Put the protocol in `.pi/skills/autoresearch/SKILL.md`. Launch a new session in each worker worktree using print/JSON, RPC or the SDK. Session forks from existing entries preserve history up to the fork point. Add a TypeScript extension only if interactive status or controls justify it. [SDK](https://github.com/earendil-works/pi/blob/main/packages/coding-agent/docs/sdk.md) · [Extensions](https://github.com/earendil-works/pi/blob/main/packages/coding-agent/docs/extensions.md) |
| Pi Durable | Map one logical branch to one bounded job, with separately identified attempts. Persist its worker ID, parent, working tip, session ID, artifact manifest, usage and result. The coordinator owns routing, promotion and reconciliation. |

For the first interactive Pi trial, assess the existing pi-autoresearch extension. It records session entries and mirrors them to a gitignored JSONL log. Import that log as worker evidence. For Claude Code, the community fork-and-flush skill supplies budget and checkpoint helpers worth inspecting. Pin and review any extension before granting it process access. Verify launch, cancellation, usage capture and session semantics against the installed release. [Pi extension](https://github.com/davebcn87/pi-autoresearch) · [Claude Code skill](https://github.com/hetankevin/fork-and-flush)

## 8. Automatic retrospectives

A retro is a bounded campaign whose candidate is a change to the framework itself. The research loop can learn from a successful shortcut, a costly failure, or a repeated inconclusive result. Its useful output can also be the removal of a rule, prompt paragraph or unnecessary tool call. No extra model call runs inside an ordinary trial.

**Running a pass.** From a shell on the coordinator machine, invoke the proposed runner CLI:

```bash
autoresearch retro --profile ranking-quality
```

The scheduler can invoke the same command unattended. The runner reads the profile and checks for newly closed campaigns before starting an agent. When analysis is needed, it launches the configured Claude Code or Pi worker through the host adapter. The runner owns evaluation, budget accounting and the durable decision. An interactive Claude or Pi session is optional and can invoke the same shell command.

**Trigger and cost.** Use the existing scheduler or invoke the same CLI after campaign closure. A scheduled invocation checks the ledger for newly closed campaigns since its last durable cursor. If there are none, it exits before loading a model. Coalesce arrivals into a batch. Configure a separate allowance for review, experiments and canaries. Stop when it is spent. The operator chooses cadence and spend for the workload. An inexpensive starting configuration is one weekly check and at most one candidate under evaluation at a time. Retro runs are tagged and excluded from triggering another retro.

| Step | What the runner does |
|---|---|
| Read outcomes | Group comparable runs by task family, framework revision and evaluation profile. Read compact outcomes first, including verified gains, no-change decisions, crashes, timeouts, cost and elapsed time. Inspect selected logs only when the evidence needs explanation. Keep denominators and counterexamples so a frequent success or a rare failure is visible in context. |
| Propose one change | The agent cites the successful and unsuccessful runs relevant to its hypothesis, describes the mechanism, chooses the narrowest applicable scope, and states what would falsify it. If one class of evidence is absent, record that limitation. Prefer removing overhead or fixing a repeated defect. A single anecdote may justify a test. |
| Test the framework candidate | Pin the current and candidate framework revisions. Historical replay can verify deterministic fixes and estimate saved calls. A stored transcript cannot establish how an agent would behave under a new prompt. For behavior changes, run both revisions on independent representative tasks or seeds under matched budgets. Keep discovery runs out of confirmation. Include a task where the incumbent already succeeds. |
| Decide | Before opening confirmation results, choose a primary outcome and tolerances for quality, cost and time. For a cost-saving change, require meaningful savings with verified quality within tolerance. For a quality change, require a worthwhile confirmed gain within the cost limit. Include failures, retries and retro evaluation cost in the report. Compare raw per-task differences when scores use different units. An inconclusive result keeps the incumbent. |
| Adopt and observe | For an eligible winner, automatically activate the immutable candidate for a bounded canary of future campaigns in the tested profile. Each campaign pins its framework revision at start. Compare with the incumbent on comparable work using the frozen criteria. Expand within that scope on success, revert the active pointer on regression, or return to the incumbent when the canary allowance expires without sufficient evidence. Existing campaigns finish on their pinned revision. |

**What can change automatically.** Initially allow versioned changes to a profile’s prompt, handoff format, search defaults within existing caps, and selection among already approved tools. The retro worker submits a patch through the ordinary candidate interface. A separate runner verifies the diff and owns activation. Keep the evaluator, held-out data, decision thresholds, spending limits, access permissions and the retro’s own adoption mechanism outside the editable scope. Changes to trusted code, new executable plugins, and new shared obligations become evidence-backed proposals for the operator. There is no per-run approval for routine scoped adoption.

**Storage and restart.** Reuse Git and the event store. Record source campaign IDs, cursor range, scope, hypothesis, framework revisions, evaluation evidence, spend and the decision. Key a retro batch by its input range and incumbent revision. Persist completion or no-change before advancing the cursor, deduplicate a restarted batch, and debit retries from its existing allowance. Activation and rollback use the same expected-previous-revision check and replay semantics as candidate promotion. The report lists what changed, which successes and failures motivated it, its measured effect and the revision available for rollback. Historical events and task scores remain immutable.

**Example.** Successful deterministic runs show that a short handoff preserved quality. Several timeouts on the same profile spent their final turns rereading logs. The retro proposes replacing the default log dump with a compact result and an on-demand log reference. Replay checks that every omitted detail is still retrievable. Matched runs on fresh tasks measure tokens, verified outcomes and failures. If savings clear the declared threshold while quality holds, the runner canaries the shorter handoff for that profile. If failures rise beyond tolerance, the runner restores the previous revision. No standing rule is added.

## 9. Rollout and acceptance

Stages 1–3 deliver the default runner. Stages 4–5 apply to branching. Stage 6 adds learning independently.

1. **Clean evaluation.** Run the baseline and a known candidate from clean checkouts. Show that a worker-only file cannot change the measured result, an out-of-scope edit is rejected, a crash cannot win, and a deleted work directory does not prevent replay of a retained submission.
2. **Durable promotion.** Interrupt before and after each persistence step. Restart, deliver the same completion twice, then deliver a stale attempt. Verify one decision, one charge per actual execution, and the same reconstructed leader each time. Verify cancellation prevents new dispatch.
3. **Serial pilot.** Run a representative task on one host. For noisy metrics, run the full confirmation procedure on two copies of the incumbent and on a known material change. Review false promotions, sensitivity and confirmation cost before enabling unattended decisions.
4. **Matched-budget comparison.** Compare a full-budget serial agent, independent fresh starts sharing that budget, and a serial trunk followed by fresh branches. Repeat whole campaigns independently. Keep the host, model, reasoning settings, starting commit, evaluator and total resource allowances fixed. Count confirmation, failures and retries. For predominantly numeric tuning, add TPE or CMA-ES. Predefine the smallest gain worth the extra complexity.
5. **Durable fan-out.** Enable branching for tasks where repeated campaigns show a worthwhile confirmed gain at comparable cost. Parallelize proposal work while serializing timing-sensitive confirmation on a reserved worker. Add monitoring through the existing factory UI when moving beyond the local pilot.

6. **Enable retro on the serial runner.** This stage can follow the serial pilot directly. Seed the history with a verified success and a failure. Verify that empty and duplicate batches incur no new model work, an ineffective patch leaves the incumbent active, and a measured scoped improvement reaches canary automatically. Simulate a canary regression, exhausted allowance and restart during activation. Check rollback, budget accounting and revision pinning for in-flight work.

**Completion report.** Show baseline and final confirmed scores in native units, exact commits, workload and evaluator versions, raw measurements or deterministic result, check outcomes, final held-out result where applicable, actual spend, elapsed time, failed attempts, and the promotion decision. Link the branch tree, evidence, retained artifacts and optional transcripts. Distinguish the best development observation from the result a user can reproduce.

## Implementation status

Each row maps a part of this design to the code that implements it, as of release 0.63.0. Module names are files under `plugins/autoresearch/skills/autoresearch/scripts/`; the protocol is `plugins/autoresearch/skills/autoresearch/SKILL.md` with its operator reference `references/operator.md`.

| Design section or stage | Implemented by | Status |
| --- | --- | --- |
| Operating model, four standing rules | `SKILL.md` (the rules, each with the command that enforces it); enforcement in `autoresearch_scope`, `autoresearch_budget`, `autoresearch_submit`, `autoresearch_evaluate`, `autoresearch_decide`, `autoresearch_ledger` | done (T12: worker and operator protocol; enforcement T04-T10) |
| Rule budget, activation table | `search.policy` in `autoresearch_contract`, profile `mode` in `autoresearch_profiles`, retro allowance in `autoresearch_retro` | done (serial by default; branching, noisy scoring and retros are opt-in per contract, profile and retro profile) |
| 1 Research basis | documentation only | n/a |
| 2 Ownership and execution | `autoresearch_runner` (coordinator function), `autoresearch_hosts` (adapter), `autoresearch_evaluate` (clean evaluator) | done (T06-T08: one CLI invocation, a headless worker per attempt, evaluation in a separate worktree) |
| 2 Git worktrees | `autoresearch_git`, `autoresearch_runner` | done (T06: linked detached worker and evaluator worktrees under the workspace, hooks off, dirty trees preserved; T08: the serial worker keeps its worktree across trials and resets it to a checkpoint) |
| 2 Separate permissions for an enforced boundary | not implemented; same-user lightweight mode only, containers or a separate user documented as a deployment option in `references/operator.md` | deferred (out of scope) |
| 3 Experiment contract (minimal and expanded) | `autoresearch_contract`, `autoresearch_yaml`, `autoresearch_schema` | done (T05 freeze; T06 baseline pin and clean evaluation at init; T12: the operator reference's examples are checked by `test_design_doc.py`) |
| 3 Four limits, reservations, worker-minutes | `autoresearch_budget` | done (T05: caps, admission, reconciliation fold; T08: runner admission, timeout kill, actual or reserved charge, overshoot reported) |
| 3 Connecting an existing repository, onboarding test | `autoresearch_profiles`; `references/operator.md` | done (T05: profiles read at base, schema; T12: profile authoring and the onboarding test in the operator reference) |
| 3 Evaluations that outlive the agent | `autoresearch_backend` (generic command backend) | done (T09: submit/status/cancel commands, evaluation id as idempotency key, request and reservation durable before submission, status lookup before any submit, unknown holds the reservation, `autoresearch poll`, cancellation that waits for the backend, late completions fenced; a changed evaluator, workload or environment opens a new comparison segment with `autoresearch resume --new-segment`) |
| 3 Vendor CI, ML scheduler, replay backends | not implemented; reachable through the generic command backend | deferred (DEV-BACKEND) |
| 4 Identify, verify and pin, check the full change | `autoresearch_submit`, `autoresearch_scope` | done (T06) |
| 4 Evaluate cleanly, record evidence | `autoresearch_evaluate` | done (T06: deterministic local runs; T07: paired runs; T09: command-backend results validated like local runs) |
| 4 Deterministic scores | `autoresearch_decide` | done (T07: signed gain against the minimum, ties keep the incumbent, submission-order tie break, repeat check pauses the profile) |
| 4 Noisy scores, final untouched inputs | `autoresearch_stats`, `autoresearch_confirm`, `autoresearch_decide` | done (T07: seeded paired order under a timing slot, throughput floor, median paired gain with bootstrap lower bound, final held-out run once per final set) |
| 5 Pointers: working tip, best verified, leader | `autoresearch_state`, `autoresearch_report` | done (T08: tip and best per branch, leader by decision; shown by `autoresearch status` and `autoresearch report`) |
| 5 Serial policy | `autoresearch_runner` | done (T08: per-trial records, bounded sequence before a reset to the leader, failure limit, stop reasons) |
| 5 Fork policy, paper schedule, local pilot | `autoresearch_schedule`, `autoresearch_rounds`, `autoresearch_pool` | done (T10: `paper` and `local-pilot` presets with overrides, fresh starts sharing the budget, rounds that freeze the leader and allocate branches equally, cutoff and result deadline, missing and late submissions recorded, deterministic ranking with a submission-order tie break, one confirmed finalist on noisy scores, the incumbent kept when nothing qualifies, the trunk continuing from the winner) |
| 5 Fresh branch packet, recovery packet | `autoresearch_packets` | done (T08; overlay prompt and handoff applied; T10: the round's branch packet, identical for every branch of a round, `packet-v2`) |
| 5 Classical optimizer for numeric spaces | `autoresearch_optimizer`: external ask/tell command protocol plus the `autoresearch optimizer-random` reference | partial (T10; no bundled TPE or CMA-ES: an operator supplies one as the optimizer command, DEV-OPTIMIZER) |
| 5 Full tree-search scheduler (AIDE) | not implemented (optional in the design) | deferred |
| 6 Ledger, evidence layout, crash recovery | `autoresearch_ledger`, `autoresearch_events`, `autoresearch_state`, `autoresearch_recover` | done (T04: ledger, tail repair, corruption stop; T06: evidence layout, unreproducible submissions, sub ref re-pin; T08: lost attempts, interrupted local evaluations, summary view; T09: only evaluations whose process died are interrupted, command-backend evaluations reconciled by status lookup) |
| 6 Durable worker pool on a coordinator store | JSONL ledger under `flock` in `autoresearch_ledger`, supervised by `autoresearch_pool` | changed (DEV-STORE) |
| 6 Interruption table | tests in `test_runner.py`, `test_backend.py`, `test_search.py`, `test_pool.py`, `test_recovery.py` | done (T08: worker timeout and failure limit, pause, cancel, human input; T09: new segment after an invalid baseline or evaluator drift, duplicate and late completions on a backend; T10: round cutoff, missing and late submissions) |
| 7 One runner, two host adapters | `autoresearch_hosts`, `autoresearch_runner` | done for Claude Code, partial for Pi (T08: argv, environment, usage parsing, transcript location, tested with fake hosts. T13 real-host smoke: Claude Code's usage fields were confirmed from real output, 239363 tokens and 0.136 USD; the Pi adapter launched with the designed argv, delivered the packet and parsed usage from `message_end` events, but the configured provider refused with HTTP 402, no credits, so a full Pi run is still open. T17: a stopped `run` kills its workers, a recorded process group is signalled only while its leader's start time matches, and `host.extra_args` cannot carry permission or tool flags) |
| 7 Protocol in repository `.claude/skills` / `.pi/skills` | plugin skill `SKILL.md` plus `autoresearch pointer` | changed (DEV-PROTOCOL; T12) |
| 7 Claude hooks, Pi extension | not implemented; status through `autoresearch status` | deferred (DEV-HOOKS) |
| 7 Pi Durable mapping | job and attempt ids, parent, working tip, session ids, artifacts and usage in the ledger; no durable service | partial |
| 7 pi-autoresearch import, community skill | not implemented | deferred (DEV-PI-IMPORT) |
| 8 Automatic retrospectives (`autoresearch retro`) | `autoresearch_retro`, `autoresearch_overlays`, `autoresearch_retro_decide` | done (T15: durable cursor over closed non-retro campaigns in scope, one batch per input range and incumbent, analysis worker through an ordinary proposal campaign, matched incumbent and candidate arms, tolerance decision, alternating canary, expand, rollback and expiry, immutable overlay revisions pinned at init) |
| 8 Changes to trusted code become proposals | proposal campaign records in `autoresearch_retro`; no auto-adoption | done (T15: overlay keys outside the editable scope and notes under `notes/` are recorded as `retro_proposal_recorded`, never activated) |
| 9 Stage 1 clean evaluation | tests: `test_submission.py`, `test_evaluate.py`, `test_scope.py` | done (T06) |
| 9 Stage 2 durable promotion | tests: `test_ledger.py`, `test_recovery.py`, `test_authority.py`, `test_decide.py` | done (T04: ledger, recovery and authority; T07: promotion transaction, crash points, fences) |
| 9 Stage 3 serial pilot | `autoresearch_runner` and `test_runner.py` with fake hosts; T13 real-host smoke | partial (T08 with fake hosts; T13: a real Claude Code serial campaign promoted twice, 503 to 51 to 31 bytes; a full Pi pilot is still open, its provider refused with HTTP 402; longer pilots spend model tokens and are left to the user) |
| 9 Stage 4 matched-budget comparison | policies and `autoresearch compare` in `autoresearch_report` | partial (T10: serial, fresh-starts, fork and optimizer policies through `autoresearch run`, the ask/tell protocol, `compare` grouping closed campaigns by policy with confirmed gains, cost, failures and retries; real comparison campaigns are left to the user) |
| 9 Stage 5 durable fan-out | `autoresearch_pool`, timing slots | partial (T10: supervised workers up to `maximum_active_workers` in their own worktrees and process groups, timing runs serialized on workspace timing slots, dispatch keys, ambiguous launches reconciled before redispatch, expired and cut-off attempts fenced, completions charged once; the factory UI is not implemented) |
| 9 Stage 6 retro on the serial runner | `autoresearch_retro` and tests | done (T15: `test_retro.py`, `test_overlays.py` with fake hosts and synthetic closed campaigns) |
| 9 Completion report | `autoresearch_report` | done (T08: `autoresearch report`, `derived/summary.md`) |
| CLI name `ar` | `autoresearch` | changed (DEV-CLI) |

### Deviations from this design

| Id | This design says | As built | Reason |
| --- | --- | --- | --- |
| DEV-CLI | the runner CLI is `ar` | `autoresearch` | `/usr/bin/ar` exists |
| DEV-PROTOCOL | protocol in the repository's `.claude/skills` and `.pi/skills` plus a `CLAUDE.md` pointer | one plugin skill for both hosts, versioned with the runner; `autoresearch pointer` prints the section to paste into a repository's `CLAUDE.md` or `AGENTS.md` | one copy of the protocol |
| DEV-ISOLATION | separate permissions when an enforced boundary is needed | same-user linked worktrees only; no containers; a container or separate user is documented as a deployment option | out of scope |
| DEV-STORE | a durable worker pool on the existing coordinator store | an append-only JSONL ledger per campaign under `flock` is the sole authority, single-host pools included | no database or service |
| DEV-BACKEND | adapters for CI, schedulers and replay services | one generic command backend (submit, status, cancel commands) | out of scope; existing systems plug in through it |
| DEV-OPTIMIZER | a classical optimizer (TPE, CMA-ES) for numeric spaces | an external ask/tell command plus a random-search reference | out of scope |
| DEV-HOOKS | Claude hooks for status or logging; an optional Pi extension | none; `autoresearch status` and `autoresearch report` | out of scope |
| DEV-PI-IMPORT | assess the pi-autoresearch log import and the community skill | not implemented | not required |
| DEV-PILOTS | stages 3 to 5 run real pilots and comparisons | the runner, policies and `compare` are implemented and tested with fake hosts; the T13 smoke ran one real Claude Code serial campaign (two promotions, 503 to 51 to 31 bytes; usage 239363 tokens, 0.136 USD, read from real output) and reached the Pi provider, which refused with HTTP 402 (no credits), so a full Pi run is still open; longer pilots and matched-budget campaigns, which spend model tokens, are left to the user | spend is the user's decision |

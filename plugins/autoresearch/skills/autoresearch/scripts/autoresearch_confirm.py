"""Paired confirmation and the final held-out evaluation (section 6.6).

A confirmation freezes the finalist and the incumbent in its `evaluation_requested` line, takes a
workspace timing slot, checks out both commits in two clean evaluator worktrees, runs the required
checks once in each and then the entry once per arm per pair, in an order drawn per pair from a
seeded RNG. Each run appends one measurement line; errors, omissions and timeouts are counted by
the harness and checked here. The final held-out evaluation runs the leader against the baseline
once on the untouched final workload and never moves the leader.
"""

import fcntl
import os
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

from autoresearch_errors import LockTimeoutError, RefusedError, UsageError
from autoresearch_files import DIRECTORY_MODE, FILE_MODE, atomic_write, canonical_json, iso, sha256_file
from autoresearch_stats import pair_order

if TYPE_CHECKING:
    from autoresearch_cli import Context
    from autoresearch_evaluate import EvidencePaths, Job
    from autoresearch_procs import ProcResult
    from autoresearch_workspace import Layout

SLOT_POLL_SECONDS = 0.05


@contextmanager
def timing_slot(
    layout: "Layout",
    slots: int,
    *,
    timeout: float,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> Iterator[int]:
    """Hold one of the workspace's `slots` timing locks for a timing-sensitive run; yields its index."""
    directory = layout.timing_lock(0).parent
    directory.mkdir(mode=DIRECTORY_MODE, parents=True, exist_ok=True)
    deadline = monotonic() + timeout
    while True:
        for k in range(slots):
            fd = os.open(layout.timing_lock(k), os.O_RDWR | os.O_CREAT, FILE_MODE)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                os.close(fd)
                continue
            try:
                yield k
            finally:
                os.close(fd)
            return
        if monotonic() > deadline:
            raise LockTimeoutError("lock_timeout", f"every timing slot stayed busy for {timeout:g} s", {"slots": slots})
        sleep(SLOT_POLL_SECONDS)


def _manifest(state: dict[str, Any], commit: str) -> list[dict[str, Any]]:
    """The artifacts of the leader's submission at `commit` (none for the baseline)."""
    leader = state["leader"] or {}
    submission = state["submissions"].get(leader.get("submission") or "")
    if submission is not None and submission["commit"] == commit:
        return submission["artifacts"]
    return []


def _request(ctx: "Context", campaign: str, data: dict[str, Any], submission: str | None, find: Callable) -> str:
    """Reserve and request one confirmation-pool evaluation, or return the matching one `find` names."""
    from autoresearch_budget import admit_evaluation
    from autoresearch_contract import load_resolved
    from autoresearch_ledger import campaign_ledger, lock_timeout
    from autoresearch_workspace import Layout

    assert ctx.workspace is not None
    ledger = campaign_ledger(ctx.workspace, campaign, now=ctx.now)
    with ledger.transaction("operator", timeout=lock_timeout(ctx.env)) as transaction:
        state = transaction.state
        existing = find(state)
        if existing is not None:
            return existing
        resolved = load_resolved(Layout(ctx.workspace), campaign, state)
        assert resolved is not None
        profile = resolved["resolution"]["profile"]["document"]
        reservation = admit_evaluation(state, resolved, profile, data["role"])
        evaluation = f"ev-{state['counters']['evaluation'] + 1:04d}"
        data = {**data, "backend": "local", "reservation": reservation.data()}
        ids = {"segment": state["segment"], "submission": submission, "evaluation": evaluation}
        transaction.append("evaluation_requested", data, key=f"eval:{evaluation}", **ids)
    return evaluation


def confirm_finalist(ctx: "Context", campaign: str, submission: str) -> tuple[str, dict[str, Any]]:
    """Freeze the submission as finalist against the current leader, run the paired confirmation once.

    Returns the confirmation evaluation and the state after it.
    """
    from autoresearch_contract import load_resolved
    from autoresearch_ledger import campaign_ledger
    from autoresearch_recover import ledger_state
    from autoresearch_workspace import Layout

    assert ctx.workspace is not None
    ledger = campaign_ledger(ctx.workspace, campaign, now=ctx.now)
    state = ledger_state(ledger)
    resolved = load_resolved(Layout(ctx.workspace), campaign, state)
    assert resolved is not None
    incumbent = state["leader"]["commit"]
    finalist = state["submissions"][submission]["commit"]
    workload = resolved["evaluation"]["confirmation_workload"]

    def find(current: dict[str, Any]) -> str | None:
        for name in current["submissions"][submission]["evaluations"]:
            record = current["evaluations"][name]
            if record["role"] == "confirmation" and record.get("incumbent_commit") == incumbent:
                return name
        return None

    data = {"role": "confirmation", "stage": "confirmation", "commit": finalist, "workload": workload}
    evaluation = _request(ctx, campaign, {**data, "incumbent_commit": incumbent}, submission, find)
    run_paired(ctx, campaign, evaluation, incumbent, finalist, workload)
    return evaluation, ledger_state(ledger)


def _arm_paths(layout: "Layout", campaign: str, evaluation: str, arm: str, workload_path: str) -> "EvidencePaths":
    from autoresearch_evaluate import evidence_paths

    paths = evidence_paths(layout, campaign, f"{evaluation}/{arm}", workload_path)
    paths.tmp.mkdir(mode=DIRECTORY_MODE, parents=True)
    return paths._replace(evaluation=evaluation)


def _measurement(paths: "EvidencePaths", before: int, result: "ProcResult") -> tuple[Any, str | None]:
    """The line one run appended, or why there is none (timeout, crash, missing or bad line)."""
    from autoresearch_evaluate import parse_json

    if result.timed_out:
        return None, "timeout"
    if result.exit_code != 0:
        return None, "crash"
    lines = paths.measurements_file.read_bytes().splitlines() if paths.measurements_file.exists() else []
    if len(lines) != before + 1:
        return None, "missing_measurement"
    return parse_json(lines[-1])


class Arm:
    """One side of a paired run: its commit, worktree, evidence paths and environment."""

    def __init__(self, name: str, commit: str, worktree: Path, paths: "EvidencePaths", env: dict[str, str]) -> None:
        self.name = name
        self.commit = commit
        self.worktree = worktree
        self.paths = paths
        self.env = env
        self.runs = 0


def _run_arm(resolved: dict[str, Any], arm: Arm, pair: int, position: int) -> dict[str, Any]:
    from autoresearch_evaluate import run_entry

    env = {**arm.env, "AUTORESEARCH_PAIR": str(pair), "AUTORESEARCH_ARM": arm.name}
    result = run_entry(resolved, arm.worktree, arm.paths, env, log=f"-{pair}")
    measurement, error = _measurement(arm.paths, arm.runs, result)
    arm.runs += 1
    return {
        "pair": pair,
        "arm": arm.name,
        "position": position,
        "exit_code": result.exit_code,
        "seconds": round(result.seconds, 3),
        "measurement": measurement,
        "error": error,
    }


def _pairs(resolved: dict[str, Any], arms: dict[str, Arm], evaluation: str) -> tuple[list, list]:
    measurement = resolved["resolution"]["profile"]["document"]["measurement"]
    order = pair_order(measurement["order_seed"], evaluation, measurement["pairs"])
    runs = []
    for pair, names in enumerate(order):
        for position, name in enumerate(names):
            runs.append(_run_arm(resolved, arms[name], pair, position))
    return runs, [list(names) for names in order]


def _open_arms(ctx: "Context", layout: "Layout", job: "Job", commits: dict[str, tuple[str, list]]) -> dict[str, Arm]:
    from autoresearch_evaluate import evaluator_env, materialize, workload_copy

    profile = job.resolved["resolution"]["profile"]["document"]
    directory = layout.evidence_dir(job.campaign, job.evaluation)
    workload = workload_copy(job.repo, job.resolved, job.record["workload"], directory)
    arms = {}
    for name, (commit, manifest) in commits.items():
        paths = _arm_paths(layout, job.campaign, job.evaluation, name, workload)
        env = evaluator_env(profile, paths, job.record["role"], job.record["workload"], source=ctx.env or None)
        worktree = materialize(layout, job.repo, job.campaign, f"{job.evaluation}/{name}", commit, manifest)
        arms[name] = Arm(name, commit, worktree, paths, env)
    return arms


def _failed(checks: dict[str, dict[str, Any]]) -> list[str]:
    return sorted(name for name, check in checks.items() if check["status"] != "pass")


def _measure(job: "Job", arms: dict[str, Arm]) -> dict[str, Any]:
    """Checks in both arms, then the pairs; the parts of the document the run itself decides."""
    from autoresearch_decide import paired_analysis, rules_of
    from autoresearch_evaluate import harness_modified, run_checks

    if harness_modified(job.repo, arms["finalist"].commit, job.resolved):
        return {"checks": {}, "invalid_reason": "harness_modified", "runs": [], "order": []}
    checks = {}
    for name, arm in arms.items():
        for check, record in run_checks(job.resolved, arm.worktree, arm.paths, arm.env).items():
            checks[f"{name}/{check}"] = record
    if any(name.startswith("incumbent/") for name in _failed(checks)):
        return {"checks": checks, "invalid_reason": "check_infrastructure", "runs": [], "order": []}
    if _failed(checks):
        return {"checks": checks, "invalid_reason": None, "runs": [], "order": [], "analysis": None}
    runs, order = _pairs(job.resolved, arms, job.evaluation)
    analysis = paired_analysis(runs, rules_of(job.resolved))
    return {
        "checks": checks,
        "invalid_reason": analysis["invalid_reason"],
        "runs": runs,
        "order": order,
        "analysis": analysis,
    }


def paired_document(job: "Job", outcome: dict[str, Any], times: tuple[str, str]) -> dict[str, Any]:
    """The `result.json` of a paired evaluation; `paired` holds what the decision reads."""
    measurement = job.resolved["resolution"]["profile"]["document"]["measurement"]
    analysis = outcome.get("analysis")
    reason = outcome["invalid_reason"]
    checks_passed = not _failed(outcome["checks"]) and bool(analysis and analysis["floor_ok"])
    paired = None
    if analysis is not None and analysis["valid"]:
        paired = {name: analysis[name] for name in ("gains", "median", "lcb", "floor_ok", "incumbent_score")}
        paired.update(order=outcome["order"], order_seed=measurement["order_seed"], bootstrap=measurement["bootstrap"])
    seconds = sum(run["seconds"] for run in outcome["runs"])
    return {
        "schema_version": 1,
        "campaign": job.campaign,
        "evaluation": job.evaluation,
        "submission": job.record["submission"],
        "role": job.record["role"],
        "stage": job.record["stage"],
        "commit": job.record["commit"],
        "incumbent_commit": job.record.get("incumbent_commit"),
        "started_at": times[0],
        "ended_at": times[1],
        "entry": {"seconds": seconds},
        "checks": outcome["checks"],
        "checks_passed": checks_passed,
        "metrics": {},
        "score": analysis["score"] if analysis and checks_passed else None,
        "valid": reason is None,
        "invalid_reason": reason,
        "measurements_sha256": None,
        "runs": outcome["runs"],
        "paired": paired,
    }


def run_paired(
    ctx: "Context", campaign: str, evaluation: str, incumbent_commit: str, finalist_commit: str, workload: str | None
) -> dict[str, Any]:
    """Run and record one paired evaluation (confirmation or final) under a timing slot."""
    from autoresearch_evaluate import _fresh_directory, load_job, record_outcome, summary
    from autoresearch_git import worktree_remove
    from autoresearch_ledger import lock_timeout
    from autoresearch_workspace import Layout

    assert ctx.workspace is not None
    ledger, job, state = load_job(ctx, campaign, evaluation)
    if job is None:
        return summary(state, evaluation)
    layout = Layout(ctx.workspace)
    commits = {"incumbent": (incumbent_commit, _manifest(state, incumbent_commit)), "finalist": (finalist_commit, [])}
    commits["finalist"] = (finalist_commit, job.manifest or _manifest(state, finalist_commit))
    slots = job.resolved["budget"]["maximum_active_timing_runs"]
    with timing_slot(layout, slots, timeout=lock_timeout(ctx.env)):
        _fresh_directory(layout.evidence_dir(campaign, evaluation))
        started = iso(ctx.now())
        arms = _open_arms(ctx, layout, job, commits)
        try:
            outcome = _measure(job, arms)
        finally:
            for arm in arms.values():
                worktree_remove(job.repo, arm.worktree, force=True)
    document = paired_document(job, outcome, (started, iso(ctx.now())))
    atomic_write(layout.evidence_dir(campaign, evaluation) / "result.json", canonical_json(document).encode())
    record_outcome(ledger, ctx, job, document)
    return document


def final_digest(resolved: dict[str, Any], workload: str) -> str:
    """The final workload's digest now: an external file may be replaced by a new final set."""
    entry = resolved["resolution"]["workloads"][workload]
    if entry["source"] == "base":
        return entry["sha256"]
    return sha256_file(Path(entry["path"]))


def _final_lookup(digest: str) -> Callable[[dict[str, Any]], str | None]:
    """Find an unfinished final evaluation of this set to resume; refuse a finished one."""

    def find(state: dict[str, Any]) -> str | None:
        for name, record in state["evaluations"].items():
            if record["role"] != "final" or record.get("workload_sha256") != digest:
                continue
            if record["status"] in ("completed", "invalid"):
                raise RefusedError(
                    "final_used",
                    f"{name} already evaluated this final set; provide a new final set to evaluate again",
                    {"evaluation": name, "workload_sha256": digest},
                )
            return name
        return None

    return find


def _combine(job: "Job", documents: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """One final document from the leader's and the baseline's: both scores, the leader's as `score`."""
    from autoresearch_evaluate import _seconds

    leader = documents["leader"]
    reasons = [document["invalid_reason"] for document in documents.values() if document["invalid_reason"]]
    checks = {
        f"{name}/{check}": record
        for name, document in documents.items()
        for check, record in document["checks"].items()
    }
    return {
        "schema_version": 1,
        "campaign": job.campaign,
        "evaluation": job.evaluation,
        "role": "final",
        "commit": leader["commit"],
        "entry": {"seconds": sum(_seconds(document) for document in documents.values())},
        "checks": checks,
        "checks_passed": all(document["checks_passed"] for document in documents.values()),
        "metrics": leader["metrics"],
        "score": leader["score"],
        "valid": not reasons,
        "invalid_reason": reasons[0] if reasons else None,
        "measurements_sha256": leader["measurements_sha256"],
        "final": {
            name: {"commit": document["commit"], "score": document["score"], "valid": document["valid"]}
            for name, document in documents.items()
        },
    }


def _deterministic_final(ctx: "Context", campaign: str, evaluation: str, commits: dict[str, str]) -> dict[str, Any]:
    """Leader and baseline evaluated once each on the final workload, in their own evidence folders."""
    from autoresearch_evaluate import _fresh_directory, execute, load_job, record_outcome
    from autoresearch_workspace import Layout

    assert ctx.workspace is not None
    ledger, job, state = load_job(ctx, campaign, evaluation)
    assert job is not None  # a finished final evaluation of this set was refused before
    layout = Layout(ctx.workspace)
    _fresh_directory(layout.evidence_dir(campaign, evaluation))
    documents = {}
    for name, commit in commits.items():
        arm = job._replace(
            evaluation=f"{evaluation}/{name}",
            record={**job.record, "commit": commit},
            manifest=_manifest(state, commit),
        )
        documents[name] = execute(ctx, layout, arm)
    document = _combine(job, documents)
    atomic_write(layout.evidence_dir(campaign, evaluation) / "result.json", canonical_json(document).encode())
    record_outcome(ledger, ctx, job, document)
    return document


def run_final(ctx: "Context", campaign: str) -> dict[str, Any]:
    """`evaluate --final`: leader versus baseline once on the untouched final workload; both scores."""
    from autoresearch_contract import load_resolved
    from autoresearch_ledger import campaign_ledger
    from autoresearch_recover import ledger_state
    from autoresearch_workspace import Layout

    assert ctx.workspace is not None
    state = ledger_state(campaign_ledger(ctx.workspace, campaign, now=ctx.now))
    resolved = load_resolved(Layout(ctx.workspace), campaign, state)
    workload = None if resolved is None else resolved["evaluation"]["final_workload"]
    if workload is None or state["leader"] is None:
        raise UsageError("usage", "a final evaluation needs a final workload and an established baseline", {})
    assert resolved is not None
    digest = final_digest(resolved, workload)
    leader, baseline = state["leader"]["commit"], state["baseline"]["commit"]
    data = {"role": "final", "stage": "final", "commit": leader, "workload": workload}
    data.update(incumbent_commit=baseline, workload_sha256=digest)
    evaluation = _request(ctx, campaign, data, state["leader"]["submission"], _final_lookup(digest))
    if resolved["evaluation"]["mode"] == "paired-latency":
        document = run_paired(ctx, campaign, evaluation, baseline, leader, workload)
        scores = {"leader": document["score"], "baseline": (document["paired"] or {}).get("incumbent_score")}
    else:
        document = _deterministic_final(ctx, campaign, evaluation, {"leader": leader, "baseline": baseline})
        scores = {name: document["final"][name]["score"] for name in ("leader", "baseline")}
    final = {
        name: {"commit": commit, "score": scores[name]} for name, commit in (("leader", leader), ("baseline", baseline))
    }
    return {
        "evaluation": evaluation,
        "valid": document["valid"],
        "score": document["score"],
        "checks_passed": document["checks_passed"],
        "final": final,
        "decision": None,
    }

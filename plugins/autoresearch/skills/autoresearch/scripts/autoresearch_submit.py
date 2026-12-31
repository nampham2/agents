"""Worker commands `submit`, `dev-score` and `ask` (sections 5.2, 5.7): verify and pin, artifacts.

A worker command runs inside an attempt. Each one re-checks the attempt token under the ledger lock
before it appends (D-WORKER-GUARD). `submit` accepts only the attempt's own worktree as the current
directory and a commit that descends from the assigned parent, checks the full tree change, stores
declared non-Git artifacts by digest and pins the commit under `refs/autoresearch/<c>/sub/<sub>`,
so the evaluation never depends on the worker's worktree still existing.
"""

import shutil
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

import autoresearch_ledger
from autoresearch_authority import CAMPAIGN_VARIABLE, parse_token, require_worker
from autoresearch_errors import ExternalError, RefusedError, RejectedError, UsageError
from autoresearch_files import DIRECTORY_MODE, sha256_bytes, write_once
from autoresearch_state import register

if TYPE_CHECKING:
    import argparse

    from autoresearch_cli import Context
    from autoresearch_ledger import Ledger
    from autoresearch_workspace import Layout


class PinResult(NamedTuple):
    submission: str
    commit: str
    ref: str | None
    code: str | None
    violations: list[dict[str, str]]


class Attempt(NamedTuple):
    """The attempt a worker command acts for, read without the lock and re-checked under it."""

    ledger: "Ledger"
    layout: "Layout"
    campaign: str
    attempt: str
    record: dict[str, Any]
    state: dict[str, Any]


def current_attempt(ctx: "Context", *, late_ok: bool = False) -> Attempt:
    from autoresearch_ledger import campaign_ledger
    from autoresearch_state import fold
    from autoresearch_workspace import Layout

    assert ctx.workspace is not None
    campaign = ctx.env.get(CAMPAIGN_VARIABLE, "")
    ledger = campaign_ledger(ctx.workspace, campaign, now=ctx.now)
    state = fold(ledger.read(), campaign)
    record = require_worker(ctx.env, state, late_ok=late_ok)
    return Attempt(ledger, Layout(ctx.workspace), campaign, parse_token(ctx.env)[0], record, state)


def _resolved(current: Attempt) -> dict[str, Any]:
    from autoresearch_contract import load_resolved

    resolved = load_resolved(current.layout, current.campaign, current.state)
    assert resolved is not None  # an attempt is only reserved after the freeze
    return resolved


def check_cwd(cwd: Path, worktree: Path) -> None:
    """Refuse a submit whose current directory is not inside the attempt's recorded worktree."""
    from autoresearch_git import toplevel

    try:
        top = toplevel(cwd).resolve()
    except ExternalError:
        top = None
    if top != worktree.resolve():
        raise RefusedError(
            "cwd_not_worktree",
            f"submit from the attempt's worktree {worktree}, not {cwd}",
            {"cwd": str(cwd), "worktree": str(worktree)},
        )


def _relative(path: Path, cwd: Path, worktree: Path) -> str:
    absolute = (path if path.is_absolute() else cwd / path).resolve()
    try:
        return absolute.relative_to(worktree.resolve()).as_posix()
    except ValueError:
        raise UsageError("usage", f"artifact {path} is outside the worktree", {"path": str(path)}) from None


def store_artifacts(
    layout: "Layout", campaign: str, worktree: Path, paths: list[str], declared: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Copy each declared artifact into `artifacts/<sha256>` (write-once); the manifest of the submission."""
    names = {item["path"] for item in declared}
    manifest = []
    for path in paths:
        if path not in names:
            raise UsageError("usage", f"artifact {path!r} is not declared by the profile", {"path": path})
        source = worktree / path
        if not source.is_file():
            raise RejectedError("artifact_missing", f"artifact {path} does not exist", {"path": path})
        data = source.read_bytes()
        digest = sha256_bytes(data)
        target = layout.artifact(campaign, digest)
        target.parent.mkdir(mode=DIRECTORY_MODE, parents=True, exist_ok=True)
        write_once(target, data)
        manifest.append({"path": path, "sha256": digest, "size": len(data)})
    for item in declared:
        if item["required"] and item["path"] not in paths:
            raise RejectedError("artifact_missing", f"required artifact {item['path']} was not declared", item)
    return manifest


def verify(repo: Path, parent: str, commit: str, resolved: dict[str, Any]) -> tuple[str | None, list[dict[str, str]]]:
    """The rejection code and violations of a candidate: lineage first, then the full tree change."""
    from autoresearch_git import is_ancestor
    from autoresearch_scope import check_scope

    if not is_ancestor(repo, parent, commit):
        return "not_descendant", []
    profile = resolved["resolution"]["profile"]["document"]
    violations = [violation.data() for violation in check_scope(repo, parent, commit, resolved, profile)]
    return ("scope_violation", violations) if violations else (None, [])


def submission_ref(campaign: str, submission: str) -> str:
    return f"refs/autoresearch/{campaign}/sub/{submission}"


def _receive(current: Attempt, ctx: "Context", data: dict[str, Any], code: str | None, violations: list) -> PinResult:
    """Append the submission (and its rejection) under the lock after re-checking the token."""
    from autoresearch_contract import load_resolved
    from autoresearch_ledger import lock_timeout

    key = f"submit:{current.attempt}:{data['commit']}"
    with current.ledger.transaction("worker", timeout=lock_timeout(ctx.env)) as transaction:
        state = transaction.state
        record = require_worker(ctx.env, state, late_ok=code == "round_closed")
        if key in state["keys"]:
            submission = transaction.events[state["keys"][key] - 1]["submission"]
            existing = state["submissions"][submission]
            return PinResult(submission, data["commit"], None, existing.get("code"), existing.get("violations", []))
        resolved = load_resolved(current.layout, current.campaign, state)
        limit = resolved["search"]["max_submissions_per_attempt"] if resolved else 1
        if len(record["submissions"]) >= limit:
            raise RejectedError("submission_limit", f"{current.attempt} already submitted {limit} time(s)")
        submission = f"sub-{state['counters']['submission'] + 1:04d}"
        ids = {"attempt": current.attempt, "submission": submission}
        transaction.append("submission_received", data, key=key, **ids)
        if code is not None:
            rejection = {"code": code, "violations": violations}
            transaction.append("submission_rejected", rejection, key=f"reject:{submission}", **ids)
    return PinResult(submission, data["commit"], None, code, violations)


def pin_submission(ledger: "Ledger", ctx: "Context", repo: Path, campaign: str, result: PinResult) -> PinResult:
    """Create the submission's ref (create-only), then record the pin."""
    from autoresearch_evaluate import pin
    from autoresearch_ledger import lock_timeout

    ref = submission_ref(campaign, result.submission)
    pin(repo, ref, result.commit)
    autoresearch_ledger.fault("after_pin")
    with ledger.transaction("worker", timeout=lock_timeout(ctx.env)) as transaction:
        data = {"ref": ref, "commit": result.commit}
        transaction.append("submission_pinned", data, key=f"pin:{result.submission}", submission=result.submission)
    return result._replace(ref=ref)


def verify_and_pin(ctx: "Context", current: Attempt, commit: str, hypothesis: str, artifacts: list[str]) -> PinResult:
    """Verify lineage and scope, store artifacts, record the submission and pin an accepted one."""
    from autoresearch_git import is_dirty, tree_of

    repo = Path(current.state["repo"])
    worktree = Path(current.record["worktree"])
    resolved = _resolved(current)
    parent = current.record["parent_commit"]
    code, violations = verify(repo, parent, commit, resolved)
    declared = resolved["resolution"]["profile"]["document"]["artifacts"]
    manifest = [] if code else store_artifacts(current.layout, current.campaign, worktree, artifacts, declared)
    data = {
        "branch": current.record["branch"],
        "commit": commit,
        "tree": tree_of(repo, commit),
        "parent": parent,
        "hypothesis": hypothesis,
        "dirty_worktree": is_dirty(worktree),
        "artifacts": manifest,
    }
    result = _receive(current, ctx, data, code, violations)
    if result.code is None:
        result = pin_submission(current.ledger, ctx, repo, current.campaign, result)
    return result


def submit(ctx: "Context", *, commit: str | None, hypothesis: str, artifacts: list[str]) -> dict[str, Any]:
    """`submit`: refuse a wrong directory, reject a non-descendant or out-of-scope commit, pin the rest."""
    from autoresearch_authority import late_for_round
    from autoresearch_git import rev_parse_commit

    current = current_attempt(ctx, late_ok=True)
    if late_for_round(current.state, current.record):
        return submit_late(ctx, current, commit, hypothesis)
    worktree = Path(current.record["worktree"])
    check_cwd(ctx.cwd, worktree)
    try:
        full = rev_parse_commit(worktree, commit or "HEAD")
    except ExternalError:
        raise RejectedError("not_a_commit", f"{commit or 'HEAD'} names no commit", {"commit": commit}) from None
    relative = [_relative(Path(path), ctx.cwd, worktree) for path in artifacts]
    result = verify_and_pin(ctx, current, full, hypothesis, relative)
    if result.code is not None:
        raise RejectedError(
            result.code,
            f"{result.submission} rejected: {result.code}",
            {"submission": result.submission, "commit": full, "violations": result.violations},
        )
    return {"submission": result.submission, "commit": full, "status": "pinned", "violations": []}


def submit_late(ctx: "Context", current: Attempt, commit: str | None, hypothesis: str) -> dict[str, Any]:
    """A submission after the round's cutoff: recorded with its rejection (`round_closed`), never
    pinned or evaluated, so the round's report can list it as late."""
    from autoresearch_git import rev_parse_commit, tree_of

    repo = Path(current.state["repo"])
    worktree = Path(current.record["worktree"])
    try:
        full = rev_parse_commit(worktree if worktree.is_dir() else repo, commit or "HEAD")
    except ExternalError:
        raise RejectedError("not_a_commit", f"{commit or 'HEAD'} names no commit", {"commit": commit}) from None
    data = {
        "branch": current.record["branch"],
        "commit": full,
        "tree": tree_of(repo, full),
        "parent": current.record["parent_commit"],
        "hypothesis": hypothesis,
        "dirty_worktree": False,
        "artifacts": [],
    }
    result = _receive(current, ctx, data, "round_closed", [])
    raise RejectedError(
        "round_closed",
        f"{result.submission} arrived after the round's cutoff; recorded as late",
        {"submission": result.submission, "commit": full, "violations": []},
    )


def _head(worktree: Path, fallback: str) -> str:
    from autoresearch_git import rev_parse_commit

    return rev_parse_commit(worktree, "HEAD") if worktree.is_dir() else fallback


def dev_score(ctx: "Context", *, workload: str | None) -> dict[str, Any]:
    """`dev-score`: run the base profile's entry in the attempt's worktree. Non-authoritative: it is
    recorded for the worker and charged to the development pool, never compared with the leader."""
    from autoresearch_evaluate import EvidencePaths, argv_of, evaluator_env, validate_result, workload_copy
    from autoresearch_ledger import lock_timeout
    from autoresearch_procs import run_supervised

    current = current_attempt(ctx)
    resolved = _resolved(current)
    profile = resolved["resolution"]["profile"]["document"]
    name = workload or resolved["evaluation"]["search_workload"]
    if name is not None and name not in resolved["resolution"]["workloads"]:
        raise UsageError("usage", f"{name!r} is not a workload of the profile", {"workload": name})
    worktree = Path(current.record["worktree"])
    label = f"dev-{current.record.get('dev_scores', 0) + 1}"
    directory = current.layout.attempt_dir(current.campaign, current.attempt) / label
    if directory.exists():
        shutil.rmtree(directory)
    (directory / "tmp").mkdir(mode=DIRECTORY_MODE, parents=True)
    copy = workload_copy(Path(current.state["repo"]), resolved, name, directory)
    paths = EvidencePaths(
        directory, directory / "harness-result.json", directory / "measurements.jsonl", directory / "tmp", copy, label
    )
    env = evaluator_env(profile, paths, "development", name, source=ctx.env or None)
    commit = _head(worktree, current.record["parent_commit"])
    log = directory / "stdout.log"
    entry = profile["entry"]
    run = run_supervised(
        argv_of(entry["command"]),
        cwd=worktree,
        env=env,
        stdout=log,
        stderr=directory / "stderr.log",
        timeout=entry["timeout_seconds"],
        grace=resolved["host"]["kill_grace_seconds"],
    )
    raw = paths.result_file.read_bytes() if paths.result_file.exists() else None
    metrics, reason = validate_result(raw, profile)
    passed = reason is None and run.exit_code == 0 and not run.timed_out
    score = metrics.get(profile["metric"]["name"]) if passed else None
    seconds = round(run.seconds, 3)
    target = f"{current.attempt}/{label}"
    with current.ledger.transaction("worker", timeout=lock_timeout(ctx.env)) as transaction:
        require_worker(ctx.env, transaction.state)
        data = {
            "commit": commit,
            "workload": name,
            "passed": passed,
            "metrics": metrics,
            "score": score,
            "seconds": seconds,
            "log_path": str(log),
        }
        transaction.append("dev_score_recorded", data, attempt=current.attempt)
        usage = {
            "target_kind": "dev_score",
            "target": target,
            "known": True,
            "charged": {"evaluator_seconds": seconds},
            "reservation": {},
            "overshoot_tokens": 0,
            "pool": "development",
        }
        transaction.append("usage_reconciled", usage, key=f"usage:{target}")
    return {"commit": commit, "passed": passed, "metrics": metrics, "score": score, "stage": "development"}


def ask(ctx: "Context", *, question: str) -> dict[str, Any]:
    """`ask`: block the attempt's branch on a question; the operator answers with `answer`."""
    from autoresearch_ledger import lock_timeout

    current = current_attempt(ctx)
    tip = _head(Path(current.record["worktree"]), current.record["parent_commit"])
    with current.ledger.transaction("worker", timeout=lock_timeout(ctx.env)) as transaction:
        record = require_worker(ctx.env, transaction.state)
        data = {"branch": record["branch"], "question": question, "tip": tip}
        transaction.append("branch_blocked", data, key=f"ask:{current.attempt}", attempt=current.attempt)
    return {"branch": record["branch"], "status": "blocked"}


def submit_command(arguments: "argparse.Namespace", ctx: "Context") -> dict[str, Any]:
    artifacts = [str(path) for path in arguments.artifact or []]
    return submit(ctx, commit=arguments.commit, hypothesis=arguments.hypothesis or "", artifacts=artifacts)


def dev_score_command(arguments: "argparse.Namespace", ctx: "Context") -> dict[str, Any]:
    return dev_score(ctx, workload=arguments.workload)


def ask_command(arguments: "argparse.Namespace", ctx: "Context") -> dict[str, Any]:
    return ask(ctx, question=arguments.question)


def new_branch() -> dict[str, Any]:
    return {
        "status": "idle",
        "tip": None,
        "best": None,
        "question": None,
        "failures": 0,
        "worktree": None,
        "answer": None,
        "answers": 0,
        "blocked_attempt": None,
        "since": 0,
    }


@register("submission_received")
def _on_received(state: dict[str, Any], event: dict[str, Any]) -> None:
    data = event["data"]
    state["submissions"][event["submission"]] = {
        "status": "received",
        "attempt": event["attempt"],
        "branch": data["branch"],
        "commit": data["commit"],
        "tree": data["tree"],
        "parent": data["parent"],
        "hypothesis": data["hypothesis"],
        "dirty_worktree": data["dirty_worktree"],
        "artifacts": data["artifacts"],
        "ref": None,
        "code": None,
        "violations": [],
        "evaluations": [],
    }
    state["counters"]["submission"] += 1
    attempt = state["attempts"].get(event["attempt"])
    if attempt is not None:
        attempt["submissions"].append(event["submission"])


@register("submission_pinned")
def _on_pinned(state: dict[str, Any], event: dict[str, Any]) -> None:
    state["submissions"][event["submission"]].update(status="pinned", ref=event["data"]["ref"])


@register("submission_rejected")
def _on_rejected(state: dict[str, Any], event: dict[str, Any]) -> None:
    data = event["data"]
    state["submissions"][event["submission"]].update(
        status="rejected", code=data["code"], violations=data["violations"]
    )


@register("submission_unreproducible")
def _on_unreproducible(state: dict[str, Any], event: dict[str, Any]) -> None:
    record = state["submissions"][event["submission"]]
    record.update(status="unreproducible", code="artifact_missing", missing=event["data"])


@register("branch_blocked")
def _on_blocked(state: dict[str, Any], event: dict[str, Any]) -> None:
    data = event["data"]
    branch = state["branches"].setdefault(data["branch"], new_branch())
    branch.update(status="blocked", question=data["question"], blocked_tip=data["tip"])
    branch["blocked_attempt"] = event["attempt"]


@register("dev_score_recorded")
def _on_dev_score(state: dict[str, Any], event: dict[str, Any]) -> None:
    attempt = state["attempts"][event["attempt"]]
    attempt["dev_scores"] = attempt.get("dev_scores", 0) + 1

"""Clean local evaluation (section 6.5): one authoritative run in a fresh evaluator worktree.

The evaluator worktree is a new linked checkout of the pinned commit (hooks off) plus the
submission's declared artifacts and nothing else, so a worker's untracked files, caches and hooks
cannot reach the score. Commands come from the profile frozen at the trusted base. Every child runs
supervised with a timeout; the evidence is written before the evaluation event, `result.json` last.
A crash, a timeout or a bad measurement gives a null score.
"""

import fcntl
import hashlib
import json
import math
import os
import shutil
import time
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

import autoresearch_ledger
from autoresearch_errors import LockTimeoutError, RejectedError, UsageError
from autoresearch_files import DIRECTORY_MODE, FILE_MODE, atomic_write, canonical_json, iso, sha256_bytes, sha256_file
from autoresearch_state import register

if TYPE_CHECKING:
    import argparse

    from autoresearch_cli import Context
    from autoresearch_ledger import Ledger, Transaction
    from autoresearch_procs import ProcResult
    from autoresearch_workspace import Layout

RESULT_VARIABLES = ("AUTORESEARCH_RESULT_FILE", "AUTORESEARCH_MEASUREMENTS_FILE")
PASSED_THROUGH = ("PATH", "HOME")
DONE = ("completed", "invalid")
REPEATABLE = ("baseline", "candidate", "repeat")
FIRST_SEGMENT = "seg-1"
MARKER_POLL_SECONDS = 0.01


# The evaluation-in-progress marker: a process that requests or runs a local evaluation holds an
# exclusive `flock` on `campaigns/<c>/evaluating/<ev>.lock` until its outcome is recorded (or the
# process ends, when the kernel drops it). `recover` closes as interrupted only an evaluation whose
# marker it can take, so a live operator `evaluate` is never invalidated.
MARKERS: dict[Path, int] = {}


def marker_path(ws: Path, campaign: str, evaluation: str) -> Path:
    return ws / "campaigns" / campaign / "evaluating" / f"{evaluation}.lock"


def try_marker(ws: Path, campaign: str, evaluation: str) -> int | None:
    """The marker's descriptor, locked, or None when a live process holds it."""
    path = marker_path(ws, campaign, evaluation)
    path.parent.mkdir(mode=DIRECTORY_MODE, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, FILE_MODE)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    return fd


def hold_marker(ws: Path, campaign: str, evaluation: str, timeout: float = 0.0) -> None:
    """Hold the evaluation's marker for this process, waiting up to `timeout` for another holder."""
    path = marker_path(ws, campaign, evaluation)
    if path in MARKERS:
        return
    deadline = time.monotonic() + timeout
    while (fd := try_marker(ws, campaign, evaluation)) is None:
        if time.monotonic() >= deadline:
            message = f"{evaluation} is being evaluated by another live process"
            raise LockTimeoutError("lock_timeout", message, {"lock": str(path), "timeout": timeout})
        time.sleep(MARKER_POLL_SECONDS)
    MARKERS[path] = fd


def release_markers(paths: Iterable[Path] | None = None) -> None:
    """Drop the markers this process holds (all of them by default)."""
    for path in list(MARKERS if paths is None else paths):
        fd = MARKERS.pop(path, None)
        if fd is not None:
            os.close(fd)


@contextmanager
def marker_scope() -> Iterator[None]:
    """Release, on the way out, every marker taken inside the block (an error included)."""
    before = set(MARKERS)
    try:
        yield
    finally:
        release_markers([path for path in MARKERS if path not in before])


class EvidencePaths(NamedTuple):
    directory: Path
    result_file: Path
    measurements_file: Path
    tmp: Path
    workload_path: str
    evaluation: str


def argv_of(command: Any) -> list[str]:
    """A profile command as argv: a list as is, a string through `/bin/sh -c`."""
    return ["/bin/sh", "-c", command] if isinstance(command, str) else list(command)


def evaluator_env(
    profile: dict[str, Any],
    paths: EvidencePaths,
    role: str,
    workload: str | None,
    *,
    source: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """The harness environment of section 4.6: PATH, HOME, a fresh TMPDIR, `entry.env` names and ids."""
    origin = os.environ if source is None else source
    names = (*PASSED_THROUGH, *profile["entry"]["env"])
    env = {name: origin[name] for name in names if name in origin}
    env.update(
        TMPDIR=str(paths.tmp),
        AUTORESEARCH_RESULT_FILE=str(paths.result_file),
        AUTORESEARCH_MEASUREMENTS_FILE=str(paths.measurements_file),
        AUTORESEARCH_WORKLOAD=workload or "",
        AUTORESEARCH_WORKLOAD_PATH=paths.workload_path,
        AUTORESEARCH_EVALUATION=paths.evaluation,
        AUTORESEARCH_ROLE=role,
    )
    return env


class _DuplicateKeyError(ValueError):
    pass


class _NonFiniteError(ValueError):
    pass


def _pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    keys = [key for key, _ in pairs]
    if len(set(keys)) != len(keys):
        raise _DuplicateKeyError(keys)
    return dict(pairs)


def _constant(name: str) -> Any:
    raise _NonFiniteError(name)


def parse_json(data: bytes) -> tuple[Any, str | None]:
    """A JSON document and None, or None and why it is unusable (duplicate key, NaN, not JSON)."""
    try:
        return json.loads(data, object_pairs_hook=_pairs, parse_constant=_constant), None
    except _DuplicateKeyError:
        return None, "duplicate_measurement"
    except _NonFiniteError:
        return None, "non_finite"
    except ValueError:
        return None, "malformed_result"


def _finite(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


MISSING = object()


def _lookup(document: Any, dotted: str) -> Any:
    for part in dotted.split("."):
        if not isinstance(document, dict) or part not in document:
            return MISSING
        document = document[part]
    return document


def validate_result(raw: Any, profile: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
    """The finite metrics of a harness result file's bytes, and the reason it is invalid (or None)."""
    if not isinstance(raw, bytes):
        return {}, "malformed_result"
    document, reason = parse_json(raw)
    if reason is not None:
        return {}, reason
    if not isinstance(document, dict) or not isinstance(document.get("metrics"), dict):
        return {}, "malformed_result"
    metrics = {name: value for name, value in document["metrics"].items() if _finite(value)}
    value = _lookup(document, profile["metric"]["json_path"])
    if value is MISSING:
        return metrics, "missing_measurement"
    if not _finite(value):
        return metrics, "non_finite"
    metrics[profile["metric"]["name"]] = value
    return metrics, None


def measurements_reason(path: Path) -> str | None:
    """Why the measurements file is unusable, or None (an absent file is fine in deterministic mode)."""
    if not path.exists():
        return None
    for line in path.read_bytes().splitlines():
        if not line.strip():
            continue
        document, reason = parse_json(line)
        if reason is not None:
            return reason
        if not isinstance(document, dict):
            return "malformed_result"
    return None


def _digest(path: Path) -> str | None:
    return sha256_file(path) if path.exists() else None


def evidence_paths(layout: "Layout", campaign: str, evaluation: str, workload_path: str = "") -> EvidencePaths:
    directory = layout.evidence_dir(campaign, evaluation)
    return EvidencePaths(
        directory,
        directory / "harness-result.json",
        directory / "measurements.jsonl",
        directory / "tmp",
        workload_path,
        evaluation,
    )


def _fresh_directory(path: Path) -> None:
    if path.exists():
        shutil.rmtree(path)
    path.mkdir(mode=DIRECTORY_MODE, parents=True)


def workload_copy(repo: Path, resolved: dict[str, Any], name: str | None, directory: Path) -> str:
    """A runner-owned copy of the workload from the base blob (or the external file); "" for none."""
    if name is None:
        return ""
    from autoresearch_git import git_bytes

    entry = resolved["resolution"]["workloads"][name]
    if entry["source"] == "base":
        data = git_bytes(repo, "cat-file", "blob", entry["blob"])
    else:
        data = Path(entry["path"]).read_bytes()
    target = directory / "workload"
    atomic_write(target, data)
    return str(target)


def _inside(root: Path, relative: str) -> Path:
    target = (root / relative).resolve()
    if relative.startswith("/") or (target != root.resolve() and root.resolve() not in target.parents):
        raise UsageError("usage", f"artifact path {relative!r} escapes the worktree", {"path": relative})
    return target


class ArtifactMismatchError(RejectedError):
    """A stored artifact no longer hashes to its manifest digest; nothing was evaluated."""

    def __init__(self, mismatched: list[dict[str, str]]) -> None:
        message = "stored artifacts differ from their pinned digests: " + ", ".join(i["path"] for i in mismatched)
        super().__init__("artifact_mismatch", message, {"mismatched": mismatched})
        self.mismatched = mismatched


def _copy_hashed(source: Path, target: Path) -> str:
    """Copy `source` to `target`; the sha256 of the bytes written, the ones the evaluator will read."""
    digest = hashlib.sha256()
    with source.open("rb") as reader, target.open("wb") as writer:
        for block in iter(lambda: reader.read(1 << 20), b""):
            digest.update(block)
            writer.write(block)
    return digest.hexdigest()


def materialize(
    layout: "Layout", repo: Path, campaign: str, evaluation: str, commit: str, manifest: list[dict[str, Any]]
) -> Path:
    """A fresh evaluator worktree at `commit` holding the manifest's artifacts and nothing else. Each
    artifact is hashed as it is copied, so the manifest digest recorded with the result is the hash of
    the bytes evaluated; on any mismatch the worktree is removed and `ArtifactMismatchError` raised."""
    from autoresearch_git import worktree_add, worktree_remove

    worktree = layout.eval_worktree(campaign, evaluation)
    if worktree.exists() and not worktree_remove(repo, worktree, force=True):
        shutil.rmtree(worktree)  # left by a crashed run and no longer registered
    worktree_add(repo, worktree, commit)
    mismatched = []
    for item in manifest:
        target = _inside(worktree, item["path"])
        target.parent.mkdir(parents=True, exist_ok=True)
        actual = _copy_hashed(layout.artifact(campaign, item["sha256"]), target)
        if actual != item["sha256"]:
            mismatched.append({"path": item["path"], "sha256": item["sha256"], "actual_sha256": actual})
    if mismatched:
        worktree_remove(repo, worktree, force=True)
        raise ArtifactMismatchError(mismatched)
    return worktree


def harness_modified(repo: Path, commit: str, resolved: dict[str, Any]) -> bool:
    """Whether the candidate's harness blobs differ from those frozen at init."""
    from autoresearch_git import blob_ids

    resolution = resolved["resolution"]
    paths = [path for path in resolution["protected_paths"] if path != ".gitmodules"]
    return blob_ids(repo, commit, paths) != resolution["harness_blobs"]


class Run(NamedTuple):
    checks: dict[str, dict[str, Any]]
    entry: "ProcResult | None"
    harness_modified: bool


def _check_record(result: "ProcResult", log: Path) -> dict[str, Any]:
    passed = result.exit_code == 0 and not result.timed_out
    return {
        "status": "pass" if passed else "fail",
        "exit_code": result.exit_code,
        "seconds": round(result.seconds, 3),
        "log_sha256": _digest(log),
    }


def run_checks(
    resolved: dict[str, Any], worktree: Path, paths: EvidencePaths, env: dict[str, str]
) -> dict[str, dict[str, Any]]:
    """Every required check, supervised with its own timeout, without the result variables."""
    from autoresearch_procs import run_supervised

    profile = resolved["resolution"]["profile"]["document"]
    check_env = {name: value for name, value in env.items() if name not in RESULT_VARIABLES}
    by_name = {check["name"]: check for check in profile["checks"]}
    checks = {}
    for name in resolved["required_checks"]:
        check = by_name[name]
        log = paths.directory / "checks" / f"{name}.log"
        result = run_supervised(
            argv_of(check["command"]),
            cwd=worktree,
            env=check_env,
            stdout=log,
            stderr=log,
            timeout=check["timeout_seconds"],
            grace=resolved["host"]["kill_grace_seconds"],
        )
        checks[name] = _check_record(result, log)
    return checks


def run_entry(
    resolved: dict[str, Any], worktree: Path, paths: EvidencePaths, env: dict[str, str], log: str = ""
) -> "ProcResult":
    """The entry command once, its output in `stdout<log>.log` and `stderr<log>.log`."""
    from autoresearch_procs import run_supervised

    entry = resolved["resolution"]["profile"]["document"]["entry"]
    return run_supervised(
        argv_of(entry["command"]),
        cwd=worktree,
        env=env,
        stdout=paths.directory / f"stdout{log}.log",
        stderr=paths.directory / f"stderr{log}.log",
        timeout=entry["timeout_seconds"],
        grace=resolved["host"]["kill_grace_seconds"],
    )


def run_commands(
    resolved: dict[str, Any], worktree: Path, paths: EvidencePaths, env: dict[str, str]
) -> tuple[dict[str, dict[str, Any]], "ProcResult"]:
    """Every required check, then the entry command, each supervised with its own timeout."""
    return run_checks(resolved, worktree, paths, env), run_entry(resolved, worktree, paths, env)


def invalid_reason(run: Run, paths: EvidencePaths, profile: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
    """The metrics and the reason the run is invalid: harness change, timeout, crash, bad measurements."""
    if run.harness_modified or run.entry is None:
        return {}, "harness_modified"
    raw = paths.result_file.read_bytes() if paths.result_file.exists() else None
    metrics, reason = validate_result(raw, profile)
    reason = reason or measurements_reason(paths.measurements_file)
    if run.entry.timed_out:
        return metrics, "timeout"
    if run.entry.exit_code != 0:
        return metrics, "crash"
    return metrics, reason


def _entry_record(entry: "ProcResult | None", paths: EvidencePaths) -> dict[str, Any] | None:
    if entry is None:
        return None
    return {
        "exit_code": entry.exit_code,
        "signal": entry.signal,
        "timed_out": entry.timed_out,
        "seconds": round(entry.seconds, 3),
        "stdout_sha256": _digest(paths.directory / "stdout.log"),
        "stderr_sha256": _digest(paths.directory / "stderr.log"),
    }


class Job(NamedTuple):
    """Everything one evaluation needs, read from the state and the frozen contract."""

    campaign: str
    evaluation: str
    record: dict[str, Any]
    resolved: dict[str, Any]
    repo: Path
    manifest: list[dict[str, Any]]


def result_document(job: Job, run: Run, paths: EvidencePaths, times: tuple[str, str]) -> dict[str, Any]:
    """The runner-written `result.json` of section 4.11."""
    resolution = job.resolved["resolution"]
    profile = resolution["profile"]["document"]
    metrics, reason = invalid_reason(run, paths, profile)
    checks_passed = all(check["status"] == "pass" for check in run.checks.values())
    score = metrics.get(profile["metric"]["name"]) if reason is None and checks_passed else None
    workload = job.record["workload"]
    return {
        "schema_version": 1,
        "campaign": job.campaign,
        "evaluation": job.evaluation,
        "submission": job.record["submission"],
        "role": job.record["role"],
        "stage": job.record["stage"],
        "segment": job.record["segment"],
        "commit": job.record["commit"],
        "profile_sha256": resolution["profile"]["sha256"],
        "workload": {"name": workload, "sha256": resolution["workloads"].get(workload, {}).get("sha256")},
        "started_at": times[0],
        "ended_at": times[1],
        "entry": _entry_record(run.entry, paths),
        "checks": run.checks,
        "checks_passed": checks_passed,
        "metrics": metrics,
        "score": score,
        "valid": reason is None,
        "invalid_reason": reason,
        "measurements_sha256": _digest(paths.measurements_file),
        "harness_result_sha256": _digest(paths.result_file),
        "artifacts": [{"path": item["path"], "sha256": item["sha256"]} for item in job.manifest],
        "environment_sha256": resolution["environment_sha256"],
        "paired": None,
    }


def _write_env(paths: EvidencePaths, env: dict[str, str], profile: dict[str, Any]) -> None:
    allowed = {name: env[name] for name in profile["entry"]["env"] if name in env}
    document = {"names": sorted(env), "values": allowed}
    atomic_write(paths.directory / "env.json", (canonical_json(document) + "\n").encode())


def execute(ctx: "Context", layout: "Layout", job: Job) -> dict[str, Any]:
    """Run the evaluation and write its evidence; returns the `result.json` document (written last)."""
    from autoresearch_git import worktree_remove

    profile = job.resolved["resolution"]["profile"]["document"]
    directory = layout.evidence_dir(job.campaign, job.evaluation)
    _fresh_directory(directory)
    workload = workload_copy(job.repo, job.resolved, job.record["workload"], directory)
    paths = evidence_paths(layout, job.campaign, job.evaluation, workload)
    paths.tmp.mkdir(mode=DIRECTORY_MODE)
    env = evaluator_env(profile, paths, job.record["role"], job.record["workload"], source=ctx.env or None)
    _write_env(paths, env, profile)
    started = iso(ctx.now())
    worktree = materialize(layout, job.repo, job.campaign, job.evaluation, job.record["commit"], job.manifest)
    try:
        if harness_modified(job.repo, job.record["commit"], job.resolved):
            run = Run({}, None, True)
        else:
            run = Run(*run_commands(job.resolved, worktree, paths, env), False)
    finally:
        worktree_remove(job.repo, worktree, force=True)
    document = result_document(job, run, paths, (started, iso(ctx.now())))
    atomic_write(directory / "result.json", canonical_json(document).encode())
    autoresearch_ledger.fault("after_evidence")
    return document


def missing_artifacts(layout: "Layout", campaign: str, manifest: list[dict[str, Any]]) -> list[dict[str, str]]:
    return [
        {"path": item["path"], "sha256": item["sha256"]}
        for item in manifest
        if not layout.artifact(campaign, item["sha256"]).is_file()
    ]


def usage_record(charged: dict[str, Any], reservation: dict[str, Any], evaluation: str, known: bool = True) -> dict:
    """The `usage_reconciled` data of an evaluation: what it is charged, against its reservation."""
    return {
        "target_kind": "evaluation",
        "target": evaluation,
        "known": known,
        "charged": charged,
        "reservation": reservation,
        "overshoot_tokens": 0,
        "pool": reservation["pool"],
    }


def _seconds(document: dict[str, Any]) -> float:
    entry = document["entry"] or {"seconds": 0}
    return entry["seconds"] + sum(check["seconds"] for check in document["checks"].values())


def _baseline_outcome(transaction: "Transaction", job: Job, document: dict[str, Any]) -> None:
    segment = job.record["segment"]
    if document["score"] is not None:
        data = {"evaluation": job.evaluation, "score": document["score"], "metrics": document["metrics"]}
        transaction.append(
            "baseline_established", data, key=f"baseline-ok:{segment}", segment=segment, evaluation=job.evaluation
        )
        return
    failed = sorted(name for name, check in document["checks"].items() if check["status"] != "pass")
    reason = document["invalid_reason"] or "required check failed: " + ", ".join(failed)
    transaction.append(
        "baseline_invalid",
        {"evaluation": job.evaluation, "reason": reason},
        key=f"baseline-bad:{segment}:{job.evaluation}",
        segment=segment,
        evaluation=job.evaluation,
    )
    transaction.append("campaign_paused", {"reason": "baseline_invalid"})


def _completion(document: dict[str, Any], result_sha: str) -> tuple[str, dict[str, Any]]:
    """The completion event's type and data; `paired` and `final` carry what decisions and reports read."""
    if document["valid"]:
        data = {
            "valid": True,
            "checks": document["checks"],
            "checks_passed": document["checks_passed"],
            "metrics": document["metrics"],
            "score": document["score"],
            "result_sha256": result_sha,
            "measurements_sha256": document["measurements_sha256"],
            "fenced": False,
        }
        if document.get("paired") is not None:
            data["paired"] = document["paired"]
        kind = "evaluation_completed"
    else:
        data = {"reason": document["invalid_reason"], "score": None, "fenced": False}
        kind = "evaluation_invalid"
    if document.get("final") is not None:
        data["final"] = document["final"]
    return kind, data


def record_outcome(
    ledger: "Ledger",
    ctx: "Context",
    job: Job,
    document: dict[str, Any],
    *,
    usage: dict[str, Any] | None = None,
    actor: str = "operator",
) -> None:
    """Append the completion (or invalidity), the evaluator charge and, for a baseline, its outcome.

    A completion whose attempt was fenced, whose round closed or whose campaign stopped is recorded
    with `fenced: true` and charged, and is never decided (section 7.4). `usage` replaces the local
    charge (the run's seconds); the evaluation's marker is released once the outcome is durable.
    """
    from autoresearch_decide import fence_reason
    from autoresearch_ledger import lock_timeout

    result_sha = sha256_bytes(canonical_json(document).encode())
    with ledger.transaction(actor, timeout=lock_timeout(ctx.env)) as transaction:
        if f"done:{job.evaluation}" not in transaction.state["keys"]:
            if usage is None:
                seconds = {"evaluator_seconds": round(_seconds(document), 3)}
                usage = usage_record(seconds, job.record["reservation"], job.evaluation)
            kind, data = _completion(document, result_sha)
            fence = fence_reason(transaction.state, job.record)
            if fence is not None:
                data.update(fenced=True, fence_reason=fence)
            transaction.append(kind, data, key=f"done:{job.evaluation}", evaluation=job.evaluation)
            transaction.append("usage_reconciled", usage, key=f"usage:{job.evaluation}")
            if job.record["role"] == "baseline":
                _baseline_outcome(transaction, job, document)
    assert ctx.workspace is not None
    release_markers([marker_path(ctx.workspace, job.campaign, job.evaluation)])


def mark_unreproducible(ledger: "Ledger", ctx: "Context", job: Job, missing: dict[str, Any]) -> None:
    """The submission cannot be rebuilt: record it, close the evaluation with a null score, free its time."""
    from autoresearch_ledger import lock_timeout

    with ledger.transaction("operator", timeout=lock_timeout(ctx.env)) as transaction:
        submission = job.record["submission"]
        transaction.append("submission_unreproducible", missing, key=f"unrepro:{submission}", submission=submission)
        data = {"reason": "unreproducible", "score": None, "fenced": False}
        transaction.append("evaluation_invalid", data, key=f"done:{job.evaluation}", evaluation=job.evaluation)
        usage = usage_record({"evaluator_seconds": 0.0}, job.record["reservation"], job.evaluation)
        transaction.append("usage_reconciled", usage, key=f"usage:{job.evaluation}")
    assert ctx.workspace is not None
    release_markers([marker_path(ctx.workspace, job.campaign, job.evaluation)])


def summary(state: dict[str, Any], evaluation: str) -> dict[str, Any]:
    record = state["evaluations"][evaluation]
    done = record["status"] in DONE
    return {
        "evaluation": evaluation,
        "valid": None if not done else record["status"] == "completed",
        "score": record["score"],
        "checks_passed": record.get("checks_passed"),
        "invalid_reason": record.get("invalid_reason"),
    }


def load_job(ctx: "Context", campaign: str, evaluation: str) -> tuple["Ledger", Job | None, dict[str, Any]]:
    """The ledger, the job (None once the evaluation is done) and the state it was read from."""
    from autoresearch_contract import load_resolved
    from autoresearch_ledger import campaign_ledger, lock_timeout
    from autoresearch_state import fold
    from autoresearch_workspace import Layout

    assert ctx.workspace is not None
    ledger = campaign_ledger(ctx.workspace, campaign, now=ctx.now)
    state = fold(ledger.read(), campaign)
    record = state["evaluations"].get(evaluation)
    if record is None:
        raise UsageError("usage", f"no evaluation {evaluation} in campaign {campaign}", {"evaluation": evaluation})
    if record["backend"] == "local" and record["status"] not in DONE:
        hold_marker(ctx.workspace, campaign, evaluation, lock_timeout(ctx.env))  # a live holder finishes first
        state = fold(ledger.read(), campaign)
        record = state["evaluations"][evaluation]
    if record["status"] in DONE:
        release_markers([marker_path(ctx.workspace, campaign, evaluation)])
        return ledger, None, state
    resolved = load_resolved(Layout(ctx.workspace), campaign, state)
    assert resolved is not None  # an evaluation is only requested after the freeze
    submission = state["submissions"].get(record["submission"] or "", {})
    job = Job(campaign, evaluation, record, resolved, Path(state["repo"]), submission.get("artifacts", []))
    return ledger, job, state


def _execute_and_record(ctx: "Context", layout: "Layout", ledger: "Ledger", job: Job) -> None:
    """Run the evaluation and record it; a tampered artifact makes the submission unreproducible."""
    try:
        document = execute(ctx, layout, job)
    except ArtifactMismatchError as error:
        mark_unreproducible(ledger, ctx, job, {"mismatched": error.mismatched})
    else:
        record_outcome(ledger, ctx, job, document)


def evaluate_local(ctx: "Context", campaign: str, evaluation: str) -> dict[str, Any]:
    """Run one requested evaluation to its recorded outcome; a done evaluation is only summarized."""
    from autoresearch_git import object_exists
    from autoresearch_state import fold
    from autoresearch_workspace import Layout

    assert ctx.workspace is not None
    ledger, job, state = load_job(ctx, campaign, evaluation)
    if job is not None:
        layout = Layout(ctx.workspace)
        missing = missing_artifacts(layout, campaign, job.manifest)
        if not object_exists(job.repo, job.record["commit"]):
            mark_unreproducible(ledger, ctx, job, {"missing_commit": job.record["commit"]})
        elif missing:
            mark_unreproducible(ledger, ctx, job, {"missing": missing})
        else:
            _execute_and_record(ctx, layout, ledger, job)
        state = fold(ledger.read(), campaign)
    return summary(state, evaluation)


def baseline_ref(campaign: str, segment: str) -> str:
    """`refs/autoresearch/<c>/baseline` for the first segment, `baseline-<seg>` for later ones."""
    name = "baseline" if segment == FIRST_SEGMENT else f"baseline-{segment}"
    return f"refs/autoresearch/{campaign}/{name}"


def pin(repo: Path, ref: str, commit: str) -> None:
    """Create `ref` at `commit`; an existing ref at the same commit is the same pin."""
    from autoresearch_git import create_ref, ref_value

    if ref_value(repo, ref) != commit:
        create_ref(repo, ref, commit)


def append_request(
    ctx: "Context", transaction: "Transaction", campaign: str, data: dict[str, Any], **ids: str | None
) -> str:
    """Allocate the next evaluation id and request it; a local one is marked in progress first."""
    evaluation = f"ev-{transaction.state['counters']['evaluation'] + 1:04d}"
    if data["backend"] == "local":
        assert ctx.workspace is not None
        hold_marker(ctx.workspace, campaign, evaluation)
    transaction.append("evaluation_requested", data, key=f"eval:{evaluation}", evaluation=evaluation, **ids)
    return evaluation


def request_baseline(ctx: "Context", campaign: str) -> str:
    """Pin the segment's baseline commit and request its evaluation once; the evaluation id."""
    from autoresearch_budget import admit_evaluation
    from autoresearch_contract import load_resolved
    from autoresearch_git import tree_of
    from autoresearch_ledger import campaign_ledger, lock_timeout
    from autoresearch_state import fold
    from autoresearch_workspace import Layout

    assert ctx.workspace is not None
    ledger = campaign_ledger(ctx.workspace, campaign, now=ctx.now)
    state = fold(ledger.read(), campaign)
    resolved = load_resolved(Layout(ctx.workspace), campaign, state)
    assert resolved is not None
    profile = resolved["resolution"]["profile"]["document"]
    segment = state["segment"]
    repo = Path(state["repo"])
    commit = state["segments"][segment]["baseline_commit"]
    ref = baseline_ref(campaign, segment)
    pin(repo, ref, commit)
    tree = tree_of(repo, commit)
    with ledger.transaction("operator", timeout=lock_timeout(ctx.env)) as transaction:
        transaction.append(
            "baseline_pinned", {"commit": commit, "tree": tree, "ref": ref}, key=f"baseline:{segment}", segment=segment
        )
        existing = transaction.state["segments"][segment].get("baseline_evaluation")
        if existing is not None:
            return existing
        reservation = admit_evaluation(transaction.state, resolved, profile, "baseline")
        data = {
            "role": "baseline",
            "stage": "development",
            "commit": commit,
            "workload": resolved["evaluation"]["search_workload"],
            "backend": profile["backend"]["kind"],
            "reservation": reservation.data(),
        }
        return append_request(ctx, transaction, campaign, data, segment=segment)


def establish_baseline(ctx: "Context", campaign: str) -> dict[str, Any]:
    """Init's baseline step (section 5.1): pin, evaluate cleanly, record established or invalid.

    On the command backend the evaluation is submitted and `poll` finishes it (status `submitted`).
    """
    from autoresearch_backend import submit_evaluation

    with marker_scope():
        evaluation = request_baseline(ctx, campaign)
        result = submit_evaluation(ctx, campaign, evaluation)
    if result["valid"] is None:
        return {"evaluation": evaluation, "valid": None, "score": None, "status": result["state"]}
    status = "established" if result["score"] is not None else "invalid"
    if status == "established":
        publish_baseline(ctx, campaign)
        repeat_baseline(ctx, campaign, evaluation)
    return {"evaluation": evaluation, "valid": result["valid"], "score": result["score"], "status": status}


def publish_baseline(ctx: "Context", campaign: str) -> None:
    """The baseline is the first leader: point the leader ref at it."""
    from autoresearch_decide import sync_leader_ref
    from autoresearch_ledger import campaign_ledger
    from autoresearch_state import fold

    assert ctx.workspace is not None
    state = fold(campaign_ledger(ctx.workspace, campaign).read(), campaign)
    sync_leader_ref(Path(state["repo"]), campaign, state)


def repeat_baseline(ctx: "Context", campaign: str, evaluation: str) -> None:
    """`determinism.baseline_repeats > 1`: evaluate the baseline again; a disagreement pauses the profile."""
    from autoresearch_contract import load_resolved
    from autoresearch_ledger import campaign_ledger
    from autoresearch_state import fold
    from autoresearch_workspace import Layout

    assert ctx.workspace is not None
    state = fold(campaign_ledger(ctx.workspace, campaign).read(), campaign)
    resolved = load_resolved(Layout(ctx.workspace), campaign, state)
    assert resolved is not None
    profile = resolved["resolution"]["profile"]["document"]
    if profile["mode"] != "deterministic":
        return
    for _ in range(profile["determinism"]["baseline_repeats"] - 1):
        evaluate_and_decide(ctx, campaign, request_repeat(ctx, campaign, evaluation))


def baseline_hook(ctx: "Context", layout: "Layout", campaign: str, resolved: dict[str, Any], deferred: bool) -> dict:
    """`autoresearch_contract.BASELINE_HOOK`: the baseline evaluation, unless `--no-baseline` deferred it."""
    if deferred:
        return {"evaluation": None, "valid": None, "score": None, "status": "deferred"}
    return establish_baseline(ctx, campaign)


def request_candidate(ctx: "Context", campaign: str, submission: str) -> str:
    """Request the evaluation of a pinned submission once; a submission already evaluated reuses it."""
    from autoresearch_budget import admit_evaluation
    from autoresearch_contract import load_resolved
    from autoresearch_errors import RejectedError
    from autoresearch_ledger import campaign_ledger, lock_timeout
    from autoresearch_workspace import Layout

    assert ctx.workspace is not None
    ledger = campaign_ledger(ctx.workspace, campaign, now=ctx.now)
    with ledger.transaction("operator", timeout=lock_timeout(ctx.env)) as transaction:
        state = transaction.state
        record = state["submissions"].get(submission)
        if record is None:
            raise UsageError("usage", f"no submission {submission} in campaign {campaign}", {"submission": submission})
        if record["status"] in ("rejected", "unreproducible", "received"):
            raise RejectedError(
                record.get("code") or "not_a_commit",
                f"{submission} is {record['status']}; only a pinned submission is evaluated",
                {"submission": submission, "status": record["status"]},
            )
        if record["evaluations"]:
            return record["evaluations"][0]
        resolved = load_resolved(Layout(ctx.workspace), campaign, state)
        assert resolved is not None
        profile = resolved["resolution"]["profile"]["document"]
        reservation = admit_evaluation(state, resolved, profile, "candidate")
        data = {
            "role": "candidate",
            "stage": "development",
            "commit": record["commit"],
            "workload": resolved["evaluation"]["search_workload"],
            "backend": profile["backend"]["kind"],
            "reservation": reservation.data(),
        }
        round_id = state["attempts"][record["attempt"]]["round"]  # a round's candidate carries its round
        ids = {"segment": state["segment"], "submission": submission, "round": round_id}
        return append_request(ctx, transaction, campaign, data, **ids)


def request_repeat(ctx: "Context", campaign: str, original: str) -> str:
    """Request the same commit, workload and artifacts again (`evaluate --repeat EV`)."""
    from autoresearch_budget import admit_evaluation
    from autoresearch_contract import load_resolved
    from autoresearch_ledger import campaign_ledger, lock_timeout
    from autoresearch_workspace import Layout

    assert ctx.workspace is not None
    ledger = campaign_ledger(ctx.workspace, campaign, now=ctx.now)
    with ledger.transaction("operator", timeout=lock_timeout(ctx.env)) as transaction:
        state = transaction.state
        record = state["evaluations"].get(original)
        if record is None or record["status"] not in DONE or record["role"] not in REPEATABLE:
            raise UsageError("usage", f"{original} is not a finished single-run evaluation", {"evaluation": original})
        resolved = load_resolved(Layout(ctx.workspace), campaign, state)
        assert resolved is not None
        profile = resolved["resolution"]["profile"]["document"]
        if profile["mode"] != "deterministic":
            raise UsageError("usage", "a repeat check needs a deterministic profile", {"mode": profile["mode"]})
        reservation = admit_evaluation(state, resolved, profile, "repeat")
        data = {
            "role": "repeat",
            "stage": record["stage"],
            "commit": record["commit"],
            "workload": record["workload"],
            "backend": profile["backend"]["kind"],
            "reservation": reservation.data(),
            "repeat_of": original,
        }
        ids = {"segment": state["segment"], "submission": record["submission"]}
        return append_request(ctx, transaction, campaign, data, **ids)


def evaluate_and_decide(ctx: "Context", campaign: str, evaluation: str) -> dict[str, Any]:
    """Run an evaluation (inline on the local backend, submitted on the command backend), then record
    the decision it calls for (section 5.3); a submitted evaluation is decided by `poll`."""
    from autoresearch_backend import submit_evaluation
    from autoresearch_decide import conclude

    result = submit_evaluation(ctx, campaign, evaluation)
    return {**result, "decision": conclude(ctx, campaign, evaluation)}


def evaluate_command(arguments: "argparse.Namespace", ctx: "Context") -> dict[str, Any]:
    """`evaluate --submission S`, `--baseline`, `--repeat EV` or `--final`; a decision follows each run."""
    campaign = arguments.campaign
    with marker_scope():
        if arguments.final:
            from autoresearch_confirm import run_final

            return run_final(ctx, campaign)
        if arguments.baseline:
            evaluation = request_baseline(ctx, campaign)
        elif arguments.repeat is not None:
            evaluation = request_repeat(ctx, campaign, arguments.repeat)
        else:
            evaluation = request_candidate(ctx, campaign, arguments.submission)
        return evaluate_and_decide(ctx, campaign, evaluation)


@register("evaluation_completed")
def _on_completed(state: dict[str, Any], event: dict[str, Any]) -> None:
    data = event["data"]
    record = state["evaluations"][event["evaluation"]]
    failed = sorted(name for name, check in data["checks"].items() if check["status"] != "pass")
    record.update(status="completed", score=data["score"], checks_passed=data["checks_passed"], fenced=data["fenced"])
    record.update(failed_checks=failed, paired=data.get("paired"), final=data.get("final"))
    record["fence_reason"] = data.get("fence_reason")


@register("evaluation_invalid")
def _on_invalid(state: dict[str, Any], event: dict[str, Any]) -> None:
    data = event["data"]
    record = state["evaluations"][event["evaluation"]]
    record.update(status="invalid", score=None, invalid_reason=data["reason"], fenced=data["fenced"])
    record.update(final=data.get("final"), fence_reason=data.get("fence_reason"))


@register("baseline_pinned")
def _on_baseline_pinned(state: dict[str, Any], event: dict[str, Any]) -> None:
    state["baseline"] = {"commit": event["data"]["commit"], "evaluation": None, "score": None}
    state["segments"][event["segment"]]["baseline_ref"] = event["data"]["ref"]


@register("baseline_established")
def _on_baseline_established(state: dict[str, Any], event: dict[str, Any]) -> None:
    data = event["data"]
    state["baseline"].update(evaluation=data["evaluation"], score=data["score"])
    commit = state["baseline"]["commit"]
    state["leader"] = {
        "submission": None,
        "commit": commit,
        "score": data["score"],
        "stage": "baseline",
        "decision": None,
    }
    state["status"] = "active"


@register("baseline_invalid")
def _on_baseline_invalid(state: dict[str, Any], event: dict[str, Any]) -> None:
    state["baseline"]["evaluation"] = event["data"]["evaluation"]


@register("campaign_paused")
def _on_campaign_paused(state: dict[str, Any], event: dict[str, Any]) -> None:
    state["status"] = "paused"
    state["paused_reason"] = event["data"]["reason"]

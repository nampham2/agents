"""Evaluation backends (sections 5.4 and 6.8): `local` runs inline, `command` runs elsewhere.

The command backend is three operator-configured commands (`submit`, `status`, optional `cancel`),
each printing one JSON object. The evaluation id `<campaign>/<ev>` is the idempotency key. The
request and its reservation are durable before any submission, and every submission is preceded by
a status lookup by id, so a lost response or a restart never launches a second job. An answer the
runner cannot resolve makes the evaluation `unknown`, which keeps its reservation; a status that
never comes only prompts another `poll` and never supplies a score. A terminal result is copied into
the evidence folder and validated exactly like a local run, recorded once (`done:<ev>`), fenced
against the campaign's state at completion, and decided through `conclude`.
"""

import json
import math
import os
import subprocess
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

from autoresearch_errors import ExternalError
from autoresearch_files import atomic_write, canonical_json, iso
from autoresearch_state import register

if TYPE_CHECKING:
    import argparse

    from autoresearch_cli import Context
    from autoresearch_evaluate import Job
    from autoresearch_ledger import Ledger

TERMINAL = ("completed", "invalid", "cancelled")
REMOTE_DONE = ("succeeded", "failed")
RUNNING = ("queued", "running")
TIMING = ("queue_seconds", "execution_seconds", "billed_seconds")


def call_backend(
    profile_backend: dict[str, Any], op: str, env: Mapping[str, str], *, cwd: Path | None = None
) -> dict[str, Any]:
    """Run the backend's `op` argv and parse the one JSON object it prints on stdout."""
    try:
        completed = subprocess.run(
            list(profile_backend[op]),
            env=dict(env),
            cwd=cwd,
            capture_output=True,
            timeout=profile_backend["command_timeout_seconds"],
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ExternalError("backend_failed", f"backend {op} did not run: {error}", {"op": op}) from None
    if completed.returncode != 0:
        details = {"op": op, "exit_code": completed.returncode, "stderr": completed.stderr.decode(errors="replace")}
        raise ExternalError("backend_failed", f"backend {op} exited {completed.returncode}", details)
    try:
        answer = json.loads(completed.stdout)
    except ValueError:
        answer = None
    if not isinstance(answer, dict):
        raise ExternalError("backend_malformed", f"backend {op} did not print one JSON object", {"op": op})
    return answer


class Remote(NamedTuple):
    """One command-backend evaluation as the ledger holds it now."""

    ledger: "Ledger"
    campaign: str
    evaluation: str
    state: dict[str, Any]
    record: dict[str, Any]
    backend: dict[str, Any]
    env: dict[str, str]
    repo: Path


def _ref(state: dict[str, Any], record: dict[str, Any]) -> str:
    submission = state["submissions"].get(record["submission"] or "")
    if submission is not None:
        return submission["ref"]
    return state["segments"][record["segment"]].get("baseline_ref") or ""


def _env(ctx: "Context", campaign: str, evaluation: str, state: dict[str, Any], record: dict[str, Any]) -> dict:
    """The operator's environment plus the evaluation's ids (the backend is operator-configured)."""
    assert ctx.workspace is not None
    result_file = ctx.workspace / "campaigns" / campaign / "evidence" / evaluation / "harness-result.json"
    return {
        **(ctx.env or os.environ),
        "AUTORESEARCH_EVAL_ID": f"{campaign}/{evaluation}",
        "AUTORESEARCH_HANDLE": record["handle"] or "",
        "AUTORESEARCH_COMMIT": record["commit"],
        "AUTORESEARCH_REF": _ref(state, record),
        "AUTORESEARCH_REPO": state["repo"],
        "AUTORESEARCH_RESULT_FILE": str(result_file),
        "AUTORESEARCH_ROLE": record["role"],
        "AUTORESEARCH_WORKLOAD": record["workload"] or "",
    }


def load_remote(ctx: "Context", campaign: str, evaluation: str) -> Remote:
    from autoresearch_ledger import campaign_ledger
    from autoresearch_runner import resolved_contract
    from autoresearch_state import fold

    assert ctx.workspace is not None
    ledger = campaign_ledger(ctx.workspace, campaign, now=ctx.now)
    state = fold(ledger.read(), campaign)
    record = state["evaluations"][evaluation]
    backend = resolved_contract(ctx, campaign, state)["resolution"]["profile"]["document"]["backend"]
    env = _env(ctx, campaign, evaluation, state, record)
    return Remote(ledger, campaign, evaluation, state, record, backend, env, Path(state["repo"]))


def _append(ctx: "Context", remote: Remote, type: str, data: dict[str, Any], key: str) -> None:
    from autoresearch_ledger import lock_timeout

    with remote.ledger.transaction("poller", timeout=lock_timeout(ctx.env)) as transaction:
        transaction.append(type, data, key=key, evaluation=remote.evaluation)


def _submit(ctx: "Context", remote: Remote, answer: dict[str, Any]) -> dict[str, Any] | None:
    """Status found no job and none was ever acknowledged: submit (again) under the same id."""
    try:
        reply = call_backend(remote.backend, "submit", remote.env, cwd=remote.repo)
    except ExternalError:
        return None  # left as it was; the next poll looks the id up again
    handle = reply.get("handle")
    if isinstance(handle, str) and handle:
        state = reply.get("state") if reply.get("state") in RUNNING else "queued"
        _append(ctx, remote, "evaluation_submitted", {"handle": handle, "state": state}, f"handle:{remote.evaluation}")
    return None


def _unknown(ctx: "Context", remote: Remote, reason: str) -> None:
    if remote.record["status"] in ("unknown", "cancel_requested"):
        return  # recorded once per episode; a cancellation keeps waiting for a terminal answer
    key = f"unknown:{remote.evaluation}:{remote.record.get('unknowns', 0) + 1}"
    _append(ctx, remote, "evaluation_unknown", {"reason": reason}, key)


def _not_found(ctx: "Context", remote: Remote, answer: dict[str, Any]) -> dict[str, Any] | None:
    if remote.record["status"] == "cancel_requested":
        return _cancelled(ctx, remote, answer)
    if remote.record["handle"]:
        _unknown(ctx, remote, "handle vanished")
        return None
    return _submit(ctx, remote, answer)


def _current(record: dict[str, Any]) -> str | None:
    """The state last recorded: the submit answer's while `submitted`, else the status itself."""
    return record.get("remote_state") if record["status"] == "submitted" else record["status"]


def _running(ctx: "Context", remote: Remote, answer: dict[str, Any]) -> dict[str, Any] | None:
    record, state = remote.record, answer["state"]
    if not record["handle"]:
        handle = answer.get("handle") if isinstance(answer.get("handle"), str) else ""
        _append(ctx, remote, "evaluation_submitted", {"handle": handle, "state": state}, f"handle:{remote.evaluation}")
    elif record["status"] != "cancel_requested" and _current(record) != state:
        key = f"status:{remote.evaluation}:{state}:{record.get('transitions', 0)}"
        _append(ctx, remote, "evaluation_status", {"state": state}, key)
    return None


def _number(value: Any) -> float | None:
    finite = isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
    return value if finite and value >= 0 else None


def remote_usage(record: dict[str, Any], evaluation: str, answer: dict[str, Any]) -> dict[str, Any]:
    """Billed compute (else execution time, else the whole reservation), with queue wait and execution
    time kept beside it."""
    from autoresearch_evaluate import usage_record

    timing = {name: answer[name] for name in TIMING if _number(answer.get(name)) is not None}
    billed = timing.get("billed_seconds", timing.get("execution_seconds"))
    seconds = record["reservation"]["evaluator_seconds"] if billed is None else billed
    return usage_record({"evaluator_seconds": seconds, **timing}, record["reservation"], evaluation, billed is not None)


def _cancelled(ctx: "Context", remote: Remote, answer: dict[str, Any]) -> dict[str, Any] | None:
    from autoresearch_ledger import lock_timeout

    with remote.ledger.transaction("poller", timeout=lock_timeout(ctx.env)) as transaction:
        evaluation = remote.evaluation
        transaction.append(
            "evaluation_cancelled", {"confirmed": True}, key=f"cancelled:{evaluation}", evaluation=evaluation
        )
        usage = remote_usage(remote.record, evaluation, answer)
        transaction.append("usage_reconciled", usage, key=f"usage:{evaluation}")
    return None


def _result_bytes(answer: dict[str, Any]) -> bytes | None:
    """The harness result as the backend gave it: inline `result`, or the file `result_file` names."""
    if "result" in answer:
        result = answer["result"]
        return result.encode() if isinstance(result, str) else json.dumps(result).encode()
    path = answer.get("result_file")
    if isinstance(path, str) and Path(path).is_file():
        return Path(path).read_bytes()
    return None


def _checks(resolved: dict[str, Any], reported: Any) -> dict[str, dict[str, Any]]:
    """Every required check as the backend reported it; one it did not report has failed."""
    reported = reported if isinstance(reported, dict) else {}
    checks = {}
    for name in resolved["required_checks"]:
        item = reported.get(name)
        item = item if isinstance(item, dict) else {}
        checks[name] = {
            "status": "pass" if item.get("status") == "pass" else "fail",
            "exit_code": item.get("exit_code"),
            "seconds": _number(item.get("seconds")) or 0,
            "log_sha256": None,
        }
    return checks


def remote_document(ctx: "Context", job: "Job", answer: dict[str, Any]) -> dict[str, Any]:
    """Copy the backend's result into the evidence folder and build `result.json` as a local run does."""
    from autoresearch_evaluate import Run, evidence_paths, harness_modified, result_document
    from autoresearch_procs import ProcResult
    from autoresearch_workspace import Layout

    assert ctx.workspace is not None
    paths = evidence_paths(Layout(ctx.workspace), job.campaign, job.evaluation)
    paths.directory.mkdir(parents=True, exist_ok=True)
    atomic_write(paths.directory / "backend-status.json", (canonical_json(answer) + "\n").encode())
    raw = _result_bytes(answer)
    if raw is not None:
        atomic_write(paths.result_file, raw)
    if harness_modified(job.repo, job.record["commit"], job.resolved):
        run = Run({}, None, True)
    else:
        seconds = _number(answer.get("execution_seconds")) or 0
        entry = ProcResult(
            0 if answer["state"] == "succeeded" else 1, None, answer.get("timed_out") is True, seconds, 0
        )
        run = Run(_checks(job.resolved, answer.get("checks")), entry, False)
    now = iso(ctx.now())
    document = result_document(job, run, paths, (now, now))
    atomic_write(paths.directory / "result.json", canonical_json(document).encode())
    return document


def complete(ctx: "Context", campaign: str, evaluation: str, answer: dict[str, Any]) -> dict[str, Any]:
    """Record a terminal answer once (a duplicate changes nothing), then decide unless fenced."""
    from autoresearch_decide import conclude
    from autoresearch_evaluate import load_job, publish_baseline, record_outcome

    ledger, job, _ = load_job(ctx, campaign, evaluation)
    if job is not None:
        document = remote_document(ctx, job, answer)
        usage = remote_usage(job.record, evaluation, answer)
        record_outcome(ledger, ctx, job, document, usage=usage, actor="poller")
        if job.record["role"] == "baseline":
            publish_baseline(ctx, campaign)
    decision = conclude(ctx, campaign, evaluation)
    if decision is not None and decision.get("decision") is not None:
        advance_branch_of(ctx, ledger, campaign, evaluation)
    return {"decision": decision}


def advance_branch_of(ctx: "Context", ledger: "Ledger", campaign: str, evaluation: str) -> None:
    """Move the pointers of the branch whose submission the decided evaluation scored."""
    from autoresearch_runner import advance_branch, resolved_contract
    from autoresearch_state import fold

    state = fold(ledger.read(), campaign)
    submission = state["evaluations"][evaluation]["submission"]
    if submission is not None and state["submissions"][submission]["branch"] in state["branches"]:
        advance_branch(ctx, ledger, submission, resolved_contract(ctx, campaign, state)["evaluation"]["direction"])


def _done(ctx: "Context", remote: Remote, answer: dict[str, Any]) -> dict[str, Any] | None:
    return complete(ctx, remote.campaign, remote.evaluation, answer)["decision"]


STEPS: dict[str, Callable[["Context", Remote, dict[str, Any]], dict[str, Any] | None]] = {
    "not_found": _not_found,
    "queued": _running,
    "running": _running,
    "succeeded": _done,
    "failed": _done,
    "cancelled": _cancelled,
}


def _status(remote: Remote) -> dict[str, Any]:
    try:
        return call_backend(remote.backend, "status", remote.env, cwd=remote.repo)
    except ExternalError as error:
        return {"state": "unknown", "reason": error.code}


def reconcile(ctx: "Context", campaign: str, evaluation: str) -> dict[str, Any]:
    """Look the evaluation up by id and take the step its state calls for; `{evaluation, from[, to,
    decision]}`. A local or finished evaluation is left alone."""
    remote = load_remote(ctx, campaign, evaluation)
    before = remote.record["status"]
    result: dict[str, Any] = {"evaluation": evaluation, "from": before}
    if before in TERMINAL or remote.record["backend"] != "command":
        return result
    answer = _status(remote)
    step = STEPS.get(str(answer.get("state")))
    if step is None:
        _unknown(ctx, remote, str(answer.get("reason") or f"backend state {answer.get('state')!r}"))
        decision = None
    else:
        decision = step(ctx, remote, answer)
    after = load_remote(ctx, campaign, evaluation).record["status"]
    if after != before:
        result["to"] = after
    if decision is not None:
        result["decision"] = decision
    return result


def submit_evaluation(ctx: "Context", campaign: str, evaluation: str) -> dict[str, Any]:
    """Start a requested evaluation: inline on the local backend (its result), else reconcile-then-submit
    on the command backend (its summary and `state`)."""
    from autoresearch_evaluate import evaluate_local, summary

    remote = load_remote(ctx, campaign, evaluation)
    if remote.record["backend"] == "local":
        return evaluate_local(ctx, campaign, evaluation)
    reconcile(ctx, campaign, evaluation)
    state = load_remote(ctx, campaign, evaluation).state
    return {**summary(state, evaluation), "state": state["evaluations"][evaluation]["status"]}


def outstanding(state: dict[str, Any]) -> list[str]:
    """Command-backend evaluations not yet terminal (each still holds its reservation)."""
    return sorted(
        name
        for name, record in state["evaluations"].items()
        if record["backend"] == "command" and record["status"] not in TERMINAL
    )


def cancel_evaluation(ctx: "Context", campaign: str, evaluation: str) -> dict[str, Any]:
    """Record the cancel request, then ask the backend; accounting goes on until it confirms a stop."""
    remote = load_remote(ctx, campaign, evaluation)
    _append(ctx, remote, "evaluation_cancel_requested", {}, f"cancel:{evaluation}")
    if remote.backend["cancel"] is not None:
        try:
            call_backend(remote.backend, "cancel", remote.env, cwd=remote.repo)
        except ExternalError:
            pass  # the status lookup still decides when it has stopped
    return {"evaluation": evaluation}


def poll_campaign(ctx: "Context", campaign: str) -> tuple[list[dict], list[dict], int]:
    """Advance every outstanding command evaluation once; then finish a cancellation they held up."""
    from autoresearch_ledger import campaign_ledger
    from autoresearch_runner import finish_cancel, run_lock
    from autoresearch_state import fold

    assert ctx.workspace is not None
    ledger = campaign_ledger(ctx.workspace, campaign, now=ctx.now)
    advanced, decisions = [], []
    for evaluation in outstanding(fold(ledger.read(), campaign)):
        result = reconcile(ctx, campaign, evaluation)
        if "to" in result:
            advanced.append(
                {"campaign": campaign, "evaluation": evaluation, "from": result["from"], "to": result["to"]}
            )
        decision = result.get("decision") or {}
        if decision.get("decision") is not None:
            decisions.append({"campaign": campaign, "evaluation": evaluation, **decision})
    state = fold(ledger.read(), campaign)
    if state["status"] == "cancelling":
        with run_lock(ctx.workspace, campaign) as held:
            if held:
                finish_cancel(ctx, ledger)
    return advanced, decisions, len(outstanding(fold(ledger.read(), campaign)))


def poll(ctx: "Context", campaign: str | None) -> dict[str, Any]:
    """`poll`: one pass over the named campaign, or every campaign in the workspace."""
    from autoresearch_workspace import Layout

    assert ctx.workspace is not None
    campaigns = Layout(ctx.workspace).campaigns()
    names = [campaign] if campaign else sorted(path.parent.name for path in campaigns.glob("*/events.jsonl"))
    answer: dict[str, Any] = {"advanced": [], "decisions": [], "pending": 0}
    for name in names:
        advanced, decisions, pending = poll_campaign(ctx, name)
        answer["advanced"] += advanced
        answer["decisions"] += decisions
        answer["pending"] += pending
    return answer


def poll_command(arguments: "argparse.Namespace", ctx: "Context") -> dict[str, Any]:
    return poll(ctx, arguments.campaign)


# Fold handlers of the async evaluation events (section 4.3).


@register("evaluation_submitted")
def _on_submitted(state: dict[str, Any], event: dict[str, Any]) -> None:
    record = state["evaluations"][event["evaluation"]]
    record.update(status="submitted", handle=event["data"]["handle"], remote_state=event["data"]["state"])
    record["transitions"] = record.get("transitions", 0) + 1


@register("evaluation_status")
def _on_status(state: dict[str, Any], event: dict[str, Any]) -> None:
    record = state["evaluations"][event["evaluation"]]
    record.update(status=event["data"]["state"], remote_state=event["data"]["state"])
    record["transitions"] = record.get("transitions", 0) + 1


@register("evaluation_unknown")
def _on_unknown(state: dict[str, Any], event: dict[str, Any]) -> None:
    record = state["evaluations"][event["evaluation"]]
    record.update(status="unknown", unknown_reason=event["data"]["reason"])
    record["unknowns"] = record.get("unknowns", 0) + 1
    record["transitions"] = record.get("transitions", 0) + 1


@register("evaluation_cancel_requested")
def _on_cancel_requested(state: dict[str, Any], event: dict[str, Any]) -> None:
    state["evaluations"][event["evaluation"]]["status"] = "cancel_requested"


@register("evaluation_cancelled")
def _on_cancelled(state: dict[str, Any], event: dict[str, Any]) -> None:
    state["evaluations"][event["evaluation"]]["status"] = "cancelled"

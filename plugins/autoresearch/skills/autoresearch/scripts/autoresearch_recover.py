"""The `recover` command (section 6.3): repair a torn tail, stop on mid-file corruption with the
bytes preserved, reconcile live work and rebuild the derived views from the ledger.

T04 owns the tail repair, the corruption stop and the state view; T06 adds the submission check
(a missing artifact or commit makes a submission unreproducible, a missing pin ref is re-created);
T08 adds the reconciliation of attempts (a headless attempt whose runner died is killed if its group
is still alive and ended `lost`, charged its reported usage or its whole reservation) and of local
evaluations left requested (`invalid(interrupted)`), both only while no runner holds the run lock,
and the summary view; T09 closes only local evaluations whose evaluation-in-progress marker no live
process holds, and reconciles command-backend evaluations by a status lookup (section 6.8).
"""

from pathlib import Path
from typing import Any

import autoresearch_ledger
from autoresearch_cli import Context
from autoresearch_errors import ConfigError
from autoresearch_files import DIRECTORY_MODE, atomic_write, canonical_json
from autoresearch_ledger import Ledger, campaign_ledger, lock_timeout
from autoresearch_state import to_json

STATE_VIEW = "derived/state.json"
SUMMARY_VIEW = "derived/summary.md"


def ledger_state(ledger: Ledger) -> dict[str, Any]:
    from autoresearch_state import fold

    return fold(ledger.read(), ledger.campaign)


def rebuild_views(ledger: Ledger, state: dict[str, Any]) -> list[str]:
    """Rewrite every derived view of `state`; the views are never read back as authority."""
    derived = ledger.path.parent / "derived"
    derived.mkdir(mode=DIRECTORY_MODE, exist_ok=True)
    autoresearch_ledger.fault("before_views")  # looked up at call time so tests can replace it
    from autoresearch_report import summary_for

    atomic_write(ledger.path.parent / STATE_VIEW, (canonical_json(to_json(state)) + "\n").encode())
    atomic_write(ledger.path.parent / SUMMARY_VIEW, summary_for(ledger.path, ledger.campaign, state).encode())
    autoresearch_ledger.fault("after_views")
    return [STATE_VIEW, SUMMARY_VIEW]


CHECKED = ("pinned", "evaluating", "decided")


def _submission_problem(layout: Any, repo: Path, campaign: str, submission: dict[str, Any]) -> dict[str, Any] | None:
    from autoresearch_evaluate import missing_artifacts
    from autoresearch_git import object_exists

    if not object_exists(repo, submission["commit"]):
        return {"missing_commit": submission["commit"]}
    missing = missing_artifacts(layout, campaign, submission["artifacts"])
    return {"missing": missing} if missing else None


def check_submissions(ctx: Context, ledger: Ledger, state: dict[str, Any]) -> tuple[list[dict], list[str]]:
    """Mark submissions whose commit or artifacts are gone unreproducible; re-pin a lost sub ref.

    The git and file checks run outside the lock; the events are keyed, so a rerun appends nothing twice.
    """
    from autoresearch_evaluate import pin
    from autoresearch_git import ref_value
    from autoresearch_workspace import Layout

    assert ctx.workspace is not None
    layout = Layout(ctx.workspace)
    repo = Path(state["repo"]) if state["repo"] else None
    problems: list[dict[str, Any]] = []
    rebuilt: list[str] = []
    for name, submission in sorted(state["submissions"].items()):
        if repo is None or submission["status"] not in CHECKED:
            continue
        problem = _submission_problem(layout, repo, ledger.campaign, submission)
        if problem is not None:
            problems.append({"submission": name, **problem})
        elif submission["ref"] and ref_value(repo, submission["ref"]) is None:
            pin(repo, submission["ref"], submission["commit"])
            rebuilt.append(submission["ref"])
    if problems:
        with ledger.transaction("recover", timeout=lock_timeout(ctx.env)) as transaction:
            for item in problems:
                data = {key: value for key, value in item.items() if key != "submission"}
                key = f"unrepro:{item['submission']}"
                transaction.append("submission_unreproducible", data, key=key, submission=item["submission"])
    return problems, rebuilt


def rebuild_leader_ref(state: dict[str, Any]) -> list[str]:
    """Move `refs/autoresearch/<c>/leader` to the leader the ledger implies (a crash after the decision)."""
    from autoresearch_decide import leader_ref, sync_leader_ref

    if state["repo"] is None or not sync_leader_ref(Path(state["repo"]), state["campaign"], state):
        return []
    return [leader_ref(state["campaign"])]


# Roles of a local evaluation that `recover` closes as interrupted. A baseline left requested is
# re-run by `evaluate --baseline` instead, so an interrupted init does not pause the campaign.
INTERRUPTIBLE = ("candidate", "repeat", "confirmation", "final")


def _grace(ctx: Context, campaign: str, state: dict[str, Any]) -> float:
    from autoresearch_runner import resolved_contract

    return resolved_contract(ctx, campaign, state)["host"]["kill_grace_seconds"]


def recorded_group(directory: Path, record: dict[str, Any]) -> tuple[int | None, str | None]:
    """The attempt's group id and its leader's start time: from the ledger, else from the pid file
    written just before `attempt_started` (`<pid>` and `<start time>` on two lines)."""
    if record["pgid"]:
        return record["pgid"], record.get("leader_started")
    pid_file = directory / "pid"
    if not pid_file.is_file():
        return None, None
    pid, _, started = pid_file.read_text(encoding="utf-8").partition("\n")
    return int(pid), started.strip() or None


def stray_attempts(ctx: Context, ledger: Ledger, state: dict[str, Any]) -> list[str]:
    """Kill the group of every headless attempt not ended while it is still the one launched; returns
    them. Interactive ones are live."""
    from autoresearch_runner import kill_owned

    assert ctx.workspace is not None
    stray = []
    for name, record in sorted(state["attempts"].items()):
        if record["status"] == "ended" or record.get("mode") != "headless":
            continue
        pgid, started = recorded_group(ctx.workspace / "campaigns" / ledger.campaign / "attempts" / name, record)
        if pgid:
            kill_owned(pgid, started, _grace(ctx, ledger.campaign, state))
        stray.append(name)
    return stray


def _interrupted(state: dict[str, Any]) -> list[str]:
    return [
        name
        for name, record in sorted(state["evaluations"].items())
        if record["status"] == "requested" and record["backend"] == "local" and record["role"] in INTERRUPTIBLE
    ]


def reconcile(ctx: Context, ledger: Ledger, state: dict[str, Any]) -> tuple[list[dict[str, str]], list[str]]:
    """End stray attempts `lost` and close interrupted local evaluations, while no runner is live."""
    from autoresearch_runner import Ending, parse_attempt_usage, record_end, run_lock

    assert ctx.workspace is not None
    with run_lock(ctx.workspace, ledger.campaign) as held:
        if not held:
            return [], []
        stray = stray_attempts(ctx, ledger, state)
        with ledger.transaction("recover", timeout=lock_timeout(ctx.env)) as transaction:
            current = transaction.state
            for name in stray:
                directory = ctx.workspace / "campaigns" / ledger.campaign / "attempts" / name
                usage = parse_attempt_usage(current, current["attempts"][name], directory)
                record_end(transaction, name, Ending("lost"), usage, directory)
            evaluations = _close_dead(ctx, transaction, current)
    return [{"attempt": name, "outcome": "lost"} for name in stray], evaluations


def _close_dead(ctx: Context, transaction: Any, state: dict[str, Any]) -> list[str]:
    """Close each requested local evaluation whose marker is free (its process died); a held marker
    means a live `evaluate` is still running it. The marker is held while the close is appended."""
    import os

    from autoresearch_evaluate import try_marker

    assert ctx.workspace is not None
    closed = []
    for name in _interrupted(state):
        fd = try_marker(ctx.workspace, state["campaign"], name)
        if fd is None:
            continue
        try:
            _close_interrupted(transaction, name, state["evaluations"][name]["reservation"])
        finally:
            os.close(fd)
        closed.append(name)
    return closed


def _close_interrupted(transaction: Any, evaluation: str, reservation: dict[str, Any]) -> None:
    data = {"reason": "interrupted", "score": None, "fenced": False}
    transaction.append("evaluation_invalid", data, key=f"done:{evaluation}", evaluation=evaluation)
    usage = {
        "target_kind": "evaluation",
        "target": evaluation,
        "known": False,
        "charged": {"evaluator_seconds": reservation["evaluator_seconds"]},
        "reservation": reservation,
        "overshoot_tokens": 0,
        "pool": reservation["pool"],
    }
    transaction.append("usage_reconciled", usage, key=f"usage:{evaluation}")


def _reconcile_remote(ctx: Context, campaign: str) -> list[str]:
    """Look every outstanding command-backend evaluation up by id; the ones that moved."""
    from autoresearch_backend import poll_campaign

    advanced, _, _ = poll_campaign(ctx, campaign)
    return [item["evaluation"] for item in advanced]


def recover(ctx: Context, campaign: str) -> dict[str, Any]:
    if ctx.workspace is None:  # an operator command always resolves one; guard the contract anyway
        raise ConfigError("workspace_missing", "recover needs a workspace")
    ledger = campaign_ledger(ctx.workspace, campaign, now=ctx.now)
    with ledger.transaction("recover", timeout=lock_timeout(ctx.env)) as transaction:
        repair = transaction.repair
        state = transaction.state
    attempts, evaluations = reconcile(ctx, ledger, state)
    evaluations += _reconcile_remote(ctx, campaign)
    unreproducible, refs = check_submissions(ctx, ledger, state)
    state = ledger_state(ledger)
    refs += rebuild_leader_ref(state)
    return {
        "campaign": campaign,
        "repaired_tail_bytes": repair.repaired_bytes,
        "preserved_path": None if repair.preserved is None else str(repair.preserved),
        "reconciled_attempts": attempts,
        "reconciled_evaluations": evaluations,
        "refs_rebuilt": refs,
        "unreproducible": unreproducible,
        "views_rebuilt": rebuild_views(ledger, state),
    }

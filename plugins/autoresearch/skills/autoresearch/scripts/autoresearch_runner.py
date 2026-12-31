"""The attempt lifecycle (catalogue entry T08). T06 lands the interactive `attempt` command (D-T06-ATTEMPT).

`attempt --campaign C` reserves an attempt through budget admission, mints its token, creates the
branch's linked worktree detached at the assigned commit (never touching the operator's checkout)
and prints the `cd` and environment an interactive worker needs. `attempt --close ATT` ends it,
keeps the reservation as the charge (usage unknown) and cleans the worktree up: a clean tree is
removed, a dirty one is preserved and recorded.
"""

import shlex
from pathlib import Path
from typing import TYPE_CHECKING, Any

from autoresearch_errors import RefusedError, UsageError

if TYPE_CHECKING:
    import argparse
    from datetime import datetime

    from autoresearch_cli import Context
    from autoresearch_ledger import Ledger

TRUNK = "b01"
OPEN_STATUSES = ("active", "baselining")
REFUSALS = {"closed": "campaign_closed", "closing": "campaign_closed", "cancelling": "campaign_cancelled"}
LAUNCHER = Path(__file__).resolve().parent / "autoresearch"


def _refuse_status(state: dict[str, Any], branch: str) -> None:
    status = state["status"]
    if status not in OPEN_STATUSES:
        code = REFUSALS.get(status, "campaign_cancelled" if status == "cancelled" else "campaign_paused")
        raise RefusedError(code, f"campaign {state['campaign']} is {status}", {"status": status})
    if state["branches"].get(branch, {}).get("status") == "blocked":
        raise RefusedError("branch_blocked", f"branch {branch} waits for an answer", {"branch": branch})


def worker_env(ctx: "Context", campaign: str, token: str, identity: dict[str, str]) -> dict[str, str]:
    """The worker environment of section 4.9 (the operator's own variables are left to the shell)."""
    assert ctx.workspace is not None
    return {
        "AUTORESEARCH_WORKSPACE": str(ctx.workspace),
        "AUTORESEARCH_CAMPAIGN": campaign,
        "AUTORESEARCH_ATTEMPT": token,
        "AUTORESEARCH_BIN": str(LAUNCHER),
        "GIT_AUTHOR_NAME": identity["name"],
        "GIT_COMMITTER_NAME": identity["name"],
        "GIT_AUTHOR_EMAIL": identity["email"],
        "GIT_COMMITTER_EMAIL": identity["email"],
    }


def _reserve(ctx: "Context", ledger: "Ledger", branch: str, worktree: Path, digest: str) -> tuple[str, str, dict]:
    """Admit and reserve one interactive attempt under the lock; returns (attempt, parent, resolved)."""
    from autoresearch_budget import admit_attempt
    from autoresearch_contract import load_resolved
    from autoresearch_ledger import lock_timeout
    from autoresearch_workspace import Layout

    assert ctx.workspace is not None
    with ledger.transaction("operator", timeout=lock_timeout(ctx.env)) as transaction:
        state = transaction.state
        _refuse_status(state, branch)
        resolved = load_resolved(Layout(ctx.workspace), ledger.campaign, state)
        assert resolved is not None
        reservation = admit_attempt(state, resolved, ctx.now())
        attempt = f"att-{state['counters']['attempt'] + 1:04d}"
        job = f"job-{state['counters']['job'] + 1:04d}"
        leader = state["leader"]
        parent = leader["commit"] if leader else resolved["resolution"]["base_commit"]
        data = {
            "branch": branch,
            "dispatch_key": f"{ledger.campaign}:trunk:{branch}:{job}:1",
            "host": resolved["host"]["name"],
            "mode": "interactive",
            "packet": "fresh",
            "parent_commit": parent,
            "worktree": str(worktree),
            "token_sha256": digest,
            "session_id": None,
            "reservation": reservation.data(),
        }
        transaction.append("attempt_reserved", data, key=data["dispatch_key"], job=job, attempt=attempt)
    return attempt, parent, resolved


def open_attempt(ctx: "Context", campaign: str, branch: str | None) -> dict[str, Any]:
    """Reserve an interactive attempt, create its worktree and print how to enter it."""
    from autoresearch_authority import format_token, mint_token
    from autoresearch_git import worktree_add
    from autoresearch_ledger import campaign_ledger, lock_timeout
    from autoresearch_state import fold
    from autoresearch_workspace import Layout

    assert ctx.workspace is not None
    ledger = campaign_ledger(ctx.workspace, campaign, now=ctx.now)
    name = branch or TRUNK
    worktree = Layout(ctx.workspace).worker_worktree(campaign, name)
    nonce, digest = mint_token()
    attempt, parent, resolved = _reserve(ctx, ledger, name, worktree, digest)
    created = not worktree.exists()
    if created:
        worktree_add(Path(fold(ledger.read(), campaign)["repo"]), worktree, parent)
    with ledger.transaction("operator", timeout=lock_timeout(ctx.env)) as transaction:
        if created:
            data = {"path": str(worktree), "commit": parent, "purpose": "worker", "branch": name}
            transaction.append("worktree_created", data, key=f"wt:{worktree}:{attempt}")
        started = {"pid": None, "pgid": None, "argv_sha256": None, "prompt_path": None}
        transaction.append("attempt_started", started, key=f"start:{attempt}", attempt=attempt)
    token = format_token(attempt, nonce)
    env = worker_env(ctx, campaign, token, resolved["host"]["git_identity"])
    exports = " ".join(f"{key}={shlex.quote(value)}" for key, value in env.items())
    return {
        "attempt": attempt,
        "branch": name,
        "worktree": str(worktree),
        "parent_commit": parent,
        "token": token,
        "env": env,
        "shell": f"cd {shlex.quote(str(worktree))} && export {exports}",
    }


def _seconds(record: dict[str, Any], now: "datetime") -> float:
    from datetime import datetime

    started = record.get("started_at")
    if started is None:
        return 0.0
    return round(max(0.0, (now - datetime.fromisoformat(started)).total_seconds()), 3)


def cleanup_worktree(ctx: "Context", ledger: "Ledger", repo: Path, worktree: Path) -> str:
    """Remove a clean worker worktree; preserve and record a dirty one. Returns what was done."""
    from autoresearch_git import is_dirty, worktree_remove
    from autoresearch_ledger import lock_timeout

    if not worktree.exists():
        return "absent"
    removed = not is_dirty(worktree) and worktree_remove(repo, worktree, force=False)
    with ledger.transaction("operator", timeout=lock_timeout(ctx.env)) as transaction:
        if removed:
            transaction.append("worktree_removed", {"path": str(worktree)}, key=f"wt-rm:{worktree}")
        else:
            data = {"path": str(worktree), "reason": "dirty"}
            transaction.append("worktree_preserved", data, key=f"wt-keep:{worktree}")
    return "removed" if removed else "preserved"


def close_attempt(ctx: "Context", campaign: str, attempt: str) -> dict[str, Any]:
    """End an interactive attempt (`closed`), charge its reservation and clean its worktree up."""
    from autoresearch_budget import charge_for
    from autoresearch_ledger import campaign_ledger, lock_timeout

    assert ctx.workspace is not None
    ledger = campaign_ledger(ctx.workspace, campaign, now=ctx.now)
    with ledger.transaction("operator", timeout=lock_timeout(ctx.env)) as transaction:
        record = transaction.state["attempts"].get(attempt)
        if record is None:
            raise UsageError("usage", f"no attempt {attempt} in campaign {campaign}", {"attempt": attempt})
        repo = Path(transaction.state["repo"])
        if record["status"] != "ended":
            seconds = _seconds(record, ctx.now())
            ended = dict.fromkeys(("exit_code", "signal", "stdout_path", "stderr_path"))
            ended.update(outcome="closed", seconds=seconds)
            transaction.append("attempt_ended", ended, key=f"end:{attempt}", attempt=attempt)
            charged = {**charge_for(record["reservation"], None), "worker_seconds": seconds}
            usage = {
                "target_kind": "attempt",
                "target": attempt,
                "known": False,
                "charged": charged,
                "reservation": record["reservation"],
                "overshoot_tokens": 0,
                "pool": "search",
            }
            transaction.append("usage_reconciled", usage, key=f"usage:{attempt}")
        outcome = transaction.state["attempts"][attempt]["outcome"]
    action = cleanup_worktree(ctx, ledger, repo, Path(record["worktree"]))
    return {"attempt": attempt, "outcome": outcome, "worktree": {"path": record["worktree"], "action": action}}


def attempt_command(arguments: "argparse.Namespace", ctx: "Context") -> dict[str, Any]:
    if arguments.close is not None:
        return close_attempt(ctx, arguments.campaign, arguments.close)
    return open_attempt(ctx, arguments.campaign, arguments.branch)

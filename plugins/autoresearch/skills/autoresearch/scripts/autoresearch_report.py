"""Status and reports (catalogue entry T08). T05 lands the `status` views over the frozen contract.

The operator view lists campaigns, or shows one campaign's state, budget and frozen contract; the
worker view (inside an attempt) shows only what the attempt needs.
"""

from typing import TYPE_CHECKING, Any

from autoresearch_authority import ATTEMPT_VARIABLE, CAMPAIGN_VARIABLE, require_worker
from autoresearch_budget import remaining
from autoresearch_contract import load_resolved
from autoresearch_ledger import campaign_ledger
from autoresearch_state import fold, to_json
from autoresearch_workspace import Layout

if TYPE_CHECKING:
    import argparse
    from pathlib import Path

    from autoresearch_cli import Context

PENDING = ("requested", "submitted", "queued", "running", "unknown", "cancel_requested")


def _state(workspace: "Path", campaign: str) -> dict[str, Any]:
    return fold(campaign_ledger(workspace, campaign).read(), campaign)


def campaign_list(layout: Layout) -> list[dict[str, Any]]:
    """Every campaign directory with a ledger, with its folded status."""
    root = layout.campaigns()
    names = sorted(path.name for path in root.iterdir() if (path / "events.jsonl").is_file()) if root.is_dir() else []
    return [{"campaign": name, "status": _state(layout.ws, name)["status"]} for name in names]


def _contract_view(resolved: dict[str, Any] | None, state: dict[str, Any]) -> dict[str, Any] | None:
    if resolved is None:
        return None
    resolution = resolved["resolution"]
    return {
        "task_id": resolved["task_id"],
        "objective": resolved["objective"],
        "resolved_sha256": state["resolved_sha256"],
        "base_commit": resolution["base_commit"],
        "profile": resolution["profile"]["name"],
        "mode": resolved["evaluation"]["mode"],
        "metric": resolved["evaluation"]["metric"],
        "direction": resolved["evaluation"]["direction"],
        "mutable_paths": resolved["mutable_paths"],
        "policy": resolved["search"]["policy"],
        "host": resolution["host"],
        "overlay_revision": resolution["overlay"]["revision"],
        "budget": resolved["budget"],
    }


def operator_status(ctx: "Context", campaign: str) -> dict[str, Any]:
    assert ctx.workspace is not None
    state = _state(ctx.workspace, campaign)
    resolved = load_resolved(Layout(ctx.workspace), campaign, state)
    budget = to_json(state["budget"])
    return {
        "campaign": campaign,
        "status": state["status"],
        "segment": state["segment"],
        "leader": state["leader"],
        "baseline": state["baseline"],
        "budget": {
            "remaining": None if resolved is None else remaining(state, resolved, ctx.now()),
            "reserved": budget["reserved"],
            "charged": budget["charged"],
        },
        "branches": to_json(state["branches"]),
        "attempts_live": sorted(name for name, at in state["attempts"].items() if at["status"] != "ended"),
        "evaluations_pending": sorted(name for name, ev in state["evaluations"].items() if ev["status"] in PENDING),
        "rounds": to_json(state["rounds"]),
        "contract": _contract_view(resolved, state),
    }


def worker_status(ctx: "Context") -> dict[str, Any]:
    from autoresearch_budget import deadline_remaining

    assert ctx.workspace is not None
    campaign = ctx.env.get(CAMPAIGN_VARIABLE, "")
    state = _state(ctx.workspace, campaign)
    attempt = require_worker(ctx.env, state)
    resolved = load_resolved(Layout(ctx.workspace), campaign, state)
    branch = state["branches"].get(attempt["branch"], {})
    return {
        "attempt": ctx.env[ATTEMPT_VARIABLE].split(".", 1)[0],
        "branch": attempt["branch"],
        "parent_commit": attempt["parent_commit"],
        "leader": state["leader"],
        "budget": {
            "attempt_tokens": attempt["reservation"]["tokens"],
            "deadline_seconds": None if resolved is None else deadline_remaining(state, resolved, ctx.now()),
        },
        "submissions": list(attempt["submissions"]),
        "question": branch.get("question"),
    }


def status_command(arguments: "argparse.Namespace", ctx: "Context") -> dict[str, Any]:
    """`status`: the worker view inside an attempt, else one campaign or the campaign list."""
    if ctx.env.get(ATTEMPT_VARIABLE):
        return worker_status(ctx)
    if arguments.campaign is None:
        assert ctx.workspace is not None
        return {"campaigns": campaign_list(Layout(ctx.workspace))}
    return operator_status(ctx, arguments.campaign)

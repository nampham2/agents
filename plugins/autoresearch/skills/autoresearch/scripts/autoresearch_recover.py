"""The `recover` command (section 6.3): repair a torn tail, stop on mid-file corruption with the
bytes preserved, reconcile live work and rebuild the derived views from the ledger.

T04 owns the tail repair, the corruption stop and the state view; T06 adds the submission check
(a missing artifact or commit makes a submission unreproducible, a missing pin ref is re-created);
T08 and T09 add the reconciliation of attempts and evaluations.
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


def ledger_state(ledger: Ledger) -> dict[str, Any]:
    from autoresearch_state import fold

    return fold(ledger.read(), ledger.campaign)


def rebuild_views(ledger: Ledger, state: dict[str, Any]) -> list[str]:
    """Rewrite every derived view of `state`; the views are never read back as authority."""
    derived = ledger.path.parent / "derived"
    derived.mkdir(mode=DIRECTORY_MODE, exist_ok=True)
    autoresearch_ledger.fault("before_views")  # looked up at call time so tests can replace it
    atomic_write(ledger.path.parent / STATE_VIEW, (canonical_json(to_json(state)) + "\n").encode())
    autoresearch_ledger.fault("after_views")
    return [STATE_VIEW]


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


def recover(ctx: Context, campaign: str) -> dict[str, Any]:
    if ctx.workspace is None:  # an operator command always resolves one; guard the contract anyway
        raise ConfigError("workspace_missing", "recover needs a workspace")
    ledger = campaign_ledger(ctx.workspace, campaign, now=ctx.now)
    with ledger.transaction("recover", timeout=lock_timeout(ctx.env)) as transaction:
        repair = transaction.repair
        state = transaction.state
    unreproducible, refs = check_submissions(ctx, ledger, state)
    state = state if not unreproducible else ledger_state(ledger)
    refs += rebuild_leader_ref(state)
    return {
        "campaign": campaign,
        "repaired_tail_bytes": repair.repaired_bytes,
        "preserved_path": None if repair.preserved is None else str(repair.preserved),
        "reconciled_attempts": [],
        "reconciled_evaluations": [],
        "refs_rebuilt": refs,
        "unreproducible": unreproducible,
        "views_rebuilt": rebuild_views(ledger, state),
    }

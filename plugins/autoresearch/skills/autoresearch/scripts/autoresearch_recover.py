"""The `recover` command (section 6.3): repair a torn tail, stop on mid-file corruption with the
bytes preserved, reconcile live work and rebuild the derived views from the ledger.

T04 owns the tail repair, the corruption stop and the state view; T06, T08 and T09 add the
reconciliation of attempts, evaluations, refs and artifacts.
"""

from typing import Any

import autoresearch_ledger
from autoresearch_cli import Context
from autoresearch_errors import ConfigError
from autoresearch_files import DIRECTORY_MODE, atomic_write, canonical_json
from autoresearch_ledger import Ledger, campaign_ledger, lock_timeout
from autoresearch_state import to_json

STATE_VIEW = "derived/state.json"


def rebuild_views(ledger: Ledger, state: dict[str, Any]) -> list[str]:
    """Rewrite every derived view of `state`; the views are never read back as authority."""
    derived = ledger.path.parent / "derived"
    derived.mkdir(mode=DIRECTORY_MODE, exist_ok=True)
    autoresearch_ledger.fault("before_views")  # looked up at call time so tests can replace it
    atomic_write(ledger.path.parent / STATE_VIEW, (canonical_json(to_json(state)) + "\n").encode())
    autoresearch_ledger.fault("after_views")
    return [STATE_VIEW]


def recover(ctx: Context, campaign: str) -> dict[str, Any]:
    if ctx.workspace is None:  # an operator command always resolves one; guard the contract anyway
        raise ConfigError("workspace_missing", "recover needs a workspace")
    ledger = campaign_ledger(ctx.workspace, campaign, now=ctx.now)
    with ledger.transaction("recover", timeout=lock_timeout(ctx.env)) as transaction:
        repair = transaction.repair
        state = transaction.state
    return {
        "campaign": campaign,
        "repaired_tail_bytes": repair.repaired_bytes,
        "preserved_path": None if repair.preserved is None else str(repair.preserved),
        "reconciled_attempts": [],
        "reconciled_evaluations": [],
        "refs_rebuilt": [],
        "unreproducible": [],
        "views_rebuilt": rebuild_views(ledger, state),
    }

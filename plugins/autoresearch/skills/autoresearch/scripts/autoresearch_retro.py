"""The `retro` command (section 6.12): one retrospective pass of a retro profile.

A pass checks an active canary first (expand, roll back or let it expire), then looks at the closed,
non-retro campaigns of the profile's scope since its durable cursor. With none it stops before any
worker starts. Otherwise it opens one batch keyed by that input range and the incumbent revision,
asks the analysis worker for an overlay through an ordinary proposal campaign (D-RETRO-PROPOSAL),
runs the incumbent and the candidate on the profile's task set under identical budgets, decides
against the frozen tolerances and, for a winner, activates a bounded canary. Every step carries an
idempotency key in the retro ledger, so a restarted pass continues the open batch at its first
missing step and never launches a recorded campaign twice.
"""

import json
import re
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

from autoresearch_errors import RefusedError
from autoresearch_files import DIRECTORY_MODE, canonical_json, iso, sha256_bytes, write_once
from autoresearch_overlays import (
    REV0,
    check_pointer,
    first_event,
    in_scope,
    load_revision,
    parse_time,
    pointer,
    pointer_view,
    protected_areas,
    read_retro,
    revision_id,
    scope_key,
    store_revision,
    validate_overlay,
)
from autoresearch_profiles import load_retro_profile
from autoresearch_retro_decide import RetroVerdict, canary_verdict, decide_batch, quality
from autoresearch_workspace import Layout

if TYPE_CHECKING:
    from collections.abc import Callable

    from autoresearch_cli import Context
    from autoresearch_ledger import Ledger

OUTCOMES = {"adopt_canary": "adopted", "reject": "rejected", "inconclusive": "inconclusive"}
ARMS = ("incumbent", "candidate")
SETS = ("discovery", "confirmation")
PROPOSAL_PROFILE = "retro-overlay-v1"
PROPOSAL_PATHS = ["overlay.json", "notes/"]
RATIONALE = "notes/rationale.json"
OBJECTIVE = """\
Improve the autoresearch framework overlay for this scope. outcomes.json lists the campaigns closed
since the last retrospective with their verified gains, failures, cost and elapsed time. Edit
overlay.json only (schema_version 1; optional keys {editable}), commit and submit once with a
hypothesis. Write the mechanism, cited successes and failures and a falsifier to
notes/rationale.json as {{"mechanism", "cites": {{"successes", "failures"}}, "falsifier"}}. A change
to anything else (evaluator, data, thresholds, spending limits, permissions, adoption, runner code)
goes to a note under notes/ as a proposal; it is never applied automatically."""
VALIDATE = """\
import json, os, pathlib
try:
    overlay = json.loads(pathlib.Path("overlay.json").read_text())
    valid = int(isinstance(overlay, dict) and overlay.get("schema_version") == 1)
except ValueError:
    valid = 0
result = {"schema_version": 1, "metrics": {"valid": valid}}
pathlib.Path(os.environ["AUTORESEARCH_RESULT_FILE"]).write_text(json.dumps(result))
"""


@dataclass(frozen=True)
class Batch:
    """What the analysis worker is given: the batch, its compact outcomes and the incumbent."""

    name: str
    profile: dict[str, Any]
    batch: str
    campaigns: list[dict[str, Any]]
    incumbent: str
    overlay: dict[str, Any]


class ArmSpec(NamedTuple):
    profile: str
    batch: str
    arm: str
    set: str
    index: int
    contract: str
    seed: int
    revision: str
    campaign: str


class Session(NamedTuple):
    ctx: "Context"
    layout: Layout
    name: str
    profile: dict[str, Any]
    key: str

    @property
    def now(self) -> datetime:
        return self.ctx.now()

    def ledger(self) -> "Ledger":
        from autoresearch_ledger import Ledger

        path = self.layout.retro_ledger(self.name)
        path.parent.mkdir(mode=DIRECTORY_MODE, parents=True, exist_ok=True)
        return Ledger(path, f"retro:{self.name}", now=self.ctx.now)

    def state(self) -> dict[str, Any]:
        return read_retro(self.layout, self.name)

    def append(self, type: str, data: dict[str, Any], key: str | None = None) -> None:
        from autoresearch_ledger import lock_timeout

        with self.ledger().transaction("retro", timeout=lock_timeout(self.ctx.env)) as transaction:
            transaction.append(type, data, key=key)


class Finish(NamedTuple):
    outcome: str
    reason: str


def load_profile(ws: Path, name: str) -> dict[str, Any]:
    return load_retro_profile(Layout(ws), name)


# Campaigns: facts read from their ledgers, and the compact outcome a retro compares (D-RETRO-METRICS).


class Facts(NamedTuple):
    campaign: str
    initialized: dict[str, Any]
    profile_name: str | None
    state: dict[str, Any]
    events: list[dict[str, Any]]


def _facts(layout: Layout, campaign: str) -> Facts:
    from autoresearch_ledger import campaign_ledger
    from autoresearch_state import fold

    events = campaign_ledger(layout.ws, campaign).read()
    frozen = next((event["data"] for event in events if event["type"] == "contract_frozen"), {})
    return Facts(campaign, events[0]["data"], frozen.get("profile_name"), fold(events, campaign), events)


def campaigns(layout: Layout) -> list[Facts]:
    """Every campaign with an initialized ledger."""
    root = layout.campaigns()
    names = sorted(path.name for path in root.iterdir()) if root.is_dir() else []
    return [_facts(layout, name) for name in names if first_event(layout.ledger(name)) is not None]


def _elapsed(state: dict[str, Any]) -> float:
    """Seconds from init to close (retro reads closed campaigns only)."""
    return (parse_time(state["closed_at"]) - parse_time(state["started_at"])).total_seconds()


def _gain(facts: Facts, layout: Layout) -> float:
    from autoresearch_contract import load_resolved
    from autoresearch_decide import signed_gain

    closed = [event["data"] for event in facts.events if event["type"] == "campaign_closed"]
    leader = (closed[-1]["leader"] if closed else None) or {}
    baseline = (facts.state["baseline"] or {}).get("score")
    if leader.get("submission") is None or baseline is None or leader.get("score") is None:
        return 0
    resolved = load_resolved(layout, facts.campaign, facts.state)
    assert resolved is not None  # a baselined campaign was frozen
    return signed_gain(baseline, leader["score"], resolved["evaluation"]["direction"])


def campaign_outcome(layout: Layout, facts: Facts) -> dict[str, Any]:
    """Gain in native units, cost (tokens plus evaluator seconds), elapsed seconds and failures."""
    from autoresearch_budget import FAILURES
    from autoresearch_report import _retries

    state = facts.state
    charged = state["budget"]["charged"]
    gain = _gain(facts, layout)
    attempts = state["attempts"].values()
    return {
        "campaign": facts.campaign,
        "task_id": facts.initialized["task_id"],
        "overlay_revision": facts.initialized["overlay_revision"],
        "gain": gain,
        "baseline_score": (state["baseline"] or {}).get("score"),
        "cost": charged["tokens"] + charged["evaluator_seconds"],
        "seconds": _elapsed(state),
        "succeeded": gain > 0,
        "attempts": len(attempts),
        "failures": sum(1 for record in attempts if record["outcome"] in FAILURES),
        "retries": _retries(state),
        "closed_reason": state["closed_reason"],
    }


def _comparable(session: Session, facts: Facts) -> bool:
    data = facts.initialized
    return (
        facts.state["status"] == "closed"
        and data["retro"] is False
        and in_scope(data["task_id"], facts.profile_name, data["repo"], session.profile["scope"])
    )


def _position(facts: Facts) -> dict[str, str]:
    return {"closed_at": facts.state["closed_at"], "campaign": facts.campaign}


def new_closed(session: Session, cursor: dict[str, str] | None) -> list[Facts]:
    """Closed, non-retro campaigns in scope after the cursor, in (closed_at, id) order."""
    after = (cursor["closed_at"], cursor["campaign"]) if cursor else ("", "")
    found = [facts for facts in campaigns(session.layout) if _comparable(session, facts)]
    found = [facts for facts in found if (facts.state["closed_at"], facts.campaign) > after]
    return sorted(found, key=lambda facts: (facts.state["closed_at"], facts.campaign))


# The pass.


def retro(ctx: "Context", profile: str, *, dry_run: bool = False) -> dict[str, Any]:
    """`retro --profile NAME`: one pass; `--dry-run` says what it would do and writes nothing."""
    assert ctx.workspace is not None
    layout = Layout(ctx.workspace)
    document = load_retro_profile(layout, profile)
    session = Session(ctx, layout, profile, document, scope_key(document["scope"]))
    if dry_run:
        return _dry_run(session)
    retro_state = session.state()
    incumbent = pointer(retro_state, session.key)["incumbent"]
    started = {"pass": retro_state["passes"] + 1, "cursor": retro_state["cursor"], "incumbent_revision": incumbent}
    session.append("retro_pass_started", started)
    return _handle_canary(session) or _batch_pass(session)


def _result(session: Session, outcome: str, reason: str, **fields: Any) -> dict[str, Any]:
    return {"profile": session.name, "outcome": outcome, "batch": None, "revision": None, "reason": reason, **fields}


class Plan(NamedTuple):
    kind: str  # skip, resume, duplicate, open
    reason: str | None = None
    batch: str | None = None
    closed: tuple[Facts, ...] = ()


def _open_batch(retro_state: dict[str, Any]) -> str | None:
    return next((name for name, record in retro_state["batches"].items() if record["completed"] is None), None)


def _cadence_due(session: Session, retro_state: dict[str, Any]) -> bool:
    last = retro_state["last_batch_at"]
    hours = session.profile["cadence"]["min_interval_hours"]
    return last is None or session.now >= parse_time(last) + timedelta(hours=hours)


def batch_id(name: str, first: Facts, last: Facts, incumbent: str) -> str:
    """`batch-<16 hex of sha256(profile, cursor_from, cursor_to, incumbent)>` (section 4.1)."""
    material = canonical_json([name, _position(first), _position(last), incumbent]).encode()
    return "batch-" + sha256_bytes(material)[:16]


def _task_trials(contract: str) -> float:
    from autoresearch_contract import load_contract

    trials = load_contract(Path(contract)).get("budget", {}).get("max_trials")
    return float("inf") if trials is None else trials


def trials_needed(profile: dict[str, Any]) -> float:
    """Arm trials one batch needs: both arms of every discovery and confirmation task."""
    return len(ARMS) * sum(_task_trials(task["contract"]) for part in SETS for task in profile["task_set"][part])


def _plan(session: Session, retro_state: dict[str, Any]) -> Plan:
    opened = _open_batch(retro_state)
    if opened is not None:
        return Plan("resume", batch=opened)
    current = pointer(retro_state, session.key)
    if current["canary"] is not None:
        return Plan("skip", "canary_active")
    if not _cadence_due(session, retro_state):
        return Plan("skip", "cadence")
    closed = new_closed(session, retro_state["cursor"])
    if not closed or len(closed) < session.profile["cadence"]["min_new_campaigns"]:
        return Plan("skip", "no_new_campaigns")
    batch = batch_id(session.name, closed[0], closed[-1], current["incumbent"])
    if retro_state["batches"].get(batch, {}).get("completed") is not None:
        return Plan("duplicate", "duplicate_batch", batch, tuple(closed))
    if trials_needed(session.profile) > session.profile["allowance"]["experiment_trials"]:
        return Plan("skip", "allowance_exhausted")
    return Plan("open", batch=batch, closed=tuple(closed))


def _dry_run(session: Session) -> dict[str, Any]:
    plan = _plan(session, session.state())
    if plan.kind == "skip":
        return _result(session, "skipped", plan.reason or "")
    names = [facts.campaign for facts in plan.closed]
    return _result(session, "skipped", "dry_run", batch=plan.batch, campaigns=names)


def _batch_pass(session: Session) -> dict[str, Any]:
    retro_state = session.state()
    plan = _plan(session, retro_state)
    if plan.kind == "skip":
        session.append("retro_skipped", {"reason": plan.reason})
        return _result(session, "skipped", plan.reason or "")
    assert plan.batch is not None
    if plan.kind == "duplicate":
        _advance(session, plan.batch, _position(plan.closed[-1]))
        session.append("retro_skipped", {"reason": plan.reason})
        return _result(session, "skipped", plan.reason or "", batch=plan.batch)
    if plan.kind == "open":
        incumbent = pointer(retro_state, session.key)["incumbent"]
        opened = {
            "batch": plan.batch,
            "cursor_from": retro_state["cursor"],
            "cursor_to": _position(plan.closed[-1]),
            "campaigns": [facts.campaign for facts in plan.closed],
            "incumbent_revision": incumbent,
        }
        session.append("retro_batch_opened", opened, key=f"batch:{plan.batch}")
    return _drive(session, plan.batch)


def _advance(session: Session, batch: str, to: dict[str, str]) -> None:
    session.append("retro_cursor_advanced", {"to": to, "batch": batch}, key=f"cursor:{batch}")


def _complete(session: Session, batch: str, finish: Finish, **fields: Any) -> dict[str, Any]:
    """Persist the batch's outcome, then advance the cursor past its input (in that order)."""
    opened = session.state()["batches"][batch]["opened"]
    session.append("retro_batch_completed", {"batch": batch, "outcome": finish.outcome}, key=f"batch-done:{batch}")
    _advance(session, batch, opened["cursor_to"])
    return _result(session, finish.outcome, finish.reason, batch=batch, **fields)


def _drive(session: Session, batch: str) -> dict[str, Any]:
    """Take an open batch from its first missing step to completion."""
    record = session.state()["batches"][batch]
    decision = record["decision"]
    if decision is None:
        proposal = record["proposal"] or _propose(session, record["opened"])
        if isinstance(proposal, Finish):
            return _complete(session, batch, proposal)
        decision = _decide(session, batch, proposal)
    proposal = session.state()["batches"][batch]["proposal"]
    report = _report(session, proposal, decision)
    if decision["kind"] == "adopt_canary" and not _activate(session, batch, proposal["revision"]):
        return _complete(session, batch, Finish("no_change", "pointer_moved"), report=report)
    finish = Finish(OUTCOMES[decision["kind"]], decision["reason"])
    revision = proposal["revision"] if decision["kind"] == "adopt_canary" else None
    return _complete(session, batch, finish, revision=revision, report=report)


# The analysis worker's proposal.


def caps_of(profile: dict[str, Any]) -> dict[str, Any]:
    """What an overlay may narrow to: the smallest search caps and the tools every task approves."""
    from autoresearch_contract import SEARCH_DEFAULT_KEYS, load_contract

    contracts = [load_contract(Path(task["contract"])) for part in SETS for task in profile["task_set"][part]]
    search = {key: min(contract["search"][key] for contract in contracts) for key in SEARCH_DEFAULT_KEYS}
    tools: dict[str, set[str]] = {}
    for contract in contracts:
        host = contract["host"]
        tools[host["name"]] = tools.get(host["name"], set(host["tools"])) & set(host["tools"])
    return {"search_defaults": search, "tools": {name: sorted(names) for name, names in tools.items()}}


def _usage(session: Session, result: dict[str, Any]) -> None:
    usage = {
        "target_kind": "retro_review",
        "target": result["campaign"],
        "known": True,
        "charged": result["charged"],
        "reservation": {},
        "overshoot_tokens": 0,
        "pool": "search",
    }
    session.append("usage_reconciled", usage, key=f"usage:{result['campaign']}")


def _record_proposal_only(session: Session, batch: str, result: dict[str, Any], areas: list[str]) -> None:
    data = {
        "batch": batch,
        "areas": areas,
        "notes": sorted(result.get("notes") or {}),
        "document": result["overlay"],
        "submission": result["submission"],
        "proposal_campaign": result["campaign"],
    }
    session.append("retro_proposal_recorded", data, key=f"proposal-only:{batch}")


def _ask(session: Session, opened: dict[str, Any]) -> dict[str, Any] | None:
    layout = session.layout
    rows = [campaign_outcome(layout, _facts(layout, name)) for name in opened["campaigns"]]
    incumbent = opened["incumbent_revision"]
    batch = Batch(session.name, session.profile, opened["batch"], rows, incumbent, load_revision(layout, incumbent))
    result = PROPOSE(session.ctx, batch)
    if result is not None and "charged" in result:
        _usage(session, result)
    return result


def _screen(session: Session, batch: str, result: dict[str, Any] | None, incumbent: str) -> Finish | None:
    """Why a worker's result cannot be tested (none, protected scope, invalid, unchanged), or None."""
    if result is None or result.get("submission") is None:
        return Finish("no_change", "no_submission")
    overlay = result["overlay"]
    areas = protected_areas(overlay, session.profile["editable"]) if isinstance(overlay, dict) else []
    if areas or result.get("notes"):
        _record_proposal_only(session, batch, result, areas)
    if areas:
        return Finish("no_change", "proposal_only")
    if validate_overlay(overlay, caps_of(session.profile)):
        return Finish("no_change", "overlay_invalid")
    if revision_id(overlay) == incumbent:
        return Finish("no_change", "unchanged")
    return None


def _propose(session: Session, opened: dict[str, Any]) -> dict[str, Any] | Finish:
    batch, incumbent = opened["batch"], opened["incumbent_revision"]
    result = _ask(session, opened)
    refused = _screen(session, batch, result, incumbent)
    if refused is not None:
        return refused
    assert result is not None
    revision = store_revision(session.layout, result["overlay"], incumbent, batch)
    rationale = result.get("rationale") or {}
    data = {
        "batch": batch,
        "revision": revision,
        "parent_revision": incumbent,
        "hypothesis": result.get("hypothesis"),
        "mechanism": rationale.get("mechanism"),
        "cites": rationale.get("cites") or {"successes": [], "failures": []},
        "falsifier": rationale.get("falsifier"),
        "scope": session.profile["scope"],
        "proposal_campaign": result["campaign"],
        "submission": result["submission"],
    }
    session.append("retro_candidate_proposed", data, key=f"proposal:{batch}")
    return data


# The arms: incumbent and candidate on every task, identical budgets, charged to the allowance.


def arm_specs(session: Session, batch: str, revisions: dict[str, str]) -> list[ArmSpec]:
    specs = []
    for part in SETS:
        for index, task in enumerate(session.profile["task_set"][part]):
            for arm in ARMS:
                campaign = f"{batch}-{arm[0]}{part[0]}{index}"
                specs.append(
                    ArmSpec(
                        session.name, batch, arm, part, index, task["contract"], task["seed"], revisions[arm], campaign
                    )
                )
    return specs


def _launch(session: Session, spec: ArmSpec) -> dict[str, Any]:
    data = {
        "batch": spec.batch,
        "revision": spec.revision,
        "arm": spec.arm,
        "set": spec.set,
        "task": spec.contract,
        "seed": spec.seed,
        "campaign": spec.campaign,
    }
    session.append("retro_arm_launched", data, key=f"arm:{spec.batch}:{spec.arm}:{spec.set}:{spec.index}:{spec.seed}")
    return ARM(session.ctx, spec)


def run_arms(session: Session, batch: str, proposal: dict[str, Any]) -> tuple[dict[tuple, dict], str | None]:
    """Each arm's outcome by `(set, index, arm)`; stops with `allowance_exhausted` before an arm the
    remaining trials cannot cover (attempts, retries included, are debited)."""
    revisions = {"incumbent": proposal["parent_revision"], "candidate": proposal["revision"]}
    allowance = session.profile["allowance"]["experiment_trials"]
    spent, outcomes = 0, {}
    for spec in arm_specs(session, batch, revisions):
        if spent + _task_trials(spec.contract) > allowance:
            return outcomes, "allowance_exhausted"
        outcome = _launch(session, spec)
        spent += outcome["attempts"]
        outcomes[(spec.set, spec.index, spec.arm)] = outcome
    return outcomes, None


def _rows(session: Session, outcomes: dict[tuple, dict], part: str) -> list[dict[str, Any]]:
    return [
        {
            "task": task["contract"],
            "seed": task["seed"],
            "incumbent_succeeds": task["incumbent_succeeds"],
            "incumbent": outcomes[(part, index, "incumbent")],
            "candidate": outcomes[(part, index, "candidate")],
        }
        for index, task in enumerate(session.profile["task_set"][part])
    ]


def _decide(session: Session, batch: str, proposal: dict[str, Any]) -> dict[str, Any]:
    outcomes, stopped = run_arms(session, batch, proposal)
    if stopped is not None:
        verdict, rows = RetroVerdict("inconclusive", stopped, {"arms": len(outcomes)}), []
    else:
        rows = _rows(session, outcomes, "confirmation")
        verdict = decide_batch(rows, session.profile)
        verdict.stats["discovery"] = _rows(session, outcomes, "discovery")
    data = {
        "batch": batch,
        "kind": verdict.kind,
        "primary_outcome": session.profile["primary_outcome"],
        "rows": rows,
        "stats": verdict.stats,
        "reason": verdict.reason,
    }
    session.append("retro_decision", data, key=f"retro-decide:{batch}")
    return data


def _activate(session: Session, batch: str, revision: str) -> bool:
    """Move the pointer to a canary of `revision`; once per batch, False when the pointer moved."""
    from autoresearch_ledger import lock_timeout

    opened = session.state()["batches"][batch]["opened"]
    canary = session.profile["canary"]
    data = {
        "scope_key": session.key,
        "revision": revision,
        "expected_previous": {"incumbent": opened["incumbent_revision"], "canary": None},
        "mode": "canary",
        "canary": {"size": canary["size"], "expires_at": iso(session.now + timedelta(days=canary["expiry_days"]))},
    }
    key = f"activate:{batch}"
    with session.ledger().transaction("retro", timeout=lock_timeout(session.ctx.env)) as transaction:
        if key in transaction.state["keys"]:
            return True
        try:
            check_pointer(transaction.state, session.key, data["expected_previous"])
        except RefusedError:
            transaction.append("retro_skipped", {"reason": "pointer_moved"})
            return False
        transaction.append("overlay_activated", data, key=key)
    return True


def _report(session: Session, proposal: dict[str, Any], decision: dict[str, Any]) -> dict[str, Any]:
    """What changed, why, the measured effect and the revision a rollback restores."""
    parent = load_revision(session.layout, proposal["parent_revision"])
    overlay = load_revision(session.layout, proposal["revision"])
    changed = sorted(key for key in set(parent) | set(overlay) if parent.get(key) != overlay.get(key))
    stats = decision["stats"]
    return {
        "revision": proposal["revision"],
        "changed": changed,
        "hypothesis": proposal["hypothesis"],
        "cites": proposal["cites"],
        "effect": {name: stats.get(name) for name in ("median_quality", "median_cost", "median_time")},
        "decision": decision["kind"],
        "rollback_revision": proposal["parent_revision"],
    }


# The canary: observed on future campaigns of the scope, then expanded, rolled back or expired.


def _observed_row(facts: Facts, layout: Layout) -> dict[str, Any]:
    outcome = campaign_outcome(layout, facts)
    return {
        "quality": quality(outcome),
        "cost": outcome["cost"],
        "seconds": outcome["seconds"],
        "succeeded": outcome["succeeded"],
    }


def _observe(session: Session, batch: str) -> list[dict[str, Any]]:
    """Append `canary_observed` for every newly closed campaign of the canary; all observations."""
    retro_state = session.state()
    for facts in campaigns(session.layout):
        data = facts.initialized
        fresh = facts.campaign not in retro_state["observed"] and data.get("retro_batch") == batch
        if fresh and _comparable(session, facts):
            row = {
                "scope_key": session.key,
                "revision": data["overlay_revision"],
                "campaign": facts.campaign,
                "arm": data["overlay_arm"],
                "outcome": _observed_row(facts, session.layout),
            }
            session.append("canary_observed", row, key=f"observe:{facts.campaign}")
    return list(session.state()["observed"].values())


def _handle_canary(session: Session) -> dict[str, Any] | None:
    current = pointer(session.state(), session.key)
    if current["canary"] is None:
        return None
    activation = current["activation"]
    rows = [
        row
        for row in _observe(session, activation["batch"])
        if row["revision"] in (current["canary"], current["incumbent"])
    ]
    canary = [row["outcome"] for row in rows if row["arm"] == "canary"]
    incumbent = [row["outcome"] for row in rows if row["arm"] == "incumbent"]
    expired = session.now > parse_time(activation["expires_at"])
    verdict = canary_verdict(canary, incumbent, session.profile, expired=expired)
    if verdict == "wait":
        return None
    view = pointer_view(session.state(), session.key)
    batch = activation["batch"]
    if verdict == "expand":
        data = {"scope_key": session.key, "revision": current["canary"], "expected_previous": view}
        session.append("overlay_expanded", data, key=f"expand:{batch}")
        return _result(session, "canary_expanded", "expanded", batch=batch, revision=current["canary"])
    reason = "regression" if verdict == "rollback" else "expired"
    data = {
        "scope_key": session.key,
        "revision": current["canary"],
        "restored": current["incumbent"],
        "expected_previous": view,
        "reason": reason,
    }
    session.append("overlay_rolled_back", data, key=f"rollback:{batch}")
    return _result(session, "rolled_back", reason, batch=batch, revision=current["canary"])


# The real launchers: ordinary campaigns through init and run, found again by their ids on a restart.


def _git_env() -> dict[str, str]:
    return {
        "GIT_AUTHOR_NAME": "autoresearch-retro",
        "GIT_AUTHOR_EMAIL": "autoresearch@localhost",
        "GIT_COMMITTER_NAME": "autoresearch-retro",
        "GIT_COMMITTER_EMAIL": "autoresearch@localhost",
    }


def _proposal_profile() -> str:
    return canonical_json(
        {
            "schema_version": 1,
            "name": PROPOSAL_PROFILE,
            "mode": "deterministic",
            "entry": {"command": [sys.executable, ".autoresearch/validate.py"], "timeout_seconds": 60},
            "metric": {"name": "valid", "json_path": "metrics.valid", "direction": "higher"},
            "harness_paths": [".autoresearch/"],
        }
    )


def scratch_commit(repo: Path, batch: Batch) -> str:
    """Commit the incumbent overlay and the batch's outcomes into `WS/retro/repos/<profile>`."""
    from autoresearch_git import git

    if not (repo / ".git").exists():
        repo.mkdir(mode=DIRECTORY_MODE, parents=True, exist_ok=True)
        git(repo, "init", "-q")
    files = {
        "overlay.json": canonical_json(batch.overlay),
        "outcomes.json": canonical_json({"batch": batch.batch, "campaigns": batch.campaigns}),
        f".autoresearch/profiles/{PROPOSAL_PROFILE}.yaml": _proposal_profile(),
        ".autoresearch/validate.py": VALIDATE,
    }
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text + ("" if text.endswith("\n") else "\n"), encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--allow-empty", "-m", f"retro {batch.batch}", env=_git_env())
    return git(repo, "rev-parse", "HEAD")


def _proposal_contract(layout: Layout, batch: Batch, repo: Path) -> Path:
    """The proposal campaign's contract, written once (its base pins the scratch commit)."""
    path = layout.ws / "retro" / "proposals" / f"{batch.batch}.json"
    if path.exists():
        return path
    task_id = re.sub(r"[^a-z0-9-]", "-", f"retro-{batch.name}".lower())[:48]
    contract = {
        "task_id": task_id,
        "objective": OBJECTIVE.format(editable=", ".join(batch.profile["editable"])),
        "mutable_paths": PROPOSAL_PATHS,
        "evaluation": {"profile": PROPOSAL_PROFILE},
        "base": scratch_commit(repo, batch),
        "budget": {"max_trials": 1, "per_attempt_tokens": batch.profile["allowance"]["review_tokens"]},
        "host": batch.profile["host"],
    }
    path.parent.mkdir(mode=DIRECTORY_MODE, parents=True, exist_ok=True)
    write_once(path, canonical_json(contract).encode())
    return path


def ensure_campaign(ctx: "Context", contract: Path, repo: Path, campaign: str, pinned: tuple[dict, dict]) -> None:
    """Initialize (once) and run a retro campaign to its end; a closed one is left as it is."""
    import argparse

    from autoresearch_contract import init_campaign
    from autoresearch_runner import close_campaign, run

    layout = Layout(ctx.workspace or Path())
    if first_event(layout.ledger(campaign)) is None:
        namespace = argparse.Namespace(contract=contract, repo=repo, campaign_id=campaign, no_baseline=False)
        init_campaign(ctx, namespace, pinned)
    if _facts(layout, campaign).state["status"] not in ("closed", "cancelled"):
        run(ctx, campaign, max_attempts=None)
    if _facts(layout, campaign).state["status"] not in ("closed", "cancelled"):
        from autoresearch_ledger import campaign_ledger

        close_campaign(ctx, campaign_ledger(layout.ws, campaign, now=ctx.now), "retro_arm_done")


def _tags(name: str, batch: str, arm: str, part: str) -> dict[str, Any]:
    return {"retro": True, "retro_profile": name, "retro_batch": batch, "retro_arm": arm, "retro_set": part}


def pinned_submission(state: dict[str, Any]) -> str | None:
    """The latest submission the runner verified and pinned (decided ones included)."""
    names = [
        name
        for name, record in sorted(state["submissions"].items())
        if record.get("ref") and record["status"] in ("pinned", "decided")
    ]
    return names[-1] if names else None


def _read_json(repo: Path, commit: str, path: str) -> Any:
    from autoresearch_git import git

    text = git(repo, "show", f"{commit}:{path}", check=False)
    try:
        return json.loads(text)
    except ValueError:
        return None


def _submitted(layout: Layout, campaign: str, repo: Path, base: str) -> dict[str, Any]:
    """The overlay, rationale and notes of the proposal campaign's pinned submission."""
    from autoresearch_git import git

    facts = _facts(layout, campaign)
    charged = facts.state["budget"]["charged"]
    usage = {key: charged[key] for key in ("tokens", "cost_usd", "worker_seconds")}
    submission = pinned_submission(facts.state)
    result: dict[str, Any] = {"campaign": campaign, "submission": submission, "charged": usage}
    if submission is None:
        return result
    record = facts.state["submissions"][submission]
    commit = record["commit"]
    changed = git(repo, "diff", "--name-only", base, commit).splitlines()
    notes = [path for path in changed if path.startswith("notes/") and path != RATIONALE]
    return {
        **result,
        "overlay": _read_json(repo, commit, "overlay.json"),
        "rationale": _read_json(repo, commit, RATIONALE),
        "hypothesis": record["hypothesis"],
        "changed": changed,
        "notes": {path: git(repo, "show", f"{commit}:{path}") for path in notes},
    }


def run_proposal(ctx: "Context", batch: Batch) -> dict[str, Any]:
    """`PROPOSE`: the analysis worker, through the configured host, in a proposal campaign."""
    assert ctx.workspace is not None
    layout = Layout(ctx.workspace)
    repo = layout.ws / "retro" / "repos" / batch.name
    contract = _proposal_contract(layout, batch, repo)
    campaign = f"{batch.batch}-proposal"
    ensure_campaign(ctx, contract, repo, campaign, (dict(REV0), _tags(batch.name, batch.batch, "proposal", "proposal")))
    base = json.loads(contract.read_bytes())["base"]
    return _submitted(layout, campaign, repo, base)


def run_arm(ctx: "Context", spec: ArmSpec) -> dict[str, Any]:
    """`ARM`: one arm campaign on its task contract with the arm's overlay pinned; its outcome."""
    assert ctx.workspace is not None
    layout = Layout(ctx.workspace)
    profile = load_retro_profile(layout, spec.profile)
    overlay = load_revision(layout, spec.revision)
    tags = _tags(spec.profile, spec.batch, spec.arm, spec.set)
    ensure_campaign(ctx, Path(spec.contract), Path(profile["scope"]["repo"]), spec.campaign, (overlay, tags))
    return campaign_outcome(layout, _facts(layout, spec.campaign))


PROPOSE: "Callable[[Context, Batch], dict[str, Any] | None]" = run_proposal
ARM: "Callable[[Context, ArmSpec], dict[str, Any]]" = run_arm

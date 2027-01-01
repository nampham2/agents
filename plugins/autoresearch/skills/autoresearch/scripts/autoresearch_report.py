"""Status, the completion report, the summary view and the repository pointer (catalogue entry T08).

T05 landed the `status` views: the operator view lists campaigns, or shows one campaign's state,
budget, branch pointers and frozen contract; the worker view (inside an attempt) shows only what the
attempt needs. T08 adds `report` (section 6.13), `derived/summary.md` (rebuildable from the ledger)
and `pointer` (section 11.3).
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
    from datetime import datetime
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
        "intents": to_json(state["intents"]),
        "closed_reason": state["closed_reason"],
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


# The completion report (section 6.13, design section 9), built from the folded state, the ledger's
# events and the evidence files only.

POOLS = ("search", "confirmation", "development")


def _leader_view(leader: dict[str, Any] | None) -> dict[str, Any] | None:
    if leader is None:
        return None
    return {name: leader.get(name) for name in ("submission", "commit", "score", "stage")}


def _file(path: "Path") -> dict[str, Any]:
    from autoresearch_files import sha256_file

    return {"path": str(path), "sha256": sha256_file(path) if path.is_file() else None}


def _evaluation_rows(state: dict[str, Any], campaign_dir: "Path") -> list[dict[str, Any]]:
    rows = []
    for name, record in sorted(state["evaluations"].items()):
        evidence = campaign_dir / "evidence" / name
        result, measurements = _file(evidence / "result.json"), _file(evidence / "measurements.jsonl")
        rows.append(
            {
                "evaluation": name,
                "role": record["role"],
                "stage": record["stage"],
                "submission": record["submission"],
                "commit": record["commit"],
                "status": record["status"],
                "score": record["score"],
                "checks_passed": record.get("checks_passed"),
                "failed_checks": record.get("failed_checks", []),
                "invalid_reason": record.get("invalid_reason"),
                "result_path": result["path"],
                "result_sha256": result["sha256"],
                "measurements_path": measurements["path"] if measurements["sha256"] else None,
                "measurements_sha256": measurements["sha256"],
                "final": record.get("final"),
            }
        )
    return rows


def _improves(direction: str, score: float, than: float) -> bool:
    return score < than if direction == "lower" else score > than


def _best_development(state: dict[str, Any], direction: str) -> dict[str, Any] | None:
    """The best authoritative development score seen, promoted or not."""
    best = None
    for name, record in sorted(state["evaluations"].items()):
        if record["role"] != "candidate" or record["score"] is None or not record.get("checks_passed"):
            continue
        if best is None or _improves(direction, record["score"], best["score"]):
            best = {"evaluation": name, "submission": record["submission"], "score": record["score"]}
    return best


def _spend(state: dict[str, Any], events: list[dict[str, Any]]) -> dict[str, Any]:
    charged = state["budget"]["charged"]
    overshoots = [
        {"target": event["data"]["target"], "overshoot_tokens": event["data"]["overshoot_tokens"]}
        for event in events
        if event["type"] == "usage_reconciled" and event["data"]["overshoot_tokens"]
    ]
    return {
        "tokens": charged["tokens"],
        "cost_usd": charged["cost_usd"],
        "evaluator_seconds": {pool: charged.get(f"evaluator_seconds_{pool}", 0) for pool in POOLS},
        "worker_seconds": charged["worker_seconds"],
        "overshoot_tokens": state["budget"]["overshoot_tokens"],
        "overshoots": overshoots,
    }


def _attempts(state: dict[str, Any]) -> dict[str, Any]:
    from autoresearch_budget import FAILURES

    outcomes: dict[str, int] = {}
    for record in state["attempts"].values():
        outcome = record["outcome"] or record["status"]
        outcomes[outcome] = outcomes.get(outcome, 0) + 1
    failed = [
        {"attempt": name, "outcome": record["outcome"]}
        for name, record in sorted(state["attempts"].items())
        if record["outcome"] in FAILURES
    ]
    return {"total": len(state["attempts"]), "by_outcome": dict(sorted(outcomes.items())), "failed": failed}


def _decision_rows(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "decision": event["data"]["decision"],
            "kind": event["data"]["kind"],
            "rule": event["data"]["rule"],
            "reason": event["data"]["reason"],
            "submission": event["submission"],
            "evaluations": event["data"]["evaluations"],
        }
        for event in events
        if event["type"] == "decision_recorded"
    ]


def _trials(state: dict[str, Any], decisions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Per attempt: hypothesis, parent, change, submission and outcome (design section 5)."""
    kinds = {row["submission"]: row["kind"] for row in decisions}
    rows = []
    for name, record in sorted(state["attempts"].items()):
        submission = record["submissions"][0] if record["submissions"] else None
        sub = state["submissions"].get(submission or "", {})
        rows.append(
            {
                "attempt": name,
                "branch": record["branch"],
                "packet": record.get("packet"),
                "parent": record["parent_commit"],
                "outcome": record["outcome"],
                "submission": submission,
                "hypothesis": sub.get("hypothesis"),
                "change": sub.get("commit"),
                "submission_status": sub.get("status"),
                "decision": kinds.get(submission),
            }
        )
    return rows


def _versions(resolved: dict[str, Any]) -> dict[str, Any]:
    resolution = resolved["resolution"]
    profile = resolution["profile"]
    return {
        "profile": {"name": profile["name"], "blob": profile["blob"], "sha256": profile["sha256"]},
        "evaluator_sha256": resolution["evaluator_sha256"],
        "check_sha256": resolution["check_sha256"],
        "harness_blobs": resolution["harness_blobs"],
        "workloads": {name: item.get("sha256") for name, item in resolution["workloads"].items()},
        "environment_sha256": resolution["environment_sha256"],
        "framework_version": resolution["framework_version"],
        "prompt_version": resolution["prompt_version"],
        "host": resolution["host"],
        "overlay_revision": resolution["overlay"]["revision"],
    }


def _elapsed(state: dict[str, Any], now: "datetime | None") -> float | None:
    from datetime import datetime

    started = state.get("started_at")
    end = state.get("closed_at")
    if started is None or (end is None and now is None):
        return None
    finish = datetime.fromisoformat(end) if end is not None else now
    assert finish is not None
    return round((finish - datetime.fromisoformat(started)).total_seconds(), 3)


def _contract_part(state: dict[str, Any], resolved: dict[str, Any] | None) -> dict[str, Any]:
    if resolved is None:
        return {"task_id": None, "objective": None, "metric": None, "versions": None, "commits": {"base": None}}
    evaluation = resolved["evaluation"]
    return {
        "task_id": resolved["task_id"],
        "objective": resolved["objective"],
        "metric": {"name": evaluation["metric"], "direction": evaluation["direction"], "mode": evaluation["mode"]},
        "versions": _versions(resolved),
        "commits": {"base": resolved["resolution"]["base_commit"]},
    }


def build_report(
    state: dict[str, Any],
    resolved: dict[str, Any] | None,
    events: list[dict[str, Any]],
    campaign_dir: "Path",
    now: "datetime | None",
) -> dict[str, Any]:
    """The completion report as one JSON object."""
    part = _contract_part(state, resolved)
    direction = part["metric"]["direction"] if part["metric"] else "lower"
    decisions = _decision_rows(events)
    baseline = state["baseline"]
    leader = _leader_view(state["leader"])
    part["commits"].update(baseline=(baseline or {}).get("commit"), leader=(leader or {}).get("commit"))
    evaluations = _evaluation_rows(state, campaign_dir)
    return {
        "campaign": state["campaign"],
        **part,
        "status": state["status"],
        "closed_reason": state["closed_reason"],
        "baseline": None if baseline is None else {**baseline, "stage": "baseline"},
        "final": leader,
        "best_development": _best_development(state, direction),
        "evaluations": evaluations,
        "final_held_out": [row for row in evaluations if row["role"] == "final"],
        "spend": _spend(state, events),
        "elapsed_seconds": _elapsed(state, now),
        "attempts": _attempts(state),
        "unreproducible": sorted(n for n, s in state["submissions"].items() if s["status"] == "unreproducible"),
        "decisions": decisions,
        "branches": to_json(state["branches"]),
        "trials": _trials(state, decisions),
    }


def _score(item: dict[str, Any] | None) -> str:
    if item is None:
        return "none"
    return f"{item['score']} ({item.get('stage', 'development')}, {item.get('submission') or 'baseline'})"


def summary_markdown(report: dict[str, Any]) -> str:
    """`derived/summary.md`: the report for people; rebuildable from the ledger at any time."""
    lines = [f"# Campaign {report['campaign']}", ""]
    if report["task_id"] is None:
        return "\n".join([*lines, "The contract is not frozen yet.", ""])
    metric = report["metric"]
    spend = report["spend"]
    lines += [
        f"Objective: {report['objective']}",
        f"Status: {report['status']} ({report['closed_reason'] or 'open'})",
        f"Metric: {metric['name']}, {metric['direction']} is better ({metric['mode']})",
        "",
        "## Result",
        "",
        f"- Baseline: {_score(report['baseline'])}",
        f"- Leader, the reproducible result: {_score(report['final'])}",
        f"- Best development observation: {_score(report['best_development'])}",
        f"- Commits: base `{report['commits']['base']}`, leader `{report['commits']['leader']}`",
        f"- Profile: {report['versions']['profile']['name']} sha256 `{report['versions']['profile']['sha256']}`",
        "",
        "## Spend",
        "",
        f"- Tokens charged: {spend['tokens']} (overshoot {spend['overshoot_tokens']}); cost USD {spend['cost_usd']}",
        f"- Evaluator seconds: {spend['evaluator_seconds']}; worker seconds: {spend['worker_seconds']}",
        f"- Elapsed seconds: {report['elapsed_seconds']}",
        f"- Attempts: {report['attempts']['by_outcome']}",
        "",
        "## Decisions",
        "",
        *(
            f"- {row['decision']} {row['kind']} {row['submission']} ({row['rule']}): {row['reason']}"
            for row in report["decisions"]
        ),
        "",
        "## Trials",
        "",
        *(
            f"- {row['attempt']} {row['outcome']} {row['submission'] or '-'}: {row['hypothesis'] or ''}"
            for row in report["trials"]
        ),
        "",
    ]
    return "\n".join(lines)


def campaign_report(ctx: "Context", campaign: str) -> dict[str, Any]:
    assert ctx.workspace is not None
    ledger = campaign_ledger(ctx.workspace, campaign)
    events = ledger.read()
    state = fold(events, campaign)
    resolved = load_resolved(Layout(ctx.workspace), campaign, state)
    return build_report(state, resolved, events, ledger.path.parent, ctx.now())


def report_command(arguments: "argparse.Namespace", ctx: "Context") -> dict[str, Any]:
    """`report`: the completion report; `--write` also rewrites `derived/summary.md`."""
    from autoresearch_files import DIRECTORY_MODE, atomic_write

    assert ctx.workspace is not None
    body = campaign_report(ctx, arguments.campaign)
    answer: dict[str, Any] = {"campaign": arguments.campaign, "report": body}
    if arguments.format == "markdown":
        answer["markdown"] = summary_markdown(body)
    if arguments.write:
        path = Layout(ctx.workspace).campaign_dir(arguments.campaign) / SUMMARY_VIEW
        path.parent.mkdir(mode=DIRECTORY_MODE, exist_ok=True)
        atomic_write(path, summary_markdown(body).encode())
        answer["path"] = str(path)
    return answer


SUMMARY_VIEW = "derived/summary.md"


def summary_for(ledger_path: "Path", campaign: str, state: dict[str, Any]) -> str:
    """The summary of a campaign directory, for `recover` and the views written after decisions."""
    from autoresearch_ledger import Ledger

    events = Ledger(ledger_path, campaign).read()
    layout = Layout(ledger_path.parents[2])
    resolved = load_resolved(layout, campaign, state)
    return summary_markdown(build_report(state, resolved, events, ledger_path.parent, None))


# The pointer (section 11.3): pasted into a target repository's instruction file; names no host.

POINTER_BODY = """\
## Optimization campaigns

This repository supports autoresearch campaigns. Evaluation profiles live in
`.autoresearch/profiles/`. Do not edit `.autoresearch/` during a campaign. A campaign worker runs
inside the worktree the runner assigned and uses only `"$AUTORESEARCH_BIN" status`, `dev-score`,
`submit` and `ask`; the autoresearch skill has the protocol.
"""


def pointer_text(kind: str) -> str:
    """The pointer for `<KIND>.md` (an instruction-file stem such as `agents`)."""
    return f"<!-- autoresearch pointer for {kind.upper()}.md -->\n{POINTER_BODY}"


def pointer_command(arguments: "argparse.Namespace", ctx: "Context") -> dict[str, Any]:
    import sys

    text = pointer_text(arguments.kind)
    sys.stderr.write(text)
    return {"text": text}


# `compare` (T10): whole closed campaigns grouped by policy (and host and model) under matched budgets,
# with confirmed gains, cost, failures and retries in their native units.

BUDGET_KEYS = ("max_trials", "model_token_cap", "per_attempt_tokens", "deadline_minutes", "evaluator_compute_minutes")


def _retries(state: dict[str, Any]) -> int:
    """Attempts that re-ran a job (dispatch key ordinal above 1)."""
    return sum(1 for record in state["attempts"].values() if not str(record.get("dispatch_key", "")).endswith(":1"))


def campaign_row(state: dict[str, Any], resolved: dict[str, Any]) -> dict[str, Any]:
    """One closed campaign: its policy, budget, confirmed gain over the baseline and what it cost."""
    from autoresearch_budget import FAILURES
    from autoresearch_decide import signed_gain

    evaluation = resolved["evaluation"]
    baseline = (state["baseline"] or {}).get("score")
    leader = state["leader"] or {}
    promoted = leader.get("submission") is not None and baseline is not None
    charged = state["budget"]["charged"]
    return {
        "campaign": state["campaign"],
        "task_id": resolved["task_id"],
        "policy": resolved["search"]["policy"],
        "host": resolved["host"]["name"],
        "model": resolved["host"]["model"],
        "budget": {key: resolved["budget"][key] for key in BUDGET_KEYS},
        "closed_reason": state["closed_reason"],
        "baseline_score": baseline,
        "leader_score": leader.get("score"),
        "leader_stage": leader.get("stage"),
        "confirmed_gain": signed_gain(baseline, leader["score"], evaluation["direction"]) if promoted else 0,
        "promotions": sum(1 for item in state["decisions"] if item["kind"] == "promote"),
        "cost": {
            "tokens": charged["tokens"],
            "cost_usd": charged["cost_usd"],
            "evaluator_seconds": charged["evaluator_seconds"],
            "worker_seconds": charged["worker_seconds"],
        },
        "attempts": len(state["attempts"]),
        "failures": sum(1 for record in state["attempts"].values() if record["outcome"] in FAILURES),
        "retries": _retries(state),
    }


def _group(rows: list[dict[str, Any]]) -> dict[str, Any]:
    gains = [row["confirmed_gain"] for row in rows]
    total = {key: round(sum(row["cost"][key] or 0 for row in rows), 6) for key in rows[0]["cost"]}
    return {
        "policy": rows[0]["policy"],
        "host": rows[0]["host"],
        "model": rows[0]["model"],
        "campaigns": [row["campaign"] for row in rows],
        "budgets": [row["budget"] for row in rows],
        "confirmed_gains": gains,
        "mean_confirmed_gain": sum(gains) / len(gains),
        "improved": sum(1 for gain in gains if gain > 0),
        "cost": total,
        "failures": sum(row["failures"] for row in rows),
        "retries": sum(row["retries"] for row in rows),
        "attempts": sum(row["attempts"] for row in rows),
    }


def _task(rows: list[dict[str, Any]], resolved: dict[str, Any]) -> dict[str, Any]:
    groups: dict[tuple, list[dict[str, Any]]] = {}
    for row in rows:
        groups.setdefault((row["policy"], row["host"], row["model"] or ""), []).append(row)
    budgets = {canonical(row["budget"]) for row in rows}
    evaluation = resolved["evaluation"]
    unit = resolved["resolution"]["profile"]["document"]["metric"].get("unit")
    return {
        "metric": {"name": evaluation["metric"], "direction": evaluation["direction"], "unit": unit},
        "units": {"tokens": "tokens", "cost_usd": "USD", "evaluator_seconds": "s", "worker_seconds": "s"},
        "matched_budgets": len(budgets) == 1,
        "groups": [_group(items) for _, items in sorted(groups.items())],
    }


def canonical(value: Any) -> str:
    from autoresearch_files import canonical_json

    return canonical_json(value)


def _selected(layout: Layout, campaigns: list[str]) -> list[str]:
    return campaigns or [item["campaign"] for item in campaign_list(layout)]


def compare(ctx: "Context", task: str | None, campaigns: list[str]) -> dict[str, Any]:
    """Group whole closed campaigns by task, then policy, host and model; the rest are skipped."""
    assert ctx.workspace is not None
    layout = Layout(ctx.workspace)
    rows: dict[str, list[dict[str, Any]]] = {}
    contracts: dict[str, dict[str, Any]] = {}
    skipped = []
    for campaign in _selected(layout, campaigns):
        state = _state(ctx.workspace, campaign)
        resolved = load_resolved(layout, campaign, state)
        if resolved is None or (task is not None and resolved["task_id"] != task):
            continue
        if state["status"] != "closed":
            skipped.append({"campaign": campaign, "status": state["status"]})
            continue
        rows.setdefault(resolved["task_id"], []).append(campaign_row(state, resolved))
        contracts.setdefault(resolved["task_id"], resolved)
    tasks = {name: _task(items, contracts[name]) for name, items in sorted(rows.items())}
    return {"tasks": tasks, "skipped": skipped}


def compare_command(arguments: "argparse.Namespace", ctx: "Context") -> dict[str, Any]:
    return compare(ctx, arguments.task, arguments.campaign or [])

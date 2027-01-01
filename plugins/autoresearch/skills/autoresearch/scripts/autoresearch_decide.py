"""Decision rules and the promotion transaction (sections 6.5, 6.6 and 6.10).

The rules are pure functions of recorded results and the frozen rules of `resolved.json`: the same
ledger always gives the same verdict. A promotion is durable once its `decision_recorded` line is;
the leader ref and the derived views only follow the ledger, so a crash before the decision leaves
the old leader and a crash after it replays to the winner.
"""

import math
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, NamedTuple

import autoresearch_ledger
from autoresearch_state import register
from autoresearch_stats import bootstrap_lower_bound, median, nearest_rank_quantile

if TYPE_CHECKING:
    from autoresearch_cli import Context
    from autoresearch_ledger import Ledger, Transaction
    from autoresearch_workspace import Layout

DETERMINISTIC = "deterministic-v1"
PAIRED = "paired-bootstrap-v1"
ROUND_RANK = "round-rank-v1"
REPEAT = "repeat-check-v1"
PAUSING = ("throughput_floor_incumbent", "check_infrastructure")
DONE = ("completed", "invalid")


class Verdict(NamedTuple):
    kind: Literal["promote", "reject", "inconclusive", "round_closed_no_promotion", "pause_profile"]
    submission: str | None
    rule: str
    reason: str
    stats: dict[str, Any]


class StaleLeaderError(Exception):
    """The leader moved between the verdict and the decision append; decide again."""


def rules_of(resolved: dict[str, Any]) -> dict[str, Any]:
    """The frozen decision rules: the resolved evaluation block plus the profile's measurement plan."""
    return {**resolved["evaluation"], "measurement": resolved["resolution"]["profile"]["document"]["measurement"]}


def _finite(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def signed_gain(incumbent: float, candidate: float, direction: str) -> float:
    """The improvement in the declared direction: positive is better."""
    return incumbent - candidate if direction == "lower" else candidate - incumbent


def _qualification(candidate: dict[str, Any]) -> str | None:
    """Why a candidate cannot be compared at all (invalid, failed check, no finite score), or None."""
    if not candidate.get("valid"):
        return f"invalid: {candidate.get('invalid_reason')}"
    if not candidate.get("checks_passed"):
        return "required check failed: " + ", ".join(candidate.get("failed_checks") or [])
    if not _finite(candidate.get("score")):
        return "no finite score"
    return None


def decide_deterministic(incumbent: dict[str, Any], candidate: dict[str, Any], profile: dict[str, Any]) -> Verdict:
    """Promote a valid candidate whose signed gain clears the minimum; a tie keeps the incumbent."""
    submission = candidate.get("submission")
    problem = _qualification(candidate)
    if problem is not None:
        return Verdict("reject", submission, DETERMINISTIC, problem, {"score": None})
    gain = signed_gain(incumbent["score"], candidate["score"], profile["direction"])
    stats = {"gain": gain, "minimum_gain": profile["minimum_gain"], "score": candidate["score"]}
    stats["incumbent_score"] = incumbent["score"]
    if gain > 0 and gain >= profile["minimum_gain"]:
        return Verdict("promote", submission, DETERMINISTIC, f"gain {gain:g} clears the minimum", stats)
    if gain == 0:
        return Verdict("reject", submission, DETERMINISTIC, "tie keeps incumbent", stats)
    reason = "gain below minimum" if gain > 0 else "regression"
    return Verdict("reject", submission, DETERMINISTIC, reason, stats)


def submission_sequence(submission: str) -> int:
    return int(submission.rsplit("-", 1)[1])


def rank_round(candidates: list[dict[str, Any]], incumbent: dict[str, Any], profile: dict[str, Any]) -> list[dict]:
    """The qualifying candidates, best gain first; equal gains in submission order (fixed at init)."""
    ranked = []
    for candidate in candidates:
        verdict = decide_deterministic(incumbent, candidate, profile)
        if verdict.kind == "promote":
            ranked.append({**candidate, "gain": verdict.stats["gain"]})
    return sorted(ranked, key=lambda item: (-item["gain"], submission_sequence(item["submission"])))


def measurement_problem(measurement: Any) -> str | None:
    """Why one paired run's measurement line is unusable: counts that do not add up, bad samples."""
    if not isinstance(measurement, dict):
        return "missing_measurement"
    names = ("requests_sent", "ok", "errors", "timeouts")
    counts = [measurement.get(name) for name in names]
    samples = measurement.get("samples_ms")
    if not all(isinstance(count, int) and not isinstance(count, bool) and count >= 0 for count in counts):
        return "malformed_result"
    if not isinstance(samples, list) or not _finite(measurement.get("duration_s")):
        return "malformed_result"
    sent, ok, errors, timeouts = counts
    if sent == 0 or ok + errors + timeouts != sent or len(samples) != ok or ok == 0:
        return "missing_measurement"
    if not all(_finite(sample) for sample in samples) or measurement["duration_s"] <= 0:
        return "non_finite"
    return None


def floor_ok(measurement: dict[str, Any], floor: dict[str, Any]) -> bool:
    """The run kept its success ratio and throughput: dropping slow requests cannot buy a p95 gain."""
    ok = measurement["ok"]
    ratio = ok / measurement["requests_sent"]
    return ratio >= floor["min_success_ratio"] and ok / measurement["duration_s"] >= floor["min_rps"]


def _invalid(reason: str) -> dict[str, Any]:
    return {"valid": False, "invalid_reason": reason, "floor_ok": False, "score": None}


def _run_problem(runs: list[dict[str, Any]]) -> str | None:
    for run in runs:
        problem = run.get("error") or measurement_problem(run.get("measurement"))
        if problem is not None:
            return problem
    return None


def _gains(values: dict[str, list[float]], profile: dict[str, Any]) -> list[float]:
    gains = [
        signed_gain(incumbent, finalist, profile["direction"])
        for incumbent, finalist in zip(values["incumbent"], values["finalist"], strict=True)
    ]
    k = profile["measurement"]["block_size"]
    if k > 1:
        gains = [median(gains[j : j + k]) for j in range(0, len(gains) - len(gains) % k, k)]
    return gains


def paired_analysis(runs: list[dict[str, Any]], profile: dict[str, Any]) -> dict[str, Any]:
    """Per-pair p95 gains, their median and bootstrap lower bound, and the throughput floors."""
    problem = _run_problem(runs)
    if problem is not None:
        return _invalid(problem)
    measurement = profile["measurement"]
    floors = dict.fromkeys(("incumbent", "finalist"), True)
    values: dict[str, list[float]] = {"incumbent": [], "finalist": []}
    for run in sorted(runs, key=lambda item: item["pair"]):
        floors[run["arm"]] = floors[run["arm"]] and floor_ok(run["measurement"], measurement["throughput_floor"])
        values[run["arm"]].append(nearest_rank_quantile(run["measurement"]["samples_ms"], measurement["quantile"]["q"]))
    if not floors["incumbent"]:
        return _invalid("throughput_floor_incumbent")
    gains = _gains(values, profile)
    if not gains:
        return _invalid("missing_measurement")
    boot = measurement["bootstrap"]
    lcb = bootstrap_lower_bound(gains, resamples=boot["resamples"], confidence=boot["confidence"], seed=boot["seed"])
    return {
        "valid": True,
        "invalid_reason": None,
        "floor_ok": floors["finalist"],
        "gains": gains,
        "median": median(gains),
        "lcb": lcb,
        "score": median(values["finalist"]) if floors["finalist"] else None,
        "incumbent_score": median(values["incumbent"]),
    }


def decide_paired(paired: dict[str, Any], profile: dict[str, Any]) -> Verdict:
    """Promote only when the lower bound clears the minimum gain and every check passed."""
    submission = paired.get("submission")
    reason = paired.get("invalid_reason")
    if not paired.get("valid"):
        if reason in PAUSING:
            stats = {"score": None, "pause_reason": "check_infrastructure"}
            return Verdict("inconclusive", submission, PAIRED, f"incumbent arm unusable: {reason}", stats)
        return Verdict("reject", submission, PAIRED, f"invalid: {reason}", {"score": None})
    summary = paired["paired"]
    if not summary["floor_ok"]:
        return Verdict("reject", submission, PAIRED, "throughput floor", {"score": None, **summary})
    if not paired.get("checks_passed"):
        return Verdict("reject", submission, PAIRED, "required check failed", {"score": None, **summary})
    gain = profile["minimum_gain"]
    stats = {**summary, "minimum_gain": gain, "score": paired["score"]}
    if summary["lcb"] > 0 and summary["lcb"] >= gain >= 0:
        return Verdict("promote", submission, PAIRED, f"lower bound {summary['lcb']:g} clears {gain:g}", stats)
    return Verdict("inconclusive", submission, PAIRED, f"lower bound {summary['lcb']:g} below {gain:g}", stats)


def leader_view(state: dict[str, Any]) -> dict[str, Any]:
    leader = state["leader"] or {}
    return {"submission": leader.get("submission"), "commit": leader.get("commit")}


def fence_reason(state: dict[str, Any], record: dict[str, Any]) -> str | None:
    """Why an evaluation may not move the leader: its attempt fenced, round closed, campaign not active."""
    if state["intents"]["cancel"] or state["status"] in ("cancelling", "cancelled"):
        return "cancelled"
    if state["status"] in ("closing", "closed"):
        return "campaign_closed"
    round_ = state["rounds"].get(record.get("round") or "")
    if round_ is not None and round_["status"] == "closed":
        return "round_closed"
    submission = state["submissions"].get(record.get("submission") or "")
    attempt = state["attempts"].get((submission or {}).get("attempt") or "")
    if attempt is not None and attempt["fenced"] and attempt.get("fence_reason") != "round_cutoff":
        return "superseded"  # a round's admitted work was fenced only to stop it at the cutoff
    incumbent = record.get("incumbent_commit")
    if record.get("role") == "confirmation" and incumbent != (state["leader"] or {}).get("commit"):
        return "superseded"  # confirmed against an incumbent that is no longer the leader
    return None


def _decision_fence(state: dict[str, Any], evaluations: list[str]) -> str | None:
    record = state["evaluations"][evaluations[-1]]
    if record.get("fenced"):
        return record.get("fence_reason") or "fenced"
    reason = fence_reason(state, record)
    if reason is None and state["status"] != "active":
        return state["status"]
    return reason


def append_decision(transaction: "Transaction", verdict: Verdict, data: dict[str, Any], key: str, round: str | None):
    state = transaction.state
    if verdict.kind == "promote":
        commit = state["submissions"][verdict.submission]["commit"]
        data["new_leader"] = {"submission": verdict.submission, "commit": commit}
    transaction.append("decision_recorded", data, key=key, submission=verdict.submission, round=round)
    pause = "evaluator_drift" if verdict.kind == "pause_profile" else verdict.stats.get("pause_reason")
    if pause is not None:
        transaction.append("campaign_paused", {"reason": pause})


def record_decision(
    ledger: "Ledger",
    verdict: Verdict,
    *,
    expected_leader: dict[str, Any],
    evaluation_ids: list[str],
    round: str | None,
    key: str | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Append the decision under the lock after re-checking fence, campaign status and the leader.

    Returns the decision's data (the first one for a repeated key), or `{"decision": None, "fenced": reason}`
    when nothing may be decided; raises StaleLeaderError when the leader moved since the verdict.
    """
    key = key or f"decide:{verdict.submission or evaluation_ids[-1]}"
    with ledger.transaction("operator", timeout=timeout) as transaction:
        state = transaction.state
        if key in state["keys"]:
            return transaction.events[state["keys"][key] - 1]["data"]
        fence = _decision_fence(state, evaluation_ids)
        if fence is not None:
            return _fenced(fence)
        if leader_view(state) != expected_leader:
            raise StaleLeaderError(key)
        data = {
            "decision": f"dec-{state['counters']['decision'] + 1:04d}",
            "kind": verdict.kind,
            "rule": verdict.rule,
            "expected_leader": expected_leader,
            "new_leader": None,
            "evaluations": list(evaluation_ids),
            "reason": verdict.reason,
            "stats": verdict.stats,
        }
        append_decision(transaction, verdict, data, key, round)
        return data


def leader_ref(campaign: str) -> str:
    return f"refs/autoresearch/{campaign}/leader"


def sync_leader_ref(repo: Path, campaign: str, state: dict[str, Any]) -> bool:
    """Move the leader ref to the ledger's leader (compare and swap); True when it moved."""
    from autoresearch_git import cas_ref, create_ref, ref_value

    leader = state["leader"]
    if leader is None:
        return False
    ref = leader_ref(campaign)
    current = ref_value(repo, ref)
    if current == leader["commit"]:
        return False
    if current is None:
        create_ref(repo, ref, leader["commit"])
    else:
        cas_ref(repo, ref, leader["commit"], current)
    return True


def publish_leader(repo: Path, layout: "Layout", state: dict[str, Any]) -> None:
    """The derived side of a promotion: the leader ref, then the views. Both are rebuilt by `recover`."""
    from autoresearch_ledger import Ledger
    from autoresearch_recover import rebuild_views

    campaign = state["campaign"]
    sync_leader_ref(repo, campaign, state)
    autoresearch_ledger.fault("after_leader_ref")
    rebuild_views(Ledger(layout.ledger(campaign), campaign), state)


def incumbent_dev_score(state: dict[str, Any]) -> float:
    """The leader's development score (its first evaluation), or the baseline's: the shortlist bar."""
    leader = state["leader"]
    submission = state["submissions"].get(leader["submission"] or "")
    if submission is None:
        return state["baseline"]["score"]
    return state["evaluations"][submission["evaluations"][0]]["score"]


def candidate_view(state: dict[str, Any], evaluation: str) -> dict[str, Any]:
    """An evaluation record as the rules read it."""
    record = state["evaluations"][evaluation]
    return {
        "submission": record["submission"],
        "valid": record["status"] == "completed",
        "checks_passed": record.get("checks_passed"),
        "failed_checks": record.get("failed_checks", []),
        "score": record["score"],
        "invalid_reason": record.get("invalid_reason"),
        "paired": record.get("paired"),
    }


def _repeat_verdict(state: dict[str, Any], evaluation: str) -> Verdict:
    record = state["evaluations"][evaluation]
    original = state["evaluations"][record["repeat_of"]]
    first = (original["status"], original["score"])
    second = (record["status"], record["score"])
    stats = {"original": {"evaluation": record["repeat_of"], "status": first[0], "score": first[1]}}
    stats["repeat"] = {"evaluation": evaluation, "status": second[0], "score": second[1]}
    if first != second:
        return Verdict("pause_profile", record["submission"], REPEAT, "repeat disagrees; profile paused", stats)
    return Verdict("inconclusive", record["submission"], REPEAT, "repeat agrees; leader unchanged", stats)


def _segment_verdict(state: dict[str, Any], evaluation: str, rules: dict[str, Any]) -> Verdict | None:
    """A reject for an evaluation of an earlier comparison segment: segments are never compared."""
    record = state["evaluations"][evaluation]
    if record["segment"] == state["segment"]:
        return None
    reason = f"evaluated in {record['segment']}, the current segment is {state['segment']}"
    rule = PAIRED if rules["mode"] == "paired-latency" else DETERMINISTIC
    return Verdict("reject", record["submission"], rule, reason, {"score": None})


def _paired_candidate(ctx: "Context", campaign: str, state: dict[str, Any], evaluation: str, rules: dict) -> tuple:
    """Shortlist the development result; a finalist is confirmed by a paired run. (verdict, evaluations)"""
    from autoresearch_confirm import confirm_finalist

    candidate = candidate_view(state, evaluation)
    problem = _qualification(candidate)
    bar = incumbent_dev_score(state)
    if problem is None and signed_gain(bar, candidate["score"], rules["direction"]) <= 0:
        problem = "development gain not positive; not a finalist"
    if problem is not None:
        return Verdict("reject", candidate["submission"], PAIRED, problem, {"score": None}), [evaluation]
    confirmation, state = confirm_finalist(ctx, campaign, candidate["submission"])
    paired = candidate_view(state, confirmation)
    return decide_paired(paired, rules), [evaluation, confirmation]


def decision_key(record: dict[str, Any], evaluation: str) -> str:
    """`decide:<ev>` for a repeat check, `decide:<sub>` for a candidate: one decision each."""
    return f"decide:{evaluation}" if record["role"] == "repeat" else f"decide:{record['submission']}"


def _verdict(ctx: "Context", campaign: str, state: dict[str, Any], evaluation: str, rules: dict) -> tuple:
    record = state["evaluations"][evaluation]
    if record["role"] == "repeat":
        return _repeat_verdict(state, evaluation), [evaluation]
    across = _segment_verdict(state, evaluation, rules)
    if across is not None:
        return across, [evaluation]
    if rules["mode"] == "paired-latency":
        return _paired_candidate(ctx, campaign, state, evaluation, rules)
    return decide_deterministic(state["leader"], candidate_view(state, evaluation), rules), [evaluation]


def _fenced(reason: str) -> dict[str, Any]:
    return {"decision": None, "kind": None, "fenced": reason, "reason": f"fenced: {reason}"}


def _decide_once(ctx: "Context", ledger: "Ledger", campaign: str, evaluation: str) -> dict[str, Any] | None:
    """One pass: the recorded decision, a fence, or None when the leader moved under the verdict."""
    from autoresearch_contract import load_resolved
    from autoresearch_ledger import lock_timeout
    from autoresearch_recover import ledger_state
    from autoresearch_workspace import Layout

    assert ctx.workspace is not None
    state = ledger_state(ledger)
    record = state["evaluations"][evaluation]
    key = decision_key(record, evaluation)
    if key in state["keys"]:
        return ledger.read()[state["keys"][key] - 1]["data"]
    fence = _decision_fence(state, [evaluation])
    if fence is not None:
        return _fenced(fence)
    resolved = load_resolved(Layout(ctx.workspace), campaign, state)
    assert resolved is not None
    expected = leader_view(state)
    verdict, evaluations = _verdict(ctx, campaign, state, evaluation, rules_of(resolved))
    autoresearch_ledger.fault("before_decision_append")
    try:
        data = record_decision(
            ledger,
            verdict,
            expected_leader=expected,
            evaluation_ids=evaluations,
            round=record["round"],
            key=key,
            timeout=lock_timeout(ctx.env),
        )
    except StaleLeaderError:
        return None
    autoresearch_ledger.fault("after_decision_append")
    return data


def conclude(ctx: "Context", campaign: str, evaluation: str) -> dict[str, Any] | None:
    """Decide after an authoritative candidate or repeat evaluation and publish the leader it implies.

    None for a role that is never decided (baseline, final) or an evaluation still running.
    """
    from autoresearch_ledger import campaign_ledger
    from autoresearch_recover import ledger_state
    from autoresearch_workspace import Layout

    assert ctx.workspace is not None
    ledger = campaign_ledger(ctx.workspace, campaign, now=ctx.now)
    record = ledger_state(ledger)["evaluations"][evaluation]
    if record["role"] not in ("candidate", "repeat") or record["status"] not in DONE or record["round"]:
        return None  # a round's candidates are decided together when the round closes
    data = _decide_once(ctx, ledger, campaign, evaluation) or _decide_once(ctx, ledger, campaign, evaluation)
    if data is None:
        return {"decision": None, "kind": None, "reason": "the leader kept moving; decide again"}
    state = ledger_state(ledger)
    publish_leader(Path(state["repo"]), Layout(ctx.workspace), state)
    return {name: data.get(name) for name in ("decision", "kind", "reason", "evaluations")}


def undecided(state: dict[str, Any]) -> list[str]:
    """Candidate and repeat evaluations outside rounds that ended, unfenced, with no decision yet: the
    campaign was not active when they completed, or the leader kept moving under both verdicts. An
    evaluation closed as interrupted never ran, so it is not decided."""
    return [
        name
        for name, record in sorted(state["evaluations"].items())
        if record["role"] in ("candidate", "repeat")
        and record["status"] in DONE
        and not record["round"]
        and not record.get("fenced")
        and record.get("invalid_reason") != "interrupted"
        and decision_key(record, name) not in state["keys"]
    ]


def decide_undecided(ctx: "Context", campaign: str) -> list[dict[str, Any]]:
    """Decide every `undecided` evaluation the campaign now admits, in evaluation order, and move its
    branch; a decision is keyed, so a second sweep or a concurrent poller records nothing twice."""
    from autoresearch_backend import advance_branch_of
    from autoresearch_ledger import campaign_ledger
    from autoresearch_recover import ledger_state

    assert ctx.workspace is not None
    ledger = campaign_ledger(ctx.workspace, campaign, now=ctx.now)
    state = ledger_state(ledger)
    decided = []
    for name in undecided(state):
        decision = conclude(ctx, campaign, name)
        if decision is not None and decision.get("decision") is not None:
            advance_branch_of(ctx, ledger, campaign, name)
            decided.append(
                {"submission": state["evaluations"][name]["submission"], "evaluation": name, "decision": decision}
            )
    return decided


@register("decision_recorded")
def _on_decision(state: dict[str, Any], event: dict[str, Any]) -> None:
    from autoresearch_errors import LedgerCorruptError

    data = event["data"]
    if data["kind"] == "promote":
        if leader_view(state) != data["expected_leader"]:
            line = event["sequence"]
            reason = "a promotion's expected leader is not the leader"
            raise LedgerCorruptError(
                "ledger_corrupt", f"ledger line {line}: {reason}", {"line": line, "reason": reason}
            )
        stage = "confirmation" if data["rule"] == PAIRED else "development"
        state["leader"] = {**data["new_leader"], "score": data["stats"]["score"], "stage": stage}
        state["leader"]["decision"] = data["decision"]
    state["counters"]["decision"] += 1
    state["decisions"].append({"decision": data["decision"], "kind": data["kind"], "submission": event["submission"]})
    submission = state["submissions"].get(event["submission"] or "")
    if submission is not None and data["rule"] != REPEAT:
        submission["status"] = "decided"

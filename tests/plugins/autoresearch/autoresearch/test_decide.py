"""Decisions (sections 6.5, 6.6, 6.10): the deterministic rule, the paired noisy rule, the round
ranking, and the promotion transaction with its fences."""

from __future__ import annotations

import random
from pathlib import Path
from typing import Any

import autoresearch_decide as decide
import pytest
from autoresearch_errors import LedgerCorruptError
from autoresearch_ledger import Ledger
from autoresearch_state import fold

from .conftest import Opened, commit, git, init_campaign, open_attempt, run_cli, submit, worker_env

MEASUREMENT: dict[str, Any] = {
    "pairs": 10,
    "throughput_floor": {"min_success_ratio": 0.99, "min_rps": 45},
    "quantile": {"q": 0.95, "method": "nearest_rank"},
    "bootstrap": {"resamples": 500, "confidence": 0.95, "seed": 1},
    "order_seed": 7,
    "block_size": 1,
}
RULES = {"direction": "lower", "minimum_gain": 2.0, "mode": "deterministic", "measurement": MEASUREMENT}
INCUMBENT = {"score": 100.0}


def _candidate(score: Any, submission: str = "sub-0001", **extra: Any) -> dict[str, Any]:
    return {"submission": submission, "valid": True, "checks_passed": True, "score": score, **extra}


@pytest.mark.parametrize(
    ("score", "kind", "reason"),
    [
        (90.0, "promote", "gain 10 clears the minimum"),
        (99.0, "reject", "gain below minimum"),
        (100.0, "reject", "tie keeps incumbent"),
        (110.0, "reject", "regression"),
        (98.0, "promote", "gain 2 clears the minimum"),  # exactly the minimum gain
    ],
)
def test_deterministic_promote_reject_and_tie(score: float, kind: str, reason: str) -> None:
    verdict = decide.decide_deterministic(INCUMBENT, _candidate(score), RULES)
    assert (verdict.kind, verdict.reason, verdict.rule, verdict.submission) == (
        kind,
        reason,
        "deterministic-v1",
        "sub-0001",
    )
    assert verdict.stats["gain"] == 100.0 - score


def test_a_tie_keeps_the_incumbent_even_without_a_minimum_gain() -> None:
    verdict = decide.decide_deterministic(INCUMBENT, _candidate(100.0), {**RULES, "minimum_gain": 0})
    assert (verdict.kind, verdict.reason) == ("reject", "tie keeps incumbent")
    assert decide.decide_deterministic(INCUMBENT, _candidate(99.5), {**RULES, "minimum_gain": 0}).kind == "promote"


def test_a_higher_direction_reverses_the_sign() -> None:
    rules = {**RULES, "direction": "higher"}
    assert decide.decide_deterministic(INCUMBENT, _candidate(110.0), rules).kind == "promote"
    assert decide.decide_deterministic(INCUMBENT, _candidate(90.0), rules).reason == "regression"


@pytest.mark.parametrize(
    ("candidate", "reason"),
    [
        (_candidate(None, valid=False, invalid_reason="crash"), "invalid: crash"),
        (_candidate(1.0, checks_passed=False, failed_checks=["toy-check"]), "required check failed: toy-check"),
        (_candidate(None), "no finite score"),
        (_candidate(float("nan")), "no finite score"),
        (_candidate(True), "no finite score"),
    ],
)
def test_null_score_never_promotes(candidate: dict[str, Any], reason: str) -> None:
    verdict = decide.decide_deterministic(INCUMBENT, candidate, RULES)
    assert (verdict.kind, verdict.reason, verdict.stats) == ("reject", reason, {"score": None})


def test_round_ranking_breaks_equal_gains_by_submission_sequence() -> None:
    candidates = [
        _candidate(90.0, "sub-0003"),
        _candidate(95.0, "sub-0004"),
        _candidate(90.0, "sub-0002"),
        _candidate(None, "sub-0005", valid=False),
        _candidate(100.0, "sub-0006"),
    ]
    ranked = decide.rank_round(candidates, INCUMBENT, RULES)
    assert [(item["submission"], item["gain"]) for item in ranked] == [
        ("sub-0002", 10.0),
        ("sub-0003", 10.0),
        ("sub-0004", 5.0),
    ]
    assert decide.rank_round([], INCUMBENT, RULES) == []


def _measurement(samples: list[float], *, sent: int | None = None, timeouts: int = 0, **extra: Any) -> dict:
    ok = len(samples)
    return {
        "requests_sent": ok + timeouts if sent is None else sent,
        "ok": ok,
        "errors": 0,
        "timeouts": timeouts,
        "duration_s": (ok + timeouts) / 100,
        "samples_ms": samples,
        **extra,
    }


def _runs(incumbent: list[list[float]], finalist: list[list[float]], **overrides: Any) -> list[dict[str, Any]]:
    runs = []
    for pair, (inc, fin) in enumerate(zip(incumbent, finalist, strict=True)):
        runs.append({"pair": pair, "arm": "incumbent", "measurement": _measurement(inc), "error": None})
        runs.append({"pair": pair, "arm": "finalist", "measurement": overrides.get("shape", _measurement)(fin)})
    return runs


def _paired(runs: list[dict[str, Any]], rules: dict[str, Any] = RULES) -> dict[str, Any]:
    analysis = decide.paired_analysis(runs, rules)
    paired = None
    if analysis["valid"]:
        paired = {name: analysis[name] for name in ("gains", "median", "lcb", "floor_ok", "incumbent_score")}
    return {
        "submission": "sub-0001",
        "valid": analysis["valid"],
        "invalid_reason": analysis["invalid_reason"],
        "checks_passed": analysis["floor_ok"],
        "score": analysis["score"],
        "paired": paired,
    }


def _noisy(rng: random.Random, centre: float, pairs: int = 10) -> list[list[float]]:
    return [[centre + rng.gauss(0, 2) for _ in range(40)] for _ in range(pairs)]


def test_two_copies_of_the_incumbent_do_not_promote() -> None:
    same = [[float(value) for value in range(40, 80)]] * 10
    verdict = decide.decide_paired(_paired(_runs(same, same)), RULES)
    assert (verdict.kind, verdict.stats["lcb"], verdict.stats["median"]) == ("inconclusive", 0.0, 0.0)
    kinds = []
    for seed in range(6):
        rng = random.Random(seed)
        rules = {**RULES, "measurement": {**MEASUREMENT, "bootstrap": {**MEASUREMENT["bootstrap"], "seed": seed}}}
        kinds.append(decide.decide_paired(_paired(_runs(_noisy(rng, 50), _noisy(rng, 50)), rules), rules).kind)
    assert kinds == ["inconclusive"] * 6


def test_a_material_change_promotes() -> None:
    rng = random.Random(11)
    verdict = decide.decide_paired(_paired(_runs(_noisy(rng, 50), _noisy(rng, 40))), RULES)
    assert (verdict.kind, verdict.rule) == ("promote", "paired-bootstrap-v1")
    assert verdict.stats["lcb"] >= 2.0 and verdict.stats["score"] < 50
    assert "lower bound" in verdict.reason


def test_a_small_change_is_inconclusive_and_keeps_the_incumbent() -> None:
    rng = random.Random(12)
    rules = {**RULES, "minimum_gain": 50.0}
    verdict = decide.decide_paired(_paired(_runs(_noisy(rng, 50), _noisy(rng, 40)), rules), rules)
    assert (verdict.kind, verdict.stats["minimum_gain"]) == ("inconclusive", 50.0)


def test_throughput_floor_violation_fails() -> None:
    slow = [[50.0] * 99 + [400.0]] * 3
    dropped = [[30.0] * 90] * 3  # the slow tail timed out and was dropped: p95 looks better
    runs = _runs(slow, dropped, shape=lambda samples: _measurement(samples, timeouts=10))
    paired = _paired(runs)
    assert paired["paired"]["floor_ok"] is False and paired["score"] is None
    verdict = decide.decide_paired(paired, RULES)
    assert (verdict.kind, verdict.reason) == ("reject", "throughput floor")
    slow_rate = _runs(slow, [[30.0] * 100] * 3, shape=lambda samples: {**_measurement(samples), "duration_s": 10.0})
    assert decide.decide_paired(_paired(slow_rate), RULES).reason == "throughput floor"


def test_incumbent_floor_failure_pauses() -> None:
    runs = _runs([[50.0] * 10] * 2, [[40.0] * 10] * 2)
    runs[0]["measurement"]["duration_s"] = 100.0
    verdict = decide.decide_paired(_paired(runs), RULES)
    assert (verdict.kind, verdict.stats["pause_reason"]) == ("inconclusive", "check_infrastructure")
    omitted = _runs([[50.0] * 10], [[40.0] * 10], shape=lambda samples: _measurement(samples, sent=12))
    assert decide.decide_paired(_paired(omitted), RULES).reason == "invalid: missing_measurement"
    crashed = _runs([[50.0] * 10], [[40.0] * 10])
    crashed[1]["error"] = "crash"
    assert decide.decide_paired(_paired(crashed), RULES).reason == "invalid: crash"


def test_failed_checks_reject_and_single_pair_and_blocks() -> None:
    paired = _paired(_runs([[50.0] * 10], [[40.0] * 10]))
    assert paired["paired"]["lcb"] == 10.0  # n = 1: the single gain
    assert decide.decide_paired({**paired, "checks_passed": False}, RULES).reason == "required check failed"
    rules = {**RULES, "measurement": {**MEASUREMENT, "block_size": 2}}
    blocks = _paired(_runs([[50.0]] * 5, [[49.0], [47.0], [45.0], [43.0], [10.0]]), rules)
    assert blocks["paired"]["gains"] == [2.0, 6.0]  # block medians; the fifth pair is left over
    assert decide.paired_analysis(_runs([[50.0]], [[40.0]]), rules)["invalid_reason"] == "missing_measurement"


@pytest.mark.parametrize(
    ("measurement", "problem"),
    [
        (None, "missing_measurement"),
        ({**_measurement([1.0]), "ok": True}, "malformed_result"),
        ({**_measurement([1.0]), "errors": -1}, "malformed_result"),
        ({**_measurement([1.0]), "samples_ms": "1"}, "malformed_result"),
        ({**_measurement([1.0]), "duration_s": None}, "malformed_result"),
        (_measurement([], sent=0), "missing_measurement"),
        ({**_measurement([1.0, 2.0]), "ok": 1, "requests_sent": 1}, "missing_measurement"),
        (_measurement([float("inf")]), "non_finite"),
        ({**_measurement([1.0]), "duration_s": 0}, "non_finite"),
        (_measurement([1.0]), None),
    ],
)
def test_measurement_lines_are_checked(measurement: Any, problem: str | None) -> None:
    assert decide.measurement_problem(measurement) == problem


# The promotion transaction on a ledger written event by event (no evaluator run needed).

RESERVATION = {"evaluator_seconds": 10, "pool": "search"}
COMMIT_A, COMMIT_B = "a" * 40, "b" * 40


def _completed(score: float | None) -> dict[str, Any]:
    return {
        "valid": True,
        "checks": {"toy-check": {"status": "pass", "exit_code": 0, "seconds": 0.1, "log_sha256": None}},
        "checks_passed": True,
        "metrics": {},
        "score": score,
        "result_sha256": "0" * 64,
        "measurements_sha256": None,
        "fenced": False,
    }


def seed_campaign(ledger: Ledger, repo: str = "/nonexistent") -> None:
    """A campaign with an established baseline (score 16) and a pinned, evaluated sub-0001 (score 12)."""
    with ledger.transaction("operator", timeout=1) as t:
        init: dict[str, Any] = dict.fromkeys(
            "task_id objective base_commit workspace contract_path contract_sha256 cli_version overlay_revision"
            " overlay_arm".split(),
            "x",
        )
        t.append("campaign_initialized", {**init, "repo": repo, "retro": False}, key="init")
        frozen: dict[str, Any] = dict.fromkeys(
            "profile_name profile_blob profile_sha256 harness_blobs check_names workloads environment host"
            " prompt_version framework_version".split(),
            "x",
        )
        t.append("contract_frozen", {**frozen, "resolved_sha256": "0" * 64}, key="freeze", segment="seg-1")
        opened = {"reason": "initial", "environment_sha256": "0" * 64, "baseline_commit": COMMIT_A}
        t.append("segment_opened", opened, key="segment:seg-1", segment="seg-1")
        t.append(
            "baseline_pinned", {"commit": COMMIT_A, "tree": "t", "ref": "r"}, key="baseline:seg-1", segment="seg-1"
        )
        _request(t, "ev-0001", "baseline", COMMIT_A, None)
        t.append("evaluation_completed", _completed(16), key="done:ev-0001", evaluation="ev-0001")
        established = {"evaluation": "ev-0001", "score": 16, "metrics": {}}
        t.append("baseline_established", established, key="baseline-ok:seg-1", segment="seg-1", evaluation="ev-0001")
        reserved: dict[str, Any] = dict.fromkeys(
            "branch dispatch_key host mode packet worktree token_sha256 session_id".split(), "x"
        )
        reserved.update(parent_commit=COMMIT_A, reservation={"tokens": 1, "seconds": 1})
        t.append("attempt_reserved", reserved, key="k-att", job="job-0001", attempt="att-0001")
        received = {"branch": "b01", "commit": COMMIT_B, "tree": "t", "parent": COMMIT_A, "hypothesis": "h"}
        received.update(dirty_worktree=False, artifacts=[])
        t.append("submission_received", received, key="submit", attempt="att-0001", submission="sub-0001")
        t.append("submission_pinned", {"ref": "r", "commit": COMMIT_B}, key="pin:sub-0001", submission="sub-0001")
        _request(t, "ev-0002", "candidate", COMMIT_B, "sub-0001")
        t.append("evaluation_completed", _completed(12), key="done:ev-0002", evaluation="ev-0002")


def _request(t: Any, evaluation: str, role: str, commit: str, submission: str | None) -> None:
    data = {"role": role, "stage": "development", "commit": commit, "workload": "dev", "backend": "local"}
    data["reservation"] = RESERVATION
    ids = {"segment": "seg-1", "evaluation": evaluation, "submission": submission}
    t.append("evaluation_requested", data, key=f"eval:{evaluation}", **ids)


BASELINE_LEADER = {"submission": None, "commit": COMMIT_A}


def _promote(ledger: Ledger, **options: Any) -> dict[str, Any]:
    verdict = decide.decide_deterministic({"score": 16}, _candidate(12.0), {**RULES, "minimum_gain": 0})
    return decide.record_decision(
        ledger,
        verdict,
        expected_leader=options.get("expected", BASELINE_LEADER),
        evaluation_ids=["ev-0002"],
        round=None,
        timeout=1,
    )


def _decisions(ledger: Ledger) -> list[dict[str, Any]]:
    return [event for event in ledger.read() if event["type"] == "decision_recorded"]


def test_a_promotion_is_recorded_once(ledger: Ledger) -> None:
    seed_campaign(ledger)
    data = _promote(ledger)
    assert (data["decision"], data["kind"], data["new_leader"]) == (
        "dec-0001",
        "promote",
        {"submission": "sub-0001", "commit": COMMIT_B},
    )
    assert _promote(ledger) == data  # a duplicate completion decides nothing new
    assert len(_decisions(ledger)) == 1
    state = fold(ledger.read())
    assert state["leader"] == {
        "submission": "sub-0001",
        "commit": COMMIT_B,
        "score": 12.0,
        "stage": "development",
        "decision": "dec-0001",
    }
    assert state["submissions"]["sub-0001"]["status"] == "decided"
    assert decide.incumbent_dev_score(state) == 12
    assert decide.incumbent_dev_score(fold(ledger.read()[:-2])) == 16


def test_a_moved_leader_is_refused_and_a_forged_promotion_is_corruption(ledger: Ledger) -> None:
    seed_campaign(ledger)
    with pytest.raises(decide.StaleLeaderError):
        _promote(ledger, expected={"submission": "sub-0009", "commit": COMMIT_B})
    assert _decisions(ledger) == []
    forged = {
        "decision": "dec-0001",
        "kind": "promote",
        "rule": "deterministic-v1",
        "expected_leader": {"submission": "sub-0009", "commit": COMMIT_B},
        "new_leader": {"submission": "sub-0001", "commit": COMMIT_B},
        "evaluations": ["ev-0002"],
        "reason": "r",
        "stats": {"score": 1},
    }
    with pytest.raises(LedgerCorruptError, match="expected leader"), ledger.transaction("operator", timeout=1) as t:
        t.append("decision_recorded", forged, key="decide:sub-0001", submission="sub-0001")


@pytest.mark.parametrize(
    ("event", "data", "ids", "fence"),
    [
        ("attempt_fenced", {"reason": "superseded"}, {"key": "fence:att-0001", "attempt": "att-0001"}, "superseded"),
        ("campaign_paused", {"reason": "operator"}, {}, "paused"),
        ("cancel_requested", {"reason": "stop"}, {"key": "cancel"}, "cancelled"),
    ],
)
def test_stale_attempt_evaluation_fenced_from_promotion(
    ledger: Ledger, event: str, data: dict[str, Any], ids: dict[str, Any], fence: str
) -> None:
    seed_campaign(ledger)
    with ledger.transaction("operator", timeout=1) as t:
        t.append(event, data, **ids)
    state = fold(ledger.read())
    if event == "cancel_requested":
        state["intents"]["cancel"] = True  # T08 folds the intent; the fence reads it
        assert decide.fence_reason(state, state["evaluations"]["ev-0002"]) == "cancelled"
        return
    assert _promote(ledger) == {"decision": None, "kind": None, "fenced": fence, "reason": f"fenced: {fence}"}
    assert _decisions(ledger) == []
    assert fold(ledger.read())["leader"]["commit"] == COMMIT_A


def test_fence_reasons_cover_closed_campaigns_rounds_and_fenced_completions(ledger: Ledger) -> None:
    seed_campaign(ledger)
    state = fold(ledger.read())
    record = state["evaluations"]["ev-0002"]
    assert decide.fence_reason(state, record) is None
    state["rounds"]["r001"] = {"status": "closed"}
    assert decide.fence_reason(state, {**record, "round": "r001"}) == "round_closed"
    state["status"] = "closed"
    assert decide.fence_reason(state, record) == "campaign_closed"
    state["status"] = "active"
    record["fenced"] = True
    assert decide._decision_fence(state, ["ev-0002"]) == "fenced"


def test_a_result_from_an_older_segment_is_not_compared(ledger: Ledger) -> None:
    seed_campaign(ledger)
    state = fold(ledger.read())
    assert decide._segment_verdict(state, "ev-0002", RULES) is None  # same segment: the rules decide
    state["segment"] = "seg-2"
    verdict = decide._segment_verdict(state, "ev-0002", RULES)
    assert verdict is not None
    assert (verdict.kind, verdict.reason) == ("reject", "evaluated in seg-1, the current segment is seg-2")


def test_the_leader_ref_follows_the_ledger(ledger: Ledger, toy_repo: Path) -> None:
    head = git(toy_repo, "rev-parse", "HEAD")
    other = git(toy_repo, "commit-tree", git(toy_repo, "rev-parse", "HEAD^{tree}"), "-p", head, "-m", "next")
    state = {"campaign": "c1", "leader": None}
    assert decide.sync_leader_ref(toy_repo, "c1", state) is False
    state["leader"] = {"commit": head}
    assert decide.sync_leader_ref(toy_repo, "c1", state) is True
    assert decide.sync_leader_ref(toy_repo, "c1", state) is False
    state["leader"] = {"commit": other}
    assert decide.sync_leader_ref(toy_repo, "c1", state) is True
    assert git(toy_repo, "rev-parse", "refs/autoresearch/c1/leader") == other


# The decision after an authoritative evaluation, through the CLI on the toy campaign.


def _evaluate(capsys: pytest.CaptureFixture[str], ws: Path, *argv: str) -> tuple[int, dict[str, Any]]:
    return run_cli(capsys, ["--workspace", str(ws), "evaluate", "--campaign", "c-1", *argv])


def _events(ws: Path, kind: str) -> list[dict[str, Any]]:
    return [event for event in Ledger(ws / "campaigns/c-1/events.jsonl", "c-1").read() if event["type"] == kind]


def test_promotion_duplicate_repeat_and_a_fenced_stale_attempt(
    capsys: pytest.CaptureFixture[str], opened: Opened, monkeypatch: pytest.MonkeyPatch
) -> None:
    head = commit(opened.worktree, {"src/value.txt": "1\n"})
    assert submit(capsys, opened, monkeypatch)[0] == 0

    def moved(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise decide.StaleLeaderError("decide:sub-0001")

    with monkeypatch.context() as patch:
        patch.setattr(decide, "record_decision", moved)  # the leader moves under every verdict
        code, payload = _evaluate(capsys, opened.ws, "--submission", "sub-0001")
    assert (code, payload["decision"]["reason"]) == (0, "the leader kept moving; decide again")
    code, payload = _evaluate(capsys, opened.ws, "--submission", "sub-0001")
    assert (code, payload["score"]) == (0, 12)
    assert payload["decision"] == {
        "decision": "dec-0001",
        "kind": "promote",
        "reason": "gain 4 clears the minimum",
        "evaluations": ["ev-0002"],
    }
    assert git(opened.repo, "rev-parse", "refs/autoresearch/c-1/leader") == head
    assert _evaluate(capsys, opened.ws, "--submission", "sub-0001")[1]["decision"] == payload["decision"]
    assert len(_events(opened.ws, "decision_recorded")) == 1
    assert [event["data"]["target"] for event in _events(opened.ws, "usage_reconciled")].count("ev-0002") == 1
    code, repeat = _evaluate(capsys, opened.ws, "--repeat", "ev-0002")
    assert (code, repeat["evaluation"], repeat["decision"]["kind"]) == (0, "ev-0003", "inconclusive")
    assert repeat["decision"]["reason"] == "repeat agrees; leader unchanged"
    assert _evaluate(capsys, opened.ws, "--repeat", "ev-0042")[1]["error"]["code"] == "usage"
    monkeypatch.chdir(opened.repo)
    run_cli(capsys, ["--workspace", str(opened.ws), "attempt", "--campaign", "c-1", "--close", "att-0001"])
    second = open_attempt(capsys, opened.ws)
    stale = Opened(opened.ws, opened.repo, second, worker_env(second))
    commit(stale.worktree, {"src/value.txt": ""})
    assert submit(capsys, stale, monkeypatch)[0] == 0
    ledger = Ledger(opened.ws / "campaigns/c-1/events.jsonl", "c-1")
    with ledger.transaction("operator", timeout=1) as t:
        t.append("attempt_fenced", {"reason": "superseded"}, key="fence:att-0002", attempt="att-0002")
    code, fenced = _evaluate(capsys, opened.ws, "--submission", "sub-0002")
    assert (code, fenced["score"], fenced["decision"]["reason"]) == (0, 10, "fenced: superseded")
    assert _events(opened.ws, "evaluation_completed")[-1]["data"]["fence_reason"] == "superseded"
    status = run_cli(capsys, ["--workspace", str(opened.ws), "status", "--campaign", "c-1"])[1]
    assert (status["leader"]["submission"], status["leader"]["score"]) == ("sub-0001", 12)


def test_repeat_disagreement_pauses_profile(
    capsys: pytest.CaptureFixture[str],
    toy_repo: Path,
    ws: Path,
    tmp_path: Path,
    host_probe: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A baseline repeat that disagrees pauses the profile; the final held-out run then reports both scores
    once per final set."""
    import autoresearch_evaluate

    profile = toy_repo / ".autoresearch/profiles/bundle-bytes-v1.yaml"
    text = profile.read_text(encoding="utf-8").replace(
        "  search: {name: dev, path: traces/dev.jsonl}\n",
        "  search: {name: dev, path: traces/dev.jsonl}\n  final: {name: sealed, path: traces/sealed.jsonl}\n",
    )
    profile.write_text(text + "determinism: {baseline_repeats: 2}\n", encoding="utf-8")
    git(toy_repo, "commit", "-q", "-am", "final workload and repeats")
    original = autoresearch_evaluate.result_document

    def drifting(job: Any, *args: Any) -> dict[str, Any]:
        document = original(job, *args)
        if job.record["role"] == "repeat":
            document["score"] += 1  # the evaluator is not deterministic
        return document

    monkeypatch.setattr(autoresearch_evaluate, "result_document", drifting)
    payload = init_campaign(capsys, ws, toy_repo, tmp_path)
    assert payload["baseline"]["status"] == "established"
    (decision,) = _events(ws, "decision_recorded")
    assert (decision["data"]["kind"], decision["data"]["rule"]) == ("pause_profile", "repeat-check-v1")
    assert decision["data"]["stats"]["repeat"]["score"] == 17
    assert _events(ws, "campaign_paused")[-1]["data"]["reason"] == "evaluator_drift"
    code, final = _evaluate(capsys, ws, "--final")
    assert (code, final["valid"], final["evaluation"]) == (0, True, "ev-0003")
    head = git(toy_repo, "rev-parse", "HEAD")
    assert final["final"] == {"leader": {"commit": head, "score": 16}, "baseline": {"commit": head, "score": 16}}
    assert _events(ws, "evaluation_completed")[-1]["data"]["final"]["baseline"]["score"] == 16
    code, refused = _evaluate(capsys, ws, "--final")
    assert (code, refused["error"]["code"]) == (3, "final_used")

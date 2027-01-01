"""Rounds of the fresh-starts and fork policies (sections 5.5 and 6.9): cutoff with missing and late
submissions, deterministic ranking with its stable tie break, the incumbent kept, the noisy finalist,
a late completion after the round closed, and a fork campaign run end to end through the pool."""

from __future__ import annotations

import json
import os
import signal
from datetime import timedelta
from pathlib import Path
from typing import Any

import autoresearch_rounds as rounds
import pytest
from autoresearch_cli import Context
from autoresearch_decide import PAIRED, ROUND_RANK, Verdict
from autoresearch_errors import RefusedError
from autoresearch_ledger import Ledger
from autoresearch_procs import group_alive
from autoresearch_schedule import Phase
from autoresearch_state import fold

from .conftest import (
    Clock,
    FakeBackend,
    FakeHosts,
    Opened,
    commit,
    init_contract,
    open_attempt,
    run_cli,
    submit,
    worker_env,
)

FRESH = """\
task_id: bundle-size
objective: Reduce packaged bytes while preserving behavior.
mutable_paths: [src/]
evaluation: {{profile: {profile}}}
budget: {{max_trials: 6, maximum_active_workers: 3}}
search: {{policy: fresh-starts, fresh_starts: {{width: 3}}}}
"""
PHASE = Phase("round", 1.0, 3, 0.3333, "baseline")


def _events(ws: Path) -> list[dict[str, Any]]:
    return Ledger(ws / "campaigns/c-1/events.jsonl", "c-1").read()


def _of(ws: Path, kind: str) -> list[dict[str, Any]]:
    return [event for event in _events(ws) if event["type"] == kind]


def _state(ws: Path) -> dict[str, Any]:
    return fold(_events(ws), "c-1")


def _branch(capsys: pytest.CaptureFixture[str], ws: Path, repo: Path, branch: str) -> Opened:
    attempt = open_attempt(capsys, ws, "--branch", branch)
    return Opened(ws, repo, attempt, worker_env(attempt))


def _submit(capsys, opened: Opened, monkeypatch: pytest.MonkeyPatch, value: str) -> tuple[int, dict[str, Any]]:
    commit(opened.worktree, {"src/value.txt": value})
    return submit(capsys, opened, monkeypatch)


def _round(capsys, toy_repo: Path, ws: Path, tmp_path: Path, clock: Clock, env: dict | None = None) -> Context:
    ctx = Context(workspace=ws, env=env or {}, now=clock)
    opened = rounds.open_round(ctx, "c-1", PHASE, index=0)
    assert opened["round"] == "r001" and opened["branches"] == ["b02", "b03", "b04"]
    assert opened["allocation"]["trials"] == 2 and opened["kind"] == "fresh_starts"
    return ctx


def test_fresh_starts_round_cutoff_missing_late_and_stable_tie_break(
    capsys: pytest.CaptureFixture[str],
    toy_repo: Path,
    ws: Path,
    tmp_path: Path,
    host_probe: None,
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    init_contract(capsys, ws, toy_repo, tmp_path, FRESH.format(profile="bundle-bytes-v1"))
    ctx = _round(capsys, toy_repo, ws, tmp_path, clock)
    baseline = _state(ws)["baseline"]["commit"]
    b03, b02, b04 = (_branch(capsys, ws, toy_repo, name) for name in ("b03", "b02", "b04"))
    assert {b02.attempt["parent_commit"], b03.attempt["parent_commit"]} == {baseline}
    # b03 submits first: equal gains (16 -> 12) are broken by submission order, not branch order.
    assert _submit(capsys, b03, monkeypatch, "1\n")[0] == 0
    assert _submit(capsys, b02, monkeypatch, "2\n")[0] == 0
    commit(b04.worktree, {"src/value.txt": "3\n"})
    state = _state(ws)
    assert rounds.round_due(state, "r001", clock()) == "none"  # b04 is still live
    assert rounds.round_due(state, "r001", clock() + timedelta(days=1)) == "cutoff"
    cut = rounds.cutoff(ctx, "c-1", "r001")
    assert (cut["admitted"], cut["missing_branches"]) == (["sub-0001", "sub-0002"], ["b04"])
    # Every live attempt of the round is fenced; interactive ones are ended there and then.
    assert cut["fenced_attempts"] == ["att-0001", "att-0002", "att-0003"]
    assert rounds.cutoff(ctx, "c-1", "r001")["admitted"] == ["sub-0001", "sub-0002"]  # once
    # b04's worker submits after the cutoff: recorded and rejected as late, never evaluated.
    code, late = submit(capsys, b04, monkeypatch, "--commit", "no-such-rev")
    assert (code, late["error"]["code"]) == (5, "not_a_commit")
    code, late = submit(capsys, b04, monkeypatch)
    assert (code, late["error"]["code"]) == (5, "round_closed")
    assert rounds.round_due(_state(ws), "r001", clock()) == "close"
    closed = rounds.close_round(ctx, "c-1", "r001")
    assert (closed["kind"], closed["late_submissions"], closed["unconfirmed"]) == ("promote", ["sub-0003"], [])
    decision = _of(ws, "decision_recorded")[-1]
    assert decision["data"]["rule"] == ROUND_RANK and decision["round"] == "r001"
    assert not any(event["data"]["fenced"] for event in _of(ws, "evaluation_completed"))  # admitted, not late
    assert decision["data"]["stats"]["ranked"] == ["sub-0001", "sub-0002"]
    state = _state(ws)
    assert state["leader"]["submission"] == "sub-0001"
    assert state["rounds"]["r001"]["status"] == "closed"
    assert {state["branches"][name]["status"] for name in ("b02", "b03", "b04")} == {"closed"}
    assert state["submissions"]["sub-0002"]["ref"] is not None  # the losing submission stays pinned
    assert rounds.close_round(ctx, "c-1", "r001")["decision"] == decision["data"]["decision"]
    assert rounds.round_due(state, "r001", clock()) == "none"


def test_incumbent_is_retained_when_no_finalist_qualifies(
    capsys: pytest.CaptureFixture[str],
    toy_repo: Path,
    ws: Path,
    tmp_path: Path,
    host_probe: None,
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
    crash_at: Any,
) -> None:
    import autoresearch_evaluate
    from autoresearch_errors import BudgetError

    from .conftest import SimulatedCrash

    init_contract(capsys, ws, toy_repo, tmp_path, FRESH.format(profile="bundle-bytes-v1"))
    ctx = _round(capsys, toy_repo, ws, tmp_path, clock)
    for name in ("b02", "b03"):
        assert _submit(capsys, _branch(capsys, ws, toy_repo, name), monkeypatch, "123456789\n")[0] == 0
    # b04's submission is received but its pin never lands before the cutoff (the worker died there).
    crash_at("after_pin")
    with pytest.raises(SimulatedCrash):
        _submit(capsys, _branch(capsys, ws, toy_repo, "b04"), monkeypatch, "1\n")
    capsys.readouterr()
    crash_at("none")
    leader = _state(ws)["leader"]
    request = autoresearch_evaluate.request_candidate

    def refuse_second(ctx: Context, campaign: str, submission: str) -> str:
        if submission == "sub-0002":
            raise BudgetError("admission_refused", "the evaluator budget is spent", {"limit": "evaluator"})
        return request(ctx, campaign, submission)

    monkeypatch.setattr(autoresearch_evaluate, "request_candidate", refuse_second)
    cut = rounds.cutoff(ctx, "c-1", "r001")
    assert (cut["admitted"], cut["missing_branches"]) == (["sub-0001", "sub-0002"], ["b04"])
    assert cut["evaluations"] == ["ev-0002"]
    closed = rounds.close_round(ctx, "c-1", "r001")
    assert closed["kind"] == "round_closed_no_promotion"
    assert closed["reason"] == "no verified candidate clears the minimum gain; incumbent kept"
    assert (closed["unconfirmed"], closed["late_submissions"]) == (["sub-0002"], ["sub-0003"])
    assert _state(ws)["leader"] == leader
    with pytest.raises(RefusedError, match="cannot open a round"):
        _refuse_open(ctx, ws)


def _refuse_open(ctx: Context, ws: Path) -> None:
    with Ledger(ws / "campaigns/c-1/events.jsonl", "c-1").transaction("operator") as transaction:
        transaction.append("pause_requested", {"scope": "campaign", "reason": "operator"})
        transaction.append("campaign_paused", {"reason": "operator"})
    rounds.open_round(ctx, "c-1", PHASE, index=1)


def test_a_moved_leader_keeps_the_incumbent_and_a_paused_campaign_decides_nothing() -> None:
    state = {
        "status": "active",
        "leader": {"submission": "sub-0009", "commit": "c9"},
        "rounds": {"r001": {"expected_leader": {"submission": None, "commit": "c0"}}},
    }
    verdict = Verdict("promote", "sub-0001", ROUND_RANK, "best", {"score": 1})
    decided, expected = rounds.round_decision(state, "r001", verdict)
    assert decided is not None and (decided.kind, decided.reason) == ("round_closed_no_promotion", "leader_moved")
    assert expected == {"submission": "sub-0009", "commit": "c9"}
    assert rounds.round_decision({**state, "status": "paused"}, "r001", verdict) == (None, {})
    state["rounds"]["r001"]["expected_leader"] = {"submission": "sub-0009", "commit": "c9"}
    assert rounds.round_decision(state, "r001", verdict) == (verdict, state["leader"])


def _candidate(submission: str, score: float | None, *, valid: bool = True) -> dict[str, Any]:
    return {
        "submission": submission,
        "evaluation": f"ev-{submission[-4:]}",
        "valid": valid,
        "checks_passed": True,
        "score": score,
    }


def test_noisy_round_confirms_exactly_one_finalist(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import autoresearch_confirm
    import autoresearch_decide

    ctx = Context(workspace=tmp_path, env={})
    state = {"leader": {"submission": None}, "baseline": {"score": 100.0}, "submissions": {}}
    candidates = [
        _candidate("sub-0003", 90.0),
        _candidate("sub-0002", 90.0),
        _candidate("sub-0001", 1.0, valid=False),
        _candidate("sub-0004", 120.0),
    ]
    chosen = rounds.finalist(state, candidates, "lower")
    assert chosen is not None and chosen["submission"] == "sub-0002"  # tie: submission order
    confirmed: list[str] = []

    def confirm(ctx: Any, campaign: str, submission: str) -> tuple[str, dict[str, Any]]:
        confirmed.append(submission)
        return "ev-0009", {
            "evaluations": {"ev-0009": {"submission": submission, "status": "completed", "score": 88.0, "paired": {}}}
        }

    monkeypatch.setattr(autoresearch_confirm, "confirm_finalist", confirm)
    rules = {"direction": "lower"}
    promote = Verdict("promote", "sub-0002", PAIRED, "lower bound clears", {"score": 88.0})
    monkeypatch.setattr(autoresearch_decide, "decide_paired", lambda candidate, rules: promote)
    verdict, evaluations = rounds.paired_verdict(ctx, "c-1", state, candidates, rules)
    assert (verdict.kind, verdict.submission, verdict.rule) == ("promote", "sub-0002", PAIRED)
    assert confirmed == ["sub-0002"] and evaluations[-1] == "ev-0009"
    weak = Verdict("inconclusive", "sub-0002", PAIRED, "lower bound below the minimum", {})
    monkeypatch.setattr(autoresearch_decide, "decide_paired", lambda candidate, rules: weak)
    verdict, _ = rounds.paired_verdict(ctx, "c-1", state, candidates, rules)
    assert verdict.kind == "round_closed_no_promotion" and verdict.stats["finalist"] == "sub-0002"
    verdict, _ = rounds.paired_verdict(ctx, "c-1", state, candidates[2:3], rules)
    assert verdict.kind == "round_closed_no_promotion" and confirmed == ["sub-0002", "sub-0002"]


def test_noisy_close_goes_through_the_paired_verdict(
    capsys: pytest.CaptureFixture[str],
    toy_repo: Path,
    ws: Path,
    tmp_path: Path,
    host_probe: None,
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import autoresearch_decide

    init_contract(capsys, ws, toy_repo, tmp_path, FRESH.format(profile="bundle-bytes-v1"))
    ctx = _round(capsys, toy_repo, ws, tmp_path, clock)
    assert _submit(capsys, _branch(capsys, ws, toy_repo, "b02"), monkeypatch, "1\n")[0] == 0
    rounds.cutoff(ctx, "c-1", "r001")
    rules = autoresearch_decide.rules_of
    monkeypatch.setattr(autoresearch_decide, "rules_of", lambda resolved: {**rules(resolved), "mode": "paired-latency"})
    seen: list = []
    verdict = Verdict("promote", "sub-0001", PAIRED, "confirmed", {"score": 11.0})
    monkeypatch.setattr(rounds, "paired_verdict", lambda *args: seen.append(args[3]) or (verdict, ["ev-0002"]))
    closed = rounds.close_round(ctx, "c-1", "r001")
    assert closed["kind"] == "promote" and [item["submission"] for item in seen[0]] == ["sub-0001"]
    leader = _state(ws)["leader"]
    assert (leader["submission"], leader["stage"], leader["score"]) == ("sub-0001", "confirmation", 11.0)


def test_late_completion_after_round_close_is_recorded_but_excluded(
    capsys: pytest.CaptureFixture[str],
    toy_repo: Path,
    ws: Path,
    tmp_path: Path,
    host_probe: None,
    clock: Clock,
    fake_backend: FakeBackend,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_backend.plan(result={"metrics": {"bytes": 16}})
    contract = tmp_path / "campaign.yaml"
    contract.write_text(FRESH.format(profile="remote-v1"), encoding="utf-8")
    argv = [
        "--workspace",
        str(ws),
        "init",
        "--contract",
        str(contract),
        "--repo",
        str(toy_repo),
        "--campaign-id",
        "c-1",
    ]
    assert run_cli(capsys, argv, fake_backend.env())[0] == 0
    assert run_cli(capsys, ["--workspace", str(ws), "poll"], fake_backend.env())[0] == 0
    assert _state(ws)["status"] == "active"
    ctx = _round(capsys, toy_repo, ws, tmp_path, clock, fake_backend.env())
    assert _submit(capsys, _branch(capsys, ws, toy_repo, "b02"), monkeypatch, "1\n")[0] == 0
    fake_backend.plan(states=["running"], result={"metrics": {"bytes": 1}})
    cut = rounds.cutoff(ctx, "c-1", "r001")
    assert cut["evaluations"] == ["ev-0002"] and cut["missing_branches"] == ["b03", "b04"]
    state = _state(ws)
    assert state["evaluations"]["ev-0002"]["round"] == "r001"
    assert rounds.round_due(state, "r001", clock()) == "none"  # the result deadline is an hour away
    clock.advance(2 * 3600)
    assert rounds.round_due(_state(ws), "r001", clock()) == "close"
    closed = rounds.close_round(ctx, "c-1", "r001")
    assert (closed["kind"], closed["unconfirmed"]) == ("round_closed_no_promotion", ["ev-0002"])
    jobs = json.loads((fake_backend.state / "jobs.json").read_text())
    for job in jobs.values():
        job["states"] = ["succeeded"]
    (fake_backend.state / "jobs.json").write_text(json.dumps(jobs))
    monkeypatch.chdir(tmp_path)  # the round's worktrees are gone
    code, polled = run_cli(capsys, ["--workspace", str(ws), "poll", "--campaign", "c-1"], fake_backend.env())
    assert code == 0 and polled["decisions"] == []
    completed = [event for event in _of(ws, "evaluation_completed") if event["evaluation"] == "ev-0002"]
    assert completed[0]["data"]["fenced"] is True and completed[0]["data"]["fence_reason"] == "round_closed"
    usage = [event for event in _of(ws, "usage_reconciled") if event["data"]["target"] == "ev-0002"]
    assert usage[0]["data"]["charged"]["evaluator_seconds"] == 3  # the late run's actual cost is kept
    assert _state(ws)["leader"]["submission"] is None


FORK = """\
task_id: bundle-size
objective: Reduce packaged bytes while preserving behavior.
mutable_paths: [src/]
required_checks: []
evaluation: {profile: bundle-bytes-v1}
budget: {max_trials: 4, per_attempt_tokens: 100, model_token_cap: 1000, maximum_active_workers: 2}
search: {policy: fork, fork: {preset: local-pilot}}
host: {name: claude, timeout_minutes: 1, kill_grace_seconds: 0.1}
"""
SMALLER = [{"write": {"src/value.txt": "1\n"}}, {"commit": "shrink"}, {"submit": "a shorter value"}]
CRASH = [{"usage": False}, {"exit": 3}]
EMPTY = [{"write": {"src/value.txt": ""}}, {"commit": "empty"}, {"submit": "no value"}]


def test_fork_campaign_runs_trunk_round_and_continues_from_the_winner(
    capsys: pytest.CaptureFixture[str],
    toy_repo: Path,
    ws: Path,
    tmp_path: Path,
    host_probe: None,
    fake_hosts: FakeHosts,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import shutil
    import sys

    import autoresearch_pool

    # Kept under 2 s: no required checks (FORK), exits are noticed sooner, one round branch submits,
    # the trunk's second attempt crashes without a commit, and the worker's launcher finds only this
    # interpreter to probe.
    monkeypatch.setattr(autoresearch_pool, "POLL_SECONDS", 0.01)
    python = tmp_path / "python-bin"
    python.mkdir()
    (python / "python3").symlink_to(sys.executable)
    git_dir = str(Path(shutil.which("git") or "/usr/bin/git").parent)
    env = {**fake_hosts.env(), "PATH": os.pathsep.join([str(fake_hosts.bin), str(python), git_dir, "/usr/bin", "/bin"])}
    init_contract(capsys, ws, toy_repo, tmp_path, FORK)
    fake_hosts.plan(SMALLER, CRASH, EMPTY, CRASH)
    code, payload = run_cli(capsys, ["--workspace", str(ws), "run", "--campaign", "c-1"], env)
    assert code == 0, payload
    assert payload["stop_reason"] == "budget_exhausted"
    state = _state(ws)
    opened = _of(ws, "round_opened")
    assert len(opened) == 1 and opened[0]["data"]["phase"] == 1 and opened[0]["data"]["branches"] == ["b02", "b03"]
    trunk_winner = state["submissions"]["sub-0001"]["commit"]
    assert opened[0]["data"]["parent_commit"] == trunk_winner  # the fork starts from the frozen leader
    reserved = _of(ws, "attempt_reserved")
    assert [event["round"] for event in reserved] == [None, None, "r001", "r001"]
    assert reserved[2]["data"]["dispatch_key"].startswith("c-1:r001:")
    prompts = [(ws / f"campaigns/c-1/attempts/att-000{n}/prompt.md").read_text() for n in (3, 4)]
    assert prompts[0] == prompts[1] and "round r001" in prompts[0]
    started = [event["sequence"] for event in _events(ws) if event["type"] == "attempt_started"][2:]
    ended = [event["sequence"] for event in _of(ws, "attempt_ended") if event["attempt"] in ("att-0003", "att-0004")]
    assert max(started) < min(ended)  # the two round branches ran at once
    decision = _of(ws, "decision_recorded")[-1]["data"]
    assert (decision["kind"], decision["rule"]) == ("promote", ROUND_RANK)
    assert state["leader"]["score"] == 10 and state["leader"]["submission"] == decision["new_leader"]["submission"]
    assert state["branches"]["b01"]["tip"] == state["leader"]["commit"]  # the trunk continues from the winner
    assert [item["round"] for item in payload["rounds"]] == ["r001", "r001", "r001"]


RUN = """\
task_id: bundle-size
objective: Reduce packaged bytes while preserving behavior.
mutable_paths: [src/]
evaluation: {{profile: bundle-bytes-v1}}
budget: {{{budget}}}
search: {{policy: {policy}, max_consecutive_branch_failures: 1, fresh_starts: {{width: 2}}}}
host: {{name: claude, timeout_minutes: 1, kill_grace_seconds: 0.1}}
"""


@pytest.mark.parametrize(
    ("budget", "policy", "argv", "stop"),
    [
        ("per_attempt_tokens: 100, model_token_cap: 150", "fresh-starts", [], "budget_exhausted"),
        (
            "per_attempt_tokens: 100, model_token_cap: 400, maximum_active_workers: 2",
            "fresh-starts",
            [],
            "policy_complete",
        ),
        ("max_trials: 4", "fork", [], "paused"),
        ("max_trials: 4", "fresh-starts", ["--max-attempts", "1"], "max_attempts"),
    ],
)
def test_round_policies_stop_for_their_reasons_without_a_host(
    capsys: pytest.CaptureFixture[str],
    toy_repo: Path,
    ws: Path,
    tmp_path: Path,
    host_probe: None,
    budget: str,
    policy: str,
    argv: list[str],
    stop: str,
) -> None:
    init_contract(capsys, ws, toy_repo, tmp_path, RUN.format(budget=budget, policy=policy))
    env = {"PATH": str(tmp_path / "empty")}
    code, payload = run_cli(capsys, ["--workspace", str(ws), "run", "--campaign", "c-1", *argv], env)
    assert (code, payload["stop_reason"]) == (0, stop), payload
    assert {item.get("error") for item in payload["attempts"]} == {"host_missing"}
    state = _state(ws)
    if policy == "fresh-starts" and stop != "max_attempts":
        assert state["rounds"]["r001"]["status"] == "closed" and state["leader"]["submission"] is None
        assert state["rounds"]["r001"]["missing"] == ["b02", "b03"]
    if stop == "paused":
        assert state["branches"]["b01"]["status"] == "paused" and state["rounds"] == {}


def test_a_round_policy_waits_for_its_baseline(
    capsys: pytest.CaptureFixture[str], toy_repo: Path, ws: Path, tmp_path: Path, host_probe: None
) -> None:
    text = RUN.format(budget="max_trials: 2", policy="fork")
    init_contract(capsys, ws, toy_repo, tmp_path, text, "--no-baseline")
    code, payload = run_cli(capsys, ["--workspace", str(ws), "run", "--campaign", "c-1"])
    assert (code, payload["stop_reason"], payload["refused"]) == (0, "idle", {"code": "baseline_pending"})


def test_a_paused_campaign_closes_its_round_without_a_decision(
    capsys: pytest.CaptureFixture[str], toy_repo: Path, ws: Path, tmp_path: Path, host_probe: None, clock: Clock
) -> None:
    init_contract(capsys, ws, toy_repo, tmp_path, FRESH.format(profile="bundle-bytes-v1"))
    ctx = _round(capsys, toy_repo, ws, tmp_path, clock)
    with Ledger(ws / "campaigns/c-1/events.jsonl", "c-1").transaction("operator") as transaction:
        transaction.append("campaign_paused", {"reason": "operator"})
    assert rounds.cutoff(ctx, "c-1", "r001")["missing_branches"] == ["b02", "b03", "b04"]
    closed = rounds.close_round(ctx, "c-1", "r001")
    assert (closed["decision"], closed["kind"]) == (None, None)
    assert _state(ws)["rounds"]["r001"]["status"] == "closed" and _of(ws, "decision_recorded") == []


LIVE = """\
task_id: bundle-size
objective: Reduce packaged bytes while preserving behavior.
mutable_paths: [src/]
evaluation: {profile: bundle-bytes-v1}
budget: {max_trials: 2, maximum_active_workers: 3}
search: {policy: fresh-starts, fresh_starts: {width: 2}}
host: {name: claude, timeout_minutes: 1, kill_grace_seconds: 0.1}
"""


def test_cutoff_fences_and_kills_live_branches_and_charges_them(
    capsys: pytest.CaptureFixture[str],
    toy_repo: Path,
    ws: Path,
    tmp_path: Path,
    host_probe: None,
    fake_hosts: FakeHosts,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    init_contract(capsys, ws, toy_repo, tmp_path, LIVE)
    fake_hosts.plan([*EMPTY, {"sleep": 30}])
    due = rounds.round_due

    def cutoff_once_both_submitted(state: dict[str, Any], round_id: str, now: Any) -> str:
        record = state["rounds"][round_id]
        pinned = {item["branch"] for item in state["submissions"].values() if item["ref"]}
        if record["status"] == "open" and rounds.live_in_round(state, round_id) and pinned >= set(record["branches"]):
            return "cutoff"  # the cutoff time arrives while both hosts still run
        return due(state, round_id, now)

    monkeypatch.setattr(rounds, "round_due", cutoff_once_both_submitted)
    code, payload = run_cli(capsys, ["--workspace", str(ws), "run", "--campaign", "c-1"], fake_hosts.env())
    assert code == 0, payload
    fenced = {event["attempt"]: event["data"]["reason"] for event in _of(ws, "attempt_fenced")}
    assert fenced == {"att-0001": "round_cutoff", "att-0002": "round_cutoff"}
    ended = {event["attempt"]: event["data"]["outcome"] for event in _of(ws, "attempt_ended")}
    assert ended == {"att-0001": "cancelled", "att-0002": "cancelled"}
    charged = [event["data"]["target"] for event in _of(ws, "usage_reconciled")]
    assert charged.count("att-0001") == charged.count("att-0002") == 1  # killed attempts are charged once
    leader = _state(ws)["leader"]
    assert (leader["submission"], leader["score"]) == ("sub-0001", 10)


def test_pause_waits_for_live_branches_and_cancel_kills_them(
    capsys: pytest.CaptureFixture[str],
    toy_repo: Path,
    ws: Path,
    tmp_path: Path,
    host_probe: None,
    fake_hosts: FakeHosts,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    init_contract(capsys, ws, toy_repo, tmp_path, LIVE)
    fake_hosts.plan([{"sleep": 30}])
    read = rounds._read
    seen = {"pause": 0}

    def intervene(ledger: Ledger) -> dict[str, Any]:
        state = read(ledger)
        live = [item for item in state["attempts"].values() if item["pid"] and item["status"] != "ended"]
        if live and not state["intents"]["pause"]:
            with ledger.transaction("operator") as transaction:
                transaction.append("pause_requested", {"scope": "campaign", "reason": "operator"})
        elif live and not state["intents"]["cancel"]:
            seen["pause"] += 1
            if seen["pause"] == 3:  # the runner waited for its live work instead of stopping
                with ledger.transaction("operator") as transaction:
                    transaction.append("cancel_requested", {"reason": "operator"}, key="cancel")
        return read(ledger)

    monkeypatch.setattr(rounds, "_read", intervene)
    code, payload = run_cli(capsys, ["--workspace", str(ws), "run", "--campaign", "c-1"], fake_hosts.env())
    assert (code, payload["stop_reason"], payload["status"]) == (0, "cancelled", "cancelled")
    assert {event["data"]["outcome"] for event in _of(ws, "attempt_ended")} == {"cancelled"}


def test_a_hang_up_stops_the_pool_and_ends_every_live_branch(
    capsys: pytest.CaptureFixture[str],
    toy_repo: Path,
    ws: Path,
    tmp_path: Path,
    host_probe: None,
    fake_hosts: FakeHosts,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    init_contract(capsys, ws, toy_repo, tmp_path, LIVE)
    fake_hosts.plan([{"sleep": 30}])
    read = rounds._read
    sent: list[int] = []

    def hang_up_once_both_run(ledger: Ledger) -> dict[str, Any]:
        state = read(ledger)
        live = [item for item in state["attempts"].values() if item["pid"] and item["status"] != "ended"]
        if len(live) == 2 and not sent:
            sent.append(signal.SIGHUP)
            os.kill(os.getpid(), signal.SIGHUP)  # the terminal that started `run` went away
        return state

    def unhandled(number: int, frame: Any) -> None:
        raise RuntimeError("run installed no handler")

    monkeypatch.setattr(rounds, "_read", hang_up_once_both_run)
    previous = signal.signal(signal.SIGHUP, unhandled)
    try:
        code, payload = run_cli(capsys, ["--workspace", str(ws), "run", "--campaign", "c-1"], fake_hosts.env())
    finally:
        signal.signal(signal.SIGHUP, previous)
        for record in _state(ws)["attempts"].values():
            if record["pgid"] and group_alive(record["pgid"]):
                os.killpg(record["pgid"], signal.SIGKILL)
    assert (code, payload["error"]["code"]) == (128 + signal.SIGHUP, "interrupted")
    attempts = _state(ws)["attempts"]
    assert sorted(attempts) == ["att-0001", "att-0002"]
    assert {name: record["outcome"] for name, record in attempts.items()} == dict.fromkeys(attempts, "cancelled")
    assert not any(group_alive(record["pgid"]) for record in attempts.values())
    charged = [event["data"]["target"] for event in _of(ws, "usage_reconciled")]
    assert charged.count("att-0001") == charged.count("att-0002") == 1


def test_a_trunk_attempt_refused_admission_stops_idle(
    capsys: pytest.CaptureFixture[str], toy_repo: Path, ws: Path, tmp_path: Path, host_probe: None
) -> None:
    init_contract(capsys, ws, toy_repo, tmp_path, RUN.format(budget="max_trials: 4", policy="fork"))
    assert run_cli(capsys, ["--workspace", str(ws), "attempt", "--campaign", "c-1"])[0] == 0  # holds the slot
    code, payload = run_cli(capsys, ["--workspace", str(ws), "run", "--campaign", "c-1"])
    assert (code, payload["stop_reason"], payload["refused"]["limit"]) == (0, "idle", "workers")

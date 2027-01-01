"""The generic command backend (sections 5.4 and 6.8) against a fake backend script: the evaluation id
as idempotency key, reconcile before resubmit, unknown launches holding their reservation, `poll`,
duplicate and late completions, and cancellation that waits for the backend."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from autoresearch_cli import Context
from autoresearch_errors import ExternalError
from autoresearch_ledger import Ledger
from autoresearch_state import fold

from .conftest import CAMPAIGN_CONTRACT, FakeBackend, Opened, commit, open_attempt, run_cli, submit, worker_env

REMOTE_CONTRACT = CAMPAIGN_CONTRACT.replace("bundle-bytes-v1", "remote-v1")


def _events(ws: Path) -> list[dict[str, Any]]:
    return Ledger(ws / "campaigns/c-1/events.jsonl", "c-1").read()


def _of(ws: Path, kind: str) -> list[dict[str, Any]]:
    return [event for event in _events(ws) if event["type"] == kind]


def _state(ws: Path) -> dict[str, Any]:
    return fold(_events(ws), "c-1")


def _cli(capsys: pytest.CaptureFixture[str], ws: Path, backend: FakeBackend, *argv: str) -> tuple[int, Any]:
    return run_cli(capsys, ["--workspace", str(ws), *argv], backend.env())


def _poll(capsys: pytest.CaptureFixture[str], ws: Path, backend: FakeBackend, *argv: str) -> dict[str, Any]:
    code, payload = _cli(capsys, ws, backend, "poll", *argv)
    assert (code, payload.pop("ok"), payload.pop("command")) == (0, True, "poll"), payload
    return payload


def _baselined(
    capsys: pytest.CaptureFixture[str], toy_repo: Path, ws: Path, tmp_path: Path, backend: FakeBackend
) -> None:
    """Campaign c-1 on the command backend, its baseline (score 16) established by `poll`."""
    contract = tmp_path / "campaign.yaml"
    contract.write_text(REMOTE_CONTRACT, encoding="utf-8")
    argv = ["init", "--contract", str(contract), "--repo", str(toy_repo), "--campaign-id", "c-1"]
    backend.plan(result={"metrics": {"bytes": 16}})
    code, payload = _cli(capsys, ws, backend, *argv)
    assert code == 0, payload
    assert payload["baseline"] == {"evaluation": "ev-0001", "valid": None, "score": None, "status": "submitted"}
    assert _poll(capsys, ws, backend)["advanced"] == [
        {"campaign": "c-1", "evaluation": "ev-0001", "from": "submitted", "to": "completed"}
    ]
    assert (_state(ws)["status"], _state(ws)["leader"]["score"]) == ("active", 16)
    backend.plan()


def _remote(
    capsys: pytest.CaptureFixture[str], toy_repo: Path, ws: Path, tmp_path: Path, backend: FakeBackend, monkeypatch
) -> None:
    """The baselined campaign with sub-0001 pinned by an interactive attempt."""
    _baselined(capsys, toy_repo, ws, tmp_path, backend)
    attempt = open_attempt(capsys, ws)
    opened = Opened(ws, toy_repo, attempt, worker_env(attempt))
    commit(opened.worktree, {"src/value.txt": "1\n"})
    assert submit(capsys, opened, monkeypatch)[0] == 0
    monkeypatch.chdir(tmp_path)


@pytest.fixture
def remote(
    capsys: pytest.CaptureFixture[str],
    toy_repo: Path,
    ws: Path,
    tmp_path: Path,
    host_probe: None,
    fake_backend: FakeBackend,
    monkeypatch: pytest.MonkeyPatch,
) -> FakeBackend:
    _remote(capsys, toy_repo, ws, tmp_path, fake_backend, monkeypatch)
    return fake_backend


@pytest.fixture
def baselined(
    capsys: pytest.CaptureFixture[str],
    toy_repo: Path,
    ws: Path,
    tmp_path: Path,
    host_probe: None,
    fake_backend: FakeBackend,
) -> FakeBackend:
    _baselined(capsys, toy_repo, ws, tmp_path, fake_backend)
    return fake_backend


def _evaluate(capsys: pytest.CaptureFixture[str], ws: Path, backend: FakeBackend) -> dict[str, Any]:
    code, payload = _cli(capsys, ws, backend, "evaluate", "--campaign", "c-1", "--submission", "sub-0001")
    assert code == 0, payload
    return payload


def _repeat(capsys: pytest.CaptureFixture[str], ws: Path, backend: FakeBackend) -> dict[str, Any]:
    """`evaluate --repeat ev-0001` (the baseline again): ev-0002, decided by the repeat check."""
    code, payload = _cli(capsys, ws, backend, "evaluate", "--campaign", "c-1", "--repeat", "ev-0001")
    assert code == 0, payload
    return payload


def _reserved(ws: Path) -> float:
    return _state(ws)["budget"]["reserved"]["evaluator_seconds_search"]


SAME = {"metrics": {"bytes": 16}}  # a repeat that agrees with the baseline keeps the campaign active


def test_the_evaluation_id_is_the_idempotency_key_and_a_duplicate_completion_decides_once(
    capsys: pytest.CaptureFixture[str], ws: Path, remote: FakeBackend
) -> None:
    import autoresearch_backend

    remote.plan(states=["running", "succeeded"], result={"metrics": {"bytes": 4}})
    payload = _evaluate(capsys, ws, remote)
    assert (payload["evaluation"], payload["state"], payload["decision"]) == ("ev-0002", "submitted", None)
    submitted = remote.calls("submit")[-1]["env"]
    assert submitted["AUTORESEARCH_EVAL_ID"] == "c-1/ev-0002"
    assert submitted["AUTORESEARCH_REF"] == "refs/autoresearch/c-1/sub/sub-0001"
    assert _of(ws, "evaluation_submitted")[-1]["data"] == {"handle": "h-2", "state": "queued"}
    assert _reserved(ws) == 90
    moves = [_poll(capsys, ws, remote, "--campaign", "c-1") for _ in range(3)]
    assert [move["advanced"] for move in moves[:2]] == [
        [{"campaign": "c-1", "evaluation": "ev-0002", "from": "submitted", "to": "running"}],
        [{"campaign": "c-1", "evaluation": "ev-0002", "from": "running", "to": "completed"}],
    ]
    assert moves[1]["decisions"][0]["kind"] == "promote" and moves[1]["pending"] == 0
    assert moves[2] == {"advanced": [], "decisions": [], "pending": 0}
    usage = _of(ws, "usage_reconciled")[-1]["data"]
    assert usage["charged"] == {"evaluator_seconds": 3, "queue_seconds": 4, "execution_seconds": 2, "billed_seconds": 3}
    budget = _state(ws)["budget"]
    assert (budget["charged"]["queue_seconds"], budget["reserved"]["evaluator_seconds_search"]) == (8, 0)
    evidence = ws / "campaigns/c-1/evidence/ev-0002"
    assert json.loads((evidence / "result.json").read_text())["score"] == 4
    assert json.loads((evidence / "harness-result.json").read_text()) == {"metrics": {"bytes": 4}}
    # The same completion delivered again (a second poller, a replayed answer) changes nothing.
    ctx = Context(workspace=ws, env=remote.env())
    answer = {"state": "succeeded", "result": {"metrics": {"bytes": 1}}, "billed_seconds": 9}
    again = autoresearch_backend.complete(ctx, "c-1", "ev-0002", answer)
    assert again["decision"]["decision"] == moves[1]["decisions"][0]["decision"]
    assert autoresearch_backend.reconcile(ctx, "c-1", "ev-0002") == {"evaluation": "ev-0002", "from": "completed"}
    assert len(_of(ws, "decision_recorded")) == 1 and len(_of(ws, "evaluation_completed")) == 2
    assert len([event for event in _of(ws, "usage_reconciled") if event["data"]["target"] == "ev-0002"]) == 1
    assert _state(ws)["leader"]["score"] == 4


def _completed_while_paused(capsys: pytest.CaptureFixture[str], ws: Path, remote: FakeBackend) -> None:
    """sub-0001's evaluation completes on the backend while the campaign is paused: nothing decided."""
    remote.plan(states=["succeeded"], result={"metrics": {"bytes": 4}})
    _evaluate(capsys, ws, remote)
    assert _cli(capsys, ws, remote, "pause", "--campaign", "c-1")[0] == 0
    assert _poll(capsys, ws, remote)["advanced"][0]["to"] == "completed"
    assert (_state(ws)["status"], _of(ws, "decision_recorded")) == ("paused", [])


def test_an_evaluation_completed_while_paused_is_decided_on_resume(
    capsys: pytest.CaptureFixture[str], ws: Path, remote: FakeBackend
) -> None:
    _completed_while_paused(capsys, ws, remote)
    code, payload = _cli(capsys, ws, remote, "resume", "--campaign", "c-1")
    assert (code, payload["status"]) == (0, "active"), payload
    assert [event["submission"] for event in _of(ws, "decision_recorded")] == ["sub-0001"]
    assert [item["kind"] for item in payload["decisions"]] == ["promote"]
    state = _state(ws)
    assert (state["leader"]["submission"], state["leader"]["score"]) == ("sub-0001", 4)
    assert state["branches"]["b01"]["best"]["submission"] == "sub-0001"
    code, again = _cli(capsys, ws, remote, "resume", "--campaign", "c-1")
    assert (code, again["decisions"], len(_of(ws, "decision_recorded"))) == (0, [], 1)  # decided once


def test_the_queue_decides_an_evaluation_left_undecided(
    capsys: pytest.CaptureFixture[str], ws: Path, remote: FakeBackend
) -> None:
    import autoresearch_runner

    _completed_while_paused(capsys, ws, remote)
    with Ledger(ws / "campaigns/c-1/events.jsonl", "c-1").transaction("operator") as transaction:
        transaction.append("resume_requested", {"scope": "campaign"})
        transaction.append("campaign_resumed", {})  # resumed by a version that did not decide it
    ctx = Context(workspace=ws, env=remote.env())
    done = autoresearch_runner.process_queue(ctx, "c-1")
    assert [(item["submission"], item["decision"]["kind"]) for item in done] == [("sub-0001", "promote")]
    assert autoresearch_runner.process_queue(ctx, "c-1") == []
    assert len(_of(ws, "decision_recorded")) == 1


def test_lost_responses_and_lost_jobs_reconcile_before_any_resubmit(
    capsys: pytest.CaptureFixture[str], ws: Path, baselined: FakeBackend
) -> None:
    # The job starts but the submit response is lost: recover finds it by id and never resubmits.
    baselined.plan(submit="drop", states=["running", "succeeded"], result=SAME)
    assert _repeat(capsys, ws, baselined)["state"] == "requested"
    assert len(baselined.calls("submit")) == 2  # the baseline's and this one
    code, recovered = _cli(capsys, ws, baselined, "recover", "--campaign", "c-1")
    assert (code, recovered["reconciled_evaluations"]) == (0, ["ev-0002"])
    assert len(baselined.calls("submit")) == 2
    assert _of(ws, "evaluation_submitted")[-1]["data"] == {"handle": "h-2", "state": "running"}
    assert _poll(capsys, ws, baselined)["decisions"][0]["kind"] == "inconclusive"
    # The submit failed and the backend has no such job: submitted again under the same id.
    baselined.plan(submit="fail")
    assert _repeat(capsys, ws, baselined)["state"] == "requested"
    baselined.plan(states=["succeeded"], result=SAME)
    assert _poll(capsys, ws, baselined)["advanced"][0]["to"] == "submitted"
    assert _poll(capsys, ws, baselined)["advanced"][0]["to"] == "completed"
    ids = [call["env"]["AUTORESEARCH_EVAL_ID"] for call in baselined.calls("submit")]
    assert ids[-2:] == ["c-1/ev-0003", "c-1/ev-0003"]
    # A handle was answered but the backend lost the job: unknown, never scored, never resubmitted.
    baselined.plan(submit="lose")
    assert _repeat(capsys, ws, baselined)["state"] == "submitted"
    assert _poll(capsys, ws, baselined)["advanced"][0]["to"] == "unknown"
    assert _of(ws, "evaluation_unknown")[-1]["data"] == {"reason": "handle vanished"}
    record = _state(ws)["evaluations"]["ev-0004"]
    assert (record["score"], record["handle"], len(baselined.calls("submit"))) == (None, "h-4", 5)


def test_unknown_launch_holds_reservation_and_a_failed_run_is_invalid(
    capsys: pytest.CaptureFixture[str], ws: Path, baselined: FakeBackend
) -> None:
    baselined.plan(submit="drop", status="unknown")
    assert _repeat(capsys, ws, baselined)["state"] == "unknown"
    baselined.plan(status="garbage")  # malformed backend output: still unknown, recorded once
    assert _poll(capsys, ws, baselined) == {"advanced": [], "decisions": [], "pending": 1}
    assert len(_of(ws, "evaluation_unknown")) == 1 and _reserved(ws) == 90
    assert baselined.calls("submit")[1:] == []  # the ambiguous launch was never submitted blindly
    baselined.plan(states=["failed"], checks={}, timing={}, result_file=str(ws / "nowhere.json"))
    payload = _poll(capsys, ws, baselined)
    assert payload["advanced"] == [{"campaign": "c-1", "evaluation": "ev-0002", "from": "unknown", "to": "submitted"}]
    assert _poll(capsys, ws, baselined)["decisions"][0]["kind"] == "pause_profile"  # disagrees with the baseline
    record = _state(ws)["evaluations"]["ev-0002"]
    assert (record["status"], record["invalid_reason"], _reserved(ws)) == ("invalid", "crash", 0)
    usage = _of(ws, "usage_reconciled")[-1]["data"]
    assert (usage["known"], usage["charged"]["evaluator_seconds"]) == (False, 90)
    result = json.loads((ws / "campaigns/c-1/evidence/ev-0002/result.json").read_text())
    assert result["checks"]["toy-check"]["status"] == "fail"


def test_cancel_waits_for_backend_confirmation_and_a_late_completion_is_excluded(
    capsys: pytest.CaptureFixture[str], ws: Path, baselined: FakeBackend, tmp_path: Path
) -> None:
    result_file = tmp_path / "remote-result.json"
    result_file.write_text('{"metrics": {"bytes": 16}}', encoding="utf-8")
    baselined.plan(states=["running"], after_cancel=["succeeded"], result_file=str(result_file))
    _repeat(capsys, ws, baselined)
    baselined.plan(states=["running"], after_cancel=["running", "cancelled"])
    _repeat(capsys, ws, baselined)
    baselined.plan(submit="lose", result_file=str(result_file))  # lost: its cancel fails, its status is not_found
    _repeat(capsys, ws, baselined)
    code, payload = _cli(capsys, ws, baselined, "cancel", "--campaign", "c-1")
    expected = ["ev-0002", "ev-0003", "ev-0004"]
    assert (code, payload["cancel_requested_evaluations"], payload["status"]) == (0, expected, "cancelling")
    assert [call["env"]["AUTORESEARCH_HANDLE"] for call in baselined.calls("cancel")] == ["h-2", "h-3", "h-4"]
    payload = _poll(capsys, ws, baselined)
    assert (payload["decisions"], payload["pending"]) == ([], 1)
    assert [(item["evaluation"], item["to"]) for item in payload["advanced"]] == [
        ("ev-0002", "completed"),
        ("ev-0004", "cancelled"),
    ]
    done = _of(ws, "evaluation_completed")[-1]["data"]
    assert (done["fenced"], done["fence_reason"], done["score"]) == (True, "cancelled", 16)  # charged, never decided
    assert (_state(ws)["status"], _reserved(ws)) == ("cancelling", 90)
    assert _state(ws)["evaluations"]["ev-0003"]["status"] == "cancel_requested"
    payload = _poll(capsys, ws, baselined)
    assert payload["advanced"] == [
        {"campaign": "c-1", "evaluation": "ev-0003", "from": "cancel_requested", "to": "cancelled"}
    ]
    assert [event["data"] for event in _of(ws, "evaluation_cancelled")] == [{"confirmed": True}] * 2
    assert (_state(ws)["status"], _reserved(ws), len(_of(ws, "decision_recorded"))) == ("cancelled", 0, 0)
    assert _of(ws, "campaign_cancelled")[-1]["data"] == {"outstanding_evaluations": []}


def test_late_completion_after_the_campaign_closed_is_recorded_but_excluded(
    capsys: pytest.CaptureFixture[str], ws: Path, baselined: FakeBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    import autoresearch_evaluate
    import autoresearch_runner

    _repeat(capsys, ws, baselined)
    ctx = Context(workspace=ws, env=baselined.env())
    autoresearch_runner.close_campaign(ctx, Ledger(ws / "campaigns/c-1/events.jsonl", "c-1"), "operator")
    monkeypatch.setattr(autoresearch_evaluate, "harness_modified", lambda repo, commit, resolved: True)
    payload = _poll(capsys, ws, baselined)
    assert (payload["decisions"], payload["pending"]) == ([], 0)
    done = _of(ws, "evaluation_invalid")[-1]["data"]  # checked locally like a local run: harness changed
    assert (done["reason"], done["fenced"], done["fence_reason"]) == ("harness_modified", True, "campaign_closed")
    assert (_reserved(ws), len(_of(ws, "decision_recorded")), _state(ws)["status"]) == (0, 0, "closed")


def test_call_backend_refuses_failures_and_malformed_answers(tmp_path: Path) -> None:
    import autoresearch_backend

    script = tmp_path / "answer.sh"
    script.write_text('#!/bin/sh\nprintf "%s" "$ANSWER"\nexit "${CODE:-0}"\n', encoding="utf-8")
    script.chmod(0o755)
    backend = {"status": [str(script)], "command_timeout_seconds": 5}
    assert autoresearch_backend.call_backend(backend, "status", {"ANSWER": '{"state": "queued"}'}) == {
        "state": "queued"
    }
    for env, code in [
        ({"ANSWER": "[1]"}, "backend_malformed"),
        ({"ANSWER": "nope"}, "backend_malformed"),
        ({"ANSWER": "{}", "CODE": "2"}, "backend_failed"),
    ]:
        with pytest.raises(ExternalError) as raised:
            autoresearch_backend.call_backend(backend, "status", env)
        assert raised.value.code == code
    with pytest.raises(ExternalError) as raised:
        autoresearch_backend.call_backend(
            {"status": [str(tmp_path / "missing")], "command_timeout_seconds": 5}, "status", {}
        )
    assert raised.value.code == "backend_failed"
    with pytest.raises(ExternalError) as raised:
        autoresearch_backend.call_backend({"status": ["sleep", "5"], "command_timeout_seconds": 0.05}, "status", {})
    assert raised.value.code == "backend_failed"


def test_a_segment_s_reason_names_what_changed() -> None:
    import autoresearch_contract

    resolution = dict.fromkeys(("profile", "evaluator_sha256", "check_sha256", "harness_blobs", "workloads"), 1)
    before = {"resolution": {**resolution, "environment_sha256": "a"}}
    assert autoresearch_contract.segment_reason(before, before) == "rebaseline"
    changes = [("check_sha256", "evaluator_changed"), ("workloads", "workload_changed")]
    changes.append(("environment_sha256", "environment_changed"))
    for key, reason in changes:
        after = {"resolution": {**before["resolution"], key: 2}}
        assert autoresearch_contract.segment_reason(before, after) == reason


def test_a_confirmation_against_a_replaced_incumbent_is_fenced() -> None:
    import autoresearch_decide

    state = {"intents": {"cancel": False}, "status": "active", "submissions": {}, "attempts": {}, "rounds": {}}
    state["leader"] = {"commit": "b" * 40}
    record = {"role": "confirmation", "incumbent_commit": "a" * 40}
    assert autoresearch_decide.fence_reason(state, record) == "superseded"
    assert autoresearch_decide.fence_reason(state, {**record, "incumbent_commit": "b" * 40}) is None

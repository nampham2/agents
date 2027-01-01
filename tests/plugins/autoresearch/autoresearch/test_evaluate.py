"""Clean local evaluation (section 6.5): a fresh evaluator worktree at the pinned commit, declared
artifacts only, hooks off, structured evidence, and a null score for every invalid run."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import autoresearch_evaluate as evaluate
import pytest
from autoresearch_ledger import Ledger

from .conftest import Opened, commit, git, init_campaign, run_cli, submit

PROFILE = {"metric": {"name": "bytes", "json_path": "metrics.bytes"}}


def _evaluate(capsys: pytest.CaptureFixture[str], ws: Path, *argv: str) -> tuple[int, dict[str, Any]]:
    return run_cli(capsys, ["--workspace", str(ws), "evaluate", "--campaign", "c-1", *argv])


def _events(ws: Path) -> list[dict[str, Any]]:
    return Ledger(ws / "campaigns/c-1/events.jsonl", "c-1").read()


def _close(capsys: pytest.CaptureFixture[str], ws: Path) -> dict[str, Any]:
    return run_cli(capsys, ["--workspace", str(ws), "attempt", "--campaign", "c-1", "--close", "att-0001"])[1]


@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        (None, "malformed_result"),
        (b"not json", "malformed_result"),
        (b'["list"]', "malformed_result"),
        (b'{"metrics": 3}', "malformed_result"),
        (b'{"metrics": {"other": 1}}', "missing_measurement"),
        (b'{"metrics": {"bytes": NaN}}', "non_finite"),
        (b'{"metrics": {"bytes": 1e999}}', "non_finite"),
        (b'{"metrics": {"bytes": "12"}}', "non_finite"),
        (b'{"metrics": {"bytes": true}}', "non_finite"),
        (b'{"metrics": {"bytes": 1, "bytes": 2}}', "duplicate_measurement"),
    ],
)
def test_invalid_measurements_null_score(raw: bytes | None, reason: str) -> None:
    assert evaluate.validate_result(raw, PROFILE)[1] == reason


def test_a_valid_result_keeps_only_finite_metrics() -> None:
    raw = b'{"schema_version": 1, "metrics": {"bytes": 12, "note": "x", "ratio": 0.5}}'
    assert evaluate.validate_result(raw, PROFILE) == ({"bytes": 12, "ratio": 0.5}, None)


def test_the_measurements_file_is_checked_line_by_line(tmp_path: Path) -> None:
    path = tmp_path / "m.jsonl"
    assert evaluate.measurements_reason(path) is None
    path.write_bytes(b'{"ok": 1}\n\n{"ok": 2}\n')
    assert evaluate.measurements_reason(path) is None
    for text, reason in ((b"[1]\n", "malformed_result"), (b'{"a": 1, "a": 2}\n', "duplicate_measurement")):
        path.write_bytes(text)
        assert evaluate.measurements_reason(path) == reason


def test_evaluator_env_is_minimal(tmp_path: Path) -> None:
    paths = evaluate.evidence_paths(evaluate_layout(tmp_path), "c", "ev-0001", "/w")
    profile = {"entry": {"env": ["LANG"]}}
    env = evaluate.evaluator_env(
        profile, paths, "candidate", "dev", source={"PATH": "/bin", "LANG": "C", "SECRET": "x"}
    )
    assert "SECRET" not in env
    assert (env["PATH"], env["LANG"], env["AUTORESEARCH_WORKLOAD_PATH"]) == ("/bin", "C", "/w")
    assert env["AUTORESEARCH_RESULT_FILE"].endswith("evidence/ev-0001/harness-result.json")
    assert env["TMPDIR"].endswith("evidence/ev-0001/tmp")
    assert evaluate.argv_of("make score") == ["/bin/sh", "-c", "make score"]


def evaluate_layout(root: Path) -> Any:
    from autoresearch_workspace import Layout

    return Layout(root)


def test_worker_untracked_file_cannot_change_result(
    capsys: pytest.CaptureFixture[str], opened: Opened, monkeypatch: pytest.MonkeyPatch
) -> None:
    head = commit(opened.worktree, {"src/value.txt": "1\n"})  # 2 + 10 = 12 committed bytes
    (opened.worktree / "src/cache.bin").write_bytes(b"x" * 1000)  # untracked: never evaluated
    (opened.worktree / "model.bin").write_bytes(b"w" * 5)  # a declared artifact: evaluated
    assert submit(capsys, opened, monkeypatch, "--artifact", "model.bin")[0] == 0
    code, payload = _evaluate(capsys, opened.ws, "--submission", "sub-0001")
    assert code == 0, payload
    assert (payload["evaluation"], payload["valid"], payload["score"], payload["checks_passed"]) == (
        "ev-0002",
        True,
        17,
        True,
    )
    evidence = opened.ws / "campaigns/c-1/evidence/ev-0002"
    result = json.loads((evidence / "result.json").read_bytes())
    assert (result["commit"], result["role"], result["submission"]) == (head, "candidate", "sub-0001")
    assert result["entry"]["stdout_sha256"] and result["checks"]["toy-check"]["status"] == "pass"
    assert result["artifacts"][0]["path"] == "model.bin"
    assert json.loads((evidence / "env.json").read_bytes())["values"] == {}
    assert (evidence / "workload").read_bytes() == b'{"request": 1}\n'
    assert not (opened.ws / "worktrees/c-1/eval-ev-0002").exists()
    assert _evaluate(capsys, opened.ws, "--submission", "sub-0001")[1]["evaluation"] == "ev-0002"  # once


def test_crash_records_null_score(
    capsys: pytest.CaptureFixture[str], opened: Opened, monkeypatch: pytest.MonkeyPatch
) -> None:
    commit(opened.worktree, {"src/mode.txt": "crash\n"})
    assert submit(capsys, opened, monkeypatch)[0] == 0
    code, payload = _evaluate(capsys, opened.ws, "--submission", "sub-0001")
    assert (code, payload["valid"], payload["score"], payload["invalid_reason"]) == (0, False, None, "crash")
    invalid = [event for event in _events(opened.ws) if event["type"] == "evaluation_invalid"]
    assert [(event["data"]["reason"], event["data"]["score"]) for event in invalid] == [("crash", None)]
    status = run_cli(capsys, ["--workspace", str(opened.ws), "status", "--campaign", "c-1"])[1]
    assert status["leader"]["score"] == 16  # a null score is never the leader


def test_removed_worker_worktree_does_not_prevent_replay(
    capsys: pytest.CaptureFixture[str], opened: Opened, monkeypatch: pytest.MonkeyPatch
) -> None:
    head = commit(opened.worktree, {"src/value.txt": "1\n"})
    assert submit(capsys, opened, monkeypatch)[0] == 0
    monkeypatch.chdir(opened.repo)
    assert _close(capsys, opened.ws)["worktree"]["action"] == "removed"
    assert not opened.worktree.exists()
    git(opened.repo, "worktree", "prune")
    assert git(opened.repo, "cat-file", "-t", head) == "commit"  # kept alive by the pin
    code, payload = _evaluate(capsys, opened.ws, "--submission", "sub-0001")
    assert (code, payload["valid"], payload["score"]) == (0, True, 12)


def test_evaluator_hooks_disabled(
    capsys: pytest.CaptureFixture[str], toy_repo: Path, ws: Path, tmp_path: Path, host_probe: None
) -> None:
    marker = tmp_path / "hook-ran"
    hook = toy_repo / ".git/hooks/post-checkout"
    hook.write_text(f"#!/bin/sh\ntouch {marker}\n", encoding="utf-8")
    hook.chmod(0o755)
    payload = init_campaign(capsys, ws, toy_repo, tmp_path)  # the baseline evaluation checks out a worktree
    assert payload["baseline"]["status"] == "established"
    assert run_cli(capsys, ["--workspace", str(ws), "attempt", "--campaign", "c-1"])[0] == 0
    assert not marker.exists()
    git(toy_repo, "worktree", "add", "-q", "--detach", str(tmp_path / "plain"))  # the hook itself works
    assert marker.exists()


def test_modified_harness_invalid(
    capsys: pytest.CaptureFixture[str], toy_repo: Path, ws: Path, tmp_path: Path, host_probe: None
) -> None:
    init_campaign(capsys, ws, toy_repo, tmp_path)
    (toy_repo / ".autoresearch/score.py").write_text("print('rigged')\n", encoding="utf-8")
    git(toy_repo, "commit", "-q", "-am", "rig the scorer")
    rigged = git(toy_repo, "rev-parse", "HEAD")
    reservation = {"evaluator_seconds": 90, "pool": "search"}
    data = {"role": "candidate", "stage": "development", "commit": rigged, "workload": "dev", "backend": "local"}
    with Ledger(ws / "campaigns/c-1/events.jsonl", "c-1").transaction("operator", timeout=1) as transaction:
        ids = {"segment": "seg-1", "evaluation": "ev-0002"}
        transaction.append("evaluation_requested", {**data, "reservation": reservation}, key="eval:ev-0002", **ids)
    from autoresearch_cli import Context

    result = evaluate.evaluate_local(Context(workspace=ws, env={}), "c-1", "ev-0002")
    assert (result["valid"], result["score"], result["invalid_reason"]) == (False, None, "harness_modified")


def test_invalid_baseline_pauses_campaign(
    capsys: pytest.CaptureFixture[str], toy_repo: Path, ws: Path, tmp_path: Path, host_probe: None
) -> None:
    (toy_repo / "src/mode.txt").write_text("crash\n", encoding="utf-8")
    git(toy_repo, "add", "-A")
    git(toy_repo, "commit", "-q", "-m", "a crashing base")
    payload = init_campaign(capsys, ws, toy_repo, tmp_path)
    assert payload["baseline"] == {"evaluation": "ev-0001", "valid": False, "score": None, "status": "invalid"}
    assert [event["type"] for event in _events(ws)][-3:] == ["usage_reconciled", "baseline_invalid", "campaign_paused"]
    code, status = run_cli(capsys, ["--workspace", str(ws), "status", "--campaign", "c-1"])
    assert (status["status"], status["leader"]) == ("paused", None)
    code, refused = run_cli(capsys, ["--workspace", str(ws), "attempt", "--campaign", "c-1"])
    assert (code, refused["error"]["code"]) == (3, "campaign_paused")


def test_a_failed_check_gives_a_null_baseline_score(
    capsys: pytest.CaptureFixture[str], toy_repo: Path, ws: Path, tmp_path: Path, host_probe: None
) -> None:
    (toy_repo / ".autoresearch/check.py").write_text("raise SystemExit(1)\n", encoding="utf-8")
    git(toy_repo, "commit", "-q", "-am", "a failing check")
    payload = init_campaign(capsys, ws, toy_repo, tmp_path)
    assert (payload["baseline"]["valid"], payload["baseline"]["score"]) == (True, None)
    invalid = next(event for event in _events(ws) if event["type"] == "baseline_invalid")
    assert invalid["data"]["reason"] == "required check failed: toy-check"


def test_evaluate_baseline_again_and_the_refusals(
    capsys: pytest.CaptureFixture[str], opened: Opened, monkeypatch: pytest.MonkeyPatch
) -> None:
    code, payload = _evaluate(capsys, opened.ws, "--baseline")
    assert (code, payload["evaluation"], payload["score"], payload["decision"]) == (0, "ev-0001", 16, None)
    assert _evaluate(capsys, opened.ws, "--final")[1]["error"]["code"] == "usage"  # no final workload
    assert _evaluate(capsys, opened.ws, "--submission", "sub-0009")[1]["error"]["code"] == "usage"
    tree = git(opened.worktree, "rev-parse", "HEAD^{tree}")
    git(opened.worktree, "reset", "-q", "--hard", git(opened.worktree, "commit-tree", tree, "-m", "orphan"))
    assert submit(capsys, opened, monkeypatch)[0] == 5
    code, payload = _evaluate(capsys, opened.ws, "--submission", "sub-0001")
    assert (code, payload["error"]["code"]) == (5, "not_descendant")
    from autoresearch_cli import Context

    with pytest.raises(Exception, match="no evaluation"):
        evaluate.evaluate_local(Context(workspace=opened.ws, env={}), "c-1", "ev-0042")
    assert os.path.isdir(opened.worktree)


def test_workload_copies_paths_and_reasons(tmp_path: Path) -> None:
    external = tmp_path / "sealed.jsonl"
    external.write_bytes(b"sealed\n")
    resolved = {"resolution": {"workloads": {"sealed": {"source": "external", "path": str(external)}}}}
    assert evaluate.workload_copy(tmp_path, resolved, None, tmp_path) == ""
    assert Path(evaluate.workload_copy(tmp_path, resolved, "sealed", tmp_path)).read_bytes() == b"sealed\n"
    with pytest.raises(Exception, match="escapes the worktree"):
        evaluate._inside(tmp_path, "../outside")
    from autoresearch_procs import ProcResult

    paths = evaluate.evidence_paths(evaluate_layout(tmp_path), "c", "ev-0001")
    timed_out = evaluate.Run({}, ProcResult(None, 9, True, 1.0, 1), False)
    assert evaluate.invalid_reason(timed_out, paths, PROFILE) == ({}, "timeout")


def test_a_rerun_after_a_crash_replaces_stale_evidence_and_worktree(
    capsys: pytest.CaptureFixture[str], toy_repo: Path, ws: Path, tmp_path: Path, host_probe: None
) -> None:
    from autoresearch_cli import Context

    init_campaign(capsys, ws, toy_repo, tmp_path, "--no-baseline")
    context = Context(workspace=ws, env={})
    evaluation = evaluate.request_baseline(context, "c-1")
    assert evaluation == "ev-0001"
    stale = ws / "campaigns/c-1/evidence/ev-0001"
    stale.mkdir(parents=True)
    (stale / "harness-result.json").write_text('{"metrics": {"bytes": 1}}', encoding="utf-8")
    (ws / "worktrees/c-1/eval-ev-0001").mkdir(parents=True)  # a crashed run's tree, no longer registered
    ledger, job, _ = evaluate.load_job(context, "c-1", evaluation)
    assert evaluate.request_baseline(context, "c-1") == "ev-0001"  # requested once
    result = evaluate.evaluate_local(context, "c-1", evaluation)
    assert (result["valid"], result["score"]) == (True, 16)
    count = len(_events(ws))
    assert job is not None
    evaluate.record_outcome(ledger, context, job, {"valid": False})  # a late duplicate completion
    assert len(_events(ws)) == count


def test_a_command_backend_leaves_the_baseline_to_poll(
    capsys: pytest.CaptureFixture[str], toy_repo: Path, ws: Path, tmp_path: Path, host_probe: None
) -> None:
    profile = toy_repo / ".autoresearch/profiles/bundle-bytes-v1.yaml"
    with profile.open("a", encoding="utf-8") as handle:
        handle.write("backend: {kind: command, submit: [s], status: [t]}\n")
    git(toy_repo, "commit", "-q", "-am", "command backend")
    payload = init_campaign(capsys, ws, toy_repo, tmp_path)  # backend commands that cannot run
    assert payload["baseline"] == {"evaluation": "ev-0001", "valid": None, "score": None, "status": "unknown"}
    code, again = _evaluate(capsys, ws, "--baseline")  # the same evaluation, still waiting for `poll`
    assert (code, again["evaluation"], again["state"], again["decision"]) == (0, "ev-0001", "unknown", None)

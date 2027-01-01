"""The interactive attempt and the worker commands: worktrees, verify and pin, rejection events, the
token re-check under the lock, dev scores and questions."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import autoresearch_submit
import pytest
from autoresearch_git import ref_value
from autoresearch_ledger import Ledger

from .conftest import Opened, commit, git, open_attempt, run_cli, submit


def _events(ws: Path) -> list[dict[str, Any]]:
    return Ledger(ws / "campaigns/c-1/events.jsonl", "c-1").read()


def _types(ws: Path) -> list[str]:
    return [event["type"] for event in _events(ws)]


def test_attempt_creates_a_detached_worktree_and_prints_the_environment(opened: Opened) -> None:
    base = git(opened.repo, "rev-parse", "HEAD")
    attempt = opened.attempt
    assert (attempt["attempt"], attempt["branch"], attempt["parent_commit"]) == ("att-0001", "b01", base)
    assert opened.worktree == opened.ws / "worktrees/c-1/b01"
    assert git(opened.worktree, "rev-parse", "HEAD") == base
    assert git(opened.worktree, "branch", "--show-current") == ""  # detached
    assert attempt["env"]["AUTORESEARCH_ATTEMPT"] == attempt["token"]
    assert attempt["env"]["AUTORESEARCH_BIN"].endswith("scripts/autoresearch")
    assert attempt["shell"].startswith(f"cd {opened.worktree} && export AUTORESEARCH_WORKSPACE=")
    assert git(opened.repo, "branch", "--show-current") == "main"  # the operator checkout keeps its branch
    assert git(opened.repo, "status", "--porcelain") == ""
    assert _types(opened.ws)[-3:] == ["attempt_reserved", "worktree_created", "attempt_started"]


def test_submit_pins_the_full_commit_and_records_artifacts(
    capsys: pytest.CaptureFixture[str], opened: Opened, monkeypatch: pytest.MonkeyPatch
) -> None:
    head = commit(opened.worktree, {"src/value.txt": "1\n"})
    (opened.worktree / "model.bin").write_bytes(b"weights")
    code, payload = submit(capsys, opened, monkeypatch, "--commit", head[:10], "--artifact", "model.bin")
    assert code == 0, payload
    assert payload == {
        "ok": True,
        "command": "submit",
        "submission": "sub-0001",
        "commit": head,
        "status": "pinned",
        "violations": [],
    }
    assert git(opened.repo, "rev-parse", "refs/autoresearch/c-1/sub/sub-0001") == head
    received = next(event for event in _events(opened.ws) if event["type"] == "submission_received")
    assert received["data"]["artifacts"][0]["path"] == "model.bin"
    assert received["data"]["dirty_worktree"] is True  # the untracked artifact
    digest = received["data"]["artifacts"][0]["sha256"]
    assert (opened.ws / "campaigns/c-1/artifacts" / digest).read_bytes() == b"weights"
    # The same commit again is the same submission; a second one passes the per-attempt limit.
    assert submit(capsys, opened, monkeypatch, "--artifact", "model.bin")[1]["submission"] == "sub-0001"
    commit(opened.worktree, {"src/value.txt": "2\n"})
    code, payload = submit(capsys, opened, monkeypatch)
    assert (code, payload["error"]["code"]) == (5, "submission_limit")


def test_submit_from_wrong_cwd_refused(
    capsys: pytest.CaptureFixture[str], opened: Opened, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    commit(opened.worktree, {"src/value.txt": "1\n"})
    size = (opened.ws / "campaigns/c-1/events.jsonl").stat().st_size
    for directory in (opened.repo, opened.repo / "src", tmp_path):  # operator checkout, inside it, no repo
        monkeypatch.chdir(directory)
        code, payload = run_cli(capsys, ["submit"], opened.env)
        assert (code, payload["error"]["code"]) == (3, "cwd_not_worktree")
    assert (opened.ws / "campaigns/c-1/events.jsonl").stat().st_size == size


def test_non_descendant_rejected(
    capsys: pytest.CaptureFixture[str], opened: Opened, monkeypatch: pytest.MonkeyPatch
) -> None:
    tree = git(opened.worktree, "rev-parse", "HEAD^{tree}")
    orphan = git(opened.worktree, "commit-tree", tree, "-m", "orphan")
    git(opened.worktree, "reset", "-q", "--hard", orphan)
    code, payload = submit(capsys, opened, monkeypatch)
    assert (code, payload["error"]["code"]) == (5, "not_descendant")
    assert payload["error"]["details"]["submission"] == "sub-0001"
    assert _types(opened.ws)[-2:] == ["submission_received", "submission_rejected"]
    assert ref_value(opened.repo, "refs/autoresearch/c-1/sub/sub-0001") is None  # a rejection is never pinned
    code, payload = submit(capsys, opened, monkeypatch, "--commit", "no-such-rev")
    assert (code, payload["error"]["code"]) == (5, "not_a_commit")


def test_out_of_scope_edit_symlink_and_submodule_rejected(
    capsys: pytest.CaptureFixture[str], opened: Opened, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree = opened.worktree
    (worktree / ".autoresearch/score.py").write_text("print('rigged')\n", encoding="utf-8")
    (worktree / "README").write_text("out of scope\n", encoding="utf-8")
    os.symlink("value.txt", worktree / "src/link")
    git(worktree, "add", "-A")
    base = git(worktree, "rev-parse", "HEAD")
    git(worktree, "update-index", "--add", "--cacheinfo", f"160000,{base},src/sub")
    git(worktree, "commit", "-q", "-m", "everything wrong")
    code, payload = submit(capsys, opened, monkeypatch)
    assert (code, payload["error"]["code"]) == (5, "scope_violation")
    found = {(item["path"], item["code"]) for item in payload["error"]["details"]["violations"]}
    assert found == {
        (".autoresearch/score.py", "protected_path"),
        ("README", "outside_mutable_paths"),
        ("src/link", "symlink"),
        ("src/sub", "submodule"),
    }
    rejected = _events(opened.ws)[-1]
    assert (rejected["type"], rejected["data"]["code"]) == ("submission_rejected", "scope_violation")


DIRECTORY_HARNESS = """\
task_id: bundle-size
objective: Reduce packaged bytes while preserving behavior.
mutable_paths: [src/, "traces/*.txt"]
evaluation: {profile: dir-harness-v1}
budget: {max_trials: 8}
"""


def test_a_harness_directory_declared_without_a_slash_protects_what_is_under_it(
    capsys: pytest.CaptureFixture[str],
    toy_repo: Path,
    ws: Path,
    tmp_path: Path,
    host_probe: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from .conftest import TOY_PROFILE, init_contract, worker_env

    profile = TOY_PROFILE.replace("toy-v1", "dir-harness-v1").replace(
        "harness_paths: [.autoresearch/]", "harness_paths: [traces]"
    )
    commit(toy_repo, {".autoresearch/profiles/dir-harness-v1.yaml": profile}, "profile")
    init_contract(capsys, ws, toy_repo, tmp_path, DIRECTORY_HARNESS, "--no-baseline")
    attempt = open_attempt(capsys, ws)
    opened = Opened(ws, toy_repo, attempt, worker_env(attempt))
    commit(opened.worktree, {"traces/notes.txt": "a scorer input\n"})
    code, payload = submit(capsys, opened, monkeypatch)
    assert code == 5, payload  # accepted before: `traces` matched only the exact path
    assert payload["error"]["code"] == "scope_violation"
    found = {(item["path"], item["code"]) for item in payload["error"]["details"]["violations"]}
    assert found == {("traces/notes.txt", "protected_path")}


def test_undeclared_or_missing_artifacts_are_refused(
    capsys: pytest.CaptureFixture[str], opened: Opened, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    commit(opened.worktree, {"src/value.txt": "1\n"})
    (opened.worktree / "other.bin").write_bytes(b"x")
    assert submit(capsys, opened, monkeypatch, "--artifact", "other.bin")[1]["error"]["code"] == "usage"
    assert submit(capsys, opened, monkeypatch, "--artifact", "model.bin")[1]["error"]["code"] == "artifact_missing"
    outside = tmp_path / "model.bin"
    outside.write_bytes(b"x")
    assert submit(capsys, opened, monkeypatch, "--artifact", str(outside))[1]["error"]["code"] == "usage"
    assert "submission_received" not in _types(opened.ws)


def test_stale_token_refused_under_the_lock(
    capsys: pytest.CaptureFixture[str], opened: Opened, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The CLI's lock-free pre-check passes; the attempt is closed before the worker's transaction.
    original = autoresearch_submit.current_attempt

    def racing(ctx: Any) -> Any:
        current = original(ctx)
        close = ["--workspace", str(opened.ws), "attempt", "--campaign", "c-1", "--close", "att-0001"]
        assert run_cli(capsys, close)[0] == 0
        return current

    monkeypatch.setattr(autoresearch_submit, "current_attempt", racing)
    commit(opened.worktree, {"src/value.txt": "1\n"})
    (opened.worktree / "notes.txt").write_text("dirty, so the close preserves the worktree\n", encoding="utf-8")
    for argv in (["ask", "--question", "which file?"], ["submit"]):
        monkeypatch.chdir(opened.worktree)
        code, payload = run_cli(capsys, argv, opened.env)
        assert (code, payload["error"]["code"]) == (3, "token_stale")
    types = _types(opened.ws)
    assert "branch_blocked" not in types and "submission_received" not in types


def test_ask_blocks_the_branch_and_attempt_refuses_a_blocked_branch(
    capsys: pytest.CaptureFixture[str], opened: Opened
) -> None:
    code, payload = run_cli(capsys, ["ask", "--question", "which file?"], opened.env)
    assert (code, payload["branch"], payload["status"]) == (0, "b01", "blocked")
    code, payload = run_cli(capsys, ["status"], opened.env)
    assert payload["question"] == "which file?"
    code, payload = run_cli(capsys, ["--workspace", str(opened.ws), "attempt", "--campaign", "c-1"])
    assert (code, payload["error"]["code"]) == (3, "branch_blocked")


def test_dev_score_is_recorded_and_never_moves_the_leader(capsys: pytest.CaptureFixture[str], opened: Opened) -> None:
    (opened.worktree / "src/value.txt").write_text("1\n", encoding="utf-8")  # uncommitted: 12 bytes
    (opened.ws / "campaigns/c-1/attempts/att-0001/dev-1").mkdir(parents=True)  # left by a crashed dev-score
    code, payload = run_cli(capsys, ["dev-score"], opened.env)
    assert code == 0, payload
    assert (payload["passed"], payload["score"], payload["stage"]) == (True, 12, "development")
    assert payload["commit"] == opened.attempt["parent_commit"]
    status = run_cli(capsys, ["--workspace", str(opened.ws), "status", "--campaign", "c-1"])[1]
    assert status["leader"]["score"] == 16
    assert status["budget"]["charged"]["evaluator_seconds_development"] > 0
    assert "dev_score_recorded" in _types(opened.ws)
    (opened.worktree / "src/mode.txt").write_text("crash\n", encoding="utf-8")
    code, payload = run_cli(capsys, ["dev-score", "--workload", "dev"], opened.env)
    assert (payload["passed"], payload["score"]) == (False, None)
    code, payload = run_cli(capsys, ["dev-score", "--workload", "nope"], opened.env)
    assert (code, payload["error"]["code"]) == (2, "usage")


def test_dirty_worktree_preserved(capsys: pytest.CaptureFixture[str], opened: Opened) -> None:
    (opened.worktree / "notes.txt").write_text("keep me\n", encoding="utf-8")
    close = ["--workspace", str(opened.ws), "attempt", "--campaign", "c-1", "--close", "att-0001"]
    code, payload = run_cli(capsys, close)
    assert (code, payload["outcome"], payload["worktree"]["action"]) == (0, "closed", "preserved")
    assert (opened.worktree / "notes.txt").exists()
    assert _types(opened.ws)[-3:] == ["attempt_ended", "usage_reconciled", "worktree_preserved"]
    # Closing again changes nothing; the next attempt reuses the preserved worktree as it is.
    assert run_cli(capsys, close)[1]["outcome"] == "closed"
    reopened = open_attempt(capsys, opened.ws)
    assert (reopened["attempt"], reopened["worktree"]) == ("att-0002", str(opened.worktree))
    assert (opened.worktree / "notes.txt").exists()
    status = run_cli(capsys, ["--workspace", str(opened.ws), "status", "--campaign", "c-1"])[1]
    assert status["budget"]["charged"]["tokens"] == 200000  # usage unknown: the reservation is charged
    unknown = ["--workspace", str(opened.ws), "attempt", "--campaign", "c-1", "--close", "att-0099"]
    assert run_cli(capsys, unknown)[1]["error"]["code"] == "usage"


def test_a_required_artifact_must_be_declared(tmp_path: Path) -> None:
    from autoresearch_errors import RejectedError
    from autoresearch_workspace import Layout

    declared = [{"path": "model.bin", "required": True}]
    with pytest.raises(RejectedError) as raised:
        autoresearch_submit.store_artifacts(Layout(tmp_path), "c", tmp_path, [], declared)
    assert raised.value.code == "artifact_missing"


def test_close_helpers_without_a_start_or_a_worktree(tmp_path: Path) -> None:
    from datetime import UTC, datetime

    import autoresearch_runner
    from autoresearch_cli import Context

    assert autoresearch_runner._seconds({"started_at": None}, datetime.now(UTC)) == 0.0
    context = Context(workspace=tmp_path, env={})
    ledger = Ledger(tmp_path / "events.jsonl", "c")
    assert autoresearch_runner.cleanup_worktree(context, ledger, tmp_path, tmp_path / "gone") == "absent"

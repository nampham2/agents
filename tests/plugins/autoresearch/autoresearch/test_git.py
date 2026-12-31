"""The read-only git helpers T05 needs (T06 grows the module): failures, blob ids, worktrees."""

from __future__ import annotations

from pathlib import Path

import autoresearch_git as ag
import pytest
from autoresearch_errors import ExternalError

from .conftest import git


def test_a_failing_command_is_git_failed_with_its_stderr(toy_repo: Path) -> None:
    with pytest.raises(ExternalError) as raised:
        ag.git(toy_repo, "rev-parse", "--verify", "no-such-ref")
    assert raised.value.code == "git_failed"
    assert raised.value.exit_code == 8
    assert raised.value.details["exit_code"] != 0
    assert ag.git(toy_repo, "rev-parse", "--verify", "no-such-ref", check=False) == ""


def test_git_that_cannot_start_is_git_failed(toy_repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", "")
    with pytest.raises(ExternalError) as raised:
        ag.git(toy_repo, "status")
    assert raised.value.code == "git_failed"
    assert "could not start" in str(raised.value)


def test_commit_toplevel_blobs_worktrees_and_dirt(toy_repo: Path, tmp_path: Path) -> None:
    head = git(toy_repo, "rev-parse", "HEAD")
    assert ag.rev_parse_commit(toy_repo, "HEAD") == head
    assert ag.toplevel(toy_repo / "src") == Path(git(toy_repo, "rev-parse", "--show-toplevel"))
    blobs = ag.blob_ids(toy_repo, head, ["src/"])
    assert blobs == {name: git(toy_repo, "rev-parse", f"{head}:{name}") for name in ("src/util.py", "src/value.txt")}
    data, blob = ag.show_blob(toy_repo, head, "src/value.txt")
    assert (data, blob) == (b"12345\n", blobs["src/value.txt"])
    git(toy_repo, "worktree", "add", "-q", "--detach", str(tmp_path / "linked"))
    paths = [path.resolve() for path in ag.worktree_paths(toy_repo)]
    assert paths == [toy_repo.resolve(), (tmp_path / "linked").resolve()]
    assert not ag.is_dirty(toy_repo)
    (toy_repo / "new.txt").write_text("x", encoding="utf-8")
    assert ag.is_dirty(toy_repo)

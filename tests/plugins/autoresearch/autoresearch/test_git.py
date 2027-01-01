"""The git wrapper: failures, blob ids, ancestry, create-only refs and linked worktrees."""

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


def test_ancestry_refs_diffs_and_linked_worktrees(toy_repo: Path, tmp_path: Path) -> None:
    base = git(toy_repo, "rev-parse", "HEAD")
    linked = tmp_path / "wt" / "b01"
    ag.worktree_add(toy_repo, linked, base)
    assert git(linked, "rev-parse", "HEAD") == base
    (linked / "src/value.txt").write_text("1\n", encoding="utf-8")
    git(linked, "commit", "-q", "-am", "smaller")
    child = git(linked, "rev-parse", "HEAD")
    assert ag.is_ancestor(toy_repo, base, child) and not ag.is_ancestor(toy_repo, child, base)
    assert ag.tree_of(toy_repo, child) == git(toy_repo, "rev-parse", f"{child}^{{tree}}")
    assert b"src/value.txt" in ag.diff_tree_raw(toy_repo, base, child)
    assert ag.object_exists(toy_repo, child) and not ag.object_exists(toy_repo, "1" * 40)

    ref = "refs/autoresearch/c/sub/sub-0001"
    assert ag.ref_value(toy_repo, ref) is None
    ag.create_ref(toy_repo, ref, child)
    assert ag.ref_value(toy_repo, ref) == child
    with pytest.raises(ExternalError):
        ag.create_ref(toy_repo, ref, base)  # create-only
    with pytest.raises(ExternalError):
        ag.cas_ref(toy_repo, ref, base, base)  # the old value does not match
    ag.cas_ref(toy_repo, ref, base, child)
    assert ag.ref_value(toy_repo, ref) == base

    (linked / "scratch.txt").write_text("x", encoding="utf-8")
    assert not ag.worktree_remove(toy_repo, linked, force=False)  # git refuses a dirty tree
    assert linked.exists()
    assert ag.worktree_remove(toy_repo, linked, force=True)
    assert not linked.exists()
    assert [path.resolve() for path in ag.worktree_paths(toy_repo)] == [toy_repo.resolve()]


def test_ancestry_of_an_unknown_commit_and_a_git_that_cannot_start(
    toy_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(ExternalError) as raised:
        ag.is_ancestor(toy_repo, "1" * 40, "HEAD")
    assert raised.value.code == "git_failed"
    monkeypatch.setenv("PATH", "")
    with pytest.raises(ExternalError):
        ag.object_exists(toy_repo, "HEAD")


def test_is_tree_tells_a_directory_from_a_file_or_nothing(toy_repo: Path) -> None:
    assert ag.is_tree(toy_repo, "HEAD", "traces")
    assert not ag.is_tree(toy_repo, "HEAD", "traces/dev.jsonl")
    assert not ag.is_tree(toy_repo, "HEAD", "absent")

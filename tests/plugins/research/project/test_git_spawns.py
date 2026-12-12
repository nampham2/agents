"""How many `git` children the plugin's own queries spawn, and that the answers did not change.

Each test pins the value a call returns (written out, not computed by the code under test) and the most `git`
processes it may start. The counts are of `subprocess.run` calls whose program is `git`, so they are the same
on every host and need no timing.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import workspace_context
import workspace_gates as gates
from workspace_lib import WorkspaceError

from tests import templates

ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
    **templates.NO_MAINTENANCE,
}


def git(cwd: Path, *arguments: str) -> str:
    # PATH is read now: the session's macOS git fixture changes it after import.
    done = subprocess.run(
        ["git", "-C", str(cwd), *arguments],
        check=True,
        capture_output=True,
        text=True,
        env={**ENV, "PATH": os.environ.get("PATH", "")},
    )
    return done.stdout.strip()


def init(path: Path, *flags: str) -> Path:
    path.mkdir(parents=True)
    git(path, "init", "-q", "-b", "main", *flags)
    return path


def commit(repo: Path, name: str = "README.md") -> str:
    (repo / name).write_text("hello\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", name)
    return git(repo, "rev-parse", "HEAD")


@contextmanager
def counting() -> Iterator[list[list[str]]]:
    """Every `git` process `subprocess.run` starts while the block runs, as its argv."""
    calls: list[list[str]] = []
    real = subprocess.run

    def spy(argv: Any, *args: Any, **kwargs: Any) -> Any:
        if os.path.basename(str(argv[0])) == "git":
            calls.append([str(item) for item in argv])
        return real(argv, *args, **kwargs)

    with patch.object(subprocess, "run", spy):
        yield calls


def observed(path: Path, **expected: Any) -> dict[str, Any]:
    """The `worktree_observation` of a directory that exists and is no repository, with `expected` set."""
    return {
        "available": True,
        "exists": True,
        "is_repository": False,
        "is_worktree": False,
        "repository": None,
        "toplevel": None,
        "branch": None,
        "head": None,
        "dirty": [],
        **expected,
    }


class TestWorktreeObservationSpawns:
    def test_a_checkout_is_read_with_four_git_calls(self, tmp_path: Path) -> None:
        repo = init(tmp_path / "repo")
        head = commit(repo)
        (repo / "README.md").write_text("changed\n", encoding="utf-8")
        (repo / "new file.txt").write_text("x\n", encoding="utf-8")
        with counting() as calls:
            seen = workspace_context.worktree_observation(repo)
        assert seen == observed(
            repo,
            is_repository=True,
            repository=str(repo),
            toplevel=str(repo),
            branch="main",
            head=head,
            dirty=[" M README.md", '?? "new file.txt"'],
        )
        assert [argv[3] for argv in calls] == ["rev-parse", "rev-parse", "branch", "status"]

    def test_a_subdirectory_reports_the_root_of_its_worktree(self, tmp_path: Path) -> None:
        repo = init(tmp_path / "repo")
        head = commit(repo)
        (repo / "sub dir").mkdir()
        with counting() as calls:
            seen = workspace_context.worktree_observation(repo / "sub dir")
        # Git prints the common directory of a subdirectory relative to it ("../.git"), and the observation joins
        # that to the toplevel: `repository` and `is_worktree` are what the code has always reported there.
        assert seen == observed(
            repo / "sub dir",
            is_repository=True,
            is_worktree=True,
            repository=str(tmp_path),
            toplevel=str(repo),
            branch="main",
            head=head,
        )
        assert len(calls) == 4

    def test_a_linked_worktree_is_told_from_its_repository(self, tmp_path: Path) -> None:
        repo = init(tmp_path / "repo")
        head = commit(repo)
        linked = tmp_path / "linked"
        git(repo, "worktree", "add", "-q", "-b", "feature", str(linked))
        with counting() as calls:
            seen = workspace_context.worktree_observation(linked)
        assert seen == observed(
            linked,
            is_repository=True,
            is_worktree=True,
            repository=str(repo),
            toplevel=str(linked),
            branch="feature",
            head=head,
        )
        assert len(calls) == 4

    def test_a_detached_head_has_no_branch(self, tmp_path: Path) -> None:
        repo = init(tmp_path / "repo")
        head = commit(repo)
        git(repo, "checkout", "-q", "--detach")
        with counting() as calls:
            seen = workspace_context.worktree_observation(repo)
        assert seen == observed(
            repo, is_repository=True, repository=str(repo), toplevel=str(repo), branch="", head=head
        )
        assert len(calls) == 4

    def test_a_repository_without_a_commit_has_no_head(self, tmp_path: Path) -> None:
        repo = init(tmp_path / "repo")
        (repo / "new.txt").write_text("x\n", encoding="utf-8")
        with counting() as calls:
            seen = workspace_context.worktree_observation(repo)
        assert seen == observed(
            repo, is_repository=True, repository=str(repo), toplevel=str(repo), branch="main", head=None,
            dirty=["?? new.txt"],
        )
        assert len(calls) <= 6

    def test_a_path_that_spans_lines_is_read_one_answer_at_a_time(self, tmp_path: Path) -> None:
        repo = init(tmp_path / "line\nbreak")
        head = commit(repo)
        with counting() as calls:
            seen = workspace_context.worktree_observation(repo)
        assert seen == observed(
            repo, is_repository=True, repository=str(repo), toplevel=str(repo), branch="main", head=head
        )
        assert len(calls) <= 10  # more than the 7 it took before: the odd path pays for being asked together first

    @pytest.mark.parametrize("kind", ["not a repository", "bare repository", "inside the .git directory"])
    def test_a_directory_that_is_no_worktree_costs_one_call(self, tmp_path: Path, kind: str) -> None:
        if kind == "not a repository":
            target = tmp_path / "plain"
            target.mkdir()
        elif kind == "bare repository":
            target = tmp_path / "bare.git"
            git(tmp_path, "init", "-q", "--bare", str(target))
        else:
            target = init(tmp_path / "repo") / ".git"
        with counting() as calls:
            seen = workspace_context.worktree_observation(target)
        assert seen == observed(target)
        assert len(calls) == 1

    def test_a_missing_directory_is_not_asked_about(self, tmp_path: Path) -> None:
        with counting() as calls:
            seen = workspace_context.worktree_observation(tmp_path / "missing")
        assert seen == observed(tmp_path / "missing", exists=False)
        assert calls == []

    def test_a_refused_answer_means_git_could_not_be_consulted(self, tmp_path: Path) -> None:
        repo = init(tmp_path / "repo")
        commit(repo)
        real = workspace_context._git

        def refuse(target: Path, *arguments: str) -> "str | None":
            return None if "--absolute-git-dir" in arguments else real(target, *arguments)

        with patch.object(workspace_context, "_git", side_effect=refuse):
            seen = workspace_context.worktree_observation(repo)
        assert seen == observed(repo, available=False)

    def test_a_git_that_cannot_run_means_the_same(self, tmp_path: Path) -> None:
        repo = init(tmp_path / "repo")
        commit(repo)
        with patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("git", 5)):
            seen = workspace_context.worktree_observation(repo)
        assert seen == observed(repo, available=False)


class TestGitObservationSpawns:
    def test_the_metadata_of_a_checkout_is_three_calls(self, tmp_path: Path) -> None:
        repo = init(tmp_path / "repo")
        head = commit(repo)
        with counting() as calls:
            seen = workspace_context.git_observation(repo)
        assert seen["available"] is True
        assert (seen["commit"], seen["branch"], seen["dirty"]) == (head, "main", "")
        assert [argv[3] for argv in calls] == ["rev-parse", "branch", "status"]


class TestCurrentHeadSpawns:
    def test_a_repository_root_is_proved_with_one_call(self, tmp_path: Path) -> None:
        repo = init(tmp_path / "repo")
        head = commit(repo)
        with counting() as calls:
            assert gates.current_head(repo) == head
        assert len(calls) == 1

    def test_a_sha256_repository_gives_its_long_id(self, tmp_path: Path) -> None:
        repo = init(tmp_path / "repo", "--object-format=sha256")
        head = commit(repo)
        assert len(head) == 64
        with counting() as calls:
            assert gates.current_head(repo) == head
        assert len(calls) == 1

    def test_a_path_that_spans_lines_is_checked_one_query_at_a_time(self, tmp_path: Path) -> None:
        repo = init(tmp_path / "line\nbreak")
        head = commit(repo)
        with counting() as calls:
            assert gates.current_head(repo) == head
        assert len(calls) == 4

    def test_a_subdirectory_is_refused_with_the_repository_it_is_in(self, tmp_path: Path) -> None:
        repo = init(tmp_path / "repo")
        commit(repo)
        (repo / "sub").mkdir()
        with pytest.raises(WorkspaceError) as refused:
            gates.current_head(repo / "sub")
        assert str(refused.value) == (
            f"gates-subdirectory: the target {repo / 'sub'} is inside the repository {repo}; the gates read the "
            "whole repository, so record the repository root as the target"
        )

    @pytest.mark.parametrize("kind", ["unborn", "bare"])
    def test_a_repository_without_a_commit_is_refused(self, tmp_path: Path, kind: str) -> None:
        if kind == "unborn":
            target = init(tmp_path / "repo")
        else:
            target = tmp_path / "bare.git"
            git(tmp_path, "init", "-q", "--bare", str(target))
        with pytest.raises(WorkspaceError) as refused:
            gates.current_head(target)
        assert str(refused.value) == (
            f"gates-no-commit: {target} has no commit yet; make an initial commit first, then approve the gates"
        )

    def test_a_directory_that_is_no_repository_is_refused_with_the_git_message(self, tmp_path: Path) -> None:
        target = tmp_path / "plain"
        target.mkdir()
        with counting() as calls, pytest.raises(WorkspaceError) as refused:
            gates.current_head(target)
        assert str(refused.value) == (
            f"gates-no-repository: {target} is not a Git repository (git rev-parse failed in {target}: "
            "fatal: not a git repository (or any of the parent directories): .git)"
        )
        assert len(calls) <= 2  # the quick check, then the check that names the problem


class TestChangedFilesSpawns:
    def test_no_change_needs_no_text_diff(self, tmp_path: Path) -> None:
        repo = init(tmp_path / "repo")
        base = commit(repo)
        with counting() as calls:
            assert gates.changed_files(repo, base) == []
        diffs = [argv for argv in calls if "diff" in argv]
        assert len(diffs) == 3  # base to HEAD and base to the index (forced paths), then the raw listing
        assert len(calls) == 8

    def test_a_change_is_still_read_as_text(self, tmp_path: Path) -> None:
        repo = init(tmp_path / "repo")
        base = commit(repo)
        (repo / "README.md").write_text("hello\nmore\n", encoding="utf-8")
        with counting() as calls:
            changes = gates.changed_files(repo, base)
        assert [(item.path, item.status, sorted(item.added)) for item in changes] == [("README.md", "modified", [2])]
        assert len(calls) == 10  # the sizes of the changed blobs are asked for, so the text diff is the tenth

"""T06: a worktree merge record refuses an empty PR diff, and closure refuses a moved branch head."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
import workspace_delivery
import workspace_goldfish as goldfish
import workspace_lib
from workspace_lib import WorkspaceError
from workspace_session import update_project_data
from workspace_workflows import workflow

from tests.plugins.research.project.test_delivery import op
from tests.plugins.research.project.test_goldfish import CODE_TASK, open_round, report
from tests.plugins.research.project.test_goldfish import close as close_round
from tests.plugins.research.project.test_lifecycle_commands import done, request
from tests.plugins.research.project.test_worktrees import (
    REFLECTION,
    add_worktree,
    close,
    git,
    load_state,
    make_project,
    make_repository,
    record,
)

GATE = "goldfish gate 'diff':"
BRANCH = "npham/2026-01-01-001-x"
PROSE_TASK = {
    "id": "T01", "name": "Notes", "success_criteria": "ok", "verification": "check",
    "effect": {"kind": "local_write", "description": "edit"},
    "outputs": [{"root": "target", "path": "notes.md", "required": True}],
}


@pytest.fixture
def gated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(workspace_lib, "GOLDFISH_FROM", "2000-01-01T00:00:00+00:00")


def write_state(project: Path, state: dict[str, Any]) -> None:
    (project / "project.json").write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")


def commit_file(linked: Path, name: str) -> str:
    (linked / name).write_text(name + "\n", encoding="utf-8")
    git(linked, "add", "-A")
    git(linked, "commit", "-q", "-m", name)
    return git(linked, "rev-parse", "HEAD")


def empty_commit(linked: Path) -> str:
    git(linked, "commit", "-q", "--allow-empty", "-m", "no changes")
    return git(linked, "rev-parse", "HEAD")


def passed_diff_round(project: Path, linked: Path, commit: str) -> None:
    opened = open_round(project, "diff", ("combined",), worktree=str(linked), commit=commit)
    close_round(project, opened, reports=report(("combined",)))


@pytest.fixture
def delivered(tmp_path: Path) -> tuple[Path, Path, Path]:
    """A gated project with a code task and a recorded worktree carrying a local_only exemption."""
    repository = make_repository(tmp_path)
    linked = add_worktree(repository)
    project = make_project(tmp_path, repository)
    record(project, linked)
    update_project_data(project, {"tasks": [CODE_TASK]}, expected_revision=load_state(project)["revision"])
    op(project, linked, "pull_request", exempt="local_only")
    return project, linked, repository


def merge(project: Path, linked: Path, merged_head: str) -> None:
    op(project, linked, "merge", merge_state="merged", method="squash", evidence="abc123", merged_head=merged_head)


def refused_merge(project: Path, linked: Path, fragment: str, merged_head: str) -> None:
    with pytest.raises(WorkspaceError, match=fragment):
        merge(project, linked, merged_head)
    assert "merge" not in load_state(project)["worktrees"][0]


def targeted(project: Path, target: str) -> None:
    """Put a policy-0 fixture at policy 2 with `delivery_target` set."""
    state = load_state(project)
    state["policy_version"] = 2
    state["delivery_target"] = target
    write_state(project, state)


def test_a_merge_record_with_an_empty_pr_diff_is_refused(
    gated: None, delivered: tuple[Path, Path, Path]
) -> None:
    project, linked, repository = delivered
    base = load_state(project)["worktrees"][0]["base_commit"]
    head = empty_commit(linked)
    assert head != base
    assert git(repository, "rev-parse", f"{base}^{{tree}}") == git(repository, "rev-parse", f"{head}^{{tree}}")
    passed_diff_round(project, linked, head)
    refused_merge(project, linked, rf"{GATE} merged PR diff is empty", head)


def test_a_non_empty_pr_diff_passes_the_merge_gate(gated: None, delivered: tuple[Path, Path, Path]) -> None:
    project, linked, _ = delivered
    head = commit_file(linked, "change.txt")
    passed_diff_round(project, linked, head)
    merge(project, linked, head)
    assert load_state(project)["worktrees"][0]["merge"]["state"] == "merged"


def test_a_pr_target_merge_with_an_empty_pr_diff_is_accepted(
    gated: None, delivered: tuple[Path, Path, Path]
) -> None:
    project, linked, repository = delivered
    targeted(project, "pr")
    base = load_state(project)["worktrees"][0]["base_commit"]
    head = empty_commit(linked)
    assert head != base
    assert git(repository, "rev-parse", f"{base}^{{tree}}") == git(repository, "rev-parse", f"{head}^{{tree}}")
    merge(project, linked, head)
    assert load_state(project)["worktrees"][0]["merge"]["state"] == "merged"


def test_a_release_target_merge_with_an_empty_pr_diff_is_refused(
    gated: None, delivered: tuple[Path, Path, Path]
) -> None:
    project, linked, repository = delivered
    targeted(project, "release")
    base = load_state(project)["worktrees"][0]["base_commit"]
    head = empty_commit(linked)
    assert head != base
    assert git(repository, "rev-parse", f"{base}^{{tree}}") == git(repository, "rev-parse", f"{head}^{{tree}}")
    passed_diff_round(project, linked, head)
    refused_merge(project, linked, rf"{GATE} merged PR diff is empty", head)


def test_an_absent_base_commit_is_refused_never_passing(gated: None, delivered: tuple[Path, Path, Path]) -> None:
    project, linked, _ = delivered
    state = load_state(project)
    state["worktrees"][0]["base_commit"] = "f" * 40
    write_state(project, state)
    head = commit_file(linked, "change.txt")
    passed_diff_round(project, linked, head)
    refused_merge(project, linked, rf"{GATE} commit {'f' * 40} is not in repository", head)


def test_a_malformed_base_commit_is_refused_never_passing(gated: None, delivered: tuple[Path, Path, Path]) -> None:
    project, linked, _ = delivered
    state = load_state(project)
    state["worktrees"][0]["base_commit"] = "abc"
    write_state(project, state)
    head = commit_file(linked, "change.txt")
    passed_diff_round(project, linked, head)
    refused_merge(project, linked, rf"{GATE} commit must be a full lowercase hex object name", head)


def test_a_failed_tree_lookup_refuses_the_merge(
    gated: None, delivered: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    project, linked, _ = delivered
    head = commit_file(linked, "change.txt")
    passed_diff_round(project, linked, head)
    real = goldfish._query

    def refusing(root: Path, *arguments: str) -> "str | None":
        if arguments[0] == "rev-parse" and arguments[-1].endswith("^{tree}"):
            return None
        return real(root, *arguments)

    monkeypatch.setattr(goldfish, "_query", refusing)
    refused_merge(project, linked, rf"{GATE} git could not read the tree ids", head)


def test_a_project_without_a_code_task_skips_the_empty_diff_check(
    gated: None, delivered: tuple[Path, Path, Path]
) -> None:
    project, linked, _ = delivered
    update_project_data(project, {"tasks": [PROSE_TASK]}, expected_revision=load_state(project)["revision"])
    assert not goldfish.has_code_task(load_state(project))
    head = empty_commit(linked)
    passed_diff_round(project, linked, head)
    merge(project, linked, head)
    assert load_state(project)["worktrees"][0]["merge"]["state"] == "merged"


def finished_worktree(tmp_path: Path) -> tuple[Path, Path]:
    repository = make_repository(tmp_path)
    linked = add_worktree(repository)
    project = make_project(tmp_path, repository)
    done(project)
    record(project, linked)
    op(project, linked, "pull_request", exempt="local_only")
    return project, linked


def finalize(project: Path) -> dict[str, Any]:
    payload = request(project, "final-1", reflection=REFLECTION, continuation={"next": "none"})
    return workflow(project, "finalize", payload)


def test_a_branch_moved_after_the_merge_refuses_closure(tmp_path: Path) -> None:
    project, linked = finished_worktree(tmp_path)
    merged_head = commit_file(linked, "merged.txt")
    merge(project, linked, merged_head)
    moved = commit_file(linked, "after.txt")
    assert moved != merged_head
    close(project, linked, "keep")
    with pytest.raises(WorkspaceError, match="moved after the recorded merge"):
        finalize(project)
    assert load_state(project)["status"] != "DONE"


def test_a_branch_amended_after_the_merge_refuses_closure(tmp_path: Path) -> None:
    project, linked = finished_worktree(tmp_path)
    merged_head = commit_file(linked, "merged.txt")
    merge(project, linked, merged_head)
    (linked / "merged.txt").write_text("amended\n", encoding="utf-8")
    git(linked, "add", "-A")
    git(linked, "commit", "-q", "--amend", "--no-edit")
    amended = git(linked, "rev-parse", "HEAD")
    assert amended != merged_head
    assert git(linked, "merge-base", merged_head, amended) not in (merged_head, amended)
    close(project, linked, "keep")
    with pytest.raises(
        WorkspaceError,
        match=rf"moved after the recorded merge: head {amended[:12]} is neither merged_head "
        rf"{merged_head[:12]} nor an ancestor of it",
    ):
        finalize(project)
    assert load_state(project)["status"] != "DONE"


def test_a_gone_branch_with_a_merge_record_closes_cleanly(tmp_path: Path) -> None:
    project, linked = finished_worktree(tmp_path)
    merged_head = commit_file(linked, "merged.txt")
    merge(project, linked, merged_head)
    repository = Path(load_state(project)["worktrees"][0]["repository"])
    git(linked, "checkout", "-q", "--detach")
    git(repository, "branch", "-D", BRANCH)
    assert git(repository, "branch", "--list", BRANCH) == ""
    assert workspace_delivery.closure_findings(load_state(project)) == []


def test_a_merged_head_equal_to_the_branch_head_is_accepted(tmp_path: Path) -> None:
    project, linked = finished_worktree(tmp_path)
    merged_head = commit_file(linked, "merged.txt")
    merge(project, linked, merged_head)
    close(project, linked, "keep")
    finalize(project)
    assert load_state(project)["status"] == "DONE"


def test_a_merged_head_ahead_of_the_branch_head_is_accepted(tmp_path: Path) -> None:
    project, linked = finished_worktree(tmp_path)
    first = commit_file(linked, "first.txt")
    ahead = commit_file(linked, "second.txt")
    merge(project, linked, ahead)
    git(linked, "checkout", "-q", "--detach", first)
    git(linked, "branch", "-f", BRANCH, first)
    assert git(linked, "rev-parse", f"refs/heads/{BRANCH}") == first
    close(project, linked, "keep")
    finalize(project)
    assert load_state(project)["status"] == "DONE"


def test_a_gone_branch_keeps_its_own_error(gated: None, tmp_path: Path) -> None:
    project, _ = finished_worktree(tmp_path)
    entry = {**load_state(project)["worktrees"][0], "branch": "gone-branch"}
    errors = goldfish.delivery_gate_errors(project, load_state(project), entry, "closure", {})
    assert errors == [
        f"{GATE} branch gone-branch no longer exists in {entry['repository']} and no round exists"
    ]


def test_a_fix_commits_merge_with_an_empty_pr_diff_is_refused(
    gated: None, delivered: tuple[Path, Path, Path]
) -> None:
    project, linked, repository = delivered
    base = load_state(project)["worktrees"][0]["base_commit"]
    reviewed = commit_file(linked, "change.txt")
    passed_diff_round(project, linked, reviewed)
    git(linked, "rm", "-q", "change.txt")
    git(linked, "commit", "-q", "-m", "revert")
    head = git(linked, "rev-parse", "HEAD")
    assert head not in (base, reviewed)
    assert git(repository, "rev-parse", f"{base}^{{tree}}") == git(repository, "rev-parse", f"{head}^{{tree}}")
    with pytest.raises(WorkspaceError, match=rf"{GATE} merged PR diff is empty"):
        op(project, linked, "merge", merge_state="merged", method="squash", evidence="abc123",
           merged_head=head, fix_commits=[head])
    assert "merge" not in load_state(project)["worktrees"][0]


def test_a_git_failure_at_closure_adds_no_moved_head_finding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without Git the moved-head check stays silent; worktree_closure_findings carries its own warning."""
    project, linked = finished_worktree(tmp_path)
    merged_head = commit_file(linked, "merged.txt")
    merge(project, linked, merged_head)
    moved = commit_file(linked, "after.txt")
    assert moved != merged_head
    state = load_state(project)
    assert any("moved after the recorded merge" in f for f in workspace_delivery.closure_findings(state))

    def unavailable(*arguments: object) -> None:
        raise OSError("no git")

    monkeypatch.setattr(workspace_delivery, "_git", unavailable)
    assert workspace_delivery.closure_findings(state) == []


def test_a_git_timeout_at_closure_adds_no_moved_head_finding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, linked = finished_worktree(tmp_path)
    merged_head = commit_file(linked, "merged.txt")
    merge(project, linked, merged_head)
    moved = commit_file(linked, "after.txt")
    assert moved != merged_head
    state = load_state(project)
    assert any("moved after the recorded merge" in f for f in workspace_delivery.closure_findings(state))

    def slow(*arguments: object) -> None:
        raise subprocess.TimeoutExpired("git", 5)

    monkeypatch.setattr(workspace_delivery, "_git", slow)
    assert workspace_delivery.closure_findings(state) == []

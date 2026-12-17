"""The first-commit window: the first target task starts with no MR while the branch is at most one commit ahead."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import workspace_delivery
from workspace_delivery import closure_findings, removal_findings, start_findings
from workspace_lib import WorkspaceError, delivery_rules
from workspace_operations import task_operation
from workspace_session import update_project_data
from workspace_workflows import workflow

from tests.plugins.research.project.test_delivery import (
    URL,
    fetched,
    gated,
    linked,
    op,
    repository,
)
from tests.plugins.research.project.test_lifecycle_commands import planned
from tests.plugins.research.project.test_workflow_automation import task
from tests.plugins.research.project.test_worktrees import git, load_state, make_project, record

__all__ = ["gated", "linked", "repository"]


def writer(task_id: str, depends_on: list[str] | None = None, root: str = "target") -> dict[str, Any]:
    item = task(task_id, depends_on=depends_on)
    item["outputs"] = [{"root": root, "path": f"{task_id}.txt", "required": False}]
    item["effect"] = {"kind": "local_write", "description": f"Edit {task_id}"}
    return item


def make_plan(tmp_path: Path, repository: Path, linked: Path, tasks: list[dict[str, Any]]) -> Path:
    git(repository, "remote", "add", "origin", "https://github.com/o/r.git")
    fetched(repository)
    project = make_project(tmp_path, repository)
    planned(project)
    with patch("workspace_delivery.mr_gate_errors", return_value=([], [])):
        update_project_data(project, {"tasks": tasks}, expected_revision=1)
    record(project, linked)
    return project


def chain(tmp_path: Path, repository: Path, linked: Path) -> Path:
    tasks = [writer("T01"), writer("T02", ["T01"]), writer("T03", ["T02"])]
    return make_plan(tmp_path, repository, linked, tasks)


def revision(project: Path) -> int:
    return load_state(project)["revision"]


def start(project: Path, task_id: str) -> dict[str, Any]:
    return task_operation(project, "start", task_id, expected_revision=revision(project))


def commit(linked: Path, name: str) -> None:
    (linked / name).write_text(name, encoding="utf-8")
    git(linked, "add", name)
    git(linked, "commit", "-q", "-m", name)


def finish_next(project: Path, task_id: str, successor: str) -> dict[str, Any]:
    checks = [{"task": task_id, "argv": ["true"]}]
    result = workflow(project, "verify", {"id": f"check-{task_id.lower()}", "checks": checks})
    record_id = result["attempts"][0]["result"]["record_id"]
    return task_operation(
        project,
        "finish",
        task_id,
        expected_revision=revision(project),
        evidence_record_ids=[record_id],
        start_next=successor,
    )


def test_f1_the_first_task_starts_then_the_pr_unlocks_the_rest(
    tmp_path: Path, repository: Path, linked: Path, gated: None
) -> None:
    project = chain(tmp_path, repository, linked)
    start(project, "T01")
    commit(linked, "first.txt")
    before = load_state(project)
    with pytest.raises(WorkspaceError, match=r"T02 writes to the target: .*no merge request"):
        finish_next(project, "T01", "T02")
    assert load_state(project)["tasks"] == before["tasks"]
    op(project, linked, "pull_request", host="github", url=URL, number=7)
    finish_next(project, "T01", "T02")
    assert {t["id"]: t["status"] for t in load_state(project)["tasks"]}["T02"] == "RUNNING"


def test_f2_a_second_target_task_before_the_pr_is_refused(
    tmp_path: Path, repository: Path, linked: Path, gated: None
) -> None:
    project = make_plan(tmp_path, repository, linked, [writer("T01"), writer("T02"), writer("T03")])
    start(project, "T01")
    with pytest.raises(WorkspaceError, match="has no merge request; commit and push the branch"):
        start(project, "T02")
    commit(linked, "first.txt")
    with pytest.raises(WorkspaceError, match="has no merge request; commit and push the branch"):
        start(project, "T02")
    state = load_state(project)
    assert {t["id"]: t["status"] for t in state["tasks"]}["T02"] != "RUNNING"
    state["tasks"][0]["status"] = "DONE"
    assert "no merge request" in start_findings(state, state["tasks"][1])[0]
    state["tasks"][0]["status"] = "BLOCKED"
    assert "no merge request" in start_findings(state, state["tasks"][1])[0]


def test_f2b_a_blocked_first_task_restarts_inside_the_window(
    tmp_path: Path, repository: Path, linked: Path, gated: None
) -> None:
    project = make_plan(tmp_path, repository, linked, [writer("T01"), writer("T02")])
    start(project, "T01")
    commit(linked, "one.txt")
    task_operation(project, "block", "T01", expected_revision=revision(project), reason="push failed")
    state = load_state(project)
    assert {t["id"]: t["status"] for t in state["tasks"]}["T01"] == "BLOCKED"
    assert start_findings(state, state["tasks"][0]) == []
    start(project, "T01")
    task_operation(project, "block", "T01", expected_revision=revision(project), reason="push failed again")
    commit(linked, "two.txt")
    state = load_state(project)
    findings = start_findings(state, state["tasks"][0])
    assert findings and "commit and push the branch" in findings[0]
    with pytest.raises(WorkspaceError, match="commit and push the branch"):
        start(project, "T01")


def test_f2c_a_non_target_first_task_leaves_the_window_open(
    tmp_path: Path, repository: Path, linked: Path, gated: None
) -> None:
    project = make_plan(tmp_path, repository, linked, [writer("T01", root="workspace"), writer("T02")])
    start(project, "T01")
    state = load_state(project)
    assert start_findings(state, state["tasks"][1]) == []
    start(project, "T02")
    assert {t["id"]: t["status"] for t in load_state(project)["tasks"]}["T02"] == "RUNNING"


def test_f3_the_commit_bound(tmp_path: Path, repository: Path, linked: Path, gated: None) -> None:
    project = make_plan(tmp_path, repository, linked, [writer("T01")])
    commit(linked, "one.txt")
    start(project, "T01")
    state = load_state(project)
    assert start_findings(state, state["tasks"][0]) == []
    commit(linked, "two.txt")
    findings = start_findings(state, state["tasks"][0])
    assert findings and "commit and push the branch" in findings[0]


def test_f4_a_failed_push_leaves_the_window_shut_for_the_next_task(
    tmp_path: Path, repository: Path, linked: Path, gated: None
) -> None:
    project = chain(tmp_path, repository, linked)
    start(project, "T01")
    commit(linked, "first.txt")
    # The push fails: no MR is recorded and the branch stays one commit ahead, so T01 may still be
    # restarted, but T02 may not start.
    with pytest.raises(WorkspaceError, match=r"T02 writes to the target: .*no merge request"):
        finish_next(project, "T01", "T02")
    state = load_state(project)
    statuses = {t["id"]: t["status"] for t in state["tasks"]}
    assert statuses["T02"] != "RUNNING"
    assert start_findings(state, state["tasks"][0]) == []
    commit(linked, "second.txt")
    assert start_findings(state, state["tasks"][0])


def test_f5_a_missing_pr_still_blocks_closure_and_removal(
    tmp_path: Path, repository: Path, linked: Path, gated: None
) -> None:
    project = make_plan(tmp_path, repository, linked, [writer("T01")])
    start(project, "T01")
    state = load_state(project)
    assert any("no pull_request or pr_exemption" in f for f in closure_findings(state))
    assert removal_findings(state["worktrees"][0], rules=delivery_rules(state))


def test_f6_unreadable_git_or_no_base_commit_refuses(
    tmp_path: Path, repository: Path, linked: Path, gated: None
) -> None:
    project = make_plan(tmp_path, repository, linked, [writer("T01")])
    state = load_state(project)
    current = state["tasks"][0]
    assert start_findings(state, current) == []
    assert start_findings(state) != []
    with patch.object(workspace_delivery, "_git", return_value=None):
        assert start_findings(state, current) != []
    with patch.object(workspace_delivery, "_git", return_value="many"):
        assert start_findings(state, current) != []
    state["worktrees"][0].pop("base_commit")
    assert start_findings(state, current) != []


def test_f7_targets(tmp_path: Path, repository: Path, linked: Path, gated: None) -> None:
    project = make_plan(tmp_path, repository, linked, [writer("T01")])
    state = load_state(project)
    current = state["tasks"][0]
    for target in ("merged", "release"):
        assert start_findings({**state, "policy_version": 2, "delivery_target": target}, current) == []
    assert start_findings({**state, "policy_version": 2, "delivery_target": "local"}, current) == []
    assert start_findings({**state, "policy_version": 2, "delivery_target": "research"}, current)


def test_f8_a_recorded_pr_and_a_non_writer(
    tmp_path: Path, repository: Path, linked: Path, gated: None
) -> None:
    project = make_plan(tmp_path, repository, linked, [writer("T01"), writer("T02", root="workspace")])
    state = load_state(project)
    start(project, "T02")
    op(project, linked, "pull_request", host="github", url=URL, number=7)
    state = load_state(project)
    assert start_findings(state, state["tasks"][0]) == []


def test_f9_worktrees_doc_has_no_empty_commit() -> None:
    from tests.conftest import REPO_ROOT

    text = (REPO_ROOT / "plugins/research/skills/project/references/worktrees.md").read_text(encoding="utf-8")
    assert "--allow-empty" not in text
    assert text.index("Record it:") < text.index("After the first real commit")

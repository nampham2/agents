"""Small updates preserve transaction guards; resume context stays small as history grows."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch

import manage_workspace
import pytest
from workspace_durability import _task_base
from workspace_lib import (
    WorkspaceError,
    allocate_project,
    atomic_write_json,
    document_sha256,
    read_text,
    record_evidence,
    validate_project,
)
from workspace_session import next_move, prepare_update, project_context, update_project, update_project_data

from tests.conftest import REPO_ROOT, backdate_project
from tests.plugins.research.project.test_workspace import WorkspaceFixture
from tests.plugins.research.project.test_workspace_gates import git


@pytest.fixture
def fixture(tmp_path: Path) -> WorkspaceFixture:
    result = WorkspaceFixture(tmp_path)
    state = result.state("PLANNING")
    state["tasks"] = []
    atomic_write_json(result.project_dir / "project.json", state)
    return result


def change(fixture: WorkspaceFixture, changes: dict[str, Any], revision: int) -> dict[str, Any]:
    path = fixture.workspace_root / "patch.json"
    atomic_write_json(path, changes)
    return update_project(fixture.project_dir, path, expected_revision=revision)


def task(task_id: str = "T01") -> dict[str, Any]:
    return {
        "id": task_id,
        "name": "Verify output",
        "success_criteria": "Output has expected contents",
        "verification": "Run the output check",
        "effect": {"kind": "none"},
        "outputs": [{"root": "target", "path": "out.txt", "required": True}],
    }


def aligning_state(**fields: Any) -> dict[str, Any]:
    return {
        "status": "ALIGNING", "tasks": [], "options": {"mode": "lightweight", "coordinator": True},
        "policy_version": 7, "opt_in": {"id": "optin-1"}, **fields,
    }


def test_aligning_in_lightweight_mode_stops_even_when_a_delivery_target_is_recorded() -> None:
    """A delivery target is not an alignment record: it says where delivery goes, not that the user agreed.

    The gate reads the requirements, planning and alignment confirmations, so the advice keeps stopping
    until they are recorded, whichever target is set.
    """
    move = next_move(aligning_state(delivery_target="release"))
    assert (move["continue"], move["stop_reason"]) == (None, "user-decision")
    assert "workflow confirm" in move["move_detail"]


def test_aligning_in_lightweight_mode_names_the_standing_consent() -> None:
    move = next_move(aligning_state())
    assert (move["continue"], move["stop_reason"]) == (None, "user-decision")
    assert "workflow confirm" in move["move_detail"]
    assert "optin-1" in move["move_detail"]
    assert "standing consent" in move["move_detail"]
    assert "user's agreement" not in move["move_detail"]


def test_aligning_in_normal_mode_still_stops_for_the_user() -> None:
    state = aligning_state(options={"coordinator": True})
    del state["opt_in"]
    assert next_move(state) == {
        "continue": None,
        "stop_reason": "user-decision",
        "move_detail": "requirements and design need the user's agreement before planning",
    }


def test_an_update_that_starts_a_task_records_its_base(tmp_path: Path, current_mode: str) -> None:
    """A patch that sets a task RUNNING is a start, so it records the assignment base like `task start`."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "out.txt").write_text("one\n", encoding="utf-8")
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "initial")
    state: dict[str, Any] = {
        "schema_version": 4,
        "created": "2026-12-14T00:00:00+00:00",
        "policy_version": 7,
        "options": {"mode": "lightweight"},
        "working_directory": str(repo),
        "worktrees": [
            {"repository": str(repo), "path": str(repo), "kind": "existing", "role": "target", "status": "active"}
        ],
        "tasks": [{**task(), "status": "TODO", "block_generation": 0, "assignment_counter": 0}],
    }
    candidate = prepare_update(state, {"tasks": [{"id": "T01", "status": "RUNNING"}]})
    started = candidate["tasks"][0]
    assert started["start_bases"] == [
        {"path": str(repo), "commit": git(repo, "rev-parse", "HEAD"), "changed": []}
    ]
    # The stamp makes the recorded base readable: without it the reader ignores the entry.
    assert isinstance(started["started_at"], str)
    assert _task_base(candidate, started, repo) == git(repo, "rev-parse", "HEAD")


def test_small_updates_execute_verify_and_close(fixture: WorkspaceFixture) -> None:
    first, second = task(), task("T02")
    second["depends_on"] = ["T01"]
    state = change(fixture, {"tasks": [first, second]}, 0)
    assert state["tasks"][0]["authorization"]["status"] == "not_required"
    state = change(fixture, {"status": "EXECUTING", "tasks": [{"id": "T01", "status": "RUNNING"}]}, 1)
    assert state["current_tasks"] == ["T01"]
    assert record_evidence(fixture.project_dir, "T01", [sys.executable, "-c", "print('checked output')"]) == 0
    evidence = [{"root": "workspace", "path": "evidence.md", "anchor": "T01"}]
    state = change(
        fixture,
        {
            "tasks": [
                {"id": "T01", "status": "DONE", "evidence": evidence},
                {"id": "T02", "status": "RUNNING"},
            ]
        },
        2,
    )
    assert state["current_tasks"] == ["T02"]
    assert state["tasks"][1]["depends_on"] == ["T01"]
    history = state["tasks"][0]
    state = change(fixture, {"status": "DONE", "tasks": [{"id": "T02", "status": "DONE", "evidence": evidence}]}, 3)
    assert state["current_tasks"] == []
    assert state["tasks"][0] == history
    assert validate_project(fixture.project_dir, close=True, check_index=True).valid


def test_rejects_stale_update_and_terminal_rewrite(fixture: WorkspaceFixture) -> None:
    change(fixture, {"tasks": [task()]}, 0)
    original = (fixture.project_dir / "project.json").read_bytes()
    with pytest.raises(WorkspaceError, match="revision conflict"):
        change(fixture, {"title": "Lost update"}, 0)
    assert (fixture.project_dir / "project.json").read_bytes() == original
    change(fixture, {"tasks": [{"id": "T01", "status": "SKIPPED", "skip_reason": "User withdrew this work"}]}, 1)
    with pytest.raises(WorkspaceError, match="terminal task history"):
        change(fixture, {"tasks": [{"id": "T01", "name": "Rewrite history"}]}, 2)


def test_external_defaults_never_grant_consent(fixture: WorkspaceFixture) -> None:
    external = task()
    external["effect"] = {"kind": "external", "description": "Publish the guide"}
    state = change(fixture, {"tasks": [external]}, 0)
    assert state["tasks"][0]["authorization"]["status"] == "pending"
    assert state["tasks"][0]["authorization"]["required"] is True
    assert project_context(fixture.project_dir)["ready"] == []
    with pytest.raises(WorkspaceError, match="explicit authorization"):
        change(fixture, {"status": "EXECUTING", "tasks": [{"id": "T01", "status": "RUNNING"}]}, 1)


def test_missing_outputs_and_evidence_still_prevent_completion(fixture: WorkspaceFixture) -> None:
    change(fixture, {"status": "EXECUTING", "tasks": [{**task(), "status": "RUNNING"}]}, 0)
    with pytest.raises(WorkspaceError, match="evidence"):
        change(fixture, {"tasks": [{"id": "T01", "status": "DONE"}]}, 1)
    (fixture.target_dir / "out.txt").unlink()
    with pytest.raises(WorkspaceError, match="output"):
        change(
            fixture,
            {
                "tasks": [
                    {
                        "id": "T01",
                        "status": "DONE",
                        "evidence": [
                            {"root": "workspace", "path": "evidence.md", "anchor": None},
                        ],
                    }
                ]
            },
            1,
        )


@pytest.mark.parametrize(
    "changes, message",
    [
        ({"current_tasks": []}, "unsupported update fields"),
        ({"tasks": {}}, "array"),
        ({"tasks": [None]}, "non-empty id"),
        ({"tasks": [{"id": ""}]}, "non-empty id"),
        ({"tasks": [task(), task()]}, "duplicate task"),
        ({"tasks": [{"id": "T01"}]}, "explicit effect.kind"),
        ({"tasks": [{**task(), "effect": {"kind": []}}]}, "explicit effect.kind"),
        ({"tasks": [{**task(), "surprise": True}]}, "unexpected fields"),
    ],
)
def test_malformed_patches_leave_state_unchanged(
    fixture: WorkspaceFixture, changes: dict[str, Any], message: str
) -> None:
    original = (fixture.project_dir / "project.json").read_bytes()
    with pytest.raises(WorkspaceError, match=message):
        change(fixture, changes, 0)
    assert (fixture.project_dir / "project.json").read_bytes() == original


def test_resume_payload_does_not_grow_with_completed_history(fixture: WorkspaceFixture) -> None:
    state = fixture.state("EXECUTING")
    state["tasks"] = [fixture.task(f"H{i}") for i in range(200)]
    state["tasks"].extend(fixture.task(f"T{i}", "TODO") for i in range(12))
    state["tasks"][-1].update(status="BLOCKED", block_reason="Need a decision")
    state["tasks"][-2].update(status="RUNNING")
    state["current_tasks"] = ["T10"]
    atomic_write_json(fixture.project_dir / "project.json", state)
    (fixture.project_dir / "spec.md").write_text(
        "## Current specification\n\n" + "x" * 7000 + "\n## Decision history\nPRIVATE_OLD_HISTORY",
        encoding="utf-8",
    )
    result = project_context(fixture.project_dir)
    assert result["task_counts"]["DONE"] == 200
    assert len(result["tasks"]) == 5
    assert result["tasks"][0]["id"] == "T10"
    assert result["tasks"][1]["id"] == "T11"
    assert result["omitted_active_tasks"] == 7
    assert result["omitted_ready_tasks"] == 5
    assert result["spec_truncated"] is True
    assert len(result["spec"]) == 6000
    assert "PRIVATE_OLD_HISTORY" not in json.dumps(result)
    assert "selected_task" not in result
    assert len(json.dumps(result)) < 8500
    selected = project_context(fixture.project_dir, task_id="H199")
    assert selected["selected_task"] == state["tasks"][199]
    with pytest.raises(WorkspaceError, match="unknown task"):
        project_context(fixture.project_dir, task_id="absent")
    with pytest.raises(WorkspaceError, match="limit"):
        project_context(fixture.project_dir, limit=0)


def test_context_missing_spec_and_invalid_state(fixture: WorkspaceFixture) -> None:
    (fixture.project_dir / "spec.md").unlink()
    assert project_context(fixture.project_dir)["spec"] == ""
    state = fixture.state("PLANNING")
    state["tasks"] = [None]
    atomic_write_json(fixture.project_dir / "project.json", state)
    with pytest.raises(WorkspaceError, match="invalid project state"):
        project_context(fixture.project_dir)
    state["schema_version"] = 2
    atomic_write_json(fixture.project_dir / "project.json", state)
    with pytest.raises(WorkspaceError, match="legacy state"):
        project_context(fixture.project_dir)


def test_worker_context_keeps_task_and_direct_dependencies_only(fixture: WorkspaceFixture) -> None:
    state = fixture.state("EXECUTING")
    dependency = fixture.task("D01")
    selected = fixture.task("T01", "RUNNING")
    selected.update(depends_on=["D01"], success_criteria="Important requirement. " * 400)
    state.update(tasks=[dependency, selected], current_tasks=["T01"])
    atomic_write_json(fixture.project_dir / "project.json", state)
    # Neither the specification nor evidence contents belong in a worker projection.
    (fixture.project_dir / "spec.md").write_bytes(b"\xff")
    (fixture.project_dir / "evidence.md").write_bytes(b"\xff")
    before = (fixture.project_dir / "project.json").read_bytes()
    result = project_context(fixture.project_dir, task_id="T01", worker=True)
    assert result["selected_task"] == selected  # Requirements must never be silently truncated.
    assert result["dependencies"] == [
        {key: dependency[key] for key in ("id", "name", "status", "outputs", "evidence", "receipts")}
    ]
    assert result["roots"] == {
        "target": str(fixture.target_dir),
        "workspace": str(fixture.project_dir),
        "workspace_root": str(fixture.workspace_root),
    }
    assert result["revision"] == 0
    assert result["specification"]["path"] == "spec.md"
    assert result["context_required"]
    assert not {"spec", "tasks", "task_counts", "ready", "review"} & result.keys()
    assert (fixture.project_dir / "project.json").read_bytes() == before
    state["tasks"].extend(fixture.task(f"H{i}") for i in range(200))
    atomic_write_json(fixture.project_dir / "project.json", state)
    assert project_context(fixture.project_dir, task_id="T01", worker=True) == result


def test_worker_context_preserves_pending_authorization_and_unsatisfied_dependencies(fixture: WorkspaceFixture) -> None:
    external = task("T02")
    external.update(effect={"kind": "external", "description": "Publish"}, depends_on=["T01"])
    change(fixture, {"tasks": [task(), external]}, 0)
    result = project_context(fixture.project_dir, task_id="T02", worker=True)
    assert result["selected_task"]["authorization"]["status"] == "pending"
    assert result["dependencies"][0]["status"] == "TODO"
    assert result["status"] == "PLANNING"
    with pytest.raises(WorkspaceError, match="requires --task"):
        project_context(fixture.project_dir, worker=True)
    with pytest.raises(WorkspaceError, match="unknown task"):
        project_context(fixture.project_dir, task_id="absent", worker=True)
    state = fixture.state("PLANNING")
    state["tasks"] = [None]
    atomic_write_json(fixture.project_dir / "project.json", state)
    with pytest.raises(WorkspaceError, match="invalid project state"):
        project_context(fixture.project_dir, task_id="T01", worker=True)


def test_a_title_update_rewrites_only_the_h1_lines(fixture: WorkspaceFixture) -> None:
    spec, briefing = fixture.project_dir / "spec.md", fixture.project_dir / "briefing.md"
    briefing.write_text("# Test project \u2014 briefing\n\n## Question\n\nUnchanged.\n", encoding="utf-8")
    before = spec.read_text(encoding="utf-8")
    change(fixture, {"title": "Renamed"}, 0)
    after = spec.read_text(encoding="utf-8")
    assert after == "# Renamed" + before[before.index("\n"):]
    assert briefing.read_text(encoding="utf-8") == "# Renamed \u2014 briefing\n\n## Question\n\nUnchanged.\n"


def test_a_title_update_inserts_an_h1_when_there_is_none(fixture: WorkspaceFixture) -> None:
    spec = fixture.project_dir / "spec.md"
    spec.write_text("## Current specification\n\nProduce the output.\n", encoding="utf-8")
    change(fixture, {"title": "Renamed"}, 0)
    assert spec.read_text(encoding="utf-8") == "# Renamed\n## Current specification\n\nProduce the output.\n"


def test_a_title_update_leaves_an_already_matching_h1_alone(fixture: WorkspaceFixture) -> None:
    spec = fixture.project_dir / "spec.md"
    spec.write_text("# Test project\n\n## Current specification\n\nProduce the output.\n", encoding="utf-8")
    before = spec.read_bytes()
    change(fixture, {"title": "Test project"}, 0)
    assert spec.read_bytes() == before


def test_a_title_update_returns_the_retitled_document_tokens(fixture: WorkspaceFixture) -> None:
    spec, briefing = fixture.project_dir / "spec.md", fixture.project_dir / "briefing.md"
    briefing.write_text("# Test project \u2014 briefing\n\n## Question\n\nUnchanged.\n", encoding="utf-8")
    result = change(fixture, {"title": "Renamed"}, 0)
    assert result["title_documents"] == {
        name: document_sha256(read_text(path, preserve_newlines=True))
        for name, path in (("spec.md", spec), ("briefing.md", briefing))
    }


def test_a_failed_title_rerender_leaves_the_update_retryable(fixture: WorkspaceFixture) -> None:
    spec = fixture.project_dir / "spec.md"
    before = spec.read_bytes()
    with patch("workspace_documents.atomic_write_text", side_effect=OSError("no space left")):
        with pytest.raises(WorkspaceError, match="cannot re-render the title"):
            update_project_data(fixture.project_dir, {"title": "Renamed"}, expected_revision=0)
    state = json.loads((fixture.project_dir / "project.json").read_text(encoding="utf-8"))
    assert state["title"] == "Test project" and state["revision"] == 0
    assert spec.read_bytes() == before
    retried = update_project_data(fixture.project_dir, {"title": "Renamed"}, expected_revision=0)
    assert retried["title"] == "Renamed" and spec.read_text(encoding="utf-8").startswith("# Renamed\n")


def test_mapping_update_does_not_mutate_the_callers_patch(fixture: WorkspaceFixture) -> None:
    changes = {"title": "New", "tasks": [task()]}
    original = json.loads(json.dumps(changes))
    update_project_data(fixture.project_dir, changes, expected_revision=0)
    assert changes == original


def test_v4_updates_remain_guarded_by_executor_ownership(fixture: WorkspaceFixture) -> None:
    project = allocate_project(fixture.workspace_root, title="V4", working_directory=fixture.target_dir)
    path = fixture.workspace_root / "patch.json"
    atomic_write_json(path, {"status": "PLANNING", "tasks": [task()]})
    update_project(project, path, expected_revision=0)
    state = json.loads((project / "project.json").read_text())
    state["execution"]["coordinator_run"] = "live-run"
    atomic_write_json(project / "project.json", state)
    assert project_context(project)["execution_active"] is True
    assert project_context(project, task_id="T01", worker=True)["execution_active"] is True
    with pytest.raises(WorkspaceError, match="mutating commands are refused"):
        update_project(project, path, expected_revision=1)


def test_cli_context_and_update(fixture: WorkspaceFixture, capsys: pytest.CaptureFixture[str]) -> None:
    path = fixture.workspace_root / "patch.json"
    atomic_write_json(path, {"tasks": [task()]})
    with patch.object(
        sys, "argv", ["research-project", "update", str(fixture.project_dir), str(path), "--expected-revision", "0"]
    ):
        assert manage_workspace.main() == 0
    assert "Committed revision 1" in capsys.readouterr().out
    with patch.object(sys, "argv", ["research-project", "context", str(fixture.project_dir), "--task", "T01"]):
        assert manage_workspace.main() == 0
    assert json.loads(capsys.readouterr().out)["selected_task"]["id"] == "T01"


@pytest.mark.parametrize("surface", ["bin", "skills/project/scripts"])
def test_both_host_launchers_support_small_updates(tmp_path: Path, surface: str) -> None:
    launcher = REPO_ROOT / "plugins/research" / surface / "research-project"
    workspace = tmp_path / "ws"
    workspace.mkdir()
    initialized = subprocess.run(
        [
            str(launcher), "init", "--tag", "test", str(workspace), "--title", "Small",
            "--working-directory", str(tmp_path),
        ],
        text=True,
        capture_output=True,
        check=True,
    )
    project = Path(initialized.stdout.strip())
    backdate_project(project)  # the launcher reads the production cutoff; this test plans without alignment
    assert not (project / "briefing.md").exists()
    path = tmp_path / "patch.json"
    atomic_write_json(path, {"status": "PLANNING", "tasks": [task()]})
    subprocess.run([str(launcher), "update", str(project), str(path), "--expected-revision", "0"], check=True)
    result = subprocess.run([str(launcher), "context", str(project)], text=True, capture_output=True, check=True)
    assert json.loads(result.stdout)["ready"] == ["T01"]
    worker = subprocess.run(
        [str(launcher), "context", str(project), "--task", "T01", "--worker"],
        text=True, capture_output=True, check=True,
    )
    assignment = json.loads(worker.stdout)
    assert assignment["role"] == "worker"
    assert assignment["selected_task"]["id"] == "T01"
    assert assignment["dependencies"] == []
    assert assignment["execution_active"] is False
    assert "spec" not in assignment
    rejected = subprocess.run(
        [str(launcher), "context", str(project), "--worker"], text=True, capture_output=True,
    )
    assert rejected.returncode != 0
    assert "requires --task" in rejected.stderr


# --- the session token handle (T12, card g4WPiSSO) ------------------------------------------------


def test_context_mints_a_token_handle_at_policy_eight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """At policy 8 a context read hands out a handle naming the tokens it returned."""
    import workspace_lib

    monkeypatch.setattr(workspace_lib, "POLICY_VERSIONS", (*workspace_lib.POLICY_VERSIONS, 8))
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.setenv("PI_SESSION_ID", "session-a")
    target = tmp_path / "target"
    target.mkdir()
    project = allocate_project(
        tmp_path / "workspace", title="Policy eight", working_directory=target, create_root=True
    )
    path = project / "project.json"
    state = json.loads(path.read_text(encoding="utf-8"))
    state.update(policy_version=8, delivery_target="local")
    atomic_write_json(path, state)
    result = project_context(project)
    assert result["token_handle"].startswith("th-")
    # The store is a cache: a changed document makes the old handle stale, and it is pruned.
    spec = project / "spec.md"
    spec.write_text(spec.read_text(encoding="utf-8") + "\nAn edit.\n", encoding="utf-8")
    fresh = project_context(project)["token_handle"]
    assert fresh != result["token_handle"]
    assert [path.stem for path in (project / ".operations/handles").glob("th-*.json")] == [fresh]
    # A damaged cache file is skipped, never fatal to the read it was meant to speed up.
    handles = project / ".operations/handles"
    (handles / "th-000000000000.json").write_text("{not json", encoding="utf-8")
    (handles / "th-111111111111.json").write_text("{}", encoding="utf-8")
    (handles / "th-999999999999.json").write_text(json.dumps({"tokens": {"spec": "stale"}}), encoding="utf-8")
    real_unlink = Path.unlink

    def refuse_one(path: Path, missing_ok: bool = False) -> None:
        if path.name == "th-999999999999.json":
            raise OSError("busy")
        real_unlink(path, missing_ok)

    monkeypatch.setattr(Path, "unlink", refuse_one)
    assert project_context(project)["token_handle"] == fresh
    # A read-only checkout cannot write the cache: the read still succeeds, without a handle.
    monkeypatch.setattr(
        "workspace_session.atomic_write_json", lambda *a, **k: (_ for _ in ()).throw(OSError("read-only"))
    )
    spec.write_text(spec.read_text(encoding="utf-8") + "\nAnother edit.\n", encoding="utf-8")
    assert "token_handle" not in project_context(project)


def test_context_has_no_token_handle_below_policy_eight(fixture: WorkspaceFixture) -> None:
    """A lower-policy project keeps today's payload: no handle key."""
    assert "token_handle" not in project_context(fixture.project_dir)

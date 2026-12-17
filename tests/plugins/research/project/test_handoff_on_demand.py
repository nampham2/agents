"""`handoff.md` on demand: every flow works when the file is absent, and closure writes a default one.

Nothing refreshes the file per save. `workflow checkpoint`, `finish --start-next` and closure write it;
a missing file is legal at resume, in the dashboard, to read and to edit.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import workspace_dashboard as dash
import workspace_lib as lib
from workspace_context import checkpoint_data
from workspace_documents import document_snapshot, edit_document
from workspace_lib import WorkspaceError, allocate_project
from workspace_operations import task_operation
from workspace_session import _load_state, validated_project_context
from workspace_workflows import NO_SESSION_NEXT, workflow

from tests.plugins.research.project.test_finalize_staging import PLAIN_REFLECTION
from tests.plugins.research.project.test_finish_checkpoint import evidence, finish
from tests.plugins.research.project.test_lifecycle_commands import done, planned, request
from tests.plugins.research.project.test_worktrees import (
    add_worktree,
    close,
    make_project,
    make_repository,
    record,
)


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "workspace"
    root.mkdir()
    target = tmp_path / "target"
    target.mkdir()
    return allocate_project(root, title="On demand", working_directory=target)


@pytest.fixture
def working(project: Path) -> Path:
    planned(project)
    assert not (project / "handoff.md").exists()
    return project


def handoff_text(project: Path) -> str:
    return (project / "handoff.md").read_text(encoding="utf-8")


def test_resume_with_no_handoff_builds_from_the_records(working: Path) -> None:  # H1
    bundle = workflow(working, "resume", {})
    handoff = next(item for item in bundle["sources"] if item.get("document") == "handoff")
    assert handoff["exists"] is False and handoff["text"] == ""
    assert bundle["freshness"]["status"] == "unknown"
    assert "do_not" not in bundle
    assert bundle["continue"] == "T01" and bundle["move_detail"]
    context = validated_project_context(working)
    assert "handoff_banner" not in context
    assert context["documents"]["handoff"]["exists"] is False
    assert not (working / "handoff.md").exists()


def test_a_checkpoint_creates_the_file_from_a_missing_token(working: Path) -> None:  # H2
    context = validated_project_context(working)
    assert context["documents"]["handoff"]["sha256"] == "missing"
    payload = request(
        working, "cp-1", tokens={"handoff": "missing"},
        continuation={"next": "Start T01", "do_not": "- Do not push: the user has not agreed."},
    )
    workflow(working, "checkpoint", payload)
    assert (working / "handoff.md").exists()
    assert workflow(working, "resume", {})["do_not"].startswith("- Do not push")


def test_finish_start_next_creates_the_file_with_the_move_detail(project: Path) -> None:  # H3
    planned(project)
    task_operation(project, "start", "T01", expected_revision=1)
    assert not (project / "handoff.md").exists()
    result = finish(project, evidence(project), start_next="T02")
    assert result["checkpoint"] == "saved"
    saved = checkpoint_data(project)
    assert saved is not None and saved["continuation"]["next"] == result["move_detail"]


def test_finish_start_next_keeps_a_legacy_note(project: Path) -> None:  # H3, legacy branch
    planned(project)
    task_operation(project, "start", "T01", expected_revision=1)
    (project / "handoff.md").write_text("Old free-form notes.\n", encoding="utf-8")
    result = finish(project, evidence(project), start_next="T02")
    assert result["checkpoint_skipped"] == "legacy handoff"
    assert handoff_text(project) == "Old free-form notes.\n"


def test_the_dashboard_row_and_page_need_no_handoff(working: Path) -> None:  # H4
    row = dash.build_project(working)
    assert row["has_handoff"] is False and row["next"] == ""
    assert row["needs_you_reason"] != "waiting"
    before = dash.fingerprint(working.parent)
    assert len(before) == 64 and int(before, 16) >= 0
    edit_document(working, "handoff", expected_sha256="missing", body="# Handoff\n\nNotes.\n")
    assert dash.fingerprint(working.parent) != before
    page = dash.PAGE.read_text(encoding="utf-8")
    assert '(p.has_handoff ? ["handoff.md"] : [])' in page
    assert page.count('"handoff.md"') == 1


def next_of(project: Path) -> str:
    saved = checkpoint_data(project)
    assert saved is not None
    return str(saved["continuation"]["next"])


def test_finalize_without_handoff_or_continuation_writes_the_default(project: Path) -> None:  # H5
    done(project)
    assert not (project / "handoff.md").exists()
    workflow(project, "finalize", request(project, "close", reflection=PLAIN_REFLECTION))
    assert next_of(project) == NO_SESSION_NEXT


def test_cancel_without_handoff_or_continuation_writes_the_default(working: Path) -> None:  # H5
    workflow(working, "cancel", request(working, "stop", reason="no longer needed"))
    assert _load_state(working)["status"] == "CANCELLED"
    assert next_of(working) == NO_SESSION_NEXT


def test_closure_after_cancel_keeps_the_default(working: Path) -> None:  # H5
    workflow(working, "cancel", request(working, "stop", reason="no longer needed"))
    first = handoff_text(working)
    assert NO_SESSION_NEXT in first
    assert NO_SESSION_NEXT == (
        "No session handoff was written. Run workflow resume and trust project.json and the records."
    )
    assert next_of(working) == NO_SESSION_NEXT and handoff_text(working) == first


def test_maintenance_without_handoff_or_continuation_writes_the_default(project: Path) -> None:  # H5
    done(project)
    workflow(project, "finalize", request(project, "close", reflection=PLAIN_REFLECTION))
    (project / "handoff.md").unlink()
    workflow(project, "maintenance", request(project, "again", reason="one more look"))
    assert next_of(project) == NO_SESSION_NEXT


def test_reconcile_without_handoff_or_continuation_writes_the_default(working: Path) -> None:  # H5
    payload = request(working, "rec", patch={"title": "Renamed"}, decision="Rename the project")
    workflow(working, "reconcile", payload)
    assert next_of(working) == NO_SESSION_NEXT


def test_a_given_continuation_or_existing_handoff_still_wins(working: Path) -> None:  # H5
    workflow(working, "checkpoint", request(working, "cp", continuation={"next": "My own next"}))
    workflow(working, "reconcile", request(working, "rec", patch={"title": "Renamed"}, decision="Rename it"))
    assert next_of(working) == "My own next"
    workflow(working, "cancel", request(working, "stop", reason="x", continuation={"next": "Explicit"}))
    assert next_of(working) == "Explicit"


def test_a_legacy_note_still_blocks_a_closure_without_continuation(working: Path) -> None:  # H5
    (working / "handoff.md").write_text("Old free-form notes.\n", encoding="utf-8")
    with pytest.raises(WorkspaceError, match="legacy handoff"):
        workflow(working, "cancel", request(working, "stop", reason="x"))
    assert handoff_text(working) == "Old free-form notes.\n"


def test_worktree_records_leave_no_handoff(tmp_path: Path) -> None:  # H6
    repository = make_repository(tmp_path)
    linked = add_worktree(repository)
    project = make_project(tmp_path, repository)
    record(project, linked, repository=str(repository))
    close(project, linked, "keep")
    assert not (project / "handoff.md").exists()


def test_read_and_edit_work_on_an_absent_handoff(working: Path) -> None:  # H7
    snapshot = document_snapshot(working, "handoff")
    assert snapshot["exists"] is False and snapshot["document_sha256"] == "missing"
    result = edit_document(working, "handoff", expected_sha256="missing", body="# Handoff\n\nNotes.\n")
    assert result["document_sha256"] and handoff_text(working) == "# Handoff\n\nNotes.\n"
    assert not any("handoff.md" in warning for warning in lib.style_warnings(working, _load_state(working)))


def test_style_warnings_skip_an_absent_handoff(working: Path) -> None:  # H7
    assert not (working / "handoff.md").exists()
    assert not any("handoff.md" in warning for warning in lib.style_warnings(working, _load_state(working)))


def test_a_free_text_handoff_needs_import_legacy_to_checkpoint(working: Path) -> None:  # H8
    edit_document(working, "handoff", expected_sha256="missing", body="Free text note.\n")
    payload = request(working, "cp", continuation={"next": "Go"})
    with pytest.raises(WorkspaceError, match="import_legacy"):
        workflow(working, "checkpoint", payload)
    payload = request(working, "cp", continuation={"next": "Go", "import_legacy": True})
    workflow(working, "checkpoint", payload)
    assert "Free text note." in handoff_text(working)
    saved = checkpoint_data(working)
    assert saved is not None and saved["continuation"]["next"] == "Go"


def test_the_checkpoint_doc_replaces_the_two_handoff_docs() -> None:
    from tests.conftest import REPO_ROOT

    references = REPO_ROOT / "plugins/research/skills/project/references"
    assert not (references / "handoff-writing.md").exists()
    assert not (references / "handoff-verifiers.md").exists()
    text: Any = (references / "session-handoff.md").read_text(encoding="utf-8")
    assert "UNVERIFIED" in text and "do_not" in text and "missing" in text

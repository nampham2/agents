"""Standing consent at the workflow sites (T04, design 4.1 sites 1, 2, 5 to 10 and the settings turn-off).

Where a workflow action needs the user's words, lightweight mode accepts `{"standing": "<opt-in id>"}`: the
normalizer stores it as the ordinary `{source, response}` with `source == "standing:<id>"`, and normal mode refuses
it. `cancel` and `maintenance` need a confirmation in lightweight mode, `worktree close remove` is refused, and a
turn-off of the mode bumps `mode_counters.automated_off`.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import workspace_lib as lib
import workspace_workflows as wf
from workspace_lib import WorkspaceError
from workspace_session import update_project_data
from workspace_workflows import workflow

from tests.plugins.research.project.test_coordinator_gate import _explicit, _files, _project, _revision, _state
from tests.plugins.research.project.test_decide_lightweight import light
from tests.plugins.research.project.test_delivery_targets import USER as TARGET_USER
from tests.plugins.research.project.test_delivery_targets import confirm, drafted, project, retarget, state_of
from tests.plugins.research.project.test_lifecycle_commands import request
from tests.plugins.research.project.test_lightweight_opt_in import opt_in
from tests.plugins.research.project.test_options import USER, settings
from tests.plugins.research.project.test_packets import HEADING
from tests.plugins.research.project.test_worktrees import (
    add_worktree,
    git,
    make_project,
    make_repository,
    record,
)
from tests.plugins.research.project.test_worktrees import close as worktree_close

__all__ = ["drafted", "light", "project"]  # fixtures re-exported for pytest

STANDING = {"standing": "optin-1"}
NORMAL_MODE = r"standing consent needs options\.mode lightweight"
SOURCE = "standing:optin-1"


def _refused(call: Any, project_dir: Path, message: str) -> None:
    before = _files(project_dir)
    with pytest.raises(WorkspaceError, match=message):
        call()
    assert _files(project_dir) == before


# --- site 1: confirm --------------------------------------------------------------------------------------


@pytest.fixture
def seven_drafted(drafted: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(lib, "NEW_PROJECT_POLICY", 7)
    monkeypatch.setattr(wf, "confirm_gate_errors", lambda *args: [])
    state = state_of(drafted)
    state["policy_version"] = 7
    (drafted / "project.json").write_text(json.dumps(state), encoding="utf-8")
    return drafted


def _aligned(project_dir: Path, **fields: Any) -> dict[str, Any]:
    return confirm(project_dir, delivery_target="pr", source=None, response=None, **fields)


def test_confirm_takes_the_standing_form_and_stores_the_citation(seven_drafted: Path) -> None:
    opt_in(seven_drafted)
    _aligned(seven_drafted, standing="optin-1")
    history = (seven_drafted / "spec.md").read_text(encoding="utf-8")
    assert f"source: {SOURCE}" in history and "standing consent of opt-in optin-1" in history
    assert state_of(seven_drafted)["delivery_target"] == "pr"


def test_confirm_refuses_the_standing_form_in_normal_mode_and_mixed(seven_drafted: Path) -> None:
    _refused(lambda: _aligned(seven_drafted, standing="optin-1"), seven_drafted, NORMAL_MODE)
    opt_in(seven_drafted)
    _refused(
        lambda: confirm(seven_drafted, delivery_target="pr", standing="optin-1"), seven_drafted,
        "standing consent replaces source and response",
    )


# --- site 2: retarget -------------------------------------------------------------------------------------


def test_retarget_takes_the_standing_form_and_stores_the_citation(seven_drafted: Path) -> None:
    opt_in(seven_drafted)
    _aligned(seven_drafted, standing="optin-1")
    retarget(seven_drafted, "re-1", "local", confirmation=dict(STANDING))
    assert state_of(seven_drafted)["delivery_target"] == "local"
    assert f"source: {SOURCE}" in (seven_drafted / "spec.md").read_text(encoding="utf-8")


def test_retarget_refuses_the_standing_form_in_normal_mode(seven_drafted: Path) -> None:
    confirm(seven_drafted, delivery_target="pr")
    _refused(lambda: retarget(seven_drafted, "re-1", "local", confirmation=dict(STANDING)), seven_drafted, NORMAL_MODE)
    retarget(seven_drafted, "re-2", "local", confirmation=dict(TARGET_USER))


# --- site 10: authorize -----------------------------------------------------------------------------------


def _destructive(project_dir: Path) -> None:
    update_project_data(project_dir, {"tasks": [{
        "id": "T03", "name": "Drop", "success_criteria": "ok", "verification": "run",
        "effect": {"kind": "destructive", "description": "Drop a table"}, "spec_refs": [HEADING],
    }]}, expected_revision=_revision(project_dir))


def _authorize(project_dir: Path, source: Any) -> dict[str, Any]:
    authorization = {**_explicit(), "source": source}
    identity = f"auth-{_revision(project_dir)}"
    return workflow(project_dir, "authorize", request(project_dir, identity, task="T03", authorization=authorization))


def test_authorize_takes_the_standing_source_and_stores_the_citation(light: Path) -> None:
    _destructive(light)
    _authorize(light, dict(STANDING))
    task = next(item for item in _state(light)["tasks"] if item["id"] == "T03")
    assert task["authorization"]["status"] == "explicit" and task["authorization"]["source"] == SOURCE


def test_authorize_refuses_the_standing_source_in_normal_mode_and_a_written_one(tmp_path: Path) -> None:
    normal = _project(tmp_path, 7)
    _destructive(normal)
    _refused(lambda: _authorize(normal, dict(STANDING)), normal, NORMAL_MODE)
    opt_in(normal)
    _refused(lambda: _authorize(normal, SOURCE), normal, "written by the tool")
    _authorize(normal, "the user's own words")


# --- sites 7 to 9: worktree record, close keep and accept_dirty, close remove ----------------------------------


@pytest.fixture
def worktree_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> "tuple[Path, Path]":
    monkeypatch.setattr(lib, "NEW_PROJECT_POLICY", 7)
    repository = make_repository(tmp_path)
    linked = add_worktree(repository)
    return make_project(tmp_path, repository), linked


def _closure(project_dir: Path) -> dict[str, Any]:
    return _state(project_dir)["worktrees"][0]["closure"]


def test_worktree_record_and_keep_take_the_standing_form(worktree_project: "tuple[Path, Path]") -> None:
    project_dir, linked = worktree_project
    opt_in(project_dir)
    record(project_dir, linked, confirmation=dict(STANDING))
    stored = _state(project_dir)["worktrees"][0]["confirmation"]
    assert stored["source"] == SOURCE and "no new user words" in stored["response"]
    worktree_close(project_dir, linked, "keep", confirmation=dict(STANDING))
    assert _closure(project_dir)["source"] == SOURCE and _closure(project_dir)["decision"] == "keep"


def test_worktree_accept_dirty_takes_the_standing_form(worktree_project: "tuple[Path, Path]") -> None:
    project_dir, linked = worktree_project
    opt_in(project_dir)
    record(project_dir, linked, confirmation=dict(STANDING))
    (linked / "scratch.txt").write_text("dirty\n", encoding="utf-8")
    worktree_close(project_dir, linked, "accept_dirty", confirmation=dict(STANDING))
    assert _closure(project_dir)["source"] == SOURCE and _closure(project_dir)["dirty"]


def test_worktree_standing_form_is_refused_in_normal_mode(worktree_project: "tuple[Path, Path]") -> None:
    project_dir, linked = worktree_project
    _refused(lambda: record(project_dir, linked, confirmation=dict(STANDING)), project_dir, NORMAL_MODE)
    record(project_dir, linked)
    _refused(lambda: worktree_close(project_dir, linked, "keep", confirmation=dict(STANDING)), project_dir, NORMAL_MODE)


def test_worktree_close_remove_is_refused_in_lightweight_and_allowed_in_normal(
    worktree_project: "tuple[Path, Path]",
) -> None:
    project_dir, linked = worktree_project
    record(project_dir, linked)
    opt_in(project_dir)
    _refused(
        lambda: worktree_close(project_dir, linked, "remove", confirmation=dict(STANDING)), project_dir,
        "recording remove is refused in lightweight mode",
    )
    _refused(
        lambda: worktree_close(project_dir, linked, "remove", confirmation=dict(USER)), project_dir,
        "recording remove is refused in lightweight mode",
    )
    settings(project_dir, options={"mode": "normal"}, confirmation=USER)
    with pytest.raises(WorkspaceError) as caught:
        worktree_close(project_dir, linked, "remove", confirmation=dict(USER))
    assert "recording remove is refused" not in str(caught.value)
    assert git(linked, "status", "--short") == ""


# --- sites 5 and 6: cancel and maintenance need a confirmation in lightweight (R-LW1) ----------------------


def _flow(project_dir: Path, action: str, **fields: Any) -> dict[str, Any]:
    payload = request(
        project_dir, f"{action}-{_revision(project_dir)}", reason="stop here", continuation={"next": "none"}, **fields
    )
    return workflow(project_dir, action, payload)


def test_cancel_needs_a_confirmation_in_lightweight_and_takes_the_standing_form(light: Path) -> None:
    _refused(lambda: _flow(light, "cancel"), light, "need the user's consent in lightweight mode")
    _refused(lambda: _flow(light, "cancel", confirmation=dict(STANDING)), light, "needs dangerous_id")
    workflow(light, "dangerous", request(
        light, "dg-cancel", category="scope", action="Cancel the project", evidence="spec.md", undo="Reopen it",
    ))
    _flow(light, "cancel", confirmation=dict(STANDING), dangerous_id="dg-cancel")
    assert _state(light)["status"] == "CANCELLED"
    assert f"source: {SOURCE}" in (light / "spec.md").read_text(encoding="utf-8")


def test_cancel_in_normal_mode_needs_no_confirmation_and_refuses_standing(tmp_path: Path) -> None:
    normal = _project(tmp_path, 7)
    _refused(lambda: _flow(normal, "cancel", confirmation=dict(STANDING)), normal, NORMAL_MODE)
    _flow(normal, "cancel")
    assert _state(normal)["status"] == "CANCELLED"


def test_maintenance_in_lightweight_needs_a_confirmation_and_counts_the_reopen(tmp_path: Path) -> None:
    from tests.plugins.research.project.test_automated_gates import ready_project
    from tests.plugins.research.project.test_finalize_staging import PLAIN_REFLECTION
    from tests.plugins.research.project.test_options import finalize

    project_dir = ready_project(tmp_path)
    state = _state(project_dir)
    state["policy_version"] = 7
    state.pop("options", None)
    state.pop("mode_counters", None)
    (project_dir / "project.json").write_text(json.dumps(state), encoding="utf-8")
    opt_in(project_dir)
    from tests.plugins.research.project.test_decide_lightweight import close_decision

    close_decision(project_dir)
    finalize(project_dir, PLAIN_REFLECTION)
    _refused(lambda: _flow(project_dir, "maintenance"), project_dir, "need the user's consent in lightweight mode")
    _flow(project_dir, "maintenance", confirmation=dict(STANDING))
    assert _state(project_dir)["status"] == "PLANNING"
    assert _state(project_dir)["mode_counters"] == {"automated_off": 0, "reopens": 1}


# --- the settings turn-off counter ----------------------------------------------------------------------------


def test_turning_lightweight_off_bumps_the_counter_and_other_settings_do_not(light: Path) -> None:
    settings(light, options={"reports": False}, confirmation=USER)
    assert "mode_counters" not in _state(light)
    settings(light, options={"mode": "normal"}, confirmation=USER)
    assert _state(light)["mode_counters"] == {"automated_off": 1, "reopens": 0}
    assert lib.validate_project(light).valid
    settings(light, options={"reports": True}, confirmation=USER)
    assert _state(light)["mode_counters"] == {"automated_off": 1, "reopens": 0}, "normal mode: no second bump"


def test_turning_on_and_resetting_options_follow_the_same_rule(tmp_path: Path) -> None:
    seven = _project(tmp_path, 7)
    opt_in(seven)
    assert "mode_counters" not in _state(seven), "the turn-on does not count"
    settings(seven, options=None, confirmation=USER)
    assert _state(seven)["mode_counters"] == {"automated_off": 1, "reopens": 0}, "a reset to defaults is a turn-off"

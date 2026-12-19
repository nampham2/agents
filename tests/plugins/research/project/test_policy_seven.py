"""Policy 7: `options.mode`, the end of `automated`, and `migrate-policy --to 7` (T03).

A new project starts at policy 7 in `normal` mode. `mode` is the one string option; `automated` ends at
policy 6. `migrate-policy --to 7` moves a policy-6 project to `normal` with the user's words and carries no
consent: authorizations, receipts and pending states are left exactly as they were.
"""

from __future__ import annotations

import copy
import json
import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch

import manage_workspace
import pytest
import workspace_durability
import workspace_gates
import workspace_goldfish
import workspace_lib as lib
import workspace_session as session
import workspace_workflows as wf
from workspace_journal import snapshot
from workspace_lib import WorkspaceError
from workspace_operations import close_project
from workspace_workflows import workflow

from tests.plugins.research.project.test_coordinator_gate import _project
from tests.plugins.research.project.test_options import at_policy, settings

WORDS = "Yes, move this project to policy 7"


def _stored(project: Path) -> dict[str, Any]:
    return json.loads((project / "project.json").read_text(encoding="utf-8"))  # type: ignore[no-any-return]


def _write(project: Path, **changes: Any) -> None:
    state = _stored(project)
    state.update(changes)
    (project / "project.json").write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")


def _errors(state: dict[str, Any], project: Path) -> list[str]:
    return lib.validate_v4_state(state, project, check_files=False).errors


def _files(project: Path) -> dict[str, bytes]:
    return {str(path.relative_to(project)): path.read_bytes() for path in sorted(project.rglob("*")) if path.is_file()}


def _cli(*arguments: str) -> int:
    with patch.object(sys, "argv", ["research-project", *arguments]):
        return manage_workspace.main()


# --- the new-project policy and the mode option -------------------------------------------------------


def test_a_new_project_starts_at_policy_eight_in_normal_mode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert 7 in lib.POLICY_VERSIONS
    monkeypatch.undo()  # tests/conftest.py moves the constant to None; read the shipped value
    assert lib.NEW_PROJECT_POLICY == 8
    target = tmp_path / "target"
    target.mkdir()
    created = lib.allocate_project(tmp_path / "workspace", title="Fresh", working_directory=target, create_root=True)
    state = _stored(created)
    assert state["policy_version"] == 8 and "options" not in state
    assert lib.option_keys(state) == ("style_advice", "memory_staging", "reports", "coordinator", "mode")
    assert lib.project_options(state)["mode"] == "normal"
    assert lib.project_mode(state) == "normal"
    assert lib.coordinator_enabled(state) is True
    assert lib.automated_enabled(state) is False
    assert lib.decision_mode_enabled(state) is False


def test_settings_writes_mode_at_policy_seven(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seven = at_policy(tmp_path, monkeypatch, 7)
    settings(seven, options={"mode": "normal"})
    assert _stored(seven)["options"] == {"mode": "normal"}
    assert lib.project_mode(_stored(seven)) == "normal"


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"automated": True}, "options.automated ends at policy_version 6; this project is at policy_version 7"),
        ({"automated": False}, "options.automated ends at policy_version 6; this project is at policy_version 7"),
        ({"mode": "fast"}, "options.mode must be one of normal, lightweight"),
        ({"mode": True}, "options.mode must be one of normal, lightweight"),
        ({"reports": "yes"}, "options.reports must be true or false"),
    ],
)
def test_settings_refuses_automated_and_bad_mode_values_at_policy_seven(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, options: dict[str, Any], message: str
) -> None:
    seven = at_policy(tmp_path, monkeypatch, 7)
    before = _files(seven)
    with pytest.raises(WorkspaceError, match=message):
        settings(seven, options=options)
    assert _files(seven) == before
    assert any(message in text for text in _errors({**_stored(seven), "options": options}, seven))


def test_mode_needs_policy_seven(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    six = at_policy(tmp_path, monkeypatch, 6)
    with pytest.raises(WorkspaceError, match=r"options\.mode needs policy_version 7"):
        settings(six, options={"mode": "normal"})
    assert "mode" not in lib.project_options({**_stored(six), "options": {"mode": "lightweight"}})
    assert lib.project_mode({**_stored(six), "options": {"mode": "lightweight"}}) == "normal"


def test_lightweight_needs_coordinator_and_an_opt_in(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seven = at_policy(tmp_path, monkeypatch, 7)
    state = {**_stored(seven), "options": {"mode": "lightweight", "coordinator": False}}
    errors = _errors(state, seven)
    assert any("options.mode lightweight needs options.coordinator" in text for text in errors)
    assert any("options.mode lightweight needs an opt_in record" in text for text in errors)
    # R-OPT14 answers before the state check: a turn-on from normal mode needs a new opt-in prompt.
    with pytest.raises(WorkspaceError, match=r"turning options\.mode lightweight on needs a new opt-in prompt"):
        settings(seven, options={"mode": "lightweight"})


def test_the_mode_readers_tolerate_malformed_state() -> None:
    not_a_state: Any = []
    for state in (
        not_a_state, {}, {"policy_version": 9}, {"policy_version": "7"},
        {"policy_version": 7, "options": "lightweight"}, {"policy_version": 7, "options": {"mode": 1}},
        {"policy_version": 6, "options": {"mode": "lightweight"}},
    ):
        assert lib.project_mode(state) == "normal"
        assert lib.decision_mode_enabled(state) is False
    assert lib.project_mode({"policy_version": 7, "options": {"mode": "lightweight"}}) == "lightweight"
    assert lib.decision_mode_enabled({"policy_version": 7, "options": {"mode": "lightweight"}}) is True
    assert lib.decision_mode_enabled({"policy_version": 6, "options": {"automated": True}}) is True
    # A stored `automated` at policy 7 is invalid and never read as on.
    assert lib.automated_enabled({"policy_version": 7, "options": {"automated": True}}) is False
    # A boolean option holding a string is ignored, as before; so is a string option holding a boolean.
    assert lib.project_options({"policy_version": 7, "options": {"reports": "yes", "mode": False}}) == {
        "style_advice": True, "memory_staging": True, "reports": False, "coordinator": True, "mode": "normal",
    }


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"opt_in": "yes"}, "opt_in must be an object"),
        ({"opt_in": {"id": "optin-1"}}, "opt_in must have exactly the keys"),
        ({"dangerous_actions": {}}, "dangerous_actions must be a list"),
        ({"dangerous_actions": ["x"]}, "dangerous_actions[0] must be an object"),
    ],
)
def test_malformed_mode_fields_are_findings_not_exceptions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changes: dict[str, Any], message: str
) -> None:
    seven = at_policy(tmp_path, monkeypatch, 7)
    assert any(message in text for text in _errors({**_stored(seven), **changes}, seven))


def test_the_ledger_shape_is_validated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seven = at_policy(tmp_path, monkeypatch, 7)
    entry = {
        "id": "dg-cancel-1", "category": "scope", "action": "Cancel T03", "evidence": "ev-" + "0" * 32,
        "undo": "Re-add T03", "recorded_at": "2026-12-04T10:00:00+01:00", "revision": 0, "standing": None,
    }
    assert _errors({**_stored(seven), "dangerous_actions": [entry, {**entry, "id": "dg-2", "standing": "optin-1"}]},
                   seven) == []
    cases = [
        ({"id": " "}, "dangerous_actions[0]: id must be non-empty text"),
        ({"category": "other"}, "dangerous_actions[0]: category must be one of"),
        ({"action": "x" * 501}, "dangerous_actions[0]: action must be at most 500 characters"),
        ({"undo": ""}, "dangerous_actions[0]: undo is blank"),
        ({"undo": "# step"}, "dangerous_actions[0]: undo has a line that starts with '#'"),
        ({"action": "a <!-- b"}, "dangerous_actions[0]: action contains '<!--'"),
        ({"evidence": ""}, "dangerous_actions[0]: evidence must be one pointer"),
        ({"recorded_at": "today"}, "dangerous_actions[0]: recorded_at must be an aware ISO time"),
        ({"recorded_at": 5}, "dangerous_actions[0]: recorded_at must be an aware ISO time"),
        ({"revision": 5}, "dangerous_actions[0]: revision must be 0 to 0"),
        ({"standing": "yes"}, "dangerous_actions[0]: standing must be null or an opt-in id"),
    ]
    for change, message in cases:
        errors = _errors({**_stored(seven), "dangerous_actions": [{**entry, **change}]}, seven)
        assert any(message in error for error in errors), (message, errors)
    duplicate = _errors({**_stored(seven), "dangerous_actions": [entry, entry, {"x": 1}]}, seven)
    assert "project: dangerous_actions[1]: duplicate id dg-cancel-1" in duplicate
    assert any("dangerous_actions[2] must have exactly the keys" in error for error in duplicate)


def test_policy_seven_fields_need_policy_seven(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    six = at_policy(tmp_path, monkeypatch, 6)
    errors = _errors({**_stored(six), "opt_in": {}, "dangerous_actions": []}, six)
    assert "project: opt_in needs policy_version 7 or later" in errors
    assert "project: dangerous_actions needs policy_version 7 or later" in errors


def test_the_automated_offer_ends_at_policy_seven(tmp_path: Path) -> None:
    six = _project(tmp_path / "six", 6)
    seven = _project(tmp_path / "seven", 7)
    assert session.automated_offer(_stored(six)) is True
    assert session.automated_offer(_stored(seven)) is False


# --- the deletion marker ------------------------------------------------------------------------------


def test_the_delete_marker_pops_a_key_and_survives_a_deep_copy() -> None:
    marker = session.DELETE
    assert copy.deepcopy(marker) is marker and copy.copy(marker) is marker
    state: dict[str, Any] = {"options": {"automated": True, "reports": True}}
    session._merge(state, {"options": {"automated": marker, "mode": "normal"}, "absent": marker})
    assert state == {"options": {"reports": True, "mode": "normal"}}


# --- migrate-policy --to 7 ----------------------------------------------------------------------------


@pytest.fixture
def six(tmp_path: Path) -> Path:
    return _project(tmp_path, 6)


def migrate(project: Path, **overrides: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {"apply": True, "expected_revision": _stored(project)["revision"], "confirm": WORDS}
    fields.update(overrides)
    return wf.migrate_policy_seven(project, **fields)


@pytest.mark.parametrize("automated", [True, False, None])
def test_migration_to_seven_lands_in_normal_with_no_consent(six: Path, automated: "bool | None") -> None:
    if automated is not None:
        _write(six, options={"automated": automated, "reports": True})
    before = _stored(six)
    preview = wf.migrate_policy_seven(six)
    assert preview["applied"] is False and preview["from_policy"] == 6 and preview["to_policy"] == 7
    assert preview["automated"] is (automated is True) and preview["mode"] == "normal"
    result = migrate(six)
    after = _stored(six)
    assert result["applied"] is True and after["policy_version"] == 7
    assert after["options"]["mode"] == "normal" and "automated" not in after["options"]
    if automated is not None:
        assert after["options"]["reports"] is True
    assert after["tasks"] == before["tasks"], "authorizations, receipts and pending states are untouched"
    counters = after.get("mode_counters", {"automated_off": 0, "reopens": 0})
    assert counters["automated_off"] == (1 if automated else 0)
    spec = (six / "spec.md").read_text(encoding="utf-8")
    assert "kind: migrate-policy\nfrom: policy 6\nto: policy 7" in spec
    assert f"automated: {automated is True} -> mode: normal" in spec and "consent: none carried" in spec
    assert f"response: {WORDS}\nsource: migrate-policy --confirm" in spec
    assert lib.validate_project(six).valid
    # A retry of the same apply replays its journal.
    assert wf.migrate_policy_seven(
        six, apply=True, expected_revision=before["revision"], confirm=WORDS
    )["applied"] is True
    assert _stored(six)["revision"] == after["revision"]


def test_migration_to_seven_refusals_write_nothing(six: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    before = _files(six)
    for overrides, message in (
        ({"confirm": "  "}, "apply needs --confirm with the user's words"),
        ({"expected_revision": None}, "apply needs --expected-revision"),
    ):
        with pytest.raises(WorkspaceError, match=message):
            migrate(six, **overrides)
    with pytest.raises(WorkspaceError, match="--expected-revision and --confirm are read only with --apply"):
        wf.migrate_policy_seven(six, confirm=WORDS)
    assert _files(six) == before
    five = _project(tmp_path / "five", 5)
    with pytest.raises(WorkspaceError, match="needs policy_version 6; this project is at policy 5"):
        wf.migrate_policy_seven(five)
    for status in ("DONE", "CANCELLED"):
        with pytest.raises(WorkspaceError, match=f"a {status} project keeps its policy"):
            wf._seven_plan({**_stored(six), "status": status})


def test_migration_filesystem_failure_is_a_workspace_error(six: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_: Any, **__: Any) -> Any:
        raise OSError("disk full")

    monkeypatch.setattr(wf, "_migrate_policy_seven", broken)
    with pytest.raises(WorkspaceError, match="migrate-policy filesystem failure: disk full"):
        wf.migrate_policy_seven(six)


def test_migrate_policy_cli_takes_seven_and_needs_target_for_two(
    six: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _cli("migrate-policy", str(six), "--to", "7") == 0
    assert json.loads(capsys.readouterr().out)["to_policy"] == 7
    assert _cli("migrate-policy", str(six), "--to", "2") == 1
    assert "migrate-policy --to 2 needs --target" in capsys.readouterr().err
    assert _cli("migrate-policy", str(six), "--to", "7", "--target", "local") == 1
    assert "--target is read only with --to 2" in capsys.readouterr().err
    revision = str(_stored(six)["revision"])
    code = _cli("migrate-policy", str(six), "--to", "7", "--apply", "--expected-revision", revision, "--confirm", WORDS)
    assert code == 0 and _stored(six)["policy_version"] == 7
    # `--to 2` with a target still reaches the policy-2 path.
    assert _cli("migrate-policy", str(six), "--to", "2", "--target", "local") == 1
    assert "already at policy 7" in capsys.readouterr().err


# --- policy 6 is unchanged ----------------------------------------------------------------------------


def test_policy_six_keeps_automated(six: Path) -> None:
    settings(six, options={"automated": True})
    state = _stored(six)
    assert lib.automated_enabled(state) is True and lib.decision_mode_enabled(state) is True
    assert lib.project_mode(state) == "normal" and "mode" not in lib.project_options(state)


# --- the hook points later tasks fill -----------------------------------------------------------------


def test_the_rule_tables_hold_the_entries_of_the_tasks_that_filled_them() -> None:
    assert set(workspace_goldfish.GOLDFISH_PRE_RULES) == {"goldfish"}  # R-GF1, R-GF2 (T06)
    assert set(workspace_gates.GATE_PRE_RULES) == {"gates", "worktree"}  # the merge full-run rule (T07), R-GATE5
    assert set(wf.WORKFLOW_PRE_RULES) == {
        "cancel",
        "confirm",
        "finalize",
        "maintenance",
        "reconcile",
        "settings",
    }  # T04, T08, T06, handoff on demand
    every = {
        "cancel",
        "confirm",
        "finalize",
        "gates",
        "goldfish",
        "maintenance",
        "reconcile",
        "settings",
        "worktree",
    }
    assert set(wf.ACTION_PRE_RULES) == every
    assert set(wf.ACTION_POST_RULES) == {"finalize", "settings"}  # turn-off counter (T04), ledger (T08)
    assert set(wf.ACTION_BUILDERS) == {"dangerous", "decide"}  # decide (T04), ledger (T08)
    assert wf._compose({"a": (1,)}, {"a": (2,), "b": (3,)}) == {"a": (1, 2), "b": (3,)}


def test_a_builder_may_defer_to_the_shared_build(six: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    def builder(project: Path, action: str, request: dict[str, Any], state: dict[str, Any]) -> None:
        seen.append(action)

    def post(project: Path, state: dict[str, Any], request: dict[str, Any], built: Any) -> Any:
        documents, patch_, result = built
        return documents, patch_, {**result, "post": True}

    monkeypatch.setitem(wf.ACTION_BUILDERS, "settings", builder)
    monkeypatch.setitem(wf.ACTION_POST_RULES, "settings", (post,))
    result = settings(six, options={"reports": True})
    assert seen == ["settings"] and result["post"] is True and _stored(six)["options"] == {"reports": True}


def test_the_decision_mode_gate_is_called_on_every_commit_and_on_close(
    six: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str | None] = []

    def gate(project: Path, previous: dict[str, Any], candidate: dict[str, Any], action: Any = None) -> list[str]:
        calls.append(action)
        return ["project: refused by the stub"]

    assert workspace_durability.decision_mode_gate_errors(six, _stored(six), _stored(six)) == []
    monkeypatch.setattr(workspace_durability, "decision_mode_gate_errors", gate)
    with pytest.raises(WorkspaceError, match="refused by the stub"):
        settings(six, options={"reports": True})
    with pytest.raises(WorkspaceError, match="refused by the stub"):
        close_project(six, expected_revision=_stored(six)["revision"])
    assert calls == ["settings", None]


def test_the_full_run_gate_is_read_only_when_the_project_becomes_done(
    six: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = _stored(six)
    assert workspace_gates.full_run_errors(six, state) == []
    monkeypatch.setattr(workspace_gates, "full_run_errors", lambda project, candidate: ["project: no full run"])
    assert lib.transition_gate_errors(six, state, {**state, "status": "DONE"})[0][-1] == "project: no full run"
    assert "project: no full run" not in lib.transition_gate_errors(six, state, state)[0]
    done = {**state, "status": "DONE"}
    assert "project: no full run" not in lib.transition_gate_errors(six, done, done)[0]


def test_a_settings_write_through_workflow_still_works_at_policy_six(six: Path) -> None:
    result = workflow(
        six, "settings",
        {"id": "s-six", "expected_revision": _stored(six)["revision"],
         "tokens": {"spec": snapshot(six / "spec.md")[1]},
         "confirmation": {"source": "user", "response": "Turn reports on"}, "options": {"reports": True}},
    )
    assert result["options"] == {"reports": True}

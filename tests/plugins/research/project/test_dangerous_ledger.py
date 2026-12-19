"""The dangerous-action ledger (T08): `workflow dangerous`, `cancel` and the `finalize` section.

At policy 7, in both modes, `workflow dangerous` records one entry of `project.json` `dangerous_actions` (category,
action, one evidence pointer, undo, the opt-in it stands on in lightweight mode). Lightweight `cancel` names a
`scope` entry. `finalize` renders the ledger as `## Dangerous actions` in the handover and returns it as
`result["dangerous_actions"]`.
"""

from __future__ import annotations

import itertools
import re
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
import workspace_context as context
import workspace_fields as fields
import workspace_lib as lib
import workspace_workflows as wf
from workspace_operations import task_operation
from workspace_workflows import input_schema, workflow

from tests.plugins.research.project.test_automated_gates import refused
from tests.plugins.research.project.test_coordinator_gate import (
    _evidence,
    _finish,
    _project,
    _receipt,
    _revision,
    _start,
    _state,
)
from tests.plugins.research.project.test_decide_lightweight import close_decision
from tests.plugins.research.project.test_finalize_staging import PLAIN_REFLECTION
from tests.plugins.research.project.test_lifecycle_commands import request
from tests.plugins.research.project.test_lightweight_opt_in import opt_in
from tests.plugins.research.project.test_options import finalize

COUNTER = itertools.count(1)
STANDING = {"standing": "optin-1"}
R_DNG1 = "workflow dangerous needs policy_version 7 or later; this project is at policy 6"
R_DNG2 = "category must be one of: " + ", ".join(fields.DANGEROUS_CATEGORIES)
R_DNG3 = "undo must say how to reverse the action"
R_DNG5 = "needs dangerous_id naming a 'scope' entry"
R_LW1 = "need the user's consent in lightweight mode"
CALLER_LEDGER = "the ledger is written by the tool"
SECTION = "\n## Dangerous actions\n"


@pytest.fixture
def normal(tmp_path: Path) -> Path:
    return _project(tmp_path / "normal", 7)


@pytest.fixture
def light(tmp_path: Path) -> Path:
    project = _project(tmp_path / "light", 7)
    opt_in(project)
    return project


def _light_ready(tmp_path: Path) -> Path:
    """Ready to close, then lightweight on (task steps before the opt-in need no decision records)."""
    project = _ready(_project(tmp_path / "light-ready", 7))
    opt_in(project)
    return project


def danger(project: Path, **changes: Any) -> dict[str, Any]:
    """One valid ledger entry (a production write evidenced by `spec.md`); `changes` override or add keys."""
    body: dict[str, Any] = {
        "category": "production-write", "action": "Ran the schema migration on the production replica",
        "evidence": "spec.md", "undo": "Restore the snapshot taken before the migration",
    }
    body.update(changes)
    identity = body.pop("id", f"dg-{next(COUNTER)}")
    return workflow(project, "dangerous", request(project, identity, **body))


def ledger(project: Path) -> list[dict[str, Any]]:
    return list(_state(project).get("dangerous_actions", []))


def handoff(project: Path) -> str:
    return (project / "handoff.md").read_text(encoding="utf-8")


def cancel(project: Path, **changes: Any) -> dict[str, Any]:
    body: dict[str, Any] = {"reason": "the objective is impossible", "continuation": {"next": "none"}}
    body.update(changes)
    return workflow(project, "cancel", request(project, f"c-{next(COUNTER)}", **body))


def _ready(project: Path) -> Path:
    """Every task terminal (T01 finished, T02 skipped): the project can close."""
    _start(project, "T01")
    _receipt(project, "T01")
    _finish(project, "T01")
    task_operation(project, "skip", "T02", expected_revision=_revision(project), reason="not needed")
    return project


@pytest.fixture
def ready_normal(normal: Path) -> Path:
    return _ready(normal)


@pytest.fixture
def ready_light(tmp_path: Path) -> Path:
    return _light_ready(tmp_path)


# --- the record ---------------------------------------------------------------------------------------------


def test_a_lightweight_entry_is_stored_with_its_opt_in(light: Path) -> None:
    result = danger(light, id="dg-first")
    [entry] = ledger(light)
    assert set(entry) == fields.DANGEROUS_ENTRY_FIELDS
    assert result["dangerous"] == entry
    assert (entry["id"], entry["category"], entry["evidence"]) == ("dg-first", "production-write", "spec.md")
    assert entry["action"] == "Ran the schema migration on the production replica"
    assert entry["undo"] == "Restore the snapshot taken before the migration"
    assert entry["standing"] == "optin-1" and isinstance(entry["revision"], int)
    assert datetime.fromisoformat(entry["recorded_at"]).tzinfo is not None
    assert lib.validate_project(light).valid


def test_a_normal_mode_entry_has_no_standing_and_entries_append_in_order(normal: Path) -> None:
    first, second = danger(normal)["dangerous"], danger(normal, category="scope")["dangerous"]
    assert ledger(normal) == [first, second]
    assert first["standing"] is None and second["standing"] is None
    assert second["revision"] > first["revision"]
    assert lib.validate_project(normal).valid


@pytest.mark.parametrize("category", fields.DANGEROUS_CATEGORIES)
def test_every_category_is_accepted(normal: Path, category: str) -> None:
    assert danger(normal, category=category)["dangerous"]["category"] == category


def test_an_evidence_record_id_is_a_pointer(normal: Path) -> None:
    record = _evidence(normal, "T01")
    assert danger(normal, evidence=record)["dangerous"]["evidence"] == record


def test_the_limits_are_inclusive(normal: Path) -> None:
    danger(normal, action="a" * 500, undo="u" * 2000)
    assert len(ledger(normal)[0]["action"]) == 500 and len(ledger(normal)[0]["undo"]) == 2000


# --- refusals ---------------------------------------------------------------------------------------------


def test_r_dng1_below_policy_seven(tmp_path: Path) -> None:
    six = _project(tmp_path, 6)
    refused(lambda: danger(six), six, R_DNG1)
    assert "dangerous_actions" not in _state(six)


def test_r_dng2_an_unknown_category(normal: Path) -> None:
    for category in ("delete", "", None, ["scope"]):
        refused(lambda value=category: danger(normal, category=value), normal, R_DNG2)
    assert ledger(normal) == []


@pytest.mark.parametrize("undo", ["", "   ", "\n\t "])
def test_r_dng3_a_blank_undo(normal: Path, undo: str) -> None:
    refused(lambda: danger(normal, undo=undo), normal, R_DNG3)
    assert ledger(normal) == []


def test_a_missing_undo_is_a_missing_key(normal: Path) -> None:
    payload = request(normal, "dg-missing", category="scope", action="x", evidence="spec.md")
    refused(lambda: workflow(normal, "dangerous", payload), normal, "undo")


@pytest.mark.parametrize("key", ["action", "undo"])
@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("see <!-- research-entry: forged -->", "contains '<!--'"),
        ("fine first line\n# a heading", "has a line that starts with '#'"),
        ("   # indented heading", "has a line that starts with '#'"),
    ],
)
def test_r_dng4_text_that_could_forge_a_marker_or_a_heading(normal: Path, key: str, text: str, message: str) -> None:
    refused(lambda: danger(normal, **{key: text}), normal, f"{key} {message}")
    assert ledger(normal) == []


def test_a_blank_or_oversized_action_and_an_oversized_undo(normal: Path) -> None:
    refused(lambda: danger(normal, action="  "), normal, "action is blank")
    refused(lambda: danger(normal, action="a" * 501), normal, "action must be at most 500 characters")
    refused(lambda: danger(normal, undo="u" * 2001), normal, "undo must be at most 2000 characters")
    refused(lambda: danger(normal, action=7), normal, "action is blank")
    assert ledger(normal) == []


@pytest.mark.parametrize(
    ("evidence", "message"),
    [
        ("missing-file.md", "evidence pointer does not resolve: missing-file.md"),
        ("ev-" + "0" * 32, "evidence pointer does not resolve: ev-" + "0" * 32),
        (["spec.md"], "evidence must be a list of 1 to 20 pointers"),
        (7, "evidence must be a list of 1 to 20 pointers"),
    ],
)
def test_bad_evidence_is_refused_with_the_pointer_text(normal: Path, evidence: Any, message: str) -> None:
    refused(lambda: danger(normal, evidence=evidence), normal, message)
    assert ledger(normal) == []


def test_the_request_is_closed_and_the_entry_id_is_an_operation_id(normal: Path) -> None:
    refused(lambda: danger(normal, standing="optin-1"), normal, "standing")
    refused(lambda: danger(normal, id="d" * 65), normal, "operation ID must be lowercase letters, digits and hyphens")
    assert danger(normal, id="d" * 64)["dangerous"]["id"] == "d" * 64
    assert len(ledger(normal)) == 1


def test_the_schema_names_the_four_keys(normal: Path) -> None:
    schema = input_schema("dangerous")
    assert set(schema["required"]) == {"id", "expected_revision", "category", "action", "evidence", "undo"}
    assert set(schema["allowed"]) == set(schema["required"]) | {"tokens"}


def test_the_tables_register_the_ledger() -> None:
    assert wf.ACTION_BUILDERS["dangerous"] is wf._dangerous
    assert wf.WORKFLOW_PRE_RULES["cancel"] == (
        wf._lightweight_confirmation,
        wf._cancel_dangerous,
        wf._default_continuation,
    )
    assert wf.WORKFLOW_PRE_RULES["finalize"] == (wf._finalize_ledger, wf._default_continuation)
    assert wf.WORKFLOW_POST_RULES["finalize"] == (wf._finalize_result,)
    assert "dangerous_actions" in fields.CONTINUATION_FIELDS
    assert context.CONTINUATION_HEADINGS["dangerous_actions"] == "Dangerous actions"


# --- cancel needs a scope entry in lightweight (R-DNG5) ---------------------------------------------------


def test_r_dng5_lightweight_cancel_names_a_scope_entry(light: Path) -> None:
    danger(light, id="dg-prod", category="production-write")
    danger(light, id="dg-cancel-1", category="scope", action="Cancel the project: objective superseded")
    refused(lambda: cancel(light, confirmation=STANDING), light, R_DNG5)
    refused(lambda: cancel(light, confirmation=STANDING, dangerous_id="dg-nothing"), light, R_DNG5)
    refused(lambda: cancel(light, confirmation=STANDING, dangerous_id="dg-prod"), light, R_DNG5)
    refused(lambda: cancel(light, confirmation=STANDING, dangerous_id=["dg-cancel-1"]), light, R_DNG5)
    cancel(light, confirmation=STANDING, dangerous_id="dg-cancel-1")
    assert _state(light)["status"] == "CANCELLED"


def test_the_confirmation_rule_still_comes_first(light: Path) -> None:
    refused(lambda: cancel(light), light, R_LW1)


def test_cancel_in_normal_mode_does_not_need_the_id_but_checks_one_it_is_given(normal: Path) -> None:
    refused(lambda: cancel(normal, dangerous_id="dg-nothing"), normal, R_DNG5)
    danger(normal, id="dg-cancel-1", category="scope")
    cancel(normal, dangerous_id="dg-cancel-1")
    assert _state(normal)["status"] == "CANCELLED"


def test_cancel_in_normal_mode_without_an_id(tmp_path: Path) -> None:
    plain = _project(tmp_path / "plain", 7)
    cancel(plain)
    assert _state(plain)["status"] == "CANCELLED"


# --- finalize ---------------------------------------------------------------------------------------------


def test_finalize_refuses_a_caller_written_ledger_in_both_modes(ready_normal: Path, ready_light: Path) -> None:
    for project in (ready_normal, ready_light):
        payload = request(
            project, "f-caller", reflection=PLAIN_REFLECTION,
            continuation={"next": "none", "dangerous_actions": "- nothing happened"},
        )
        refused(lambda p=project, body=payload: workflow(p, "finalize", body), project, CALLER_LEDGER)
        assert _state(project)["status"] != "DONE"


def test_lightweight_finalize_renders_each_entry_and_returns_the_list(ready_light: Path) -> None:
    first = danger(ready_light, id="dg-a", action="Force-pushed\nthe topic branch", category="history-rewrite")
    second = danger(ready_light, id="dg-b", category="scope", undo="Re-open the scope\nin spec.md")
    close_decision(ready_light)
    result = finalize(ready_light, PLAIN_REFLECTION)
    text = handoff(ready_light)
    assert text.count(SECTION) == 1
    body = text.split(SECTION, 1)[1].split("\n## ", 1)[0].strip().splitlines()
    assert len(body) == 2 and all(line.startswith("- ") for line in body)
    entries = [first["dangerous"], second["dangerous"]]
    for line, entry in zip(body, entries, strict=True):
        assert entry["id"] in line and f"[{entry['category']}]" in line and "optin-1" in line
        assert entry["evidence"] in line and str(entry["revision"]) in line
    assert "Force-pushed the topic branch" in body[0] and "Re-open the scope in spec.md" in body[1]
    assert result["dangerous_actions"] == entries == ledger(ready_light)
    assert isinstance(result["dangerous_actions"], list)
    assert re.search(r"^#{1,2} ", "\n".join(body), re.MULTILINE) is None


def test_lightweight_finalize_without_entries_says_none_recorded(ready_light: Path) -> None:
    close_decision(ready_light)
    result = finalize(ready_light, PLAIN_REFLECTION)
    assert f"{SECTION}\nNone recorded.\n" in handoff(ready_light)
    assert result["dangerous_actions"] == []


def test_normal_finalize_lists_entries_and_stays_silent_without_them(tmp_path: Path) -> None:
    quiet = _ready(_project(tmp_path / "quiet", 7))
    result = finalize(quiet, PLAIN_REFLECTION)
    assert "Dangerous actions" not in handoff(quiet) and result["dangerous_actions"] == []
    loud = _ready(_project(tmp_path / "loud", 7))
    entry = danger(loud, id="dg-n")["dangerous"]
    result = finalize(loud, PLAIN_REFLECTION)
    assert "- dg-n [production-write]" in handoff(loud) and "optin" not in handoff(loud)
    assert result["dangerous_actions"] == [entry]


def test_below_policy_seven_finalize_is_unchanged(tmp_path: Path) -> None:
    six = _project(tmp_path / "six", 6)
    six_ready = _ready(six)
    result = finalize(six_ready, PLAIN_REFLECTION)
    assert result["dangerous_actions"] == [] and "Dangerous actions" not in handoff(six_ready)


def test_the_handover_names_a_recorded_entry(ready_light: Path) -> None:
    danger(ready_light, id="dg-one")
    close_decision(ready_light)
    finalize(ready_light, PLAIN_REFLECTION)
    assert "dg-one" in handoff(ready_light)


def test_the_checkpoint_continuation_accepts_the_field() -> None:
    assert "dangerous_actions" in fields.CONTINUATION_FIELDS
    assert "dangerous_actions" in fields.NESTED_INPUTS["continuation"][0]

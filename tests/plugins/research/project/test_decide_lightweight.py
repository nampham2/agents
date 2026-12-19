"""Lightweight mode: `decide` per mode, the three decision gates and the policy-7 window (T04).

At policy 7 `workflow decide` records the agent's own judgment in lightweight mode (kinds task-change, replan,
task-accept and project-close, no assessor, confidence self-rated, evidence pointers, `judged.standing` naming the
opt-in) and is refused in normal mode. A task newly SKIPPED, a finish with replan `changed` and the project newly
DONE read those records through `decision_gate`, which windows its last branch by `mode_counters.automated_off` at
policy 7 (policy 6 keeps its pair rule).
"""

from __future__ import annotations

import copy
import itertools
import json
from pathlib import Path
from typing import Any

import pytest
import workspace_durability
import workspace_lib as lib
import workspace_session as session
import workspace_workflows as wf
from workspace_lib import WorkspaceError, commit_state
from workspace_operations import task_operation
from workspace_session import update_project_data
from workspace_workflows import workflow

from tests.plugins.research.project.test_automated_gates import (
    NEXT,
    PLAIN_REFLECTION,
    legacy_close,
    refused,
    skip,
)
from tests.plugins.research.project.test_coordinator_gate import (
    _evidence,
    _files,
    _finish,
    _project,
    _receipt,
    _revision,
    _start,
    _state,
    _task,
    _worker,
)
from tests.plugins.research.project.test_decide_action import ABSENT, RECORD_KEYS, automated
from tests.plugins.research.project.test_lifecycle_commands import request
from tests.plugins.research.project.test_lightweight_opt_in import PROMPT, opt_in
from tests.plugins.research.project.test_options import USER, finalize, settings
from tests.plugins.research.project.test_packets import HEADING

COUNTER = itertools.count(1)
PREFIX = "lightweight mode needs a valid decision: "
NONE_YET = PREFIX + "no current '{k}' decision for {s}; record one with 'workflow decide' (choice '{c}')"
STALE = PREFIX + "the '{k}' decision for {s} is stale, {s} changed after it was recorded; record it again"
OTHER = PREFIX + "the agent's decision for {s} chose '{x}', not '{c}'"
SKIP = {"k": "task-change", "s": "T02", "c": "skip"}
CLOSE = {"k": "project-close", "s": "project", "c": "close"}
NORMAL = (
    "decide at policy 7 or later records the agent's judgment in lightweight mode only; this project is in "
    "normal mode"
)


@pytest.fixture
def light(tmp_path: Path) -> Path:
    """The coordinator-gate project (T01 external and authorized, T02 kind none, both TODO), lightweight on."""
    project = _project(tmp_path, 7)
    opt_in(project)
    return project


@pytest.fixture
def ready(tmp_path: Path) -> Path:
    """Every task terminal (T01 finished, T02 skipped), then lightweight on: ready to close."""
    project = _project(tmp_path, 7)
    _start(project, "T01")
    _receipt(project, "T01")
    _finish(project, "T01")
    task_operation(project, "skip", "T02", expected_revision=_revision(project), reason="not needed")
    opt_in(project)
    return project


def decide(project: Path, **fields: Any) -> dict[str, Any]:
    """One lightweight record: a skip of T02, self-rated 0.4 (below the policy-6 threshold), on `spec.md`."""
    body: dict[str, Any] = {
        "by": "agent", "kind": "task-change", "subject": "T02", "choice": "skip", "evidence": ["spec.md"],
        "confidence": 0.4, "proposer": "coordinator",
    }
    body.update(fields)
    payload = {key: value for key, value in body.items() if value is not ABSENT}
    return workflow(project, "decide", request(project, f"d-{next(COUNTER)}", **payload))


def close_decision(project: Path, **fields: Any) -> dict[str, Any]:
    return decide(project, **{"kind": "project-close", "subject": "project", "choice": "close", **fields})


def records(project: Path) -> list[dict[str, Any]]:
    return list(_state(project).get("automated_decisions", []))


# --- the record -----------------------------------------------------------------------------------------


def test_a_lightweight_record_is_a_decision_whatever_its_confidence(light: Path) -> None:
    before = (light / "spec.md").read_text(encoding="utf-8")
    result = decide(light)
    record = result["decision"]
    assert set(record) == RECORD_KEYS
    assert result["outcome"] == "decision" and result["round"] is None
    assert "rounds_left" not in result and "stop_reason" not in result
    assert (record["kind"], record["subject"], record["choice"]) == ("task-change", "T02", "skip")
    assert record["options"] == ["skip", "keep"] and record["evidence"] == ["spec.md"]
    assert record["confidence"] == 0.4 and record["proposer"] == "coordinator"
    assert record["assessor"] is None and record["confirmation"] is None and record["round"] is None
    assert record["outcome"] == "decision" and record["automated_off"] == 0
    assert record["judged"] == {"assignment_counter": _task(light, "T02")["assignment_counter"], "standing": "optin-1"}
    assert records(light) == [record] and lib.validate_project(light).valid
    assert (light / "spec.md").read_text(encoding="utf-8") == before, "an agent record writes no history entry"
    for rated in (0, 1, 0.0, 1.0):
        assert decide(light, confidence=rated)["decision"]["confidence"] == rated


def test_a_project_close_record_judges_the_task_count_and_reopens(ready: Path) -> None:
    record = close_decision(ready)["decision"]
    assert record["kind"] == "project-close" and record["subject"] == "project" and record["options"] == [
        "close", "continue"
    ]
    assert record["judged"] == {"task_count": 2, "reopens": 0, "standing": "optin-1"}
    assert lib.validate_project(ready).valid


@pytest.mark.parametrize("kind", ["replan", "task-accept"])
def test_the_other_kinds_are_recorded_too(light: Path, kind: str) -> None:
    choice = {"replan": "changed", "task-accept": "accept"}[kind]
    record = decide(light, kind=kind, choice=choice)["decision"]
    assert (record["kind"], record["choice"], record["assessor"]) == (kind, choice, None)


# --- the refusals (R-DEC1 to R-DEC5) --------------------------------------------------------------------


def test_normal_mode_refuses_decide_and_writes_no_record(tmp_path: Path) -> None:
    seven = _project(tmp_path, 7)
    refused(lambda: decide(seven), seven, NORMAL)
    assert records(seven) == []
    # After turn-off the project is in normal mode again, so the refusal returns.
    opt_in(seven)
    settings(seven, options={"mode": "normal"}, confirmation=USER)
    refused(lambda: decide(seven), seven, NORMAL)


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        (
            {"by": "user", "evidence": ABSENT, "confidence": ABSENT, "proposer": ABSENT, "confirmation": USER},
            "lightweight decide records the agent's own judgment: by must be agent",
        ),
        ({"by": "robot"}, "lightweight decide records the agent's own judgment: by must be agent"),
        (
            {"kind": "migration", "options": ["a", "b"]},
            "lightweight decide takes kind task-change, replan, task-accept or project-close",
        ),
        (
            {"kind": ["task-change"], "options": ["a", "b"]},
            "lightweight decide takes kind task-change, replan, task-accept or",
        ),
        ({"assessor": "assessor-1"}, "lightweight decide takes no assessor"),
        ({"confirmation": USER}, "an agent record carries no confirmation"),
        ({"confidence": 1.5}, "confidence must be a number from 0 to 1"),
        ({"confidence": -0.1}, "confidence must be a number from 0 to 1"),
        ({"confidence": True}, "confidence must be a number from 0 to 1"),
        ({"confidence": "high"}, "confidence must be a number from 0 to 1"),
        ({"confidence": float("nan")}, "confidence must be a number from 0 to 1"),
        ({"evidence": []}, "evidence must be a list of 1 to 20 pointers"),
        ({"evidence": ["nothing.md"]}, "evidence pointer does not resolve: nothing.md"),
        ({"proposer": "user"}, "proposer 'user' is reserved"),
        ({"proposer": "bad label!"}, "proposer must be a short agent label"),
        ({"choice": "maybe"}, "choice must be one of options"),
        ({"subject": "T99"}, "subject must be a task ID of this project or 'project'"),
        ({"subject": "project"}, "kind task-change takes a task ID as subject"),
        ({"options": ["skip", "other"]}, "kind task-change takes the options skip and keep"),
    ],
)
def test_lightweight_decide_refusals_write_nothing(light: Path, fields: dict[str, Any], message: str) -> None:
    refused(lambda: decide(light, **fields), light, message)
    assert records(light) == []


def test_a_decision_about_a_finished_task_is_refused(ready: Path) -> None:
    refused(lambda: decide(ready, subject="T01"), ready, "subject T01 is DONE; a decision about a finished or")
    refused(lambda: decide(ready, subject="T02"), ready, "subject T02 is SKIPPED")


def test_project_close_is_refused_while_a_task_is_not_terminal(light: Path) -> None:
    refused(
        lambda: close_decision(light), light,
        "project-close is refused while a task is not terminal: T01 TODO, T02 TODO",
    )


def test_below_policy_seven_the_builder_defers_to_the_shared_build(tmp_path: Path) -> None:
    project = automated(tmp_path)
    state = _state(project)
    assert wf._decide_by_mode(project, "decide", {}, state) is None
    assert wf.ACTION_BUILDERS["decide"] is wf._decide_by_mode


def test_policy_six_decide_still_wants_its_assessor(tmp_path: Path) -> None:
    project = automated(tmp_path)
    payload = request(
        project, f"d-{next(COUNTER)}", by="agent", kind="task-change", subject="T02", choice="skip",
        evidence=["spec.md"], confidence=0.95, proposer="coordinator",
    )
    with pytest.raises(WorkspaceError, match="assessor"):
        workflow(project, "decide", payload)


# --- parity of `_decision_choice` and `_decide` ---------------------------------------------------------


def _both(project: Path, state: dict[str, Any], fields: dict[str, Any]) -> "tuple[str, str]":
    """The refusal of `_decide` and of `_decision_choice` for the same agent request (an empty string: none)."""
    payload = {
        "id": "p-1", "by": "agent", "evidence": ["spec.md"], "confidence": 0.95, "proposer": "coordinator",
        "assessor": "assessor-1", **fields,
    }
    payload = {key: value for key, value in payload.items() if value is not ABSENT}
    texts = []
    for call in (lambda: wf._decide(project, state, payload), lambda: wf._decision_choice(state, payload)):
        try:
            call()
            texts.append("")
        except WorkspaceError as error:
            texts.append(str(error))
    return texts[0], texts[1]


PARITY = [
    {"kind": "Bad Kind", "subject": "T02", "choice": "skip"},
    {"kind": 7, "subject": "T02", "choice": "skip"},
    {"subject": "T02", "choice": "skip", "kind": ABSENT},
    {"kind": "task-change", "subject": "T99", "choice": "skip"},
    {"kind": "task-change", "subject": 5, "choice": "skip"},
    {"kind": "task-change", "subject": "T01", "choice": "skip"},
    {"kind": "task-change", "subject": "project", "choice": "skip"},
    {"kind": "project-close", "subject": "T02", "choice": "close"},
    {"kind": "task-change", "subject": "T02", "choice": "skip", "options": ["skip"]},
    {"kind": "task-change", "subject": "T02", "choice": "skip", "options": "skip,keep"},
    {"kind": "task-change", "subject": "T02", "choice": "skip", "options": ["skip", "other"]},
    {"kind": "task-change", "subject": "T02", "choice": "maybe"},
    {"kind": "task-change", "subject": "T02", "choice": ABSENT},
    {"kind": "replan", "subject": "T02", "choice": "skip"},
    {"kind": "project-close", "subject": "project", "choice": "close"},
    {"kind": "project-close", "subject": "project", "choice": "continue"},
    {"kind": "my-kind", "subject": "T02", "choice": "a", "options": ["a", "b"]},
    {"kind": "my-kind", "subject": "T02", "choice": "a", "options": ["a", "a"]},
    {"kind": "my-kind", "subject": "T02", "choice": "a", "options": ["a"]},
    {"kind": "my-kind", "subject": "T02", "choice": "a", "options": ["a", "b\nc"]},
    {"kind": "my-kind", "subject": "T02", "choice": "c", "options": ["a", "b"]},
    {"kind": "my-kind", "subject": "T02", "choice": "a", "options": ABSENT},
    {"kind": "task-change", "subject": "T02", "choice": "skip"},
    {"kind": "task-accept", "subject": "T02", "choice": "accept", "options": ["reject", "accept"]},
]


def test_decision_choice_refuses_exactly_as_decide_does(tmp_path: Path) -> None:
    project = automated(tmp_path)
    state = _state(project)
    state["tasks"][0]["status"] = "DONE"
    refusals = 0
    for fields in PARITY:
        original, copied = _both(project, state, fields)
        assert original == copied, fields
        refusals += bool(original)
    assert refusals >= 20, "the inputs must mostly be malformed, or the parity proves nothing"
    # The accepted inputs agree on what they hand on.
    good = {"kind": "task-accept", "subject": "T02", "choice": "accept", "options": ["reject", "accept"]}
    record = wf._decide(project, state, {"id": "p-2", "by": "agent", "evidence": ["spec.md"], "confidence": 0.95,
                                         "proposer": "p", "assessor": "a", **good})[1]["automated_decisions"][-1]
    kind, subject, options, choice, _ = wf._decision_choice(state, good)
    assert (record["kind"], record["subject"], record["options"], record["choice"]) == (kind, subject, options, choice)


# --- the three gates --------------------------------------------------------------------------------------


def test_task_skip_needs_a_decision_with_the_lightweight_prefix(light: Path) -> None:
    refused(lambda: skip(light), light, "task T02: " + NONE_YET.format(**SKIP))
    assert _task(light, "T02")["status"] == "TODO"
    decide(light)
    assert skip(light)["changed_tasks"] == [{"id": "T02", "status": "SKIPPED"}]


def test_a_keep_decision_does_not_allow_a_skip(light: Path) -> None:
    decide(light, choice="keep")
    refused(lambda: skip(light), light, OTHER.format(s="T02", x="keep", c="skip"))


def test_every_commit_path_reads_the_skip_gate(light: Path) -> None:
    text = "task T02: " + NONE_YET.format(**SKIP)
    patch = {"tasks": [{"id": "T02", "status": "SKIPPED", "skip_reason": "not needed"}]}
    refused(lambda: update_project_data(light, patch, expected_revision=_revision(light)), light, text)
    reconcile = request(light, "rec-skip", patch=patch, decision="skip T02", continuation=NEXT)
    refused(lambda: workflow(light, "reconcile", reconcile), light, text)
    candidate = _state(light)
    candidate["tasks"][1].update(status="SKIPPED", skip_reason="not needed")
    refused(lambda: commit_state(light, candidate, expected_revision=_revision(light)), light, text)
    decide(light)
    update_project_data(light, patch, expected_revision=_revision(light))


def test_a_skip_decision_goes_stale_when_the_assignment_changes(light: Path) -> None:
    decide(light)
    change = {"tasks": [{"id": "T02", "success_criteria": "changed"}]}
    update_project_data(light, change, expected_revision=_revision(light))
    refused(lambda: skip(light), light, "task T02: " + STALE.format(**SKIP))
    decide(light)
    skip(light)


def test_the_last_record_wins_and_a_new_one_replaces_a_keep(light: Path) -> None:
    decide(light, choice="keep")
    decide(light)
    skip(light)


def test_cancel_and_maintenance_carry_their_own_consent_not_the_skip_gate(light: Path) -> None:
    previous = _state(light)
    candidate = copy.deepcopy(previous)
    candidate["tasks"][1].update(status="SKIPPED", skip_reason="r")
    gate = workspace_durability.decision_mode_gate_errors
    for action in ("update", None):
        [text] = gate(light, previous, candidate, action)
        assert text.startswith("task T02: " + NONE_YET.format(**SKIP))
    assert gate(light, previous, candidate, "cancel") == [] and gate(light, previous, candidate, "maintenance") == []


def test_the_gate_is_silent_in_normal_mode_and_on_malformed_candidates(tmp_path: Path) -> None:
    seven = _project(tmp_path, 7)
    previous = _state(seven)
    candidate = copy.deepcopy(previous)
    candidate["tasks"][1].update(status="SKIPPED", skip_reason="r")
    gate = workspace_durability.decision_mode_gate_errors
    assert gate(seven, previous, candidate, "update") == [], "normal mode: no decision is read"
    opt_in(seven)
    lightweight = {**candidate, "options": {"mode": "lightweight"}}
    assert gate(seven, previous, {**lightweight, "tasks": "x"}, "update") == []
    assert gate(seven, previous, {**lightweight, "tasks": [7, {"status": "SKIPPED"}]}, "update") == []


def _worked(project: Path) -> None:
    _start(project, "T02")
    _worker(project, "T02", "completed")


def test_a_finish_with_changed_needs_a_replan_decision_in_lightweight(light: Path) -> None:
    _worked(light)
    record = _evidence(light, "T02")
    text = "task T02 cannot finish: " + NONE_YET.format(k="replan", s="T02", c="changed")
    refused(lambda: _finish(light, "T02", replan="changed", reason="T03 added", record=record), light, text)
    decide(light, kind="replan", choice="none")
    refused(
        lambda: _finish(light, "T02", replan="changed", reason="T03 added", record=record), light,
        OTHER.format(s="T02", x="none", c="changed"),
    )
    decide(light, kind="replan", choice="changed")
    _finish(light, "T02", replan="changed", reason="T03 added", record=record)
    assert _task(light, "T02")["replan"]["statement"] == "changed"


def test_a_finish_with_none_and_a_normal_project_need_no_replan_decision(light: Path, tmp_path: Path) -> None:
    _worked(light)
    _finish(light, "T02")
    assert _task(light, "T02")["status"] == "DONE"
    normal = _project(tmp_path / "normal", 7)
    _worked(normal)
    _finish(normal, "T02", replan="changed", reason="T03 added")
    assert _task(normal, "T02")["replan"]["statement"] == "changed"


def test_finalize_needs_a_close_decision_and_writes_no_reflection(ready: Path) -> None:
    refused(lambda: finalize(ready, PLAIN_REFLECTION), ready, "project: " + NONE_YET.format(**CLOSE))
    close_decision(ready, choice="continue")
    refused(
        lambda: finalize(ready, PLAIN_REFLECTION), ready,
        "project: " + OTHER.format(s="project", x="continue", c="close"),
    )
    close_decision(ready)
    finalize(ready, PLAIN_REFLECTION)
    assert _state(ready)["status"] == "DONE"


def test_the_legacy_close_is_refused_early_without_a_close_decision(ready: Path) -> None:
    message = refused(lambda: legacy_close(ready), ready, "project: " + NONE_YET.format(**CLOSE))
    assert "reflection was saved" not in message
    close_decision(ready)
    assert legacy_close(ready)["status"] == "DONE"


def test_a_close_decision_goes_stale_when_a_task_is_added(ready: Path) -> None:
    close_decision(ready)
    new = {
        "id": "T03", "name": "n", "success_criteria": "s", "verification": "v", "effect": {"kind": "none"},
        "spec_refs": [HEADING],
    }
    update_project_data(ready, {"tasks": [new]}, expected_revision=_revision(ready))
    decide(ready, subject="T03")
    skip(ready, "T03")
    refused(lambda: finalize(ready, PLAIN_REFLECTION), ready, "project: " + STALE.format(**CLOSE))
    close_decision(ready)
    finalize(ready, PLAIN_REFLECTION)


# --- the window: a turn-off ends every earlier decision (policy 7), the pair rule stays at policy 6 ------


def test_a_turn_off_and_a_new_opt_in_end_the_earlier_decisions(light: Path) -> None:
    decide(light)
    settings(light, options={"mode": "normal"}, confirmation=USER)
    assert _state(light)["mode_counters"] == {"automated_off": 1, "reopens": 0}
    opt_in(light, PROMPT + " Again, with a new prompt.")
    assert lib.project_mode(_state(light)) == "lightweight"
    refused(lambda: skip(light), light, "task T02: " + NONE_YET.format(**SKIP))
    record = decide(light)["decision"]
    assert record["automated_off"] == 1 and record["judged"]["standing"] == "optin-2"
    skip(light)


def _gate_state(policy: int, off: int, recorded_off: int) -> dict[str, Any]:
    options: dict[str, Any] = {"automated": True} if policy == 6 else {"mode": "lightweight"}
    record = {
        "id": "d-1", "kind": "task-change", "subject": "T02", "options": ["skip", "keep"], "choice": "skip",
        "evidence": ["spec.md"], "confidence": 0.95, "proposer": "c", "assessor": None, "round": None,
        "outcome": "decision", "recorded": "2026-12-04T10:00:00+00:00", "confirmation": None, "revision": 1,
        "judged": {"assignment_counter": 1}, "automated_off": recorded_off,
    }
    return {
        "policy_version": policy, "options": options, "mode_counters": {"automated_off": off, "reopens": 0},
        "automated_decisions": [record], "revision": 1,
        "tasks": [{"id": "T02", "status": "TODO", "assignment_counter": 1}],
    }


def test_decision_gate_windows_the_last_branch_at_policy_seven_only() -> None:
    # A decision recorded before a turn-off (automated_off 0, counter now 1).
    seven = _gate_state(7, off=1, recorded_off=0)
    text = session.decision_gate(seven, "task-change", "T02", "skip")
    assert text is not None
    assert text.startswith(NONE_YET.format(**SKIP))
    six = _gate_state(6, off=1, recorded_off=0)
    assert session.decision_gate(six, "task-change", "T02", "skip") is None, "policy 6 keeps the pair rule"
    # The current window counts at both policies, with the policy's prefix on a refusal.
    assert session.decision_gate(_gate_state(7, off=1, recorded_off=1), "task-change", "T02", "skip") is None
    assert session.decision_gate(_gate_state(6, off=1, recorded_off=1), "task-change", "T02", "skip") is None
    other7 = session.decision_gate(_gate_state(7, off=0, recorded_off=0), "task-change", "T02", "keep")
    other6 = session.decision_gate(_gate_state(6, off=0, recorded_off=0), "task-change", "T02", "keep")
    assert other7 == OTHER.format(s="T02", x="skip", c="keep")
    assert other6 == "automated mode needs a valid decision: the agent's decision for T02 chose 'skip', not 'keep'"
    none6 = session.decision_gate({**six, "automated_decisions": []}, "task-change", "T02", "skip")
    assert none6 is not None
    assert none6.startswith(
        "automated mode needs a valid decision: no current 'task-change' decision for T02; record "
        "one with 'workflow decide' (choice 'skip')"
    )


def test_the_no_decision_refusal_prints_the_exact_decide_call() -> None:
    state = {**_gate_state(7, off=0, recorded_off=0), "automated_decisions": []}
    text = session.decision_gate(state, "task-change", "T02", "skip")
    assert text is not None
    assert text.endswith(
        "the exact call: workflow decide - "
        '{"id": "<new operation id>", "expected_revision": 1, "by": "agent", "kind": "task-change", '
        '"subject": "T02", "choice": "skip", "options": ["skip", "keep"], '
        '"evidence": ["<record id or project file>"], "confidence": <0 to 1>, "proposer": "<your name>", '
        '"assessor": "<another agent>"}'
    )


def test_the_window_for_the_project_follows_the_reopen_counter_at_policy_seven() -> None:
    state = _gate_state(7, off=0, recorded_off=0)
    state["automated_decisions"][0].update(kind="project-close", subject="project", choice="close")
    state["automated_decisions"][0]["judged"] = {"task_count": 1, "reopens": 0}
    state["tasks"] = [{"id": "T02", "status": "DONE"}]
    assert session.decision_gate(state, "project-close", "project", "close") is None
    state["mode_counters"]["reopens"] = 1
    close_text = session.decision_gate(state, "project-close", "project", "close")
    assert close_text is not None
    assert close_text.startswith(NONE_YET.format(**CLOSE))


def test_the_state_files_are_untouched_by_a_refused_decide(light: Path) -> None:
    before = _files(light)
    with pytest.raises(WorkspaceError):
        decide(light, kind="migration", options=["a", "b"])
    assert _files(light) == before
    assert json.loads((light / "project.json").read_text(encoding="utf-8"))["revision"] == _revision(light)

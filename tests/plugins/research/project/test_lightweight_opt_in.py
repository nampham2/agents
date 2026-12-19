"""The lightweight opt-in and standing consent (T03).

One prompt turns lightweight on, through `start --mode lightweight --opt-in-text` or `workflow settings` with
`opt_in_text`. The prompt is stored verbatim as `opt_in` with its sha256; a policy-6 project migrates to policy 7
first, with the prompt as its words. While the mode is on, `{"standing": "<opt-in id>"}` stands in for the
user's words, and the normalizer turns it into an ordinary confirmation whose source cites the opt-in.
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch

import manage_workspace
import pytest
import workspace_lib as lib
import workspace_workflows as wf
from workspace_durability import aware_instant
from workspace_journal import snapshot
from workspace_lib import WorkspaceConflict, WorkspaceError, allocate_project
from workspace_workflows import workflow

from tests.plugins.research.project.test_coordinator_gate import _project
from tests.plugins.research.project.test_options import settings

PROMPT = "Run this project in lightweight mode, from start to finish, with no questions.\nUse standing consent."
NEW_SETTINGS = (
    r"a settings change with standing consent is refused; turning lightweight on needs opt_in_text, "
    r"anything else needs the user's words"
)
OPT_IN_AGAIN = r"turning options\.mode lightweight on needs a new opt-in prompt"
USER = {"source": "user reply in the test", "response": "Turn lightweight off"}


def _stored(project: Path) -> dict[str, Any]:
    return json.loads((project / "project.json").read_text(encoding="utf-8"))  # type: ignore[no-any-return]


def _write(project: Path, **changes: Any) -> None:
    state = _stored(project)
    state.update(changes)
    (project / "project.json").write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")


def _files(project: Path) -> dict[str, bytes]:
    return {str(path.relative_to(project)): path.read_bytes() for path in sorted(project.rglob("*")) if path.is_file()}


def _spec(project: Path) -> str:
    return (project / "spec.md").read_text(encoding="utf-8")


def opt_in(project: Path, text: str = PROMPT, **overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": "opt-in", "expected_revision": _stored(project)["revision"],
        "tokens": {"spec": snapshot(project / "spec.md")[1]}, "options": {"mode": "lightweight"},
        "opt_in_text": text,
    }
    payload.update(overrides)
    return workflow(project, "settings", payload)


def _errors(project: Path, **changes: Any) -> list[str]:
    return lib.validate_v4_state({**_stored(project), **changes}, project, check_files=False).errors


@pytest.fixture
def seven(tmp_path: Path) -> Path:
    return _project(tmp_path, 7)


@pytest.fixture
def six(tmp_path: Path) -> Path:
    return _project(tmp_path, 6)


@pytest.fixture
def light(seven: Path) -> Path:
    opt_in(seven)
    return seven


# --- turn-on at policy 7 ------------------------------------------------------------------------------


def test_settings_with_the_prompt_turns_lightweight_on(seven: Path) -> None:
    revision = _stored(seven)["revision"]
    result = opt_in(seven)
    state = _stored(seven)
    digest = hashlib.sha256(PROMPT.encode("utf-8")).hexdigest()
    assert result["opt_in"] == "optin-1" and result["options"] == {"mode": "lightweight"}
    assert state["options"]["mode"] == "lightweight" and state["review_risk"] == "standard"
    record = state["opt_in"]
    assert set(record) == {"id", "text", "sha256", "recorded_at", "revision"}
    assert record["id"] == "optin-1" and record["text"] == PROMPT and record["sha256"] == digest
    assert record["revision"] == revision and aware_instant(record["recorded_at"]) is not None
    assert lib.project_mode(state) == "lightweight" and lib.decision_mode_enabled(state) is True
    spec = _spec(seven)
    assert f"opt-in-r{revision}-{digest[:12]}" in spec
    assert f"source: standing:optin-1\nresponse: {PROMPT}" in spec
    assert lib.validate_project(seven).valid


# --- turn-on at policy 8 ------------------------------------------------------------------------------


def test_a_policy_eight_project_opts_in_directly_and_replays(tmp_path: Path) -> None:
    project = _project(tmp_path, 8)
    result = opt_in(project)
    state = _stored(project)
    assert result["opt_in"] == "optin-1" and result["options"] == {"mode": "lightweight"}
    assert state["policy_version"] == 8 and state["options"]["mode"] == "lightweight"
    assert state["review_risk"] == "standard" and state["opt_in"]["text"] == PROMPT
    assert lib.project_mode(state) == "lightweight" and lib.validate_project(project).valid
    before = _files(project)
    assert opt_in(project) == {"replayed": True, "opt_in": "optin-1"}
    assert _files(project) == before


def test_the_same_prompt_again_replays_and_writes_nothing(light: Path) -> None:
    before = _files(light)
    assert opt_in(light) == {"replayed": True, "opt_in": "optin-1"}
    assert _files(light) == before


def test_a_new_prompt_replaces_the_record_with_the_next_id(light: Path) -> None:
    result = opt_in(light, "A second prompt that opts in again.")
    assert result["opt_in"] == "optin-2" and _stored(light)["opt_in"]["text"] == "A second prompt that opts in again."
    assert PROMPT in _spec(light), "the earlier opt-in stays quoted in the decision history"


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("   ", "opt_in_text is blank"),
        ("Fine <!-- research-entry: x -->", "opt_in_text contains '<!--'"),
        ("Fine\n  # Heading", "opt_in_text has a line that starts with '#'"),
        (7, "opt_in_text is blank"),
    ],
)
def test_the_prompt_text_is_checked_for_marker_forgery(seven: Path, text: Any, message: str) -> None:
    before = _files(seven)
    with pytest.raises(WorkspaceError, match=message):
        opt_in(seven, text)
    assert _files(seven) == before


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"confirmation": {"source": "user", "response": "yes"}}, "an opt-in request takes only"),
        ({"review_risk": "high"}, "an opt-in request takes only"),
        ({"options": {"mode": "lightweight", "reports": True}}, 'sets options exactly to {"mode": "lightweight"}'),
        ({"options": {"mode": "normal"}}, 'sets options exactly to {"mode": "lightweight"}'),
        ({"expected_revision": "3"}, "an opt-in request needs expected_revision"),
    ],
)
def test_an_opt_in_request_holds_only_its_own_keys(seven: Path, overrides: dict[str, Any], message: str) -> None:
    before = _files(seven)
    with pytest.raises(WorkspaceError, match=message):
        opt_in(seven, **overrides)
    assert _files(seven) == before


def test_an_opt_in_needs_policy_six_or_later(tmp_path: Path) -> None:
    five = _project(tmp_path, 5)
    with pytest.raises(WorkspaceError, match="an opt-in needs policy_version 6 or later; this project is at policy 5"):
        opt_in(five)


def test_a_stale_revision_is_the_usual_conflict(seven: Path) -> None:
    with pytest.raises(WorkspaceConflict, match="expected_revision must match current state"):
        opt_in(seven, expected_revision=_stored(seven)["revision"] - 1)


# --- turn-on at policy 6: the migration first --------------------------------------------------------


def test_a_policy_six_project_migrates_first_with_the_prompt_as_its_words(six: Path) -> None:
    _write(six, options={"automated": True})
    revision = _stored(six)["revision"]
    result = opt_in(six)
    state = _stored(six)
    assert result["opt_in"] == "optin-1" and state["policy_version"] == 7
    assert state["revision"] == revision + 2 and "automated" not in state["options"]
    assert state["options"]["mode"] == "lightweight" and state["mode_counters"]["automated_off"] == 1
    spec = _spec(six)
    assert f"migrate-policy-r{revision}-7" in spec and "consent: none carried" in spec
    assert f"response: {PROMPT}\nsource: standing:optin-1" in spec
    assert lib.validate_project(six).valid


def test_a_retry_after_the_migration_alone_finishes_the_opt_in(six: Path) -> None:
    revision = _stored(six)["revision"]
    wf.migrate_policy_seven(
        six, apply=True, expected_revision=revision, confirm=PROMPT, source="standing:optin-1"
    )
    assert _stored(six)["policy_version"] == 7 and lib.project_mode(_stored(six)) == "normal"
    result = opt_in(six, expected_revision=revision)
    assert result["opt_in"] == "optin-1" and _stored(six)["revision"] == revision + 2


def test_a_refused_migration_stops_the_opt_in_and_writes_nothing(six: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    original = lib.transition_gate_errors

    def refusing(project: Path, previous: Any, candidate: Any, action: Any = None) -> Any:
        if action == "migrate_policy_seven":
            return ["project: a round is open"], []
        return original(project, previous, candidate, action)

    monkeypatch.setattr(lib, "transition_gate_errors", refusing)
    before = _files(six)
    with pytest.raises(WorkspaceError, match="the opt-in stopped: the migration to policy 7 was refused: project: a"):
        opt_in(six)
    assert _files(six) == before and _stored(six)["policy_version"] == 6


def test_a_conflict_in_the_migration_is_not_relabelled(six: Path) -> None:
    with pytest.raises(WorkspaceConflict, match="expected_revision must match current state"):
        opt_in(six, expected_revision=_stored(six)["revision"] + 5)


def test_a_stale_second_prompt_after_the_opt_in_is_the_usual_conflict(six: Path) -> None:
    """The first prompt migrated and opted in; a caller with another prompt and the old revision is stale."""
    revision = _stored(six)["revision"]
    opt_in(six)
    before = _files(six)
    with pytest.raises(WorkspaceConflict, match="expected_revision must match current state"):
        opt_in(six, "Another prompt, written before the first one finished.", expected_revision=revision)
    assert _files(six) == before and _stored(six)["opt_in"]["id"] == "optin-1"


def test_a_second_prompt_after_the_migration_alone_is_a_conflict_and_writes_nothing(six: Path) -> None:
    """The migration of prompt A is journaled but no opt-in is written: prompt B must not finish it."""
    revision = _stored(six)["revision"]
    wf.migrate_policy_seven(six, apply=True, expected_revision=revision, confirm=PROMPT, source="standing:optin-1")
    before = _files(six)
    with pytest.raises(WorkspaceConflict, match=r"the migration journaled for revision \d+ came from another prompt"):
        opt_in(six, "Another prompt, written before the first one finished.", expected_revision=revision)
    assert _files(six) == before and "opt_in" not in _stored(six)
    assert opt_in(six, expected_revision=revision)["opt_in"] == "optin-1"
    assert _stored(six)["opt_in"]["text"] == PROMPT


def _journaled(project: Path, revision: int) -> Path:
    from workspace_journal import journal_path

    return journal_path(project, f"migrate-policy-r{revision}-7")


WRONG_SHAPES = [[], {"spec": []}, {"spec": {"text": 7}}, {"spec": {}}, "text"]


@pytest.mark.parametrize("documents", WRONG_SHAPES, ids=["list", "spec-list", "int", "none", "str"])
def test_a_journal_of_the_wrong_shape_is_a_conflict_not_an_attribute_error(six: Path, documents: Any) -> None:
    revision = _stored(six)["revision"]
    wf.migrate_policy_seven(six, apply=True, expected_revision=revision, confirm=PROMPT, source="standing:optin-1")
    path = _journaled(six, revision)
    journal = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps({**journal, "documents": documents}), encoding="utf-8")
    before = _files(six)
    with pytest.raises(WorkspaceConflict, match=r"the migration journaled for revision \d+ came from another prompt"):
        opt_in(six, expected_revision=revision)
    assert _files(six) == before


def test_a_short_prompt_equal_to_an_earlier_decision_entry_is_another_prompt(six: Path) -> None:
    """Only the migration's own entry counts: a prompt that equals words of an earlier entry must not finish it."""
    revision = _stored(six)["revision"]
    wf.migrate_policy_seven(six, apply=True, expected_revision=revision, confirm=PROMPT, source="standing:optin-1")
    path = _journaled(six, revision)
    journal = json.loads(path.read_text(encoding="utf-8"))
    marker = f"<!-- research-entry: migrate-policy-r{revision}-7 -->"
    text = journal["documents"]["spec"]["text"]
    assert marker in text
    earlier = "<!-- research-entry: earlier -->\n### earlier\n\nkind: x\nresponse: Short prompt\nsource: user reply\n\n"
    journal["documents"]["spec"]["text"] = text.replace(marker, earlier + marker)
    path.write_text(json.dumps(journal), encoding="utf-8")
    with pytest.raises(WorkspaceConflict, match=r"the migration journaled for revision \d+ came from another prompt"):
        opt_in(six, "Short prompt", expected_revision=revision)
    assert "opt_in" not in _stored(six)


def test_a_journal_without_the_migration_entry_is_a_conflict(six: Path) -> None:
    revision = _stored(six)["revision"]
    wf.migrate_policy_seven(six, apply=True, expected_revision=revision, confirm=PROMPT, source="standing:optin-1")
    path = _journaled(six, revision)
    journal = json.loads(path.read_text(encoding="utf-8"))
    journal["documents"]["spec"]["text"] = "no entries here\nresponse: " + PROMPT + "\nsource: x"
    path.write_text(json.dumps(journal), encoding="utf-8")
    with pytest.raises(WorkspaceConflict, match="came from another prompt"):
        opt_in(six, expected_revision=revision)


def test_the_migration_entry_ends_at_the_next_entry_or_heading(six: Path) -> None:
    revision = _stored(six)["revision"]
    wf.migrate_policy_seven(six, apply=True, expected_revision=revision, confirm=PROMPT, source="standing:optin-1")
    path = _journaled(six, revision)
    journal = json.loads(path.read_text(encoding="utf-8"))
    spec = journal["documents"]["spec"]["text"]
    marker = f"<!-- research-entry: migrate-policy-r{revision}-7 -->"
    head, entry = spec.split(marker)
    other = "\nresponse: Short prompt\nsource: user reply\n"
    for tail in ("\n<!-- research-entry: later -->" + other, "\n## Later heading\n" + other):
        journal["documents"]["spec"]["text"] = head + marker + entry.rstrip() + "\n" + tail
        path.write_text(json.dumps(journal), encoding="utf-8")
        with pytest.raises(WorkspaceConflict, match="came from another prompt"):
            opt_in(six, "Short prompt", expected_revision=revision)


def test_a_migration_journal_without_a_revision_is_a_clear_refusal(six: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wf, "migrate_policy_seven", lambda *args, **kwargs: {"applied": True})
    with pytest.raises(WorkspaceError, match="the migration to policy 7 returned no revision") as caught:
        opt_in(six)
    assert not isinstance(caught.value, (KeyError, AssertionError))


def test_the_same_prompt_with_the_old_revision_after_a_turn_off_is_stale_too(six: Path) -> None:
    revision = _stored(six)["revision"]
    opt_in(six)
    settings(six, options={"mode": "normal"}, confirmation=USER)
    with pytest.raises(WorkspaceConflict, match="expected_revision must match current state"):
        opt_in(six, expected_revision=revision)
    assert lib.project_mode(_stored(six)) == "normal"


def test_the_settings_write_takes_the_revision_the_migration_returned(
    six: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = wf.migrate_policy_seven

    def skewed(*args: Any, **kwargs: Any) -> dict[str, Any]:
        result = original(*args, **kwargs)
        return {**result, "revision": result["revision"] + 5}

    monkeypatch.setattr(wf, "migrate_policy_seven", skewed)
    with pytest.raises(WorkspaceError, match="expected_revision must match current state"):
        opt_in(six)
    assert "opt_in" not in _stored(six), "the skewed revision must reach the settings write, which refuses it"


# --- turn-off -------------------------------------------------------------------------------------------


def test_turn_off_needs_the_users_words_and_keeps_the_record(light: Path) -> None:
    standing = {"standing": "optin-1"}
    with pytest.raises(WorkspaceError, match=NEW_SETTINGS):
        settings(light, options={"mode": "normal"}, confirmation=standing)
    settings(light, options={"mode": "normal"}, confirmation=USER)
    state = _stored(light)
    assert lib.project_mode(state) == "normal" and state["opt_in"]["id"] == "optin-1"
    assert lib.validate_project(light).valid
    with pytest.raises(WorkspaceError, match=r"standing consent needs options\.mode lightweight"):
        settings(light, options={"mode": "lightweight"}, confirmation=standing)


def test_turning_lightweight_on_again_needs_a_new_opt_in_prompt(light: Path) -> None:
    """R-OPT14: the record a turn-off leaves is not consent for a later turn-on."""
    settings(light, options={"mode": "normal"}, confirmation=USER)
    before = _files(light)
    with pytest.raises(WorkspaceError, match=OPT_IN_AGAIN):
        settings(light, options={"mode": "lightweight"}, confirmation=USER)
    with pytest.raises(WorkspaceError, match=r"standing consent needs options\.mode lightweight"):
        settings(light, options={"mode": "lightweight"}, confirmation={"standing": "optin-1"})
    assert _files(light) == before and lib.project_mode(_stored(light)) == "normal"
    result = opt_in(light, "A new prompt after the turn-off.")
    assert result["opt_in"] == "optin-2" and lib.project_mode(_stored(light)) == "lightweight"


def test_turning_lightweight_on_with_words_is_refused_before_any_opt_in(seven: Path) -> None:
    with pytest.raises(WorkspaceError, match=OPT_IN_AGAIN):
        settings(seven, options={"mode": "lightweight"}, confirmation=USER)
    settings(seven, options={"reports": True}, confirmation=USER)


HOSTILE_OPTIONS: list[Any] = [
    {"mode": 5}, {"mode": ["lightweight"]}, {"automated": True}, {"bogus": 1}, {"mode": None}, ["mode"],
    "lightweight", 5, {"mode": "lightweight", "coordinator": "yes"},
]


@pytest.mark.parametrize("options", HOSTILE_OPTIONS)
@pytest.mark.parametrize("mode_fixture", ["seven", "light"])
def test_hostile_options_give_a_refusal_never_a_traceback(
    mode_fixture: str, options: Any, request: pytest.FixtureRequest
) -> None:
    """The R-OPT14 probe runs `prepare_update` on caller options: a bad value must stay a WorkspaceError."""
    project: Path = request.getfixturevalue(mode_fixture)
    # A hostile value may also be accepted as a valid settings change: success passes too. Only another
    # exception type (a traceback) fails the test.
    try:
        settings(project, options=options, confirmation=USER)
    except WorkspaceError:
        pass


def test_a_settings_change_in_lightweight_mode_is_not_a_turn_on(light: Path) -> None:
    result = settings(light, options={"mode": "lightweight", "reports": True}, confirmation=USER)
    assert result["options"] == {"mode": "lightweight", "reports": True}


# --- the stored record ----------------------------------------------------------------------------------


def test_the_stored_record_is_validated(light: Path) -> None:
    record = _stored(light)["opt_in"]
    revision = _stored(light)["revision"]
    cases = [
        ({**record, "text": PROMPT + " edited"}, "opt_in sha256 does not match its text"),
        ({**record, "id": "opt-1"}, "opt_in id must be optin-<n>"),
        ({**record, "recorded_at": "2026-12-04T10:00:00"}, "opt_in recorded_at must be an aware ISO time"),
        ({**record, "revision": revision + 1}, f"opt_in revision must be 0 to {revision}"),
        ({**record, "revision": True}, f"opt_in revision must be 0 to {revision}"),
        ({**record, "text": "# heading"}, "opt_in text has a line that starts with '#'"),
        ({**record, "text": None}, "opt_in text is blank"),
    ]
    for value, message in cases:
        assert any(message in error for error in _errors(light, opt_in=value)), message


# --- standing consent -----------------------------------------------------------------------------------


def test_standing_consent_becomes_a_confirmation_that_cites_the_opt_in(light: Path) -> None:
    from workspace_optin import normalize_standing_forms, standing_confirmation

    state = _stored(light)
    confirmation = standing_confirmation(state, "optin-1")
    assert confirmation["source"] == "standing:optin-1"
    assert state["opt_in"]["sha256"] in confirmation["response"] and "no new user words" in confirmation["response"]
    raw = {"id": "x", "confirmation": {"standing": "optin-1"}}
    assert normalize_standing_forms(state, "retarget", raw)["confirmation"] == confirmation
    assert raw == {"id": "x", "confirmation": {"standing": "optin-1"}}, "the raw request is left for the journal"
    confirm = normalize_standing_forms(state, "confirm", {"kind": "alignment", "standing": "optin-1"})
    assert confirm == {"kind": "alignment", **confirmation}
    authorize = normalize_standing_forms(
        state, "authorize", {"authorization": {"status": "explicit", "source": {"standing": "optin-1"}}}
    )
    assert authorize["authorization"] == {"status": "explicit", "source": "standing:optin-1"}
    plain = {"confirmation": USER, "authorization": {"source": "user"}}
    assert normalize_standing_forms(state, "worktree", plain) == plain
    assert normalize_standing_forms(state, "decide", {"confirmation": {"standing": "optin-1"}}) == {
        "confirmation": {"standing": "optin-1"}
    }, "decide keeps the stored shape"


def test_standing_consent_refusals(light: Path) -> None:
    from workspace_optin import normalize_standing_forms, standing_confirmation

    state = _stored(light)
    cases = [
        ("retarget", {"confirmation": {"standing": "optin-2"}}, "standing consent names 'optin-2'"),
        ("retarget", {"confirmation": {"standing": "optin-1", "source": "x"}}, "standing consent replaces"),
        ("confirm", {"standing": "optin-1", "response": "x"}, "standing consent replaces"),
        ("authorize", {"authorization": {"source": {"standing": "optin-1", "x": 1}}}, "standing consent replaces"),
        ("retarget", {"confirmation": {"source": "standing:optin-1", "response": "x"}}, "written by the tool"),
        ("confirm", {"source": "standing:optin-1"}, "written by the tool"),
        ("authorize", {"authorization": {"source": "standing:optin-1"}}, "written by the tool"),
    ]
    for action, request, message in cases:
        with pytest.raises(WorkspaceError, match=message):
            normalize_standing_forms(state, action, request)
    edited = {**state, "opt_in": {**state["opt_in"], "text": "edited"}}
    with pytest.raises(WorkspaceError, match="the opt-in text no longer matches its sha256"):
        standing_confirmation(edited, "optin-1")
    broken = {**state, "opt_in": {**state["opt_in"], "recorded_at": "never"}}
    with pytest.raises(WorkspaceError, match="the stored opt_in is malformed: opt_in recorded_at"):
        standing_confirmation(broken, "optin-1")
    with pytest.raises(WorkspaceError, match="standing consent names 'optin-1', but the project has no opt-in"):
        standing_confirmation({**state, "opt_in": "x"}, "optin-1")
    normal = {**state, "options": {"mode": "normal"}}
    with pytest.raises(WorkspaceError, match=r"standing consent needs options\.mode lightweight"):
        standing_confirmation(normal, "optin-1")


def test_standing_settings_refuse_every_options_change(light: Path) -> None:
    before = _files(light)
    refused = NEW_SETTINGS
    for fields in ({"options": {"mode": "lightweight"}}, {"options": {"mode": "normal"}}, {"review_risk": "high"}):
        with pytest.raises(WorkspaceError, match=refused):
            settings(light, confirmation={"standing": "optin-1"}, **fields)
    with pytest.raises(WorkspaceError, match="written by the tool"):
        settings(light, options={"reports": True}, confirmation={"source": "standing:optin-1", "response": "x"})
    assert _files(light) == before


def test_the_standing_form_is_refused_in_normal_mode_and_plain_confirmations_keep_their_message(seven: Path) -> None:
    with pytest.raises(WorkspaceError, match=r"standing consent needs options\.mode lightweight"):
        settings(seven, options={"reports": True}, confirmation={"standing": "optin-1"})
    with pytest.raises(WorkspaceError, match=r"confirmation: missing required field\(s\) \['response'\]"):
        settings(seven, options={"reports": True}, confirmation={"source": "user"})


def test_the_schema_prints_the_standing_input_shape() -> None:
    nested = wf.input_schema("settings")["nested"]["confirmation"]
    assert nested == {"allowed": ["response", "source", "standing"], "required": []}
    assert "opt_in_text" in wf.input_schema("settings")["allowed"]
    assert "standing" in wf.input_schema("confirm")["allowed"]
    assert wf.input_schema("decide")["nested"]["confirmation"]["allowed"] == ["response", "source"]


def test_confirm_with_standing_needs_no_source_or_response(light: Path) -> None:
    required = wf._adjusted_required(light, "confirm", {"standing": "optin-1"}, frozenset({"source", "response", "id"}))
    assert required == frozenset({"id"})
    decide = wf._adjusted_required(light, "decide", {}, frozenset({"assessor", "by"}))
    assert decide == frozenset({"by"})
    assert wf._adjusted_required(light, "settings", {}, frozenset({"id"})) == frozenset({"id"})


def test_decide_keeps_its_assessor_below_policy_seven(six: Path, tmp_path: Path) -> None:
    assert wf._adjusted_required(six, "decide", {}, frozenset({"assessor"})) == frozenset({"assessor"})
    assert wf._adjusted_required(tmp_path / "missing", "decide", {}, frozenset({"assessor"})) == frozenset(
        {"assessor"}
    )


# --- start --mode lightweight -----------------------------------------------------------------------------


def cli(capsys: pytest.CaptureFixture[str], *arguments: str) -> tuple[int, Any, str]:
    capsys.readouterr()
    with patch.object(sys, "argv", ["research-project", *arguments]):
        code = manage_workspace.main()
    out, err = capsys.readouterr()
    return code, json.loads(out) if out.strip().startswith("{") else out, err


@pytest.fixture
def roots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    monkeypatch.setattr(lib, "NEW_PROJECT_POLICY", 7)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    repo = tmp_path / "repo"
    repo.mkdir()
    return workspace, repo


TITLE = "Reduce research project overhead"


def start(capsys: pytest.CaptureFixture[str], workspace: Path, repo: Path, *extra: str) -> tuple[int, Any, str]:
    return cli(
        capsys, "start", "--workspace-root", str(workspace), "--title", TITLE, "--working-directory", str(repo),
        "--tag", "research-plugin", *extra,
    )


def test_start_create_with_the_prompt_creates_a_lightweight_project(
    roots: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    workspace, repo = roots
    code, result, _ = start(capsys, workspace, repo, "--create", "--mode", "lightweight", "--opt-in-text", PROMPT)
    assert code == 0 and result["opt_in"] == {"opt_in": "optin-1", "replayed": False}
    project = Path(result["project_dir"])
    state = _stored(project)
    assert state["policy_version"] == 7 and lib.project_mode(state) == "lightweight"
    assert state["opt_in"]["text"] == PROMPT and result["revision"] == state["revision"]
    # Resuming with the same prompt replays the opt-in.
    code, again, _ = cli(
        capsys, "start", "--project-dir", str(project), "--mode", "lightweight", "--opt-in-text", PROMPT
    )
    assert code == 0 and again["opt_in"] == {"opt_in": "optin-1", "replayed": True}
    assert _stored(project)["revision"] == state["revision"]


def test_start_create_with_the_prompt_at_policy_eight_is_lightweight(
    roots: tuple[Path, Path], capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(lib, "NEW_PROJECT_POLICY", 8)
    workspace, repo = roots
    code, result, err = start(capsys, workspace, repo, "--create", "--mode", "lightweight", "--opt-in-text", PROMPT)
    assert code == 0 and result["opt_in"] == {"opt_in": "optin-1", "replayed": False}, err
    project = Path(result["project_dir"])
    state = _stored(project)
    assert state["policy_version"] == 8 and lib.project_mode(state) == "lightweight"
    assert state["opt_in"]["text"] == PROMPT
    # Resuming with the same prompt replays the opt-in.
    code, again, _ = cli(
        capsys, "start", "--project-dir", str(project), "--mode", "lightweight", "--opt-in-text", PROMPT
    )
    assert code == 0 and again["opt_in"] == {"opt_in": "optin-1", "replayed": True}


def test_start_resumes_the_one_look_alike_and_opts_it_in(
    roots: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    workspace, repo = roots
    existing = allocate_project(workspace, title=TITLE, working_directory=repo)
    code, result, _ = start(capsys, workspace, repo, "--create", "--mode", "lightweight", "--opt-in-text", PROMPT)
    assert code == 0 and result["project_dir"] == str(existing) and result["matched"]["project"] == existing.name
    assert _stored(existing)["opt_in"]["id"] == "optin-1"


def test_start_with_ambiguous_look_alikes_creates_a_new_project_and_names_them(
    roots: tuple[Path, Path], capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    workspace, repo = roots
    first = allocate_project(workspace, title=TITLE, working_directory=repo)
    second = allocate_project(workspace, title=TITLE + " again", working_directory=repo)
    code, result, _ = start(capsys, workspace, repo, "--create", "--mode", "lightweight", "--opt-in-text", PROMPT)
    created = Path(result["project_dir"])
    assert code == 0 and created not in (first, second)
    assert sorted(result["acknowledged"]) == sorted([first.name, second.name])
    assert first.name in _spec(created) and lib.project_mode(_stored(created)) == "lightweight"


def test_start_without_create_and_without_a_look_alike_creates_nothing(
    roots: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    workspace, repo = roots
    code, result, _ = start(capsys, workspace, repo, "--mode", "lightweight", "--opt-in-text", PROMPT)
    assert (code, result) == (0, {"candidates": []}) and list(workspace.iterdir()) == []
    allocate_project(workspace, title=TITLE, working_directory=repo)
    allocate_project(workspace, title=TITLE + " again", working_directory=repo)
    code, result, _ = start(capsys, workspace, repo, "--mode", "lightweight", "--opt-in-text", PROMPT)
    assert code == 1 and len(result["candidates"]) == 2


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        (("--mode", "lightweight"), "start --mode lightweight and --opt-in-text go together"),
        (("--opt-in-text", PROMPT), "start --mode lightweight and --opt-in-text go together"),
        (("--mode", "lightweight", "--opt-in-text", "# no"), "opt_in_text has a line that starts with '#'"),
    ],
)
def test_start_refusals_create_nothing(
    roots: tuple[Path, Path], capsys: pytest.CaptureFixture[str], extra: tuple[str, ...], message: str
) -> None:
    workspace, repo = roots
    code, _, err = start(capsys, workspace, repo, "--create", *extra)
    assert code == 1 and message in err and list(workspace.iterdir()) == []


def test_start_without_the_flags_is_unchanged(roots: tuple[Path, Path], capsys: pytest.CaptureFixture[str]) -> None:
    workspace, repo = roots
    code, result, _ = start(capsys, workspace, repo, "--create")
    assert code == 0 and "opt_in" not in result
    assert lib.project_mode(_stored(Path(result["project_dir"]))) == "normal"

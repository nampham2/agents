"""Named repository output roots: the `name` on a worktree entry and the `root` that resolves to it.

A project whose code lives in a repository other than its target could not declare such a file as an
output, because the reference vocabulary was the four built-in words (`2026-12-10-004`, `-011`,
`-014`). The name on a recorded repository worktree is the fifth spelling, and only a repository
entry may carry one: a `kind: none` root could never be code.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Any

import pytest
import workspace_goldfish as goldfish
import workspace_lib
from workspace_context import Budget, capture_fingerprint, classify_evidence, fingerprint
from workspace_delivery import mr_gate_errors
from workspace_evidence import _applicability_lines
from workspace_gates import task_worktree
from workspace_lib import (
    REFERENCE_ROOTS,
    WorkspaceError,
    _resolve_local_reference,
    validate_v3_state,
    validate_v4_state,
)
from workspace_reports import _citation
from workspace_session import update_project_data
from workspace_workflows import input_schema

from tests.conftest import REPO_ROOT
from tests.plugins.research.project.test_delivery import op
from tests.plugins.research.project.test_goldfish import close, open_round, refuses, report
from tests.plugins.research.project.test_packets import _load_state, _project
from tests.plugins.research.project.test_worktrees import (
    add_worktree,
    entry,
    errors_for,
    git,
    load_state,
    make_project,
    make_repository,
    record,
    refused,
    state_with,
)

SKILL_SCRIPTS = REPO_ROOT / "plugins/research/skills/project/scripts"
PREDICATES = ("is_code_task", "writes_target_code")


@pytest.fixture
def repository(tmp_path: Path) -> Path:
    return make_repository(tmp_path)


@pytest.fixture
def gated(monkeypatch: pytest.MonkeyPatch) -> None:
    """The Goldfish gates start at `GOLDFISH_FROM`, a far-future placeholder; move it into the past."""
    monkeypatch.setattr(workspace_lib, "GOLDFISH_FROM", "2000-01-01T00:00:00+00:00")


@pytest.fixture
def linked(repository: Path) -> Path:
    return add_worktree(repository)


def task(**overrides: Any) -> dict[str, Any]:
    """One task of the shape `2026-12-10-018` writes: no policy, so no durable keys."""
    base: dict[str, Any] = {
        "id": "T01",
        "name": "Write the file",
        "status": "TODO",
        "depends_on": [],
        "outputs": [],
        "success_criteria": "The file exists",
        "verification": "Validate the state",
        "evidence": [],
        "effect": {"kind": "local_write", "description": "write it"},
        "authorization": {
            "required": False, "status": "not_required", "scope": None, "source": None, "authorized_at": None,
        },
        "receipts": [],
        "skip_reason": None,
        "block_reason": None,
    }
    base.update(overrides)
    return base


def named_directory(tmp_path: Path, name: str = "agents") -> Path:
    root = tmp_path / name
    root.mkdir()
    return root


def named_entry(root: Path, name: object = "agents") -> dict[str, Any]:
    return entry(name=name, role="additional", repository=str(root.parent / "repo"), path=str(root))


def test_the_worktree_schema_lists_name() -> None:
    schema = input_schema("worktree")
    assert "name" in schema["allowed"] and "name" not in schema["required"]
    assert all("name" not in keys for keys in schema["required_by"].values())


def test_a_recorded_name_is_stored_and_repeats_no_record(tmp_path: Path, repository: Path, linked: Path) -> None:
    project = make_project(tmp_path, repository)
    record(project, linked, name="agents", role="additional")
    assert load_state(project)["worktrees"][0]["name"] == "agents"
    # The path guard fires before any name rule, so a second record is never a rename.
    refused(project, "already recorded", record, linked, name="other", role="additional")
    assert load_state(project)["worktrees"][0]["name"] == "agents"


def test_the_target_entry_refuses_a_name(tmp_path: Path, repository: Path, linked: Path) -> None:
    """A name is for a repository the project does not target; on the target it would escape the MR gate."""
    project = make_project(tmp_path, repository)
    refused(project, "name must be null when role is target", record, linked, name="agents")
    # And a hand edit cannot smuggle one in: the state validator refuses it too.
    assert "name must be null when role is target" in "\n".join(
        errors_for(tmp_path, [entry(name="agents")])
    )


def test_a_recorded_name_is_checked_before_the_record_commits(
    tmp_path: Path, repository: Path, linked: Path
) -> None:
    """The record path validates before it writes, so a bad name never reaches `project.json`."""
    project = make_project(tmp_path, repository)
    # `refused` asserts the refusal leaves `project.json` byte-identical.
    refused(
        project, "name must be lowercase letters, digits and hyphens",
        record, linked, name="Agents", role="additional",
    )


@pytest.mark.parametrize("name", sorted(REFERENCE_ROOTS))
def test_a_name_must_not_be_a_builtin_root(tmp_path: Path, name: str) -> None:
    errors = errors_for(tmp_path, [named_entry(Path("/other.worktrees/x"), name)], check_files=False)
    assert any(
        f"worktree #1: name must not be a reference root: {', '.join(sorted(REFERENCE_ROOTS))}" in e for e in errors
    ), errors


@pytest.mark.parametrize("name", ["Agents", "agents_x", "a" * 65, "", 5])
def test_a_malformed_name_is_refused(tmp_path: Path, name: object) -> None:
    errors = errors_for(tmp_path, [named_entry(Path("/other.worktrees/x"), name)], check_files=False)
    assert any(
        "worktree #1: name must be lowercase letters, digits and hyphens, at most 64 characters" in e
        for e in errors
    ), errors


def test_a_name_may_be_64_characters(tmp_path: Path) -> None:
    assert errors_for(tmp_path, [named_entry(Path("/other.worktrees/2026-01-01-001"), "a" * 64)]) == []


def test_a_name_is_optional(tmp_path: Path) -> None:
    assert errors_for(tmp_path, [entry()], working_directory=entry()["path"]) == []


def test_a_duplicate_name_is_refused(tmp_path: Path) -> None:
    errors = errors_for(
        tmp_path,
        [
            named_entry(Path("/a.worktrees/2026-01-01-001")),
            entry(name="agents", role="additional", repository="/b", path="/b.worktrees/2026-01-01-001"),
        ],
    )
    assert any(
        "worktree #2: duplicate worktree name agents; worktree #1 already holds it" in e for e in errors
    ), errors


def test_a_name_needs_a_repository(tmp_path: Path, repository: Path) -> None:
    """A `kind: none` entry refuses a name: a root that could never be code is useless and silent."""
    plain = tmp_path / "plain"
    plain.mkdir()
    project = make_project(tmp_path, plain)
    refused(project, "name must be null when kind is none", record, plain, kind="none", name="agents")


def test_recorded_root_paths_reads_only_well_formed_names() -> None:
    roots = workspace_lib.recorded_root_paths  # looked up at run time: an older build has no such reader
    assert roots(None) == {}
    assert roots({"worktrees": "nope"}) == {}
    malformed = [
        "nope", {"name": "Bad"}, {"name": "ok", "path": "relative"}, {"path": "/no-name"},
        {"name": "target", "path": "/agents"},
    ]
    assert roots({"worktrees": malformed}) == {}
    # A named `kind: none` entry is refused by the validator, so it must not widen the vocabulary first.
    assert roots({"worktrees": [{"name": "agents", "path": "/agents", "kind": "none"}]}) == {}
    assert roots({"worktrees": [{"name": "agents", "path": "/agents"}]}) == {"agents": "/agents"}


def test_a_named_root_resolves_an_output(tmp_path: Path) -> None:
    root = named_directory(tmp_path)
    (root / "src").mkdir()
    (root / "src" / "a.py").write_text("print('x')\n", encoding="utf-8")
    state, project = state_with(tmp_path, [named_entry(root)])
    state["tasks"] = [task(outputs=[{"root": "agents", "path": "src/a.py", "required": True}])]
    assert validate_v4_state(state, project, check_files=True).errors == []


def test_v3_resolves_a_named_root_too(tmp_path: Path) -> None:
    root = named_directory(tmp_path)
    (root / "a.py").write_text("print('x')\n", encoding="utf-8")
    state, project = state_with(tmp_path, [named_entry(root)], v3=True)
    state["tasks"] = [task(outputs=[{"root": "agents", "path": "a.py", "required": True}])]
    assert validate_v3_state(state, project, check_files=True).errors == []


def test_an_unknown_named_root_is_refused(tmp_path: Path) -> None:
    root = named_directory(tmp_path)
    state, project = state_with(tmp_path, [named_entry(root)])
    state["tasks"] = [task(outputs=[{"root": "agnts", "path": "a.py", "required": True}])]
    errors = validate_v4_state(state, project, check_files=False).errors
    assert any(
        "invalid root 'agnts'; allowed: external, target, workspace, workspace_root or a recorded name (agents)"
        in e
        for e in errors
    ), errors


def test_an_unknown_named_root_on_evidence_is_refused(tmp_path: Path) -> None:
    root = named_directory(tmp_path)
    state, project = state_with(tmp_path, [named_entry(root)])
    state["tasks"] = [task(evidence=[{"root": "agnts", "path": "notes.md", "anchor": None}])]
    errors = validate_v4_state(state, project, check_files=False).errors
    assert any(
        "evidence #1: invalid root 'agnts'; allowed: external, target, workspace, workspace_root or a recorded "
        "name (agents)" in e
        for e in errors
    ), errors


def test_without_a_recorded_name_the_refusal_says_so(tmp_path: Path) -> None:
    state, project = state_with(tmp_path, [])
    state["tasks"] = [task(outputs=[{"root": "agents", "path": "a.py", "required": True}])]
    errors = validate_v4_state(state, project, check_files=False).errors
    assert any(
        "invalid root 'agents'; allowed: external, target, workspace, workspace_root and no worktree name is "
        "recorded" in e
        for e in errors
    ), errors


def test_a_root_resolution_refusal_lists_the_recorded_names(tmp_path: Path) -> None:
    """Resolution is reached by a hand edit (`_hash_declared`), so it carries its own refusal."""
    project = tmp_path / "workspace" / "2026-01-01-001"
    project.mkdir(parents=True)
    assert _resolve_local_reference(
        project, tmp_path, "agnts", "a.py", named_roots={"agents": str(tmp_path)}
    ) == (None, "unknown local reference root 'agnts'; recorded names: agents")
    assert _resolve_local_reference(project, tmp_path, "agnts", "a.py") == (
        None,
        "unknown local reference root 'agnts'; no worktree name is recorded",
    )


def test_a_named_root_path_cannot_escape(tmp_path: Path) -> None:
    root = named_directory(tmp_path)
    (tmp_path / "outside.py").write_text("x\n", encoding="utf-8")
    state, project = state_with(tmp_path, [named_entry(root)])
    state["tasks"] = [task(outputs=[{"root": "agents", "path": "../outside.py", "required": True}])]
    errors = validate_v4_state(state, project, check_files=False).errors
    assert any("local reference paths must be relative and cannot contain '..'" in e for e in errors), errors
    (root / "link").symlink_to(tmp_path)
    state["tasks"] = [task(outputs=[{"root": "agents", "path": "link/outside.py", "required": True}])]
    errors = validate_v4_state(state, project, check_files=False).errors
    assert any("reference escapes its agents root" in e and "link/outside.py" in e for e in errors), errors


def test_a_required_output_under_a_named_root_must_exist(tmp_path: Path) -> None:
    root = named_directory(tmp_path)
    state, project = state_with(tmp_path, [named_entry(root)])
    state["tasks"] = [
        task(
            status="DONE",
            outputs=[{"root": "agents", "path": "missing.py", "required": True}],
            evidence=[{"root": "workspace", "path": "evidence.md", "anchor": None}],
        )
    ]
    errors = validate_v4_state(state, project, check_files=True).errors
    assert any("required output does not exist: agents:missing.py" in e for e in errors), errors


def test_a_named_root_resolves_an_evidence_reference(tmp_path: Path) -> None:
    root = named_directory(tmp_path)
    (root / "notes.md").write_text("# notes\n", encoding="utf-8")
    state, project = state_with(tmp_path, [named_entry(root)])
    state["tasks"] = [task(status="DONE", evidence=[{"root": "agents", "path": "notes.md", "anchor": None}])]
    assert validate_v4_state(state, project, check_files=True).errors == []
    (root / "notes.md").unlink()
    errors = validate_v4_state(state, project, check_files=True).errors
    assert any("evidence file does not exist: agents:notes.md" in e for e in errors), errors


def test_a_named_root_citation_resolves_in_a_report(tmp_path: Path) -> None:
    """A report's citation is an evidence reference, so the named root reaches `workspace_reports`."""
    root = named_directory(tmp_path)
    (root / "notes.md").write_text("# Notes\n", encoding="utf-8")
    state, project = state_with(tmp_path, [named_entry(root)])
    citation, errors = _citation(project, state, {"root": "agents", "path": "notes.md", "anchor": "notes"})
    assert errors == []
    assert citation.startswith("[agents:notes.md](") and citation.endswith("notes.md#notes)"), citation


def test_a_named_root_fingerprint_keeps_its_hashes(tmp_path: Path) -> None:
    project = _project(tmp_path / "named", 5)
    root = named_directory(tmp_path)
    (root / "a.py").write_text("print('x')\n", encoding="utf-8")
    state = _load_state(project)
    state["worktrees"] = [named_entry(root)]
    owned = next(item for item in state["tasks"] if item["id"] == "T01")
    owned["outputs"] = [{"root": "agents", "path": "a.py", "required": True}]
    owned["assignment_counter"] = 2
    lines = capture_fingerprint(project, state, owned)
    assert lines[0] == "- Assignment counter: 2"
    assert re.fullmatch(r"- Fingerprint: file agents [0-9a-f]{64} a\.py", lines[1]), lines
    # The line round-trips: the parser reads the recorded name back, so the hashes are kept.
    counter, prints = _applicability_lines("\n".join(lines))
    assert counter == 2
    assert [(item["kind"], item["root"], item["path"]) for item in prints] == [("file", "agents", "a.py")]
    row = {
        "record_id": "ev-" + "0" * 32, "owner": "T01", "kind": "task", "passed": True, "counter": 2,
        "fingerprints": prints,
    }
    verdict = classify_evidence(project, state, row, Budget())
    assert verdict is not None and verdict["state"] == "applicable"


def test_a_named_root_fingerprint_returns_a_hash(tmp_path: Path) -> None:
    """`workflow ... fingerprint` and a verify's `fingerprints` resolve a recorded name like any local root."""
    project, linked = named_worktree(tmp_path, [PROSE])
    (linked / "a.py").write_text("print('x')\n", encoding="utf-8")
    (result,) = fingerprint(project, [{"root": "agents", "path": "a.py"}])
    assert (result["root"], result["path"], result["changed"]) == ("agents", "a.py", None)
    assert re.fullmatch(r"[0-9a-f]{64}", result["sha256"]), result
    # An unrecorded name is still refused, so the vocabulary stays closed.
    with pytest.raises(WorkspaceError, match="fingerprints require a local root"):
        fingerprint(project, [{"root": "agnts", "path": "a.py"}])


def test_a_named_root_check_reports_its_dirty_paths(tmp_path: Path) -> None:
    """The dirty scan asks Git once per root path, so work in the named repository is reported, not dropped."""
    project, linked = named_worktree(tmp_path, [NAMED_CODE])
    (linked / "src").mkdir()
    (linked / "src" / "app.py").write_text("print('x')\n", encoding="utf-8")  # untracked: Git reports it dirty
    state = load_state(project)
    owned = next(item for item in state["tasks"] if item["id"] == "T01")
    owned["assignment_counter"] = 1
    counter, prints = _applicability_lines("\n".join(capture_fingerprint(project, state, owned)))
    row = {
        "record_id": "ev-" + "0" * 32, "owner": "T01", "kind": "task", "passed": True, "counter": counter,
        "fingerprints": prints,
    }
    verdict = classify_evidence(project, state, row, Budget())
    assert verdict is not None
    assert (verdict["state"], verdict["dirty"]) == ("applicable", ["agents:src/app.py"]), verdict


# --- code-ness, the gate worktree and the diff round (T03) ---------------------------------------------------


def named_worktree(tmp_path: Path, outputs: "list[dict[str, Any]]") -> "tuple[Path, Path]":
    """A project with one recorded, named repository worktree and one task that declares `outputs`."""
    repository = make_repository(tmp_path)
    linked = add_worktree(repository)
    project = make_project(tmp_path, repository)
    record(project, linked, role="additional", name="agents")
    update_project_data(project, {"tasks": [task(outputs=outputs)]}, expected_revision=load_state(project)["revision"])
    return project, linked


NAMED_CODE = {"root": "agents", "path": "src/app.py", "required": True}
PROSE = {"root": "target", "path": "notes.md", "required": True}


def test_an_output_under_a_named_root_makes_a_code_task(tmp_path: Path) -> None:
    state, _ = state_with(tmp_path, [named_entry(named_directory(tmp_path))])
    named = workspace_lib.recorded_root_paths(state)
    code = task(outputs=[NAMED_CODE])
    assert workspace_lib.is_code_task(code, named_roots=named) is True
    assert workspace_lib.is_code_task(code) is False  # no names passed: the four built-in roots only
    assert workspace_lib.is_code_task(task(outputs=[{**NAMED_CODE, "path": "notes.md"}]), named_roots=named) is False
    assert workspace_lib.is_code_task(task(outputs=[{**NAMED_CODE, "root": "agnts"}]), named_roots=named) is False
    assert workspace_lib.is_code_task(task(outputs=[{"root": "target", "path": "src/app.py"}]), named_roots=named)


def test_a_required_external_output_under_a_named_root_owes_the_gates(gated: None, tmp_path: Path) -> None:
    project, _ = named_worktree(tmp_path, [NAMED_CODE])
    state = load_state(project)
    push = task(effect={"kind": "external", "description": "push"}, outputs=[NAMED_CODE])
    named = workspace_lib.recorded_root_paths(state)
    assert workspace_lib.writes_target_code(push, named_roots=named) is True
    assert workspace_lib.writes_target_code(push) is False
    optional = task(effect={"kind": "external", "description": "push"}, outputs=[{**NAMED_CODE, "required": False}])
    assert workspace_lib.writes_target_code(optional, named_roots=named) is False
    # The design gate and the diff gate both owe a round to a task that writes named-root code.
    running = {**push, "status": "RUNNING"}
    errors = goldfish.design_gate_errors(project, state, {**state, "tasks": [running]})
    assert any("goldfish gate 'design'" in error for error in errors), errors
    entry = state["worktrees"][0]
    assert goldfish.has_code_task({**state, "tasks": [running]})
    owed = goldfish.delivery_gate_errors(project, {**state, "tasks": [running]}, entry, "release", {})
    assert any("goldfish gate 'diff': no round covers" in error for error in owed), owed


@pytest.mark.parametrize("inside", [True, False])
def test_a_named_root_gate_runs_in_its_own_worktree(tmp_path: Path, inside: bool) -> None:
    """Two recorded worktrees, one named: the required output picks the named entry, not the role target one."""
    repository = make_repository(tmp_path)
    target = add_worktree(repository, "target", "npham/2026-01-01-001-target")
    named = add_worktree(repository, "named", "npham/2026-01-01-001-named")
    project = make_project(tmp_path, target)
    record(project, target, branch="npham/2026-01-01-001-target")
    record(project, named, role="additional", branch="npham/2026-01-01-001-named", name="agents")
    (named / "src").mkdir()
    (named / "src" / "app.py").write_text("print('x')\n", encoding="utf-8")
    git(named, "add", "-A")
    git(named, "commit", "-q", "-m", "work in the named repository")
    state = load_state(project)
    base = state["worktrees"][1]["base_commit"]
    # `False` puts the working directory outside every recorded worktree, which must not short-circuit the pick.
    state["working_directory"] = str(target if inside else tmp_path / "outside")
    assert task_worktree(state, task(outputs=[NAMED_CODE]), base) == named
    assert task_worktree(state, task(outputs=[PROSE]), base) == target


def test_a_diff_round_opens_without_a_code_task(tmp_path: Path) -> None:
    project, linked = named_worktree(tmp_path, [PROSE])
    assert not goldfish.has_code_task(load_state(project))
    opened = open_round(project, "diff", ("combined",), worktree=str(linked))
    assert opened["round"] == 1
    (current,) = goldfish.round_documents(project)
    assert (current.target, current.worktree) == ("diff", str(linked.resolve()))


def test_a_merge_record_needs_a_diff_round(gated: None, tmp_path: Path) -> None:
    project, linked = named_worktree(tmp_path, [PROSE])
    assert not goldfish.has_code_task(load_state(project))
    op(project, linked, "pull_request", exempt="local_only")
    head = git(linked, "rev-parse", "HEAD")
    merge = {"merge_state": "merged", "method": "squash", "evidence": "commit abc", "merged_head": head}
    refused(project, "goldfish gate 'diff': no round covers", op, linked, "merge", **merge)
    opened = open_round(project, "diff", ("combined",), worktree=str(linked), commit=head)
    close(project, opened, reports=report(("combined",)))
    op(project, linked, "merge", **merge)
    assert load_state(project)["worktrees"][0]["merge"]["state"] == "merged"


def test_a_release_needs_a_diff_round_without_a_code_task(gated: None, tmp_path: Path) -> None:
    project, _ = named_worktree(tmp_path, [PROSE])
    state = load_state(project)
    assert not goldfish.has_code_task(state)
    (worktree,) = state["worktrees"]
    owed = goldfish.delivery_gate_errors(project, state, worktree, "release", {})
    assert any("goldfish gate 'diff': no round covers" in error for error in owed), owed


def test_a_closure_needs_a_diff_round_without_a_code_task(gated: None, tmp_path: Path) -> None:
    """A `pr` project with no code task meets the closure first: it owes the round, and a closed one settles it."""
    project, linked = named_worktree(tmp_path, [PROSE])
    state = load_state(project)
    assert not goldfish.has_code_task(state)
    # A `pr` target owes the diff round at the closure alone, which the merge and release targets do not.
    pr: dict[str, Any] = {**state, "policy_version": 2, "delivery_target": "pr"}
    (worktree,) = pr["worktrees"]
    owed = goldfish.delivery_gate_errors(project, pr, worktree, "closure", {})
    assert any("goldfish gate 'diff': no round covers" in error for error in owed), owed
    opened = open_round(project, "diff", ("combined",), worktree=str(linked))
    close(project, opened, reports=report(("combined",)))
    settled: dict[str, Any] = {**load_state(project), "policy_version": 2, "delivery_target": "pr"}
    assert goldfish.delivery_gate_errors(project, settled, settled["worktrees"][0], "closure", {}) == []


def test_a_named_root_code_task_owes_no_merge_request(tmp_path: Path) -> None:
    """The MR gate keys on the delivery target, so a write under a recorded name is planned with no MR."""
    named = {**named_entry(named_directory(tmp_path)), "status": "active"}
    code = task(outputs=[NAMED_CODE])
    state = {
        "policy_version": 2, "delivery_target": "pr", "working_directory": entry()["path"],
        "worktrees": [entry(), named], "tasks": [code],
    }
    assert mr_gate_errors(tmp_path, {"tasks": []}, state) == ([], [])
    # The same file declared under `target` is refused, so the exemption is the root, not the code.
    under_target = {**state, "tasks": [{**code, "outputs": [{**NAMED_CODE, "root": "target"}]}]}
    errors, warnings = mr_gate_errors(tmp_path, {"tasks": []}, under_target)
    assert errors == [] and any("has no merge request" in item for item in warnings), warnings


def test_a_diff_round_still_needs_a_recorded_worktree(tmp_path: Path) -> None:
    project = make_project(tmp_path, make_repository(tmp_path))
    update_project_data(
        project, {"tasks": [task(outputs=[{"root": "target", "path": "src/app.py", "required": True}])]},
        expected_revision=load_state(project)["revision"],
    )
    assert goldfish.has_code_task(load_state(project))
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    refuses(project, "is not a recorded repository worktree", operation="open", target="diff", stages=["combined"],
            worktree=str(elsewhere))


def _predicate_calls() -> "list[tuple[str, int, str]]":
    """(module, line, source) of every call to a code-ness predicate in the plugin scripts."""
    found: "list[tuple[str, int, str]]" = []
    for path in sorted(SKILL_SCRIPTS.glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id in PREDICATES
            ):
                found.append((path.stem, node.lineno, ast.unparse(node)))
    return found


def test_every_predicate_call_site_passes_the_named_roots() -> None:
    """A missed call site leaves a named-root code task ungated, so the tree is counted, not a list trusted.

    15 call nodes on 14 lines: 13 external sites (two of them on one line, inside `_gate_profile_errors`),
    and the forward inside `writes_target_code`. A new site updates this count.
    """
    calls = _predicate_calls()
    missing = [f"{module}:{line}: {text}" for module, line, text in calls if "named_roots=" not in text]
    assert not missing, f"predicate calls that do not pass the named roots: {missing}"
    assert len(calls) == 15, [f"{module}:{line}: {text}" for module, line, text in calls]

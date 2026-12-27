"""Per-worktree gate approval in a multi-repository project (card https://trello.com/c/iPWqaKax).

A project whose target is one repository and which records additional worktrees of other repositories
gates a task in the worktree its required code outputs resolve to. Unbound commands cover the target
repository; an additional repository worktree needs commands bound to its name via `worktree`, with its
own base commit and discovered sources recorded under `gates.worktrees`.
"""

from __future__ import annotations

import copy
import json
import sys
from pathlib import Path
from typing import Any

import pytest
import workspace_gates as gates
import workspace_lib as lib
import workspace_workflows as workflows
from workspace_lib import ValidationReport, WorkspaceError

from tests.plugins.research.project.test_workspace_gates import (
    FULL_SET,
    GATE_FILES,
    OK,
    USER,
    approve,
    finish,
    gates_request,
    git,
    make_project,
    make_repo,
    raw_state,
    refused_text,
    run_gates,
    start,
    work,
    worktree_entry,
    write_state,
)


def bound(identity: str, kind: str, name: str, argv: "list[str] | None" = None) -> dict[str, Any]:
    return {"id": identity, "kind": kind, "argv": argv or OK, "worktree": name}


BOUND_SET = [
    bound("lint-b", "lint", "b"),
    bound("types-b", "types", "b"),
    bound("tests-b", "tests", "b", [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]),
]


def multi_repo(tmp_path: Path) -> "tuple[Path, Path, Path]":
    """A project targeting `repo` with one additional named worktree `b` of a separate repository."""
    repo = make_repo(tmp_path, GATE_FILES)
    other = make_repo(tmp_path / "other", {**GATE_FILES, "own.py": "own = 1\n"})
    project = make_project(tmp_path, repo)
    state = raw_state(project)
    state["worktrees"] = [
        worktree_entry(repo, role="target"),
        worktree_entry(other, role="additional", name="b", path=str(other), repository=str(other)),
    ]
    task = next(item for item in state["tasks"] if item["id"] == "T01")
    task["outputs"] = [{"root": "b", "path": "app.py", "required": True}]
    write_state(project, state)
    return project, repo, other


class TestMultiRepositoryGates:
    def test_an_additional_repository_task_is_refused_without_its_own_approval(self, tmp_path: Path) -> None:
        project, _, _other = multi_repo(tmp_path)
        approve(project, FULL_SET)
        start(project, "T01")
        text = refused_text(lambda: run_gates(project, "T01"))
        assert "gates-not-approved" in text and "worktree b" in text, text
        state = raw_state(project)
        found = gates.gate_findings(project, state, {**state["tasks"][0], "status": "DONE"})
        assert any("worktree b" in item for item in found), found

    def test_bound_commands_record_base_and_sources_per_worktree_and_gate_in_that_worktree(
        self, tmp_path: Path
    ) -> None:
        project, _repo, other = multi_repo(tmp_path)
        approve(project, FULL_SET)
        approve(project, BOUND_SET, "gb")
        state = raw_state(project)
        record = state["gates"]["worktrees"]["b"]
        assert record["base_commit"] == git(other, "rev-parse", "HEAD")
        assert {item["path"] for item in record["sources"]} >= {"AGENTS.md"}
        start(project, "T01")
        work(other)
        result = run_gates(project, "T01")
        assert result["passed"] is True, result["failures"]
        base = raw_state(project)["gates"]["worktrees"]["b"]["base_commit"]
        record = json.loads((project / "observability" / "T01.json").read_text(encoding="utf-8"))
        assert record["base_commit"] == base
        assert result["head_tree"] == gates.head_tree(other, base)
        finish(project, "T01", record=result["evidence"][0])
        assert raw_state(project)["tasks"][0]["status"] == "DONE"

    def test_bound_approval_with_missing_kinds_is_refused_at_run(self, tmp_path: Path) -> None:
        project, _, _ = multi_repo(tmp_path)
        approve(project, FULL_SET)
        approve(project, [bound("lint-b", "lint", "b")], "gb")
        start(project, "T01")
        text = refused_text(lambda: run_gates(project, "T01"))
        assert "worktree b has no approved command or waiver for kind(s) types, tests" in text, text

    def test_approval_naming_an_unknown_worktree_is_refused(self, tmp_path: Path) -> None:
        project, _, _ = multi_repo(tmp_path)
        with pytest.raises(WorkspaceError, match=r"gates-unknown-worktree: no recorded worktree is named 'nope'"):
            approve(project, [bound("lint-n", "lint", "nope")], "gn")

    def test_removal_replacement_keeps_the_bound_worktree_record(self, tmp_path: Path) -> None:
        project, _, _ = multi_repo(tmp_path)
        approve(project, FULL_SET)
        approve(project, BOUND_SET, "gb")
        result = workflows.workflow(
            project,
            "gates",
            gates_request(
                project,
                "gr",
                "approve",
                remove=["lint-b"],
                commands=[bound("lint-b2", "lint", "b")],
                confirmation=USER,
            ),
        )
        assert result["removed"] == ["lint-b"]
        assert "b" in raw_state(project)["gates"]["worktrees"]

    def test_standing_consent_checks_bound_commands_against_their_worktrees_discovery(self, tmp_path: Path) -> None:
        project, _repo, _other = multi_repo(tmp_path)
        state = raw_state(project)
        state["options"] = {"mode": "lightweight"}
        state["opt_in"] = {
            "id": "optin-1",
            "text": "Run the next coding card.",
            "sha256": "0" * 64,
            "recorded_at": "2026-01-01T00:00:00+00:00",
            "revision": 0,
        }
        request = {
            "id": "gs",
            "expected_revision": state["revision"],
            "operation": "approve",
            "commands": [bound("lint-b", "lint", "b", ["not-a-command", "--flag"])],
            "confirmation": {"source": "standing:optin-1", "response": "standing consent"},
        }
        # An unknown worktree name is left to `_approve`'s own refusal; a known one is judged by its discovery.
        unknown = copy.deepcopy(request)
        unknown["commands"] = [bound("lint-x", "lint", "x", ["not-a-command"])]
        assert gates._standing_commands(project, state, unknown) is unknown
        with pytest.raises(WorkspaceError, match="a standing confirmation can only approve"):
            gates._standing_commands(project, state, request)

    def test_unnamed_additional_worktree_cannot_be_gated(self, tmp_path: Path) -> None:
        other = make_repo(tmp_path / "other", GATE_FILES)
        state = {"worktrees": [worktree_entry(other, role="additional", path=str(other), repository=str(other))]}
        gates_obj = {"enabled": True, "commands": FULL_SET, "base_commit": "a" * 40, "waiver": None, "sources": []}
        commands, base, sources, hashed, problem = gates._worktree_gate_context(state, gates_obj, other)
        assert commands == [] and base is None and sources == [] and hashed == other
        assert problem is not None and "with no name" in problem, problem

    def test_an_unrecorded_repo_path_uses_the_unbound_approval(self, tmp_path: Path) -> None:
        other = make_repo(tmp_path / "other", GATE_FILES)
        state = {"worktrees": []}
        gates_obj = {"enabled": True, "commands": FULL_SET, "base_commit": "a" * 40, "waiver": None, "sources": []}
        commands, base, _sources, hashed, problem = gates._worktree_gate_context(state, gates_obj, other)
        assert commands == FULL_SET and base == "a" * 40 and problem is None and hashed == other

    def test_a_full_run_with_an_ungated_additional_worktree_is_not_a_full_run(self, tmp_path: Path) -> None:
        project, _, _ = multi_repo(tmp_path)
        approve(project, FULL_SET)
        state = raw_state(project)
        task = {**state["tasks"][0], "status": "DONE"}
        assert gates._has_full_run(project, state, state["gates"], task) is False

    def test_a_full_run_with_changed_bound_sources_is_not_a_full_run(self, tmp_path: Path) -> None:
        project, _, other = multi_repo(tmp_path)
        approve(project, FULL_SET)
        approve(project, BOUND_SET, "gb")
        (other / "AGENTS.md").write_text("# Agents\n\nchanged\n", encoding="utf-8")
        state = raw_state(project)
        task = {**state["tasks"][0], "status": "DONE"}
        assert gates._has_full_run(project, state, state["gates"], task) is False

    def test_recorded_worktree_lookup_rejects_missing_and_unnamed(self, tmp_path: Path) -> None:
        other = make_repo(tmp_path / "other", GATE_FILES)
        state = {"worktrees": [worktree_entry(other, role="additional", path=str(other), repository=str(other))]}
        assert gates._recorded_worktree(state, "b") is None
        assert gates._recorded_worktree(state, None) is None
        state["worktrees"][0]["name"] = "b"
        assert gates._recorded_worktree(state, "b") is not None


class TestGateWorktreeFieldValidation:
    def _errors(self, gates_obj: dict[str, Any]) -> "list[str]":
        report = ValidationReport()
        lib._validate_gates(gates_obj, report)
        return report.errors

    def base(self) -> dict[str, Any]:
        return {
            "enabled": True,
            "commands": [{"id": "lint-b", "kind": "lint", "argv": OK, "worktree": "b"}],
            "approval": None,
            "waiver": None,
            "base_commit": "a" * 40,
            "sources": [],
        }

    def test_a_worktree_field_on_a_command_is_accepted(self) -> None:
        assert self._errors(self.base()) == []

    @pytest.mark.parametrize("worktree", ["", 7, None])
    def test_a_worktree_field_must_be_a_non_empty_name(self, worktree: object) -> None:
        value = self.base()
        value["commands"][0]["worktree"] = worktree
        assert any("worktree must be a non-empty name" in item for item in self._errors(value))

    def test_worktrees_records_are_accepted(self) -> None:
        value = self.base()
        value["worktrees"] = {"b": {"base_commit": "b" * 40, "sources": [{"path": "AGENTS.md", "sha256": "c" * 64}]}}
        assert self._errors(value) == []

    def test_worktrees_must_be_an_object(self) -> None:
        value = self.base()
        value["worktrees"] = []
        assert "project: gates.worktrees must be an object" in self._errors(value)

    def test_a_worktrees_entry_is_validated(self) -> None:
        value = self.base()
        value["worktrees"] = {
            "": "not-an-object",
            "b": "not-an-object",
            "c": {"base_commit": "nope", "sources": "nope"},
        }
        errors = self._errors(value)
        assert any("name must be a non-empty string" in item for item in errors), errors
        assert any("must be an object" in item for item in errors), errors
        assert any("base_commit must be 40 lowercase hex digits" in item for item in errors), errors
        assert any("sources must be a list" in item for item in errors), errors

    def test_worktree_sources_entries_are_validated(self) -> None:
        value = self.base()
        value["worktrees"] = {"b": {"base_commit": "b" * 40, "sources": ["x", {"path": "AGENTS.md", "sha256": "nope"}]}}
        errors = self._errors(value)
        assert any("sources[0] must be an object" in item for item in errors), errors
        assert any("sha256 must be 64 lowercase hex digits" in item for item in errors), errors

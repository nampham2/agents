"""Gate scope: `changed` by default, selection, `accepts_paths`, and the full-run rules.

The repositories are real scratch Git repositories and the commands are real, as in `test_workspace_gates.py`,
whose fixtures this file reuses.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import workspace_gates as gates
import workspace_journal as journal
import workspace_lib as lib
import workspace_observe as observe
from workspace_lib import WorkspaceError
from workspace_operations import task_operation
from workspace_session import _load_state, update_project_data
from workspace_workflows import workflow

from tests.conftest import REPO_ROOT
from tests.plugins.research.project.test_workspace_gates import (
    OK,
    PYTEST,
    approve,
    commit_all,
    fake_pytest,
    finish,
    git,
    make_project,
    make_repo,
    raw_state,
    refused_text,
    revision_of,
    run_gates,
    start,
    write_state,
)

ALPHA = "def a():\n    return 1\n"
BETA = "def b():\n    return 2\n"
FILES = {
    ".gitignore": "__pycache__/\n.coverage\n",
    "AGENTS.md": "# Agents\n\n```bash\nuv run pytest -q\n```\n",
    "alpha.py": ALPHA,
    "beta.py": BETA,
    "tests/test_alpha.py": "from alpha import a\n\n\ndef test_a():\n    assert a() == 1\n",
    "tests/test_beta.py": "from beta import b\n\n\ndef test_b():\n    assert b() == 2\n",
    "NOTES.md": "notes\n",
}
LINT = {"id": "lint", "kind": "lint", "argv": OK}
TYPES = {"id": "types", "kind": "types", "argv": OK}
MARKED = {"id": "tests", "kind": "tests", "argv": PYTEST, "accepts_paths": True}
UNMARKED = {"id": "tests", "kind": "tests", "argv": PYTEST}
STAMPS = "2020-01-01T00:00:00+00:00"

COVERAGE_OFF = gates.WEAKENING_FLAGS[0]  # the tool's own option, read from the constant that names it


def code_outputs(path: str) -> "list[dict[str, Any]]":
    return [{"root": "target", "path": path, "required": True}]


def scoped(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    commands: "list[dict[str, Any]] | None" = None,
    *,
    stamped: bool = True,
    begin: bool = True,
) -> "tuple[Path, Path]":
    """A project with two code tasks (T01 on alpha.py, T02 on beta.py), approved commands, and T01 running."""
    repo = make_repo(tmp_path, FILES)
    project = make_project(tmp_path, repo)
    update_project_data(
        project,
        {
            "tasks": [
                {"id": "T01", "outputs": code_outputs("alpha.py")},
                {"id": "T02", "outputs": code_outputs("beta.py")},
            ]
        },
        expected_revision=revision_of(project),
    )
    chosen = commands if commands is not None else [LINT, MARKED]
    approve(project, chosen if any(item["kind"] == "types" for item in chosen) else [*chosen, TYPES])
    if stamped:
        monkeypatch.setattr(lib, "GATES_ENFORCED_FROM", STAMPS)
    if begin:
        start(project)
    return project, repo


def edit(repo: Path, name: str = "alpha.py", extra: str = "\n\ndef more():\n    return 3\n") -> None:
    (repo / name).write_text((repo / name).read_text(encoding="utf-8") + extra, encoding="utf-8")


def covered_edit(repo: Path, name: str = "alpha", function: str = "more") -> None:
    """A change to `<name>.py` with a test that covers it, so a full run passes the diff coverage floor too."""
    edit(repo, f"{name}.py", f"\n\ndef {function}():\n    return 3\n")
    test = repo / f"tests/test_{name}.py"
    text = test.read_text(encoding="utf-8").replace(f"import {name[0]}", f"import {name[0]}, {function}")
    test.write_text(text + f"\n\ndef test_{function}():\n    assert {function}() == 3\n", encoding="utf-8")


def evidence_text(project: Path) -> str:
    return (project / "evidence.md").read_text(encoding="utf-8")


def record_of(project: Path, task: str = "T01") -> "dict[str, Any]":
    return json.loads((project / "observability" / f"{task}.json").read_text(encoding="utf-8"))


# --- the default is `changed` ---------------------------------------------------------------------------------


class TestDefaultScope:
    def test_a_marked_tests_command_runs_only_the_selected_tests_without_coverage(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        project, repo = scoped(tmp_path, monkeypatch)
        edit(repo)
        result = run_gates(project)
        assert result["passed"] is True, result["failures"]
        assert result["scope"] == "changed" and result["selected"] == ["tests/test_alpha.py"]
        assert result["tests"]["cases"] == 1
        record = record_of(project)
        assert record["scope"] == "changed" and record["selected"] == ["tests/test_alpha.py"]
        assert observe.validate_record(record) == []
        text = evidence_text(project)
        assert COVERAGE_OFF in text and "tests/test_alpha.py" in text and "--cov=." not in text
        assert "--cov-branch" not in text
        assert record["diff_coverage"]["note"] == gates.CHANGED_NOT_MEASURED

    def test_coverage_is_judged_only_at_full(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        project, repo = scoped(tmp_path, monkeypatch)
        edit(repo)  # a new function nothing covers
        assert run_gates(project)["passed"] is True
        full = workflow(project, "gate-run", {"task": "T01", "scope": "full"})
        assert full["scope"] == "full" and full["passed"] is False
        assert any("diff coverage" in item for item in full["failures"]), full["failures"]
        assert full["tests"]["cases"] == 2 and "selected" not in full
        assert "selected" not in record_of(project) and record_of(project)["scope"] == "full"
        assert "--cov-branch" in evidence_text(project)

    def test_the_request_scope_beats_the_commands_and_the_commands_beats_the_default(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        project, repo = scoped(tmp_path, monkeypatch, [LINT, {**MARKED, "scope": "full"}])
        covered_edit(repo)
        assert run_gates(project)["scope"] == "full"
        assert workflow(project, "gate-run", {"task": "T01", "scope": "changed"})["scope"] == "changed"

    def test_an_unmarked_tests_command_runs_full_at_changed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        project, repo = scoped(tmp_path, monkeypatch, [LINT, UNMARKED])
        covered_edit(repo)
        result = workflow(project, "gate-run", {"task": "T01", "scope": "changed"})
        assert result["passed"] is True, result["failures"]
        assert result["scope"] == "full" and "selected" not in result and result["tests"]["cases"] == 3
        assert "--cov=." in evidence_text(project) and COVERAGE_OFF not in evidence_text(project)

    def test_an_empty_selection_runs_full(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        project, repo = scoped(tmp_path, monkeypatch)
        edit(repo, "NOTES.md", "more notes\n")
        result = run_gates(project)
        assert result["scope"] == "full" and result["tests"]["cases"] == 2
        assert "selected" not in result and "--cov=." in evidence_text(project)

    def test_a_config_change_runs_full(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        project, repo = scoped(tmp_path, monkeypatch)
        edit(repo)
        (repo / "pyproject.toml").write_text("[tool.x]\na = 1\n", encoding="utf-8")
        result = run_gates(project)
        assert result["scope"] == "full" and result["tests"]["cases"] == 2

    def test_an_approval_without_the_new_keys_runs_full_and_keeps_its_hash(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        project, repo = scoped(tmp_path, monkeypatch, [LINT, UNMARKED])
        stored = raw_state(project)["gates"]["commands"]
        assert stored == [LINT, UNMARKED, TYPES]
        assert (
            gates.commands_sha256(stored)
            == gates.hashlib.sha256(json.dumps([LINT, UNMARKED, TYPES], sort_keys=True).encode("utf-8")).hexdigest()
        )
        covered_edit(repo)
        result = run_gates(project)
        assert result["scope"] == "full" and result["passed"] is True, result["failures"]
        assert "scope" in record_of(project)

    def test_a_record_without_scope_reads_full(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        project, repo = scoped(tmp_path, monkeypatch, [LINT, UNMARKED])
        covered_edit(repo)
        run_gates(project)
        record = record_of(project)
        del record["scope"]
        assert observe.validate_record(record) == []
        assert gates.record_scope(record) == "full"

    def test_a_scope_that_is_not_changed_or_full_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        project, _ = scoped(tmp_path, monkeypatch)
        for bad in ("everything", None, 1, ""):
            with pytest.raises(WorkspaceError, match="scope must be changed or full"):
                workflow(project, "gate-run", {"task": "T01", "scope": bad})

    def test_the_request_schema_takes_scope(self) -> None:
        allowed, required = journal.READ_INPUTS["gate-run"]
        assert allowed == {"task", "scope"} and required == {"task"}


# --- two tasks in sequence ------------------------------------------------------------------------------------


class TestSelectionBase:
    def test_two_tasks_in_sequence_select_only_their_own_changes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        project, repo = scoped(tmp_path, monkeypatch)
        assert "started_at" in raw_state(project)["tasks"][0]
        covered_edit(repo, "alpha", "more")
        first = run_gates(project, "T01")
        assert first["selected"] == ["tests/test_alpha.py"], first["failures"]
        finish(project, "T01", record=first["evidence"][0])
        commit_all(repo, "task one")
        start(project, "T02")
        assert "started_at" in raw_state(project)["tasks"][1]
        covered_edit(repo, "beta", "extra")
        second = run_gates(project, "T02")
        assert second["selected"] == ["tests/test_beta.py"] and second["passed"] is True, second["failures"]
        assert second["tests"]["cases"] == 2

    def test_without_a_start_stamp_the_base_is_the_approved_commit(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        project, repo = scoped(tmp_path, monkeypatch, stamped=False)
        assert "started_at" not in raw_state(project)["tasks"][0]
        covered_edit(repo, "alpha", "more")
        first = run_gates(project, "T01")
        finish(project, "T01", record=first["evidence"][0])
        commit_all(repo, "task one")
        start(project, "T02")
        covered_edit(repo, "beta", "extra")
        second = run_gates(project, "T02")
        assert second["selected"] == ["tests/test_alpha.py", "tests/test_beta.py"], second["failures"]

    def test_a_start_before_the_first_commit_falls_back_to_the_approved_commit(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        project, repo = scoped(tmp_path, monkeypatch)
        state = raw_state(project)
        state["tasks"][0]["started_at"] = "2000-01-01T00:00:00+00:00"
        write_state(project, state)
        covered_edit(repo, "alpha", "more")
        assert run_gates(project)["selected"] == ["tests/test_alpha.py"]

    def test_a_start_stamp_that_is_not_a_time_or_not_text_finds_no_commit(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path, FILES)
        assert gates._start_commit(repo, "not a time") == ""
        assert gates._start_commit(repo, None) == ""
        assert gates._start_commit(repo, "2000-01-01T00:00:00Z") == ""
        assert gates._start_commit(repo, "2030-01-01T00:00:00Z") == git(repo, "rev-parse", "HEAD")


# --- `accepts_paths` on a lint command ------------------------------------------------------------------------

RECORDER = "import sys, pathlib; pathlib.Path(sys.argv[1]).write_text(chr(10).join(sys.argv[2:]))"


class TestMarkedLint:
    def lint(self, out: Path, **extra: Any) -> "dict[str, Any]":
        return {"id": "lint", "kind": "lint", "argv": [sys.executable, "-c", RECORDER, str(out)], **extra}

    def test_a_marked_lint_command_gets_the_changed_python_files(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        out = tmp_path / "argv.txt"
        project, repo = scoped(tmp_path, monkeypatch, [self.lint(out, accepts_paths=True), MARKED])
        # A changed document beside the Python file makes the tests command select nothing, so it runs in full
        # (a non-Python path has no test of its own); the edit is covered, and the marked lint command still gets
        # only the Python files.
        covered_edit(repo)
        edit(repo, "NOTES.md", "more\n")
        result = run_gates(project)
        assert result["passed"] is True, result["failures"]
        assert "selected" not in result and out.read_text(encoding="utf-8") == "alpha.py\ntests/test_alpha.py"

    def test_an_unmarked_lint_command_gets_no_paths(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        out = tmp_path / "argv.txt"
        project, repo = scoped(tmp_path, monkeypatch, [self.lint(out), MARKED])
        edit(repo)
        assert run_gates(project)["passed"] is True
        assert out.read_text(encoding="utf-8") == ""

    def test_no_changed_python_file_means_the_whole_command(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        out = tmp_path / "argv.txt"
        project, repo = scoped(tmp_path, monkeypatch, [self.lint(out, accepts_paths=True), MARKED])
        edit(repo, "NOTES.md", "more\n")
        result = run_gates(project)
        assert result["passed"] is True and out.read_text(encoding="utf-8") == ""
        assert result["scope"] == "full"

    def test_a_deleted_python_file_is_not_passed(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        out = tmp_path / "argv.txt"
        project, repo = scoped(tmp_path, monkeypatch, [self.lint(out, accepts_paths=True), MARKED])
        (repo / "beta.py").unlink()
        edit(repo)
        assert run_gates(project)["passed"] is True
        assert out.read_text(encoding="utf-8") == "alpha.py"

    def test_a_full_request_gives_the_marked_lint_command_no_paths(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        out = tmp_path / "argv.txt"
        project, repo = scoped(tmp_path, monkeypatch, [self.lint(out, accepts_paths=True), MARKED])
        covered_edit(repo)
        assert workflow(project, "gate-run", {"task": "T01", "scope": "full"})["passed"] is True
        assert out.read_text(encoding="utf-8") == ""


# --- `_command_argv` ------------------------------------------------------------------------------------------


class TestCommandArgv:
    where = Path("/scratch/tests")

    def pytest_command(self, argv: "list[str]", **extra: Any) -> "dict[str, Any]":
        return {"id": "tests", "kind": "tests", "argv": argv, "accepts_paths": True, **extra}

    def test_full_is_the_run_argv_of_today(self) -> None:
        command = self.pytest_command(["pytest", "-q"])
        assert gates._command_argv(command, "full", ["tests/a.py"], ["a.py"], self.where) == gates.tests_argv(
            ["pytest", "-q"], self.where
        )

    def test_changed_tests_get_no_cov_and_junit_before_the_paths(self) -> None:
        argv = gates._command_argv(
            self.pytest_command(["uv", "run", "pytest", "-q"]), "changed", ["tests/a.py"], [], self.where
        )
        assert argv == [
            "uv", "run", "pytest", "-q", COVERAGE_OFF, f"--junitxml={self.where}/junit.xml", "tests/a.py"
        ]  # fmt: skip

    def test_the_options_go_before_a_separator_that_follows_pytest_and_the_paths_after_it(self) -> None:
        argv = gates._command_argv(
            self.pytest_command(["pytest", "--", "-k"]), "changed", ["tests/a.py"], [], self.where
        )
        assert argv == ["pytest", COVERAGE_OFF, f"--junitxml={self.where}/junit.xml", "--", "-k", "tests/a.py"]

    def test_a_separator_before_the_pytest_token_is_not_the_separator(self) -> None:
        argv = gates._command_argv(
            self.pytest_command(["uv", "run", "--", "pytest"]), "changed", ["tests/a.py"], [], self.where
        )
        assert argv == ["uv", "run", "--", "pytest", COVERAGE_OFF, f"--junitxml={self.where}/junit.xml", "tests/a.py"]

    def test_python_dash_m_pytest_is_found(self) -> None:
        argv = gates._command_argv(
            self.pytest_command(["python", "-m", "pytest"]), "changed", ["tests/a.py"], [], self.where
        )
        assert argv[:3] == ["python", "-m", "pytest"] and argv[3] == COVERAGE_OFF

    def test_a_path_that_starts_with_a_dash_is_passed_as_a_relative_path(self) -> None:
        argv = gates._command_argv(self.pytest_command(["pytest"]), "changed", ["-odd/test_a.py"], [], self.where)
        assert argv[-1] == "./-odd/test_a.py"
        lint = {"id": "lint", "kind": "lint", "argv": ["ruff"], "accepts_paths": True}
        assert gates._command_argv(lint, "changed", [], ["-x.py"], self.where) == ["ruff", "./-x.py"]

    def test_changed_lint_gets_the_changed_python_files(self) -> None:
        lint = {"id": "lint", "kind": "lint", "argv": ["ruff", "check"], "accepts_paths": True}
        assert gates._command_argv(lint, "changed", ["t.py"], ["a.py", "b.py"], self.where) == [
            "ruff", "check", "a.py", "b.py"
        ]  # fmt: skip
        assert gates._command_argv({**lint, "kind": "format"}, "changed", [], ["a.py"], self.where)[-1] == "a.py"
        assert gates._command_argv({**lint, "kind": "types"}, "changed", [], ["a.py"], self.where)[-1] == "a.py"

    def test_unmarked_and_empty_inputs_leave_the_argv_alone(self) -> None:
        lint = {"id": "lint", "kind": "lint", "argv": ["ruff", "check"]}
        assert gates._command_argv(lint, "changed", [], ["a.py"], self.where) == ["ruff", "check"]
        assert gates._command_argv({**lint, "accepts_paths": True}, "changed", [], [], self.where) == ["ruff", "check"]
        assert gates._command_argv({**lint, "accepts_paths": True}, "full", [], ["a.py"], self.where) == [
            "ruff", "check"
        ]  # fmt: skip
        tests = self.pytest_command(["pytest", "-q"])
        assert gates._command_argv(tests, "changed", [], [], self.where) == gates.tests_argv(
            ["pytest", "-q"], self.where
        )
        unmarked = {**tests, "accepts_paths": False}
        assert gates._command_argv(unmarked, "changed", ["t.py"], [], self.where) == gates.tests_argv(
            ["pytest", "-q"], self.where
        )

    def test_the_ran_scope_follows_the_same_rules(self) -> None:
        tests = self.pytest_command(["pytest"])
        assert gates._command_scope(tests, "changed", ["t.py"], []) == "changed"
        assert gates._command_scope(tests, "changed", [], []) == "full"
        assert gates._command_scope(tests, "full", ["t.py"], []) == "full"
        assert gates._command_scope({**tests, "accepts_paths": False}, "changed", ["t.py"], []) == "full"
        lint = {"id": "lint", "kind": "lint", "argv": ["ruff"], "accepts_paths": True}
        assert gates._command_scope(lint, "changed", [], ["a.py"]) == "changed"
        assert gates._command_scope(lint, "changed", ["t.py"], []) == "full"

    def directory_lint(self) -> "dict[str, Any]":
        return {
            "id": "lint",
            "kind": "lint",
            "argv": ["uv", "run", "--directory", "investment", "ruff", "check"],
            "accepts_paths": True,
        }

    def test_a_directory_command_resolves_a_changed_path_against_it(self) -> None:
        lint = self.directory_lint()
        assert gates._command_argv(
            lint, "changed", [], ["investment/src/investment/monte_carlo.py"], self.where
        ) == [*lint["argv"], "src/investment/monte_carlo.py"]

    def test_a_changed_path_outside_the_directory_is_not_appended(self) -> None:
        lint = self.directory_lint()
        assert gates._command_argv(
            lint, "changed", [], ["investment/src/investment/monte_carlo.py", "alpha.py"], self.where
        ) == [*lint["argv"], "src/investment/monte_carlo.py"]

    def test_no_path_under_the_directory_runs_full(self) -> None:
        lint = self.directory_lint()
        assert gates._command_argv(lint, "changed", [], ["alpha.py"], self.where) == lint["argv"]
        assert gates._command_scope(lint, "changed", [], ["alpha.py"]) == "full"

    def test_the_equals_form_of_the_directory_option_resolves_too(self) -> None:
        lint = {**self.directory_lint(), "argv": ["uv", "run", "--directory=investment", "ruff", "check"]}
        assert gates._command_argv(
            lint, "changed", [], ["investment/src/investment/monte_carlo.py"], self.where
        ) == [*lint["argv"], "src/investment/monte_carlo.py"]

    @pytest.mark.parametrize(
        "argv",
        [
            ["uv", "run", "-C", "investment", "ruff", "check"],
            ["uv", "run", "-C=investment", "ruff", "check"],
            ["uv", "run", "--directory", "./investment", "ruff", "check"],
        ],
    )
    def test_every_form_of_the_directory_option_resolves_the_same_way(self, argv: "list[str]") -> None:
        lint = {**self.directory_lint(), "argv": argv}
        assert gates._command_argv(
            lint, "changed", [], ["investment/src/investment/monte_carlo.py"], self.where
        ) == [*argv, "src/investment/monte_carlo.py"]

    def test_a_pytest_argument_named_directory_after_the_separator_is_not_the_command_directory(self) -> None:
        command = self.pytest_command(["pytest", "--", "--directory", "elsewhere"])
        assert gates._command_argv(command, "changed", ["tests/a.py"], [], self.where) == [
            "pytest", COVERAGE_OFF, f"--junitxml={self.where}/junit.xml", "--", "--directory", "elsewhere",
            "tests/a.py",
        ]  # fmt: skip

    def test_a_tests_command_in_a_directory_inserts_before_the_separator_and_appends_after_it(self) -> None:
        command = self.pytest_command(["pytest", "--directory", "investment", "--", "-k"])
        assert gates._command_argv(
            command, "changed", ["investment/tests/test_a.py", "investment/-odd/test_b.py"], [], self.where
        ) == [
            "pytest", "--directory", "investment", COVERAGE_OFF, f"--junitxml={self.where}/junit.xml",
            "--", "-k", "tests/test_a.py", "./-odd/test_b.py",
        ]  # fmt: skip

    def test_a_directory_named_after_the_separator_is_not_the_command_directory(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path, {"member/a.py": "x = 1\n"})
        assert gates._command_directory(repo, ["pytest", "--", "--directory", "elsewhere"]) == repo
        assert gates._command_directory(repo, ["uv", "run", "--directory", "member", "pytest"]) == repo / "member"

    @pytest.mark.parametrize("directory", ["/tmp/elsewhere", "../up", ".", "..", ""])
    def test_a_present_but_unresolved_directory_option_appends_nothing(self, directory: str) -> None:
        lint = {**self.directory_lint(), "argv": ["uv", "run", "--directory", directory, "ruff", "check"]}
        selected = ["investment/a.py", "alpha.py"]
        assert gates._directory_paths(lint, selected) == []
        scope = gates._command_scope(lint, "changed", [], ["investment/a.py"])
        assert scope == "full"
        assert gates._command_argv(lint, "changed", [], ["investment/a.py"], self.where) == lint["argv"]
        plan = gates._ScopePlan({"lint": scope}, {"lint": selected}, ["investment/a.py"])
        assert gates._record_scope([lint], plan) == ("full", [])

    def test_no_directory_option_still_passes_the_paths_unchanged(self) -> None:
        assert gates._directory_paths({"argv": ["ruff", "check"]}, ["a.py"]) == ["a.py"]


# --- `_record_scope` -------------------------------------------------------------------------------------------


class TestRecordScope:
    def directory_command(self, ident: str = "tests", directory: str = "investment") -> "dict[str, Any]":
        return {
            "id": ident,
            "kind": "tests",
            "argv": ["pytest", "--directory", directory],
            "accepts_paths": True,
        }

    def plan(self, scopes: "dict[str, str]", selected: "dict[str, list[str]]") -> gates._ScopePlan:
        return gates._ScopePlan(scopes, selected, [])

    def test_a_directory_command_records_only_the_paths_the_argv_carried(self) -> None:
        command = self.directory_command()
        selected = ["investment/tests/test_a.py", "tests/test_b.py"]
        assert gates._record_scope([command], self.plan({"tests": "changed"}, {"tests": selected})) == (
            "changed",
            ["investment/tests/test_a.py"],
        )

    def test_a_command_without_a_directory_option_records_the_selection_unchanged(self) -> None:
        command = {"id": "tests", "kind": "tests", "argv": ["pytest"], "accepts_paths": True}
        selected = ["tests/test_a.py", "tests/test_b.py"]
        assert gates._record_scope([command], self.plan({"tests": "changed"}, {"tests": selected})) == (
            "changed",
            selected,
        )

    def test_the_same_basename_under_two_directories_stays_distinct(self) -> None:
        first = self.directory_command("first", "investment")
        second = self.directory_command("second", "member")
        selected = {
            "first": ["investment/tests/test_a.py", "tests/test_a.py"],
            "second": ["member/tests/test_a.py", "tests/test_a.py"],
        }
        plan = self.plan({"first": "changed", "second": "changed"}, selected)
        assert gates._record_scope([first, second], plan) == (
            "changed",
            ["investment/tests/test_a.py", "member/tests/test_a.py"],
        )


# --- this repository's own configuration -----------------------------------------------------------------------

REPOSITORY_SOURCE = "plugins/research/skills/project/scripts"
REPOSITORY_PYTEST = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", f"--cov={REPOSITORY_SOURCE}"]


class TestThisRepositoryConfig:
    # Takes about 26 s alone, so it needs more than the 30 s per-test limit allows under parallel load.
    @pytest.mark.timeout(120)
    def test_a_changed_run_passes_under_the_repositorys_addopts_and_floor(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        pyproject = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
        assert f"--cov={REPOSITORY_SOURCE}" in pyproject and "fail_under = 100" in pyproject
        # The copied addopts carry `-n auto`: the nested runs below take one process, not a worker pool each.
        monkeypatch.setenv("PYTEST_ADDOPTS", "-n 0")
        files = {
            ".gitignore": "__pycache__/\n.coverage\n",
            "AGENTS.md": "# Agents\n\n```bash\nuv run pytest -q\n```\n",
            "pyproject.toml": pyproject,
            f"{REPOSITORY_SOURCE}/engine.py": "def used():\n    return 1\n",
            "tests/plugins/research/test_engine.py": (
                f"import sys\nsys.path.insert(0, {REPOSITORY_SOURCE!r})\nfrom engine import used\n\n\n"
                "def test_used():\n    assert used() == 1\n"
            ),
            # Two tests that do not import the module, so it is not a hub of this small tree.
            "tests/plugins/research/test_other_a.py": "def test_a():\n    assert True\n",
            "tests/plugins/research/test_other_b.py": "def test_b():\n    assert True\n",
        }
        repo = make_repo(tmp_path, files)
        (repo / f"{REPOSITORY_SOURCE}/engine.py").write_text(
            "def used():\n    return 1\n\n\ndef unused():\n    return 2\n", encoding="utf-8"
        )
        # Control: the repository's own pytest settings fail this change, so the pass below is the scope's doing.
        plain = subprocess.run(
            [*REPOSITORY_PYTEST, "tests/plugins/research/test_engine.py"], cwd=repo, capture_output=True, text=True
        )
        assert plain.returncode != 0 and "Required test coverage of 100" in plain.stdout, plain.stdout
        project = make_project(tmp_path, repo)
        update_project_data(
            project,
            {"tasks": [{"id": "T01", "outputs": code_outputs(f"{REPOSITORY_SOURCE}/engine.py")}]},
            expected_revision=revision_of(project),
        )
        command = {
            "id": "tests",
            "kind": "tests",
            "argv": REPOSITORY_PYTEST,
            "accepts_paths": True,
            "tests_dir": "tests/plugins/research/",
        }
        approve(project, [LINT, TYPES, command])
        start(project)
        (repo / f"{REPOSITORY_SOURCE}/engine.py").write_text(
            "def used():\n    return 1\n\n\ndef unused():\n    return 2\n\n\ndef third():\n    return 3\n",
            encoding="utf-8",
        )
        result = run_gates(project)
        assert result["passed"] is True, result["failures"]
        assert result["scope"] == "changed" and result["selected"] == ["tests/plugins/research/test_engine.py"]
        assert result["tests"]["cases"] == 1


# --- diff coverage over every tests command --------------------------------------------------------------------


def test_diff_coverage_reads_every_tests_command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A changed line the first tests command misses and the second covers is covered, not missing."""
    first = {"id": "first", "kind": "tests", "argv": [*PYTEST, "tests/test_alpha.py"]}
    second = {"id": "second", "kind": "tests", "argv": [*PYTEST, "tests/test_beta.py"]}
    project, repo = scoped(tmp_path, monkeypatch, [LINT, first, second])
    edit(repo, "alpha.py", "\n\ndef one():\n    return 1\n\n\ndef two():\n    return 2\n")
    test_alpha = repo / "tests/test_alpha.py"
    test_alpha.write_text(
        test_alpha.read_text(encoding="utf-8")
        + "\n\ndef test_one():\n    from alpha import one\n\n    assert one() == 1\n",
        encoding="utf-8",
    )
    test_beta = repo / "tests/test_beta.py"
    test_beta.write_text(
        test_beta.read_text(encoding="utf-8")
        + "\n\ndef test_two():\n    from alpha import two\n\n    assert two() == 2\n",
        encoding="utf-8",
    )
    result = run_gates(project)
    assert result["passed"] is True, result["failures"]
    assert result["diff_coverage"]["covered"] == result["diff_coverage"]["total"] > 0


# --- the changed-not-measured note -----------------------------------------------------------------------------


def a_tests_command(ident: str, argv: "list[str]", **extra: Any) -> "dict[str, Any]":
    return {"id": ident, "kind": "tests", "argv": argv, **extra}


class TestChangedNotMeasuredNote:
    def test_a_later_full_report_removes_the_note(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        first = a_tests_command("tests-changed", PYTEST, accepts_paths=True)
        second = a_tests_command("tests-full", PYTEST)
        project, repo = scoped(tmp_path, monkeypatch, [LINT, first, second])
        covered_edit(repo)
        result = run_gates(project)
        assert result["passed"] is True, result["failures"]
        assert result["diff_coverage"].get("note") is None

    def test_a_failed_full_command_leaves_the_note(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        first = a_tests_command("tests-changed", PYTEST, accepts_paths=True)
        second = a_tests_command("tests-full", fake_pytest(tmp_path, "raise SystemExit(3)"))
        project, repo = scoped(tmp_path, monkeypatch, [LINT, first, second])
        covered_edit(repo)
        result = run_gates(project)
        assert result["passed"] is False
        assert result["diff_coverage"]["note"] == gates.CHANGED_NOT_MEASURED

    def test_an_unreadable_full_report_before_a_changed_command_keeps_the_note(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        first = a_tests_command("tests-full", fake_pytest(tmp_path, "pass"))
        second = a_tests_command("tests-changed", PYTEST, accepts_paths=True)
        project, repo = scoped(tmp_path, monkeypatch, [LINT, first, second])
        covered_edit(repo)
        result = run_gates(project)
        assert result["diff_coverage"]["note"] == gates.CHANGED_NOT_MEASURED
        assert any("coverage-format" in item for item in result["failures"]), result["failures"]

    def test_every_full_command_without_a_report_leaves_no_note(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        only = a_tests_command("tests-full", fake_pytest(tmp_path, "pass"))
        project, _ = scoped(tmp_path, monkeypatch, [LINT, only])
        result = run_gates(project)
        assert result["diff_coverage"]["note"] == "none"

    def test_a_report_with_no_changed_executable_lines_removes_the_note(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        first = a_tests_command("tests-changed", PYTEST, accepts_paths=True)
        second = a_tests_command("tests-full", PYTEST)
        project, repo = scoped(tmp_path, monkeypatch, [LINT, first, second])
        test_alpha = repo / "tests/test_alpha.py"
        test_alpha.write_text(test_alpha.read_text(encoding="utf-8") + "\n# a comment only\n", encoding="utf-8")
        result = run_gates(project)
        assert result["passed"] is True, result["failures"]
        assert result["diff_coverage"]["note"] == "none"
        assert "no-executable-lines" in [item["code"] for item in result["scan"]["info"]]


# --- the schema of the new keys --------------------------------------------------------------------------------


class TestCommandKeys:
    def test_the_keys_are_accepted_and_stored(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        command = {**MARKED, "scope": "full", "tests_dir": "tests/sub/"}
        project, _ = scoped(tmp_path, monkeypatch, [LINT, command], begin=False)
        assert raw_state(project)["gates"]["commands"][1] == command
        assert lib.validate_project(project).errors == []

    @pytest.mark.parametrize(
        ("keys", "message"),
        [
            ({"scope": "everything"}, "scope must be changed or full"),
            ({"scope": None}, "scope must be changed or full"),
            ({"accepts_paths": "yes"}, "accepts_paths must be true or false"),
            ({"accepts_paths": 1}, "accepts_paths must be true or false"),
            ({"tests_dir": "../x"}, "tests_dir must be a relative directory"),
            ({"tests_dir": "a/../x"}, "tests_dir must be a relative directory"),
            ({"tests_dir": "/abs"}, "tests_dir must be a relative directory"),
            ({"tests_dir": ""}, "tests_dir must be a relative directory"),
            ({"tests_dir": 3}, "tests_dir must be a relative directory"),
        ],
    )
    def test_a_bad_key_is_refused_at_approval(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, keys: "dict[str, Any]", message: str
    ) -> None:
        project, _ = scoped(tmp_path, monkeypatch, begin=False)
        with pytest.raises(WorkspaceError, match=message):
            approve(project, [LINT, {**MARKED, **keys}], "gx")

    @pytest.mark.parametrize(
        ("keys", "message"),
        [
            ({"scope": "x"}, "scope must be changed or full"),
            ({"accepts_paths": "no"}, "accepts_paths must be true or false"),
            ({"tests_dir": "../up"}, "tests_dir must be a relative directory"),
            ({"extra": 1}, "unexpected fields: extra"),
        ],
    )
    def test_validation_names_a_bad_stored_key(self, keys: "dict[str, Any]", message: str) -> None:
        report = lib.ValidationReport()
        lib._validate_gate_commands([{"id": "t", "kind": "tests", "argv": ["pytest"], **keys}], report)
        assert len(report.errors) == 1 and "gates.commands[0]" in report.errors[0] and message in report.errors[0]

    def test_a_stored_command_with_every_key_is_valid(self) -> None:
        report = lib.ValidationReport()
        command = {"id": "t", "kind": "tests", "argv": ["pytest"], "scope": "changed", "accepts_paths": False}
        lib._validate_gate_commands([{**command, "tests_dir": "tests/a"}], report)
        assert report.errors == []


class TestRecordFields:
    def record(self, **extra: Any) -> "dict[str, Any]":
        built = observe.build_record(
            task="T01",
            base_commit="a" * 40,
            head_tree="b" * 64,
            run="gates-t01-1",
            commands_sha256="c" * 64,
            files=[],
            tests={"files": 1, "cases": 1},
            covered=0,
            total=0,
            complexity={"touched": 0, "max": None, "over_limit": []},
            scan={"findings": [], "info": []},
            failures=[],
            **extra,
        )
        return built

    def test_scope_and_selected_are_optional_and_recorded_when_given(self) -> None:
        assert "scope" not in self.record() and "selected" not in self.record()
        record = self.record(scope="changed", selected=["tests/test_a.py"])
        assert record["scope"] == "changed" and record["selected"] == ["tests/test_a.py"]
        assert observe.validate_record(record) == []
        assert observe.validate_record(self.record(scope="full")) == []

    @pytest.mark.parametrize(
        ("changes", "message"),
        [
            ({"scope": "x"}, "scope must be changed or full"),
            ({"selected": "tests/a.py"}, "selected must be a list of non-empty text"),
            ({"selected": [""]}, "selected must be a list of non-empty text"),
            ({"selected": [1]}, "selected must be a list of non-empty text"),
        ],
    )
    def test_a_malformed_value_is_named(self, changes: "dict[str, Any]", message: str) -> None:
        record = {**self.record(scope="changed", selected=["a"]), **changes}
        assert message in observe.validate_record(record)


# --- the full-run rules ----------------------------------------------------------------------------------------


def gate_refusal(project: Path, task: str = "T01") -> str:
    result = run_gates(project, task)
    assert result["passed"] is True, result["failures"]
    return refused_text(lambda: finish(project, task, record=result["evidence"][0]))


def full_run(project: Path, task: str = "T01") -> "dict[str, Any]":
    result = workflow(project, "gate-run", {"task": task, "scope": "full"})
    assert result["passed"] is True, result["failures"]
    return result


class TestLastCodeTask:
    def test_a_changed_run_finishes_a_task_while_another_code_task_is_open(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        project, repo = scoped(tmp_path, monkeypatch)
        covered_edit(repo)
        result = run_gates(project)
        assert result["scope"] == "changed"
        finish(project, "T01", record=result["evidence"][0])
        assert raw_state(project)["tasks"][0]["status"] == "DONE"

    def test_the_last_code_task_needs_a_full_run_in_a_sequence(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        project, repo = scoped(tmp_path, monkeypatch)
        covered_edit(repo, "alpha", "more")
        first = run_gates(project, "T01")
        finish(project, "T01", record=first["evidence"][0])
        commit_all(repo, "task one")
        start(project, "T02")
        covered_edit(repo, "beta", "extra")
        text = gate_refusal(project, "T02")
        assert "gate-scope" in text and '"scope": "full"' in text and "T02" in text
        assert raw_state(project)["tasks"][1]["status"] == "RUNNING"
        full = full_run(project, "T02")
        finish(project, "T02", record=full["evidence"][0])
        assert raw_state(project)["tasks"][1]["status"] == "DONE"

    def test_two_code_tasks_running_in_parallel_are_both_open(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        project, repo = scoped(tmp_path, monkeypatch)
        start(project, "T02")
        covered_edit(repo, "alpha", "more")
        covered_edit(repo, "beta", "extra")
        first = run_gates(project, "T01")
        finish(project, "T01", record=first["evidence"][0])
        assert "gate-scope" in gate_refusal(project, "T02")

    def test_a_skipped_sibling_leaves_the_task_last(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        project, repo = scoped(tmp_path, monkeypatch)
        task_operation(project, "skip", "T02", expected_revision=revision_of(project), reason="not needed")
        covered_edit(repo)
        assert "gate-scope" in gate_refusal(project, "T01")

    def test_a_full_record_always_finishes(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        project, repo = scoped(tmp_path, monkeypatch)
        task_operation(project, "skip", "T02", expected_revision=revision_of(project), reason="not needed")
        covered_edit(repo)
        finish(project, "T01", record=full_run(project)["evidence"][0])
        assert raw_state(project)["tasks"][0]["status"] == "DONE"

    def test_an_unmarked_approval_is_never_refused_for_its_scope(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        project, repo = scoped(tmp_path, monkeypatch, [LINT, UNMARKED])
        task_operation(project, "skip", "T02", expected_revision=revision_of(project), reason="not needed")
        covered_edit(repo)
        result = run_gates(project)
        finish(project, "T01", record=result["evidence"][0])
        assert raw_state(project)["tasks"][0]["status"] == "DONE"


def finished_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, final: str = "full") -> "tuple[Path, Path]":
    """T01 finished (T02 skipped); the last run is `full` or `changed` (then the finish needs T02 still open)."""
    project, repo = scoped(tmp_path, monkeypatch)
    covered_edit(repo)
    if final == "full":
        task_operation(project, "skip", "T02", expected_revision=revision_of(project), reason="not needed")
        result = full_run(project)
    else:
        result = run_gates(project)
    finish(project, "T01", record=result["evidence"][0])
    return project, repo


def policy(state: "dict[str, Any]", value: int) -> "dict[str, Any]":
    return {**state, "policy_version": value}


def seven(project: Path) -> "dict[str, Any]":
    """The project's state read as a policy-7 project (the test suite creates projects with no policy)."""
    return policy(_load_state(project), 7)


def removed(project: Path) -> "dict[str, Any]":
    """The policy-7 state after every recorded worktree is removed."""
    state = seven(project)
    state["worktrees"] = [{**entry, "status": "removed"} for entry in state["worktrees"]]
    return state


class TestFullRunErrors:
    def test_a_passing_full_run_on_the_current_tree_satisfies_the_rule(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        project, _ = finished_project(tmp_path, monkeypatch)
        assert gates.full_run_errors(project, seven(project)) == []

    def test_a_removed_worktree_still_reads_the_recorded_head_tree(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        project, _ = finished_project(tmp_path, monkeypatch)
        assert gates.full_run_errors(project, removed(project)) == []

    def test_a_removed_worktree_without_a_full_record_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        project, _ = finished_project(tmp_path, monkeypatch, final="changed")
        assert len(gates.full_run_errors(project, removed(project))) == 1

    def test_a_removed_worktree_with_a_changed_approval_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        project, _ = finished_project(tmp_path, monkeypatch)
        state = removed(project)
        state["gates"] = {**state["gates"], "base_commit": "0" * 40}
        assert len(gates.full_run_errors(project, state)) == 1

    def test_a_removed_worktree_with_a_finding_that_disagrees_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        project, _ = finished_project(tmp_path, monkeypatch)
        notes = project / "tasks" / "T01.md"
        notes.write_text(
            re.sub(r"head_tree=[0-9a-f]{64}", "head_tree=" + "0" * 64, notes.read_text(encoding="utf-8")),
            encoding="utf-8",
        )
        assert len(gates.full_run_errors(project, removed(project))) == 1

    def test_a_change_after_the_full_run_is_refused(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        project, repo = finished_project(tmp_path, monkeypatch)
        edit(repo, "alpha.py", "\n\ndef fix():\n    return 4\n")
        errors = gates.full_run_errors(project, seven(project))
        assert len(errors) == 1 and "gate-scope" in errors[0] and "new code task" in errors[0]

    def test_a_changed_record_alone_is_refused_after_a_skipped_last_task(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        project, _ = finished_project(tmp_path, monkeypatch, final="changed")
        task_operation(project, "skip", "T02", expected_revision=revision_of(project), reason="not needed")
        errors = gates.full_run_errors(project, seven(project))
        assert len(errors) == 1 and "gate-scope" in errors[0] and '"scope": "full"' in errors[0]

    def test_a_failing_full_run_does_not_count(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        project, repo = scoped(tmp_path, monkeypatch)
        edit(repo)  # uncovered: the full run fails its diff coverage
        failed = workflow(project, "gate-run", {"task": "T01", "scope": "full"})
        assert failed["passed"] is False
        assert len(gates.full_run_errors(project, seven(project))) == 1

    def test_a_code_task_that_never_ran_has_no_record(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        project, _ = scoped(tmp_path, monkeypatch)
        assert len(gates.full_run_errors(project, seven(project))) == 1

    def test_any_code_tasks_full_record_will_do(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        project, repo = scoped(tmp_path, monkeypatch)
        covered_edit(repo, "alpha", "more")
        first = run_gates(project, "T01")  # changed
        finish(project, "T01", record=first["evidence"][0])
        start(project, "T02")
        covered_edit(repo, "beta", "extra")
        full_run(project, "T02")
        assert gates.full_run_errors(project, seven(project)) == []

    def test_a_policy_below_seven_is_not_judged(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        project, _ = scoped(tmp_path, monkeypatch)
        assert gates.full_run_errors(project, policy(_load_state(project), 6)) == []
        assert gates.full_run_errors(project, _load_state(project)) == []  # a project with no stored policy

    def test_a_project_without_enabled_gates_or_code_tasks_is_not_judged(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        project, _ = scoped(tmp_path, monkeypatch)
        state = seven(project)
        assert gates.full_run_errors(project, {**state, "gates": {**state["gates"], "enabled": False}}) == []
        assert gates.full_run_errors(project, {key: value for key, value in state.items() if key != "gates"}) == []
        prose = [
            {**task, "outputs": [{"root": "target", "path": "NOTES.md", "required": True}]} for task in state["tasks"]
        ]
        assert gates.full_run_errors(project, {**state, "tasks": prose}) == []

    def test_the_no_repository_waiver_stands_in(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        project, _ = scoped(tmp_path, monkeypatch)
        state = seven(project)
        waiver = {"reason": "r", "source": "s", "response": "y", "granted_at": "2026-01-01T00:00:00+00:00"}
        waived = {**state["gates"], "waiver": {**waiver, "kinds": ["no-repository"]}}
        assert gates.full_run_errors(project, {**state, "gates": waived}) == []

    def test_gates_that_were_never_approved_say_so(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        project, _ = scoped(tmp_path, monkeypatch)
        state = seven(project)
        unapproved = {"enabled": True, "commands": [], "approval": None, "waiver": None}
        errors = gates.full_run_errors(project, {**state, "gates": unapproved})
        assert len(errors) == 1 and "gate-scope" in errors[0]

    def test_a_tree_that_cannot_be_read_is_an_error_not_an_exception(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        project, _ = finished_project(tmp_path, monkeypatch)

        def broken(*_: Any) -> str:
            raise WorkspaceError("boom")

        monkeypatch.setattr(gates, "head_tree", broken)
        errors = gates.full_run_errors(project, seven(project))
        assert len(errors) == 1 and "boom" in errors[0]

    def test_a_project_becoming_done_runs_the_rule(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        project, repo = finished_project(tmp_path, monkeypatch)
        previous = seven(project)
        candidate = {**previous, "status": "DONE"}
        assert lib._done_gate_errors(project, previous, candidate) == []
        edit(repo, "alpha.py", "\n\ndef fix():\n    return 4\n")
        errors = lib._done_gate_errors(project, previous, candidate)
        assert len(errors) == 1 and "gate-scope" in errors[0]


class TestMergeRule:
    def rule(self, project: Path, request: "dict[str, Any]") -> "dict[str, Any]":
        (rule,) = gates.GATE_PRE_RULES["worktree"]
        return rule(project, seven(project), request)

    def merge(self, **extra: Any) -> "dict[str, Any]":
        return {"operation": "merge", "merge_state": "merged", **extra}

    def test_a_merge_record_after_a_fix_commit_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        project, repo = finished_project(tmp_path, monkeypatch)
        request = self.merge()
        assert self.rule(project, request) == request
        edit(repo, "alpha.py", "\n\ndef fix():\n    return 4\n")
        with pytest.raises(WorkspaceError, match="gate-scope"):
            self.rule(project, request)

    def test_full_run_on_a_terminal_task_after_merge_up(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        project, repo = scoped(tmp_path, monkeypatch)
        covered_edit(repo, "alpha", "more")
        finish(project, "T01", record=run_gates(project, "T01")["evidence"][0])
        start(project, "T02")
        covered_edit(repo, "beta", "extra")
        finish(project, "T02", record=full_run(project, "T02")["evidence"][0])
        assert [task["status"] for task in raw_state(project)["tasks"]] == ["DONE", "DONE"]
        # The project branch commits its work, main moves on, and main is merged into the branch.
        git(repo, "checkout", "-q", "-b", "work")
        commit_all(repo, "project work")
        git(repo, "checkout", "-q", "main")
        (repo / "NOTES.md").write_text("main moved\n", encoding="utf-8")
        commit_all(repo, "main moved")
        git(repo, "checkout", "-q", "work")
        git(repo, "merge", "-q", "--no-edit", "main")
        request = self.merge()
        with pytest.raises(WorkspaceError, match="gate-scope"):
            self.rule(project, request)
        assert "is DONE" in refused_text(lambda: run_gates(project, "T01"))
        full_run(project, "T01")
        assert self.rule(project, request) == request

    def test_other_worktree_operations_and_a_declined_merge_pass(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        project, repo = finished_project(tmp_path, monkeypatch)
        edit(repo, "alpha.py", "\n\ndef fix():\n    return 4\n")
        for request in ({"operation": "close"}, {"operation": "merge", "merge_state": "declined"}, {}):
            assert self.rule(project, request) == request

    def test_the_rule_is_registered_for_the_worktree_action(self) -> None:
        import workspace_workflows as workflows

        assert gates.GATE_PRE_RULES["worktree"][0] in workflows.ACTION_PRE_RULES["worktree"]

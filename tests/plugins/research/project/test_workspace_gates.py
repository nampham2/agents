"""The gate profile: the `gates` field and its writers, discovery, approval, runs, scans and the finish gate.

Every claim the design (artifacts/architecture.md, sections 3, 4 and 6) makes about existing code is pinned here
by a test that was written before the code it builds on. The repositories are real scratch Git repositories.
"""

from __future__ import annotations

import copy
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import workspace_gates as gates
import workspace_lib as lib
import workspace_workflows as workflows
from workspace_journal import READ_INPUTS
from workspace_lib import WorkspaceError, allocate_project, validate_v3_state, validate_v4_state
from workspace_session import _load_state, update_project_data
from workspace_workflows import workflow

from tests import templates
from tests.conftest import SKILL_SCRIPTS
from tests.plugins.research.project.test_lifecycle_commands import request
from tests.plugins.research.project.test_workflow_automation import fill_spec
from tests.plugins.research.project.test_worktrees import (
    add_worktree,
    make_repository,
)
from tests.plugins.research.project.test_worktrees import (
    close as close_worktree,
)
from tests.plugins.research.project.test_worktrees import (
    make_project as worktree_project,
)
from tests.plugins.research.project.test_worktrees import (
    record as record_worktree,
)
from tests.plugins.research.project.test_worktrees import (
    refused as worktree_refused,
)

GIT_ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
    **templates.NO_MAINTENANCE,
}
USER = {"source": "user reply 2026-11-23", "response": "Yes, run those"}
JUNIT_MISSING = "gate-failed: tests tests left a junit report that is missing or not XML, so no test case was counted"
CODE_OUTPUTS = [{"root": "target", "path": "app.py", "required": True}]
APPROVAL = {"source": "user reply 2026-11-23", "response": "Yes", "approved_at": "2026-11-23T10:00:00+00:00"}
BASE = "a" * 40
LINT = {"id": "lint", "kind": "lint", "argv": ["ruff", "check", "."]}
TYPES = {"id": "types", "kind": "types", "argv": ["ty", "check", "."]}
TESTS = {"id": "tests", "kind": "tests", "argv": [sys.executable, "-m", "pytest", "-q"]}


def git(cwd: Path, *arguments: str) -> str:
    # PATH is read now, not from the import-time snapshot: the session's macOS git fixture changes it.
    env = {**GIT_ENV, "PATH": os.environ.get("PATH", "")}
    done = subprocess.run(["git", "-C", str(cwd), *arguments], check=True, capture_output=True, text=True, env=env)
    return done.stdout.strip()


def make_repo(root: Path, files: "dict[str, str] | None" = None) -> Path:
    """`root / "repo"` with `files` (or the default four) in one commit; the default set is a template copy."""
    if files:
        return build_repo(root, files)
    return templates.repository(root, "gates", build_repo)


def build_repo(root: Path, files: "dict[str, str] | None" = None) -> Path:
    repo = root / "repo"
    repo.mkdir(parents=True)
    git(repo, "init", "-q", "-b", "main")
    for name, text in (
        files
        or {"README.md": "hello\n", "src/app.py": "def f():\n    return 1\n", "app.py": "x = 1\n", "NOTES.md": "n\n"}
    ).items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "initial")
    return repo


def raw_state(project: Path) -> dict[str, Any]:
    return json.loads((project / "project.json").read_text(encoding="utf-8"))  # type: ignore[no-any-return]


def write_state(project: Path, state: dict[str, Any]) -> None:
    (project / "project.json").write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")


def gates_object(**changes: Any) -> dict[str, Any]:
    base: dict[str, Any] = {"enabled": True, "commands": [], "approval": None, "waiver": None}
    base.update(changes)
    return base


def worktree_entry(repo: Path, **changes: Any) -> dict[str, Any]:
    entry = {
        "repository": str(repo),
        "path": str(repo),
        "branch": "main",
        "base_commit": "abc123",
        "kind": "existing",
        "role": "target",
        "status": "active",
        "recorded_at": "2026-01-01T10:00:00+00:00",
        "confirmation": {"source": "user reply", "response": "yes"},
        "closure": None,
    }
    entry.update(changes)
    return entry


def task_plan(task_id: str, outputs: "list[dict[str, Any]] | None" = None) -> dict[str, Any]:
    return {
        "id": task_id,
        "name": f"Do {task_id}",
        "success_criteria": "ok",
        "verification": "run",
        "depends_on": [],
        "effect": {"kind": "local_write", "description": "Edit"},
        "outputs": CODE_OUTPUTS if outputs is None else outputs,
    }


def make_project(tmp_path: Path, repo: "Path | None" = None, *, gates_field: "dict[str, Any] | None" = None) -> Path:
    """A PLANNING project whose target is `repo`, with a code task T01 and a prose task T02."""
    repo = repo or make_repo(tmp_path)
    project = allocate_project(tmp_path / "ws", title="Gated", working_directory=repo, create_root=True)
    fill_spec(project)
    update_project_data(
        project,
        {
            "status": "PLANNING",
            "tasks": [task_plan("T01"), task_plan("T02", [{"root": "target", "path": "NOTES.md", "required": True}])],
        },
        expected_revision=0,
    )
    state = raw_state(project)
    state["worktrees"] = [worktree_entry(repo)]
    if gates_field is not None:
        state["gates"] = gates_field
    write_state(project, state)
    return project


def gates_request(project: Path, identity: str, operation: str, **fields: Any) -> dict[str, Any]:
    return request(project, identity, operation=operation, **fields)


# --- the schema and who may write the field ---------------------------------------------------------------


class TestGatesField:
    def test_a_valid_gates_object_is_accepted_and_the_field_is_optional(self, tmp_path: Path) -> None:
        project = make_project(tmp_path, gates_field=gates_object())
        state = raw_state(project)
        assert validate_v4_state(state, project, check_files=False).errors == []
        del state["gates"]
        assert validate_v4_state(state, project, check_files=False).errors == []
        state["gates"] = gates_object(
            base_commit=BASE,
            sources=[{"path": "AGENTS.md", "sha256": "b" * 64}],
            commands=[LINT, TYPES, TESTS],
            approval=APPROVAL,
        )
        assert validate_v4_state(state, project, check_files=False).errors == []

    @pytest.mark.parametrize(
        ("value", "message"),
        [
            ("yes", "gates must be an object"),
            ({"enabled": True, "commands": [], "approval": None}, "gates: missing"),
            (gates_object(enabled="yes"), "gates.enabled must be a boolean"),
            (gates_object(extra=1), "gates: unexpected"),
            (gates_object(commands="lint"), "gates.commands must be a list"),
            (gates_object(commands=[{"id": "lint", "kind": "style", "argv": ["x"]}]), "kind must be one of"),
            (gates_object(commands=[{"id": "Bad Id", "kind": "lint", "argv": ["x"]}]), "id must be"),
            (gates_object(commands=[LINT, LINT]), "duplicate command id"),
            (gates_object(commands=[{"id": "lint", "kind": "lint", "argv": []}]), "argv must be a non-empty list"),
            (gates_object(commands=[{"id": "lint", "kind": "lint", "argv": [""]}]), "argv must be a non-empty list"),
            (gates_object(commands=["lint"]), "must be an object"),
            (gates_object(approval="user"), "gates.approval must be null or an object"),
            (gates_object(approval={"source": "s"}), "gates.approval: missing"),
            (gates_object(approval=APPROVAL), "base_commit"),
            (gates_object(approval=APPROVAL, base_commit="xyz", sources=[]), "base_commit must be 40"),
            (gates_object(approval=APPROVAL, base_commit=BASE), "sources"),
            (gates_object(approval=APPROVAL, base_commit=BASE, sources="x"), "sources must be a list"),
            (gates_object(approval=APPROVAL, base_commit=BASE, sources=[{"path": "a"}]), "sources[0]: missing"),
            (gates_object(approval=APPROVAL, base_commit=BASE, sources=["x"]), "sources[0] must be an object"),
            (
                gates_object(approval=APPROVAL, base_commit=BASE, sources=[{"path": "a", "sha256": "zz"}]),
                "sources[0]: sha256 must be 64",
            ),
            (gates_object(waiver="no"), "gates.waiver must be null or an object"),
            (gates_object(waiver={"reason": "r"}), "gates.waiver: missing"),
            (
                gates_object(waiver={"reason": "r", "source": "s", "response": "x", "granted_at": "t", "kinds": []}),
                "kinds must be a non-empty list",
            ),
            (
                gates_object(waiver={"reason": "r", "source": "s", "response": "x", "granted_at": "t", "kinds": ["x"]}),
                "kinds must hold",
            ),
        ],
    )
    def test_a_malformed_gates_object_is_a_finding_never_an_exception(
        self, tmp_path: Path, value: Any, message: str
    ) -> None:
        project = make_project(tmp_path)
        state = raw_state(project)
        state["gates"] = value
        errors = validate_v4_state(state, project, check_files=False).errors
        assert any(message in error for error in errors), errors

    def test_a_schema_v3_project_cannot_hold_the_field(self, tmp_path: Path) -> None:
        project = make_project(tmp_path)
        state = raw_state(project)
        state["schema_version"] = 3
        del state["execution"]
        state["gates"] = gates_object()
        errors = validate_v3_state(state, project, check_files=False).errors
        assert any("gates" in error for error in errors), errors

    def test_update_cannot_write_gates(self, tmp_path: Path) -> None:
        project = make_project(tmp_path)
        with pytest.raises(WorkspaceError, match="unsupported update fields: gates"):
            update_project_data(project, {"gates": gates_object()}, expected_revision=_load_state(project)["revision"])
        assert "gates" not in raw_state(project)

    def test_a_candidate_that_changes_gates_is_refused_unless_the_gates_action_wrote_it(self, tmp_path: Path) -> None:
        project = make_project(tmp_path, gates_field=gates_object())
        current = raw_state(project)
        candidate = copy.deepcopy(current)
        candidate["gates"]["enabled"] = False
        for action in (None, "update", "reconcile", "settings", "confirm"):
            report = lib.check_state_candidate(project, candidate, action=action, check_files=False)
            assert "candidate cannot change guarded field: gates" in report.errors, action
        report = lib.check_state_candidate(project, candidate, action="gates", check_files=False)
        assert "candidate cannot change guarded field: gates" not in report.errors

    def test_reconcile_cannot_smuggle_gates_through_its_patch(self, tmp_path: Path) -> None:
        project = make_project(tmp_path, gates_field=gates_object())
        # Refused one layer earlier than the guard: the patch of `reconcile` names a closed set of keys.
        with pytest.raises(WorkspaceError, match=r"unknown field\(s\) \['gates'\]"):
            workflow(
                project,
                "reconcile",
                request(
                    project,
                    "rec-g",
                    patch={"gates": gates_object(enabled=False)},
                    decision="x",
                    continuation={"next": "Go on."},
                ),
            )
        assert raw_state(project)["gates"]["enabled"] is True


class TestRegistration:
    def test_the_actions_are_registered_with_their_inputs(self) -> None:
        assert "gates" in workflows.FIELDS
        assert workflows.FIELDS["gates"] == {"operation", "commands", "remove", "confirmation", "reason", "kinds"}
        assert READ_INPUTS["gate-discover"] == (frozenset(), frozenset())
        assert READ_INPUTS["gate-run"] == (frozenset({"task", "scope"}), frozenset({"task"}))
        assert {"gate-discover", "gate-run"} <= workflows.READ_ACTIONS

    def test_the_schema_prints_the_keys_each_operation_needs(self) -> None:
        schema = workflows.input_schema("gates")
        assert {"confirmation", "operation"} <= set(schema["required"])
        assert schema["required_by"]["operation=approve"] == sorted(
            {"id", "expected_revision", "confirmation", "operation"}
        )
        assert schema["required_by"]["operation=waive"] == sorted(
            {"id", "expected_revision", "confirmation", "operation", "kinds", "reason"}
        )
        # The input shape since lightweight mode (project 2026-12-04-001): the user's words, or the standing form.
        assert schema["nested"] == {
            "confirmation": {"allowed": ["response", "source", "standing"], "required": []}
        }

    def test_a_missing_confirmation_or_command_list_is_refused_by_name(self, tmp_path: Path) -> None:
        project = make_project(tmp_path, gates_field=gates_object())
        with pytest.raises(WorkspaceError, match=r"^commands must be an array of at most 20 items$"):
            workflow(project, "gates", gates_request(project, "g1", "approve", confirmation=USER))
        with pytest.raises(WorkspaceError, match=r"confirmation: expected a JSON object"):
            workflow(project, "gates", gates_request(project, "g2", "waive", kinds=["types"], reason="no checker"))

    def test_gates_is_an_internal_update_field_only(self) -> None:
        import workspace_session

        assert "gates" in workspace_session.INTERNAL_UPDATE_FIELDS
        assert "gates" not in workspace_session.UPDATE_FIELDS
        assert lib.GUARDED_WRITERS["gates"] == {"gates"}
        assert "gates" in lib.GUARDED_PROJECT_FIELDS
        assert "gates" in lib.OPTIONAL_PROJECT_FIELDS and "gates" in lib.PROJECT_V4_FIELDS


def test_the_scripts_directory_is_the_working_tree_copy() -> None:
    assert Path(gates.__file__).resolve().parent == SKILL_SCRIPTS.resolve()


# --- the Git recipes: head_tree on a real scratch repository -----------------------------------------------


def tree(repo: Path, base: "str | None" = None) -> str:
    return gates.head_tree(repo, base or git(repo, "rev-parse", "HEAD"))


class TestHeadTree:
    def test_it_is_stable_and_follows_tracked_edits(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path)
        base = git(repo, "rev-parse", "HEAD")
        clean = tree(repo, base)
        assert len(clean) == 64
        assert tree(repo, base) == clean
        (repo / "src/app.py").write_text("def f():\n    return 2\n", encoding="utf-8")
        edited = tree(repo, base)
        assert edited != clean
        (repo / "src/app.py").write_text("def f():\n    return 1\n", encoding="utf-8")
        assert tree(repo, base) == clean

    def test_untracked_files_and_their_content_are_part_of_it(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path)
        base = git(repo, "rev-parse", "HEAD")
        clean = tree(repo, base)
        (repo / "new.py").write_text("x = 1\n", encoding="utf-8")
        first = tree(repo, base)
        assert first != clean
        (repo / "new.py").write_text("x = 2\n", encoding="utf-8")
        assert tree(repo, base) not in (clean, first)

    def test_ignored_files_are_not(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path, {".gitignore": "*.log\n", "a.py": "a = 1\n"})
        base = git(repo, "rev-parse", "HEAD")
        clean = tree(repo, base)
        (repo / "noise.log").write_text("x\n", encoding="utf-8")
        assert tree(repo, base) == clean

    def test_a_commit_after_the_base_keeps_the_tree_of_the_same_content(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path)
        base = git(repo, "rev-parse", "HEAD")
        (repo / "src/app.py").write_text("def f():\n    return 3\n", encoding="utf-8")
        before = tree(repo, base)
        git(repo, "commit", "-q", "-am", "work")
        assert tree(repo, base) == before

    def test_it_writes_nothing_to_the_index_the_tree_or_the_object_store(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path)
        base = git(repo, "rev-parse", "HEAD")
        (repo / "new.py").write_text("x = 1\n", encoding="utf-8")
        # A tracked file with new stat data (same content) is what tempts a plain `git diff` to refresh the index.
        os.utime(repo / "README.md", (1_700_000_000, 1_700_000_000))
        index = repo / ".git" / "index"
        before = (index.read_bytes(), index.stat().st_mtime_ns)
        objects = sorted(path.name for path in (repo / ".git" / "objects").rglob("*") if path.is_file())
        tree(repo, base)
        assert (index.read_bytes(), index.stat().st_mtime_ns) == before
        assert sorted(path.name for path in (repo / ".git" / "objects").rglob("*") if path.is_file()) == objects
        # A control: a bare `git diff` does refresh this index, so the assertion above can fail.
        subprocess.run(["git", "-C", str(repo), "diff", "--quiet"], check=False, env=GIT_ENV)
        assert (index.read_bytes(), index.stat().st_mtime_ns) != before

    def test_a_same_size_edit_inside_the_index_second_is_still_seen(self, tmp_path: Path) -> None:
        """Git trusts a file whose size and mtime second match its index entry unless the entry is racily clean.

        The snapshot is a fresh `read-tree` of the base with no stat data at all, so no entry can be racily clean and
        a quick edit of the same size is hashed like any other.
        """
        repo = make_repo(tmp_path)
        base = git(repo, "rev-parse", "HEAD")
        clean = tree(repo, base)
        target = repo / "app.py"
        before = target.stat()
        target.write_text("x = 2\n", encoding="utf-8")  # same size as "x = 1\n"
        assert target.stat().st_size == before.st_size
        os.utime(target, ns=(before.st_atime_ns, before.st_mtime_ns))
        # Make the entry racy, as an edit within the second of the last `git add` makes it.
        index = repo / ".git" / "index"
        os.utime(index, ns=(before.st_mtime_ns, before.st_mtime_ns))
        assert tree(repo, base) != clean
        assert [item.path for item in gates.changed_files(repo, base)] == ["app.py"]

    def test_a_repository_without_an_index_file_is_still_read(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path)
        base = git(repo, "rev-parse", "HEAD")
        (repo / "app.py").write_text("x = 9\n", encoding="utf-8")
        (repo / ".git" / "index").unlink()
        assert [item.path for item in gates.changed_files(repo, base)] == ["app.py"]
        assert len(tree(repo, base)) == 64

    def test_an_unborn_repository_is_refused_with_its_remedy(self, tmp_path: Path) -> None:
        repo = tmp_path / "unborn"
        repo.mkdir()
        git(repo, "init", "-q", "-b", "main")
        with pytest.raises(WorkspaceError, match=r"gates-no-commit: .*initial commit"):
            gates.current_head(repo)

    def test_a_directory_that_is_not_a_repository_is_refused(self, tmp_path: Path) -> None:
        plain = tmp_path / "plain"
        plain.mkdir()
        with pytest.raises(WorkspaceError, match="gates-no-repository"):
            gates.current_head(plain)

    def test_current_head_is_the_commit_id(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path)
        assert gates.current_head(repo) == git(repo, "rev-parse", "HEAD")


# --- discovery, approval and waiver -------------------------------------------------------------------------

AGENTS = """# Agents

```bash
uv sync --dev
uv run pytest -q
uv run ruff check .   # lint
uv run ty check .
uv lock --check
uv run ruff check --fix .
uv run pytest -q --no-cov tests/x.py
cat a | wc -l
```

Run `uv run ruff format --check .` too, and `uv run ruff format .` rewrites files.
"""
CI = """name: ci
jobs:
  test:
    steps:
      - run: mypy src
      - name: many
        run: |
          pip install tox
          flake8 .
"""


def set_worktrees(project: Path, worktrees: "list[dict[str, Any]]", working_directory: "Path | None" = None) -> None:
    state = raw_state(project)
    state["worktrees"] = worktrees
    if working_directory is not None:
        state["working_directory"] = str(working_directory)
    write_state(project, state)


def tree_files(root: Path) -> "dict[str, bytes]":
    return {str(path.relative_to(root)): path.read_bytes() for path in sorted(root.rglob("*")) if path.is_file()}


@pytest.fixture
def documented(tmp_path: Path) -> "tuple[Path, Path]":
    repo = make_repo(
        tmp_path, {"AGENTS.md": AGENTS, ".github/workflows/ci.yml": CI, "src/app.py": "def f():\n    return 1\n"}
    )
    return make_project(tmp_path, repo), repo


class TestDiscover:
    def test_candidates_come_from_the_documented_commands_with_their_sources(
        self, documented: "tuple[Path, Path]"
    ) -> None:
        project, repo = documented
        result = gates.gates_discover(project)
        found = {(item["kind"], tuple(item["argv"]), item["source"]) for item in result["candidates"]}
        assert found == {
            ("tests", ("uv", "run", "pytest", "-q"), "AGENTS.md"),
            ("lint", ("uv", "run", "ruff", "check", "."), "AGENTS.md"),
            ("types", ("uv", "run", "ty", "check", "."), "AGENTS.md"),
            ("format", ("uv", "run", "ruff", "format", "--check", "."), "AGENTS.md"),
            ("types", ("mypy", "src"), ".github/workflows/ci.yml"),
            ("lint", ("flake8", "."), ".github/workflows/ci.yml"),
        }
        ids = [item["id"] for item in result["candidates"]]
        assert len(ids) == len(set(ids)) and {"lint", "types", "tests", "format"} <= set(ids)
        assert result["repository"] == str(repo) and result["head"] == git(repo, "rev-parse", "HEAD")
        assert {item["path"] for item in result["sources"]} == {"AGENTS.md", ".github/workflows/ci.yml"}
        assert all(len(item["sha256"]) == 64 for item in result["sources"])
        assert result["missing_kinds"] == []

    def test_it_lists_the_line_a_candidate_came_from(self, documented: "tuple[Path, Path]") -> None:
        project, _ = documented
        by_argv = {tuple(item["argv"]): item for item in gates.gates_discover(project)["candidates"]}
        assert by_argv[("uv", "run", "pytest", "-q")]["line"] == 5

    def test_it_writes_nothing(self, documented: "tuple[Path, Path]") -> None:
        project, repo = documented
        before = (tree_files(project), tree_files(repo), git(repo, "status", "--porcelain=v1"))
        gates.gates_discover(project)
        assert (tree_files(project), tree_files(repo), git(repo, "status", "--porcelain=v1")) == before

    def test_the_workflow_action_returns_the_same_result(self, documented: "tuple[Path, Path]") -> None:
        project, _ = documented
        assert workflow(project, "gate-discover", {}) == gates.gates_discover(project)

    def test_a_pyproject_table_is_a_fallback_candidate_without_a_source_hash(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path, {"pyproject.toml": "[tool.ruff]\n\n[tool.pytest.ini_options]\n\n[tool.ty]\n"})
        result = gates.gates_discover(make_project(tmp_path, repo))
        assert {(item["kind"], tuple(item["argv"])) for item in result["candidates"]} == {
            ("lint", ("ruff", "check", ".")),
            ("tests", ("pytest", "-q")),
            ("types", ("ty", "check", ".")),
        }
        assert result["sources"] == []

    def test_a_bare_repository_has_no_candidates_and_misses_every_required_kind(self, tmp_path: Path) -> None:
        result = gates.gates_discover(make_project(tmp_path))
        assert result["candidates"] == [] and result["sources"] == []
        assert result["missing_kinds"] == ["lint", "types", "tests"]

    def test_a_project_without_a_repository_reports_none(self, tmp_path: Path) -> None:
        project = make_project(tmp_path)
        set_worktrees(project, [])
        result = gates.gates_discover(project)
        assert result["repository"] is None and result["head"] is None and result["candidates"] == []


def approve(project: Path, commands: "list[dict[str, Any]]", identity: str = "ga", **extra: Any) -> dict[str, Any]:
    return workflow(
        project, "gates", gates_request(project, identity, "approve", commands=commands, confirmation=USER, **extra)
    )


def waive(project: Path, kinds: "list[str]", identity: str = "gw", reason: str = "no checker") -> dict[str, Any]:
    return workflow(
        project, "gates", gates_request(project, identity, "waive", kinds=kinds, reason=reason, confirmation=USER)
    )


class TestApprove:
    def test_it_records_the_commands_the_base_the_sources_and_the_users_words(
        self, documented: "tuple[Path, Path]"
    ) -> None:
        project, repo = documented
        revision = raw_state(project)["revision"]
        result = approve(project, [LINT, TYPES, TESTS])
        stored = raw_state(project)
        assert stored["revision"] == revision + 1
        assert stored["gates"]["commands"] == [LINT, TYPES, TESTS]
        assert stored["gates"]["base_commit"] == git(repo, "rev-parse", "HEAD")
        assert {item["path"] for item in stored["gates"]["sources"]} == {"AGENTS.md", ".github/workflows/ci.yml"}
        assert stored["gates"]["approval"]["source"] == USER["source"]
        assert stored["gates"]["approval"]["response"] == USER["response"]
        assert stored["gates"]["enabled"] is True and stored["gates"]["waiver"] is None
        assert result["missing_kinds"] == [] and result["commands"] == ["lint", "types", "tests"]
        spec = (project / "spec.md").read_text(encoding="utf-8")
        assert "kind: gates" in spec and USER["response"] in spec
        assert validate_v4_state(stored, project, check_files=False).errors == []

    def test_a_second_approval_keeps_the_base_and_merges_commands_by_id(self, documented: "tuple[Path, Path]") -> None:
        project, repo = documented
        approve(project, [LINT, TESTS])
        base = raw_state(project)["gates"]["base_commit"]
        (repo / "more.py").write_text("x = 1\n", encoding="utf-8")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "second")
        newer = {**LINT, "argv": ["ruff", "check", "src"]}
        result = approve(project, [newer, TYPES], "gb")
        gates_now = raw_state(project)["gates"]
        assert gates_now["base_commit"] == base != git(repo, "rev-parse", "HEAD")
        assert gates_now["commands"] == [newer, TESTS, TYPES]
        assert result["missing_kinds"] == []

    def test_a_lint_only_set_reports_what_is_still_missing(self, documented: "tuple[Path, Path]") -> None:
        project, _ = documented
        assert approve(project, [LINT])["missing_kinds"] == ["types", "tests"]

    def test_an_absent_gates_field_is_created_enabled(self, documented: "tuple[Path, Path]") -> None:
        project, _ = documented
        assert "gates" not in raw_state(project)
        approve(project, [LINT])
        assert raw_state(project)["gates"]["enabled"] is True

    @pytest.mark.parametrize(
        "argv",
        [
            ["pytest", "--no-cov"],
            ["pytest", "-p", "no:cov"],
            ["pytest", "-pno:cov"],
            ["pytest", "--cov-branch"],
            ["pytest", "--cov-report=json:x.json"],
            ["python", "-m", "pytest", "--no-cov", "-q"],
        ],
    )
    def test_a_tests_command_that_switches_coverage_off_or_owns_its_report_is_refused(
        self, documented: "tuple[Path, Path]", argv: "list[str]"
    ) -> None:
        project, _ = documented
        with pytest.raises(WorkspaceError, match="approval-invalid"):
            approve(project, [{"id": "tests", "kind": "tests", "argv": argv}])
        assert "gates" not in raw_state(project)

    def test_a_cov_directory_is_kept(self, documented: "tuple[Path, Path]") -> None:
        project, _ = documented
        approve(project, [{"id": "tests", "kind": "tests", "argv": ["pytest", "--cov=src", "-q"]}])
        assert raw_state(project)["gates"]["commands"][0]["argv"] == ["pytest", "--cov=src", "-q"]

    def test_a_tests_command_must_be_a_pytest_invocation(self, documented: "tuple[Path, Path]") -> None:
        project, _ = documented
        with pytest.raises(WorkspaceError, match=r"approval-invalid.*pytest"):
            approve(project, [{"id": "tests", "kind": "tests", "argv": ["make", "test"]}])
        approve(project, [{"id": "tests", "kind": "tests", "argv": ["uv", "run", "pytest"]}], "ok1")
        approve(project, [{"id": "t2", "kind": "tests", "argv": ["python", "-m", "pytest"]}], "ok2")
        approve(project, [{"id": "t3", "kind": "tests", "argv": ["/venv/bin/pytest", "-q"]}], "ok3")

    @pytest.mark.parametrize(
        ("commands", "message"),
        [
            ([], "commands must be a non-empty list|approval-invalid"),
            ([{"id": "lint", "kind": "style", "argv": ["x"]}], "kind must be one of"),
            ([LINT, LINT], "duplicate command id"),
            ([{"id": "lint", "kind": "lint", "argv": []}], "argv must be a non-empty list"),
            (["lint"], "expected a JSON object"),
            ([{"id": "lint", "kind": "lint"}], "missing required field"),
            ([{"id": "lint", "kind": "lint", "argv": ["a"], "extra": 1}], "unknown field"),
        ],
    )
    def test_a_malformed_command_list_is_refused_and_nothing_is_written(
        self, documented: "tuple[Path, Path]", commands: Any, message: str
    ) -> None:
        project, _ = documented
        before = tree_files(project)
        with pytest.raises(WorkspaceError, match=message):
            approve(project, commands)
        assert {name: data for name, data in tree_files(project).items() if not name.startswith(".operations")} == {
            name: data for name, data in before.items() if not name.startswith(".operations")
        }

    def test_a_project_with_no_target_repository_cannot_be_gated(self, documented: "tuple[Path, Path]") -> None:
        project, repo = documented
        set_worktrees(project, [])
        with pytest.raises(WorkspaceError, match="gates-no-repository"):
            approve(project, [LINT])
        set_worktrees(project, [worktree_entry(repo, kind="none", repository=None, branch=None, base_commit=None)])
        with pytest.raises(WorkspaceError, match="gates-no-repository"):
            approve(project, [LINT], "gx")

    def test_an_additional_worktree_is_not_the_target(self, documented: "tuple[Path, Path]") -> None:
        project, repo = documented
        set_worktrees(project, [worktree_entry(repo, role="additional")])
        with pytest.raises(WorkspaceError, match="gates-no-repository"):
            approve(project, [LINT])

    def test_an_unborn_repository_is_refused(self, tmp_path: Path) -> None:
        repo = tmp_path / "unborn"
        repo.mkdir()
        git(repo, "init", "-q", "-b", "main")
        project = make_project(tmp_path, repo)
        with pytest.raises(WorkspaceError, match="gates-no-commit"):
            approve(project, [LINT])

    def test_the_command_runs_where_the_target_worktree_is_not_where_working_directory_points(
        self, documented: "tuple[Path, Path]"
    ) -> None:
        project, repo = documented
        state = raw_state(project)
        assert state["working_directory"] == str(repo)
        assert gates.target_repository(state) == repo

    def test_it_needs_an_aligned_project(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path)
        project = allocate_project(tmp_path / "ws", title="Early", working_directory=repo, create_root=True)
        state = raw_state(project)
        state["worktrees"] = [worktree_entry(repo)]
        write_state(project, state)
        with pytest.raises(WorkspaceError) as caught:
            approve(project, [LINT])
        assert str(caught.value) == (
            "gates change needs a PLANNING, EXECUTING or REVIEW project; this one is ALIGNING"
            "; confirm the alignment and add the tasks, then approve"
        )
        assert "gates" not in raw_state(project)

    def test_a_closed_project_keeps_its_gates(self, documented: "tuple[Path, Path]") -> None:
        project, _ = documented
        state = raw_state(project)
        state["status"] = "CANCELLED"
        state["cancellation_reason"] = "stopped"
        write_state(project, state)
        with pytest.raises(WorkspaceError) as caught:
            approve(project, [LINT])
        # Only ALIGNING has a next step: a closed project is told its status and nothing more.
        assert str(caught.value) == "gates change needs a PLANNING, EXECUTING or REVIEW project; this one is CANCELLED"


def remove(project: Path, ids: Any, identity: str = "gr", **extra: Any) -> dict[str, Any]:
    fields = gates_request(project, identity, "approve", remove=ids, confirmation=USER, **extra)
    return workflow(project, "gates", fields)


class TestApproveRemove:
    @pytest.fixture
    def approved(self, documented: "tuple[Path, Path]") -> "tuple[Path, Path]":
        project, repo = documented
        approve(project, [LINT, TYPES, TESTS, {"id": "fmt", "kind": "format", "argv": ["ruff", "format", "."]}])
        return project, repo

    def test_a_remove_only_call_drops_the_ids_and_keeps_order_base_and_sources(
        self, approved: "tuple[Path, Path]", monkeypatch: pytest.MonkeyPatch
    ) -> None:
        project, repo = approved
        before = raw_state(project)["gates"]
        (repo / "more.py").write_text("x = 1\n", encoding="utf-8")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "second")

        def refuse(_: Path) -> str:
            raise AssertionError("current_head must not be called on a remove-only call")

        monkeypatch.setattr(gates, "current_head", refuse)
        result = remove(project, ["fmt"])
        after = raw_state(project)["gates"]
        assert after["commands"] == [LINT, TYPES, TESTS]
        assert after["base_commit"] == before["base_commit"] and after["sources"] == before["sources"]
        assert result["commands"] == ["lint", "types", "tests"] and result["missing_kinds"] == []
        assert result["base_commit"] == before["base_commit"]
        assert validate_v4_state(raw_state(project), project, check_files=False).errors == []

    def test_the_approval_is_replaced_and_the_decision_lists_the_removed_ids(
        self, approved: "tuple[Path, Path]"
    ) -> None:
        project, _ = approved
        workflow(
            project,
            "gates",
            gates_request(
                project,
                "gr",
                "approve",
                remove=["fmt"],
                confirmation={"source": "user reply 2026-11-29", "response": "Drop the formatter"},
            ),
        )
        approval = raw_state(project)["gates"]["approval"]
        assert approval["source"] == "user reply 2026-11-29" and approval["response"] == "Drop the formatter"
        spec = (project / "spec.md").read_text(encoding="utf-8")
        assert "removed: fmt" in spec

    def test_the_digest_changes_so_an_earlier_run_reads_stale(self, approved: "tuple[Path, Path]") -> None:
        project, _ = approved
        before = gates.commands_sha256(raw_state(project)["gates"]["commands"])
        remove(project, ["fmt"])
        assert gates.commands_sha256(raw_state(project)["gates"]["commands"]) != before

    def test_a_mixed_call_removes_and_approves_with_the_usual_discovery_and_base(
        self, approved: "tuple[Path, Path]"
    ) -> None:
        project, _ = approved
        base = raw_state(project)["gates"]["base_commit"]
        replacement = {"id": "unit", "kind": "tests", "argv": [sys.executable, "-m", "pytest", "-x"]}
        result = workflow(
            project,
            "gates",
            gates_request(project, "gm", "approve", commands=[replacement], remove=["tests"], confirmation=USER),
        )
        stored = raw_state(project)["gates"]
        assert [item["id"] for item in stored["commands"]] == ["lint", "types", "fmt", "unit"]
        assert stored["base_commit"] == base and result["missing_kinds"] == []
        assert {item["path"] for item in stored["sources"]} == {"AGENTS.md", ".github/workflows/ci.yml"}

    def test_the_last_tests_command_is_refused_without_a_waiver(self, approved: "tuple[Path, Path]") -> None:
        project, _ = approved
        before = snapshot_files(project)
        gap = "approval-invalid: the removal leaves no command for tests and no waiver covers it"
        with pytest.raises(WorkspaceError, match=gap):
            remove(project, ["tests"])
        assert snapshot_files(project) == before

    def test_a_waiver_for_the_kind_lets_the_last_command_go(self, approved: "tuple[Path, Path]") -> None:
        project, _ = approved
        waive(project, ["tests"])
        result = remove(project, ["tests"])
        assert [item["id"] for item in raw_state(project)["gates"]["commands"]] == ["lint", "types", "fmt"]
        assert result["missing_kinds"] == []

    def test_a_kind_that_was_already_missing_does_not_block_an_unrelated_removal(
        self, documented: "tuple[Path, Path]"
    ) -> None:
        project, _ = documented
        approve(project, [LINT, {"id": "fmt", "kind": "format", "argv": ["ruff", "format", "."]}])
        result = remove(project, ["fmt"])
        assert result["missing_kinds"] == ["types", "tests"]

    def test_lint_and_types_are_protected_like_tests(self, approved: "tuple[Path, Path]") -> None:
        project, _ = approved
        with pytest.raises(WorkspaceError, match="leaves no command for lint"):
            remove(project, ["lint"])
        with pytest.raises(WorkspaceError, match="leaves no command for types"):
            remove(project, ["types"], "gr2")

    def test_replacing_a_tests_command_passes(self, approved: "tuple[Path, Path]") -> None:
        project, _ = approved
        other = {"id": "unit", "kind": "tests", "argv": [sys.executable, "-m", "pytest"]}
        result = workflow(
            project,
            "gates",
            gates_request(project, "gp", "approve", commands=[other], remove=["tests"], confirmation=USER),
        )
        assert result["missing_kinds"] == []

    def test_an_unknown_id_is_refused_and_nothing_is_written(self, approved: "tuple[Path, Path]") -> None:
        project, _ = approved
        before = snapshot_files(project)
        with pytest.raises(WorkspaceError, match="approval-invalid: unknown command id 'nope'"):
            remove(project, ["nope"])
        assert snapshot_files(project) == before

    def test_an_id_in_both_lists_is_refused(self, approved: "tuple[Path, Path]") -> None:
        project, _ = approved
        with pytest.raises(WorkspaceError, match="approval-invalid: command id 'lint' is in both commands and remove"):
            workflow(
                project,
                "gates",
                gates_request(project, "gb", "approve", commands=[LINT], remove=["lint"], confirmation=USER),
            )

    def test_a_duplicate_id_in_remove_is_refused(self, approved: "tuple[Path, Path]") -> None:
        project, _ = approved
        with pytest.raises(WorkspaceError, match="approval-invalid: duplicate command id 'fmt' in remove"):
            remove(project, ["fmt", "fmt"])

    def test_a_non_string_id_is_refused(self, approved: "tuple[Path, Path]") -> None:
        project, _ = approved
        with pytest.raises(WorkspaceError, match=r"remove\[0\]"):
            remove(project, [3])

    def test_neither_key_keeps_todays_message(self, approved: "tuple[Path, Path]") -> None:
        project, _ = approved
        with pytest.raises(WorkspaceError, match=r"^commands must be an array of at most 20 items$"):
            workflow(project, "gates", gates_request(project, "gn", "approve", confirmation=USER))

    def test_an_empty_remove_alone_is_refused(self, approved: "tuple[Path, Path]") -> None:
        project, _ = approved
        with pytest.raises(
            WorkspaceError,
            match="approval-invalid: nothing to do; give at least one command to approve or one id to remove",
        ):
            remove(project, [])

    @pytest.mark.parametrize("value", [None, "fmt", ["x"] * 21])
    def test_remove_that_is_not_a_short_list_is_refused(self, approved: "tuple[Path, Path]", value: Any) -> None:
        project, _ = approved
        with pytest.raises(WorkspaceError, match=r"^remove must be an array of at most 20 items$"):
            remove(project, value)

    def test_an_empty_remove_beside_commands_is_a_plain_approval(self, approved: "tuple[Path, Path]") -> None:
        project, _ = approved
        newer = {**LINT, "argv": ["ruff", "check", "src"]}
        workflow(
            project, "gates", gates_request(project, "ge", "approve", commands=[newer], remove=[], confirmation=USER)
        )
        assert raw_state(project)["gates"]["commands"][0] == newer

    def test_explicit_empty_commands_is_still_refused(self, approved: "tuple[Path, Path]") -> None:
        project, _ = approved
        refusal = "approval-invalid: commands must be a non-empty list; to only remove, leave commands out"
        with pytest.raises(WorkspaceError, match=refusal):
            workflow(
                project,
                "gates",
                gates_request(project, "gc", "approve", commands=[], remove=["fmt"], confirmation=USER),
            )

    def test_remove_on_waive_is_refused(self, approved: "tuple[Path, Path]") -> None:
        project, _ = approved
        with pytest.raises(WorkspaceError, match="remove is only for approve"):
            workflow(
                project,
                "gates",
                gates_request(
                    project, "gw", "waive", kinds=["format"], reason="none", remove=["fmt"], confirmation=USER
                ),
            )

    def test_remove_without_any_approval_names_the_id_as_unknown(self, documented: "tuple[Path, Path]") -> None:
        project, _ = documented
        with pytest.raises(WorkspaceError, match="unknown command id 'lint'"):
            remove(project, ["lint"])

    def test_the_key_table_lists_remove_and_approve_needs_only_the_confirmation(self) -> None:
        assert "remove" in workflows.FIELDS["gates"]
        assert workflows.GATES_REQUIRED_BY["operation=approve"] == frozenset()


class TestWaive:
    def test_a_kind_waiver_records_the_users_words_and_the_base(self, documented: "tuple[Path, Path]") -> None:
        project, repo = documented
        result = waive(project, ["types"])
        stored = raw_state(project)["gates"]
        assert stored["waiver"]["kinds"] == ["types"] and stored["waiver"]["reason"] == "no checker"
        assert stored["waiver"]["source"] == USER["source"] and stored["waiver"]["response"] == USER["response"]
        assert stored["base_commit"] == git(repo, "rev-parse", "HEAD") and stored["approval"] is None
        assert result["waived"] == ["types"]
        assert validate_v4_state(raw_state(project), project, check_files=False).errors == []

    def test_waivers_accumulate_their_kinds_without_duplicates(self, documented: "tuple[Path, Path]") -> None:
        project, _ = documented
        waive(project, ["types"])
        result = waive(project, ["lint", "types"], "gw2", "no linter either")
        assert raw_state(project)["gates"]["waiver"]["kinds"] == ["types", "lint"]
        assert result["waived"] == ["types", "lint"]

    def test_a_waiver_does_not_move_the_base_or_touch_the_approval(self, documented: "tuple[Path, Path]") -> None:
        project, repo = documented
        approve(project, [LINT])
        before = copy.deepcopy(raw_state(project)["gates"])
        (repo / "x.py").write_text("x = 1\n", encoding="utf-8")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "more")
        waive(project, ["types"])
        after = raw_state(project)["gates"]
        assert {key: after[key] for key in ("base_commit", "approval", "commands", "sources")} == {
            key: before[key] for key in ("base_commit", "approval", "commands", "sources")
        }

    def test_the_no_repository_scope_is_only_for_a_target_that_is_not_a_repository(
        self, documented: "tuple[Path, Path]"
    ) -> None:
        project, repo = documented
        with pytest.raises(WorkspaceError, match=r"no-repository.*is a repository"):
            waive(project, ["no-repository"])
        set_worktrees(project, [worktree_entry(repo, kind="none", repository=None, branch=None, base_commit=None)])
        result = waive(project, ["no-repository"], "gn")
        stored = raw_state(project)["gates"]
        assert stored["waiver"]["kinds"] == ["no-repository"] and "base_commit" not in stored
        assert result["waived"] == ["no-repository"]
        assert validate_v4_state(raw_state(project), project, check_files=False).errors == []

    def test_a_kind_waiver_needs_a_repository(self, documented: "tuple[Path, Path]") -> None:
        project, _ = documented
        set_worktrees(project, [])
        with pytest.raises(WorkspaceError, match="gates-no-repository"):
            waive(project, ["types"])

    @pytest.mark.parametrize(
        ("kinds", "reason", "message"),
        [
            ([], "r", "kinds must be a non-empty list"),
            (["speed"], "r", "kinds must hold only"),
            ("types", "r", "kinds must be a non-empty list"),
            (["types"], " ", "reason must be non-empty text"),
        ],
    )
    def test_malformed_waivers_are_refused(
        self, documented: "tuple[Path, Path]", kinds: Any, reason: str, message: str
    ) -> None:
        project, _ = documented
        with pytest.raises(WorkspaceError, match=message):
            waive(project, kinds, reason=reason)
        assert "gates" not in raw_state(project)


# --- the diff: hunks, file classes and the scan of added lines -----------------------------------------------

DIFF = """diff --git a/src/app.py b/src/app.py
index 1111111..2222222 100644
--- a/src/app.py
+++ b/src/app.py
@@ -2,0 +3,3 @@ def f():
+    x = 1  # noqa
+    y = 2
++++ not a header
@@ -10,2 +12,0 @@
-gone
-gone2
diff --git a/new.py b/new.py
new file mode 100644
--- /dev/null
+++ b/new.py
@@ -0,0 +1,2 @@
+a
+b
diff --git a/old.py b/old.py
deleted file mode 100644
--- a/old.py
+++ /dev/null
@@ -1,3 +0,0 @@
-1
-2
-3
diff --git a/img.png b/img.png
Binary files a/img.png and b/img.png differ
diff --git a/a.py b/b.py
similarity index 90%
rename from a.py
rename to b.py
diff --git a/mode.sh b/mode.sh
old mode 100644
new mode 100755
"""


class TestParseDiff:
    def test_it_reads_added_lines_by_new_line_number_and_counts_removals(self) -> None:
        changes = {item.path: item for item in gates.parse_diff(DIFF)}
        app = changes["src/app.py"]
        assert app.status == "modified" and app.added == {3: "    x = 1  # noqa", 4: "    y = 2", 5: "+++ not a header"}
        assert app.removed == 2 and app.deletions == [12]
        assert changes["new.py"].status == "added" and changes["new.py"].added == {1: "a", 2: "b"}

    def test_deleted_binary_renamed_and_mode_only_files(self) -> None:
        changes = {item.path: item for item in gates.parse_diff(DIFF)}
        assert (
            changes["old.py"].status == "deleted" and changes["old.py"].added == {} and changes["old.py"].removed == 3
        )
        assert changes["img.png"].binary is True
        assert (
            changes["b.py"].status == "renamed" and changes["b.py"].old_path == "a.py" and changes["b.py"].added == {}
        )
        assert changes["mode.sh"].status == "modified" and changes["mode.sh"].added == {}

    def test_touched_lines_are_the_added_lines_plus_the_line_before_a_pure_deletion(self) -> None:
        app = next(item for item in gates.parse_diff(DIFF) if item.path == "src/app.py")
        assert app.touched == {3, 4, 5, 12}
        top = gates.FileChange(path="t.py", deletions=[0])
        assert top.touched == set()

    def test_an_empty_diff_has_no_changes(self) -> None:
        assert gates.parse_diff("") == []


class TestClassify:
    @pytest.mark.parametrize(
        ("path", "kind"),
        [
            ("src/app.py", "source"),
            ("tests/helpers.py", "test"),
            ("a/test/x.py", "test"),
            ("test_x.py", "test"),
            ("x_test.py", "test"),
            ("pkg/conftest.py", "source"),
            ("tests/conftest.py", "test"),
            ("pyproject.toml", "config"),
            ("setup.cfg", "config"),
            ("ruff.toml", "config"),
            (".coveragerc", "config"),
            ("tox.ini", "config"),
            ("ci.yml", "config"),
            ("ci.yaml", "config"),
            ("x.cfg", "config"),
            ("README.md", "doc"),
            ("a.rst", "doc"),
            ("n.txt", "doc"),
            ("run.sh", "other"),
            ("src/main.go", "other"),
        ],
    )
    def test_file_classes_follow_the_design_table(self, path: str, kind: str) -> None:
        assert gates.classify_file(path) == kind

    def test_language_is_named_from_the_suffix(self) -> None:
        assert gates.language_of("a.py") == "python" and gates.language_of("a.md") == "markdown"
        assert gates.language_of("a.toml") == "toml" and gates.language_of("Makefile") == "other"


def commit_all(repo: Path, message: str = "more") -> str:
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message)
    return git(repo, "rev-parse", "HEAD")


def scan(repo: Path, base: str) -> "tuple[list[dict[str, Any]], list[dict[str, Any]]]":
    return gates.scan_changes(repo, gates.changed_files(repo, base))


class TestChangedFiles:
    def test_untracked_files_count_as_wholly_added_and_binary_ones_are_marked(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path)
        base = git(repo, "rev-parse", "HEAD")
        (repo / "new.py").write_text("a = 1\nb = 2\n", encoding="utf-8")
        (repo / "blob.bin").write_bytes(b"\x00\x01\x02")
        (repo / "src/app.py").write_text("def f():\n    return 1\n\n\ndef g():\n    return 2\n", encoding="utf-8")
        changes = {item.path: item for item in gates.changed_files(repo, base)}
        assert changes["new.py"].status == "added" and sorted(changes["new.py"].added) == [1, 2]
        # The diff is read as text (`--text`), so what makes a file binary is a NUL byte in an added line.
        assert changes["blob.bin"].binary is True
        assert sorted(changes["src/app.py"].added) == [3, 4, 5, 6]

    def test_a_commit_after_the_base_is_still_part_of_the_change(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path)
        base = git(repo, "rev-parse", "HEAD")
        (repo / "src/app.py").write_text("def f():\n    return 1\n# one\n", encoding="utf-8")
        commit_all(repo)
        (repo / "src/app.py").write_text("def f():\n    return 1\n# one\n# two\n", encoding="utf-8")
        assert sorted(gates.changed_files(repo, base)[0].added) == [3, 4]

    def test_it_does_not_touch_the_index(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path)
        base = git(repo, "rev-parse", "HEAD")
        os.utime(repo / "README.md", (1_700_000_000, 1_700_000_000))
        index = repo / ".git" / "index"
        before = index.read_bytes()
        gates.changed_files(repo, base)
        assert index.read_bytes() == before


BYPASSES = [
    ("x = 1  # type: ignore", "type: ignore"),
    ("x = 1  # type:ignore[attr]", "type: ignore"),
    ("x = 1  # noqa: E501", "noqa"),
    ("x = 1  #noqa", "noqa"),
    ("x = 1  # pyright: ignore[reportX]", "pyright: ignore"),
    ("x = 1  # ty: ignore[x]", "ty: ignore"),
    ("y = typing.cast(int, x)", "cast"),
    ("from typing import cast; y = cast(int, x)", "cast"),
    ("@pytest.mark.skip", "pytest.mark.skip"),
    ('@pytest.mark.skip(reason="later")', "pytest.mark.skip"),
    ("pytest.skip()", "pytest.skip"),
    ("@pytest.mark.xfail", "xfail"),
    ("pytest.xfail('x')", "xfail"),
    ("@unittest.skip('no')", "unittest.skip"),
    ("addopts = '--no-cov'", "--no-cov"),
    ("def f():  # pragma: no cover", "pragma: no cover"),
]


class TestDiffScan:
    @pytest.mark.parametrize(("line", "name"), BYPASSES)
    def test_each_bypass_pattern_on_an_added_line_is_a_finding_with_its_line(
        self, tmp_path: Path, line: str, name: str
    ) -> None:
        repo = make_repo(tmp_path)
        base = git(repo, "rev-parse", "HEAD")
        suffix = "py"
        (repo / f"feature.{suffix}").write_text(f"a = 1\n{line}\nb = 2\n", encoding="utf-8")
        findings, info = scan(repo, base)
        assert [(item["code"], item["file"], item["line"], item["detail"]) for item in findings] == [
            ("bypass-added", f"feature.{suffix}", 2, name)
        ], findings
        assert info == []

    def test_an_ignore_already_in_the_base_is_not_a_finding_but_a_new_one_is(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path, {"src/app.py": "x = 1  # noqa\ny = cast(int, 1)\n"})
        base = git(repo, "rev-parse", "HEAD")
        assert scan(repo, base) == ([], [])
        (repo / "src/app.py").write_text("z = 0\nx = 1  # noqa\ny = cast(int, 1)\nw = 2  # noqa\n", encoding="utf-8")
        findings, _ = scan(repo, base)
        assert [(item["line"], item["detail"]) for item in findings] == [(4, "noqa")]

    def test_the_control_fails_when_the_ignore_is_new(self, tmp_path: Path) -> None:
        """Same edit as above on a base without the ignore: the finding appears, so the control above can fail."""
        repo = make_repo(tmp_path, {"src/app.py": "x = 1\n"})
        base = git(repo, "rev-parse", "HEAD")
        (repo / "src/app.py").write_text("x = 1  # noqa\n", encoding="utf-8")
        assert [item["detail"] for item in scan(repo, base)[0]] == ["noqa"]

    def test_a_removed_ignore_and_a_moved_file_are_not_findings(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path, {"old.py": "x = 1  # noqa\n" + "pad = 0\n" * 20, "keep.py": "k = 1  # noqa\n"})
        base = git(repo, "rev-parse", "HEAD")
        (repo / "keep.py").write_text("k = 1\n", encoding="utf-8")
        git(repo, "mv", "old.py", "new.py")
        assert scan(repo, base) == ([], [])

    def test_broadcast_is_not_a_cast_and_prose_files_are_not_scanned(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path)
        base = git(repo, "rev-parse", "HEAD")
        (repo / "feature.py").write_text("y = broadcast(x)\nz = forecast(1)\n", encoding="utf-8")
        (repo / "NOTES.md").write_text("Do not write # noqa or --no-cov or cast( here\n", encoding="utf-8")
        assert scan(repo, base) == ([], [])

    def test_no_cov_in_a_workflow_or_script_is_a_finding_and_other_patterns_there_are_not(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path)
        base = git(repo, "rev-parse", "HEAD")
        (repo / "ci.yml").write_text("run: pytest --no-cov  # noqa\n", encoding="utf-8")
        findings, _ = scan(repo, base)
        assert [(item["file"], item["detail"]) for item in findings] == [("ci.yml", "--no-cov")]

    def test_conditional_skips_with_a_reason_are_info_not_findings(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path)
        base = git(repo, "rev-parse", "HEAD")
        (repo / "test_a.py").write_text(
            "import sys\nimport pytest\n\n"
            '@pytest.mark.skipif(sys.platform == "win32", reason="posix only")\ndef test_a():\n'
            "    if sys.version_info < (3, 12):\n"
            '        pytest.skip("needs 3.12")\n'
            "    if sys.argv:\n"
            '        pytest.skip(reason="argv")\n'
            "    assert True\n",
            encoding="utf-8",
        )
        findings, info = scan(repo, base)
        assert findings == []
        assert [(item["code"], item["line"]) for item in info] == [
            ("conditional-skip", 4),
            ("conditional-skip", 7),
            ("conditional-skip", 9),
        ]

    def test_a_conditional_skip_without_a_reason_and_an_unguarded_skip_are_findings(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path)
        base = git(repo, "rev-parse", "HEAD")
        (repo / "test_b.py").write_text(
            "import sys\nimport pytest\n\n"
            '@pytest.mark.skipif(sys.platform == "win32")\ndef test_a():\n'
            "    pytest.skip('whenever')\n\n"
            "@pytest.mark.skipif(\n    sys.platform == 'win32',\n    reason='multi line',\n)\ndef test_b():\n"
            "    if sys.argv:\n        pytest.skip()\n"
            "    @unittest.skipIf(True, 'why')\n"
            "    @unittest.skipUnless(True)\n"
            "    pass\n",
            encoding="utf-8",
        )
        findings, info = scan(repo, base)
        assert [(item["line"], item["detail"]) for item in findings] == [
            (4, "pytest.mark.skipif"),
            (6, "pytest.skip"),
            (14, "pytest.skip"),
            (15, "unittest.skipif"),  # a constant condition (`True`) skips always, whatever its reason says
            (16, "unittest.skipif"),
        ]
        assert [(item["code"], item["line"]) for item in info] == [("conditional-skip", 8)]

    def test_a_conftest_change_and_a_deleted_test_file_are_reported_as_information(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path, {"tests/conftest.py": "x = 1\n", "tests/test_old.py": "def test_a():\n    pass\n"})
        base = git(repo, "rev-parse", "HEAD")
        (repo / "tests/conftest.py").write_text("x = 2\n", encoding="utf-8")
        (repo / "tests/test_old.py").unlink()
        findings, info = scan(repo, base)
        assert findings == []
        assert sorted((item["code"], item["file"]) for item in info) == [
            ("conftest-changed", "tests/conftest.py"),
            ("test-deleted", "tests/test_old.py"),
        ]

    def test_a_clean_change_has_nothing_to_report(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path)
        base = git(repo, "rev-parse", "HEAD")
        (repo / "src/app.py").write_text("def f():\n    return 1\n\n\ndef g():\n    return 2\n", encoding="utf-8")
        assert scan(repo, base) == ([], [])


# --- the config thresholds ----------------------------------------------------------------------------------

PYPROJECT = """[project]
name = "x"
version = "1.0"

[tool.ruff]
line-length = 120

[tool.ruff.lint]
select = ["E", "F", "I"]
ignore = ["E501"]

[tool.ruff.lint.mccabe]
max-complexity = 10

[tool.ruff.lint.per-file-ignores]
"tests/*" = ["S101"]

[tool.pytest.ini_options]
addopts = "--strict-markers --cov=src"
testpaths = ["tests", "more"]

[tool.coverage.run]
omit = ["src/gen.py"]

[tool.coverage.report]
fail_under = 100
exclude = ["pragma"]
"""


def config_findings(tmp_path: Path, before: str, after: "str | None", name: str = "pyproject.toml") -> "list[str]":
    repo = make_repo(tmp_path, {name: before, "a.py": "x = 1\n"})
    base = git(repo, "rev-parse", "HEAD")
    if after is None:
        (repo / name).unlink()
    else:
        (repo / name).write_text(after, encoding="utf-8")
    return [item["detail"] for item in gates.scan_config(repo, base, gates.changed_files(repo, base))]


class TestConfigThresholds:
    @pytest.mark.parametrize(
        ("old", "new", "fragment"),
        [
            ("fail_under = 100", "fail_under = 90", "fail_under"),
            ("max-complexity = 10", "max-complexity = 15", "max-complexity"),
            ("line-length = 120", "line-length = 200", "line-length"),
            ('ignore = ["E501"]', 'ignore = ["E501", "F401"]', "ignore"),
            ('select = ["E", "F", "I"]', 'select = ["E", "F"]', "select"),
            ('omit = ["src/gen.py"]', 'omit = ["src/gen.py", "src/app.py"]', "omit"),
            ('exclude = ["pragma"]', 'exclude = ["pragma", "if x:"]', "exclude"),
            ('"tests/*" = ["S101"]', '"tests/*" = ["S101", "F401"]', "per-file-ignores"),
            ('"tests/*" = ["S101"]', '"tests/*" = ["S101"]\n"src/*" = ["E"]', "per-file-ignores"),
            ('addopts = "--strict-markers --cov=src"', 'addopts = "--cov=src"', "addopts"),
            (
                'addopts = "--strict-markers --cov=src"',
                'addopts = "--strict-markers --cov=src --ignore=tests/slow"',
                "addopts",
            ),
            (
                'addopts = "--strict-markers --cov=src"',
                'addopts = "--strict-markers --cov=src --deselect x"',
                "addopts",
            ),
            ('addopts = "--strict-markers --cov=src"', 'addopts = "--strict-markers --cov=src -p no:cov"', "addopts"),
            ('testpaths = ["tests", "more"]', 'testpaths = ["tests"]', "testpaths"),
        ],
    )
    def test_each_weakened_key_is_floor_lowered(self, tmp_path: Path, old: str, new: str, fragment: str) -> None:
        assert old in PYPROJECT
        details = config_findings(tmp_path, PYPROJECT, PYPROJECT.replace(old, new))
        assert len(details) == 1 and fragment in details[0], details

    @pytest.mark.parametrize(
        ("old", "new"),
        [
            ("fail_under = 100", "fail_under = 100"),
            ("fail_under = 100", "fail_under = 100.0"),
            ("max-complexity = 10", "max-complexity = 8"),
            ("line-length = 120", "line-length = 100"),
            ('ignore = ["E501"]', "ignore = []"),
            ('select = ["E", "F", "I"]', 'select = ["E", "F", "I", "B"]'),
            ('omit = ["src/gen.py"]', "omit = []"),
            ('testpaths = ["tests", "more"]', 'testpaths = ["more", "tests", "extra"]'),
            ('version = "1.0"', 'version = "2.0"'),
            ('addopts = "--strict-markers --cov=src"', 'addopts = "--cov=src --strict-markers -ra"'),
        ],
    )
    def test_strengthened_or_unrelated_edits_are_not_findings(self, tmp_path: Path, old: str, new: str) -> None:
        assert config_findings(tmp_path, PYPROJECT, PYPROJECT.replace(old, new)) == []

    def test_a_key_moved_to_another_table_is_not_a_removal(self, tmp_path: Path) -> None:
        moved = PYPROJECT.replace('[tool.ruff.lint]\nselect = ["E", "F", "I"]\nignore = ["E501"]\n\n', "")
        moved = moved.replace(
            "line-length = 120\n", 'line-length = 120\nselect = ["E", "F", "I"]\nignore = ["E501"]\n', 1
        )
        assert moved != PYPROJECT
        assert config_findings(tmp_path, PYPROJECT, moved) == []

    def test_a_removed_floor_or_cap_is_floor_lowered(self, tmp_path: Path) -> None:
        details = config_findings(tmp_path, PYPROJECT, PYPROJECT.replace("fail_under = 100\n", ""))
        assert len(details) == 1 and "fail_under" in details[0] and "removed" in details[0]
        details = config_findings(tmp_path / "b", PYPROJECT, PYPROJECT.replace("max-complexity = 10\n", ""))
        assert len(details) == 1 and "max-complexity" in details[0]

    def test_a_changed_extend_is_floor_lowered(self, tmp_path: Path) -> None:
        before = '[tool.ruff]\nextend = "base.toml"\n'
        details = config_findings(tmp_path, before, '[tool.ruff]\nextend = "loose.toml"\n')
        assert len(details) == 1 and "extend" in details[0]

    def test_ruff_toml_setup_cfg_and_coveragerc_are_read_too(self, tmp_path: Path) -> None:
        assert len(config_findings(tmp_path / "a", "line-length = 100\n", "line-length = 150\n", "ruff.toml")) == 1
        assert (
            len(
                config_findings(
                    tmp_path / "b", "[report]\nfail_under = 100\n", "[report]\nfail_under = 80\n", ".coveragerc"
                )
            )
            == 1
        )
        cfg = "[coverage:report]\nfail_under = 100\nomit =\n    a.py\n"
        assert len(config_findings(tmp_path / "c", cfg, cfg.replace("100", "99"), "setup.cfg")) == 1
        assert len(config_findings(tmp_path / "d", cfg, cfg + "    b.py\n", "setup.cfg")) == 1
        assert config_findings(tmp_path / "e", cfg, cfg.replace("100", "100.0"), "setup.cfg") == []

    def test_an_unparsable_new_file_a_deleted_one_and_a_new_one_with_ignores_are_findings(self, tmp_path: Path) -> None:
        assert any("cannot parse" in item for item in config_findings(tmp_path / "a", PYPROJECT, "[tool\nbroken"))
        assert any("deleted" in item for item in config_findings(tmp_path / "b", PYPROJECT, None))
        repo = make_repo(tmp_path / "c", {"a.py": "x = 1\n"})
        base = git(repo, "rev-parse", "HEAD")
        (repo / "pyproject.toml").write_text(
            '[tool.ruff.lint]\nignore = ["E"]\n[tool.coverage.report]\nfail_under = 10\n', encoding="utf-8"
        )
        details = [item["detail"] for item in gates.scan_config(repo, base, gates.changed_files(repo, base))]
        assert len(details) == 1 and "ignore" in details[0]

    def test_other_files_and_a_clean_tree_have_no_config_findings(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path)
        base = git(repo, "rev-parse", "HEAD")
        (repo / "notes.toml").write_text("fail_under = 1\n", encoding="utf-8")
        assert gates.scan_config(repo, base, gates.changed_files(repo, base)) == []

    def test_a_broken_base_file_is_treated_as_empty(self, tmp_path: Path) -> None:
        assert config_findings(tmp_path, "[tool\nbroken", "[tool.ruff]\nline-length = 100\n") == []

    def test_the_finding_carries_the_code_and_the_file(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path, {"pyproject.toml": PYPROJECT})
        base = git(repo, "rev-parse", "HEAD")
        (repo / "pyproject.toml").write_text(PYPROJECT.replace("fail_under = 100", "fail_under = 1"), encoding="utf-8")
        [item] = gates.scan_config(repo, base, gates.changed_files(repo, base))
        assert item["code"] == "floor-lowered" and item["file"] == "pyproject.toml"
        assert "100" in item["detail"] and "1" in item["detail"]


# --- diff coverage ---------------------------------------------------------------------------------------------


def coverage_json(files: "dict[str, dict[str, Any]]", branch: bool = True) -> dict[str, Any]:
    return {"meta": {"branch_coverage": branch}, "files": files}


def measured(
    executed: "list[int]",
    missing: "list[int]",
    ex_branches: "list[list[int]] | None" = None,
    miss_branches: "list[list[int]] | None" = None,
) -> dict[str, Any]:
    return {
        "executed_lines": executed,
        "missing_lines": missing,
        "executed_branches": ex_branches or [],
        "missing_branches": miss_branches or [],
    }


def changed(path: str, lines: "list[int]", **extra: Any) -> "gates.FileChange":
    return gates.FileChange(path=path, added=dict.fromkeys(lines, "x = 1"), **extra)


@pytest.fixture
def source_repo(tmp_path: Path) -> Path:
    return make_repo(tmp_path, {"src/app.py": "import os\n\n\ndef f(x):\n    if x:\n        return 1\n    return 2\n"})


class TestDiffCoverage:
    def test_it_counts_changed_executable_lines_and_branches_from_changed_sources(self, source_repo: Path) -> None:
        report = coverage_json(
            {
                "src/app.py": measured([1, 4, 5, 7], [6], [[5, 7]], [[5, 6]]),
            }
        )
        result = gates.diff_coverage(source_repo, [changed("src/app.py", [5, 6, 7])], report)
        # lines 5, 6, 7 are executable: 5 and 7 executed, 6 missing (2 of 3); line 5 has one branch each way (1 of 2).
        assert (result["covered"], result["total"], result["failures"]) == (3, 5, [])

    def test_lines_that_are_not_executable_do_not_count(self, source_repo: Path) -> None:
        report = coverage_json({"src/app.py": measured([1, 4, 5, 7], [6])})
        result = gates.diff_coverage(source_repo, [changed("src/app.py", [2, 3])], report)
        assert (result["covered"], result["total"]) == (0, 0)

    def test_only_changed_source_files_are_measured(self, source_repo: Path) -> None:
        report = coverage_json({"src/app.py": measured([1], [4])})
        changes = [
            changed("tests/test_app.py", [1, 2]),
            changed("README.md", [1]),
            changed("pyproject.toml", [1]),
            changed("src/app.py", [4]),
            changed("src/gone.py", [1], status="deleted"),
            changed("blob.py", [1], binary=True),
        ]
        result = gates.diff_coverage(source_repo, changes, report)
        assert (result["covered"], result["total"], result["failures"]) == (0, 1, [])

    def test_a_changed_source_file_the_run_did_not_measure_is_coverage_missing(self, source_repo: Path) -> None:
        report = coverage_json({"src/other.py": measured([1], [])})
        result = gates.diff_coverage(source_repo, [changed("src/app.py", [4, 5])], report)
        assert result["failures"] and result["failures"][0].startswith("coverage-missing")
        assert "src/app.py" in result["failures"][0]

    def test_an_unmeasured_file_whose_changed_lines_hold_no_statement_is_fine(self, source_repo: Path) -> None:
        (source_repo / "src/app.py").write_text("# only a comment\n\n'''doc'''\n", encoding="utf-8")
        result = gates.diff_coverage(source_repo, [changed("src/app.py", [1, 2])], coverage_json({}))
        assert result["failures"] == []

    def test_an_unmeasured_file_that_does_not_parse_is_coverage_missing(self, source_repo: Path) -> None:
        (source_repo / "src/app.py").write_text("def broken(:\n", encoding="utf-8")
        result = gates.diff_coverage(source_repo, [changed("src/app.py", [1])], coverage_json({}))
        assert result["failures"][0].startswith("coverage-missing")

    def test_an_unmeasured_file_that_is_not_utf8_is_coverage_missing(self, source_repo: Path) -> None:
        (source_repo / "src/app.py").write_bytes(b"x = '\xff\xfe'\n")
        result = gates.diff_coverage(source_repo, [changed("src/app.py", [1])], coverage_json({}))
        assert result["failures"][0].startswith("coverage-missing") and "src/app.py" in result["failures"][0]

    def test_absolute_paths_in_the_report_are_matched(self, source_repo: Path) -> None:
        report = coverage_json({str(source_repo / "src/app.py"): measured([4], [])})
        assert gates.diff_coverage(source_repo, [changed("src/app.py", [4])], report)["covered"] == 1

    @pytest.mark.parametrize(
        "report",
        [
            [],
            {"files": {}},
            {"meta": {}, "files": {}},
            {"meta": {"branch_coverage": False}, "files": {}},
            {"meta": {"branch_coverage": True}},
            {"meta": {"branch_coverage": True}, "files": []},
            {"meta": {"branch_coverage": True}, "files": {"src/app.py": {"executed_lines": [1]}}},
            {"meta": {"branch_coverage": True}, "files": {"src/app.py": "x"}},
        ],
    )
    def test_a_report_without_branch_data_is_coverage_format(self, source_repo: Path, report: Any) -> None:
        result = gates.diff_coverage(source_repo, [changed("src/app.py", [4])], report)
        assert result["failures"] and result["failures"][0].startswith("coverage-format")
        assert (result["covered"], result["total"]) == (0, 0)

    def test_a_wrong_shaped_file_entry_is_checked_even_when_it_is_not_changed(self, source_repo: Path) -> None:
        report = coverage_json({"src/other.py": {"executed_lines": [1]}})
        result = gates.diff_coverage(source_repo, [], report)
        assert result["failures"][0].startswith("coverage-format")

    def test_a_renamed_file_is_read_under_its_new_name(self, source_repo: Path) -> None:
        report = coverage_json({"src/new.py": measured([4], [])})
        result = gates.diff_coverage(
            source_repo, [changed("src/new.py", [4], status="renamed", old_path="src/app.py")], report
        )
        assert result["covered"] == 1


# --- touched-function complexity ---------------------------------------------------------------------------------

SOURCE = """import os


@decorator
def outer(x):
    def inner(y):
        return y

    return inner(x)


class Box:
    def method(self):
        return 1

    async def later(self):
        return 2


lam = lambda: 0
"""


class TestFunctionExtents:
    def test_every_function_has_its_def_line_and_full_extent(self) -> None:
        extents = {item.name: item for item in gates.function_extents(SOURCE) or []}
        assert set(extents) == {"outer", "inner", "method", "later"}
        assert (extents["outer"].line, extents["outer"].start, extents["outer"].end) == (5, 4, 9)
        assert (extents["inner"].line, extents["inner"].start, extents["inner"].end) == (6, 6, 7)
        assert (extents["method"].start, extents["method"].end) == (13, 14)
        assert (extents["later"].start, extents["later"].end) == (16, 17)

    def test_a_syntax_error_is_none(self) -> None:
        assert gates.function_extents("def broken(:\n") is None

    def test_a_file_without_functions_has_none(self) -> None:
        assert gates.function_extents("x = 1\n") == []


def big_function(name: str = "big", branches: int = 12) -> str:
    body = "".join(f"    if x == {index}:\n        return {index}\n" for index in range(branches))
    return f"def {name}(x):\n{body}    return -1\n"


def complex_repo(tmp_path: Path) -> "tuple[Path, str]":
    repo = make_repo(
        tmp_path,
        {
            "src/legacy.py": big_function("legacy") + "\n\ndef small():\n    return 1\n",
            "src/clean.py": "def ok():\n    return 1\n",
        },
    )
    return repo, git(repo, "rev-parse", "HEAD")


class TestTouchedComplexity:
    def test_a_legacy_violation_the_change_does_not_touch_is_not_counted(self, tmp_path: Path) -> None:
        repo, base = complex_repo(tmp_path)
        text = (repo / "src/legacy.py").read_text(encoding="utf-8")
        (repo / "src/legacy.py").write_text(
            text.replace("def small():\n    return 1", "def small():\n    return 2"), encoding="utf-8"
        )
        result = gates.touched_complexity(repo, gates.changed_files(repo, base))
        assert (
            result["over_limit"] == [] and result["failures"] == [] and result["touched"] == 1 and result["max"] is None
        )

    def test_touching_the_complex_function_counts_it(self, tmp_path: Path) -> None:
        repo, base = complex_repo(tmp_path)
        text = (repo / "src/legacy.py").read_text(encoding="utf-8").replace("return 3", "return 33")
        (repo / "src/legacy.py").write_text(text, encoding="utf-8")
        result = gates.touched_complexity(repo, gates.changed_files(repo, base))
        assert [
            (item["file"], item["function"], item["line"], item["complexity"]) for item in result["over_limit"]
        ] == [("src/legacy.py", "legacy", 1, 13)]
        assert result["max"] == 13 and result["touched"] == 1

    def test_a_deletion_only_change_inside_a_function_touches_it(self, tmp_path: Path) -> None:
        repo, base = complex_repo(tmp_path)
        lines = (repo / "src/legacy.py").read_text(encoding="utf-8").splitlines(keepends=True)
        del lines[6:8]  # one whole `if` block in the middle of `legacy`
        (repo / "src/legacy.py").write_text("".join(lines), encoding="utf-8")
        changes = gates.changed_files(repo, base)
        assert changes[0].added == {} and changes[0].deletions
        result = gates.touched_complexity(repo, changes)
        assert [item["function"] for item in result["over_limit"]] == ["legacy"]

    def test_a_new_function_over_the_limit_is_counted_and_a_simple_one_is_not(self, tmp_path: Path) -> None:
        repo, base = complex_repo(tmp_path)
        (repo / "src/clean.py").write_text(
            "def ok():\n    return 1\n\n\n" + big_function("fresh", 11) + "\n\ndef easy():\n    return 2\n",
            encoding="utf-8",
        )
        result = gates.touched_complexity(repo, gates.changed_files(repo, base))
        assert [(item["function"], item["complexity"]) for item in result["over_limit"]] == [("fresh", 12)]
        assert result["touched"] == 2 and result["max"] == 12

    def test_a_function_at_exactly_the_limit_passes(self, tmp_path: Path) -> None:
        repo, base = complex_repo(tmp_path)
        (repo / "src/clean.py").write_text(big_function("edge", 9), encoding="utf-8")
        result = gates.touched_complexity(repo, gates.changed_files(repo, base))
        assert result["over_limit"] == [] and result["touched"] == 1

    def test_the_repository_config_cannot_raise_the_limit(self, tmp_path: Path) -> None:
        repo, base = complex_repo(tmp_path)
        (repo / "ruff.toml").write_text("[lint.mccabe]\nmax-complexity = 99\n", encoding="utf-8")
        (repo / "src/clean.py").write_text(big_function("fresh", 11), encoding="utf-8")
        result = gates.touched_complexity(repo, gates.changed_files(repo, base))
        assert [item["function"] for item in result["over_limit"]] == ["fresh"]

    def test_a_syntax_error_in_a_changed_file_is_a_failure(self, tmp_path: Path) -> None:
        repo, base = complex_repo(tmp_path)
        (repo / "src/clean.py").write_text("def broken(:\n", encoding="utf-8")
        result = gates.touched_complexity(repo, gates.changed_files(repo, base))
        assert result["failures"] and "src/clean.py" in result["failures"][0]

    def test_no_changed_python_files_is_an_empty_pass(self, tmp_path: Path) -> None:
        repo, base = complex_repo(tmp_path)
        (repo / "NOTES.md").write_text("hello\n", encoding="utf-8")
        assert gates.touched_complexity(repo, gates.changed_files(repo, base)) == {
            "touched": 0,
            "max": None,
            "over_limit": [],
            "failures": [],
        }

    def test_a_deleted_file_is_not_parsed(self, tmp_path: Path) -> None:
        repo, base = complex_repo(tmp_path)
        (repo / "src/clean.py").unlink()
        assert gates.touched_complexity(repo, gates.changed_files(repo, base))["failures"] == []

    def test_a_docstring_only_edit_is_not_a_complexity_increase(self, tmp_path: Path) -> None:
        repo, base = complex_repo(tmp_path)
        text = (repo / "src/legacy.py").read_text(encoding="utf-8")
        (repo / "src/legacy.py").write_text(
            text.replace("def legacy(x):\n", 'def legacy(x):\n    """Explain it."""\n'), encoding="utf-8"
        )
        result = gates.touched_complexity(repo, gates.changed_files(repo, base))
        assert result["over_limit"] == [] and result["touched"] == 0

    def test_only_the_given_own_paths_are_graded(self, tmp_path: Path) -> None:
        repo, base = complex_repo(tmp_path)
        legacy = repo / "src/legacy.py"
        legacy.write_text(legacy.read_text(encoding="utf-8").replace("return -1", "return -2"), encoding="utf-8")
        (repo / "src/clean.py").write_text("def ok():\n    return 2\n", encoding="utf-8")
        result = gates.touched_complexity(repo, gates.changed_files(repo, base), ["src/clean.py"])
        assert result["over_limit"] == [] and result["touched"] == 1 and result["max"] is None

    def test_a_malformed_output_names_no_path(self, tmp_path: Path) -> None:
        entry = worktree_entry(tmp_path)
        assert gates._wanted_paths(entry, None, {"outputs": ["app.py", {"root": "target"}]}, {}) == []

    def test_no_recorded_worktree_gives_no_own_paths(self, tmp_path: Path) -> None:
        assert gates._task_paths({"worktrees": []}, task_plan("T01"), tmp_path) == []

    def test_prose_lines_of_a_syntax_error_is_empty(self) -> None:
        assert gates.prose_lines("def broken(:\n") == set()

    def test_a_ruff_that_cannot_run_is_a_failure_not_a_pass(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo, base = complex_repo(tmp_path)
        (repo / "src/clean.py").write_text(big_function("fresh", 11), encoding="utf-8")
        monkeypatch.setattr(gates, "ruff_argv", lambda: ["definitely-not-a-tool"])
        result = gates.touched_complexity(repo, gates.changed_files(repo, base))
        assert result["failures"] and "complexity check could not run" in result["failures"][0]

    def test_ruff_output_that_is_not_json_is_a_failure(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        repo, base = complex_repo(tmp_path)
        (repo / "src/clean.py").write_text("def ok():\n    return 2\n", encoding="utf-8")
        monkeypatch.setattr(gates, "ruff_argv", lambda: [sys.executable, "-c", "print('nope')", "--"])
        result = gates.touched_complexity(repo, gates.changed_files(repo, base))
        assert result["failures"] and "not JSON" in result["failures"][0]


# --- the gate run --------------------------------------------------------------------------------------------

APP = "def f(x):\n    if x:\n        return 1\n    return 2\n"
APP_TEST = "from app import f\n\n\ndef test_f():\n    assert f(1) == 1\n    assert f(0) == 2\n"
OK = [sys.executable, "-c", "pass"]
PYTEST = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]
GATE_FILES = {
    ".gitignore": "__pycache__/\n.coverage\n",
    "AGENTS.md": "# Agents\n\n```bash\nuv run pytest -q\n```\n",
    "app.py": APP,
    "tests/test_app.py": APP_TEST,
    "NOTES.md": "notes\n",
}


def fake_pytest(tmp_path: Path, code: str) -> list[str]:
    """The argv of an executable named `pytest` (outside the repository) that runs `code` with the run's options."""
    program = tmp_path / "fakebin" / "pytest"
    program.parent.mkdir(exist_ok=True)
    program.write_text(f"#!{sys.executable}\nimport sys, pathlib\n{code}\n", encoding="utf-8")
    program.chmod(0o755)
    return [str(program)]


def ok_command(identity: str, kind: str) -> dict[str, Any]:
    return {"id": identity, "kind": kind, "argv": OK}


def fail_command(identity: str, kind: str, code: int = 3) -> dict[str, Any]:
    return {"id": identity, "kind": kind, "argv": [sys.executable, "-c", f"raise SystemExit({code})"]}


FULL_SET = [ok_command("lint", "lint"), ok_command("types", "types"), {"id": "tests", "kind": "tests", "argv": PYTEST}]


def start(project: Path, task: str = "T01") -> None:
    from workspace_operations import task_operation

    task_operation(project, "start", task, expected_revision=raw_state(project)["revision"])


@pytest.fixture
def gated(tmp_path: Path) -> "tuple[Path, Path]":
    """A project with approved commands (lint, types, real pytest) and T01 running; `repo` is a real repository."""
    repo = make_repo(tmp_path, GATE_FILES)
    project = make_project(tmp_path, repo)
    approve(project, FULL_SET)
    start(project)
    return project, repo


def work(repo: Path, *, covered: bool = True) -> None:
    """The worker's change: one new function, with a test that covers it unless `covered` is false."""
    (repo / "app.py").write_text(APP + "\n\ndef g(x):\n    return x + 1\n", encoding="utf-8")
    test = APP_TEST.replace("import f", "import f, g") + (
        "\n\ndef test_g():\n    assert g(1) == 2\n" if covered else ""
    )
    (repo / "tests/test_app.py").write_text(test, encoding="utf-8")


def run_gates(project: Path, task: str = "T01") -> dict[str, Any]:
    return workflow(project, "gate-run", {"task": task})


def notes(project: Path, task: str = "T01") -> str:
    return (project / "tasks" / f"{task}.md").read_text(encoding="utf-8")


class TestTestsArgv:
    def test_cov_dot_and_the_report_options_are_appended_when_the_argv_has_no_cov(self, tmp_path: Path) -> None:
        argv = gates.tests_argv(["uv", "run", "pytest", "-q"], tmp_path)
        assert argv[:4] == ["uv", "run", "pytest", "-q"]
        assert argv[4:] == [
            "--cov=.",
            "--cov-branch",
            "--cov-fail-under=0",
            f"--cov-report=json:{tmp_path}/coverage.json",
            f"--junitxml={tmp_path}/junit.xml",
        ]

    @pytest.mark.parametrize("given", ["--cov=src", "--cov", "--cov=src/a,src/b"])
    def test_an_approved_cov_option_is_kept_and_not_doubled(self, tmp_path: Path, given: str) -> None:
        argv = gates.tests_argv(["pytest", given], tmp_path)
        assert [item for item in argv if item.startswith("--cov") and "-" not in item[5:6]] == [given]
        assert "--cov=." not in argv and "--cov-branch" in argv

    def test_the_options_go_before_a_double_dash_that_follows_pytest(self, tmp_path: Path) -> None:
        argv = gates.tests_argv(["pytest", "-q", "--", "tests/a.py"], tmp_path)
        assert argv.index("--cov=.") < argv.index("--") < argv.index("tests/a.py")
        assert argv[-1] == "tests/a.py"

    def test_a_double_dash_before_pytest_is_not_the_separator(self, tmp_path: Path) -> None:
        argv = gates.tests_argv(["uv", "run", "--", "pytest", "-q"], tmp_path)
        assert argv[-1].startswith("--junitxml=") and argv.index("--") < argv.index("pytest")

    def test_python_dash_m_pytest_is_found(self, tmp_path: Path) -> None:
        argv = gates.tests_argv(["python", "-m", "pytest", "--", "x"], tmp_path)
        assert argv.index("--cov=.") < argv.index("--")

    def test_the_zero_floor_goes_after_the_approved_args_and_before_the_separator(self, tmp_path: Path) -> None:
        argv = gates.tests_argv(["pytest", "--cov-fail-under=100", "--", "t.py"], tmp_path)
        assert argv.index("--cov-fail-under=100") < argv.index("--cov-fail-under=0") < argv.index("--")

    def test_an_addopts_cov_scope_is_kept_and_not_widened(self, tmp_path: Path) -> None:
        (tmp_path / "pyproject.toml").write_text('[tool.pytest.ini_options]\naddopts = "--cov=src"\n', encoding="utf-8")
        argv = gates.tests_argv(["pytest", "-q"], tmp_path, tmp_path)
        assert "--cov=." not in argv and "--cov-branch" in argv

    def test_an_addopts_without_cov_still_gets_cov_dot(self, tmp_path: Path) -> None:
        (tmp_path / "pyproject.toml").write_text('[tool.pytest.ini_options]\naddopts = "-q"\n', encoding="utf-8")
        assert "--cov=." in gates.tests_argv(["pytest"], tmp_path, tmp_path)

    def test_addopts_is_read_before_a_double_dash_separator(self, tmp_path: Path) -> None:
        (tmp_path / "pyproject.toml").write_text('[tool.pytest.ini_options]\naddopts = "--cov=src"\n', encoding="utf-8")
        argv = gates.tests_argv(["pytest", "--", "tests/a.py"], tmp_path, tmp_path)
        assert "--cov=." not in argv and argv[-1] == "tests/a.py"

    def test_a_malformed_addopts_is_left_to_the_floor_read(self, tmp_path: Path) -> None:
        (tmp_path / "pyproject.toml").write_text("[tool.pytest.ini_options]\naddopts = 3\n", encoding="utf-8")
        assert "--cov=." in gates.tests_argv(["pytest"], tmp_path, tmp_path)


class TestDurationsJournal:
    def test_the_finish_passes_when_the_run_journal_holds_ms(self, gated: "tuple[Path, Path]") -> None:
        project, repo = gated
        work(repo)
        result = run_gates(project)
        journal = json.loads((project / ".operations" / "gates-t01-1.json").read_text(encoding="utf-8"))
        assert all(type(item["ms"]) is int for item in journal["attempts"])
        finish(project, record=result["evidence"][0])
        assert raw_state(project)["tasks"][0]["status"] == "DONE"


class TestGateRun:
    def test_a_clean_change_passes_and_leaves_a_record_a_finding_and_evidence(self, gated: "tuple[Path, Path]") -> None:
        project, repo = gated
        work(repo)
        result = run_gates(project)
        assert result["passed"] is True and result["failures"] == [], result["failures"]
        assert result["run"] == "gates-t01-1" and result["task"] == "T01"
        assert [(item["id"], item["passed"]) for item in result["gates"]] == [
            ("lint", True),
            ("types", True),
            ("tests", True),
        ]
        assert result["tests"]["cases"] == 2 and result["diff_coverage"]["percent"] == 100.0
        assert result["complexity"]["over_limit"] == [] and result["scan"]["findings"] == []
        record_path = project / "observability" / "T01.json"
        record = json.loads(record_path.read_text(encoding="utf-8"))
        assert gates.observe.validate_record(record) == []
        assert result["record_sha256"] == gates.hashlib.sha256(record_path.read_bytes()).hexdigest()
        assert record["head_tree"] == tree(repo, raw_state(project)["gates"]["base_commit"]) == result["head_tree"]
        assert record["base_commit"] == raw_state(project)["gates"]["base_commit"] and record["run"] == "gates-t01-1"
        assert {item["path"] for item in record["files"]} == {"app.py", "tests/test_app.py"}
        assert "gates-t01-1" in notes(project)
        assert f"head_tree={result['head_tree']} run=gates-t01-1 record_sha256={result['record_sha256']}" in notes(
            project
        )
        assert len(result["evidence"]) == 3 and all(item.startswith("ev-") for item in result["evidence"])
        evidence = (project / "evidence.md").read_text(encoding="utf-8")
        assert "--cov=." in evidence and "--cov-branch" in evidence and "--junitxml=" in evidence
        assert not (project / ".gates-scratch" / "gates-t01-1").exists()
        assert not (project / ".operations" / "gates-t01.lock").exists()
        assert lib.validate_project(project).errors == []

    def test_a_rerun_takes_a_fresh_verify_id_and_never_replays(self, gated: "tuple[Path, Path]") -> None:
        project, repo = gated
        work(repo)
        first = run_gates(project)
        second = run_gates(project)
        assert (first["run"], second["run"]) == ("gates-t01-1", "gates-t01-2")
        assert (project / ".operations" / "gates-t01-1.json").is_file() and (
            project / ".operations" / "gates-t01-2.json"
        ).is_file()
        assert set(first["evidence"]).isdisjoint(second["evidence"])
        assert "gates-t01-1" in notes(project) and "gates-t01-2" in notes(project)
        assert run_gates(project)["run"] == "gates-t01-3"

    def test_the_run_does_not_hold_the_project_lock_while_commands_run(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path, GATE_FILES)
        project = make_project(tmp_path, repo)
        lock = project / ".project.lock"
        # Commands run in parallel and each evidence entry takes the project lock briefly, so the probe
        # fails only when the lock is held for its whole window, as a run that held it would.
        probe = {
            "id": "probe",
            "kind": "lint",
            "argv": [
                sys.executable,
                "-c",
                "import os, sys, time\n"
                f"lock = {str(lock)!r}\n"
                "held = 0\n"
                "for _ in range(50):\n"
                "    held += 1 if os.path.exists(lock) else 0\n"
                "    time.sleep(0.01)\n"
                "sys.exit(7 if held == 50 else 0)\n",
            ],
        }
        approve(project, [probe, ok_command("types", "types"), {"id": "tests", "kind": "tests", "argv": PYTEST}])
        start(project)
        work(repo)
        result = run_gates(project)
        assert result["gates"][0]["passed"] is True
        # The control: with the lock directory present the very same probe exits 7, so the assertion can fail.
        lock.mkdir()
        try:
            held = subprocess.run(probe["argv"], check=False)
        finally:
            lock.rmdir()
        assert held.returncode == 7

    def test_the_run_holds_a_per_task_lock_for_its_whole_duration(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path, GATE_FILES)
        project = make_project(tmp_path, repo)
        lock = project / ".operations" / "gates-t01.lock"
        probe = {
            "id": "probe",
            "kind": "lint",
            "argv": [sys.executable, "-c", f"import os, sys; sys.exit(0 if os.path.isdir({str(lock)!r}) else 9)"],
        }
        approve(project, [probe, ok_command("types", "types"), {"id": "tests", "kind": "tests", "argv": PYTEST}])
        start(project)
        work(repo)
        assert run_gates(project)["gates"][0]["passed"] is True

    def test_a_concurrent_run_for_the_same_task_is_refused(self, gated: "tuple[Path, Path]") -> None:
        project, repo = gated
        work(repo)
        (project / ".operations").mkdir(exist_ok=True)
        with lib.DirectoryLock(project / ".operations" / "gates-t01.lock"):
            with pytest.raises(lib.WorkspaceConflict, match="lock"):
                gates.gates_run(project, {"task": "T01"}, lock_timeout=0.2)

    def test_a_failing_gate_fails_the_run_but_the_record_and_finding_are_still_written(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path, GATE_FILES)
        project = make_project(tmp_path, repo)
        approve(
            project,
            [
                fail_command("lint", "lint"),
                ok_command("types", "types"),
                {"id": "tests", "kind": "tests", "argv": PYTEST},
            ],
        )
        start(project)
        work(repo)
        result = run_gates(project)
        assert result["passed"] is False
        assert any(item.startswith("gate-failed: lint") and "exit 3" in item for item in result["failures"])
        assert [(item["id"], item["passed"]) for item in result["gates"]] == [
            ("lint", False),
            ("types", True),
            ("tests", True),
        ]
        assert (project / "observability" / "T01.json").is_file() and "gates-t01-1" in notes(project)

    def test_a_gate_that_cannot_launch_fails_the_run_and_the_others_still_run(self, tmp_path: Path) -> None:
        # Commands run in parallel, so a launch error cannot stop the ones already running.
        repo = make_repo(tmp_path, GATE_FILES)
        project = make_project(tmp_path, repo)
        missing = {"id": "lint", "kind": "lint", "argv": ["definitely-not-installed-tool", "check"]}
        approve(project, [missing, ok_command("types", "types"), {"id": "tests", "kind": "tests", "argv": PYTEST}])
        start(project)
        result = run_gates(project)
        assert result["passed"] is False
        assert any(item.startswith("gate-failed: lint") for item in result["failures"])
        assert [(item["id"], item["passed"]) for item in result["gates"]] == [
            ("lint", False),
            ("types", True),
            ("tests", True),
        ]
        assert not any(item.startswith("gate-not-run") for item in result["failures"])

    def test_a_tests_command_that_exits_zero_but_ran_nothing_fails(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path, GATE_FILES)
        project = make_project(tmp_path, repo)
        idle = {"id": "tests", "kind": "tests", "argv": fake_pytest(tmp_path, "pass")}
        approve(project, [ok_command("lint", "lint"), ok_command("types", "types"), idle])
        start(project)
        work(repo)
        failures = run_gates(project)["failures"]
        assert any("junit report that is missing or not XML" in item for item in failures), failures
        assert any(item.startswith("coverage-format") for item in failures), failures

    def test_a_junit_report_with_no_cases_fails(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path, GATE_FILES)
        project = make_project(tmp_path, repo)
        writer = (
            "[(pathlib.Path(a.split('=', 1)[1]).write_text('<testsuites><testsuite tests=\"0\"/></testsuites>') "
            "if a.startswith('--junitxml=') else None) for a in sys.argv]"
        )
        empty = {"id": "tests", "kind": "tests", "argv": fake_pytest(tmp_path, writer)}
        approve(project, [ok_command("lint", "lint"), ok_command("types", "types"), empty])
        start(project)
        failures = run_gates(project)["failures"]
        assert any("ran 0 test cases" in item for item in failures), failures

    def test_a_bypass_in_the_diff_fails_the_run_and_is_in_the_record(self, gated: "tuple[Path, Path]") -> None:
        project, repo = gated
        work(repo)
        (repo / "app.py").write_text(
            (repo / "app.py").read_text(encoding="utf-8") + "z = 1  # noqa\n", encoding="utf-8"
        )
        result = run_gates(project)
        assert result["passed"] is False
        assert any(item.startswith("bypass-added: app.py:") and "noqa" in item for item in result["failures"])
        record = json.loads((project / "observability" / "T01.json").read_text(encoding="utf-8"))
        assert [item["detail"] for item in record["scan"]["findings"]] == ["noqa"]

    def test_a_lowered_threshold_in_the_diff_fails_the_run(self, gated: "tuple[Path, Path]") -> None:
        project, repo = gated
        (repo / "pyproject.toml").write_text("[tool.coverage.report]\nfail_under = 100\n", encoding="utf-8")
        base = commit_all(repo, "add config")
        state = raw_state(project)
        state["gates"]["base_commit"] = base
        write_state(project, state)
        work(repo)
        (repo / "pyproject.toml").write_text("[tool.coverage.report]\nfail_under = 50\n", encoding="utf-8")
        failures = run_gates(project)["failures"]
        assert any(item.startswith("floor-lowered: pyproject.toml") for item in failures), failures

    def test_diff_coverage_below_the_floor_fails(self, gated: "tuple[Path, Path]") -> None:
        project, repo = gated
        work(repo, covered=False)
        result = run_gates(project)
        assert result["diff_coverage"]["percent"] < 90
        assert any(item.startswith("gate-failed: diff coverage") and "below 90" in item for item in result["failures"])

    def test_a_changed_file_outside_the_cov_directory_is_coverage_missing(self, tmp_path: Path) -> None:
        repo = make_repo(
            tmp_path,
            {
                **GATE_FILES,
                "pkg/__init__.py": "",
                "pkg/mod.py": "def h(x):\n    if x:\n        return 1\n    return 0\n",
                "tests/test_pkg.py": (
                    "from pkg.mod import h\n\n\ndef test_h():\n    assert h(1) == 1\n    assert h(0) == 0\n"
                ),
            },
        )
        project = make_project(tmp_path, repo)
        narrow = {"id": "tests", "kind": "tests", "argv": [*PYTEST, "--cov=pkg"]}
        approve(project, [ok_command("lint", "lint"), ok_command("types", "types"), narrow])
        start(project)
        work(repo)
        failures = run_gates(project)["failures"]
        assert any(item.startswith("coverage-missing") and "app.py" in item for item in failures), failures

    def test_complexity_over_the_limit_in_a_touched_function_fails(self, gated: "tuple[Path, Path]") -> None:
        project, repo = gated
        work(repo)
        (repo / "app.py").write_text(
            (repo / "app.py").read_text(encoding="utf-8") + "\n\n" + big_function("big", 11), encoding="utf-8"
        )
        (repo / "tests/test_app.py").write_text(
            (repo / "tests/test_app.py").read_text(encoding="utf-8")
            + "\n\ndef test_big():\n    from app import big\n\n"
            + "    assert [big(i) for i in range(12)] == [*range(11), -1]\n",
            encoding="utf-8",
        )
        result = run_gates(project)
        assert any(item.startswith("gate-failed: complexity 12") and "big" in item for item in result["failures"]), (
            result["failures"]
        )
        assert result["complexity"]["max"] == 12

    def test_complexity_grades_only_the_task_own_changes(self, gated: "tuple[Path, Path]") -> None:
        project, repo = gated
        work(repo)
        (repo / "tests/test_other.py").write_text(
            big_function("other", 11)
            + "\n\ndef test_other():\n    assert [other(i) for i in range(12)] == [*range(11), -1]\n",
            encoding="utf-8",
        )
        result = run_gates(project)
        assert result["passed"] is True, result["failures"]

    def test_a_fully_covered_change_finishes_when_addopts_names_the_scope(self, tmp_path: Path) -> None:
        repo = make_repo(
            tmp_path,
            {
                **GATE_FILES,
                "pyproject.toml": (
                    '[tool.pytest.ini_options]\naddopts = "--cov=app"\n\n[tool.coverage.report]\nfail_under = 100\n'
                ),
                "uncovered.py": "def never():\n    return 1\n",
            },
        )
        project = make_project(tmp_path, repo)
        approve(project, FULL_SET)
        start(project)
        work(repo)
        result = run_gates(project)
        assert result["passed"] is True, result["failures"]

    def test_the_commands_run_in_the_target_repository(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        repo = make_repo(tmp_path, GATE_FILES)
        project = make_project(tmp_path, repo)
        # The test process runs elsewhere, so a command that ignored `cwd` would write its file here.
        other = tmp_path / "other"
        other.mkdir()
        monkeypatch.chdir(other)
        probe = {
            "id": "probe",
            "kind": "lint",
            "argv": [sys.executable, "-c", "import pathlib; pathlib.Path('ran-here.txt').write_text('x')"],
        }
        approve(project, [probe, ok_command("types", "types"), {"id": "tests", "kind": "tests", "argv": PYTEST}])
        start(project)
        work(repo)
        run_gates(project)
        assert (repo / "ran-here.txt").is_file() and not (other / "ran-here.txt").exists()
        assert not any(project.glob("ran-here.txt"))

    def test_with_everything_waived_the_run_is_scan_only_and_still_writes_the_finding(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path, GATE_FILES)
        project = make_project(tmp_path, repo)
        waive(project, ["lint", "types", "tests"])
        start(project)
        work(repo)
        result = run_gates(project)
        assert result["passed"] is True and result["gates"] == [] and result["evidence"] == []
        journal = json.loads((project / ".operations" / "gates-t01-1.json").read_text(encoding="utf-8"))
        assert journal["kind"] == "scan" and "gates-t01-1" in notes(project)
        assert (project / "observability" / "T01.json").is_file()
        (repo / "app.py").write_text(
            (repo / "app.py").read_text(encoding="utf-8") + "z = 1  # noqa\n", encoding="utf-8"
        )
        again = run_gates(project)
        assert again["run"] == "gates-t01-2" and again["passed"] is False

    def test_a_waived_tests_kind_leaves_coverage_unmeasured_without_failing(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path, GATE_FILES)
        project = make_project(tmp_path, repo)
        approve(project, [ok_command("lint", "lint")])
        waive(project, ["types", "tests"])
        start(project)
        work(repo)
        result = run_gates(project)
        assert result["passed"] is True and result["diff_coverage"]["note"] == "waived"

    def test_no_repository_waiver_needs_no_run(self, tmp_path: Path) -> None:
        project = make_project(tmp_path)
        set_worktrees(project, [])
        waive(project, ["no-repository"])
        start(project)
        result = run_gates(project)
        assert result["passed"] is True and "no-repository" in result["skipped"]
        assert not (project / "observability").exists()

    @pytest.mark.parametrize(
        ("prepare", "message"),
        [
            ("none", "gates-not-approved: this project has no enabled gates"),
            ("unapproved", "gates-not-approved: no approved gate commands"),
            ("lint-only", r"gates-not-approved: no approved command or waiver for kind\(s\) types, tests"),
            ("source", "gates-source-changed: AGENTS.md"),
            ("not-running", "task T01 is TODO"),
        ],
    )
    def test_a_run_is_refused_without_a_sound_approval(self, tmp_path: Path, prepare: str, message: str) -> None:
        repo = make_repo(tmp_path, GATE_FILES)
        project = make_project(tmp_path, repo, gates_field=gates_object() if prepare == "unapproved" else None)
        if prepare == "lint-only":
            approve(project, [ok_command("lint", "lint")])
        if prepare == "not-running":
            approve(project, FULL_SET)
        if prepare == "source":
            approve(project, FULL_SET)
            (repo / "AGENTS.md").write_text("# Agents\n\n```bash\nuv run pytest -q --other\n```\n", encoding="utf-8")
        if prepare != "not-running":
            start(project)
        with pytest.raises(WorkspaceError, match=message):
            run_gates(project)
        assert not (project / "observability").exists()

    def test_an_unknown_task_and_a_bad_request_are_refused(self, gated: "tuple[Path, Path]") -> None:
        project, _ = gated
        with pytest.raises(WorkspaceError, match="unknown task: T99"):
            run_gates(project, "T99")
        with pytest.raises(WorkspaceError, match="missing required field"):
            workflow(project, "gate-run", {})
        with pytest.raises(WorkspaceError, match="unknown field"):
            workflow(project, "gate-run", {"task": "T01", "extra": 1})

    def test_a_disabled_gates_object_refuses_the_run(self, gated: "tuple[Path, Path]") -> None:
        project, _ = gated
        state = raw_state(project)
        state["gates"]["enabled"] = False
        write_state(project, state)
        with pytest.raises(WorkspaceError, match="no enabled gates"):
            run_gates(project)


# --- the finish gate: every commit path -----------------------------------------------------------------------

REMEDY = (
    "start the task, run `research-project workflow <project-dir> gate-run -` with "
    '{"task": "T01", "scope": "full"}, then finish'
)


def evidence_anchor(project: Path, task: str = "T01") -> "tuple[str, dict[str, Any]]":
    record = str(lib.record_evidence_result(project, task, OK).record_id)
    return record, {"root": "workspace", "path": "evidence.md", "anchor": f"evidence-{record}"}


def revision_of(project: Path) -> int:
    return int(raw_state(project)["revision"])


def finish(project: Path, task: str = "T01", **extra: Any) -> dict[str, Any]:
    from workspace_operations import task_operation

    record = extra.pop("record", None) or evidence_anchor(project, task)[0]
    return task_operation(
        project, "finish", task, expected_revision=revision_of(project), evidence_record_ids=[record], **extra
    )


def refused_text(call: Any) -> str:
    with pytest.raises(WorkspaceError) as caught:
        call()
    return str(caught.value)


def snapshot_files(project: Path) -> "dict[str, bytes]":
    return {name: data for name, data in tree_files(project).items() if not name.startswith(".operations")}


BRANCHY = "def f(x):\n    y = 0\n    if x:\n        y = 1\n    return y\n"
BRANCHY_TEST = "from app import f\n\n\ndef test_f():\n    assert f(1) == 1\n"
LINE_GAP = "def f(x):\n    if x:\n        return 1\n    return 2\n"
FLOOR_100 = "[tool.coverage.report]\nfail_under = 100\n"
FLOOR_READ_LABEL = ", floor read at the command's directory"
FLOOR_READ_ROOT_LABEL = ", floor read at the repository root"
FLOOR_READ_NESTED_LABEL = ", floor read at the command's directory and member"
DIRECTORY_APP = "def f(x):\n    if x:\n        return 1\n    return 2\n"
DIRECTORY_TEST = (
    "import sys\n"
    "from pathlib import Path\n\n"
    "sys.path.insert(0, str(Path(__file__).parents[1]))\n\n"
    "from app import f\n\n\n"
    "def test_f():\n"
    "    assert f(1) == 1\n"
)
UV_DIRECTORY_SHIM = '''\
"""A stand-in for `uv run --directory <dir>`: chdir into the named directory, then run pytest."""
import os
import subprocess
import sys

arguments = sys.argv[1:]
if arguments and arguments[0] == "run":
    arguments = arguments[1:]
directory = "."
if arguments[:1] in (["--directory"], ["-C"]):
    directory, arguments = arguments[1], arguments[2:]
elif arguments and arguments[0].startswith("--directory="):
    directory, arguments = arguments[0].split("=", 1)[1], arguments[1:]
elif arguments and arguments[0].startswith("-C"):
    directory, arguments = arguments[0][2:], arguments[1:]
done = subprocess.run([sys.executable, "-m", *arguments], cwd=os.path.join(os.getcwd(), directory))
raise SystemExit(done.returncode)
'''


def uv_directory_shim(tmp_path: Path) -> Path:
    """A `uv` stand-in on the scratch root, so an approved `--directory` command runs without a real uv project."""
    shim = tmp_path / "bin" / "uv"
    shim.parent.mkdir()
    shim.write_text(f"#!{sys.executable}\n{UV_DIRECTORY_SHIM}", encoding="utf-8")
    shim.chmod(0o755)
    return shim


def directory_floor_project(
    tmp_path: Path, argv: "list[str]", member_floor: "dict[str, str] | None" = None
) -> "tuple[Path, Path]":
    """A gated project with a `member/` project, a higher floor there, and its own tests; T01 is running."""
    repo = make_repo(
        tmp_path,
        {
            ".gitignore": "__pycache__/\n.coverage\n.pytest_cache/\n",
            "AGENTS.md": "# Agents\n\n```bash\nuv run pytest -q\n```\n",
            ".coveragerc": "[report]\nfail_under = 50\n",
            **(member_floor or {"member/.coveragerc": "[report]\nfail_under = 100\n"}),
            "member/app.py": DIRECTORY_APP,
            "member/tests/test_app.py": DIRECTORY_TEST,
        },
    )
    project = make_project(tmp_path, repo)
    approve(
        project,
        [
            ok_command("lint", "lint"),
            ok_command("types", "types"),
            {"id": "tests", "kind": "tests", "argv": argv},
        ],
    )
    start(project)
    return project, repo


def directory_work(repo: Path) -> None:
    """The worker's change inside `member/`: a new function and its test, both covered."""
    (repo / "member/app.py").write_text(DIRECTORY_APP + "\n\ndef g():\n    return 3\n", encoding="utf-8")
    (repo / "member/tests/test_app.py").write_text(
        DIRECTORY_TEST.replace("import f", "import f, g") + "\n\ndef test_g():\n    assert g() == 3\n",
        encoding="utf-8",
    )


def floor_project(tmp_path: Path, files: "dict[str, str]", argv: "list[str] | None" = None) -> "tuple[Path, Path]":
    """A gated project whose repository holds `files` plus the gate files; T01 is running."""
    repo = make_repo(tmp_path, {**GATE_FILES, **files})
    project = make_project(tmp_path, repo)
    approve(
        project,
        [
            ok_command("lint", "lint"),
            ok_command("types", "types"),
            {"id": "tests", "kind": "tests", "argv": argv or PYTEST},
        ],
    )
    start(project)
    return project, repo


class TestGateRunLineFloor:
    @pytest.mark.parametrize(
        ("variable", "value", "files"),
        [
            ("PYTEST_ADDOPTS", "--cov-fail-under=100", {}),
            ("COVERAGE_RCFILE", "rc.ini", {"rc.ini": "[report]\nfail_under = 100\n"}),
        ],
    )
    def test_a_floor_from_the_environment_does_not_reach_a_full_gate_run(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, variable: str, value: str, files: "dict[str, str]"
    ) -> None:
        """The recorded command runs with the allowlist, so a variable of the caller's shell is not its floor."""
        monkeypatch.setenv(variable, value)
        project, repo = floor_project(tmp_path, {"app.py": LINE_GAP, **files})
        (repo / "other.py").write_text("def h():\n    return 1\n", encoding="utf-8")
        (repo / "tests/test_app.py").write_text(
            "from app import f\nfrom other import h\n\n\ndef test_f():\n    assert f(1) == 1\n    assert h() == 1\n",
            encoding="utf-8",
        )
        result = run_gates(project)
        assert result["passed"] is True, result["failures"]
        assert not any("below the repository floor" in item for item in result["failures"]), result["failures"]
        assert not any(item.startswith("coverage-missing") for item in result["failures"]), result["failures"]

    def test_a_floor_of_100_passes_when_every_line_is_covered_and_one_branch_is_not(self, tmp_path: Path) -> None:
        project, repo = floor_project(
            tmp_path, {"pyproject.toml": FLOOR_100, "app.py": BRANCHY, "tests/test_app.py": BRANCHY_TEST}
        )
        work_app = (repo / "app.py").read_text(encoding="utf-8")
        (repo / "app.py").write_text(work_app + "\n\ndef g(x):\n    return x + 1\n", encoding="utf-8")
        (repo / "tests/test_app.py").write_text(
            BRANCHY_TEST.replace("import f", "import f, g") + "\n\ndef test_g():\n    assert g(1) == 2\n",
            encoding="utf-8",
        )
        result = run_gates(project)
        assert result["passed"] is True and result["failures"] == [], result["failures"]
        assert result["diff_coverage"]["percent"] >= 90.0
        evidence = (project / "evidence.md").read_text(encoding="utf-8")
        assert "--cov-branch" in evidence and "--cov-fail-under=0" in evidence

    def test_one_uncovered_line_below_the_floor_fails_with_the_line_message(self, tmp_path: Path) -> None:
        project, repo = floor_project(tmp_path, {"pyproject.toml": FLOOR_100, "app.py": LINE_GAP})
        (repo / "other.py").write_text("def h():\n    return 1\n", encoding="utf-8")
        (repo / "tests/test_app.py").write_text(
            "from app import f\nfrom other import h\n\n\ndef test_f():\n    assert f(1) == 1\n    assert h() == 1\n",
            encoding="utf-8",
        )
        result = run_gates(project)
        assert result["passed"] is False
        assert any(
            item.startswith("gate-failed: line coverage")
            and "below the repository floor 100" in item
            and FLOOR_READ_ROOT_LABEL in item
            for item in result["failures"]
        ), result["failures"]

    def test_a_repository_with_no_floor_is_never_failed_on_coverage(self, tmp_path: Path) -> None:
        project, repo = floor_project(tmp_path, {"app.py": LINE_GAP})
        (repo / "other.py").write_text("def h():\n    return 1\n", encoding="utf-8")
        (repo / "tests/test_app.py").write_text(
            "from app import f\nfrom other import h\n\n\ndef test_f():\n    assert f(1) == 1\n    assert h() == 1\n",
            encoding="utf-8",
        )
        result = run_gates(project)
        assert result["passed"] is True and result["failures"] == [], result["failures"]

    def test_an_approved_zero_floor_does_not_lower_the_repository_floor(self, tmp_path: Path) -> None:
        project, repo = floor_project(
            tmp_path, {"pyproject.toml": FLOOR_100, "app.py": LINE_GAP}, [*PYTEST, "--cov-fail-under=0"]
        )
        (repo / "other.py").write_text("def h():\n    return 1\n", encoding="utf-8")
        (repo / "tests/test_app.py").write_text(
            "from app import f\nfrom other import h\n\n\ndef test_f():\n    assert f(1) == 1\n    assert h() == 1\n",
            encoding="utf-8",
        )
        result = run_gates(project)
        assert result["passed"] is False
        assert any("below the repository floor 100" in item for item in result["failures"]), result["failures"]

    @pytest.mark.parametrize(
        "member_floor",
        [
            {"member/.coveragerc": "[report]\nfail_under = 100\n"},
            {"member/pytest.ini": "[pytest]\naddopts = --cov-fail-under=100\n"},
        ],
        ids=["coveragerc", "addopts"],
    )
    def test_directory_end_to_end_maps_its_report_keys_and_its_member_floor(
        self, tmp_path: Path, member_floor: "dict[str, str]"
    ) -> None:
        shim = uv_directory_shim(tmp_path)
        command = [str(shim), "run", "--directory", "member", "pytest", "-q", "-p", "no:cacheprovider"]
        project, repo = directory_floor_project(tmp_path, command, member_floor)
        directory_work(repo)
        result = run_gates(project)
        assert result["tests"]["cases"] == 2
        assert result["diff_coverage"]["total"] > 0 and result["diff_coverage"]["percent"] == 100.0, result[
            "diff_coverage"
        ]
        assert not any(item.startswith("coverage-missing") for item in result["failures"]), result["failures"]
        assert result["passed"] is False
        assert any(
            item.startswith("gate-failed: line coverage")
            and "below the repository floor 100" in item
            and FLOOR_READ_LABEL in item
            for item in result["failures"]
        ), result["failures"]

    def test_root_relative_end_to_end_reads_the_root_floor_alone(self, tmp_path: Path) -> None:
        argv = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]
        project, repo = directory_floor_project(tmp_path, argv)
        directory_work(repo)
        result = run_gates(project)
        assert result["passed"] is True, result["failures"]
        assert result["diff_coverage"]["total"] > 0
        assert not any("below the repository floor 100" in item for item in result["failures"])
        # A passing run alone cannot tell an applied floor from none: the root's own 50 is what this
        # command is judged against, and it is the read that must answer.
        assert gates.repo_fail_under(repo, argv) == 50.0


@pytest.fixture(autouse=True)
def _clean_ambient_options(monkeypatch: pytest.MonkeyPatch) -> None:
    """The floor reader and the gate runs see the environment: a developer's own options must not leak in."""
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    monkeypatch.delenv("COVERAGE_RCFILE", raising=False)


def write_files(repo: Path, files: "dict[str, str]") -> None:
    for name, text in files.items():
        (repo / name).write_text(text, encoding="utf-8")


def write_member_floors(tmp_path: Path, root: float, member: float) -> None:
    """A repository whose root and `member/` directory each hold a `.coveragerc` floor."""
    (tmp_path / "member").mkdir()
    for name, floor in ((".coveragerc", root), ("member/.coveragerc", member)):
        write_files(tmp_path, {name: f"[report]\nfail_under = {floor:g}\n"})


class TestRepoFailUnder:
    @pytest.mark.parametrize(
        ("name", "text"),
        [
            (".coveragerc", "[report]\nfail_under = 90\n"),
            ("setup.cfg", "[coverage:report]\nfail_under = 90\n"),
            ("tox.ini", "[coverage:report]\nfail_under = 90\n"),
            ("pyproject.toml", "[tool.coverage.report]\nfail_under = 90\n"),
            ("pyproject.toml", "[tool.pytest.ini_options]\naddopts = '-q --cov-fail-under=90'\n"),
            ("pyproject.toml", "[tool.pytest]\naddopts = ['-q', '--cov-fail-under=90']\n"),
            ("pyproject.toml", "[tool.pytest]\naddopts = ['-q --cov-fail-under 90']\n"),
            ("pytest.toml", "[pytest]\naddopts = '--cov-fail-under=90'\n"),
            (".pytest.toml", "[pytest]\naddopts = '--cov-fail-under=90'\n"),
            ("pytest.ini", "[pytest]\naddopts = -q\n  --cov-fail-under=90\n"),
            (".pytest.ini", "[pytest]\naddopts = --cov-fail-under=90\n"),
            (".coveragerc.toml", "[report]\nfail_under = 90\n"),
            (".coveragerc.toml", "[tool.coverage.report]\nfail_under = 90\n"),
            ("tox.ini", "[pytest]\naddopts = --cov-fail-under 90\n"),
            ("setup.cfg", "[tool:pytest]\naddopts = --cov-fail-under=90\n"),
        ],
    )
    def test_every_place_a_floor_can_live_is_read(self, tmp_path: Path, name: str, text: str) -> None:
        write_files(tmp_path, {name: text})
        assert gates.repo_fail_under(tmp_path, ["pytest"]) == 90.0

    def test_no_floor_anywhere_is_none(self, tmp_path: Path) -> None:
        write_files(tmp_path, {"pyproject.toml": "[tool.pytest.ini_options]\naddopts = '-q'\n", "tox.ini": "[tox]\n"})
        assert gates.repo_fail_under(tmp_path, ["pytest", "-q"]) is None
        assert gates.repo_fail_under(tmp_path / "missing", ["pytest"]) is None

    def test_a_fail_under_under_another_tools_table_is_ignored(self, tmp_path: Path) -> None:
        write_files(
            tmp_path, {"pyproject.toml": "[tool.other]\nfail_under = 100\n[tool.other.report]\nfail_under = 100\n"}
        )
        assert gates.repo_fail_under(tmp_path, ["pytest"]) is None

    def test_the_maximum_of_every_file_and_the_argv_wins(self, tmp_path: Path) -> None:
        write_files(
            tmp_path, {".coveragerc": "[report]\nfail_under = 80\n", "tox.ini": "[coverage:report]\nfail_under = 95\n"}
        )
        assert gates.repo_fail_under(tmp_path, ["pytest"]) == 95.0
        assert gates.repo_fail_under(tmp_path, ["pytest", "--cov-fail-under=99"]) == 99.0
        assert gates.repo_fail_under(tmp_path, ["pytest", "--cov-fail-under", "50"]) == 95.0
        assert gates.repo_fail_under(tmp_path, ["pytest", "--cov-fail-under=0"]) == 95.0

    def test_an_approved_floor_alone_is_a_floor_and_zero_is_a_floor_of_zero(self, tmp_path: Path) -> None:
        assert gates.repo_fail_under(tmp_path, ["pytest", "--cov-fail-under=0"]) == 0.0
        assert gates.repo_fail_under(tmp_path, [sys.executable, "-m", "pytest", "--cov-fail-under", "85.5"]) == 85.5

    def test_the_interpreters_own_dash_c_is_not_a_pytest_config(self, tmp_path: Path) -> None:
        assert gates.repo_fail_under(tmp_path, [sys.executable, "-c", "pass", "pytest"]) is None

    def test_options_after_a_double_dash_are_files_not_options(self, tmp_path: Path) -> None:
        assert gates.repo_fail_under(tmp_path, ["pytest", "--", "-c", "--cov-fail-under=abc"]) is None

    @pytest.mark.parametrize(
        "option",
        [
            ["-o", "addopts=--cov-fail-under=91"],
            ["-oaddopts=--cov-fail-under=91"],
            ["--override-ini", "addopts=--cov-fail-under=91"],
            ["--override-ini=addopts=--cov-fail-under=91"],
        ],
    )
    def test_an_override_of_addopts_is_followed(self, tmp_path: Path, option: "list[str]") -> None:
        assert gates.repo_fail_under(tmp_path, ["pytest", *option]) == 91.0

    def test_an_override_of_another_key_is_skipped(self, tmp_path: Path) -> None:
        assert gates.repo_fail_under(tmp_path, ["pytest", "-o", "log_level=INFO", "-o", "novalue"]) is None

    @pytest.mark.parametrize(
        "option", [["-c", "ci/p.ini"], ["-cci/p.ini"], ["--config-file", "ci/p.ini"], ["--config-file=ci/p.ini"]]
    )
    def test_a_named_pytest_config_is_read(self, tmp_path: Path, option: "list[str]") -> None:
        (tmp_path / "ci").mkdir()
        write_files(tmp_path, {"ci/p.ini": "[pytest]\naddopts = --cov-fail-under=92\n"})
        assert gates.repo_fail_under(tmp_path, ["pytest", *option]) == 92.0

    @pytest.mark.parametrize(
        ("name", "text"),
        [
            ("ci/pyproject.toml", "[tool.pytest]\naddopts = '--cov-fail-under=92'\n"),
            ("ci/p.toml", "[tool.pytest.ini_options]\naddopts = '--cov-fail-under=92'\n"),
            ("ci/p.toml", "[tool.pytest]\naddopts = '--cov-fail-under=92'\n"),
            ("ci/pytest.toml", "[pytest]\naddopts = '--cov-fail-under=92'\n"),
            ("ci/.pytest.toml", "[pytest]\naddopts = '--cov-fail-under=92'\n"),
            ("ci/setup.cfg", "[tool:pytest]\naddopts = --cov-fail-under=92\n"),
        ],
    )
    def test_the_table_of_a_named_config_follows_its_name(self, tmp_path: Path, name: str, text: str) -> None:
        (tmp_path / "ci").mkdir()
        write_files(tmp_path, {name: text})
        assert gates.repo_fail_under(tmp_path, ["pytest", "-c", name]) == 92.0

    @pytest.mark.parametrize(
        ("name", "text"),
        [
            ("ci/p.toml", "[pytest]\naddopts = '--cov-fail-under=92'\n"),
            ("ci/pytest.toml", "[tool.pytest]\naddopts = '--cov-fail-under=92'\n"),
        ],
    )
    def test_the_other_tables_of_a_named_config_are_not_read(self, tmp_path: Path, name: str, text: str) -> None:
        (tmp_path / "ci").mkdir()
        write_files(tmp_path, {name: text})
        assert gates.repo_fail_under(tmp_path, ["pytest", "-c", name]) is None

    @pytest.mark.parametrize(
        ("name", "text"),
        [
            ("ci/c.toml", "[report]\nfail_under = 93\n"),
            ("ci/c.toml", "[tool.coverage.report]\nfail_under = 93\n"),
            ("ci/.coveragerc.toml", "[tool.coverage.report]\nfail_under = 93\n"),
            ("ci/pyproject.toml", "[tool.coverage.report]\nfail_under = 93\n"),
            ("ci/setup.cfg", "[coverage:report]\nfail_under = 93\n"),
            ("ci/tox.ini", "[coverage:report]\nfail_under = 93\n"),
            ("ci/cov.ini", "[report]\nfail_under = 93\n"),
        ],
    )
    def test_a_named_coverage_config_is_read(self, tmp_path: Path, name: str, text: str) -> None:
        (tmp_path / "ci").mkdir()
        write_files(tmp_path, {name: text})
        assert gates.repo_fail_under(tmp_path, ["pytest", "--cov-config", name]) == 93.0
        assert gates.repo_fail_under(tmp_path, ["pytest", f"--cov-config={name}"]) == 93.0

    def test_pyproject_keeps_only_the_prefixed_coverage_table(self, tmp_path: Path) -> None:
        write_files(tmp_path, {"pyproject.toml": "[report]\nfail_under = 99\n"})
        assert gates.repo_fail_under(tmp_path, ["pytest"]) is None

    @pytest.mark.parametrize(
        ("name", "text"),
        [
            (".coveragerc", "[coverage:report]\nfail_under = 90\n"),
            (".coveragerc.toml", "[tool.coverage.report]\nfail_under = 90\n"),
        ],
    )
    def test_a_default_own_coverage_file_reads_both_spellings(self, tmp_path: Path, name: str, text: str) -> None:
        write_files(tmp_path, {name: text})
        assert gates.repo_fail_under(tmp_path, ["pytest"]) == 90.0

    @pytest.mark.parametrize(
        ("name", "text"),
        [
            ("setup.cfg", "[report]\nfail_under = 99\n"),
            ("tox.ini", "[report]\nfail_under = 99\n"),
            ("pyproject.toml", "[report]\nfail_under = 99\n"),
        ],
    )
    def test_a_probed_coverage_file_reads_only_the_prefixed_spelling(
        self, tmp_path: Path, name: str, text: str
    ) -> None:
        write_files(tmp_path, {name: text})
        assert gates.repo_fail_under(tmp_path, ["pytest"]) is None

    @pytest.mark.parametrize(
        ("name", "text"),
        [
            ("ci/pyproject.toml", "[report]\nfail_under = 93\n"),
            ("ci/setup.cfg", "[report]\nfail_under = 93\n"),
            ("ci/tox.ini", "[report]\nfail_under = 93\n"),
            ("ci/cov.ini", "[coverage:report]\nfail_under = 93\n"),
            ("ci/rc", "[coverage:report]\nfail_under = 93\n"),
        ],
    )
    def test_a_named_coverage_file_is_its_own_and_reads_both_spellings(
        self, tmp_path: Path, name: str, text: str
    ) -> None:
        (tmp_path / "ci").mkdir()
        write_files(tmp_path, {name: text})
        assert gates.repo_fail_under(tmp_path, ["pytest", "--cov-config", name]) == 93.0

    def test_coverage_rcfile_of_the_environment_is_ignored(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The command never inherits COVERAGE_RCFILE, so its file is not a floor the gate can judge."""
        write_files(
            tmp_path, {"rc.cfg": "[coverage:report]\nfail_under = 95\n", "p.toml": "[report]\nfail_under = 96\n"}
        )
        monkeypatch.setenv("COVERAGE_RCFILE", "rc.cfg")
        assert gates.repo_fail_under(tmp_path, ["pytest"]) is None
        monkeypatch.setenv("COVERAGE_RCFILE", "p.toml")
        assert gates.repo_fail_under(tmp_path, ["pytest"]) is None

    @pytest.mark.parametrize(
        "files",
        [
            {"pytest.ini": "[pytest]\naddopts = --cov-config=ci/c.ini\n"},
            {"pytest.ini": "[pytest]\naddopts = --cov-config ci/c.ini\n"},
            {"pyproject.toml": "[tool.pytest]\naddopts = ['-q', '--cov-config=ci/c.ini']\n"},
        ],
    )
    def test_a_cov_config_carried_in_config_addopts_is_followed(self, tmp_path: Path, files: "dict[str, str]") -> None:
        (tmp_path / "ci").mkdir()
        write_files(tmp_path, {**files, "ci/c.ini": "[report]\nfail_under = 93\n"})
        assert gates.repo_fail_under(tmp_path, ["pytest"]) == 93.0

    def test_a_cov_config_carried_in_an_override_of_addopts_is_followed(self, tmp_path: Path) -> None:
        (tmp_path / "ci").mkdir()
        write_files(tmp_path, {"ci/c.ini": "[report]\nfail_under = 93\n"})
        argv = ["pytest", "-o", "addopts=--cov-config=ci/c.ini"]
        assert gates.repo_fail_under(tmp_path, argv) == 93.0

    def test_a_cov_config_carried_in_pytest_addopts_is_ignored(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """pytest in the recorded command never sees PYTEST_ADDOPTS, so its --cov-config is not opened."""
        (tmp_path / "ci").mkdir()
        write_files(tmp_path, {"ci/c.ini": "[report]\nfail_under = 93\n"})
        monkeypatch.setenv("PYTEST_ADDOPTS", "-q --cov-config=ci/c.ini")
        assert gates.repo_fail_under(tmp_path, ["pytest"]) is None
        monkeypatch.setenv("PYTEST_ADDOPTS", "--cov-config=ci/gone.ini")
        assert gates.repo_fail_under(tmp_path, ["pytest"]) is None

    def test_a_config_file_and_an_override_in_pytest_addopts_are_ignored(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A -c or -o in PYTEST_ADDOPTS would not reach the recorded command, so neither is followed."""
        (tmp_path / "ci").mkdir()
        write_files(tmp_path, {"ci/p.ini": "[pytest]\naddopts = --cov-fail-under=92\n"})
        monkeypatch.setenv("PYTEST_ADDOPTS", "-c ci/p.ini")
        assert gates.repo_fail_under(tmp_path, ["pytest"]) is None
        monkeypatch.setenv("PYTEST_ADDOPTS", "-o addopts=--cov-fail-under=91")
        assert gates.repo_fail_under(tmp_path, ["pytest"]) is None

    def test_a_dash_c_inside_config_addopts_is_not_followed(self, tmp_path: Path) -> None:
        """pytest has picked its config file before it expands the file's addopts, so a `-c` there does nothing."""
        write_files(tmp_path, {"pytest.ini": "[pytest]\naddopts = -c gone.ini -o addopts=--cov-fail-under=99\n"})
        assert gates.repo_fail_under(tmp_path, ["pytest"]) is None

    @pytest.mark.parametrize("name", ["ci/p.cfg", "ci/setup.cfg", "ci/p.ini"])
    def test_any_cfg_given_to_dash_c_reads_the_tool_pytest_section(self, tmp_path: Path, name: str) -> None:
        (tmp_path / "ci").mkdir()
        section = "pytest" if name.endswith(".ini") else "tool:pytest"
        write_files(tmp_path, {name: f"[{section}]\naddopts = --cov-fail-under=92\n"})
        assert gates.repo_fail_under(tmp_path, ["pytest", "-c", name]) == 92.0

    def test_a_cfg_given_to_dash_c_does_not_read_a_plain_pytest_section(self, tmp_path: Path) -> None:
        (tmp_path / "ci").mkdir()
        write_files(tmp_path, {"ci/p.cfg": "[pytest]\naddopts = --cov-fail-under=92\n"})
        assert gates.repo_fail_under(tmp_path, ["pytest", "-c", "ci/p.cfg"]) is None

    @pytest.mark.parametrize(
        "argv",
        [["pytest", "--cov-config=ci/c.ini"], ["pytest", "-o", "addopts=--cov-config=ci/c.ini"]],
    )
    def test_a_cov_config_of_the_command_is_read(self, tmp_path: Path, argv: "list[str]") -> None:
        (tmp_path / "ci").mkdir()
        write_files(tmp_path, {"ci/c.ini": "[report]\nfail_under = 93\n"})
        assert gates.repo_fail_under(tmp_path, argv) == 93.0

    def test_coverage_rcfile_of_the_environment_is_ignored_beside_the_default_cov_config_name(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """pytest-cov's own default is `.coveragerc`, and COVERAGE_RCFILE is not inherited besides it."""
        write_files(tmp_path, {"rc.ini": "[report]\nfail_under = 95\n"})
        monkeypatch.setenv("COVERAGE_RCFILE", "rc.ini")
        assert gates.repo_fail_under(tmp_path, ["pytest", "--cov-config=.coveragerc"]) is None

    def test_an_empty_argument_never_matches_an_option_with_no_short_name(self) -> None:
        assert gates._option_values([""], "", "--cov-fail-under") == []
        assert gates._option_values(["", "7"], "", "--cov-fail-under") == []
        assert gates._option_values(["-c", "x"], "-c", "--config-file") == ["x"]

    def test_pytest_addopts_of_the_environment_is_ignored(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Even malformed values are ignored: the command never receives the variable, so it cannot fail on it."""
        for value in ("-q --cov-fail-under=94", "--cov-fail-under=abc", "'--cov-fail-under=1", ""):
            monkeypatch.setenv("PYTEST_ADDOPTS", value)
            assert gates.repo_fail_under(tmp_path, ["pytest"]) is None

    @pytest.mark.parametrize(
        ("name", "text"),
        [
            ("ci/rc", "[report]\nfail_under = 95\n"),
            ("ci/c.toml", "[report]\nfail_under = 95\n"),
            ("ci/c.toml", "[tool.coverage.report]\nfail_under = 95\n"),
            ("ci/pyproject.toml", "[tool.coverage.report]\nfail_under = 95\n"),
        ],
    )
    def test_coverage_rcfile_of_the_environment_is_ignored_whatever_its_shape(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, text: str
    ) -> None:
        (tmp_path / "ci").mkdir()
        write_files(tmp_path, {name: text})
        monkeypatch.setenv("COVERAGE_RCFILE", name)
        assert gates.repo_fail_under(tmp_path, ["pytest"]) is None

    def test_a_missing_or_broken_coverage_rcfile_is_not_opened(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The command would not open it either, so an absent or malformed file is not a gate failure."""
        monkeypatch.setenv("COVERAGE_RCFILE", "gone.toml")
        assert gates.repo_fail_under(tmp_path, ["pytest"]) is None
        write_files(tmp_path, {"bad.toml": "[report\n"})
        monkeypatch.setenv("COVERAGE_RCFILE", "bad.toml")
        assert gates.repo_fail_under(tmp_path, ["pytest"]) is None

    @pytest.mark.parametrize(
        "option", [["-c", "gone.ini"], ["--cov-config", "gone.ini"], ["-c"], ["--cov-config"], ["--cov-fail-under"]]
    )
    def test_a_missing_named_file_or_value_fails_closed(self, tmp_path: Path, option: "list[str]") -> None:
        with pytest.raises(ValueError):
            gates.repo_fail_under(tmp_path, ["pytest", *option])

    @pytest.mark.parametrize(
        ("name", "text"),
        [
            ("pyproject.toml", "[tool.coverage.report\n"),
            ("pytest.toml", "[pytest\n"),
            ("tox.ini", "no section header\n"),
            (".coveragerc", "[report]\nfail_under = 1\nfail_under = 2\n"),
            ("pyproject.toml", "[tool.coverage.report]\nfail_under = true\n"),
            ("pyproject.toml", "[tool.coverage.report]\nfail_under = 101\n"),
            ("pyproject.toml", "[tool.coverage.report]\nfail_under = -1\n"),
            ("pyproject.toml", "[tool.coverage.report]\nfail_under = 'high'\n"),
            ("pyproject.toml", "[tool.coverage.report]\nfail_under = [1]\n"),
            ("pyproject.toml", "[tool.coverage.report]\nfail_under = nan\n"),
            (".coveragerc", "[report]\nfail_under = abc\n"),
            ("pyproject.toml", "[tool.pytest]\naddopts = 5\n"),
            ("pyproject.toml", "[tool.pytest]\naddopts = ['-q', 5]\n"),
            ("pytest.ini", "[pytest]\naddopts = --cov-fail-under=abc\n"),
            ("pytest.ini", "[pytest]\naddopts = '--cov-fail-under=1\n"),
        ],
    )
    def test_an_unreadable_config_or_a_bad_value_fails_closed(self, tmp_path: Path, name: str, text: str) -> None:
        write_files(tmp_path, {name: text})
        with pytest.raises(ValueError):
            gates.repo_fail_under(tmp_path, ["pytest"])

    def test_a_bad_floor_in_the_argv_fails_closed(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="not a number"):
            gates.repo_fail_under(tmp_path, ["pytest", "--cov-fail-under=abc"])

    def test_a_file_that_cannot_be_decoded_or_read_fails_closed(self, tmp_path: Path) -> None:
        (tmp_path / "pyproject.toml").write_bytes(b"\xff\xfe")
        with pytest.raises(ValueError, match="cannot be read"):
            gates.repo_fail_under(tmp_path, ["pytest"])
        (tmp_path / "pyproject.toml").unlink()
        (tmp_path / "pyproject.toml").mkdir()
        with pytest.raises(ValueError, match="cannot be read"):
            gates.repo_fail_under(tmp_path, ["pytest"])

    def test_a_table_that_is_not_a_table_is_empty(self, tmp_path: Path) -> None:
        write_files(tmp_path, {"pyproject.toml": "[tool]\ncoverage = 1\n[tool.pytest]\nini_options = 2\n"})
        assert gates.repo_fail_under(tmp_path, ["pytest"]) is None
        write_files(tmp_path, {"pyproject.toml": "tool = 3\n"})
        assert gates.repo_fail_under(tmp_path, ["pytest"]) is None

    def test_a_members_own_floor_is_enforced_beside_a_lower_root_floor(self, tmp_path: Path) -> None:
        write_member_floors(tmp_path, root=80, member=95)
        assert gates.repo_fail_under(tmp_path, ["pytest", "--directory", "member"]) == 95.0
        assert gates.repo_fail_under(tmp_path, ["pytest", "-C", "member"]) == 95.0

    def test_a_members_own_addopts_floor_is_enforced(self, tmp_path: Path) -> None:
        (tmp_path / "member").mkdir()
        write_files(
            tmp_path,
            {
                ".coveragerc": "[report]\nfail_under = 80\n",
                "member/pytest.ini": "[pytest]\naddopts = -q --cov-fail-under=94\n",
            },
        )
        assert gates.repo_fail_under(tmp_path, ["pytest", "--directory=member"]) == 94.0

    def test_a_root_relative_command_reads_the_root_floor_alone(self, tmp_path: Path) -> None:
        write_member_floors(tmp_path, root=90, member=99)
        assert gates.repo_fail_under(tmp_path, ["pytest"]) == 90.0
        assert gates.repo_fail_under(tmp_path, ["pytest", "--directory", "member"]) == 99.0

    def test_a_member_floor_below_the_root_governs_the_members_command(self, tmp_path: Path) -> None:
        """Member policy is the member owner's choice: a 50 is not raised to the root's 85."""
        write_member_floors(tmp_path, root=85, member=50)
        assert gates.repo_fail_under(tmp_path, ["pytest", "--directory", "member"]) == 50.0

    def test_a_member_floor_above_the_root_governs_the_members_command(self, tmp_path: Path) -> None:
        write_member_floors(tmp_path, root=85, member=92)
        assert gates.repo_fail_under(tmp_path, ["pytest", "--directory", "member"]) == 92.0

    def test_the_root_command_reads_the_root_floor_alone(self, tmp_path: Path) -> None:
        write_member_floors(tmp_path, root=85, member=50)
        assert gates.repo_fail_under(tmp_path, ["pytest"]) == 85.0

    def test_a_member_with_a_pytest_table_and_no_coverage_table_has_no_floor(self, tmp_path: Path) -> None:
        """Investment's shape: its own pytest table governs, and it declares no coverage floor."""
        write_member_floors(tmp_path, root=85, member=50)
        (tmp_path / "member/.coveragerc").unlink()
        write_files(
            tmp_path,
            {"member/pyproject.toml": "[tool.pytest.ini_options]\ntestpaths = ['tests']\n"},
        )
        assert gates.repo_fail_under(tmp_path, ["pytest", "--directory", "member"]) is None

    def test_a_member_with_nothing_inherits_the_root_addopts_but_not_its_coverage_floor(self, tmp_path: Path) -> None:
        """pytest searches upward for its config; coverage reads at the command's own directory only."""
        (tmp_path / "member").mkdir()
        write_files(
            tmp_path,
            {
                ".coveragerc": "[report]\nfail_under = 85\n",
                "pytest.ini": "[pytest]\naddopts = --cov=src\n",
            },
        )
        argv = ["pytest", "--directory", "member"]
        assert gates._cov_named(argv, tmp_path) is True
        assert gates.repo_fail_under(tmp_path, argv) is None

    def test_a_bare_pyproject_toml_declares_nothing_and_the_root_coverage_floor_is_not_read(
        self, tmp_path: Path
    ) -> None:
        (tmp_path / "member").mkdir()
        write_files(
            tmp_path,
            {
                ".coveragerc": "[report]\nfail_under = 85\n",
                "member/pyproject.toml": "[project]\nname = 'member'\n",
            },
        )
        assert gates.repo_fail_under(tmp_path, ["pytest", "--directory", "member"]) is None

    def test_a_nested_command_reads_its_own_coverage_and_the_members_pytest_config(self, tmp_path: Path) -> None:
        """The command's directory is `member/sub`; the nearest pytest config is `member`; the root is not read."""
        (tmp_path / "member" / "sub").mkdir(parents=True)
        write_files(
            tmp_path,
            {
                ".coveragerc": "[report]\nfail_under = 99\n",
                "member/pytest.ini": "[pytest]\naddopts = --cov-fail-under=94\n",
                "member/sub/.coveragerc": "[report]\nfail_under = 80\n",
            },
        )
        assert gates.repo_fail_under(tmp_path, ["pytest", "--directory", "member/sub"]) == 94.0

    def test_a_member_relative_report_key_is_mapped_through_the_commands_prefix(self, tmp_path: Path) -> None:
        report = {"files": {"src/x.py": {"executed_lines": [1]}}}
        measured = gates._measured_entries(tmp_path, report, "investment")
        assert set(measured) == {"src/x.py", "investment/src/x.py"}

    def test_an_absolute_directory_reads_the_root(self, tmp_path: Path) -> None:
        write_member_floors(tmp_path, root=90, member=99)
        assert gates.repo_fail_under(tmp_path, ["pytest", "--directory", "/tmp/outside"]) == 90.0

    def test_an_escaping_directory_is_not_read(self, tmp_path: Path) -> None:
        """The path is replaced by the root, so the escaping directory's own 99 floor never reaches the read."""
        repo = tmp_path / "repo"
        repo.mkdir()
        write_member_floors(repo, root=90, member=99)
        (tmp_path / "outside").mkdir()
        write_files(tmp_path, {"outside/.coveragerc": "[report]\nfail_under = 99\n"})
        assert gates.repo_fail_under(repo, ["pytest", "--directory", "../outside"]) == 90.0

    def test_a_directory_that_leaves_the_repository_through_an_inner_parent_is_not_read(self, tmp_path: Path) -> None:
        """`member/../../outside` passes the prefix cleaning, so the resolved path must be checked against the root."""
        repo = tmp_path / "repo"
        repo.mkdir()
        write_member_floors(repo, root=90, member=99)
        (tmp_path / "outside").mkdir()
        write_files(tmp_path, {"outside/.coveragerc": "[report]\nfail_under = 99\n"})
        assert gates.repo_fail_under(repo, ["pytest", "--directory", "member/../../outside"]) == 90.0

    def test_a_named_coverage_config_is_opened_at_the_members_directory_alone(self, tmp_path: Path) -> None:
        """The command names its own file, which the root does not hold: opening it there fails closed."""
        (tmp_path / "member" / "ci").mkdir(parents=True)
        write_files(tmp_path, {"member/ci/c.ini": "[report]\nfail_under = 93\n"})
        argv = ["pytest", "--directory", "member", "--cov-config", "ci/c.ini"]
        assert gates.repo_fail_under(tmp_path, argv) == 93.0

    def test_a_named_pytest_config_is_opened_at_the_members_directory_alone(self, tmp_path: Path) -> None:
        (tmp_path / "member" / "ci").mkdir(parents=True)
        write_files(tmp_path, {"member/ci/p.ini": "[pytest]\naddopts = --cov-fail-under=92\n"})
        assert gates.repo_fail_under(tmp_path, ["pytest", "--directory", "member", "-c", "ci/p.ini"]) == 92.0

    def test_a_cov_config_in_an_override_of_addopts_is_opened_at_the_member_alone(self, tmp_path: Path) -> None:
        """An `-o addopts=...` name is the command's own, so the root never opens a member's file."""
        (tmp_path / "member" / "ci").mkdir(parents=True)
        write_files(
            tmp_path,
            {
                "member/.coveragerc": "[report]\nfail_under = 80\n",
                "member/ci/c.ini": "[report]\nfail_under = 93\n",
            },
        )
        argv = ["pytest", "--directory", "member", "-o", "addopts=--cov-config=ci/c.ini"]
        assert gates.repo_fail_under(tmp_path, argv) == 93.0
        write_files(tmp_path, {"member/ci/c.ini": "[report]\n"})
        assert gates.repo_fail_under(tmp_path, argv) == 80.0

    def test_an_override_of_addopts_under_a_directory_keeps_its_floor(self, tmp_path: Path) -> None:
        write_member_floors(tmp_path, root=80, member=90)
        argv = ["pytest", "--directory", "member", "-o", "addopts=--cov-fail-under=91"]
        assert gates.repo_fail_under(tmp_path, argv) == 91.0

    def test_pytest_addopts_names_are_not_opened_at_either_base(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """PYTEST_ADDOPTS does not reach the command, so its names are not opened at the member or the root."""
        (tmp_path / "member" / "ci").mkdir(parents=True)
        write_files(tmp_path, {"member/ci/c.ini": "[report]\nfail_under = 93\n"})
        monkeypatch.setenv("PYTEST_ADDOPTS", "--cov-config=ci/c.ini")
        assert gates.repo_fail_under(tmp_path, ["pytest", "--directory", "member"]) is None

    def test_a_pytest_config_in_pytest_addopts_is_not_opened(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A -c in PYTEST_ADDOPTS would not reach the command, so no base opens that file."""
        (tmp_path / "member" / "ci").mkdir(parents=True)
        write_files(tmp_path, {"member/ci/p.ini": "[pytest]\naddopts = --cov-fail-under=92\n"})
        monkeypatch.setenv("PYTEST_ADDOPTS", "-c ci/p.ini")
        assert gates.repo_fail_under(tmp_path, ["pytest", "--directory", "member"]) is None

    def test_a_cov_config_of_a_members_own_addopts_is_opened_at_the_member(self, tmp_path: Path) -> None:
        (tmp_path / "member" / "ci").mkdir(parents=True)
        write_files(
            tmp_path,
            {
                "member/pytest.ini": "[pytest]\naddopts = --cov-config=ci/c.ini\n",
                "member/ci/c.ini": "[report]\nfail_under = 93\n",
            },
        )
        assert gates.repo_fail_under(tmp_path, ["pytest", "--directory", "member"]) == 93.0

    def test_a_cov_config_named_at_the_member_is_read(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The member's own addopts names the file; a COVERAGE_RCFILE in the shell changes nothing."""
        (tmp_path / "member" / "ci").mkdir(parents=True)
        write_files(
            tmp_path,
            {
                "stale.ini": "[report]\nfail_under = 99\n",
                "member/pytest.ini": "[pytest]\naddopts = --cov-config=ci/c.ini\n",
                "member/ci/c.ini": "[report]\nfail_under = 93\n",
            },
        )
        monkeypatch.setenv("COVERAGE_RCFILE", "stale.ini")
        assert gates.repo_fail_under(tmp_path, ["pytest", "--directory", "member"]) == 93.0

    def test_a_coverage_rcfile_only_in_the_members_directory_is_not_read(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """COVERAGE_RCFILE is not inherited, so it is not opened at the member either."""
        (tmp_path / "member").mkdir()
        write_files(tmp_path, {"member/rc.ini": "[report]\nfail_under = 96\n"})
        monkeypatch.setenv("COVERAGE_RCFILE", "rc.ini")
        assert gates.repo_fail_under(tmp_path, ["pytest", "--directory", "member"]) is None

    def test_a_coverage_rcfile_is_not_opened_at_the_root_either(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The variable is not inherited, so neither the root's file nor the member's is read."""
        (tmp_path / "member").mkdir()
        write_files(
            tmp_path,
            {"rc.ini": "[report]\nfail_under = 70\n", "member/rc.ini": "[report]\nfail_under = 96\n"},
        )
        monkeypatch.setenv("COVERAGE_RCFILE", "rc.ini")
        assert gates.repo_fail_under(tmp_path, ["pytest", "--directory", "member"]) is None

    def test_a_default_cov_config_name_opens_no_missing_file(self, tmp_path: Path) -> None:
        """`--cov-config=.coveragerc` is no name at all, so the command's directory default is read."""
        (tmp_path / "member").mkdir()
        write_files(tmp_path, {"member/.coveragerc": "[report]\nfail_under = 80\n"})
        argv = ["pytest", "--directory", "member", "--cov-config=.coveragerc"]
        assert gates.repo_fail_under(tmp_path, argv) == 80.0

    def test_a_cov_config_of_root_addopts_is_opened_at_the_commands_directory(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The root addopts names the file, but coverage resolves the name at the command's cwd."""
        (tmp_path / "member" / "ci").mkdir(parents=True)
        write_files(
            tmp_path,
            {
                "member/ci/c.ini": "[report]\nfail_under = 93\n",
                "stale.ini": "[report]\nfail_under = 99\n",
                "pytest.ini": "[pytest]\naddopts = --cov-config=ci/c.ini\n",
            },
        )
        monkeypatch.setenv("COVERAGE_RCFILE", "stale.ini")
        assert gates.repo_fail_under(tmp_path, ["pytest", "--directory", "member"]) == 93.0

    def test_a_root_addopts_floor_still_applies_when_the_member_declares_only_coverage(self, tmp_path: Path) -> None:
        """The member's .coveragerc governs coverage; the inherited root addopts floor is a second floor."""
        (tmp_path / "member").mkdir()
        write_files(
            tmp_path,
            {
                "pytest.ini": "[pytest]\naddopts = --cov-fail-under=100\n",
                "member/.coveragerc": "[report]\nfail_under = 80\n",
            },
        )
        assert gates.repo_fail_under(tmp_path, ["pytest", "--directory", "member"]) == 100.0

    @pytest.mark.parametrize("member_text", ["", "[pytest]\n", "# comment only\n"])
    def test_an_empty_member_pytest_ini_is_the_base_and_excludes_the_root_addopts_floor(
        self, tmp_path: Path, member_text: str
    ) -> None:
        """E1: an empty member pytest.ini stops the search, so only the member coverage floor (80) applies."""
        (tmp_path / "member").mkdir()
        write_files(
            tmp_path,
            {
                "pytest.ini": "[pytest]\naddopts = --cov-fail-under=90\n",
                ".coveragerc": "[report]\nfail_under = 85\n",
                "member/pytest.ini": member_text,
                "member/.coveragerc": "[report]\nfail_under = 80\n",
            },
        )
        assert gates.repo_fail_under(tmp_path, ["pytest", "--directory", "member"]) == 80.0

    def test_a_missing_member_config_file_does_not_declare(self, tmp_path: Path) -> None:
        """G missing cells: no member file, so the root addopts floor (90) applies."""
        (tmp_path / "member").mkdir()
        write_files(tmp_path, {"pytest.ini": "[pytest]\naddopts = --cov-fail-under=90\n"})
        assert gates.repo_fail_under(tmp_path, ["pytest", "--directory", "member"]) == 90.0

    @pytest.mark.parametrize(
        ("name", "declares"),
        [
            ("pyproject.toml", False),
            ("pytest.toml", False),
            (".pytest.toml", False),
            ("pytest.ini", True),
            (".pytest.ini", True),
            ("tox.ini", False),
            ("setup.cfg", False),
        ],
    )
    def test_a_zero_byte_member_config_file_declares_by_presence_only_for_ini_files(
        self, tmp_path: Path, name: str, declares: bool
    ) -> None:
        """G zero-byte cells: only pytest.ini/.pytest.ini declare by file presence."""
        (tmp_path / "member").mkdir()
        write_files(
            tmp_path,
            {"pytest.ini": "[pytest]\naddopts = --cov-fail-under=90\n", f"member/{name}": ""},
        )
        expected = None if declares else 90.0
        assert gates.repo_fail_under(tmp_path, ["pytest", "--directory", "member"]) == expected

    @pytest.mark.parametrize(
        ("name", "text"),
        [
            ("pyproject.toml", "[tool.pytest]\n"),
            ("pyproject.toml", "[tool.pytest.ini_options]\n"),
            ("pytest.toml", "[pytest]\n"),
            (".pytest.toml", "[pytest]\n"),
            ("pytest.ini", "[pytest]\n"),
            (".pytest.ini", "[pytest]\n"),
            ("tox.ini", "[pytest]\n"),
            ("setup.cfg", "[tool:pytest]\n"),
        ],
    )
    def test_an_empty_section_member_config_file_declares(self, tmp_path: Path, name: str, text: str) -> None:
        """G empty-section cells (plus both pyproject spellings): the member is the base, root floor excluded."""
        (tmp_path / "member").mkdir()
        write_files(
            tmp_path,
            {"pytest.ini": "[pytest]\naddopts = --cov-fail-under=90\n", f"member/{name}": text},
        )
        assert gates.repo_fail_under(tmp_path, ["pytest", "--directory", "member"]) is None

    @pytest.mark.parametrize(
        ("name", "text"),
        [
            ("pyproject.toml", "[tool.pytest\n"),
            ("pytest.toml", "[pytest\n"),
            (".pytest.toml", "[pytest\n"),
            ("pytest.ini", "no section header\n"),
            (".pytest.ini", "no section header\n"),
            ("tox.ini", "no section header\n"),
            ("setup.cfg", "no section header\n"),
        ],
    )
    def test_a_member_config_file_that_cannot_be_parsed_fails_closed(
        self, tmp_path: Path, name: str, text: str
    ) -> None:
        """G parse-error cells: presence is never claimed for a file that does not parse."""
        (tmp_path / "member").mkdir()
        write_files(tmp_path, {"pytest.ini": "[pytest]\naddopts = --cov-fail-under=90\n", f"member/{name}": text})
        with pytest.raises(ValueError, match="cannot be parsed"):
            gates.repo_fail_under(tmp_path, ["pytest", "--directory", "member"])

    @pytest.mark.parametrize(
        ("name", "text", "expected"),
        [
            ("tox.ini", "[tox]\n", 90.0),
            ("pyproject.toml", "[tool]\npytest = 2\n", 90.0),
            ("pyproject.toml", "tool = 3\n", 90.0),
            ("pyproject.toml", "[tool.pytest]\nini_options = 2\n", None),
        ],
    )
    def test_member_config_table_shapes_and_their_floors(
        self, tmp_path: Path, name: str, text: str, expected: "float | None"
    ) -> None:
        """Wrong-shape tables declare nothing (root floor 90); a present [tool.pytest] declares but has no floor."""
        (tmp_path / "member").mkdir()
        write_files(
            tmp_path,
            {"pytest.ini": "[pytest]\naddopts = --cov-fail-under=90\n", f"member/{name}": text},
        )
        assert gates.repo_fail_under(tmp_path, ["pytest", "--directory", "member"]) == expected

    def test_any_declaring_member_file_wins_over_a_bare_pyproject_toml(self, tmp_path: Path) -> None:
        """M1: bare pyproject.toml plus an empty pytest.ini makes the member the base."""
        (tmp_path / "member").mkdir()
        write_files(
            tmp_path,
            {
                "pytest.ini": "[pytest]\naddopts = --cov-fail-under=90\n",
                "member/pyproject.toml": "[project]\nname = 'member'\n",
                "member/pytest.ini": "",
            },
        )
        assert gates.repo_fail_under(tmp_path, ["pytest", "--directory", "member"]) is None

    def test_a_parse_error_in_a_later_member_file_fails_closed_at_the_declaring_base(self, tmp_path: Path) -> None:
        """M2: empty [tool.pytest] declares first, but base addopts reading still parses pytest.ini."""
        (tmp_path / "member").mkdir()
        write_files(
            tmp_path,
            {
                "pytest.ini": "[pytest]\naddopts = --cov-fail-under=90\n",
                "member/pyproject.toml": "[tool.pytest]\n",
                "member/pytest.ini": "no section header\n",
            },
        )
        with pytest.raises(ValueError, match=r"pytest\.ini cannot be parsed"):
            gates.repo_fail_under(tmp_path, ["pytest", "--directory", "member"])

    def test_a_parse_error_in_an_earlier_member_file_fails_before_a_declaring_later_file(self, tmp_path: Path) -> None:
        """M3: pyproject.toml precedes pytest.ini in PYTEST_CONFIG_FILES, so its parse error surfaces first."""
        (tmp_path / "member").mkdir()
        write_files(
            tmp_path,
            {
                "pytest.ini": "[pytest]\naddopts = --cov-fail-under=90\n",
                "member/pyproject.toml": "[tool.pytest\n",
                "member/pytest.ini": "",
            },
        )
        with pytest.raises(ValueError, match=r"pyproject\.toml cannot be parsed"):
            gates.repo_fail_under(tmp_path, ["pytest", "--directory", "member"])


def totals(covered: object, statements: object) -> "dict[str, Any]":
    return {"totals": {"covered_lines": covered, "num_statements": statements, "percent_covered": 50.0}}


class TestLineFloor:
    def test_a_percent_at_or_above_the_floor_passes(self) -> None:
        assert gates.line_floor_failures(totals(90, 100), 90.0, "tests t") == []
        assert gates.line_floor_failures(totals(95, 100), 90.0, "tests t") == []
        assert gates.line_floor_failures(totals(0, 0), 100.0, "tests t") == []

    def test_a_floor_of_100_needs_every_statement(self) -> None:
        assert gates.line_floor_failures(totals(1000, 1000), 100.0, "tests t") == []
        [message] = gates.line_floor_failures(totals(9999, 10000), 100.0, "tests t")
        assert message == (
            "gate-failed: line coverage 99.9% (9999 of 10000 statements) is below the repository floor 100 (tests t)"
        )

    def test_a_percent_below_the_floor_fails_and_names_both(self) -> None:
        [message] = gates.line_floor_failures(totals(89, 100), 90.0, "tests t")
        assert message.startswith("gate-failed: line coverage 89.0% (89 of 100 statements)") and "floor 90" in message

    def test_branches_are_not_counted(self) -> None:
        report = totals(10, 10)
        report["totals"].update({"covered_branches": 0, "num_branches": 4, "percent_covered": 71.0})
        assert gates.line_floor_failures(report, 100.0, "tests t") == []

    @pytest.mark.parametrize(
        "report",
        [
            None,
            [],
            {},
            {"totals": 1},
            {"totals": {}},
            totals(1, None),
            totals(None, 1),
            totals(True, 1),
            totals(1.5, 2),
            totals("1", 2),
        ],
    )
    def test_totals_that_are_not_integers_are_a_format_failure(self, report: object) -> None:
        [message] = gates.line_floor_failures(report, 100.0, "tests t")
        assert message == "coverage-format: tests t report totals lack integer covered_lines and num_statements"


def floor_case(tmp_path: Path, files: "dict[str, str]", ids: "list[str]") -> "tuple[Path, list[dict[str, Any]], Path]":
    repo = tmp_path / "repo"
    repo.mkdir()
    write_files(repo, files)
    scratch = tmp_path / "scratch"
    commands = [{"id": item, "kind": "tests", "argv": ["pytest"]} for item in ids]
    for item in ids:
        (scratch / item).mkdir(parents=True)
    return repo, commands, scratch


class TestFloorFailures:
    def test_a_floor_with_a_short_report_fails_and_a_command_that_failed_is_skipped(self, tmp_path: Path) -> None:
        repo, commands, scratch = floor_case(tmp_path, {".coveragerc": "[report]\nfail_under = 100\n"}, ["a", "b"])
        for item in ("a", "b"):
            (scratch / item / "coverage.json").write_text(json.dumps(totals(1, 2)), encoding="utf-8")
        both = gates._floor_failures(repo, commands, [True, True], scratch)
        texts = [text.rsplit("(", 1)[1] for text in both]
        assert texts == [f"tests a{FLOOR_READ_ROOT_LABEL})", f"tests b{FLOOR_READ_ROOT_LABEL})"]
        assert len(gates._floor_failures(repo, commands, [True, False], scratch)) == 1
        assert gates._floor_failures(repo, commands, [False, False], scratch) == []

    @pytest.mark.parametrize(
        ("argv", "label"),
        [
            (["pytest"], FLOOR_READ_ROOT_LABEL),
            (["pytest", "--directory", "member"], FLOOR_READ_LABEL),
            (["pytest", "--directory", "member/sub"], FLOOR_READ_NESTED_LABEL),
            (["pytest", "--directory", "/tmp/outside"], FLOOR_READ_ROOT_LABEL),
            (["pytest", "--directory", "../outside"], FLOOR_READ_ROOT_LABEL),
            (["pytest", "--directory", "member/../../outside"], FLOOR_READ_ROOT_LABEL),
        ],
    )
    def test_the_failure_names_only_the_bases_that_were_read(
        self, tmp_path: Path, argv: "list[str]", label: str
    ) -> None:
        """A guard that drops the member base must not leave the message claiming a member read."""
        repo, _, scratch = floor_case(tmp_path, {".coveragerc": "[report]\nfail_under = 100\n"}, ["a"])
        (repo / "member/sub").mkdir(parents=True)
        write_files(
            repo,
            {
                "member/.coveragerc": "[report]\nfail_under = 100\n",
                "member/pytest.ini": "[pytest]\naddopts = -q\n",
                "member/sub/.coveragerc": "[report]\nfail_under = 100\n",
            },
        )
        (scratch / "a" / "coverage.json").write_text(json.dumps(totals(1, 2)), encoding="utf-8")
        [message] = gates._floor_failures(repo, [{"id": "a", "kind": "tests", "argv": argv}], [True], scratch)
        assert message.endswith(f"(tests a{label})"), message

    def test_a_malformed_config_fails_closed_without_a_floor_label(self, tmp_path: Path) -> None:
        """The label read fails first; the floor read then reports the parse error with the command alone."""
        repo, commands, scratch = floor_case(tmp_path, {"pyproject.toml": "[tool.pytest\n"}, ["a"])
        [message] = gates._floor_failures(repo, commands, [True], scratch)
        assert message.startswith("gate-failed: cannot read the coverage floor for tests a: "), message

    def test_a_non_tests_command_is_not_judged(self, tmp_path: Path) -> None:
        repo, commands, scratch = floor_case(tmp_path, {".coveragerc": "[report]\nfail_under = 100\n"}, [])
        assert gates._floor_failures(repo, [{"id": "lint", "kind": "lint", "argv": ["ruff"]}], [True], scratch) == []
        assert commands == []

    def test_no_floor_reads_nothing(self, tmp_path: Path) -> None:
        repo, commands, scratch = floor_case(tmp_path, {}, ["a"])
        assert gates._floor_failures(repo, commands, [True], scratch) == []

    def test_an_unreadable_floor_fails_closed_naming_the_command(self, tmp_path: Path) -> None:
        repo, commands, scratch = floor_case(
            tmp_path, {"pyproject.toml": "[tool.coverage.report]\nfail_under = true\n"}, ["a"]
        )
        [message] = gates._floor_failures(repo, commands, [True], scratch)
        assert message.startswith(f"gate-failed: cannot read the coverage floor for tests a{FLOOR_READ_ROOT_LABEL}: ")

    def test_the_first_commands_unreadable_report_is_left_to_the_measurement_and_a_later_one_is_reported(
        self, tmp_path: Path
    ) -> None:
        repo, commands, scratch = floor_case(tmp_path, {".coveragerc": "[report]\nfail_under = 100\n"}, ["a", "b"])
        assert gates._floor_failures(repo, commands, [True, True], scratch) == [
            "coverage-format: tests b wrote no readable coverage report"
        ]
        (scratch / "a" / "coverage.json").write_text("{not json", encoding="utf-8")
        assert len(gates._floor_failures(repo, commands, [True, True], scratch)) == 1

    def test_a_report_without_integer_totals_names_the_command_alone(self, tmp_path: Path) -> None:
        """The floor's read locations belong to the failure sentence, not to a report-format refusal."""
        repo, commands, scratch = floor_case(tmp_path, {".coveragerc": "[report]\nfail_under = 100\n"}, ["a"])
        (scratch / "a" / "coverage.json").write_text(json.dumps({"totals": {}}), encoding="utf-8")
        assert gates._floor_failures(repo, commands, [True], scratch) == [
            "coverage-format: tests a report totals lack integer covered_lines and num_statements"
        ]


class TestFinishGate:
    def test_finish_is_refused_without_a_run_and_says_what_to_do(self, gated: "tuple[Path, Path]") -> None:
        project, repo = gated
        work(repo)
        record = evidence_anchor(project)[0]
        revision = revision_of(project)
        text = refused_text(lambda: finish(project, record=record))
        assert text.startswith("task T01 cannot finish: ") and "gate-not-run" in text and REMEDY in text
        assert raw_state(project)["tasks"][0]["status"] == "RUNNING" and revision_of(project) == revision

    def test_finish_is_refused_with_the_exact_gate_command(self, gated: "tuple[Path, Path]") -> None:
        project, repo = gated
        work(repo)
        text = refused_text(lambda: finish(project, record=evidence_anchor(project)[0]))
        assert "`research-project workflow <project-dir> gate-run -`" in text
        assert '{"task": "T01", "scope": "full"}' in text

    def test_finish_succeeds_after_a_passing_run(self, gated: "tuple[Path, Path]") -> None:
        project, repo = gated
        work(repo)
        result = run_gates(project)
        assert result["passed"] is True
        finish(project, record=result["evidence"][0])
        assert raw_state(project)["tasks"][0]["status"] == "DONE"

    def test_a_run_before_a_removal_reads_stale_after_it(self, gated: "tuple[Path, Path]") -> None:
        project, repo = gated
        work(repo)
        approve(project, [ok_command("fmt", "format")], "gf")
        result = run_gates(project)
        assert result["passed"] is True
        remove(project, ["fmt"])
        text = refused_text(lambda: finish(project, record=result["evidence"][0]))
        assert "gates-stale" in text and "gate-run" in text
        second = run_gates(project)
        finish(project, record=second["evidence"][0])
        assert raw_state(project)["tasks"][0]["status"] == "DONE"

    def test_a_change_after_the_run_is_stale_until_the_gates_run_again(self, gated: "tuple[Path, Path]") -> None:
        project, repo = gated
        work(repo)
        result = run_gates(project)
        (repo / "app.py").write_text(
            (repo / "app.py").read_text(encoding="utf-8") + "\n\ndef h():\n    return 0\n", encoding="utf-8"
        )
        text = refused_text(lambda: finish(project, record=result["evidence"][0]))
        assert "gates-stale" in text and "gate-run" in text
        (repo / "tests/test_app.py").write_text(
            (repo / "tests/test_app.py").read_text(encoding="utf-8").replace("import f, g", "import f, g, h")
            + "\n\ndef test_h():\n    assert h() == 0\n",
            encoding="utf-8",
        )
        second = run_gates(project)
        assert second["passed"] is True
        finish(project, record=second["evidence"][0])
        assert raw_state(project)["tasks"][0]["status"] == "DONE"

    def test_a_new_untracked_file_after_the_run_is_stale(self, gated: "tuple[Path, Path]") -> None:
        project, repo = gated
        work(repo)
        result = run_gates(project)
        (repo / "extra.txt").write_text("x\n", encoding="utf-8")
        assert "gates-stale" in refused_text(lambda: finish(project, record=result["evidence"][0]))

    def test_a_failing_run_blocks_the_finish_and_names_the_cause(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path, GATE_FILES)
        project = make_project(tmp_path, repo)
        approve(
            project,
            [
                fail_command("lint", "lint"),
                ok_command("types", "types"),
                {"id": "tests", "kind": "tests", "argv": PYTEST},
            ],
        )
        start(project)
        work(repo)
        run_gates(project)
        text = refused_text(lambda: finish(project))
        assert "gate-failed: lint (lint) exited with exit 3" in text

    def test_a_bypass_added_blocks_the_finish(self, gated: "tuple[Path, Path]") -> None:
        project, repo = gated
        work(repo)
        (repo / "app.py").write_text(
            (repo / "app.py").read_text(encoding="utf-8") + "z = 1  # noqa\n", encoding="utf-8"
        )
        result = run_gates(project)
        assert "bypass-added: app.py:" in refused_text(lambda: finish(project, record=result["evidence"][0]))

    def test_prose_tasks_and_ungated_projects_finish_without_a_run(
        self, gated: "tuple[Path, Path]", tmp_path: Path
    ) -> None:
        project, _ = gated
        start(project, "T02")
        finish(project, "T02")
        assert raw_state(project)["tasks"][1]["status"] == "DONE"
        for field in (None, gates_object(enabled=False)):
            other = tmp_path / ("a" if field is None else "b")
            other.mkdir()
            ungated = make_project(other, gates_field=field)
            start(ungated)
            finish(ungated)
            assert raw_state(ungated)["tasks"][0]["status"] == "DONE"

    def test_changed_commands_or_sources_after_the_run_force_a_new_run_or_approval(
        self, gated: "tuple[Path, Path]"
    ) -> None:
        project, repo = gated
        work(repo)
        result = run_gates(project)
        approve(project, [{**FULL_SET[0], "argv": [*OK, "--again"]}], "ga2")
        assert "gates-stale" in refused_text(lambda: finish(project, record=result["evidence"][0]))
        (repo / "AGENTS.md").write_text("# Agents\n\nchanged\n", encoding="utf-8")
        assert "gates-source-changed: AGENTS.md" in refused_text(lambda: finish(project, record=result["evidence"][0]))

    def test_a_missing_or_altered_record_a_forged_finding_or_a_failed_journal_are_refused(
        self, gated: "tuple[Path, Path]"
    ) -> None:
        project, repo = gated
        work(repo)
        result = run_gates(project)
        record_path = project / "observability" / "T01.json"
        original = record_path.read_text(encoding="utf-8")
        journal_path = project / ".operations" / "gates-t01-1.json"
        journal_text = journal_path.read_text(encoding="utf-8")
        notes_path = project / "tasks" / "T01.md"
        notes_text = notes_path.read_text(encoding="utf-8")
        record = result["evidence"][0]

        record_path.write_text(original.replace('"cases": 2', '"cases": 3'), encoding="utf-8")
        assert "gate-failed: the record changed since the run" in refused_text(lambda: finish(project, record=record))
        record_path.unlink()
        assert "gate-not-run: the record" in refused_text(lambda: finish(project, record=record))
        record_path.write_text(original, encoding="utf-8")

        journal = json.loads(journal_text)
        journal["attempts"][0]["result"]["exit_code"] = 1
        journal_path.write_text(json.dumps(journal), encoding="utf-8")
        assert "gate-failed: lint" in refused_text(lambda: finish(project, record=record))
        journal["attempts"] = journal["attempts"][:1]
        journal_path.write_text(json.dumps(journal), encoding="utf-8")
        assert "gate-failed: the run journal holds 1 attempt(s) for 3 approved command(s)" in refused_text(
            lambda: finish(project, record=record)
        )
        journal_path.unlink()
        assert "gate-not-run: the run journal gates-t01-1" in refused_text(lambda: finish(project, record=record))
        journal_path.write_text("{not json", encoding="utf-8")
        assert "gate-failed: the run journal gates-t01-1 cannot be read" in refused_text(
            lambda: finish(project, record=record)
        )
        journal_path.write_text(journal_text, encoding="utf-8")

        forged = notes_text.replace(result["head_tree"], "0" * 64)
        notes_path.write_text(forged, encoding="utf-8")
        assert "gates-stale" in refused_text(lambda: finish(project, record=record))
        other_run = notes_text.replace(f"run={result['run']}", "run=gates-t01-9")
        notes_path.write_text(other_run, encoding="utf-8")
        assert "gates-stale: the record belongs to run gates-t01-1" in refused_text(
            lambda: finish(project, record=record)
        )
        notes_path.write_text(notes_text, encoding="utf-8")
        finish(project, record=record)  # the control: restored files finish again
        assert raw_state(project)["tasks"][0]["status"] == "DONE"

    def test_a_journal_attempt_without_a_status_is_reported_as_not_run(self, gated: "tuple[Path, Path]") -> None:
        project, repo = gated
        work(repo)
        result = run_gates(project)
        journal_path = project / ".operations" / "gates-t01-1.json"
        journal = json.loads(journal_path.read_text(encoding="utf-8"))
        journal["attempts"][0] = {"index": 0}  # not an attempt: no status
        journal_path.write_text(json.dumps(journal), encoding="utf-8")
        text = refused_text(lambda: finish(project, record=result["evidence"][0]))
        assert "gate-not-run: lint (lint) did not run" in text

    def test_an_unreadable_finding_line_is_gate_not_run(self, gated: "tuple[Path, Path]") -> None:
        project, repo = gated
        work(repo)
        result = run_gates(project)
        notes_path = project / "tasks" / "T01.md"
        notes_path.write_text(notes_path.read_text(encoding="utf-8").replace("head_tree=", "tree="), encoding="utf-8")
        assert "gate-not-run" in refused_text(lambda: finish(project, record=result["evidence"][0]))

    def test_a_malformed_record_is_refused_even_with_a_matching_hash(self, gated: "tuple[Path, Path]") -> None:
        project, repo = gated
        work(repo)
        result = run_gates(project)
        record_path = project / "observability" / "T01.json"
        broken = json.loads(record_path.read_text(encoding="utf-8"))
        broken["tests"] = "many"
        record_path.write_text(json.dumps(broken), encoding="utf-8")
        digest = gates.hashlib.sha256(record_path.read_bytes()).hexdigest()
        notes_path = project / "tasks" / "T01.md"
        notes_path.write_text(
            notes_path.read_text(encoding="utf-8").replace(result["record_sha256"], digest), encoding="utf-8"
        )
        assert "gate-failed: the record is malformed" in refused_text(
            lambda: finish(project, record=result["evidence"][0])
        )

    def test_only_the_newest_run_counts(self, gated: "tuple[Path, Path]") -> None:
        project, repo = gated
        work(repo)
        first = run_gates(project)
        (repo / "app.py").write_text(
            (repo / "app.py").read_text(encoding="utf-8") + "z = 1  # noqa\n", encoding="utf-8"
        )
        second = run_gates(project)
        assert second["passed"] is False and first["passed"] is True
        assert "bypass-added" in refused_text(lambda: finish(project, record=second["evidence"][0]))

    def test_the_no_repository_waiver_is_accepted_instead_of_a_run(self, tmp_path: Path) -> None:
        project = make_project(tmp_path)
        set_worktrees(project, [])
        waive(project, ["no-repository"])
        start(project)
        finish(project)
        assert raw_state(project)["tasks"][0]["status"] == "DONE"

    def test_a_project_with_nothing_approved_says_so(self, tmp_path: Path) -> None:
        project = make_project(tmp_path, gates_field=gates_object())
        start(project)
        text = refused_text(lambda: finish(project))
        assert "gates-not-approved: no approved gate commands" in text

    def test_a_lint_only_set_never_passes(self, tmp_path: Path) -> None:
        project = make_project(tmp_path, make_repo(tmp_path, GATE_FILES))
        approve(project, [ok_command("lint", "lint")])
        start(project)
        assert "no approved command or waiver for kind(s) types, tests" in refused_text(lambda: finish(project))

    def test_a_target_that_vanished_is_refused(self, gated: "tuple[Path, Path]") -> None:
        project, repo = gated
        work(repo)
        result = run_gates(project)
        set_worktrees(project, [])
        assert "gates-no-repository" in refused_text(lambda: finish(project, record=result["evidence"][0]))


class TestEveryCommitPath:
    """The same refusal and the same remedy on every path that could mark a gated code task DONE."""

    def test_update_refuses_and_writes_nothing(self, gated: "tuple[Path, Path]") -> None:
        project, repo = gated
        work(repo)
        _, anchor = evidence_anchor(project)
        before = snapshot_files(project)
        text = refused_text(
            lambda: update_project_data(
                project,
                {"tasks": [{"id": "T01", "status": "DONE", "evidence": [anchor]}]},
                expected_revision=revision_of(project),
            )
        )
        assert "task T01: gate-not-run" in text and REMEDY in text
        assert snapshot_files(project) == before

    def test_reconcile_refuses_and_writes_no_decision_line(self, gated: "tuple[Path, Path]") -> None:
        project, repo = gated
        work(repo)
        _, anchor = evidence_anchor(project)
        before = snapshot_files(project)
        text = refused_text(
            lambda: workflow(
                project,
                "reconcile",
                request(
                    project,
                    "rec-1",
                    patch={"tasks": [{"id": "T01", "status": "DONE", "evidence": [anchor]}]},
                    decision="Mark T01 done",
                    continuation={"next": "Go on."},
                ),
            )
        )
        assert "task T01: gate-not-run" in text and REMEDY in text
        assert snapshot_files(project) == before

    def test_backfill_is_refused_before_anything_is_written(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path, GATE_FILES)
        project = make_project(tmp_path, repo)
        approve(project, FULL_SET)
        record = evidence_anchor(project)[0]
        before = snapshot_files(project)
        text = refused_text(lambda: finish(project, record=record, backfill=True, note="done earlier"))
        assert "gate-not-run" in text and REMEDY in text
        assert raw_state(project)["tasks"][0]["status"] == "TODO" and snapshot_files(project) == before

    def test_the_shared_gate_covers_correct_even_though_correct_creates_only_todo_tasks(
        self, gated: "tuple[Path, Path]"
    ) -> None:
        project, _ = gated
        previous = raw_state(project)
        candidate = copy.deepcopy(previous)
        candidate["tasks"][0]["status"] = "DONE"
        errors, _warnings = lib.transition_gate_errors(project, previous, candidate, "correct")
        assert any("task T01: gate-not-run" in item and REMEDY in item for item in errors)
        start(project, "T02")
        finish(project, "T02")
        result = workflow(
            project,
            "correct",
            request(
                project,
                "cor-1",
                task="T02",
                reason="redo",
                replacement=task_plan("X"),
            )
            if False
            else request(
                project,
                "cor-1",
                task="T02",
                reason="redo",
                replacement={key: value for key, value in task_plan("X").items() if key != "id"},
            ),
        )
        assert result["task"] == "T03" and raw_state(project)["tasks"][-1]["status"] == "TODO"

    def test_the_commit_check_reports_it_without_committing(self, gated: "tuple[Path, Path]") -> None:
        project, _ = gated
        candidate = copy.deepcopy(raw_state(project))
        candidate["tasks"][0]["status"] = "DONE"
        report = lib.check_state_candidate(project, candidate)
        assert any("gate-not-run" in item for item in report.errors)

    @pytest.mark.parametrize(
        "broken", [{"enabled": True}, {"enabled": True, "commands": "x", "approval": None, "waiver": None}]
    )
    def test_a_malformed_gates_object_in_a_candidate_is_a_finding_not_an_exception(
        self, gated: "tuple[Path, Path]", broken: Any
    ) -> None:
        project, _ = gated
        candidate = copy.deepcopy(raw_state(project))
        candidate["gates"] = broken
        candidate["tasks"][0]["status"] = "DONE"
        report = lib.check_state_candidate(project, candidate, check_files=True)
        assert any("gates" in item for item in report.errors)
        assert not any("gate-not-run" in item for item in report.errors)

    def test_a_task_that_was_already_done_is_not_judged_again(self, gated: "tuple[Path, Path]") -> None:
        project, repo = gated
        work(repo)
        result = run_gates(project)
        finish(project, record=result["evidence"][0])
        (repo / "late.txt").write_text("after the finish\n", encoding="utf-8")
        update_project_data(
            project, {"tasks": [{"id": "T02", "name": "Renamed"}]}, expected_revision=revision_of(project)
        )
        assert raw_state(project)["tasks"][1]["name"] == "Renamed"

    def test_a_passing_run_lets_update_and_reconcile_through_too(self, gated: "tuple[Path, Path]") -> None:
        project, repo = gated
        work(repo)
        result = run_gates(project)
        anchor = {"root": "workspace", "path": "evidence.md", "anchor": f"evidence-{result['evidence'][0]}"}
        update_project_data(
            project,
            {"tasks": [{"id": "T01", "status": "DONE", "evidence": [anchor]}]},
            expected_revision=revision_of(project),
        )
        assert raw_state(project)["tasks"][0]["status"] == "DONE"


# --- the default for new projects and the opt-out ------------------------------------------------------------

ENV_NAME = "RESEARCH_NEW_PROJECT_GATES"
DEFAULT_GATES = {"enabled": True, "commands": [], "approval": None, "waiver": None}
LAUNCHER = SKILL_SCRIPTS / "research-project"


def read_constant(value: "str | None") -> str:
    """`NEW_PROJECT_GATES` as a fresh interpreter reads it with the variable set to `value` (None: unset)."""
    environment = {key: item for key, item in os.environ.items() if key != ENV_NAME}
    if value is not None:
        environment[ENV_NAME] = value
    code = (
        f"import sys; sys.path.insert(0, {str(SKILL_SCRIPTS)!r}); "
        "import workspace_lib; print(workspace_lib.NEW_PROJECT_GATES)"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=environment, check=True)
    return done.stdout.strip()


def init_through_launcher(tmp_path: Path, environment: "dict[str, str]") -> Path:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    target = tmp_path / "target"
    target.mkdir()
    done = subprocess.run(
        [
            str(LAUNCHER),
            "init",
            "--tag",
            "test",
            str(workspace),
            "--title",
            "Launcher project",
            "--working-directory",
            str(target),
        ],
        capture_output=True,
        text=True,
        env=environment,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    return Path(done.stdout.strip())


class TestNewProjectDefault:
    def test_a_new_project_is_gated_when_the_constant_is_true(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(lib, "NEW_PROJECT_GATES", True)
        target = tmp_path / "target"
        target.mkdir()
        project = allocate_project(tmp_path / "ws", title="Fresh", working_directory=target, create_root=True)
        state = raw_state(project)
        assert state["gates"] == DEFAULT_GATES
        assert validate_v4_state(state, project, check_files=True).errors == []

    def test_the_opt_out_leaves_the_field_absent(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(lib, "NEW_PROJECT_GATES", False)
        target = tmp_path / "target"
        target.mkdir()
        project = allocate_project(tmp_path / "ws", title="Plain", working_directory=target, create_root=True)
        assert "gates" not in raw_state(project)

    def test_init_and_the_follow_up_project_go_through_the_same_default(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import workspace_operations

        monkeypatch.setattr(lib, "NEW_PROJECT_GATES", True)
        target = tmp_path / "target"
        target.mkdir()
        initialized, _warnings = workspace_operations.init_project(
            tmp_path / "ws", "Init route", target, create_root=True, tags=["test"]
        )
        assert raw_state(initialized)["gates"] == DEFAULT_GATES

    @pytest.mark.parametrize(
        ("value", "expected"), [(None, "True"), ("1", "True"), ("yes", "True"), ("", "True"), ("0", "False")]
    )
    def test_the_environment_variable_decides_at_import(self, value: "str | None", expected: str) -> None:
        assert read_constant(value) == expected

    def test_the_suite_runs_with_the_variable_set_to_zero_and_the_constant_off(self) -> None:
        assert os.environ[ENV_NAME] == "0"
        assert lib.NEW_PROJECT_GATES is False

    def test_a_project_a_subprocess_creates_follows_the_variable(self, tmp_path: Path) -> None:
        (tmp_path / "a").mkdir()
        (tmp_path / "b").mkdir()
        opted_out = init_through_launcher(tmp_path / "a", {**os.environ, ENV_NAME: "0"})
        assert "gates" not in raw_state(opted_out)
        default = {key: item for key, item in os.environ.items() if key != ENV_NAME}
        gated = init_through_launcher(tmp_path / "b", default)
        assert raw_state(gated)["gates"] == DEFAULT_GATES
        validated = subprocess.run(
            [str(SKILL_SCRIPTS / "research-validate"), str(gated)], capture_output=True, text=True, check=False
        )
        assert validated.returncode == 0, validated.stderr

    def test_a_gated_new_project_cannot_finish_a_code_task_until_commands_are_approved(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(lib, "NEW_PROJECT_GATES", True)
        repo = make_repo(tmp_path, GATE_FILES)
        project = make_project(tmp_path, repo, gates_field=copy.deepcopy(DEFAULT_GATES))
        start(project)
        assert "gates-not-approved" in refused_text(lambda: finish(project))


# --- edges: unreadable files, odd input and the defensive branches ----------------------------------------------


class TestEdges:
    @pytest.mark.parametrize(
        ("argv", "kind"),
        [
            (["ruff", "check", ".", "--fix"], None),
            (["ruff", "format", "."], None),
            (["ruff", "format", "--check", "."], "format"),
            (["ruff", "version"], None),
            (["ty", "version"], None),
            (["echo", "hi"], None),
            (["python", "-m", "mypy", "src"], "types"),
            (["flake8"], "lint"),
            # Discovery trust: the tool must be the program, or sit behind a launcher; a word anywhere else is not.
            (["echo", "ruff", "check", "."], None),
            (["true", "pytest"], None),
            (["true", "ty", "check", "."], None),
            (["uv", "run", "ruff", "check", "."], "lint"),
            (["uv", "run", "--python", "3.12", "--with", "x", "pytest", "-q"], "tests"),
            (["uv", "run", "-q", "ty", "check", "."], "types"),
            (["uvx", "mypy", "."], "types"),
            (["python3", "-m", "mypy", "src"], "types"),
            (["/usr/bin/python3.12", "-m", "pytest"], "tests"),
            (["uv", "run", "python", "-m", "pytest"], "tests"),
            (["poetry", "run", "pytest"], "tests"),
            (["/venv/bin/ruff", "check", "."], "lint"),
            (["uv", "sync"], None),
            (["uv", "run"], None),
            (["uv", "run", "-q"], None),
            (["python", "-m"], None),
            (["python", "script.py", "pytest"], None),
            ([], None),
        ],
    )
    def test_classify_command(self, argv: "list[str]", kind: "str | None") -> None:
        assert gates.classify_command(argv) == kind

    @pytest.mark.parametrize(
        ("argv", "expected"),
        [
            (["pytest"], True),
            (["py.test", "-q"], True),
            ([sys.executable, "-m", "pytest", "-q"], True),
            (["uv", "run", "pytest"], True),
            (["uvx", "pytest"], True),
            (["poetry", "run", "pytest"], True),
            (["true", "pytest"], False),
            ([sys.executable, "-c", "pass", "pytest"], False),
            (["python", "-m", "unittest", "pytest"], False),
            (["make", "test"], False),
            ([], False),
        ],
    )
    def test_is_pytest_needs_pytest_to_be_the_program(self, argv: "list[str]", expected: bool) -> None:
        assert gates.is_pytest(argv) is expected

    def test_this_repositorys_own_discovery_is_unchanged(self) -> None:
        root = Path(__file__).resolve().parents[4]
        found = [(item["kind"], item["argv"]) for item in gates.discover_in(root)["candidates"]]
        assert ("lint", ["uv", "run", "ruff", "check", "."]) in found
        assert ("types", ["uv", "run", "ty", "check", "."]) in found
        assert ("tests", ["uv", "run", "pytest", "-q"]) in found
        # The prose line "tests/ pytest suite mirroring plugins/" was a candidate under the loose rule.
        assert all(argv[0] != "tests/" for _, argv in found)

    def test_a_command_that_only_names_a_tool_is_not_discovered(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path, {"AGENTS.md": "```bash\necho ruff check .\ntrue pytest\n```\n"})
        assert gates.discover_in(repo)["candidates"] == []

    def test_an_unbalanced_quote_is_not_a_command(self) -> None:
        assert gates._split("echo 'unterminated") is None
        assert gates._split("   ") is None

    def test_git_that_cannot_run_is_a_repository_refusal(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        def broken(*args: Any, **kwargs: Any) -> Any:
            raise OSError("no git here")

        monkeypatch.setattr(gates.subprocess, "run", broken)
        with pytest.raises(WorkspaceError, match="gates-no-repository: git could not run"):
            gates.current_head(tmp_path)

    def test_discovery_survives_a_broken_pyproject_an_odd_tool_table_and_undecodable_text(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path, {"pyproject.toml": "[tool\nbroken"})
        assert gates.discover_in(repo)["candidates"] == []
        (repo / "pyproject.toml").write_text("tool = 3\n", encoding="utf-8")
        assert gates.discover_in(repo)["candidates"] == []
        (repo / "AGENTS.md").write_bytes(b"\xff\xfe```\npytest\n```\n")
        assert gates.discover_in(repo) == {"candidates": [], "sources": []}

    def test_the_same_command_in_two_documents_is_listed_once(self, tmp_path: Path) -> None:
        text = "```bash\nuv run pytest -q\n```\n"
        repo = make_repo(tmp_path, {"AGENTS.md": text, "CLAUDE.md": text})
        found = gates.discover_in(repo)
        assert [item["source"] for item in found["candidates"]] == ["AGENTS.md"]
        assert {item["path"] for item in found["sources"]} == {"AGENTS.md", "CLAUDE.md"}

    def test_discovery_on_an_unborn_repository_has_no_head(self, tmp_path: Path) -> None:
        repo = tmp_path / "unborn"
        repo.mkdir()
        git(repo, "init", "-q", "-b", "main")
        project = make_project(tmp_path, repo)
        assert gates.gates_discover(project)["head"] is None

    def test_an_unknown_operation_is_refused(self, documented: "tuple[Path, Path]") -> None:
        project, _ = documented
        with pytest.raises(WorkspaceError, match="operation must be approve or waive"):
            workflow(project, "gates", gates_request(project, "gz", "zap", confirmation=USER))

    def test_text_before_the_first_file_header_is_ignored(self) -> None:
        assert next(item.path for item in gates.parse_diff("noise\n" + DIFF)) == "src/app.py"

    def test_a_broken_symlink_is_an_added_file_whose_content_is_its_target(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path)
        base = git(repo, "rev-parse", "HEAD")
        (repo / "dangling").symlink_to("nowhere")
        found = {item.path: item for item in gates.changed_files(repo, base)}
        assert found["dangling"].status == "added" and found["dangling"].added == {1: "nowhere"}

    def test_the_scan_still_reads_added_lines_when_the_file_has_gone(self, tmp_path: Path) -> None:
        change = gates.FileChange(path="ghost.py", status="added", added={1: "x = 1  # noqa"})
        findings, _ = gates.scan_changes(tmp_path, [change])
        assert [item["detail"] for item in findings] == ["noqa"]

    def test_a_skip_on_the_line_of_an_if_is_guarded(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path)
        base = git(repo, "rev-parse", "HEAD")
        (repo / "test_c.py").write_text("import pytest\n\nif True: pytest.skip('whole module')\n", encoding="utf-8")
        findings, info = scan(repo, base)
        assert findings == [] and [item["code"] for item in info] == ["conditional-skip"]

    def test_setup_cfg_options_and_a_broken_cfg(self, tmp_path: Path) -> None:
        before = "[tool:pytest]\naddopts = -q --strict-markers\n"
        assert len(config_findings(tmp_path / "a", before, "[tool:pytest]\naddopts = -q\n", "setup.cfg")) == 1
        assert any(
            "cannot parse" in item for item in config_findings(tmp_path / "b", before, "[tool:pytest\nx\n", "setup.cfg")
        )

    def test_a_coverage_key_outside_the_repository_is_kept_as_it_is(self, tmp_path: Path) -> None:
        report = coverage_json({"/elsewhere/other.py": measured([1], [])})
        assert gates.diff_coverage(tmp_path, [], report) == {"covered": 0, "total": 0, "failures": []}

    def test_a_changed_source_file_that_is_gone_is_coverage_missing(self, tmp_path: Path) -> None:
        result = gates.diff_coverage(tmp_path, [changed("ghost.py", [1])], coverage_json({}))
        assert result["failures"][0].startswith("coverage-missing")

    def test_without_a_pytest_token_the_options_go_after_the_whole_argv(self, tmp_path: Path) -> None:
        argv = gates.tests_argv(["python", "-c", "pass"], tmp_path)
        assert argv[:3] == ["python", "-c", "pass"] and argv[3] == "--cov=."

    def test_ruff_is_found_on_the_path_then_as_a_module_then_through_uv(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(gates.shutil, "which", lambda name: "/bin/ruff")
        assert gates.ruff_argv() == ["/bin/ruff"]
        monkeypatch.setattr(gates.shutil, "which", lambda name: None)
        monkeypatch.setattr(gates.importlib.util, "find_spec", lambda name: object())
        assert gates.ruff_argv() == [sys.executable, "-m", "ruff"]
        monkeypatch.setattr(gates.importlib.util, "find_spec", lambda name: None)
        assert gates.ruff_argv() == ["uv", "run", "ruff"]

    @pytest.mark.parametrize(
        ("program", "message"),
        [("import sys; sys.exit(2)", "ruff exited 2"), ("print('{}')", "was not JSON list")],
    )
    def test_ruff_that_fails_or_answers_oddly_is_a_failure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, program: str, message: str
    ) -> None:
        repo, base = complex_repo(tmp_path)
        (repo / "src/clean.py").write_text("def ok():\n    return 2\n", encoding="utf-8")
        monkeypatch.setattr(gates, "ruff_argv", lambda: [sys.executable, "-c", program, "--"])
        result = gates.touched_complexity(repo, gates.changed_files(repo, base))
        assert any(message in item for item in result["failures"]), result["failures"]

    def test_a_changed_file_that_cannot_be_read_fails_the_complexity_check(self, tmp_path: Path) -> None:
        change = gates.FileChange(path="ghost.py", added={1: "x"})
        result = gates.touched_complexity(tmp_path, [change])
        assert len(result["failures"]) == 1 and result["failures"][0].startswith("ghost.py: cannot be read")

    def test_a_changed_file_that_is_not_utf8_fails_the_complexity_check(self, tmp_path: Path) -> None:
        (tmp_path / "bad.py").write_bytes(b"x = '\xff\xfe'\n")
        result = gates.touched_complexity(tmp_path, [gates.FileChange(path="bad.py", added={1: "x"})])
        assert len(result["failures"]) == 1 and result["failures"][0].startswith("bad.py: cannot be read")

    @pytest.mark.parametrize("attributes", ['tests="\u00b2"', 'tests="2" skipped="\u00b2"'])
    def test_a_junit_count_of_superscript_digits_is_an_unreadable_report(self, tmp_path: Path, attributes: str) -> None:
        report = tmp_path / "junit.xml"
        report.write_text(f"<testsuites><testsuite {attributes}/></testsuites>", encoding="utf-8")
        assert gates._junit(report) is None
        report.write_text('<testsuites><testsuite tests="3" skipped="1"/></testsuites>', encoding="utf-8")
        assert gates._junit(report) == (2, 0, 1)

    @pytest.mark.parametrize("attributes", ['tests="3.0"', 'tests="3" skipped="1.5"'])
    def test_a_junit_count_that_is_not_a_whole_number_names_the_cause(self, tmp_path: Path, attributes: str) -> None:
        (tmp_path / "tests").mkdir()
        (tmp_path / "tests" / "junit.xml").write_text(
            f"<testsuites><testsuite {attributes}/></testsuites>", encoding="utf-8"
        )
        counted, files, failures = gates._junit_outcome({"id": "tests"}, tmp_path)
        assert (counted, files) == (0, 0)
        assert len(failures) == 1 and "tests or skipped attribute is not a whole number" in failures[0], failures
        assert "missing or not XML" not in failures[0]

    def test_a_missing_junit_report_keeps_its_message(self, tmp_path: Path) -> None:
        failures = gates._junit_outcome({"id": "tests"}, tmp_path)[2]
        assert failures == [JUNIT_MISSING]

    def test_a_junit_report_that_is_not_xml_gets_the_same_message(self, tmp_path: Path) -> None:
        (tmp_path / "tests").mkdir()
        (tmp_path / "tests" / "junit.xml").write_text("this is not xml", encoding="utf-8")
        failures = gates._junit_outcome({"id": "tests"}, tmp_path)[2]
        assert failures == [JUNIT_MISSING]

    def test_a_deleted_approved_source_is_reported_as_changed(self, gated: "tuple[Path, Path]") -> None:
        project, repo = gated
        (repo / "AGENTS.md").unlink()
        with pytest.raises(WorkspaceError, match=r"gates-source-changed: AGENTS\.md"):
            run_gates(project)

    def test_a_scratch_directory_another_run_left_is_not_removed_with_ours(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path, GATE_FILES)
        project = make_project(tmp_path, repo)
        other = project / ".gates-scratch" / "other"
        probe = {
            "id": "probe",
            "kind": "lint",
            "argv": [sys.executable, "-c", f"import pathlib; pathlib.Path({str(other)!r}).mkdir(parents=True)"],
        }
        approve(project, [probe, ok_command("types", "types"), {"id": "tests", "kind": "tests", "argv": PYTEST}])
        start(project)
        work(repo)
        assert run_gates(project)["passed"] is True
        assert other.is_dir() and not (project / ".gates-scratch" / "gates-t01-1").exists()

    def test_a_record_the_validator_refuses_is_never_written(
        self, gated: "tuple[Path, Path]", monkeypatch: pytest.MonkeyPatch
    ) -> None:
        project, repo = gated
        work(repo)
        monkeypatch.setattr(gates.observe, "validate_record", lambda record: ["bad shape"])
        with pytest.raises(WorkspaceError, match="gate record is malformed: bad shape"):
            run_gates(project)
        assert not (project / "observability").exists()

    def test_two_tests_commands_add_their_cases_and_the_first_gives_the_coverage(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path, GATE_FILES)
        project = make_project(tmp_path, repo)
        second = {"id": "tests2", "kind": "tests", "argv": [*PYTEST, "-k", "test_g"]}
        approve(project, [ok_command("lint", "lint"), ok_command("types", "types"), FULL_SET[2], second])
        start(project)
        work(repo)
        result = run_gates(project)
        assert result["passed"] is True and result["tests"]["cases"] == 3, result["failures"]
        assert result["diff_coverage"]["percent"] == 100.0

    def test_a_notes_file_without_a_gate_entry_is_not_run(self, gated: "tuple[Path, Path]") -> None:
        project, repo = gated
        work(repo)
        (project / "tasks").mkdir(exist_ok=True)
        (project / "tasks" / "T01.md").write_text("# Task T01 notes\n", encoding="utf-8")
        assert "gate-not-run: no gate run is recorded" in refused_text(lambda: finish(project))

    def test_a_record_that_is_not_json_is_malformed_even_with_a_matching_hash(self, gated: "tuple[Path, Path]") -> None:
        project, repo = gated
        work(repo)
        result = run_gates(project)
        record_path = project / "observability" / "T01.json"
        record_path.write_text("{not json", encoding="utf-8")
        digest = gates.hashlib.sha256(record_path.read_bytes()).hexdigest()
        notes_path = project / "tasks" / "T01.md"
        notes_path.write_text(
            notes_path.read_text(encoding="utf-8").replace(result["record_sha256"], digest), encoding="utf-8"
        )
        assert "gate-failed: the record is malformed" in refused_text(lambda: finish(project))

    def test_a_tree_that_cannot_be_read_at_finish_is_stale(
        self, gated: "tuple[Path, Path]", monkeypatch: pytest.MonkeyPatch
    ) -> None:
        project, repo = gated
        work(repo)
        run_gates(project)

        def broken(*args: Any, **kwargs: Any) -> str:
            raise WorkspaceError("git went away")

        monkeypatch.setattr(gates, "head_tree", broken)
        assert "gates-stale: the tree cannot be read (git went away)" in refused_text(lambda: finish(project))


# --- corrections after the diff review (round 17) ------------------------------------------------------------


def findings_of(repo: Path, base: str) -> "list[tuple[str, str]]":
    return [(item["file"], item["detail"]) for item in scan(repo, base)[0]]


class TestGitattributesCannotHideAFile:
    @pytest.mark.parametrize("rule", ["*.py -diff", "feature.py binary", "*.py -text -diff"])
    def test_a_rule_in_the_base_does_not_hide_a_changed_py_file(self, tmp_path: Path, rule: str) -> None:
        repo = make_repo(tmp_path, {".gitattributes": f"{rule}\n", "feature.py": "a = 1\n"})
        base = git(repo, "rev-parse", "HEAD")
        (repo / "feature.py").write_text("a = 1\nb = 2  # noqa\n", encoding="utf-8")
        changes = gates.changed_files(repo, base)
        assert [(item.path, item.binary, sorted(item.added)) for item in changes] == [("feature.py", False, [2])]
        assert findings_of(repo, base) == [("feature.py", "noqa")]

    def test_a_rule_in_info_attributes_does_not_hide_it_either(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path, {"feature.py": "a = 1\n"})
        base = git(repo, "rev-parse", "HEAD")
        (repo / ".git" / "info" / "attributes").write_text("*.py -diff\n", encoding="utf-8")
        (repo / "feature.py").write_text("a = 1\nb = 2  # noqa\n", encoding="utf-8")
        assert findings_of(repo, base) == [("feature.py", "noqa")]

    def test_a_changed_gitattributes_is_itself_a_finding(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path)
        base = git(repo, "rev-parse", "HEAD")
        (repo / "sub").mkdir()
        (repo / "sub" / ".gitattributes").write_text("*.py -diff\n", encoding="utf-8")
        found = findings_of(repo, base)
        assert len(found) == 1 and found[0][0] == "sub/.gitattributes" and ".gitattributes" in found[0][1]

    def test_a_py_file_with_a_nul_byte_is_a_finding_not_a_skip(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path)
        base = git(repo, "rev-parse", "HEAD")
        (repo / "feature.py").write_bytes(b"a = 1\n\x00\nb = 2  # noqa\n")
        found = findings_of(repo, base)
        assert found and all(name == "feature.py" for name, _ in found), found

    def test_the_control_without_a_rule_finds_the_same_noqa(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path, {"feature.py": "a = 1\n"})
        base = git(repo, "rev-parse", "HEAD")
        (repo / "feature.py").write_text("a = 1\nb = 2  # noqa\n", encoding="utf-8")
        assert findings_of(repo, base) == [("feature.py", "noqa")]


class TestHeaderPathsAreStable:
    @pytest.mark.parametrize("option", ["diff.mnemonicPrefix", "diff.noprefix"])
    def test_a_user_prefix_option_does_not_change_the_path_read(self, tmp_path: Path, option: str) -> None:
        repo = make_repo(tmp_path, {"a/mod.py": "x = 1\n", "b/other.py": "y = 1\n", "top.py": "z = 1\n"})
        git(repo, "config", option, "true")
        base = git(repo, "rev-parse", "HEAD")
        for name in ("a/mod.py", "b/other.py", "top.py"):
            (repo / name).write_text("v = 0  # noqa\n", encoding="utf-8")
        assert sorted(item.path for item in gates.changed_files(repo, base)) == ["a/mod.py", "b/other.py", "top.py"]
        assert sorted(findings_of(repo, base)) == [
            ("a/mod.py", "noqa"),
            ("b/other.py", "noqa"),
            ("top.py", "noqa"),
        ]

    @pytest.mark.parametrize("name", ['we"ird.py', "tab\there.py", "new\nline.py", "uni\u00e9.py", "ctl\x01x.py"])
    def test_a_path_git_quotes_is_read_under_its_real_name(self, tmp_path: Path, name: str) -> None:
        repo = make_repo(tmp_path)
        base = git(repo, "rev-parse", "HEAD")
        (repo / name).write_text("a = 1  # noqa\n", encoding="utf-8")
        assert findings_of(repo, base) == [(name, "noqa")]
        (repo / "app.py").unlink()
        removed = {item.path: item.status for item in gates.changed_files(repo, base)}
        assert removed == {"app.py": "deleted", name: "added"}

    def test_a_renamed_quoted_path_is_read_under_its_new_name(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path, {'we"ird.py': "x = 1\n" + "pad = 0\n" * 20})
        base = git(repo, "rev-parse", "HEAD")
        git(repo, "mv", 'we"ird.py', "tab\there.py")
        changes = gates.changed_files(repo, base)
        assert [(item.path, item.old_path, item.status) for item in changes] == [
            ("tab\there.py", 'we"ird.py', "renamed")
        ]


class TestFinishJudgesPreviousAndCandidate:
    def test_rewriting_the_outputs_of_a_running_code_task_to_prose_and_finishing_is_judged(
        self, gated: "tuple[Path, Path]"
    ) -> None:
        project, repo = gated
        work(repo)
        previous = raw_state(project)
        candidate = copy.deepcopy(previous)
        candidate["tasks"][0]["outputs"] = [{"root": "target", "path": "README.md", "required": True}]
        candidate["tasks"][0]["status"] = "DONE"
        errors, _ = lib.transition_gate_errors(project, previous, candidate, "update")
        assert any("task T01: gate-not-run" in item for item in errors), errors

    def test_changing_the_effect_of_a_running_code_task_and_finishing_is_judged(
        self, gated: "tuple[Path, Path]"
    ) -> None:
        project, _ = gated
        previous = raw_state(project)
        candidate = copy.deepcopy(previous)
        candidate["tasks"][0]["effect"] = {"kind": "none", "description": None}
        candidate["tasks"][0]["status"] = "DONE"
        errors, _ = lib.transition_gate_errors(project, previous, candidate, "update")
        assert any("task T01: gate-not-run" in item for item in errors), errors

    @pytest.mark.parametrize(
        "change",
        [
            {"outputs": [{"root": "target", "path": "README.md", "required": True}]},
            {"effect": {"kind": "none", "description": None}},
        ],
    )
    def test_update_refuses_a_change_of_outputs_or_effect_on_a_running_task(
        self, gated: "tuple[Path, Path]", change: "dict[str, Any]"
    ) -> None:
        project, _ = gated
        before = snapshot_files(project)
        text = refused_text(
            lambda: update_project_data(
                project, {"tasks": [{"id": "T01", **change}]}, expected_revision=revision_of(project)
            )
        )
        assert "task T01" in text and next(iter(change)) in text and "cannot change" in text, text
        assert snapshot_files(project) == before

    def test_the_same_change_on_a_todo_task_is_allowed(self, gated: "tuple[Path, Path]") -> None:
        project, _ = gated
        update_project_data(
            project,
            {"tasks": [{"id": "T02", "outputs": [{"root": "target", "path": "other.py", "required": True}]}]},
            expected_revision=revision_of(project),
        )
        assert raw_state(project)["tasks"][1]["outputs"][0]["path"] == "other.py"


SKIP_BYPASSES = [
    ("# ruff: noqa\nx = 1\n", "ruff: noqa"),
    ("# flake8: noqa\nx = 1\n", "flake8: noqa"),
    ("# mypy: ignore-errors\nx = 1\n", "mypy: ignore-errors"),
    ("# pyright: basic\nx = 1\n", "pyright: basic"),
    ('import pytest\n\n\n@pytest.mark.skipif(True, reason="x")\ndef test_a():\n    pass\n', "skipif"),
    ('import pytest\n\n\n@pytest.mark.skipif(1, reason="x")\ndef test_a():\n    pass\n', "skipif"),
    ('import unittest\n\n\n@unittest.skipIf(True, "x")\ndef test_a():\n    pass\n', "skipif"),
    ('import unittest\n\n\n@unittest.skipUnless(False, "x")\ndef test_a():\n    pass\n', "skipif"),
    ("from pytest import mark\n\n\n@mark.skip\ndef test_a():\n    pass\n", "skip"),
    ("import pytest as pt\n\n\n@pt.mark.skip\ndef test_a():\n    pass\n", "skip"),
    ("from pytest import mark as m\n\n\n@m.skip\ndef test_a():\n    pass\n", "skip"),
    ("from unittest import skip\n\n\n@skip('x')\ndef test_a():\n    pass\n", "skip"),
    ("from pytest import xfail\n\n\ndef test_a():\n    xfail('x')\n", "xfail"),
]


class TestScanGaps:
    @pytest.mark.parametrize(("text", "fragment"), SKIP_BYPASSES)
    def test_each_gap_is_a_finding(self, tmp_path: Path, text: str, fragment: str) -> None:
        repo = make_repo(tmp_path)
        base = git(repo, "rev-parse", "HEAD")
        (repo / "feature.py").write_text(text, encoding="utf-8")
        found = scan(repo, base)[0]
        assert found and all(item["code"] == "bypass-added" for item in found), (found, scan(repo, base)[1])
        assert any(fragment in item["detail"] for item in found), found

    def test_a_skipif_with_a_real_condition_and_a_reason_is_still_only_information(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path)
        base = git(repo, "rev-parse", "HEAD")
        text = (
            'import pytest\n\n\n@pytest.mark.skipif(sys.platform == "win32", reason="posix")\ndef test_a():\n    pass\n'
        )
        (repo / "feature.py").write_text(text, encoding="utf-8")
        findings, info = scan(repo, base)
        assert findings == [] and [item["code"] for item in info] == ["conditional-skip"]

    @pytest.mark.parametrize(
        ("name", "before", "after"),
        [
            ("pytest.ini", "[pytest]\naddopts = -q\n", "[pytest]\naddopts = -q --ignore=tests/slow\n"),
            ("pytest.ini", "[pytest]\naddopts = -q\n", "[pytest]\naddopts = -q --deselect x\n"),
            ("pytest.ini", "[pytest]\naddopts = -q\n", "[pytest]\naddopts = -q -p no:cov\n"),
            ("pytest.ini", "[pytest]\ntestpaths = tests\n    more\n", "[pytest]\ntestpaths = tests\n"),
            ("tox.ini", "[pytest]\naddopts = -q\n", "[pytest]\naddopts = -q --ignore=tests/slow\n"),
            ("tox.ini", "[pytest]\ntestpaths = tests\n    more\n", "[pytest]\ntestpaths = tests\n"),
            (
                "pyproject.toml",
                '[tool.coverage.report]\nexclude_lines = ["pragma: no cover"]\n',
                '[tool.coverage.report]\nexclude_lines = ["pragma: no cover", "if x:"]\n',
            ),
            (
                "pyproject.toml",
                "[tool.coverage.report]\nfail_under = 90\n",
                '[tool.coverage.report]\nfail_under = 90\nexclude_also = ["def f"]\n',
            ),
            (
                ".coveragerc",
                "[report]\nexclude_lines =\n    pragma: no cover\n",
                "[report]\nexclude_lines =\n    pragma: no cover\n    if x:\n",
            ),
            (
                "pyproject.toml",
                '[[tool.ty.overrides]]\ninclude = ["a/**"]\n',
                '[[tool.ty.overrides]]\ninclude = ["a/**"]\nexclude = ["tests/**"]\n',
            ),
            (
                "pyproject.toml",
                '[[tool.ruff.lint.x]]\nexclude = ["a"]\n',
                '[[tool.ruff.lint.x]]\nexclude = ["a", "b"]\n',
            ),
        ],
    )
    def test_each_config_gap_is_floor_lowered(self, tmp_path: Path, name: str, before: str, after: str) -> None:
        assert config_findings(tmp_path, before, after, name), (name, after)

    def test_an_unchanged_array_of_tables_is_not_a_finding(self, tmp_path: Path) -> None:
        text = '[[tool.ty.overrides]]\nexclude = ["tests/**"]\n'
        assert config_findings(tmp_path, text, text + "\n# comment\n") == []

    def test_a_junit_count_that_includes_skipped_cases_is_not_a_run(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path, GATE_FILES)
        project = make_project(tmp_path, repo)
        xml = (
            '<testsuites><testsuite tests="2" skipped="2">'
            '<testcase classname="t" name="a"><skipped/></testcase>'
            '<testcase classname="t" name="b"><skipped/></testcase></testsuite></testsuites>'
        )
        writer = (
            f"[(pathlib.Path(a.split('=', 1)[1]).write_text({xml!r}) if a.startswith('--junitxml=') else None) "
            "for a in sys.argv]"
        )
        skipped = {"id": "tests", "kind": "tests", "argv": fake_pytest(tmp_path, writer)}
        approve(project, [ok_command("lint", "lint"), ok_command("types", "types"), skipped])
        start(project)
        result = run_gates(project)
        assert result["passed"] is False
        assert any("ran 0 test cases" in item and "2 skipped" in item for item in result["failures"]), result

    def test_no_changed_executable_lines_is_reported_in_the_scan_information(self, gated: "tuple[Path, Path]") -> None:
        project, repo = gated
        (repo / "tools.sh").write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
        result = run_gates(project)
        codes = [item["code"] for item in result["scan"]["info"]]
        assert "no-executable-lines" in codes, result["scan"]

    def test_changed_executable_lines_are_not_reported_as_missing(self, gated: "tuple[Path, Path]") -> None:
        project, repo = gated
        work(repo)
        assert "no-executable-lines" not in [item["code"] for item in run_gates(project)["scan"]["info"]]


class TestComplexityIgnoresNoqa:
    def test_a_noqa_on_the_def_line_does_not_hide_a_worse_function(self, tmp_path: Path) -> None:
        text = big_function("legacy", 12).replace("def legacy(x):", "def legacy(x):  # noqa: C901")
        repo = make_repo(tmp_path, {"src/legacy.py": text})
        base = git(repo, "rev-parse", "HEAD")
        (repo / "src/legacy.py").write_text(text.replace("return -1", "return -2"), encoding="utf-8")
        result = gates.touched_complexity(repo, gates.changed_files(repo, base))
        assert [(item["function"], item["complexity"]) for item in result["over_limit"]] == [("legacy", 13)]


class TestSnapshotScope:
    @pytest.fixture
    def decoy(self, tmp_path: Path) -> Path:
        return make_repo(tmp_path / "decoy", {"other.py": "q = 1\n"})  # its commits are not the real repository's

    @pytest.mark.parametrize("variable", ["GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY"])
    def test_git_variables_of_the_caller_are_not_inherited(
        self, tmp_path: Path, decoy: Path, monkeypatch: pytest.MonkeyPatch, variable: str
    ) -> None:
        repo = make_repo(tmp_path)
        base = git(repo, "rev-parse", "HEAD")
        (repo / "app.py").write_text("x = 2  # noqa\n", encoding="utf-8")
        values = {
            "GIT_DIR": str(decoy / ".git"),
            "GIT_WORK_TREE": str(decoy),
            "GIT_INDEX_FILE": str(decoy / ".git" / "index"),
            "GIT_OBJECT_DIRECTORY": str(decoy / ".git" / "objects"),
        }
        monkeypatch.setenv(variable, values[variable])
        assert Path(values["GIT_DIR"]).is_dir() and (decoy / ".git" / "index").is_file()
        assert [item.path for item in gates.changed_files(repo, base)] == ["app.py"]
        assert len(tree(repo, base)) == 64
        assert gates.current_head(repo) == base

    def test_the_control_without_the_variable_reads_the_same_change(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path)
        base = git(repo, "rev-parse", "HEAD")
        (repo / "app.py").write_text("x = 2  # noqa\n", encoding="utf-8")
        assert [item.path for item in gates.changed_files(repo, base)] == ["app.py"]

    @pytest.mark.parametrize("committed", [True, False])
    def test_an_ignored_but_force_added_file_is_part_of_the_change(self, tmp_path: Path, committed: bool) -> None:
        repo = make_repo(tmp_path, {".gitignore": "gen/\n", "app.py": "x = 1\n"})
        base = git(repo, "rev-parse", "HEAD")
        clean = tree(repo, base)
        (repo / "gen").mkdir()
        (repo / "gen" / "mod.py").write_text("y = 1  # noqa\n", encoding="utf-8")
        assert [item.path for item in gates.changed_files(repo, base)] == []
        git(repo, "add", "-f", "gen/mod.py")
        if committed:
            git(repo, "commit", "-q", "-m", "force")
        assert findings_of(repo, base) == [("gen/mod.py", "noqa")]
        assert tree(repo, base) != clean

    def test_a_force_added_file_removed_again_leaves_no_change(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path, {".gitignore": "gen/\n", "app.py": "x = 1\n"})
        base = git(repo, "rev-parse", "HEAD")
        (repo / "gen").mkdir()
        (repo / "gen" / "mod.py").write_text("y = 1\n", encoding="utf-8")
        git(repo, "add", "-f", "gen/mod.py")
        git(repo, "commit", "-q", "-m", "force")
        git(repo, "rm", "-q", "-f", "gen/mod.py")
        assert gates.changed_files(repo, base) == []

    def test_a_target_inside_a_repository_is_refused_at_approval(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path, GATE_FILES)
        project = make_project(tmp_path, repo)
        set_worktrees(project, [worktree_entry(repo, path=str(repo / "tests"))], repo / "tests")
        with pytest.raises(WorkspaceError, match=r"gates-subdirectory: .*tests.*repository root"):
            approve(project, FULL_SET)

    def test_a_target_inside_a_repository_is_refused_at_gate_run_and_finish(self, gated: "tuple[Path, Path]") -> None:
        project, repo = gated
        work(repo)
        set_worktrees(project, [worktree_entry(repo, path=str(repo / "tests"))], repo / "tests")
        with pytest.raises(WorkspaceError, match="gates-subdirectory"):
            run_gates(project)
        assert any(
            "gates-subdirectory" in item
            for item in gates.gate_findings(
                project, raw_state(project), {**raw_state(project)["tasks"][0], "status": "DONE"}
            )
        )

    def test_a_snapshot_that_cannot_be_created_is_a_named_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import errno

        repo = make_repo(tmp_path)
        base = git(repo, "rev-parse", "HEAD")

        def full(*_args: Any, **_kwargs: Any) -> str:
            raise OSError(errno.ENOSPC, "No space left on device")

        monkeypatch.setattr(gates.tempfile, "mkdtemp", full)
        with pytest.raises(WorkspaceError, match=r"gates-snapshot: .*No space left"):
            gates.changed_files(repo, base)
        with pytest.raises(WorkspaceError, match="gates-snapshot"):
            tree(repo, base)

    def test_a_snapshot_directory_that_cannot_be_written_is_a_named_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = make_repo(tmp_path)
        base = git(repo, "rev-parse", "HEAD")
        real = Path.mkdir

        def failing(self: Path, *args: Any, **kwargs: Any) -> None:
            if self.name == "objects" and self.parent.name.startswith("gates-snapshot-"):
                raise OSError(28, "No space left on device")
            real(self, *args, **kwargs)

        monkeypatch.setattr(Path, "mkdir", failing)
        with pytest.raises(WorkspaceError, match=r"gates-snapshot: .*could not be written"):
            gates.changed_files(repo, base)

    def test_a_directory_that_is_not_a_repository_has_no_toplevel_problem_to_report(self, tmp_path: Path) -> None:
        plain = tmp_path / "plain"
        plain.mkdir()
        assert gates._toplevel_problem(plain) == ""
        assert gates._toplevel_problem(make_repo(tmp_path)) == ""


class TestConstantCondition:
    @pytest.mark.parametrize(
        ("call", "always"),
        [
            ('@pytest.mark.skipif(True, reason="x")', True),
            ('@pytest.mark.skipif(condition=True, reason="x")', True),
            ('@pytest.mark.skipif(1 == 1, reason="x")', True),
            ('@pytest.mark.skipif(not False, reason="x")', True),
            ("@pytest.mark.skipif(True", True),
            ('@unittest.skipUnless(False, "x")', True),
            ('@unittest.skipUnless(True, "x")', False),
            ('@pytest.mark.skipif(False, reason="x")', False),
            ('@pytest.mark.skipif(None, reason="x")', False),
            ('@pytest.mark.skipif("a, b", reason="x")', False),
            ('@pytest.mark.skipif(sys.platform == "win32", reason="x")', False),
            ('@pytest.mark.skipif(f(1, 2), reason="x")', False),
            ('@pytest.mark.skipif([1, 2] and True, reason="x")', False),
            ('@pytest.mark.skipif(1 +, reason="x")', False),
            ("x = pytest.mark.skipif", False),
        ],
    )
    def test_only_a_condition_of_constants_that_always_skips_counts(self, call: str, always: bool) -> None:
        assert gates._constant_condition("pytest.mark.skipif", call) is always


# --- corrections after the diff re-audit (round 18) -----------------------------------------------------------

BIG = 9 * 1024 * 1024  # over the 8 MiB cap, small enough for a test


def spy_on_git(monkeypatch: pytest.MonkeyPatch) -> "list[tuple[list[str], int]]":
    """Every Git call the runner makes, with the size of what it printed."""
    calls: "list[tuple[list[str], int]]" = []
    real = subprocess.run

    def spy(argv: Any, *args: Any, **kwargs: Any) -> Any:
        done = real(argv, *args, **kwargs)
        calls.append(([str(item) for item in argv], len(done.stdout)))
        return done

    monkeypatch.setattr(gates.subprocess, "run", spy)
    return calls


def binary_repo(tmp_path: Path) -> "tuple[Path, str]":
    repo = make_repo(tmp_path)
    (repo / "old.bin").write_bytes(os.urandom(BIG))
    (repo / "mod.bin").write_bytes(os.urandom(BIG))
    commit_all(repo)
    return repo, git(repo, "rev-parse", "HEAD")


class TestBinaryFilesAreNotDiffed:
    def test_a_large_added_modified_or_deleted_binary_is_never_read_as_text(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo, base = binary_repo(tmp_path)
        (repo / "old.bin").unlink()
        (repo / "mod.bin").write_bytes(os.urandom(BIG))
        (repo / "new.bin").write_bytes(os.urandom(BIG))
        (repo / "feature.py").write_text("a = 1  # noqa\n", encoding="utf-8")
        calls = spy_on_git(monkeypatch)
        changes = {item.path: item for item in gates.changed_files(repo, base)}
        assert len(tree(repo, base)) == 64
        assert max(size for _, size in calls) < 1_000_000, [(argv[-6:], size) for argv, size in calls if size > 1e6]
        assert {name: item.status for name, item in changes.items()} == {
            "feature.py": "added",
            "mod.bin": "modified",
            "new.bin": "added",
            "old.bin": "deleted",
        }
        assert all(not changes[name].added and not changes[name].binary for name in ("mod.bin", "new.bin", "old.bin"))
        assert sorted(changes["feature.py"].added) == [1]  # the rest of the change is still read

    def test_a_binary_that_is_not_python_is_not_a_finding_and_a_binary_py_still_is(self, tmp_path: Path) -> None:
        repo, base = binary_repo(tmp_path)
        (repo / "new.bin").write_bytes(os.urandom(BIG))
        (repo / "model.py").write_bytes(b"a = 1\n\x00\x01\n")
        assert findings_of(repo, base) == [("model.py", "python file with a NUL byte: it cannot be scanned")]

    def test_the_exclusion_names_the_path_literally(self, tmp_path: Path) -> None:
        repo, base = binary_repo(tmp_path)
        (repo / "big[1].bin").write_bytes(os.urandom(BIG))
        (repo / "big1.bin").write_text("addopts = --no-cov\n", encoding="utf-8")  # a glob would hide this one
        assert findings_of(repo, base) == [("big1.bin", "--no-cov")]

    def test_a_python_or_config_file_over_the_cap_is_a_finding_other_files_are_skipped(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(gates, "MAX_DIFF_BYTES", 1000, raising=False)
        repo = make_repo(tmp_path)
        base = git(repo, "rev-parse", "HEAD")
        (repo / "feature.py").write_text("x = 1  # noqa\n" * 100, encoding="utf-8")
        (repo / "setup.cfg").write_text("[x]\n" + "a = 1\n" * 300, encoding="utf-8")
        (repo / "tools.sh").write_text("pytest --no-cov\n" * 100, encoding="utf-8")
        assert sorted(findings_of(repo, base)) == [
            ("feature.py", "file over 1000 bytes: it was not read, so it cannot be scanned"),
            ("setup.cfg", "file over 1000 bytes: it was not read, so it cannot be scanned"),
        ]

    def test_the_evidence_hash_follows_the_content_of_a_binary_it_does_not_read(self, tmp_path: Path) -> None:
        repo, base = binary_repo(tmp_path)
        clean = tree(repo, base)
        (repo / "mod.bin").write_bytes(os.urandom(BIG))
        changed_once = tree(repo, base)
        assert changed_once != clean and tree(repo, base) == changed_once
        (repo / "mod.bin").write_bytes(os.urandom(BIG))
        assert tree(repo, base) not in (clean, changed_once)
        (repo / "mod.bin").chmod(0o755)
        assert tree(repo, base) != changed_once


class TestGitlinksAreNeverRead:
    def test_a_nested_repository_next_to_a_changed_file_does_not_crash_and_loses_nothing(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path)
        base = git(repo, "rev-parse", "HEAD")
        nested = repo / "vendor" / "lib"
        nested.mkdir(parents=True)
        git(nested, "init", "-q", "-b", "main")
        (nested / "mod.py").write_text("y = 1\n", encoding="utf-8")
        git(nested, "add", "-A")
        git(nested, "commit", "-q", "-m", "inner")
        (repo / "feature.py").write_text("a = 1  # noqa\n", encoding="utf-8")
        changes = {item.path: item for item in gates.changed_files(repo, base)}
        assert sorted(changes) == ["feature.py", "vendor/lib"]
        assert changes["vendor/lib"].added == {} and not changes["vendor/lib"].binary
        assert sorted(changes["feature.py"].added) == [1]
        assert findings_of(repo, base) == [("feature.py", "noqa")]

    def test_a_real_submodule_is_one_changed_path_and_other_files_are_scanned(self, tmp_path: Path) -> None:
        source = make_repo(tmp_path / "source", {"lib.py": "z = 1\n"})
        repo = make_repo(tmp_path / "target")
        base = git(repo, "rev-parse", "HEAD")
        git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(source), "sub")
        (repo / "feature.py").write_text("a = 1  # noqa\n", encoding="utf-8")
        changes = {item.path: item for item in gates.changed_files(repo, base)}
        assert sorted(changes) == [".gitmodules", "feature.py", "sub"]
        assert findings_of(repo, base) == [("feature.py", "noqa")]

    def test_a_gitlink_is_not_sized_even_when_its_commit_is_unknown(self, monkeypatch: pytest.MonkeyPatch) -> None:
        asked: list[bytes] = []

        def fake(repo: Path, *arguments: str, **keywords: Any) -> bytes:
            asked.append(keywords["stdin"])
            return b"".join(f"{line} missing\n".encode() for line in keywords["stdin"].decode().split())

        monkeypatch.setattr(gates, "_git_bytes", fake)
        link = gates.RawChange("added", "0" * 40, "1" * 40, "sub", "000000", "160000")
        assert gates._oversized(Path("."), [link], {}) == []
        assert asked == []  # nothing was asked about the commit of a gitlink

    def test_a_missing_size_counts_as_zero(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(gates, "_git_bytes", lambda *a, **k: b"missing\n")
        item = gates.RawChange("added", "0" * 40, "2" * 40, "odd", "000000", "100644")
        assert gates._oversized(Path("."), [item], {}) == []

    def test_the_null_object_id_follows_the_length_of_the_id(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert gates._null_oid("a" * 40) == "0" * 40
        assert gates._null_oid("b" * 64) == "0" * 64
        asked: list[bytes] = []

        def fake(repo: Path, *arguments: str, **keywords: Any) -> bytes:
            asked.append(keywords["stdin"])
            return b"100\n"

        monkeypatch.setattr(gates, "_git_bytes", fake)
        item = gates.RawChange("added", "0" * 64, "c" * 64, "f.py", "000000", "100644")
        assert gates._oversized(Path("."), [item], {}) == []
        assert asked == [b"c" * 64 + b"\n"]  # the 64-zero id of a sha256 repository is not looked up


class TestCallerGitVariables:
    def test_config_variables_of_the_caller_reach_git(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        repo = make_repo(tmp_path)
        monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
        monkeypatch.setenv("GIT_CONFIG_KEY_0", "t09.key")
        monkeypatch.setenv("GIT_CONFIG_VALUE_0", "from-the-caller")
        assert gates._git(repo, "config", "--get", "t09.key") == "from-the-caller"

    def test_a_global_config_file_named_by_the_caller_is_read(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = make_repo(tmp_path)
        named = tmp_path / "global.cfg"
        named.write_text("[t09]\n\tkey = from-a-file\n", encoding="utf-8")
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(named))
        assert gates._git(repo, "config", "--get", "t09.key") == "from-a-file"

    def test_a_safe_directory_the_caller_supplies_is_still_listed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = make_repo(tmp_path)
        monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
        monkeypatch.setenv("GIT_CONFIG_KEY_0", "safe.directory")
        monkeypatch.setenv("GIT_CONFIG_VALUE_0", str(repo))
        assert gates._git(repo, "config", "--get-all", "safe.directory") == str(repo)

    def test_the_variables_that_choose_a_repository_are_still_dropped_with_config_kept(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = make_repo(tmp_path)
        decoy = make_repo(tmp_path / "decoy", {"other.py": "q = 1\n"})
        monkeypatch.setenv("GIT_DIR", str(decoy / ".git"))
        monkeypatch.setenv("GIT_COMMON_DIR", str(decoy / ".git"))
        monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
        monkeypatch.setenv("GIT_CONFIG_KEY_0", "t09.key")
        monkeypatch.setenv("GIT_CONFIG_VALUE_0", "kept")
        assert gates._git(repo, "rev-parse", "--show-toplevel") == str(repo.resolve())
        assert gates._git(repo, "config", "--get", "t09.key") == "kept"

    def test_the_prefix_settings_a_caller_supplies_cannot_change_the_paths(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = make_repo(tmp_path)
        base = git(repo, "rev-parse", "HEAD")
        (repo / "app.py").write_text("x = 2  # noqa\n", encoding="utf-8")
        for number, (key, value) in enumerate([("diff.noprefix", "true"), ("diff.mnemonicPrefix", "true")]):
            monkeypatch.setenv(f"GIT_CONFIG_KEY_{number}", key)
            monkeypatch.setenv(f"GIT_CONFIG_VALUE_{number}", value)
        monkeypatch.setenv("GIT_CONFIG_COUNT", "2")
        assert findings_of(repo, base) == [("app.py", "noqa")]


class TestUserConfigDoesNotShapeTheDiff:
    def test_inter_hunk_context_in_the_users_gitconfig_does_not_shift_line_numbers(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = tmp_path / "home"
        home.mkdir()
        (home / ".gitconfig").write_text("[diff]\n\tinterHunkContext = 3\n", encoding="utf-8")
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.delenv("GIT_CONFIG_GLOBAL", raising=False)
        monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
        lines = [f"l{number} = {number}\n" for number in range(1, 9)]
        repo = make_repo(tmp_path, {"feature.py": "".join(lines)})
        base = git(repo, "rev-parse", "HEAD")
        edited = list(lines)
        edited[1] = "l2 = 20\n"
        edited[4] = "l5 = 50  # noqa\n"
        (repo / "feature.py").write_text("".join(edited), encoding="utf-8")
        assert gates._git(repo, "config", "--get", "diff.interHunkContext") == "3"  # the user's value is in force
        changes = gates.changed_files(repo, base)
        assert [sorted(item.added) for item in changes] == [[2, 5]]
        assert [(item["file"], item["line"]) for item in scan(repo, base)[0]] == [("feature.py", 5)]

    def test_a_global_excludes_file_does_hide_a_file_from_the_snapshot(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Shown, not pinned: a global ignore file acts like a .gitignore (documented in the limits)."""
        excludes = tmp_path / "ignore"
        excludes.write_text("secret_*.py\n", encoding="utf-8")
        monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
        monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.excludesFile")
        monkeypatch.setenv("GIT_CONFIG_VALUE_0", str(excludes))
        repo = make_repo(tmp_path)
        base = git(repo, "rev-parse", "HEAD")
        (repo / "secret_x.py").write_text("x = 1  # noqa\n", encoding="utf-8")
        (repo / "plain.py").write_text("x = 1\n", encoding="utf-8")
        assert [item.path for item in gates.changed_files(repo, base)] == ["plain.py"]


class TestCastIsTypingCast:
    @pytest.mark.parametrize(
        "line",
        [
            'df = df.withColumn("a", F.col("a").cast("int"))',
            'query = "SELECT CAST(a AS INT) FROM t"',
            "value = np.cast(x)",
            "broadcast(x)",
        ],
    )
    def test_other_casts_are_not_findings(self, tmp_path: Path, line: str) -> None:
        repo = make_repo(tmp_path)
        base = git(repo, "rev-parse", "HEAD")
        (repo / "feature.py").write_text(f"a = 1\n{line}\n", encoding="utf-8")
        assert scan(repo, base) == ([], [])

    @pytest.mark.parametrize(
        "text",
        [
            "import typing\ny = typing.cast(int, x)\n",
            "from typing import cast\ny = cast(int, x)\n",
            "from typing import Any, cast\ny = cast(int, x)\n",
            "from typing import (\n    Any,\n    cast,\n)\ny = cast(int, x)\n",
            "from typing import cast as force\ny = force(int, x)\n",
            "import typing as t\ny = t.cast(int, x)\n",
            "from typing_extensions import cast\ny = cast(int, x)\n",
        ],
    )
    def test_typing_cast_in_every_spelling_is_a_finding_on_the_call_line(self, tmp_path: Path, text: str) -> None:
        repo = make_repo(tmp_path)
        base = git(repo, "rev-parse", "HEAD")
        (repo / "feature.py").write_text(text, encoding="utf-8")
        findings, _ = scan(repo, base)
        assert [item["detail"] for item in findings] == ["cast"], findings
        assert findings[0]["line"] == len(text.splitlines())

    def test_a_cast_function_of_the_file_itself_is_not_typing_cast(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path)
        base = git(repo, "rev-parse", "HEAD")
        (repo / "feature.py").write_text("def cast(x):\n    return x\n\n\ny = cast(1)\n", encoding="utf-8")
        assert scan(repo, base) == ([], [])


class TestPragmaOnGuards:
    @pytest.mark.parametrize(
        "line",
        [
            'if __name__ == "__main__":  # pragma: no cover',
            "if __name__ == '__main__':  # pragma: no cover",
            "if TYPE_CHECKING:  # pragma: no cover",
            "if typing.TYPE_CHECKING:  # pragma: no cover",
        ],
    )
    def test_a_pragma_on_a_main_or_type_checking_guard_is_information(self, tmp_path: Path, line: str) -> None:
        repo = make_repo(tmp_path)
        base = git(repo, "rev-parse", "HEAD")
        (repo / "feature.py").write_text(f"a = 1\n{line}\n    pass\n", encoding="utf-8")
        findings, info = scan(repo, base)
        assert findings == []
        assert [(item["code"], item["line"]) for item in info] == [("excluded-guard", 2)]

    @pytest.mark.parametrize(
        "line",
        [
            "def f():  # pragma: no cover",
            "if x:  # pragma: no cover",
            "if __name__ == '__main__' and x:  # pragma: no cover",
            "y = 1  # pragma: no cover",
        ],
    )
    def test_a_pragma_anywhere_else_stays_a_finding(self, tmp_path: Path, line: str) -> None:
        repo = make_repo(tmp_path)
        base = git(repo, "rev-parse", "HEAD")
        (repo / "feature.py").write_text(f"a = 1\n{line}\n    pass\n", encoding="utf-8")
        assert [item["detail"] for item in scan(repo, base)[0]] == ["pragma: no cover"]


class TestSubdirectoryCheck:
    def test_a_path_that_differs_from_the_disk_only_in_case_is_the_same_directory(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path)
        other_case = repo.parent / repo.name.upper()
        if not other_case.exists():
            pytest.skip("case-sensitive filesystem: the upper-case spelling is another path")
        assert gates._toplevel_problem(other_case) == ""
        assert gates.current_head(other_case) == git(repo, "rev-parse", "HEAD")

    def test_a_symlink_to_the_root_and_a_trailing_slash_are_the_same_directory(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path)
        link = tmp_path / "link"
        link.symlink_to(repo)
        assert gates._toplevel_problem(link) == ""
        assert gates._toplevel_problem(Path(str(repo) + "/")) == ""

    def test_when_the_directories_cannot_be_compared_the_resolved_paths_decide(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def unreadable(*_args: Any) -> bool:
            raise OSError("cannot stat")

        monkeypatch.setattr(gates.os.path, "samefile", unreadable)
        repo = make_repo(tmp_path, GATE_FILES)
        link = tmp_path / "link"
        link.symlink_to(repo)
        assert gates._toplevel_problem(link) == ""
        assert "gates-subdirectory" in gates._toplevel_problem(repo / "tests")

    def test_a_symlink_to_a_subdirectory_is_still_refused(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path, GATE_FILES)
        link = tmp_path / "link"
        link.symlink_to(repo / "tests")
        assert "gates-subdirectory" in gates._toplevel_problem(link)


class TestForcedAddIsLiteralAndPrivate:
    @pytest.mark.parametrize(("name", "decoy"), [("a[1].py", "a1.py"), ("*.py", "other.py"), ("q?.py", "qx.py")])
    def test_a_name_with_glob_characters_adds_only_itself(self, tmp_path: Path, name: str, decoy: str) -> None:
        repo = make_repo(tmp_path, {".gitignore": "gen/\n", "app.py": "x = 1\n"})
        base = git(repo, "rev-parse", "HEAD")
        (repo / "gen").mkdir()
        (repo / "gen" / name).write_text("y = 1  # noqa\n", encoding="utf-8")
        (repo / "gen" / decoy).write_text("z = 1  # noqa\n", encoding="utf-8")  # ignored and never added
        git(repo, "add", "-f", "--", f":(literal)gen/{name}")
        assert [item.path for item in gates.changed_files(repo, base)] == [f"gen/{name}"]

    def test_the_real_index_and_object_store_are_unchanged_by_a_run_over_forced_and_untracked_files(
        self, tmp_path: Path
    ) -> None:
        repo = make_repo(tmp_path, {".gitignore": "gen/\n", "app.py": "x = 1\n"})
        base = git(repo, "rev-parse", "HEAD")
        (repo / "gen").mkdir()
        (repo / "gen" / "mod.py").write_text("y = 1\n", encoding="utf-8")
        git(repo, "add", "-f", "gen/mod.py")
        git(repo, "commit", "-q", "-m", "force")
        (repo / "gen" / "mod.py").write_text("y = 2\n", encoding="utf-8")
        (repo / "fresh.py").write_text("w = " + str(os.urandom(8).hex()) + "\n", encoding="utf-8")
        before = (git(repo, "count-objects", "-v"), (repo / ".git" / "index").read_bytes())
        assert [item.path for item in gates.changed_files(repo, base)] == ["fresh.py", "gen/mod.py"]
        assert len(tree(repo, base)) == 64
        after = (git(repo, "count-objects", "-v"), (repo / ".git" / "index").read_bytes())
        assert after == before


README = [{"root": "target", "path": "README.md", "required": True}]


def patch_task(project: Path, **changes: Any) -> None:
    update_project_data(project, {"tasks": [{"id": "T01", **changes}]}, expected_revision=revision_of(project))


@pytest.fixture
def stamped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> "tuple[Path, Path]":
    """Like `gated`, in a project that stamps `started_at` on a first start (a project made after the gates)."""
    repo = make_repo(tmp_path, GATE_FILES)
    project = make_project(tmp_path, repo)
    approve(project, FULL_SET)
    monkeypatch.setattr(lib, "GATES_ENFORCED_FROM", "2020-01-01T00:00:00+00:00")  # after planning, as test_task_stamps
    start(project)
    assert "started_at" in raw_state(project)["tasks"][0]
    return project, repo


class TestOutputsLockFollowsTheFirstStart:
    def test_a_task_sent_back_to_todo_keeps_the_lock(self, stamped: "tuple[Path, Path]") -> None:
        project, _ = stamped
        patch_task(project, status="TODO")
        assert raw_state(project)["tasks"][0]["status"] == "TODO"
        before = snapshot_files(project)
        for change in ({"outputs": README}, {"effect": {"kind": "none", "description": None}}):
            text = refused_text(lambda: patch_task(project, **change))  # noqa: B023
            assert "task T01" in text and next(iter(change)) in text, text
        assert snapshot_files(project) == before

    def test_the_error_names_the_way_out(self, stamped: "tuple[Path, Path]") -> None:
        project, _ = stamped
        text = refused_text(lambda: patch_task(project, outputs=README))
        assert "skip the task and add a new one" in text, text

    def test_a_blocked_task_that_never_ran_may_be_replanned_and_one_that_did_may_not(
        self, stamped: "tuple[Path, Path]"
    ) -> None:
        project, _ = stamped
        update_project_data(
            project,
            {"tasks": [{"id": "T02", "status": "BLOCKED", "block_reason": "waiting"}]},
            expected_revision=revision_of(project),
        )
        assert "started_at" not in raw_state(project)["tasks"][1]
        update_project_data(
            project,
            {"tasks": [{"id": "T02", "outputs": [{"root": "target", "path": "other.py", "required": True}]}]},
            expected_revision=revision_of(project),
        )
        patch_task(project, status="BLOCKED", block_reason="waiting")
        assert "cannot change" in refused_text(lambda: patch_task(project, outputs=README))

    def test_without_start_stamps_a_blocked_task_is_treated_as_started(self, gated: "tuple[Path, Path]") -> None:
        project, _ = gated
        assert "started_at" not in raw_state(project)["tasks"][0]
        patch_task(project, status="BLOCKED", block_reason="waiting")
        assert "cannot change" in refused_text(lambda: patch_task(project, outputs=README))

    def test_a_skipped_code_task_is_not_refused_and_the_next_task_can_be_planned(
        self, stamped: "tuple[Path, Path]"
    ) -> None:
        project, _ = stamped
        patch_task(project, status="SKIPPED", skip_reason="replaced by a new task")
        assert raw_state(project)["tasks"][0]["status"] == "SKIPPED"
        update_project_data(
            project, {"tasks": [{**task_plan("T03"), "status": "TODO"}]}, expected_revision=revision_of(project)
        )
        assert [item["id"] for item in raw_state(project)["tasks"]] == ["T01", "T02", "T03"]

    def test_a_project_without_gates_is_not_locked(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        project = make_project(tmp_path)
        assert "gates" not in raw_state(project)
        monkeypatch.setattr(lib, "GATES_ENFORCED_FROM", "2020-01-01T00:00:00+00:00")
        start(project)
        assert "started_at" in raw_state(project)["tasks"][0]
        patch_task(project, outputs=README)
        assert raw_state(project)["tasks"][0]["outputs"] == README


class TestGateRunRefusesATaskThatIsNotACodeTask:
    def test_a_running_prose_task_is_refused_with_a_named_error_and_the_way_out(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path, GATE_FILES)
        project = make_project(tmp_path, repo)
        approve(project, FULL_SET)
        start(project, "T02")
        before = snapshot_files(project)
        text = refused_text(lambda: run_gates(project, "T02"))
        assert text.startswith("gates-not-code-task: ") and "T02" in text, text
        assert "skip the task and add a new one" in text, text
        assert snapshot_files(project) == before

    def test_a_code_task_is_still_run(self, gated: "tuple[Path, Path]") -> None:
        project, repo = gated
        work(repo)
        assert run_gates(project)["passed"] is True


class TestNoExecutableLinesIsNotClaimedWithoutAMeasurement:
    def test_a_failed_tests_command_leaves_no_such_claim(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path, GATE_FILES)
        project = make_project(tmp_path, repo)
        failing = {"id": "tests", "kind": "tests", "argv": fake_pytest(tmp_path, "raise SystemExit(3)")}
        approve(project, [ok_command("lint", "lint"), ok_command("types", "types"), failing])
        start(project)
        (repo / "tools.sh").write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
        result = run_gates(project)
        assert result["passed"] is False
        assert "no-executable-lines" not in [item["code"] for item in result["scan"]["info"]]

    def test_an_unreadable_coverage_report_leaves_no_such_claim(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path, GATE_FILES)
        project = make_project(tmp_path, repo)
        silent = {"id": "tests", "kind": "tests", "argv": fake_pytest(tmp_path, "pass")}
        approve(project, [ok_command("lint", "lint"), ok_command("types", "types"), silent])
        start(project)
        (repo / "tools.sh").write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
        result = run_gates(project)
        assert any("coverage-format" in item for item in result["failures"]), result["failures"]
        assert "no-executable-lines" not in [item["code"] for item in result["scan"]["info"]]


def make_source(root: Path) -> Path:
    return make_repo(root / "source", {"lib.py": "z = 1\n"})


def add_submodule(repo: Path, source: Path, name: str) -> None:
    git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(source), name)


def gitlink_checks(repo: Path, base: str) -> "dict[str, Any]":
    """Every reader of the changed files, run over one change set; a gitlink must give none of them a finding."""
    changes = gates.changed_files(repo, base)
    return {
        "scan": gates.scan_changes(repo, changes)[0],
        "config": gates.scan_config(repo, base, changes),
        "coverage": gates.diff_coverage(repo, changes, coverage_json({}))["failures"],
        "complexity": gates.touched_complexity(repo, changes)["failures"],
    }


class TestFilesUnderAGitlinkPath:
    def test_a_submodule_replaced_by_real_files_is_scanned(self, tmp_path: Path) -> None:
        source = make_source(tmp_path)
        repo = make_repo(tmp_path / "target")
        add_submodule(repo, source, "sub")
        base = commit_all(repo, "submodule")
        git(repo, "rm", "-q", "-f", "sub")
        (repo / "sub").mkdir(exist_ok=True)
        (repo / "sub" / "a.py").write_text("a = 1  # noqa\n", encoding="utf-8")
        changes = {item.path: item for item in gates.changed_files(repo, base)}
        assert sorted(changes) == [".gitmodules", "sub", "sub/a.py"]
        assert changes["sub"].gitlink and changes["sub"].status == "deleted"
        assert not changes["sub/a.py"].gitlink and sorted(changes["sub/a.py"].added) == [1]
        assert findings_of(repo, base) == [("sub/a.py", "noqa")]

    def test_a_directory_replaced_by_a_submodule_shows_its_deleted_files(self, tmp_path: Path) -> None:
        source = make_source(tmp_path)
        repo = make_repo(tmp_path / "target", {"sub/a.py": "a = 1\n", "sub/test_x.py": "def test_x():\n    pass\n"})
        base = git(repo, "rev-parse", "HEAD")
        git(repo, "rm", "-q", "-r", "-f", "sub")
        add_submodule(repo, source, "sub")
        changes = {item.path: item for item in gates.changed_files(repo, base)}
        assert sorted(changes) == [".gitmodules", "sub", "sub/a.py", "sub/test_x.py"]
        assert changes["sub"].gitlink and changes["sub"].status == "added"
        assert changes["sub/a.py"].status == "deleted" and changes["sub/test_x.py"].status == "deleted"
        assert ("test-deleted", "sub/test_x.py") in [(i["code"], i["file"]) for i in scan(repo, base)[1]]


class TestAGitlinkIsNeverRead:
    @pytest.mark.parametrize("name", ["x.py", "pyproject.toml", "conftest.py", "ruff.toml"])
    def test_a_gitlink_at_a_scanned_name_gives_no_finding(self, tmp_path: Path, name: str) -> None:
        source = make_source(tmp_path)
        repo = make_repo(tmp_path / "target")
        base = git(repo, "rev-parse", "HEAD")
        add_submodule(repo, source, name)
        changes = {item.path: item for item in gates.changed_files(repo, base)}
        assert changes[name].added == {}  # the `Subproject commit` line is not code
        assert gitlink_checks(repo, base) == {"scan": [], "config": [], "coverage": [], "complexity": []}
        assert scan(repo, base)[1] == []  # not even the `conftest-changed` note: a gitlink is no fixture file

    @pytest.mark.parametrize("name", ["x.py", "pyproject.toml"])
    def test_a_deleted_gitlink_at_a_scanned_name_gives_no_finding(self, tmp_path: Path, name: str) -> None:
        source = make_source(tmp_path)
        repo = make_repo(tmp_path / "target")
        add_submodule(repo, source, name)
        base = commit_all(repo, "submodule")
        git(repo, "rm", "-q", "-f", name)
        changes = {item.path: item for item in gates.changed_files(repo, base)}
        assert changes[name].status == "deleted"
        assert gitlink_checks(repo, base) == {"scan": [], "config": [], "coverage": [], "complexity": []}

    def test_a_file_turned_into_a_gitlink_and_back_keeps_each_side_right(self, tmp_path: Path) -> None:
        source = make_source(tmp_path)
        repo = make_repo(tmp_path / "target")
        base = git(repo, "rev-parse", "HEAD")
        git(repo, "rm", "-q", "-f", "app.py")
        add_submodule(repo, source, "app.py")
        assert gitlink_checks(repo, base) == {"scan": [], "config": [], "coverage": [], "complexity": []}
        back = commit_all(repo, "gitlink")
        git(repo, "rm", "-q", "-f", "app.py")
        (repo / "app.py").write_text("y = 1  # noqa\n", encoding="utf-8")
        assert findings_of(repo, back) == [("app.py", "noqa")]  # a real file at a gitlink path is scanned
        assert gitlink_checks(repo, back)["coverage"] == [
            "coverage-missing: the run did not measure changed source file(s): app.py"
        ]

    def test_a_finish_with_only_a_gitlink_change_has_nothing_to_report(self, tmp_path: Path) -> None:
        source = make_source(tmp_path)
        repo = make_repo(tmp_path / "target")
        base = git(repo, "rev-parse", "HEAD")
        add_submodule(repo, source, "vendor")
        changes = gates.changed_files(repo, base)
        assert [item.path for item in changes] == [".gitmodules", "vendor"]
        assert scan(repo, base)[0] == []
        assert gates.touched_complexity(repo, changes)["touched"] == 0


class TestASubmoduleThatIsNotCheckedOut:
    def test_an_empty_directory_at_a_gitlink_is_no_change(self, tmp_path: Path) -> None:
        source = make_source(tmp_path)
        repo = make_repo(tmp_path / "target")
        add_submodule(repo, source, "sub")
        base = commit_all(repo, "submodule")
        git(repo, "submodule", "deinit", "-q", "-f", "sub")
        assert (repo / "sub").is_dir() and not any((repo / "sub").iterdir())  # the fixture is what it claims
        assert gates.changed_files(repo, base) == []


class TestSubmoduleCommitsReachTheEvidenceHash:
    @pytest.mark.parametrize("ignore", [None, "all"])
    def test_a_changed_submodule_commit_changes_the_hash(self, tmp_path: Path, ignore: "str | None") -> None:
        source = make_source(tmp_path)
        repo = make_repo(tmp_path / "target")
        base = git(repo, "rev-parse", "HEAD")
        add_submodule(repo, source, "sub")
        if ignore:
            git(repo, "config", "diff.ignoreSubmodules", ignore)
            git(repo, "config", "submodule.sub.ignore", ignore)
            git(repo, "config", "-f", ".gitmodules", "submodule.sub.ignore", ignore)
        before = tree(repo, base)
        inner = repo / "sub"
        (inner / "more.py").write_text("m = 1\n", encoding="utf-8")
        git(inner, "add", "-A")
        git(inner, "commit", "-q", "-m", "inner")
        assert tree(repo, base) != before

    def test_the_diff_options_pin_ignore_submodules(self) -> None:
        assert "--ignore-submodules=none" in gates.DIFF_OPTIONS


class TestAnEmptyNestedRepository:
    def test_it_stops_the_gate_with_a_workspace_error_and_never_crashes(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path)
        base = git(repo, "rev-parse", "HEAD")
        (repo / "empty").mkdir()
        git(repo / "empty", "init", "-q", "-b", "main")
        with pytest.raises(WorkspaceError, match=r"^git add failed in .*: fatal: adding files failed$"):
            gates.changed_files(repo, base)


# --- c11: a target worktree recorded from a repository subdirectory ---------------------------------------------


def committed_subdirectory(tmp_path: Path) -> "tuple[Path, Path]":
    """A repository with a committed `services/api` directory, and a linked worktree of it."""
    repository = make_repository(tmp_path)
    (repository / "services" / "api").mkdir(parents=True)
    (repository / "services" / "api" / "app.py").write_text("x = 1\n", encoding="utf-8")
    git(repository, "add", "-A")
    git(repository, "commit", "-q", "-m", "services")
    return repository, add_worktree(repository)


class TestRecordFromASubdirectory:
    def test_a_created_worktree_is_recorded_from_a_repository_subdirectory(self, tmp_path: Path) -> None:
        repository, linked = committed_subdirectory(tmp_path)
        project = worktree_project(tmp_path, repository / "services" / "api")
        record_worktree(project, linked)
        state = raw_state(project)
        assert state["working_directory"] == str(linked.resolve() / "services" / "api")
        assert state["worktrees"][0]["path"] == str(linked.resolve())
        assert validate_v4_state(state, project, check_files=True).errors == []

    def test_an_existing_worktree_is_recorded_from_a_directory_below_itself(self, tmp_path: Path) -> None:
        _, linked = committed_subdirectory(tmp_path)
        project = worktree_project(tmp_path, linked / "services")
        record_worktree(project, linked, kind="existing")
        assert raw_state(project)["working_directory"] == str(linked.resolve() / "services")

    def test_the_worktree_root_itself_still_records_the_root(self, tmp_path: Path) -> None:
        repository, linked = committed_subdirectory(tmp_path)
        project = worktree_project(tmp_path, repository)
        record_worktree(project, linked)
        assert raw_state(project)["working_directory"] == str(linked.resolve())

    def test_a_stray_directory_is_still_refused(self, tmp_path: Path) -> None:
        repository, linked = committed_subdirectory(tmp_path)
        stray = tmp_path / "elsewhere"
        stray.mkdir()
        for target in (stray, tmp_path / "repo-other"):
            target.mkdir(exist_ok=True)
            project = worktree_project(tmp_path / target.name, target)
            worktree_refused(project, "must be recorded from its repository", record_worktree, linked)
        project = worktree_project(tmp_path / "existing", repository / "services")
        worktree_refused(project, "must be recorded from its repository", record_worktree, linked, kind="existing")

    def test_a_subdirectory_that_the_worktree_lacks_is_refused_by_name(self, tmp_path: Path) -> None:
        repository, linked = committed_subdirectory(tmp_path)
        (repository / "scratch" / "deep").mkdir(parents=True)
        project = worktree_project(tmp_path, repository / "scratch" / "deep")
        worktree_refused(
            project, rf"working directory does not exist in the worktree: {linked.resolve()}/scratch/deep",
            record_worktree, linked,
        )
        assert raw_state(project).get("worktrees", []) == []

    def test_a_sibling_whose_name_starts_with_the_root_is_not_below_it(self, tmp_path: Path) -> None:
        repository, linked = committed_subdirectory(tmp_path)
        sibling = Path(f"{repository}-extra")
        sibling.mkdir()
        project = worktree_project(tmp_path / "p", sibling)
        worktree_refused(project, "must be recorded from its repository", record_worktree, linked)

    def test_removing_the_worktree_returns_to_the_same_subdirectory_of_the_repository(self, tmp_path: Path) -> None:
        repository, linked = committed_subdirectory(tmp_path)
        project = worktree_project(tmp_path, repository / "services" / "api")
        record_worktree(project, linked)
        git(repository, "worktree", "remove", "--force", str(linked))
        close_worktree(project, linked, "remove")
        state = raw_state(project)
        assert state["working_directory"] == str(repository / "services" / "api")
        assert validate_v4_state(state, project, check_files=True).errors == []

    def test_removal_falls_back_to_the_repository_when_the_subdirectory_is_not_in_the_main_checkout(
        self, tmp_path: Path
    ) -> None:
        repository, linked = committed_subdirectory(tmp_path)
        project = worktree_project(tmp_path, repository / "services" / "api")
        record_worktree(project, linked)
        git(repository, "worktree", "remove", "--force", str(linked))
        shutil.rmtree(repository / "services")
        close_worktree(project, linked, "remove")
        assert raw_state(project)["working_directory"] == str(repository)

    def test_removal_of_a_root_recorded_target_still_returns_the_repository(self, tmp_path: Path) -> None:
        repository, linked = committed_subdirectory(tmp_path)
        project = worktree_project(tmp_path, repository)
        record_worktree(project, linked)
        git(repository, "worktree", "remove", "--force", str(linked))
        close_worktree(project, linked, "remove")
        assert raw_state(project)["working_directory"] == str(repository)


class TestValidationAcceptsADirectoryBelowTheTarget:
    @staticmethod
    def errors(project: Path, working_directory: str, **changes: Any) -> "list[str]":
        state = raw_state(project)
        state["worktrees"] = [worktree_entry(Path("/wt/a"), repository="/main", **changes)]
        state["working_directory"] = working_directory
        return validate_v4_state(state, project, check_files=False).errors

    def test_the_path_and_a_directory_below_it_are_accepted_while_it_stands(self, tmp_path: Path) -> None:
        project = make_project(tmp_path)
        assert self.errors(project, "/wt/a") == []
        assert self.errors(project, "/wt/a/services/api") == []

    def test_a_sibling_prefix_and_a_parent_are_refused(self, tmp_path: Path) -> None:
        project = make_project(tmp_path)
        for wrong in ("/wt/ab", "/wt", "/main/services"):
            errors = self.errors(project, wrong)
            assert any("requires working_directory /wt/a" in item for item in errors), (wrong, errors)

    def test_the_repository_and_a_directory_below_it_are_accepted_once_removed(self, tmp_path: Path) -> None:
        project = make_project(tmp_path)
        closure = {"decision": "remove", "dirty": [], "observed_at": "2026-01-02T10:00:00+00:00", **USER}
        removed = {"status": "removed", "closure": closure}
        assert self.errors(project, "/main", **removed) == []
        assert self.errors(project, "/main/services/api", **removed) == []
        errors = self.errors(project, "/wt/a/services", **removed)
        assert any("requires working_directory /main" in item for item in errors), errors


# --- c11: gates follow the recorded worktree that holds the task outputs ----------------------------------------


def clone_of(repo: Path, name: str = "second") -> Path:
    clone = repo.parent / name
    subprocess.run(["git", "clone", "-q", str(repo), str(clone)], check=True, capture_output=True, env=GIT_ENV)
    return clone


def two_worktrees(tmp_path: Path, **second: Any) -> "tuple[dict[str, Any], Path, Path, str]":
    """State with a target worktree and an additional clone that shares the base commit."""
    repo = make_repo(tmp_path, GATE_FILES)
    clone = clone_of(repo)
    state = {
        "working_directory": str(repo),
        "worktrees": [worktree_entry(repo), worktree_entry(clone, role="additional", **second)],
    }
    return state, repo, clone, git(repo, "rev-parse", "HEAD")


def touch(root: Path, relative: str = "app.py") -> None:
    (root / relative).parent.mkdir(parents=True, exist_ok=True)
    (root / relative).write_text("changed = True\n", encoding="utf-8")


SPANNING_OUTPUTS = [
    {"root": "target", "path": "app.py", "required": True},
    {"root": "second", "path": "lib.py", "required": True},
]


def spanning_task_plan(effect_kind: str = "local_write") -> dict[str, Any]:
    task = task_plan("T01", copy.deepcopy(SPANNING_OUTPUTS))
    task["effect"] = {"kind": effect_kind, "description": "Edit"}
    return task


class TestTaskWorktree:
    def test_no_candidate_gives_none(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path)
        base = git(repo, "rev-parse", "HEAD")
        task = task_plan("T01")
        gone = worktree_entry(repo, path=str(tmp_path / "gone"))
        removed = worktree_entry(repo, status="removed")
        plain = worktree_entry(repo, kind="none", repository=None)
        for entries in ([], [gone], [removed], [plain], ["x"], [worktree_entry(repo, path=3)]):
            state = {"working_directory": str(repo), "worktrees": entries}
            assert gates.task_worktree(state, task, base) is None, entries
        assert gates.task_worktree({"working_directory": str(repo)}, task, base) is None

    def test_one_candidate_is_used_whatever_its_role(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path)
        state = {"working_directory": str(repo), "worktrees": [worktree_entry(repo, role="additional")]}
        assert gates.task_worktree(state, task_plan("T01"), git(repo, "rev-parse", "HEAD")) == repo

    def test_a_candidate_without_the_base_commit_is_dropped(self, tmp_path: Path) -> None:
        state, _, clone, base = two_worktrees(tmp_path)
        other = make_repo(tmp_path / "unrelated", {"z.py": "z = 1\n"})
        state["worktrees"].insert(0, worktree_entry(other, path=str(other), repository=str(other), role="target"))
        touch(clone)
        assert gates.task_worktree(state, task_plan("T01"), base) == clone

    def test_the_one_candidate_that_holds_the_base_is_used_without_reading_a_diff(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = make_repo(tmp_path, GATE_FILES)
        other = make_repo(tmp_path / "unrelated", {"z.py": "z = 1\n"})
        state = {
            "working_directory": str(repo),
            "worktrees": [
                worktree_entry(other, path=str(other), repository=str(other), role="target"),
                worktree_entry(repo, role="additional"),
            ],
        }

        def unread(*_args: Any) -> list[Any]:
            raise AssertionError("a lone survivor needs no diff")

        monkeypatch.setattr(gates, "changed_files", unread)
        assert gates.task_worktree(state, task_plan("T01"), git(repo, "rev-parse", "HEAD")) == repo

    def test_all_candidates_without_the_base_are_a_problem_naming_them_and_the_base(self, tmp_path: Path) -> None:
        state, repo, clone, _ = two_worktrees(tmp_path)
        with pytest.raises(WorkspaceError, match=r"gates-no-base: .*" + str(repo) + ".*" + str(clone) + ".*" + BASE):
            gates.task_worktree(state, task_plan("T01"), BASE)

    def test_the_worktree_that_holds_the_output_wins_over_the_target_role(self, tmp_path: Path) -> None:
        state, repo, clone, base = two_worktrees(tmp_path)
        touch(clone)
        assert gates.task_worktree(state, task_plan("T01"), base) == clone
        touch(repo, "unrelated.py")
        assert gates.task_worktree(state, task_plan("T01"), base) == clone

    def test_a_directory_output_matches_a_path_below_it(self, tmp_path: Path) -> None:
        state, repo, clone, base = two_worktrees(tmp_path)
        task = task_plan("T01", [{"root": "target", "path": "src/", "required": True}])
        touch(clone, "src/deep/new.py")
        assert gates.task_worktree(state, task, base) == clone
        near = task_plan("T01", [{"root": "target", "path": "sr", "required": True}])
        assert gates.task_worktree(state, near, base) == repo

    def test_changes_in_both_or_neither_fall_back_to_the_target_role(self, tmp_path: Path) -> None:
        state, repo, clone, base = two_worktrees(tmp_path)
        assert gates.task_worktree(state, task_plan("T01"), base) == repo
        touch(repo)
        touch(clone)
        assert gates.task_worktree(state, task_plan("T01"), base) == repo

    def test_only_required_target_outputs_decide(self, tmp_path: Path) -> None:
        state, repo, clone, base = two_worktrees(tmp_path)
        touch(clone)
        for output in (
            {"root": "target", "path": "app.py", "required": False},
            {"root": "workspace", "path": "app.py", "required": True},
        ):
            assert gates.task_worktree(state, task_plan("T01", [output]), base) == repo, output

    def test_outputs_resolve_under_the_working_directory(self, tmp_path: Path) -> None:
        state, repo, clone, base = two_worktrees(tmp_path)
        state["working_directory"] = str(clone / "pkg")
        touch(clone, "app.py")  # the output is `pkg/app.py`, not `app.py` at the root
        assert gates.task_worktree(state, task_plan("T01"), base) == repo
        touch(clone, "pkg/app.py")
        assert gates.task_worktree(state, task_plan("T01"), base) == clone

    def test_a_working_directory_outside_the_candidate_matches_nothing(self, tmp_path: Path) -> None:
        state, repo, clone, base = two_worktrees(tmp_path)
        state["working_directory"] = str(tmp_path / "elsewhere")
        touch(clone)
        assert gates.task_worktree(state, task_plan("T01"), base) == repo

    def test_no_target_entry_and_no_decision_is_ambiguous_and_names_the_candidates(self, tmp_path: Path) -> None:
        state, repo, clone, base = two_worktrees(tmp_path)
        state["worktrees"][0]["role"] = "additional"
        with pytest.raises(WorkspaceError, match=r"gates-ambiguous-worktree: .*" + str(repo) + ".*" + str(clone)):
            gates.task_worktree(state, task_plan("T01"), base)

    def test_a_missing_target_directory_beside_another_candidate_is_a_refusal_naming_it(
        self, tmp_path: Path
    ) -> None:
        state, repo, clone, base = two_worktrees(tmp_path)
        touch(clone)
        shutil.rmtree(repo)
        pattern = "gates-missing-worktree: the recorded target worktree " + re.escape(str(repo)) + " is missing"
        with pytest.raises(WorkspaceError, match=pattern):
            gates.task_worktree(state, task_plan("T01"), base)

    def test_the_missing_target_remedy_says_the_entry_is_removed_first(self, tmp_path: Path) -> None:
        state, repo, clone, base = two_worktrees(tmp_path)
        touch(clone)
        shutil.rmtree(repo)
        with pytest.raises(WorkspaceError) as caught:
            gates.task_worktree(state, task_plan("T01"), base)
        assert str(caught.value).endswith(
            "The missing entry is removed first; then restore it or record another target"
        ), str(caught.value)

    def test_a_present_target_or_a_lone_additional_is_unchanged_by_the_missing_target_check(
        self, tmp_path: Path
    ) -> None:
        state, repo, clone, base = two_worktrees(tmp_path)
        assert gates.task_worktree(state, task_plan("T01"), base) == repo
        del state["worktrees"][0]  # only an additional entry is recorded
        assert gates.task_worktree(state, task_plan("T01"), base) == clone
        state["worktrees"].insert(0, worktree_entry(repo, status="removed"))
        shutil.rmtree(repo)  # a removed target is not missing
        assert gates.task_worktree(state, task_plan("T01"), base) == clone

    @pytest.mark.parametrize("changed", ["neither", "target", "second", "both"])
    def test_a_task_spanning_two_worktrees_is_refused_whatever_changed(
        self, tmp_path: Path, changed: str
    ) -> None:
        state, repo, clone, base = two_worktrees(tmp_path / changed, name="second")
        if changed in ("target", "both"):
            touch(repo)
        if changed in ("second", "both"):
            touch(clone, "lib.py")
        with pytest.raises(WorkspaceError) as caught:
            gates.task_worktree(state, spanning_task_plan(), base)
        text = str(caught.value)
        assert "gates-ambiguous-worktree" in text, text
        assert str(repo) in text and str(clone) in text, text
        assert "split" in text, text

    def test_a_spanning_task_is_refused_even_when_the_second_worktree_lacks_the_base(self, tmp_path: Path) -> None:
        state, repo, _, _base = two_worktrees(tmp_path, name="second")
        other = make_repo(tmp_path / "unrelated", {"z.py": "z = 1\n"})
        state["worktrees"][1] = worktree_entry(other, role="additional", name="second")
        with pytest.raises(WorkspaceError) as caught:
            gates.task_worktree(state, spanning_task_plan(), git(repo, "rev-parse", "HEAD"))
        text = str(caught.value)
        assert "gates-ambiguous-worktree" in text, text
        assert str(repo) in text and str(other) in text, text
        assert "split" in text, text

    def test_an_external_effect_task_spanning_two_worktrees_is_refused(self, tmp_path: Path) -> None:
        state, repo, clone, base = two_worktrees(tmp_path, name="second")
        touch(clone, "lib.py")
        with pytest.raises(WorkspaceError, match="gates-ambiguous-worktree") as caught:
            gates.task_worktree(state, spanning_task_plan("external"), base)
        text = str(caught.value)
        assert str(repo) in text and str(clone) in text and "split" in text, text

    def test_non_spanning_outputs_keep_todays_pick(self, tmp_path: Path) -> None:
        state, repo, clone, base = two_worktrees(tmp_path / "optional", name="second")
        touch(repo)
        touch(clone, "lib.py")
        optional = task_plan(
            "T01",
            [
                {"root": "target", "path": "app.py", "required": True},
                {"root": "second", "path": "lib.py", "required": False},
            ],
        )
        assert gates.task_worktree(state, optional, base) == repo
        prose = task_plan(
            "T01",
            [
                {"root": "target", "path": "app.py", "required": True},
                {"root": "second", "path": "NOTES.md", "required": True},
            ],
        )
        assert gates.task_worktree(state, prose, base) == repo
        assert gates.task_worktree(state, task_plan("T01"), base) == repo

    def test_an_output_under_a_removed_named_root_does_not_span(self, tmp_path: Path) -> None:
        state, repo, _clone, base = two_worktrees(tmp_path, name="second", status="removed")
        assert gates.task_worktree(state, spanning_task_plan(), base) == repo

    def test_a_removed_target_with_one_eligible_named_entry_gates_in_that_entry(self, tmp_path: Path) -> None:
        state, repo, clone, base = two_worktrees(tmp_path, name="second")
        state["worktrees"][0] = worktree_entry(repo, status="removed")
        touch(clone, "lib.py")
        assert gates.task_worktree(state, spanning_task_plan(), base) == clone

    def test_a_git_failure_reading_the_changes_is_gates_stale(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        state, _, _, base = two_worktrees(tmp_path)

        def broken(*_args: Any) -> list[Any]:
            raise WorkspaceError("git add failed")

        monkeypatch.setattr(gates, "changed_files", broken)
        with pytest.raises(WorkspaceError, match=r"gates-stale: the tree cannot be read \(git add failed\)"):
            gates.task_worktree(state, task_plan("T01"), base)


class TestSpanningWorktreeValidation:
    """A live task whose required code outputs span two recorded worktrees is refused by both validators."""

    TARGET_PATH = "/wt/target"
    SECOND_PATH = "/wt/second"

    @classmethod
    def build(
        cls,
        tmp_path: Path,
        *,
        status: str = "TODO",
        outputs: "list[dict[str, Any]] | None" = None,
        effect_kind: str = "local_write",
        second_status: str = "active",
    ) -> "tuple[Path, dict[str, Any]]":
        project = make_project(tmp_path)
        state = raw_state(project)
        second = worktree_entry(
            Path(cls.SECOND_PATH),
            repository="/main-second",
            path=cls.SECOND_PATH,
            role="additional",
            name="second",
            status=second_status,
        )
        if second_status == "removed":
            second["closure"] = {
                "decision": "remove",
                "dirty": [],
                "observed_at": "2026-01-02T10:00:00+00:00",
                **USER,
            }
        state["worktrees"] = [
            worktree_entry(Path(cls.TARGET_PATH), repository="/main-target", path=cls.TARGET_PATH, role="target"),
            second,
        ]
        state["working_directory"] = cls.TARGET_PATH
        task = next(item for item in state["tasks"] if item["id"] == "T01")
        task["status"] = status
        task["outputs"] = copy.deepcopy(SPANNING_OUTPUTS) if outputs is None else outputs
        task["effect"] = {"kind": effect_kind, "description": "Edit"}
        task["skip_reason"] = "not needed" if status == "SKIPPED" else None
        task["block_reason"] = "waiting" if status == "BLOCKED" else None
        if "block_generation" in task:
            task["block_generation"] = 1
        if "assignment_counter" in task:
            task["assignment_counter"] = 1
        if status == "DONE":
            task["evidence"] = [{"root": "workspace", "path": "evidence.md", "anchor": None}]
        state["current_tasks"] = ["T01"] if status == "RUNNING" else []
        if status == "RUNNING":
            state["status"] = "EXECUTING"
        return project, state

    @staticmethod
    def as_v3(state: dict[str, Any]) -> dict[str, Any]:
        converted = copy.deepcopy(state)
        converted["schema_version"] = 3
        converted.pop("execution", None)
        converted.pop("gates", None)
        for task in converted["tasks"]:
            for field_name in list(task):
                if field_name not in lib.TASK_FIELDS:
                    del task[field_name]
        return converted

    def spanning_errors(self, errors: "list[str]") -> "list[str]":
        return [
            error
            for error in errors
            if "T01" in error and "split" in error and self.TARGET_PATH in error and self.SECOND_PATH in error
        ]

    @pytest.mark.parametrize("status", ["TODO", "RUNNING", "BLOCKED"])
    @pytest.mark.parametrize("version", [3, 4])
    def test_a_spanning_live_task_is_refused_by_both_validators(
        self, tmp_path: Path, status: str, version: int
    ) -> None:
        project, state = self.build(tmp_path, status=status)
        if version == 3:
            errors = validate_v3_state(self.as_v3(state), project, check_files=False).errors
        else:
            errors = validate_v4_state(state, project, check_files=False).errors
        assert self.spanning_errors(errors), errors

    def test_the_migration_entry_calls_v3_without_already_done_and_still_refuses(self, tmp_path: Path) -> None:
        # `apply_migration` validates its candidate through `validate_v3_state` with no `already_done`
        # (workspace_lib.py), so a live spanning task must be refused there too, not bypassed.
        project, state = self.build(tmp_path, status="TODO")
        errors = validate_v3_state(self.as_v3(state), project, check_files=False, already_done=None).errors
        assert self.spanning_errors(errors), errors

    @pytest.mark.parametrize("version", [3, 4])
    def test_an_external_effect_task_spanning_two_worktrees_is_refused(self, tmp_path: Path, version: int) -> None:
        project, state = self.build(tmp_path, status="TODO", effect_kind="external")
        if version == 3:
            errors = validate_v3_state(self.as_v3(state), project, check_files=False).errors
        else:
            errors = validate_v4_state(state, project, check_files=False).errors
        assert self.spanning_errors(errors), errors

    @pytest.mark.parametrize("version", [3, 4])
    @pytest.mark.parametrize(
        "outputs",
        [
            [
                {"root": "target", "path": "app.py", "required": True},
                {"root": "second", "path": "lib.py", "required": False},
            ],
            [
                {"root": "target", "path": "app.py", "required": True},
                {"root": "second", "path": "NOTES.md", "required": True},
            ],
            [{"root": "target", "path": "app.py", "required": True}],
        ],
    )
    def test_non_spanning_outputs_are_not_refused(
        self, tmp_path: Path, version: int, outputs: "list[dict[str, Any]]"
    ) -> None:
        project, state = self.build(tmp_path, status="TODO", outputs=outputs)
        errors = (
            validate_v3_state(self.as_v3(state), project, check_files=False).errors
            if version == 3
            else validate_v4_state(state, project, check_files=False).errors
        )
        assert self.spanning_errors(errors) == [], errors

    @pytest.mark.parametrize("version", [3, 4])
    def test_an_output_under_a_removed_named_root_does_not_span(self, tmp_path: Path, version: int) -> None:
        project, state = self.build(tmp_path, status="TODO", second_status="removed")
        errors = (
            validate_v3_state(self.as_v3(state), project, check_files=False).errors
            if version == 3
            else validate_v4_state(state, project, check_files=False).errors
        )
        assert self.spanning_errors(errors) == [], errors

    @pytest.mark.parametrize("version", [3, 4])
    @pytest.mark.parametrize("status", ["DONE", "SKIPPED"])
    def test_a_finished_spanning_task_is_not_refused(self, tmp_path: Path, version: int, status: str) -> None:
        project, state = self.build(tmp_path, status=status)
        errors = (
            validate_v3_state(self.as_v3(state), project, check_files=False).errors
            if version == 3
            else validate_v4_state(state, project, check_files=False).errors
        )
        assert self.spanning_errors(errors) == [], errors

    def test_the_span_helper_tolerates_malformed_state_and_tasks(self, tmp_path: Path) -> None:
        _project, state = self.build(tmp_path, status="TODO")
        for malformed in (None, "state", [], {}, {"tasks": "tasks"}, {"tasks": None}):
            report = lib.ValidationReport()
            lib._append_task_span_errors(malformed, report)
            assert report.errors == [], malformed
        task = state["tasks"][0]
        mixed = copy.deepcopy(state)
        mixed["tasks"] = ["bad", task, None, 42]
        report = lib.ValidationReport()
        lib._append_task_span_errors(mixed, report)
        assert self.spanning_errors(report.errors), report.errors
        assert len(report.errors) == 1, report.errors

    @pytest.mark.parametrize("task_id", [None, "", 123])
    def test_the_span_helper_labels_a_task_without_a_non_empty_id_by_index(
        self, tmp_path: Path, task_id: object
    ) -> None:
        _project, state = self.build(tmp_path, status="TODO")
        task = copy.deepcopy(state["tasks"][0])
        if task_id is None:
            del task["id"]
        else:
            task["id"] = task_id
        state["tasks"] = [{"id": "T00", "status": "DONE", "outputs": []}, task]
        report = lib.ValidationReport()
        lib._append_task_span_errors(state, report)
        assert report.errors and report.errors[0].startswith("task #2:"), report.errors
        assert "split" in report.errors[0], report.errors

    def test_the_span_tolerates_malformed_tasks_and_outputs(self, tmp_path: Path) -> None:
        _project, state = self.build(tmp_path, status="TODO")
        assert lib.task_worktree_span(state, "bad") == []
        assert lib.task_worktree_span(state, None) == []
        task = copy.deepcopy(state["tasks"][0])
        task["outputs"] = "outputs"
        assert lib.task_worktree_span(state, task) == []
        task["outputs"] = [
            "bad",
            {"root": "target", "path": "app.py", "required": False},
            {"root": "target", "path": "app.py"},
            {"root": "second", "path": "NOTES.md", "required": True},
        ]
        assert lib.task_worktree_span(state, task) == []
        report = lib.ValidationReport()
        lib._append_task_span_errors({**state, "tasks": [task]}, report)
        assert report.errors == [], report.errors

    def test_two_outputs_resolving_to_the_same_entry_do_not_span(self, tmp_path: Path) -> None:
        _project, state = self.build(tmp_path, status="TODO")
        task = copy.deepcopy(state["tasks"][0])
        task["outputs"] = [
            {"root": "target", "path": "app.py", "required": True},
            {"root": "target", "path": "lib.py", "required": True},
        ]
        span = lib.task_worktree_span(state, task)
        assert [entry["path"] for entry in span] == [self.TARGET_PATH], span
        report = lib.ValidationReport()
        lib._append_task_span_errors({**state, "tasks": [task]}, report)
        assert report.errors == [], report.errors

    def test_a_target_output_falls_back_to_the_role_target_entry(self, tmp_path: Path) -> None:
        _project, state = self.build(tmp_path, status="TODO")
        state["working_directory"] = "/elsewhere"
        task = state["tasks"][0]
        span = lib.task_worktree_span(state, task)
        assert [entry["path"] for entry in span] == [self.TARGET_PATH, self.SECOND_PATH], span
        report = lib.ValidationReport()
        lib._append_task_span_errors({**state, "tasks": [task]}, report)
        assert self.spanning_errors(report.errors), report.errors

    def test_the_span_helpers_tolerate_non_string_root_and_working_directory(self, tmp_path: Path) -> None:
        _project, state = self.build(tmp_path, status="TODO")
        eligible = lib._eligible_worktree_entries(state)
        assert lib._worktree_entry_for_root(123, eligible, {}, state["working_directory"]) is None
        assert lib._worktree_entry_for_root(None, eligible, {}, state["working_directory"]) is None
        assert lib._entry_containing(eligible, 123) is None
        assert lib._entry_containing(eligible, None) is None
        assert lib._entry_containing(eligible, "") is None
        containing = lib._entry_containing(eligible, state["working_directory"])
        assert containing is not None and containing["path"] == self.TARGET_PATH, containing

    def test_eligible_entries_tolerate_malformed_worktrees(self, tmp_path: Path) -> None:
        valid = {"repository": "/main", "path": "/wt", "kind": "existing", "status": "active"}
        assert lib._eligible_worktree_entries(None) == []
        assert lib._eligible_worktree_entries({"worktrees": "worktrees"}) == []
        assert lib._eligible_worktree_entries({"worktrees": None}) == []
        malformed: "list[Any]" = [
            "bad",
            {"path": "/wt"},
            {"repository": "/main"},
            {"repository": "", "path": "/wt"},
            {"repository": "/main", "path": ""},
            valid,
        ]
        assert lib._eligible_worktree_entries({"worktrees": malformed}) == [valid]
        _project, state = self.build(tmp_path, status="TODO")
        assert [entry["path"] for entry in lib._eligible_worktree_entries(state)] == [
            self.TARGET_PATH,
            self.SECOND_PATH,
        ]


def add_clone(project: Path, repo: Path, *, role: str = "additional") -> Path:
    clone = clone_of(repo)
    state = raw_state(project)
    state["worktrees"].append(worktree_entry(clone, role=role))
    write_state(project, state)
    return clone


class TestGatesFollowTheWorktree:
    def test_a_lone_additional_worktree_is_gated(self, gated: "tuple[Path, Path]") -> None:
        project, repo = gated
        state = raw_state(project)
        state["worktrees"][0]["role"] = "additional"
        write_state(project, state)
        work(repo)
        result = run_gates(project)
        assert result["passed"] is True, result["failures"]

    def test_the_gate_runs_in_the_worktree_that_holds_the_changes(self, gated: "tuple[Path, Path]") -> None:
        project, repo = gated
        clone = add_clone(project, repo)
        work(clone)
        result = run_gates(project)
        assert result["passed"] is True, result["failures"]
        base = raw_state(project)["gates"]["base_commit"]
        assert result["head_tree"] == tree(clone, base) != tree(repo, base)
        finish(project, record=result["evidence"][0])
        assert raw_state(project)["tasks"][0]["status"] == "DONE"

    def test_sources_are_hashed_in_the_approval_repository_not_the_chosen_worktree(
        self, gated: "tuple[Path, Path]"
    ) -> None:
        project, repo = gated
        clone = add_clone(project, repo)
        (clone / "AGENTS.md").write_text("# Agents\n\nother branch\n", encoding="utf-8")
        work(clone)
        assert run_gates(project)["passed"] is True
        (repo / "AGENTS.md").write_text("# Agents\n\nchanged\n", encoding="utf-8")
        with pytest.raises(WorkspaceError, match=r"gates-source-changed: AGENTS\.md"):
            run_gates(project)

    def test_the_changes_moving_to_another_worktree_after_the_run_is_stale_at_finish(
        self, gated: "tuple[Path, Path]"
    ) -> None:
        project, repo = gated
        clone = add_clone(project, repo)
        work(repo)
        result = run_gates(project)
        assert result["passed"] is True
        git(repo, "checkout", "-q", "--", ".")
        git(repo, "clean", "-fdq")
        work(clone, covered=False)  # other content: the same bytes would give the same tree
        text = refused_text(lambda: finish(project, record=result["evidence"][0]))
        assert "gates-stale" in text and "gate-run" in text

    def test_two_candidates_with_no_decision_and_no_target_refuse_the_run_and_the_finish(
        self, gated: "tuple[Path, Path]"
    ) -> None:
        project, repo = gated
        clone = add_clone(project, repo)
        state = raw_state(project)
        state["worktrees"][0]["role"] = "additional"
        write_state(project, state)
        with pytest.raises(WorkspaceError, match="gates-ambiguous-worktree"):
            run_gates(project)
        found = gates.gate_findings(project, raw_state(project), {**raw_state(project)["tasks"][0], "status": "DONE"})
        assert any("gates-ambiguous-worktree" in item and str(clone) in item for item in found), found

    def test_a_missing_target_directory_refuses_the_run_and_the_finish(self, gated: "tuple[Path, Path]") -> None:
        project, repo = gated
        clone = add_clone(project, repo)
        work(clone)
        shutil.rmtree(repo)
        with pytest.raises(WorkspaceError, match="gates-missing-worktree"):
            run_gates(project)
        found = gates.gate_findings(project, raw_state(project), {**raw_state(project)["tasks"][0], "status": "DONE"})
        assert any("gates-missing-worktree" in item and str(repo) in item for item in found), found

    def test_a_task_that_pushes_is_still_not_judged_by_gate_run(self, gated: "tuple[Path, Path]") -> None:
        project, _ = gated
        state = raw_state(project)
        task = state["tasks"][0]
        task["effect"] = {"kind": "external", "description": "push"}
        task["authorization"] = {
            "required": True,
            "status": "explicit",
            "scope": "push",
            "source": "user reply",
            "authorized_at": APPROVAL["approved_at"],
        }
        write_state(project, state)
        with pytest.raises(WorkspaceError, match="gates-not-code-task"):
            run_gates(project)


class TestCoveragePrefix:
    """The prefix an approved command's own argv names (project 2026-12-02-005).

    `uv run --directory calendar_mcp pytest` writes its report from inside `calendar_mcp`, so every key
    it holds is missing that directory and the change set spells it with it. The 2 spellings must both
    match, and a command with no directory argument must behave exactly as it did before.
    """

    @pytest.mark.parametrize(
        ("argv", "expected"),
        [
            (["uv", "run", "--directory", "calendar_mcp", "pytest"], "calendar_mcp"),
            (["uv", "run", "--directory=calendar_mcp", "pytest"], "calendar_mcp"),
            (["uv", "run", "--directory", "./calendar_mcp", "pytest"], "calendar_mcp"),
            (["uv", "run", "-C", "src/app", "pytest"], "src/app"),
            (["pytest"], ""),
            (["uv", "run", "--directory", ".", "pytest"], ""),
            (["uv", "run", "--directory", "/tmp/elsewhere", "pytest"], ""),
            (["uv", "run", "--directory", "../up", "pytest"], ""),
        ],
    )
    def test_the_prefix_comes_from_the_argv(self, argv: "list[str]", expected: str) -> None:
        assert gates.coverage_prefix(argv) == expected

    def test_a_report_written_inside_the_directory_is_matched(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path, {"calendar_mcp/src/app.py": "import os\n\n\ndef f(x):\n    return 1\n"})
        report = coverage_json({"src/app.py": measured([1, 4], [])})
        change = changed("calendar_mcp/src/app.py", [4])
        without = gates.diff_coverage(repo, [change], report)
        assert without["failures"] and without["failures"][0].startswith("coverage-missing")
        with_prefix = gates.diff_coverage(repo, [change], report, "calendar_mcp")
        assert (with_prefix["covered"], with_prefix["total"], with_prefix["failures"]) == (1, 1, [])

    def test_a_report_that_already_carries_the_prefix_still_matches(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path, {"calendar_mcp/src/app.py": "import os\n\n\ndef f(x):\n    return 1\n"})
        report = coverage_json({"calendar_mcp/src/app.py": measured([1, 4], [])})
        result = gates.diff_coverage(repo, [changed("calendar_mcp/src/app.py", [4])], report, "calendar_mcp")
        assert (result["covered"], result["total"], result["failures"]) == (1, 1, [])

    def test_no_prefix_changes_nothing(self, source_repo: Path) -> None:
        report = coverage_json({"src/app.py": measured([1, 4, 5, 7], [6])})
        plain = gates.diff_coverage(source_repo, [changed("src/app.py", [5, 6])], report)
        explicit = gates.diff_coverage(source_repo, [changed("src/app.py", [5, 6])], report, "")
        assert plain == explicit


# --- the launcher prefers the project's own plugin copy -------------------------------------------------------

LAUNCHER = SKILL_SCRIPTS / "research-project"


def launcher_project(tmp_path: Path, worktrees: "list[dict[str, Any]]") -> Path:
    """A directory holding only a project.json with `worktrees`: the project argument the launcher reads."""
    project = tmp_path / "launcher-project"
    project.mkdir()
    (project / "project.json").write_text(json.dumps({"worktrees": worktrees}), encoding="utf-8")
    return project


def launcher_worktree_entry(path: Path) -> dict[str, Any]:
    return {"repository": str(path), "path": str(path), "kind": "existing", "role": "target", "status": "active"}


def worktree_plugin(tmp_path: Path, *, executable: bool = True) -> Path:
    """A recorded target worktree holding the plugin scripts; returns the worktree root."""
    root = tmp_path / "target-worktree"
    scripts = root / "plugins/research/skills/project/scripts"
    scripts.mkdir(parents=True)
    shutil.copy(SKILL_SCRIPTS / "python_select.sh", scripts / "python_select.sh")
    marker = scripts / "manage_workspace.py"
    marker.write_text("print('the worktree copy ran')\n", encoding="utf-8")
    marker.chmod(0o755 if executable else 0o644)
    return root


def run_launcher(project: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(LAUNCHER), *arguments, str(project)], capture_output=True, text=True, check=False
    )


class TestLauncherPrefersTheWorktreeCopy:
    """`research-project` runs the target worktree's plugin copy when it can, and says so when it cannot (T07)."""

    def test_the_target_worktree_copy_runs_when_it_is_executable(self, tmp_path: Path) -> None:
        worktree = worktree_plugin(tmp_path)
        project = launcher_project(tmp_path, [launcher_worktree_entry(worktree)])
        result = run_launcher(project, "--help")
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "the worktree copy ran"
        assert "research-project: using" not in result.stderr

    def test_a_missing_worktree_copy_falls_back_and_names_the_copy_that_ran(self, tmp_path: Path) -> None:
        worktree = tmp_path / "target-worktree"
        (worktree / "plugins/research/skills/project/scripts").mkdir(parents=True)
        project = launcher_project(tmp_path, [launcher_worktree_entry(worktree)])
        result = run_launcher(project, "--help")
        assert result.returncode == 0, result.stderr
        assert f"research-project: using {SKILL_SCRIPTS} (no plugin copy" in result.stderr
        assert "usage:" in result.stdout

    def test_a_non_executable_worktree_copy_runs(self, tmp_path: Path) -> None:
        worktree = worktree_plugin(tmp_path, executable=False)
        project = launcher_project(tmp_path, [launcher_worktree_entry(worktree)])
        result = run_launcher(project, "--help")
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "the worktree copy ran"
        assert "research-project: using" not in result.stderr

    def test_a_recorded_worktree_copy_runs_for_a_real_worktree(self, tmp_path: Path) -> None:
        repository = make_repository(tmp_path)
        linked = add_worktree(repository)
        scripts = linked / "plugins/research/skills/project/scripts"
        scripts.mkdir(parents=True)
        shutil.copy(SKILL_SCRIPTS / "python_select.sh", scripts / "python_select.sh")
        marker = scripts / "manage_workspace.py"
        marker.write_text("print('the worktree copy ran')\n", encoding="utf-8")
        marker.chmod(0o644)
        project = worktree_project(tmp_path, repository)
        record_worktree(project, linked)
        result = run_launcher(project, "--help")
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "the worktree copy ran"
        assert "research-project: using" not in result.stderr

    def test_a_project_without_a_target_worktree_uses_the_copy_beside_the_launcher(self, tmp_path: Path) -> None:
        project = launcher_project(tmp_path, [])
        result = run_launcher(project, "--help")
        assert result.returncode == 0, result.stderr
        assert f"research-project: using {SKILL_SCRIPTS} (no recorded target worktree)" in result.stderr
        assert "usage:" in result.stdout

    def test_the_installed_copy_escape_hatch_skips_the_worktree_copy(self, tmp_path: Path) -> None:
        worktree = worktree_plugin(tmp_path)
        project = launcher_project(tmp_path, [launcher_worktree_entry(worktree)])
        result = subprocess.run(
            [str(LAUNCHER), "--help", str(project)], capture_output=True, text=True, check=False,
            env={**os.environ, "RESEARCH_PROJECT_INSTALLED_COPY": "1"},
        )
        assert result.returncode == 0, result.stderr
        assert "the worktree copy ran" not in result.stdout
        assert "usage:" in result.stdout
        assert "research-project: using" not in result.stderr


# --- the gate cache and parallel commands (T07) ---------------------------------------------------------------


class TestGateCache:
    def full(self, project: Path) -> dict[str, Any]:
        return workflow(project, "gate-run", {"task": "T01", "scope": "full"})

    def test_a_second_full_run_on_the_same_tree_commands_and_tool_version_is_cached(
        self, gated: "tuple[Path, Path]"
    ) -> None:
        project, repo = gated
        work(repo)
        first = self.full(project)
        assert first["passed"] is True, first["failures"]
        assert first.get("cached") is not True
        second = self.full(project)
        assert second["cached"] is True
        assert (second["run"], second["record_sha256"]) == (first["run"], first["record_sha256"])
        assert not (project / ".operations" / "gates-t01-2.json").exists()
        finish(project, record=second["evidence"][0])
        assert raw_state(project)["tasks"][0]["status"] == "DONE"

    def test_a_failure_is_never_cached(self, gated: "tuple[Path, Path]") -> None:
        project, repo = gated
        work(repo)
        assert self.full(project)["passed"] is True
        assert self.full(project)["cached"] is True  # the control: a pass is cached
        (repo / "app.py").write_text(
            (repo / "app.py").read_text(encoding="utf-8") + "\n\ndef uncovered():\n    return 1\n",
            encoding="utf-8",
        )
        failed = self.full(project)
        assert failed["passed"] is False and failed["run"] == "gates-t01-2"
        again = self.full(project)
        assert again.get("cached") is not True
        assert again["run"] == "gates-t01-3"

    def test_a_changed_approval_invalidates_the_cache(self, gated: "tuple[Path, Path]") -> None:
        project, repo = gated
        work(repo)
        assert self.full(project)["passed"] is True
        assert self.full(project)["cached"] is True  # the control: the same approval is cached
        approve(project, [{**FULL_SET[0], "argv": [*OK, "--again"]}], "ga2")
        second = self.full(project)
        assert second.get("cached") is not True
        assert second["run"] == "gates-t01-2"

    def test_a_changed_tool_version_invalidates_the_cache(
        self, gated: "tuple[Path, Path]", monkeypatch: pytest.MonkeyPatch
    ) -> None:
        project, repo = gated
        work(repo)
        assert self.full(project)["passed"] is True
        assert self.full(project)["cached"] is True  # the control: the same tool version is cached
        monkeypatch.setattr(gates, "_tool_version", lambda: "another version")
        second = self.full(project)
        assert second.get("cached") is not True
        assert second["run"] == "gates-t01-2"

    @pytest.mark.parametrize(
        "corrupt",
        [
            "cache-json",
            "record-name",
            "missing-record",
            "record-hash",
            "bad-record-json",
            "malformed-record",
            "failed-record",
            "journal-gone",
        ],
    )
    def test_an_entry_that_no_longer_validates_is_not_used(
        self, gated: "tuple[Path, Path]", corrupt: str
    ) -> None:
        project, repo = gated
        work(repo)
        assert self.full(project)["passed"] is True
        cache_file = project / ".operations" / "gates-cache.json"
        cache = json.loads(cache_file.read_text(encoding="utf-8"))
        entry = cache[next(iter(cache))]
        record_path = project / entry["record"]
        if corrupt == "cache-json":
            cache_file.write_text("{not json", encoding="utf-8")
        else:
            if corrupt == "record-name":
                entry["record"] = 3
            elif corrupt == "missing-record":
                entry["record"] = "observability/missing.json"
            elif corrupt == "record-hash":
                entry["record_sha256"] = "0" * 64
            elif corrupt == "bad-record-json":
                record_path.write_text("{not json", encoding="utf-8")
                entry["record_sha256"] = gates.hashlib.sha256(b"{not json").hexdigest()
            elif corrupt in ("malformed-record", "failed-record"):
                record = json.loads(record_path.read_text(encoding="utf-8"))
                if corrupt == "malformed-record":
                    record = {"run": record["run"]}
                else:
                    record["failures"] = ["gate-failed: lint"]
                record_path.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
                entry["record_sha256"] = gates.hashlib.sha256(record_path.read_bytes()).hexdigest()
            elif corrupt == "journal-gone":
                (project / ".operations" / f"{entry['run']}.json").unlink()
            cache_file.write_text(json.dumps(cache), encoding="utf-8")
        second = self.full(project)
        assert second.get("cached") is not True


class TestParallelCommands:
    def test_the_output_is_combined_in_command_order_and_the_first_failure_in_that_order_wins(
        self, tmp_path: Path
    ) -> None:
        repo = make_repo(tmp_path, GATE_FILES)
        project = make_project(tmp_path, repo)
        marker = tmp_path / "types-finished"
        # lint passes only when types already finished: that holds only if the two run at the same time.
        lint = {
            "id": "lint",
            "kind": "lint",
            "argv": [
                sys.executable,
                "-c",
                "import pathlib, sys, time; time.sleep(0.5); print('lint out'); "
                f"sys.exit(0 if pathlib.Path({str(marker)!r}).exists() else 9)",
            ],
        }
        types = {
            "id": "types",
            "kind": "types",
            "argv": [
                sys.executable,
                "-c",
                f"import pathlib, time; time.sleep(0.1); pathlib.Path({str(marker)!r}).write_text('x'); "
                "print('types out'); raise SystemExit(5)",
            ],
        }
        approve(project, [lint, types])
        waive(project, ["tests"])
        start(project)
        result = run_gates(project)
        # types finishes first and fails; lint finishes last and passes. The first non-zero in command
        # order is types' 5, not lint's 9 from a run where it went first.
        assert result["exit_code"] == 5
        assert [item["id"] for item in result["output"]] == ["lint", "types"]
        printed = {item["id"]: "\n".join(item["lines"]) for item in result["output"]}
        assert "lint out" in printed["lint"] and "types out" in printed["types"]
        assert [(item["id"], item["passed"]) for item in result["gates"]] == [("lint", True), ("types", False)]

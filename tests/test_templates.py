"""The repository templates of tests/templates.py: a copy is a clean repository at its new path."""

from __future__ import annotations

import ast
from collections.abc import Callable
from pathlib import Path

import pytest

from tests import templates
from tests.conftest import PRODUCTION_NAMES
from tests.plugins.research.project.test_workspace_gates import make_repo
from tests.plugins.research.project.test_worktrees import git, make_repository

BUILDERS: dict[str, Callable[[Path], Path]] = {"worktrees": make_repository, "gates": make_repo}


def test_a_copied_template_is_clean_and_holds_no_template_path(tmp_path: Path) -> None:
    assert templates.ROOT is not None, "the session fixture configures the cache"
    for key, builder in BUILDERS.items():
        copies = [builder(tmp_path / key / label) for label in ("a", "b")]
        source = templates.CACHE[key]
        assert not (source / ".git" / "worktrees").exists(), "a template never carries a linked worktree"
        for copy in copies:
            assert git(copy, "status", "--porcelain") == ""
            assert git(copy, "rev-parse", "--show-toplevel") == str(copy.resolve())
            config = (copy / ".git" / "config").read_text(encoding="utf-8")
            assert str(source) not in config and str(templates.ROOT) not in config
        (copies[0] / "README.md").write_text("changed\n", encoding="utf-8")
        assert git(copies[1], "status", "--porcelain") == "", "copies do not share a work tree"
        with pytest.raises(FileExistsError):
            builder(tmp_path / key / "a")


def test_a_copy_carries_no_lock_and_the_template_no_maintenance_setting(tmp_path: Path) -> None:
    make_repository(tmp_path / "first")
    source = templates.CACHE["worktrees"]
    # A lock, pid file or log left in the template (by a maintenance run) is never copied.
    for leftover in (source / ".git" / "objects" / "maintenance.lock", source / ".git" / "gc.pid"):
        leftover.write_text("1\n", encoding="utf-8")
    (source / ".git" / "gc.log").write_text("log\n", encoding="utf-8")
    # A lock file of the work tree, next to README, is a template file and is copied.
    top_level_lock = source / "uv.lock"
    top_level_lock.write_text("version = 1\n", encoding="utf-8")
    try:
        copy = make_repository(tmp_path / "second")
    finally:
        top_level_lock.unlink()
        for name in ("objects/maintenance.lock", "gc.pid", "gc.log"):
            (source / ".git" / name).unlink()
    assert (copy / "uv.lock").read_text(encoding="utf-8") == "version = 1\n"
    (copy / "uv.lock").unlink()  # untracked in the copy, as in the template: the status below stays clean
    names = {path.name for path in (copy / ".git").rglob("*")}
    assert not any(name.endswith(".lock") for name in names) and not names & {"gc.pid", "gc.log"}
    assert git(copy, "status", "--porcelain") == ""
    # Maintenance is off through the builders' environment, not through the repository's own config.
    config = (source / ".git" / "config").read_text(encoding="utf-8")
    assert "maintenance" not in config and "[gc]" not in config and "auto" not in config


def test_no_shipped_script_imports_a_patched_cutoff_by_name() -> None:
    """The fixtures patch attributes of `workspace_lib`; a from-import of one of them would keep a stale value."""
    scripts = Path(__file__).resolve().parents[1] / "plugins" / "research" / "skills" / "project" / "scripts"
    found = []
    for path in sorted(scripts.glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom) and node.module == "workspace_lib":
                found += [f"{path.name}: {alias.name}" for alias in node.names if alias.name in PRODUCTION_NAMES]
    assert scripts.is_dir() and not found

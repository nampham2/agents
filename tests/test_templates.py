"""The repository templates of tests/templates.py: a copy is a clean repository at its new path."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from tests import templates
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

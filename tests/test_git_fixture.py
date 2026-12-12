"""The macOS git fixture of tests/conftest.py: the real git first on PATH on macOS, PATH untouched elsewhere."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

from tests.conftest import ORIGINAL_PATH, xcrun_git


def test_git_resolves_into_the_fixture_directory_on_macos_and_path_is_unchanged_elsewhere(
    real_git_on_macos: Path | None,
) -> None:
    active = sys.platform == "darwin" and xcrun_git() is not None
    assert (real_git_on_macos is not None) is active
    if real_git_on_macos is not None:
        found = shutil.which("git")
        assert found is not None and Path(found).parent == real_git_on_macos
        assert [path.name for path in real_git_on_macos.iterdir()] == ["git"], "only git, no old python3"
        assert os.environ["PATH"] == f"{real_git_on_macos}{os.pathsep}{ORIGINAL_PATH}"
        # Git found its own helpers and templates through the symlink, not a fallback path.
        exec_path = subprocess.run(["git", "--exec-path"], capture_output=True, text=True, check=True).stdout
        assert (Path(exec_path.strip()) / "git-submodule").is_file()
    else:
        assert os.environ["PATH"] == ORIGINAL_PATH

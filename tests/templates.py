"""Per-worker repository templates: build a scratch Git repository once, then copy it for each test.

`git init`, `add` and `commit` cost three child processes per repository; a copy of a built repository costs
none. Each xdist worker (or a run without xdist) builds a template the first time a test asks for it, under the
worker's own basetemp, and every later request copies it. The templates are plain repositories with one commit:
their `.git` holds no absolute path, so a copy at another path is the same repository there. A repository with
a linked worktree is never templated, because its `.git` files hold absolute paths.

`tests/conftest.py` sets the root for the session; outside a session (a helper imported by a script) the
builder runs as before.
"""

from __future__ import annotations

import shutil
from collections.abc import Callable
from pathlib import Path

ROOT: Path | None = None
CACHE: dict[str, Path] = {}

# `git commit` starts a detached `git maintenance run --auto`, which can create and remove
# `.git/objects/maintenance.lock` (and `gc.pid`, `gc.log`) while a test copies the template it just built:
# copytree then fails on a file that vanished. The builders' git calls take this environment, which turns
# automatic maintenance and gc off for those calls without writing any setting into the repository.
NO_MAINTENANCE = {
    "GIT_CONFIG_COUNT": "2",
    "GIT_CONFIG_KEY_0": "maintenance.auto",
    "GIT_CONFIG_VALUE_0": "false",
    "GIT_CONFIG_KEY_1": "gc.auto",
    "GIT_CONFIG_VALUE_1": "0",
}
GIT_TRANSIENT = shutil.ignore_patterns("*.lock", "gc.pid", "gc.log")


def transient(directory: str, names: list[str]) -> set[str]:
    """A copy never carries a lock or a gc record of `.git`, even one left behind or vanishing mid-copy.

    Only inside `.git`: a `uv.lock` or any other lock file of the template's work tree is copied.
    """
    if ".git" in Path(directory).parts:
        return GIT_TRANSIENT(directory, names)
    return set()


def configure(root: Path | None) -> None:
    """Point the cache at a fresh directory, or switch it off with None; built templates are forgotten."""
    global ROOT
    ROOT = root
    CACHE.clear()


def repository(parent: Path, key: str, build: Callable[[Path], Path]) -> Path:
    """Return `parent / "repo"`, a copy of the template `key`; `build(directory)` makes `directory / "repo"`.

    Like the builders it stands in for, it refuses a `parent / "repo"` that already exists.
    """
    if ROOT is None:
        return build(parent)
    source = CACHE.get(key)
    if source is None:
        source = CACHE[key] = build(ROOT / key)
    destination = parent / "repo"
    shutil.copytree(source, destination, symlinks=True, ignore=transient)
    return destination

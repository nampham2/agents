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
    shutil.copytree(source, destination, symlinks=True)
    return destination

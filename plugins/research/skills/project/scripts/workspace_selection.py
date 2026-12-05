"""Changed-scope test selection (design 6.1): which test files a task's changes can reach.

The caller classifies the changed paths (`classify_file`) and passes them in, so this module imports nothing from
`workspace_gates`. Two signals pick a test: its file name holds the changed module's name tokens, and it imports
the module, unless the module is a hub that most tests import. An empty answer means "run everything"; it never
means "run nothing".
"""

from __future__ import annotations

import ast
from collections.abc import Sequence
from pathlib import Path, PurePosixPath
from typing import NamedTuple

# A module imported by more than this share of the test files adds no importers: nearly every test would run.
HUB_SHARE = 0.5
# A leading name token that this many modules of one directory share says nothing about a module.
SHARED_TOKEN_SIBLINGS = 3


class Change(NamedTuple):
    """One changed path with its class from `classify_file`, relative to the repository root."""

    path: str
    kind: str
    deleted: bool = False


def _is_test_name(name: str) -> bool:
    return name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py"))


def _name_tokens(stem: str) -> list[str]:
    """The name tokens of a test file's stem: `test_a_b` and `a_b_test` both read `a`, `b`."""
    tokens = stem.split("_")
    return tokens[1:] if tokens[0] == "test" else tokens[:-1]


def _has_run(haystack: list[str], needle: list[str]) -> bool:
    size = len(needle)
    return any(haystack[start : start + size] == needle for start in range(len(haystack) - size + 1))


def _module_tokens(repo: Path, path: PurePosixPath) -> list[str]:
    """The name tokens of a source module, without a leading token that three or more siblings share."""
    tokens = path.stem.split("_")
    folder = repo / path.parent
    siblings = {item.stem for item in folder.glob("*.py")} | {path.stem}
    shared = sum(1 for stem in siblings if stem.split("_")[0] == tokens[0])
    if len(tokens) > 1 and shared >= SHARED_TOKEN_SIBLINGS:
        return tokens[1:]
    return tokens


def _imported_names(path: Path) -> "set[str] | None":
    """Every dotted part and imported name of the file's imports, at any depth; None when it cannot be read."""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, SyntaxError):
        return None
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                names.update(alias.name.split("."))
        elif isinstance(node, ast.ImportFrom):
            names.update((node.module or "").split("."))
            names.update(alias.name for alias in node.names)
    return names


def _test_files(repo: Path, tests_dir: str) -> list[str]:
    root = repo / tests_dir.strip("/")
    if not root.is_dir():
        return []
    return sorted(
        item.relative_to(repo).as_posix() for item in root.rglob("*.py") if item.is_file() and _is_test_name(item.name)
    )


def _by_name(tests: list[str], tokens: list[str]) -> set[str]:
    return {test for test in tests if _has_run(_name_tokens(PurePosixPath(test).stem), tokens)}


def _importers(repo: Path, tests: list[str], stem: str, cache: "dict[str, set[str] | None]") -> set[str]:
    for test in tests:
        if test not in cache:
            cache[test] = _imported_names(repo / test)
    return {test for test in tests if stem in (cache[test] or ())}


def _is_hub(importers: set[str], tests: list[str]) -> bool:
    return len(importers) / len(tests) > HUB_SHARE


def _by_import(repo: Path, tests: list[str], stem: str, cache: "dict[str, set[str] | None]") -> set[str]:
    importers = _importers(repo, tests, stem, cache)
    return set() if _is_hub(importers, tests) else importers


def _forces_full(change: Change) -> bool:
    """Config, conftest, `__init__`, and any path that is not a Python file: no test file maps to it."""
    path = PurePosixPath(change.path)
    return (
        change.kind == "config"
        or path.name == "conftest.py"
        or (path.name == "__init__.py" and not change.deleted)
        or path.suffix != ".py"
    )


def _hub_changed(repo: Path, tests: list[str], changes: Sequence[Change], cache: "dict[str, set[str] | None]") -> bool:
    """Whether a changed module (deleted ones too) is a hub: so many tests import it that no selection is safe."""
    modules = [PurePosixPath(change.path) for change in changes if not _is_test_name(PurePosixPath(change.path).name)]
    return any(_is_hub(_importers(repo, tests, path.stem, cache), tests) for path in modules)


def select(repo: Path, changes: Sequence[Change], tests_dir: str = "tests/") -> list[str]:
    """The sorted test files (relative to `repo`) the changes reach; empty means run the full suite.

    A config, conftest, `__init__` or non-Python path, or a hub module among the changes, means the full suite:
    the union of the other files' tests would leave part of the change unchecked.
    """
    if any(_forces_full(change) for change in changes):
        return []
    tests = _test_files(repo, tests_dir)
    cache: dict[str, set[str] | None] = {}
    if tests and _hub_changed(repo, tests, changes, cache):
        return []
    picked: set[str] = set()
    for change in changes:
        path = PurePosixPath(change.path)
        if change.deleted or not tests or path.suffix != ".py":
            continue
        if _is_test_name(path.name) and change.path in tests:
            picked.add(change.path)
        elif change.kind in ("source", "test"):
            picked |= _by_name(tests, _module_tokens(repo, path))
            picked |= _by_import(repo, tests, path.stem, cache)
    return sorted(picked)

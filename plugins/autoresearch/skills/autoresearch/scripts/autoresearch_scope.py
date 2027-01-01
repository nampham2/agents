"""The full-tree scope check (section 6.4): does a candidate change only what the contract allows?

The check reads committed trees with `git diff-tree --no-renames`, so untracked files, the index and
worktree settings play no part, and a rename must be allowed at both ends. It returns every
violation rather than the first one, so a rejection names them all.
"""

from pathlib import Path
from typing import Any, NamedTuple

from autoresearch_profiles import path_allowed, protected_paths

__all__ = ["Violation", "check_scope", "parse_raw", "path_allowed", "protected"]

SUBMODULE = "160000"
SYMLINK = "120000"
REGULAR_MODES = frozenset({"100644", "100755"})
GITATTRIBUTES = ".gitattributes"


class Violation(NamedTuple):
    path: str
    code: str
    detail: str

    def data(self) -> dict[str, str]:
        return {"path": self.path, "code": self.code, "detail": self.detail}


class Entry(NamedTuple):
    old_mode: str
    new_mode: str
    status: str
    path: str


def parse_raw(raw: bytes) -> list[Entry]:
    """The records of `diff-tree -z --raw`: `:<old> <new> <old oid> <new oid> <status>\\0<path>\\0`."""
    fields = raw.split(b"\0")
    entries = []
    for index in range(0, len(fields) - 1, 2):
        meta = fields[index].decode("ascii").lstrip(":").split()
        entries.append(Entry(meta[0], meta[1], meta[4][0], fields[index + 1].decode("utf-8", "surrogateescape")))
    return entries


def protected(contract: dict[str, Any], profile: dict[str, Any]) -> list[str]:
    """`.autoresearch/`, `.gitmodules`, the harness paths, and `.gitattributes` unless listed as mutable."""
    paths = protected_paths(profile)
    if GITATTRIBUTES not in contract["mutable_paths"]:
        paths.append(GITATTRIBUTES)
    return paths


def _mode_violation(entry: Entry, allow_mode_changes: bool) -> Violation | None:
    if entry.status != "M" or entry.old_mode == entry.new_mode:
        return None
    if allow_mode_changes and {entry.old_mode, entry.new_mode} <= REGULAR_MODES:
        return None
    return Violation(entry.path, "mode_change", f"mode {entry.old_mode} -> {entry.new_mode}")


def _entry_violations(entry: Entry, contract: dict[str, Any], guarded: list[str]) -> list[Violation]:
    found = []
    if path_allowed(entry.path, guarded):
        found.append(Violation(entry.path, "protected_path", "a protected path cannot change"))
    elif not path_allowed(entry.path, contract["mutable_paths"]):
        found.append(Violation(entry.path, "outside_mutable_paths", f"status {entry.status} outside mutable_paths"))
    if SUBMODULE in (entry.old_mode, entry.new_mode):
        found.append(Violation(entry.path, "submodule", "submodules are not allowed"))
    if entry.new_mode == SYMLINK and not contract["allow_symlinks"]:
        found.append(Violation(entry.path, "symlink", "symlinks are not allowed (allow_symlinks: false)"))
    if entry.status == "T":
        found.append(Violation(entry.path, "type_change", f"type {entry.old_mode} -> {entry.new_mode}"))
    mode = _mode_violation(entry, contract["allow_mode_changes"])
    return [*found, mode] if mode else found


def check_scope(
    repo: Path, parent: str, candidate: str, contract: dict[str, Any], profile: dict[str, Any]
) -> list[Violation]:
    """Every violation in the change from `parent` to `candidate`; empty when the change is in scope."""
    from autoresearch_git import diff_tree_raw

    guarded = protected(contract, profile)
    violations: list[Violation] = []
    for entry in parse_raw(diff_tree_raw(repo, parent, candidate)):
        violations.extend(_entry_violations(entry, contract, guarded))
    return violations

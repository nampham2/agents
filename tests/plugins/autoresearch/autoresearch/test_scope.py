"""The full-tree scope check (section 6.4), over raw `diff-tree` records: paths, protected paths,
renames, symlinks, submodules, type and mode changes."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import autoresearch_git
import pytest
from autoresearch_scope import check_scope, parse_raw, path_allowed, protected

ZERO = "0" * 40
OID = "a" * 40
PROFILE: dict[str, Any] = {"harness_paths": ["bench/"]}


def _record(old: str, new: str, status: str, path: str) -> bytes:
    return f":{old} {new} {ZERO if old == '000000' else OID} {OID} {status}\0{path}\0".encode()


def _contract(**overrides: Any) -> dict[str, Any]:
    return {"mutable_paths": ["src/", "*.cfg"], "allow_symlinks": False, "allow_mode_changes": True, **overrides}


def _check(monkeypatch: pytest.MonkeyPatch, records: list[bytes], **overrides: Any) -> list[tuple[str, str]]:
    raw = b"".join(records)
    monkeypatch.setattr(autoresearch_git, "diff_tree_raw", lambda repo, a, b: raw)
    violations = check_scope(Path("."), "p", "c", _contract(**overrides), PROFILE)
    return [(violation.path, violation.code) for violation in violations]


def test_parse_raw_reads_nul_delimited_records_exactly() -> None:
    raw = _record("100644", "100644", "M", "src/a b.py") + _record("000000", "100644", "A", "src/new\nline")
    entries = parse_raw(raw)
    assert [(entry.status, entry.path) for entry in entries] == [("M", "src/a b.py"), ("A", "src/new\nline")]
    assert parse_raw(b"") == []


def test_an_in_scope_change_has_no_violation(monkeypatch: pytest.MonkeyPatch) -> None:
    records = [_record("100644", "100644", "M", "src/a.py"), _record("000000", "100644", "A", "x.cfg")]
    assert _check(monkeypatch, records) == []
    assert _check(monkeypatch, []) == []  # an empty diff is allowed (and will tie)


def test_outside_path_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    records = [_record("100644", "100644", "M", "lib/a.py"), _record("100644", "000000", "D", "README")]
    assert _check(monkeypatch, records) == [("lib/a.py", "outside_mutable_paths"), ("README", "outside_mutable_paths")]


def test_protected_paths_are_refused_even_when_deleted(monkeypatch: pytest.MonkeyPatch) -> None:
    records = [
        _record("100644", "000000", "D", ".autoresearch/score.py"),
        _record("000000", "100644", "A", ".gitmodules"),
        _record("100644", "100644", "M", "bench/run.py"),
        _record("000000", "100644", "A", ".gitattributes"),
    ]
    codes = _check(monkeypatch, records)
    assert codes == [
        (record, "protected_path")
        for record in (".autoresearch/score.py", ".gitmodules", "bench/run.py", ".gitattributes")
    ]
    contract = _contract(mutable_paths=["src/", ".gitattributes"])
    assert ".gitattributes" not in protected(contract, PROFILE)


def test_rename_out_of_scope_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    # --no-renames: a rename is a delete plus an add, and both ends must be in scope.
    records = [_record("100644", "000000", "D", "src/a.py"), _record("000000", "100644", "A", "lib/a.py")]
    assert _check(monkeypatch, records) == [("lib/a.py", "outside_mutable_paths")]


def test_symlink_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    records = [_record("000000", "120000", "A", "src/link")]
    assert _check(monkeypatch, records) == [("src/link", "symlink")]
    assert _check(monkeypatch, records, allow_symlinks=True) == []
    typed = [_record("100644", "120000", "T", "src/file")]
    assert _check(monkeypatch, typed, allow_symlinks=True) == [("src/file", "type_change")]


def test_submodule_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _check(monkeypatch, [_record("000000", "160000", "A", "src/sub")]) == [("src/sub", "submodule")]
    assert _check(monkeypatch, [_record("160000", "000000", "D", "src/old")]) == [("src/old", "submodule")]


def test_mode_change_rules(monkeypatch: pytest.MonkeyPatch) -> None:
    executable = [_record("100644", "100755", "M", "src/run.sh")]
    assert _check(monkeypatch, executable) == []
    assert _check(monkeypatch, executable, allow_mode_changes=False) == [("src/run.sh", "mode_change")]
    odd = [_record("100755", "100664", "M", "src/run.sh")]
    assert _check(monkeypatch, odd) == [("src/run.sh", "mode_change")]


def test_path_allowed_patterns() -> None:
    patterns = ["src/", "conf/*.yaml", "Makefile"]
    assert path_allowed("src/deep/x.py", patterns)
    assert path_allowed("conf/a/b.yaml", patterns)  # `*` crosses "/"
    assert path_allowed("Makefile", patterns)
    assert not path_allowed("makefile", patterns)  # case-sensitive
    assert not path_allowed("srcx/a", patterns)

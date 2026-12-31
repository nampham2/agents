"""Canonical JSON, digests, atomic and write-once files, and the timestamp form."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import autoresearch_files as files
import pytest
from autoresearch_errors import ConfigError


def test_canonical_json_sorts_keys_without_spaces_and_keeps_unicode() -> None:
    assert files.canonical_json({"b": 1, "a": [1, "é"]}) == '{"a":[1,"é"],"b":1}'
    with pytest.raises(ValueError):
        files.canonical_json({"x": float("nan")})


def test_digests_of_bytes_and_file_agree(tmp_path: Path) -> None:
    path = tmp_path / "f"
    path.write_bytes(b"abc")
    expected = "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
    assert files.sha256_bytes(b"abc") == files.sha256_file(path) == expected


def test_atomic_write_replaces_whole_and_leaves_no_temporary(tmp_path: Path) -> None:
    path = tmp_path / "view.json"
    files.atomic_write(path, b"old")
    files.atomic_write(path, b"new")
    assert path.read_bytes() == b"new"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["view.json"]
    assert path.stat().st_mode & 0o777 == files.FILE_MODE


def test_atomic_write_cleans_its_temporary_when_the_replace_fails(tmp_path: Path) -> None:
    target = tmp_path / "dir"
    target.mkdir()
    (target / "occupant").write_text("x")
    with pytest.raises(OSError):
        files.atomic_write(target, b"data")  # a non-empty directory cannot be replaced by a file
    assert sorted(p.name for p in tmp_path.iterdir()) == ["dir"]


def test_write_once_creates_then_accepts_identical_and_refuses_different(tmp_path: Path) -> None:
    path = tmp_path / "artifact"
    assert files.write_once(path, b"one") is True
    assert files.write_once(path, b"one") is False
    with pytest.raises(ConfigError) as raised:
        files.write_once(path, b"two")
    assert (raised.value.code, raised.value.exit_code) == ("immutable_conflict", 4)
    assert raised.value.details == {"path": str(path)}
    assert path.read_bytes() == b"one"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["artifact"]


def test_write_all_loops_over_short_writes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    real_write = os.write
    calls: list[int] = []

    def one_byte(fd: int, data: bytes | memoryview) -> int:
        calls.append(len(data))
        return real_write(fd, bytes(data[:1]))

    monkeypatch.setattr(os, "write", one_byte)
    fd = os.open(tmp_path / "f", os.O_WRONLY | os.O_CREAT)
    try:
        files.write_all(fd, b"abc")
    finally:
        os.close(fd)
    assert calls == [3, 2, 1]
    assert (tmp_path / "f").read_bytes() == b"abc"


def test_iso_is_utc_with_milliseconds_and_refuses_naive_times() -> None:
    plus_two = timezone(timedelta(hours=2))
    assert files.iso(datetime(2026, 12, 31, 14, 5, 6, 789999, tzinfo=plus_two)) == "2026-12-31T12:05:06.789Z"
    assert files.compact_stamp(datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)) == "20260102T030405.000Z"
    with pytest.raises(ValueError, match="naive"):
        files.iso(datetime(2026, 1, 1))
    assert files.utc_now().tzinfo is UTC

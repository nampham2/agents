"""Host adapters (T08 grows this module): per-host contract defaults and the version probe."""

from __future__ import annotations

import subprocess
from pathlib import Path

import autoresearch_hosts as hosts
import pytest


def _fake(directory: Path, name: str, body: str) -> None:
    path = directory / name
    path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    path.chmod(0o755)


def test_defaults_and_capabilities() -> None:
    assert hosts.DEFAULT_HOST in hosts.HOSTS
    assert hosts.HOST_NAMES[-1] == "none"
    assert hosts.default_tools("none") == []
    assert hosts.default_tools("pi") == ["read", "bash", "edit", "write"]
    assert hosts.allows_bypass("claude") and not hosts.allows_bypass("pi") and not hosts.allows_bypass("none")


def test_the_version_probe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _fake(tmp_path, "claude", "echo '2.1.358 (Claude Code)'")
    monkeypatch.setenv("PATH", str(tmp_path))
    assert hosts.host_version("claude") == "2.1.358 (Claude Code)"
    assert hosts.host_version("pi") is None  # not on PATH
    assert hosts.host_version("none") is None


@pytest.mark.parametrize(
    "outcome",
    [
        subprocess.CompletedProcess(["claude"], 3, b"2.0", b""),
        subprocess.CompletedProcess(["claude"], 0, b"  ", b""),
        subprocess.TimeoutExpired("claude", 10),
        OSError("exec format error"),
    ],
)
def test_a_failing_empty_hung_or_unrunnable_probe_is_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: object
) -> None:
    executable = tmp_path / "claude"
    executable.write_text("", encoding="utf-8")
    executable.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))

    def run(*args: object, **kwargs: object) -> object:
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(subprocess, "run", run)
    assert hosts.host_version("claude") is None

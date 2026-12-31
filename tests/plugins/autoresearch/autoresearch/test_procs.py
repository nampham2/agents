"""Supervised children: exit codes, signals, output files, stdin, and the process-group kill on timeout."""

from __future__ import annotations

import os
import signal
import sys
import time
from pathlib import Path

import autoresearch_procs as procs
import pytest


def _run(
    tmp_path: Path, argv: list[str], *, timeout: float = 10, grace: float = 5.0, stdin: bytes | None = None
) -> procs.ProcResult:
    return procs.run_supervised(
        argv,
        cwd=tmp_path,
        env={"PATH": os.environ["PATH"]},
        stdout=tmp_path / "out.log",
        stderr=tmp_path / "err.log",
        timeout=timeout,
        grace=grace,
        stdin=stdin,
    )


def _gone(pid: int) -> bool:
    """Whether `pid` is gone; a killed grandchild is reaped by init shortly after SIGKILL."""
    for _ in range(400):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.005)
    return False


def test_exit_code_output_files_and_stdin(tmp_path: Path) -> None:
    code = "import sys; data = sys.stdin.read(); print(data); print('e', file=sys.stderr); sys.exit(4)"
    result = _run(tmp_path, [sys.executable, "-c", code], stdin=b"hello")
    assert (result.exit_code, result.signal, result.timed_out) == (4, None, False)
    assert (tmp_path / "out.log").read_text() == "hello\n"
    assert (tmp_path / "err.log").read_text() == "e\n"
    assert result.pid > 0 and result.seconds >= 0


def test_a_signal_and_merged_output(tmp_path: Path) -> None:
    code = "import os, signal; print('x', flush=True); os.kill(os.getpid(), signal.SIGTERM)"
    log = tmp_path / "merged.log"
    result = procs.run_supervised(
        [sys.executable, "-c", code], cwd=tmp_path, env={}, stdout=log, stderr=log, timeout=10
    )
    assert (result.exit_code, result.signal) == (None, signal.SIGTERM)
    assert log.read_text() == "x\n"


def test_a_missing_executable_is_exit_127(tmp_path: Path) -> None:
    result = _run(tmp_path, [str(tmp_path / "absent")])
    assert (result.exit_code, result.timed_out) == (127, False)
    assert "cannot start" in (tmp_path / "err.log").read_text()


@pytest.mark.parametrize("ignore_term", [False, True])
def test_timeout_kills_process_group(tmp_path: Path, ignore_term: bool) -> None:
    # The shell leaves a background grandchild in its group; both must be gone after the kill, even
    # when the group ignores SIGTERM and only the SIGKILL after the grace period stops it.
    trap = "trap '' TERM; " if ignore_term else ""
    script = f"{trap}sleep 30 & echo $! > child.pid; sleep 30"
    result = _run(tmp_path, ["/bin/sh", "-c", script], timeout=0.3, grace=0.1)
    assert result.timed_out and result.exit_code is None
    child = int((tmp_path / "child.pid").read_text())
    assert _gone(child)
    assert not procs.group_alive(result.pid)


def test_group_helpers_tolerate_a_vanished_or_foreign_group(monkeypatch: pytest.MonkeyPatch) -> None:
    def denied(pgid: int, number: int) -> None:
        raise PermissionError

    monkeypatch.setattr(os, "killpg", denied)
    assert not procs.group_alive(1)  # a group of zombies answers EPERM on macOS
    procs.kill_group(1, 1)

    calls: list[int] = []

    def vanish_on_kill(pgid: int, number: int) -> None:
        calls.append(number)
        if number == signal.SIGKILL:
            raise ProcessLookupError

    monkeypatch.setattr(os, "killpg", vanish_on_kill)
    procs.kill_group(12345, 0)  # alive for the probe, gone by the SIGKILL
    assert calls == [signal.SIGTERM, signal.SIGKILL]

    def gone(pgid: int, number: int) -> None:
        raise ProcessLookupError

    monkeypatch.setattr(os, "killpg", gone)
    procs.kill_group(12345, 1)
    assert not procs.group_alive(12345)

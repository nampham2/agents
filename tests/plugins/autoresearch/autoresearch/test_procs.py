"""Supervised children: exit codes, signals, output files, stdin, and the process-group kill on timeout."""

from __future__ import annotations

import os
import signal
import subprocess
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


def _stat(root: Path, pid: int, comm: str, state: str, pgrp: int) -> None:
    (root / str(pid)).mkdir(parents=True)
    (root / str(pid) / "stat").write_text(f"{pid} ({comm}) {state} 1 {pgrp} {pgrp} 0 -1 4194560 0 0\n")


def test_a_group_of_zombies_is_dead_where_proc_tells(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # On Linux killpg(pgid, 0) succeeds while a zombie member waits for its parent; /proc decides.
    monkeypatch.setattr(os, "killpg", lambda pgid, number: None)
    root = tmp_path / "proc"
    _stat(root, 700, "sleep", "Z", 700)
    _stat(root, 701, "odd ) name (x", "Z", 700)  # comm holds spaces and parentheses
    _stat(root, 800, "other", "S", 800)  # a live process of another group
    (root / "self").mkdir()  # not a pid
    (root / "702").mkdir()  # vanished: no stat left
    (root / "704").mkdir()
    (root / "704" / "stat").write_text("704 (cut")  # truncated: no fields after the name
    (root / "uptime").write_text("1\n")
    monkeypatch.setattr(procs, "PROC_ROOT", root)
    assert not procs.group_alive(700)
    _stat(root, 703, "sh", "S", 700)
    assert procs.group_alive(700)
    assert procs.group_alive(800)


def test_without_proc_the_probe_answers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(os, "killpg", lambda pgid, number: None)
    monkeypatch.setattr(procs, "PROC_ROOT", tmp_path / "absent")
    assert procs.group_alive(700)


def _zombie(pid: int) -> bool:
    for _ in range(200):
        state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout
        if state.startswith("Z"):
            return True
        time.sleep(0.005)
    return False


def test_kill_group_reaps_its_own_children_only_when_asked(tmp_path: Path) -> None:
    # A caller holding no Popen (recover, cancel) collects the zombie its killed child leaves.
    child = procs.spawn(
        ["sleep", "30"], cwd=tmp_path, env=dict(os.environ), stdout=tmp_path / "o", stderr=tmp_path / "o"
    )
    os.killpg(child.pid, signal.SIGKILL)
    assert _zombie(child.pid)  # its status is still unread
    procs.kill_group(child.pid, 0, reap=True)
    assert not procs.group_alive(child.pid)
    with pytest.raises(ChildProcessError):
        os.waitpid(child.pid, os.WNOHANG)
    child.returncode = -signal.SIGKILL  # its status went to the reap; keep Popen from waiting again
    kept = procs.spawn(
        ["sleep", "30"], cwd=tmp_path, env=dict(os.environ), stdout=tmp_path / "o", stderr=tmp_path / "o"
    )
    procs.kill_group(kept.pid, 0)
    assert kept.wait() in (-signal.SIGTERM, -signal.SIGKILL)  # without reap the status is still the owner's to read


def test_tracked_groups_are_kept_until_stopped_and_killed_on_request(tmp_path: Path) -> None:
    with procs.tracked() as groups:
        done = procs.spawn(["true"], cwd=tmp_path, env=dict(os.environ), stdout=tmp_path / "o", stderr=tmp_path / "o")
        left = procs.spawn(
            ["sleep", "30"], cwd=tmp_path, env=dict(os.environ), stdout=tmp_path / "o", stderr=tmp_path / "o"
        )
        assert groups == {done.pid, left.pid}
        done.wait()
        procs.kill_group(done.pid, 0)
        assert groups == {left.pid}  # a group the supervisor stopped is forgotten
        assert procs.kill_tracked(groups, 0.1) == [left.pid]
        assert groups == set() and left.wait() == -signal.SIGTERM
    outside = procs.spawn(["true"], cwd=tmp_path, env=dict(os.environ), stdout=tmp_path / "o", stderr=tmp_path / "o")
    assert outside.wait() == 0 and procs._TRACKED == []


def _checks_identity_of_live_and_gone_processes() -> None:
    own = procs.identity(os.getpid())
    assert own and own == procs.identity(os.getpid())
    assert procs.owned_group(os.getpid(), own)
    assert not procs.owned_group(os.getpid(), None)  # nothing recorded: not provably ours
    assert not procs.owned_group(os.getpid(), "another start")
    child = subprocess.Popen(["true"])
    child.wait()
    assert procs.identity(child.pid) is None  # gone


def test_identity_is_the_start_time_of_a_live_process(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # The `ps -o lstart=` path, taken wherever /proc is absent; forced here so every OS runs it.
    monkeypatch.setattr(procs, "PROC_ROOT", tmp_path / "absent")
    _checks_identity_of_live_and_gone_processes()

    def no_ps(*arguments: object, **options: object) -> None:
        raise OSError("no ps")

    monkeypatch.setattr(subprocess, "run", no_ps)
    assert procs.identity(os.getpid()) is None


@pytest.mark.skipif(not procs.PROC_ROOT.is_dir(), reason="the real /proc path exists only on Linux")
def test_identity_from_the_real_proc() -> None:
    _checks_identity_of_live_and_gone_processes()


def test_identity_reads_the_start_time_from_proc(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "proc"
    (root / "700").mkdir(parents=True)
    fields = " ".join(str(number) for number in range(3, 25))  # fields 3 to 24; field 22 is "22"
    (root / "700" / "stat").write_text(f"700 (odd ) name) S {fields[2:]}\n")
    (root / "701").mkdir()
    (root / "701" / "stat").write_text("701 (cut) S 1 2\n")
    monkeypatch.setattr(procs, "PROC_ROOT", root)
    assert procs.identity(700) == "22"
    assert procs.identity(701) is None  # truncated
    assert procs.identity(702) is None  # no such process

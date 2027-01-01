"""Supervised child processes (section 7.3): own session and process group, output to files, timeout, kill.

Every child starts in a new session, so its process group id equals its pid and one `killpg` reaches
every process it spawned. Output goes to files, never pipes, so a chatty child cannot block.
"""

import contextlib
import os
import signal
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

POLL_SECONDS = 0.01
KILL_SETTLE_SECONDS = 1.0
PROC_ROOT = Path("/proc")


class ProcResult(NamedTuple):
    exit_code: int | None
    signal: int | None
    timed_out: bool
    seconds: float
    pid: int


def spawn(
    argv: list[str], *, cwd: Path, env: dict[str, str], stdout: Path, stderr: Path, stdin: int | None = None
) -> subprocess.Popen[bytes]:
    """Start `argv` in a new session with its output in files; the same path for both merges them."""
    stdout.parent.mkdir(parents=True, exist_ok=True)
    stderr.parent.mkdir(parents=True, exist_ok=True)
    with stdout.open("wb") as out:
        if stderr == stdout:
            return subprocess.Popen(
                argv, cwd=cwd, env=env, stdout=out, stderr=subprocess.STDOUT, stdin=stdin, start_new_session=True
            )
        with stderr.open("wb") as err:
            return subprocess.Popen(argv, cwd=cwd, env=env, stdout=out, stderr=err, stdin=stdin, start_new_session=True)


def _live_member(pgid: int, proc_root: Path) -> bool:
    """Whether /proc lists a process of the group that is not a zombie; unreadable entries are skipped."""
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            fields = (entry / "stat").read_text(encoding="ascii", errors="replace").rpartition(")")[2].split()
        except OSError:
            continue  # gone between the listing and the read, or not ours to read
        if len(fields) > 2 and fields[2] == str(pgid) and fields[0] not in ("Z", "X"):
            return True
    return False


def group_alive(pgid: int) -> bool:
    """Whether any process of the group can still run. A group left with only zombies answers EPERM
    on macOS; the supervisor only signals groups it started, so EPERM means nothing is left to stop.
    Linux lets the probe reach a zombie, so where /proc exists it decides from the members' states."""
    try:
        os.killpg(pgid, 0)
    except (ProcessLookupError, PermissionError):
        return False
    if not PROC_ROOT.is_dir():
        return True
    return _live_member(pgid, PROC_ROOT)


def _reap(pgid: int) -> None:
    """Collect the exit status of every child of this process in the group that has ended."""
    try:
        while os.waitpid(-pgid, os.WNOHANG)[0]:
            pass
    except ChildProcessError:
        pass  # none of the group is our child, or all of it is collected


def _wait_gone(pgid: int, seconds: float, sleep: Callable[[float], None]) -> bool:
    """Poll until the group is gone (True) or `seconds` pass (False); no probe at all for 0."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if not group_alive(pgid):
            return True
        sleep(POLL_SECONDS)
    return False


def kill_group(pgid: int, grace: float, *, sleep: Callable[[float], None] = time.sleep, reap: bool = False) -> None:
    """SIGTERM the group, wait up to `grace` seconds for it to go, then SIGKILL what is left and wait
    briefly for it to die. With `reap`, the children of this process left in the group as zombies are
    collected; only a caller that holds no `Popen` for the group passes it, or `Popen.wait` reads 0."""
    try:
        os.killpg(pgid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        pass  # gone already, or only zombies left (macOS)
    else:
        if not _wait_gone(pgid, grace, sleep):
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(pgid, signal.SIGKILL)
                _wait_gone(pgid, KILL_SETTLE_SECONDS, sleep)
    if reap:
        _reap(pgid)


def _codes(returncode: int) -> tuple[int | None, int | None]:
    return (None, -returncode) if returncode < 0 else (returncode, None)


def run_supervised(
    argv: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    stdout: Path,
    stderr: Path,
    timeout: float,
    grace: float = 5.0,
    stdin: bytes | None = None,
) -> ProcResult:
    """Run `argv` to completion or until `timeout`, when its whole process group is killed."""
    start = time.monotonic()
    try:
        process = spawn(
            argv, cwd=cwd, env=env, stdout=stdout, stderr=stderr, stdin=subprocess.PIPE if stdin else subprocess.DEVNULL
        )
    except OSError as error:
        stderr.write_text(f"cannot start {argv[0]}: {error}\n", encoding="utf-8")
        return ProcResult(127, None, False, time.monotonic() - start, 0)
    if stdin:
        assert process.stdin is not None
        process.stdin.write(stdin)
        process.stdin.close()
    timed_out = False
    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        kill_group(process.pid, grace)
        process.wait()
    else:
        kill_group(process.pid, 0)  # a background grandchild left in the group goes with its parent
    exit_code, number = _codes(process.returncode)
    return ProcResult(exit_code, number, timed_out, time.monotonic() - start, process.pid)

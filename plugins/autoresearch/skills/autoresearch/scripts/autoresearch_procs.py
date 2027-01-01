"""Supervised child processes (section 7.3): own session and process group, output to files, timeout, kill.

Every child starts in a new session, so its process group id equals its pid and one `killpg` reaches
every process it spawned. Output goes to files, never pipes, so a chatty child cannot block.

Inside `tracked()` every group this process starts is remembered until `kill_group` has stopped it,
so a `run` that is interrupted can kill what it left running. `identity` is the start time of a
group's leader: recorded at launch, it tells a later supervisor whether a recorded group id still
names the same process before it signals that group (after a reboot the id may name another).
"""

import contextlib
import os
import signal
import subprocess
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import NamedTuple

POLL_SECONDS = 0.01
KILL_SETTLE_SECONDS = 1.0
PROC_ROOT = Path("/proc")
_TRACKED: list[set[int]] = []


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
            process = subprocess.Popen(
                argv, cwd=cwd, env=env, stdout=out, stderr=subprocess.STDOUT, stdin=stdin, start_new_session=True
            )
        else:
            with stderr.open("wb") as err:
                process = subprocess.Popen(
                    argv, cwd=cwd, env=env, stdout=out, stderr=err, stdin=stdin, start_new_session=True
                )
    for groups in _TRACKED:
        groups.add(process.pid)
    return process


@contextmanager
def tracked() -> Iterator[set[int]]:
    """The groups started inside the block and not yet stopped by `kill_group`."""
    groups: set[int] = set()
    _TRACKED.append(groups)
    try:
        yield groups
    finally:
        _TRACKED.remove(groups)


def kill_tracked(groups: set[int], grace: float) -> list[int]:
    """Kill every group still in `groups` (children of this process); returns the ones killed."""
    killed = sorted(groups)
    for pgid in killed:
        kill_group(pgid, grace)
    return killed


def identity(pid: int) -> str | None:
    """The start time of process `pid`, or None when no such process can be read. Linux gives it in
    clock ticks since boot (`/proc/<pid>/stat` field 22); elsewhere `ps -o lstart=` prints it."""
    if PROC_ROOT.is_dir():
        try:
            fields = (PROC_ROOT / str(pid) / "stat").read_text(encoding="ascii", errors="replace")
        except OSError:
            return None
        rest = fields.rpartition(")")[2].split()
        return rest[19] if len(rest) > 19 else None
    try:
        listed = subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True, check=False, timeout=10
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return listed.stdout.strip() or None


def owned_group(pgid: int, recorded: str | None) -> bool:
    """Whether the group's leader is still the process whose start time was recorded at launch. A
    group without a record, or whose leader is gone or was started later, is not signalled."""
    return recorded is not None and identity(pgid) == recorded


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
    for groups in _TRACKED:
        groups.discard(pgid)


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

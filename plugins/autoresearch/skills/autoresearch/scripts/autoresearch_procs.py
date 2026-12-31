"""Supervised child processes (section 7.3): own session and process group, output to files, timeout, kill.

Every child starts in a new session, so its process group id equals its pid and one `killpg` reaches
every process it spawned. Output goes to files, never pipes, so a chatty child cannot block.
"""

import os
import signal
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

POLL_SECONDS = 0.01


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


def group_alive(pgid: int) -> bool:
    """Whether any process of the group can still run. A group left with only zombies answers EPERM
    on macOS; the supervisor only signals groups it started, so EPERM means nothing is left to stop."""
    try:
        os.killpg(pgid, 0)
    except (ProcessLookupError, PermissionError):
        return False
    return True


def kill_group(pgid: int, grace: float, *, sleep: Callable[[float], None] = time.sleep) -> None:
    """SIGTERM the group, wait up to `grace` seconds for it to go, then SIGKILL what is left."""
    try:
        os.killpg(pgid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        return
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        if not group_alive(pgid):
            return
        sleep(POLL_SECONDS)
    try:
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        return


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

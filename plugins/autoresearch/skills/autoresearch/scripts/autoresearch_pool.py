"""The supervised worker pool inside one `run` (catalogue entry T10, section 7.3).

`supervise` alternates two things until the policy stops and nothing is live: one step of the
policy (an iterator that yields a launch, or None when it has nothing to start now, and returns its
stop reason), and one pass over the live children (exits are ended, overdue children have their
whole process group killed). At most `workers` children run at once; children marked `timing` are
also capped at `timing_slots` and each holds one workspace timing lock (`locks/timing-<k>.lock`)
while it runs, so timing-sensitive runs of every campaign on the machine are serialized.

A launch is a dict: `key` (its dispatch key: a second launch of a live or ended key is ignored),
`argv`, `cwd`, `env`, `stdout`, `stderr`, `timeout` (seconds), `grace` (kill grace seconds), `timing`
(bool), and the callbacks `on_start(pid)` and `on_end(result)`. `on_end` is called exactly once per
key with `{exit_code, signal, timed_out, seconds, error}`, so a completion is never recorded twice.
"""

import fcntl
import os
import subprocess
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

if TYPE_CHECKING:
    from autoresearch_cli import Context

POLL_SECONDS = 0.05


class Child(NamedTuple):
    launch: dict[str, Any]
    process: "subprocess.Popen[bytes]"
    started: float
    deadline: float
    slot: int | None


class Pool:
    """The live children of one supervisor, with the worker and timing caps."""

    def __init__(self, workers: int, timing_slots: int, lock_dir: Path) -> None:
        self.workers = workers
        self.timing_slots = timing_slots
        self.lock_dir = lock_dir
        self.live: dict[str, Child] = {}
        self.pending: list[dict[str, Any]] = []
        self.seen: set[str] = set()
        self.ended: list[str] = []
        self.peak_workers = 0
        self.peak_timing = 0
        self._slots: dict[int, int] = {}

    def capacity(self) -> int:
        """Free worker slots, counting launches that wait for a timing slot."""
        return self.workers - len(self.live) - len(self.pending)

    def timing_live(self) -> int:
        return sum(1 for child in self.live.values() if child.launch.get("timing"))

    def _take_slot(self) -> int | None:
        if self.timing_live() >= self.timing_slots:
            return None
        self.lock_dir.mkdir(parents=True, exist_ok=True)
        for k in range(self.timing_slots):
            fd = os.open(self.lock_dir / f"timing-{k}.lock", os.O_RDWR | os.O_CREAT, 0o644)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                os.close(fd)
                continue
            self._slots[k] = fd
            return k
        return None

    def _free_slot(self, slot: int | None) -> None:
        fd = self._slots.pop(slot, None) if slot is not None else None
        if fd is not None:
            os.close(fd)

    def start(self, launch: dict[str, Any]) -> bool:
        """Start a launch now, or queue a timing launch until a slot frees; False for a repeated key."""
        if launch["key"] in self.seen:
            return False
        self.seen.add(launch["key"])
        self.pending.append(launch)
        self._start_pending()
        return True

    def _start_pending(self) -> None:
        for launch in list(self.pending):
            slot = self._take_slot() if launch.get("timing") else None
            if launch.get("timing") and slot is None:
                continue
            self.pending.remove(launch)
            self._spawn(launch, slot)

    def _spawn(self, launch: dict[str, Any], slot: int | None) -> None:
        from autoresearch_procs import spawn

        started = time.monotonic()
        try:
            process = spawn(
                launch["argv"],
                cwd=launch["cwd"],
                env=launch["env"],
                stdout=launch["stdout"],
                stderr=launch["stderr"],
                stdin=subprocess.DEVNULL,
            )
        except OSError:
            self._free_slot(slot)
            self._end(launch, {"exit_code": None, "signal": None, "timed_out": False, "seconds": 0.0}, "host_missing")
            return
        launch["on_start"](process.pid)
        self.live[launch["key"]] = Child(launch, process, started, started + launch["timeout"], slot)
        self.peak_workers = max(self.peak_workers, len(self.live))
        self.peak_timing = max(self.peak_timing, self.timing_live())

    def _end(self, launch: dict[str, Any], result: dict[str, Any], error: str | None = None) -> None:
        self.ended.append(launch["key"])
        launch["on_end"]({**result, "error": error})

    def reap(self) -> int:
        """End every exited child and kill every overdue one; the number ended."""
        from autoresearch_procs import kill_group

        count = 0
        for key, child in list(self.live.items()):
            timed_out = False
            if child.process.poll() is None:
                if time.monotonic() < child.deadline:
                    continue
                timed_out = True
                kill_group(child.process.pid, child.launch["grace"])
            child.process.wait()
            kill_group(child.process.pid, 0)  # a grandchild left in the group goes with its parent
            del self.live[key]
            self._free_slot(child.slot)
            code = child.process.returncode
            result = {
                "exit_code": None if code < 0 else code,
                "signal": -code if code < 0 else None,
                "timed_out": timed_out,
                "seconds": time.monotonic() - child.started,
            }
            self._end(child.launch, result)
            count += 1
        self._start_pending()
        return count

    def kill_all(self) -> None:
        """Kill every live group (cancellation); the next `reap` ends them."""
        from autoresearch_procs import kill_group

        for child in self.live.values():
            kill_group(child.process.pid, child.launch["grace"])
        for launch in self.pending:
            self._end(launch, {"exit_code": None, "signal": None, "timed_out": False, "seconds": 0.0}, "not_started")
        self.pending = []


def supervise(
    ctx: "Context",
    campaign: str,
    launches: Iterator[dict[str, Any] | None],
    pool: Pool,
    *,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Drive the policy and the children until the policy stops and nothing is live (section 7.3)."""
    stop: str | None = None
    while True:
        started = False
        if stop is None:
            try:
                launch = next(launches)
            except StopIteration as done:
                stop = done.value or "done"
                if stop == "cancelled":
                    pool.kill_all()
            else:
                started = launch is not None and pool.start(launch)
        ended = pool.reap()
        if stop is not None and not pool.live and not pool.pending:
            break
        if not started and not ended:
            sleep(POLL_SECONDS)
    return {
        "campaign": campaign,
        "stop_reason": stop,
        "ended": pool.ended,
        "peak_workers": pool.peak_workers,
        "peak_timing": pool.peak_timing,
    }

"""The supervised worker pool (section 7.3) with short shell children: the worker cap, serialized
timing runs, the timeout kill, deduplicated launches and completions, cancellation."""

from __future__ import annotations

from collections.abc import Generator
from pathlib import Path
from typing import Any

from autoresearch_cli import Context
from autoresearch_pool import Pool, supervise


def _launch(tmp_path: Path, key: str, seconds: float, events: list, *, timing: bool = False, timeout: float = 10):
    return {
        "key": key,
        "argv": ["sh", "-c", f"sleep {seconds}"],
        "cwd": tmp_path,
        "env": {"PATH": "/bin:/usr/bin"},
        "stdout": tmp_path / f"{key}.out",
        "stderr": tmp_path / f"{key}.err",
        "timeout": timeout,
        "grace": 0.1,
        "timing": timing,
        "on_start": lambda pid: events.append(("start", key)),
        "on_end": lambda result: events.append(("end", key, result)),
    }


def _policy(
    pool: Pool, launches: list[dict[str, Any]], stop: str = "done"
) -> Generator[dict[str, Any] | None, None, str]:
    for launch in launches:
        while pool.capacity() <= 0:
            yield None
        yield launch
    return stop


def _run(tmp_path: Path, pool: Pool, launches: list[dict[str, Any]], stop: str = "done") -> dict[str, Any]:
    ctx = Context(workspace=tmp_path, env={})
    return supervise(ctx, "c-1", _policy(pool, launches, stop), pool, sleep=lambda seconds: None)


def test_pool_respects_maximum_active_workers(tmp_path: Path) -> None:
    events: list = []
    pool = Pool(2, 1, tmp_path / "locks")
    result = _run(tmp_path, pool, [_launch(tmp_path, f"k{n}", 0.05, events) for n in range(4)])
    assert result["peak_workers"] == 2
    assert sorted(result["ended"]) == ["k0", "k1", "k2", "k3"]
    assert all(item[2]["exit_code"] == 0 for item in events if item[0] == "end")


def test_timing_runs_are_serialized_on_the_timing_slots(tmp_path: Path) -> None:
    events: list = []
    pool = Pool(3, 1, lock_dir=tmp_path / "locks")
    launches = [_launch(tmp_path, f"t{n}", 0.05, events, timing=True) for n in range(3)]
    result = _run(tmp_path, pool, [*launches, _launch(tmp_path, "w", 0.05, events)])
    assert result["peak_timing"] == 1
    assert sorted(result["ended"]) == ["t0", "t1", "t2", "w"]
    assert (tmp_path / "locks/timing-0.lock").exists()


def test_timing_lock_held_elsewhere_holds_the_launch_back(tmp_path: Path) -> None:
    import fcntl
    import os

    (tmp_path / "locks").mkdir()
    fd = os.open(tmp_path / "locks/timing-0.lock", os.O_RDWR | os.O_CREAT)
    fcntl.flock(fd, fcntl.LOCK_EX)
    pool = Pool(2, 1, lock_dir=tmp_path / "locks")
    events: list = []
    assert pool.start(_launch(tmp_path, "t", 0.01, events, timing=True)) is True
    assert pool.live == {} and len(pool.pending) == 1  # another campaign is timing
    os.close(fd)
    pool.reap()
    assert list(pool.live) == ["t"]
    pool.kill_all()
    while pool.live:
        pool.reap()


def test_overdue_child_is_killed_and_ended_once(tmp_path: Path) -> None:
    events: list = []
    pool = Pool(2, 1, tmp_path / "locks")
    launch = _launch(tmp_path, "slow", 30, events, timeout=0.05)
    result = _run(tmp_path, pool, [launch, launch])  # the repeated dispatch key launches nothing
    ends = [item for item in events if item[0] == "end"]
    assert len(ends) == 1 and ends[0][2]["timed_out"] is True and ends[0][2]["signal"] is not None
    assert [item for item in events if item[0] == "start"] == [("start", "slow")]
    assert result["ended"] == ["slow"]


def test_missing_executable_ends_with_host_missing(tmp_path: Path) -> None:
    events: list = []
    launch = {**_launch(tmp_path, "gone", 0, events), "argv": [str(tmp_path / "absent")]}
    _run(tmp_path, Pool(1, 1, tmp_path / "locks"), [launch])
    assert events[0][0] == "end" and events[0][2]["error"] == "host_missing"


def test_cancellation_kills_live_children(tmp_path: Path) -> None:
    events: list = []
    pool = Pool(2, 1, tmp_path / "locks")
    result = _run(tmp_path, pool, [_launch(tmp_path, "a", 30, events)], stop="cancelled")
    assert result["stop_reason"] == "cancelled"
    assert [item[2]["signal"] for item in events if item[0] == "end"] == [15]
    pool.pending.append(_launch(tmp_path, "b", 0, events, timing=True))
    pool.kill_all()
    assert events[-1][2]["error"] == "not_started"

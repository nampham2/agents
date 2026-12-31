"""The ledger writer (section 6.1): sequence under the lock, durable append, idempotency, lock timeout."""

from __future__ import annotations

import fcntl
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import autoresearch_ledger as ledger_module
import pytest
from autoresearch_errors import ConfigError, LedgerCorruptError, LockTimeoutError
from autoresearch_events import GENESIS
from autoresearch_files import canonical_json
from autoresearch_ledger import Ledger
from autoresearch_state import event_digest

from tests.conftest import AUTORESEARCH_SCRIPTS


def _append_resumed(ledger: Ledger, count: int = 1) -> list[dict[str, Any]]:
    with ledger.transaction("operator", timeout=1) as transaction:
        return [transaction.append("campaign_resumed", {}).event for _ in range(count)]


def test_appends_get_consecutive_sequences_and_a_digest_chain(ledger: Ledger) -> None:
    first = _append_resumed(ledger, 2)
    second = _append_resumed(ledger)
    events = ledger.read()
    assert [event["sequence"] for event in events] == [1, 2, 3]
    assert events == [*first, *second]
    assert events[0]["prev"] == GENESIS
    assert events[1]["prev"] == event_digest(events[0])
    assert ledger.path.read_bytes() == b"".join(canonical_json(event).encode() + b"\n" for event in events)
    assert ledger.path.stat().st_mode & 0o777 == 0o600
    assert ledger.lock_path.exists()


def test_the_append_is_fsynced_before_it_returns(ledger: Ledger, monkeypatch: pytest.MonkeyPatch) -> None:
    synced: list[int] = []
    real_fsync = os.fsync

    def fsync(fd: int) -> None:
        synced.append(os.fstat(fd).st_size)
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", fsync)
    with ledger.transaction("operator", timeout=1) as transaction:
        transaction.append("campaign_resumed", {})
        size = ledger.path.stat().st_size
        assert size in synced  # the ledger file itself, at its new length, before append returned


def test_a_duplicate_key_returns_the_first_event_and_writes_nothing(ledger: Ledger) -> None:
    with ledger.transaction("operator", timeout=1) as transaction:
        first = transaction.append("cancel_requested", {"reason": "a"}, key="cancel")
        again = transaction.append("cancel_requested", {"reason": "b"}, key="cancel")
    size = ledger.path.stat().st_size
    with ledger.transaction("operator", timeout=1) as transaction:
        later = transaction.append("cancel_requested", {"reason": "c"}, key="cancel")
    assert (first.duplicate, again.duplicate, later.duplicate) == (False, True, True)
    assert again.event == later.event == first.event
    assert ledger.path.stat().st_size == size
    assert len(ledger.read()) == 1


def test_the_transaction_state_matches_a_replay(ledger: Ledger) -> None:
    with ledger.transaction("operator", timeout=1) as transaction:
        transaction.append("cancel_requested", {"reason": "a"}, key="cancel")
        transaction.append("campaign_resumed", {})
        incremental = transaction.state
    with ledger.transaction("operator", timeout=1) as transaction:
        assert transaction.state == incremental
    assert incremental["keys"] == {"cancel": 1}


def test_append_after_the_transaction_ended_is_refused(ledger: Ledger) -> None:
    with ledger.transaction("operator", timeout=1) as transaction:
        pass
    with pytest.raises(RuntimeError, match="after the transaction ended"):
        transaction.append("campaign_resumed", {})


def test_a_writer_mistake_writes_nothing(ledger: Ledger) -> None:
    with ledger.transaction("operator", timeout=1) as transaction, pytest.raises(ValueError):
        transaction.append("cancel_requested", {}, key="cancel")
    assert not ledger.path.exists()


WRITER = """
import sys
from pathlib import Path
from autoresearch_ledger import Ledger
ledger = Ledger(Path(sys.argv[1]), "c1")
for _ in range(int(sys.argv[2])):
    with ledger.transaction("worker", timeout=20) as transaction:
        transaction.append("campaign_resumed", {})
"""


def test_concurrent_processes_get_unique_consecutive_sequences(ledger: Ledger) -> None:
    processes, appends = 4, 15
    env = {**os.environ, "PYTHONPATH": str(AUTORESEARCH_SCRIPTS)}
    children = [
        subprocess.Popen([sys.executable, "-c", WRITER, str(ledger.path), str(appends)], env=env)
        for _ in range(processes)
    ]
    assert [child.wait(timeout=20) for child in children] == [0] * processes
    events = ledger.read()
    assert [event["sequence"] for event in events] == list(range(1, processes * appends + 1))
    assert len({event["id"] for event in events}) == processes * appends


class FakeTime:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def test_a_held_lock_times_out_with_exit_9(workspace: Path) -> None:
    time = FakeTime()
    ledger = ledger_module.campaign_ledger(workspace, "c1", monotonic=time.monotonic, sleep=time.sleep)
    holder = os.open(ledger.lock_path, os.O_RDWR | os.O_CREAT)
    fcntl.flock(holder, fcntl.LOCK_EX)
    try:
        with pytest.raises(LockTimeoutError) as raised, ledger.transaction("operator", timeout=0.05):
            pass
    finally:
        os.close(holder)
    assert (raised.value.code, raised.value.exit_code) == ("lock_timeout", 9)
    assert raised.value.details == {"lock": str(ledger.lock_path), "timeout": 0.05}
    assert time.sleeps and all(seconds == ledger_module.LOCK_POLL_SECONDS for seconds in time.sleeps)
    assert time.now > 0.05


def test_the_lock_timeout_comes_from_the_environment(monkeypatch: pytest.MonkeyPatch, ledger: Ledger) -> None:
    assert ledger_module.lock_timeout({}) == 30.0
    assert ledger_module.lock_timeout({"AUTORESEARCH_LOCK_TIMEOUT": "2.5"}) == 2.5
    with pytest.raises(ConfigError, match="not a number"):
        ledger_module.lock_timeout({"AUTORESEARCH_LOCK_TIMEOUT": "soon"})
    monkeypatch.setenv("AUTORESEARCH_LOCK_TIMEOUT", "1")
    with ledger.transaction("operator") as transaction:
        assert transaction.state["last_sequence"] == 0


def test_a_reader_ignores_a_trailing_partial_line_without_repairing_it(ledger: Ledger) -> None:
    _append_resumed(ledger)
    with ledger.path.open("ab") as handle:
        handle.write(b'{"partial":')
    assert len(ledger.read()) == 1
    assert ledger.path.read_bytes().endswith(b'{"partial":')
    assert Ledger(ledger.path.with_name("absent.jsonl"), "c1").read() == []


@pytest.mark.parametrize(
    ("damage", "line", "reason"),
    [
        (b"not json\n", 2, "not JSON"),
        (None, 2, "not canonical JSON"),
    ],
)
def test_a_reader_reports_the_corrupt_line_and_its_offset(
    ledger: Ledger, damage: bytes | None, line: int, reason: str
) -> None:
    first = _append_resumed(ledger)[0]
    offset = ledger.path.stat().st_size
    second = {**first, "sequence": 2, "prev": event_digest(first)}
    with ledger.path.open("ab") as handle:
        handle.write(damage if damage is not None else (canonical_json(second) + " \n").encode())
    with pytest.raises(LedgerCorruptError, match=reason) as raised:
        ledger.read()
    assert raised.value.details == {"line": line, "offset": offset}


def test_a_chain_break_reports_its_offset(ledger: Ledger) -> None:
    first = _append_resumed(ledger)[0]
    offset = ledger.path.stat().st_size
    with ledger.path.open("ab") as handle:
        handle.write((canonical_json({**first, "sequence": 3}) + "\n").encode())
    with pytest.raises(LedgerCorruptError) as raised:
        ledger.read()
    assert raised.value.details["offset"] == offset
    assert raised.value.details["line"] == 2


@pytest.mark.parametrize("campaign", ["missing", "../c1", "C1", ""])
def test_an_unknown_or_malformed_campaign_is_missing(workspace: Path, campaign: str) -> None:
    with pytest.raises(ConfigError) as raised:
        ledger_module.campaign_ledger(workspace, campaign)
    assert (raised.value.code, raised.value.details) == ("campaign_missing", {"campaign": campaign})

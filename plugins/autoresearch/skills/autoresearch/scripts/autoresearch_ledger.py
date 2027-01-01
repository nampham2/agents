"""The only writer of `events.jsonl` ledgers (sections 6.1-6.3).

A writer holds the ledger's exclusive `flock` for one transaction: it repairs a torn tail, parses
and folds every committed line, allocates the next sequence from that state, appends one canonical
line with a single write, fsyncs it, then folds it in. Readers never lock: they see a prefix of
committed lines and ignore a trailing partial one.
"""

import fcntl
import json
import os
import re
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, NamedTuple

from autoresearch_errors import ConfigError, LedgerCorruptError, LockTimeoutError
from autoresearch_events import make_event, validate_event
from autoresearch_files import (
    DIRECTORY_MODE,
    FILE_MODE,
    canonical_json,
    compact_stamp,
    fsync_directory,
    utc_now,
    write_all,
    write_once,
)
from autoresearch_state import apply, fold

LOCK_TIMEOUT_VARIABLE = "AUTORESEARCH_LOCK_TIMEOUT"
DEFAULT_LOCK_TIMEOUT = 30.0
LOCK_POLL_SECONDS = 0.01
CAMPAIGN_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,79}")


def fault(point: str) -> None:
    """Crash-injection hook: a no-op that tests replace to stop the process at a named point.

    Points: `before_append:<type>`, `after_write:<type>` (written, not yet fsynced),
    `after_append:<type>` (durable, not yet folded), `before_preserve`, `after_preserve` (tail
    bytes saved, ledger not yet truncated), `after_truncate`, and the recover command's
    `before_views` and `after_views`.
    """


class AppendResult(NamedTuple):
    event: dict[str, Any]
    duplicate: bool


class RepairReport(NamedTuple):
    repaired_bytes: int
    preserved: Path | None


def lock_timeout(env: Mapping[str, str]) -> float:
    """Seconds to wait for a ledger lock: `AUTORESEARCH_LOCK_TIMEOUT`, else 30."""
    text = env.get(LOCK_TIMEOUT_VARIABLE, "")
    try:
        return float(text) if text else DEFAULT_LOCK_TIMEOUT
    except ValueError:
        raise ConfigError(
            "contract_invalid", f"{LOCK_TIMEOUT_VARIABLE}={text!r} is not a number of seconds", {"value": text}
        ) from None


def _committed(data: bytes) -> bytes:
    """The bytes up to and including the last newline; anything after is a torn append."""
    return data[: data.rfind(b"\n") + 1]


def parse_all(data: bytes, campaign: str) -> list[dict[str, Any]]:
    """Every committed event, checked line by line and folded for the chain; raises LedgerCorruptError."""
    events: list[dict[str, Any]] = []
    offset = 0
    for line, raw in enumerate(_committed(data).split(b"\n")[:-1], 1):
        try:
            try:
                event = json.loads(raw)
            except ValueError:
                raise LedgerCorruptError("ledger_corrupt", f"ledger line {line}: not JSON", {"line": line}) from None
            validate_event(event, line=line)
            if canonical_json(event).encode() != raw:
                raise LedgerCorruptError("ledger_corrupt", f"ledger line {line}: not canonical JSON", {"line": line})
            events.append(event)
        except LedgerCorruptError as error:
            error.details["offset"] = offset
            raise
        offset += len(raw) + 1
    _check_chain(events, campaign, data)
    return events


def _check_chain(events: list[dict[str, Any]], campaign: str, data: bytes) -> None:
    try:
        fold(events, campaign)
    except LedgerCorruptError as error:
        lines = _committed(data).split(b"\n")
        error.details["offset"] = sum(len(raw) + 1 for raw in lines[: error.details["line"] - 1])
        raise


class Ledger:
    """One `events.jsonl` with its `events.lock` and `corrupt/` beside it."""

    def __init__(
        self,
        path: Path,
        campaign: str,
        *,
        now: Callable[[], datetime] = utc_now,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.path = path
        self.campaign = campaign
        self.lock_path = path.with_name("events.lock")
        self.corrupt_dir = path.parent / "corrupt"
        self.now = now
        self._monotonic = monotonic
        self._sleep = sleep

    def _bytes(self) -> bytes:
        try:
            return self.path.read_bytes()
        except FileNotFoundError:
            return b""

    def read(self) -> list[dict[str, Any]]:
        """Committed events without the lock; a trailing partial line is ignored, not repaired."""
        return parse_all(self._bytes(), self.campaign)

    def _preserve(self, kind: str, data: bytes) -> Path:
        self.corrupt_dir.mkdir(mode=DIRECTORY_MODE, exist_ok=True)
        destination = self.corrupt_dir / f"{compact_stamp(self.now())}-{kind}.bytes"
        write_once(destination, data)
        return destination

    def repair_tail(self) -> RepairReport:
        """Move a torn trailing record to `corrupt/` and truncate it away. Caller holds the lock."""
        data = self._bytes()
        end = len(_committed(data))
        if end == len(data):
            return RepairReport(0, None)
        fault("before_preserve")
        destination = self._preserve("tail", data[end:])
        fault("after_preserve")
        os.truncate(self.path, end)
        fd = os.open(self.path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        fsync_directory(self.path.parent)
        fault("after_truncate")
        return RepairReport(len(data) - end, destination)

    def _acquire(self, fd: int, timeout: float) -> None:
        deadline = self._monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except BlockingIOError:
                if self._monotonic() > deadline:
                    raise LockTimeoutError(
                        "lock_timeout",
                        f"{self.lock_path} stayed locked for {timeout:g} s",
                        {"lock": str(self.lock_path), "timeout": timeout},
                    ) from None
                self._sleep(LOCK_POLL_SECONDS)

    def _preserve_corrupt(self, data: bytes) -> Path:
        """A full copy of a corrupt ledger, made once per content: every later command on the same
        bytes names the copy already kept instead of writing another."""
        for kept in sorted(self.corrupt_dir.glob("*-events.jsonl.bytes")):
            if kept.stat().st_size == len(data) and kept.read_bytes() == data:
                return kept
        return self._preserve("events.jsonl", data)

    def _load(self) -> list[dict[str, Any]]:
        data = self._bytes()
        try:
            return parse_all(data, self.campaign)
        except LedgerCorruptError as error:
            error.details["preserved"] = str(self._preserve_corrupt(data))
            raise

    @contextmanager
    def transaction(self, actor: str, *, timeout: float | None = None) -> Iterator["Transaction"]:
        """Hold the lock, repair the tail, fold every committed line and yield a Transaction."""
        wait = lock_timeout(os.environ) if timeout is None else timeout
        fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, FILE_MODE)
        try:
            self._acquire(fd, wait)
            repair = self.repair_tail()
            transaction = Transaction(self, actor, self._load(), repair)
            try:
                yield transaction
            finally:
                transaction.closed = True
        finally:
            os.close(fd)  # closing the descriptor releases the flock

    def write_line(self, line: bytes, type: str) -> None:
        """Append one newline-terminated line durably. Only a Transaction calls this."""
        created = not self.path.exists()
        fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, FILE_MODE)
        try:
            write_all(fd, line)
            fault("after_write:" + type)
            os.fsync(fd)
        finally:
            os.close(fd)
        if created:
            fsync_directory(self.path.parent)


class Transaction:
    """The folded state under the lock, and the only way to append."""

    def __init__(self, ledger: Ledger, actor: str, events: list[dict[str, Any]], repair: RepairReport) -> None:
        self.ledger = ledger
        self.repair = repair
        self.actor = actor
        self.events = events
        self.state = fold(events, ledger.campaign)
        self.closed = False

    def append(self, type: str, data: dict[str, Any], *, key: str | None = None, **ids: str | None) -> AppendResult:
        """Append one event, or return the event that already carries `key`."""
        if self.closed:
            raise RuntimeError("append after the transaction ended")
        if key is not None and key in self.state["keys"]:
            return AppendResult(self.events[self.state["keys"][key] - 1], True)
        event = make_event(
            campaign=self.ledger.campaign,
            sequence=self.state["last_sequence"] + 1,
            prev=self.state["last_digest"],
            type=type,
            actor=self.actor,
            data=data,
            ids=ids,
            key=key,
            now=self.ledger.now(),
        )
        line = canonical_json(event).encode() + b"\n"
        fault("before_append:" + type)
        self.ledger.write_line(line, type)
        fault("after_append:" + type)
        apply(self.state, event)
        self.events.append(event)
        return AppendResult(event, False)


def campaign_ledger(workspace: Path, campaign: str, **options: Any) -> Ledger:
    """The ledger of `WS/campaigns/<campaign>`; an unknown or malformed id is `campaign_missing`."""
    directory = workspace / "campaigns" / campaign
    if CAMPAIGN_ID.fullmatch(campaign) is None or not directory.is_dir():
        raise ConfigError("campaign_missing", f"no campaign {campaign!r} in {workspace}", {"campaign": campaign})
    return Ledger(directory / "events.jsonl", campaign, **options)

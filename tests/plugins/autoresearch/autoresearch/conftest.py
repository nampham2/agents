"""Shared fixtures of the autoresearch tests: an injected clock, a campaign ledger and crash points."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import autoresearch_ledger
import pytest
from autoresearch_ledger import Ledger


class SimulatedCrash(BaseException):
    """Raised at a fault point to stand for the process dying there."""


class Clock:
    """A clock that moves only when a test moves it."""

    def __init__(self) -> None:
        self.value = datetime(2026, 12, 31, 12, 0, 0, 123000, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += timedelta(seconds=seconds)


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    root = tmp_path / "ws"
    (root / "campaigns" / "c1").mkdir(parents=True)
    return root


@pytest.fixture
def ledger(workspace: Path, clock: Clock) -> Ledger:
    return autoresearch_ledger.campaign_ledger(workspace, "c1", now=clock)


@pytest.fixture
def crash_at(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], list[str]]:
    """Make `autoresearch_ledger.fault` raise SimulatedCrash at one named point; returns the points seen."""

    def arm(point: str) -> list[str]:
        seen: list[str] = []

        def fault(name: str) -> None:
            seen.append(name)
            if name == point:
                raise SimulatedCrash(name)

        monkeypatch.setattr(autoresearch_ledger, "fault", fault)
        return seen

    return arm

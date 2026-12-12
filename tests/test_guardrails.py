"""The suite guardrails of tests/conftest.py: parsing of the budget variable and the decision at session end."""

from __future__ import annotations

import time
from types import SimpleNamespace
from typing import Any

import pytest

from tests.conftest import (
    BUDGET,
    BUDGET_ENV,
    EXCESS,
    STARTED,
    is_controller,
    parse_budget,
    pytest_configure,
    pytest_sessionfinish,
    pytest_sessionstart,
    pytest_terminal_summary,
)


def namespace(**fields: Any) -> Any:
    return SimpleNamespace(**fields)


def standin_config(budget: float | None, elapsed: float | None, worker: bool = False) -> Any:
    """A config with a real stash, the budget set and a start `elapsed` seconds in the past."""
    config = namespace(stash=pytest.Stash())
    if worker:
        config.workerinput = {}
    config.stash[BUDGET] = budget
    if elapsed is not None:
        config.stash[STARTED] = time.monotonic() - elapsed
    return config


def finish(config: Any, status: pytest.ExitCode = pytest.ExitCode.OK) -> Any:
    session = namespace(config=config, exitstatus=status)
    pytest_sessionfinish(session, int(status))
    return session


@pytest.mark.parametrize("raw", ["", "   ", "\t"])
def test_an_unset_or_empty_budget_means_no_budget(raw: str) -> None:
    assert parse_budget(raw) is None


@pytest.mark.parametrize(("raw", "expected"), [("300", 300.0), (" 12.5 ", 12.5), ("1e2", 100.0), ("0.001", 0.001)])
def test_a_finite_number_above_zero_is_the_budget(raw: str, expected: float) -> None:
    assert parse_budget(raw) == expected


@pytest.mark.parametrize("raw", ["abc", "300s", "0", "-5", "nan", "inf", "-inf"])
def test_anything_else_is_a_usage_error_naming_the_variable(raw: str) -> None:
    with pytest.raises(pytest.UsageError, match=BUDGET_ENV):
        parse_budget(raw)


def test_workers_are_not_controllers_and_a_plain_process_is() -> None:
    assert is_controller(standin_config(None, None))
    assert not is_controller(standin_config(None, None, worker=True))


def test_configure_reads_the_variable_only_in_a_controller(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(BUDGET_ENV, "42")
    controller = namespace(stash=pytest.Stash())
    pytest_configure(controller)
    assert controller.stash[BUDGET] == 42.0
    worker = namespace(stash=pytest.Stash(), workerinput={})
    pytest_configure(worker)
    assert BUDGET not in worker.stash
    monkeypatch.setenv(BUDGET_ENV, "abc")
    with pytest.raises(pytest.UsageError, match=BUDGET_ENV):
        pytest_configure(namespace(stash=pytest.Stash()))
    monkeypatch.delenv(BUDGET_ENV)
    unset = namespace(stash=pytest.Stash())
    pytest_configure(unset)
    assert unset.stash[BUDGET] is None


def test_the_session_start_is_stamped_from_the_monotonic_clock() -> None:
    config = namespace(stash=pytest.Stash())
    before = time.monotonic()
    pytest_sessionstart(namespace(config=config))
    assert before <= config.stash[STARTED] <= time.monotonic()


def test_a_run_over_the_budget_fails_and_leaves_one_message() -> None:
    config = standin_config(budget=10, elapsed=25)
    assert finish(config).exitstatus == pytest.ExitCode.TESTS_FAILED
    message = config.stash[EXCESS]
    assert BUDGET_ENV in message and "10 s budget" in message and "25." in message


@pytest.mark.parametrize("elapsed", [0, 9.5])
def test_a_run_within_the_budget_keeps_its_status_and_has_no_message(elapsed: float) -> None:
    config = standin_config(budget=10, elapsed=elapsed)
    assert finish(config).exitstatus == pytest.ExitCode.OK
    assert EXCESS not in config.stash


def test_no_budget_never_changes_the_status() -> None:
    config = standin_config(budget=None, elapsed=10_000)
    assert finish(config).exitstatus == pytest.ExitCode.OK
    assert finish(namespace(stash=pytest.Stash())).exitstatus == pytest.ExitCode.OK  # no start, no budget
    unstamped = namespace(stash=pytest.Stash())
    unstamped.stash[BUDGET] = 1.0
    assert finish(unstamped).exitstatus == pytest.ExitCode.OK


KEPT = [pytest.ExitCode.INTERRUPTED, pytest.ExitCode.USAGE_ERROR, pytest.ExitCode.NO_TESTS_COLLECTED]


@pytest.mark.parametrize("status", KEPT)
def test_a_status_other_than_ok_is_kept_even_over_the_budget(status: pytest.ExitCode) -> None:
    assert finish(standin_config(budget=1, elapsed=50), status).exitstatus == status


def test_a_worker_never_judges_the_budget() -> None:
    config = standin_config(budget=None, elapsed=10_000, worker=True)
    assert finish(config).exitstatus == pytest.ExitCode.OK


class Reporter:
    def __init__(self) -> None:
        self.lines: list[tuple[str, str]] = []

    def section(self, title: str, **_: bool) -> None:
        self.lines.append(("section", title))

    def line(self, text: str, **_: bool) -> None:
        self.lines.append(("line", text))


def test_the_terminal_summary_prints_the_message_once_and_nothing_without_one() -> None:
    config = standin_config(budget=1, elapsed=5)
    finish(config)
    reporter: Any = Reporter()
    pytest_terminal_summary(reporter, config)
    assert reporter.lines == [("section", "suite budget"), ("line", config.stash[EXCESS])]
    quiet: Any = Reporter()
    pytest_terminal_summary(quiet, standin_config(budget=1, elapsed=0))
    assert quiet.lines == []

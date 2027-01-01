"""Budgets: caps, reservations against actuals, admission across live reservations, reconciliation."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import autoresearch_budget as budget
import pytest
from autoresearch_errors import BudgetError, RefusedError
from autoresearch_ledger import Ledger
from autoresearch_state import fold

from .conftest import Clock

PROFILE: dict[str, Any] = {
    "mode": "deterministic",
    "entry": {"timeout_seconds": 100},
    "checks": [{"timeout_seconds": 20}, {"timeout_seconds": 30}],
    "backend": {"kind": "local"},
    "measurement": None,
}


def _contract(**caps: Any) -> dict[str, Any]:
    values = {
        "max_trials": 4,
        "per_attempt_tokens": 1000,
        "model_token_cap": 2500,
        "deadline_minutes": None,
        "evaluator_compute_minutes": None,
        "reserved_confirmation_minutes": 0,
        "maximum_active_workers": 3,
        "max_outstanding_evaluations": 4,
        **caps,
    }
    return {"budget": values, "host": {"timeout_minutes": 30}}


def _reserve(transaction: Any, attempt: str, tokens: int = 1000) -> None:
    data = {
        "branch": "b01",
        "dispatch_key": f"d-{attempt}",
        "host": "h",
        "mode": "headless",
        "packet": "fresh",
        "parent_commit": "c",
        "worktree": "w",
        "token_sha256": "t",
        "session_id": "s",
        "reservation": {"tokens": tokens, "seconds": 60},
    }
    transaction.append("attempt_reserved", data, key=f"d-{attempt}", job="job-0001", attempt=attempt, round="trunk")


def _end(transaction: Any, attempt: str, seconds: float = 1500) -> None:
    outcome = {
        "outcome": "exited",
        "exit_code": 0,
        "signal": None,
        "seconds": seconds,
        "stdout_path": "o",
        "stderr_path": "e",
    }
    transaction.append("attempt_ended", outcome, key=f"end:{attempt}", attempt=attempt)


def _usage(transaction: Any, attempt: str, usage: dict[str, Any] | None, seconds: float = 1500) -> dict[str, Any]:
    reservation = {"tokens": 1000, "seconds": 60}
    charged = budget.charge_for(reservation, usage)
    data = {
        "target_kind": "attempt",
        "target": attempt,
        "known": charged["known"],
        "charged": {**charged, "worker_seconds": seconds, "evaluator_seconds": 0, "queue_seconds": 0},
        "reservation": reservation,
        "overshoot_tokens": charged["overshoot_tokens"],
        "pool": "search",
    }
    return transaction.append("usage_reconciled", data, key=f"usage:{attempt}").event


@pytest.fixture
def campaign(ledger: Ledger) -> Ledger:
    with ledger.transaction("operator", timeout=1) as transaction:
        transaction.append(
            "campaign_initialized",
            dict.fromkeys(
                (
                    "task_id objective repo base_commit workspace contract_path contract_sha256 cli_version"
                    " overlay_revision overlay_arm retro"
                ).split(),
                "x",
            ),
            key="init",
        )
    return ledger


def _state(ledger: Ledger) -> dict[str, Any]:
    return fold(ledger.read(), ledger.campaign)


def test_admission_refused_when_reservations_exceed_cap(campaign: Ledger, clock: Clock) -> None:
    contract = _contract()
    with campaign.transaction("supervisor", timeout=1) as transaction:
        first = budget.admit_attempt(transaction.state, contract, clock())
        assert first == budget.Reservation(tokens=1000, seconds=1800)
        assert first.data() == {"tokens": 1000, "seconds": 1800}
        _reserve(transaction, "att-0001")
        _reserve(transaction, "att-0002")
        with pytest.raises(BudgetError) as raised:
            budget.admit_attempt(transaction.state, contract, clock())
    assert (raised.value.code, raised.value.details, raised.value.exit_code) == (
        "admission_refused",
        {"limit": "token_cap"},
        7,
    )
    state = _state(campaign)
    assert state["budget"]["reserved"] == {
        "tokens": 2000,
        "evaluator_seconds_search": 0,
        "evaluator_seconds_confirmation": 0,
        "trials": 2,
    }
    assert budget.remaining(state, contract, clock())["tokens"] == 500


def test_missing_usage_keeps_the_full_reservation(campaign: Ledger, clock: Clock) -> None:
    with campaign.transaction("supervisor", timeout=1) as transaction:
        _reserve(transaction, "att-0001")
        _end(transaction, "att-0001")
        event = _usage(transaction, "att-0001", None)
        duplicate = transaction.append("usage_reconciled", event["data"], key="usage:att-0001")
    assert duplicate.duplicate
    assert event["data"]["known"] is False
    state = _state(campaign)
    assert state["budget"]["charged"]["tokens"] == 1000
    assert state["budget"]["reserved"]["tokens"] == 0
    assert state["attempts"]["att-0001"]["reconciled"] is True
    assert budget.charge_for({"tokens": 1000}, None) == {
        "known": False,
        "tokens": 1000,
        "input_tokens": None,
        "output_tokens": None,
        "cache_write_tokens": None,
        "cache_read_tokens": None,
        "cost_usd": None,
        "overshoot_tokens": 0,
    }


def test_known_usage_charges_input_output_and_cache_writes_and_reports_overshoot(campaign: Ledger) -> None:
    usage = {
        "input_tokens": 900,
        "output_tokens": 200,
        "cache_write_tokens": 100,
        "cache_read_tokens": 5000,
        "cost_usd": 0.5,
    }
    with campaign.transaction("supervisor", timeout=1) as transaction:
        _reserve(transaction, "att-0001")
        _end(transaction, "att-0001")
        event = _usage(transaction, "att-0001", usage)
    assert event["data"]["charged"]["tokens"] == 1200
    assert event["data"]["overshoot_tokens"] == 200
    state = _state(campaign)
    assert (state["budget"]["charged"]["tokens"], state["budget"]["overshoot_tokens"]) == (1200, 200)
    assert state["budget"]["charged"]["cost_usd"] == 0.5
    under = budget.charge_for({"tokens": 1000}, {"input_tokens": 10, "output_tokens": float("nan"), "cost_usd": "x"})
    assert (under["tokens"], under["overshoot_tokens"], under["cost_usd"], under["output_tokens"]) == (10, 0, None, 0)


def test_worker_seconds_sum_concurrent_sessions(campaign: Ledger, clock: Clock) -> None:
    with campaign.transaction("supervisor", timeout=1) as transaction:
        for index in (1, 2, 3):
            _reserve(transaction, f"att-000{index}", tokens=1)
        for index in (1, 2, 3):
            _end(transaction, f"att-000{index}")
            _usage(transaction, f"att-000{index}", {"input_tokens": 1})
    state = _state(campaign)
    assert budget.worker_seconds(state) == 4500 == state["budget"]["charged"]["worker_seconds"]


def test_trials_workers_deadline_and_intents_refuse_admission(campaign: Ledger, clock: Clock) -> None:
    with campaign.transaction("supervisor", timeout=1) as transaction:
        _reserve(transaction, "att-0001", tokens=0)
        state = transaction.state
    cases = [
        (_contract(max_trials=1), "budget_exhausted", "max_trials"),
        (_contract(maximum_active_workers=1), "admission_refused", "workers"),
    ]
    for contract, code, limit in cases:
        with pytest.raises(BudgetError) as raised:
            budget.admit_attempt(state, contract, clock())
        assert (raised.value.code, raised.value.details["limit"]) == (code, limit)
    started = budget._started(state)
    assert started is not None
    deadline = _contract(deadline_minutes=10)
    assert budget.admit_attempt(state, deadline, started + timedelta(minutes=9)).seconds == pytest.approx(60)
    with pytest.raises(BudgetError) as raised:
        budget.admit_attempt(state, deadline, started + timedelta(minutes=10))
    assert raised.value.code == "deadline_passed"
    for intent, code in (("pause", "campaign_paused"), ("cancel", "campaign_cancelled")):
        paused = {**state, "intents": {**state["intents"], intent: True}}
        with pytest.raises(RefusedError) as refused:
            budget.admit_attempt(paused, _contract(), clock())
        assert refused.value.code == code


def _request(transaction: Any, evaluation: str, reservation: budget.Reservation, backend: str = "local") -> None:
    data = {
        "role": "candidate",
        "stage": "development",
        "commit": "c",
        "workload": "w",
        "backend": backend,
        "reservation": reservation.data(),
    }
    transaction.append(
        "evaluation_requested",
        data,
        key=f"eval:{evaluation}",
        segment="seg-1",
        submission="sub-0001",
        evaluation=evaluation,
        round="trunk",
    )


def test_evaluation_admission_by_pool_with_confirmation_spill(campaign: Ledger) -> None:
    contract = _contract(evaluator_compute_minutes=10, reserved_confirmation_minutes=5)
    assert budget.evaluation_cost(PROFILE) == 150
    paired = {**PROFILE, "mode": "paired-latency", "measurement": {"pairs": 3}}
    assert budget.evaluation_cost(paired) == 2 * 3 * 100 + 2 * 50
    with campaign.transaction("supervisor", timeout=1) as transaction:
        first = budget.admit_evaluation(transaction.state, contract, PROFILE, "candidate")
        assert first == budget.Reservation(evaluator_seconds=150, pool="search")
        _request(transaction, "ev-0001", first)
        _request(transaction, "ev-0002", budget.admit_evaluation(transaction.state, contract, PROFILE, "baseline"))
        with pytest.raises(BudgetError) as raised:
            budget.admit_evaluation(transaction.state, contract, PROFILE, "candidate")
        assert raised.value.details == {"limit": "evaluator_budget"}
        conf = budget.admit_evaluation(transaction.state, contract, PROFILE, "confirmation")
        assert conf.data() == {"evaluator_seconds": 150, "pool": "confirmation"}
        _request(transaction, "ev-0003", conf)
        assert budget.admit_evaluation(transaction.state, contract, PROFILE, "final").pool == "confirmation"
        _request(transaction, "ev-0004", budget.admit_evaluation(transaction.state, contract, PROFILE, "final"))
        with pytest.raises(BudgetError):
            budget.admit_evaluation(transaction.state, contract, PROFILE, "final")
        state = transaction.state
    assert state["budget"]["reserved"]["evaluator_seconds_search"] == 300
    assert state["budget"]["reserved"]["evaluator_seconds_confirmation"] == 300
    left = budget.remaining(state, contract, campaign.now())
    assert (left["evaluator_seconds_search"], left["evaluator_seconds_confirmation"]) == (0, 0)
    assert budget.exhausted(state, contract, campaign.now(), PROFILE) is None  # evaluations outstanding


def test_evaluation_reconciliation_releases_the_pool(campaign: Ledger) -> None:
    contract = _contract(evaluator_compute_minutes=10, reserved_confirmation_minutes=5)
    with campaign.transaction("supervisor", timeout=1) as transaction:
        _request(transaction, "ev-0001", budget.Reservation(evaluator_seconds=150, pool="search"))
        data = {
            "target_kind": "evaluation",
            "target": "ev-0001",
            "known": True,
            "charged": {"tokens": 0, "evaluator_seconds": 120, "worker_seconds": 0, "cost_usd": None},
            "reservation": {"evaluator_seconds": 150, "pool": "search"},
            "overshoot_tokens": 0,
            "pool": "search",
        }
        transaction.append("usage_reconciled", data, key="usage:ev-0001")
        dev = {**data, "target_kind": "dev_score", "target": "att-0001", "pool": "development", "reservation": {}}
        transaction.append("usage_reconciled", dev, key="usage:dev")
        state = transaction.state
    assert state["budget"]["reserved"]["evaluator_seconds_search"] == 0
    assert state["budget"]["charged"]["evaluator_seconds"] == 240
    assert state["budget"]["charged"]["evaluator_seconds_development"] == 120
    assert state["evaluations"]["ev-0001"]["reconciled"] is True
    assert budget.remaining(state, contract, campaign.now())["evaluator_seconds_search"] == 300 - 120
    small = _contract(evaluator_compute_minutes=7, reserved_confirmation_minutes=5)
    assert budget.exhausted(state, small, campaign.now(), PROFILE) == "evaluator_budget"


def test_outstanding_command_evaluations_are_capped(campaign: Ledger) -> None:
    command = {**PROFILE, "backend": {"kind": "command"}}
    contract = _contract(max_outstanding_evaluations=1)
    with campaign.transaction("supervisor", timeout=1) as transaction:
        _request(
            transaction,
            "ev-0001",
            budget.admit_evaluation(transaction.state, contract, command, "candidate"),
            "command",
        )
        with pytest.raises(BudgetError) as raised:
            budget.admit_evaluation(transaction.state, contract, command, "candidate")
    assert raised.value.details == {"limit": "outstanding"}


def test_exhausted_names_the_limit_once_nothing_is_live(campaign: Ledger, clock: Clock) -> None:
    with campaign.transaction("supervisor", timeout=1) as transaction:
        _reserve(transaction, "att-0001")
        assert budget.exhausted(transaction.state, _contract(max_trials=1), clock()) is None  # live attempt
        _end(transaction, "att-0001")
        transaction.append("attempt_fenced", {"reason": "cancelled"}, key="fence:att-0001", attempt="att-0001")
        _usage(transaction, "att-0001", None)
        state = transaction.state
    assert state["attempts"]["att-0001"]["fenced"] is True
    assert budget.exhausted(state, _contract(max_trials=1), clock()) == "max_trials"
    assert budget.exhausted(state, _contract(model_token_cap=1999), clock()) == "token_cap"
    assert budget.exhausted(state, _contract(), clock()) is None
    started = budget._started(state)
    assert started is not None
    late = started + timedelta(minutes=11)
    assert budget.exhausted(state, _contract(deadline_minutes=10), late) == "deadline"
    assert budget.remaining(state, _contract(deadline_minutes=10), late)["deadline_seconds"] == -60


def test_attempt_lifecycle_handlers(campaign: Ledger) -> None:
    with campaign.transaction("supervisor", timeout=1) as transaction:
        _reserve(transaction, "att-0001")
        transaction.append(
            "attempt_started",
            {"pid": 7, "pgid": 7, "argv_sha256": "a", "prompt_path": "p"},
            key="start:att-0001",
            attempt="att-0001",
        )
        state = transaction.state
    attempt = state["attempts"]["att-0001"]
    assert (attempt["status"], attempt["pid"], attempt["pgid"]) == ("running", 7, 7)
    assert budget.live_attempts(state) == 1
    assert state["counters"]["attempt"] == 1
    assert budget.remaining(state, _contract(), campaign.now())["workers"] == 2
    assert budget.deadline_remaining({"started_at": None}, _contract(deadline_minutes=1), campaign.now()) is None

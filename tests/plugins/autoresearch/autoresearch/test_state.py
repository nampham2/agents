"""The fold: deterministic, chain-checked, extended by registered handlers."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import autoresearch_state as state_module
import pytest
from autoresearch_errors import LedgerCorruptError
from autoresearch_events import GENESIS, make_event

NOW = datetime(2026, 12, 31, 12, 0, tzinfo=UTC)


def _chain(count: int, campaign: str = "c1") -> list[dict[str, Any]]:
    chain: list[dict[str, Any]] = []
    prev = GENESIS
    for sequence in range(1, count + 1):
        event = make_event(
            campaign=campaign,
            sequence=sequence,
            prev=prev,
            type="cancel_requested",
            actor="operator",
            data={"reason": str(sequence)},
            ids={},
            key=f"k{sequence}",
            now=NOW,
        )
        chain.append(event)
        prev = state_module.event_digest(event)
    return chain


def test_empty_state_has_the_fixed_keys() -> None:
    state = state_module.empty_state("c1")
    assert state["campaign"] == "c1"
    assert (state["last_sequence"], state["last_digest"], state["keys"]) == (0, GENESIS, {})
    assert set(state["counters"]) == set(state_module.COUNTERS)
    assert state_module.fold([]) == state_module.empty_state("")
    assert state_module.fold([], "c9")["campaign"] == "c9"


def test_fold_is_deterministic_and_records_keys() -> None:
    chain = _chain(3)
    first, second = state_module.fold(chain), state_module.fold(list(chain))
    assert first == second
    assert first["keys"] == {"k1": 1, "k2": 2, "k3": 3}
    assert first["last_sequence"] == 3
    assert first["last_digest"] == state_module.event_digest(chain[-1])


def test_a_registered_handler_runs_and_a_second_registration_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(state_module, "HANDLERS", {})

    @state_module.register("cancel_requested")
    def cancel(state: dict[str, Any], event: dict[str, Any]) -> None:
        state["intents"]["cancel"] = True

    assert state_module.fold(_chain(1))["intents"]["cancel"] is True
    with pytest.raises(ValueError, match="already registered"):
        state_module.register("cancel_requested")(cancel)


def _broken(index: int, **changes: Any) -> list[dict[str, Any]]:
    chain = _chain(3)
    chain[index] = {**chain[index], **changes}
    return chain


@pytest.mark.parametrize(
    ("chain", "line", "reason"),
    [
        (_broken(1, sequence=3), 2, "sequence 3 where 2 was expected"),
        (_broken(2, prev=GENESIS), 3, "prev does not match the previous line's digest"),
        (_broken(0, campaign="c2"), 1, "campaign 'c2' in the ledger of 'c1'"),
    ],
)
def test_a_broken_chain_is_corruption(chain: list[dict[str, Any]], line: int, reason: str) -> None:
    with pytest.raises(LedgerCorruptError) as raised:
        state_module.fold(chain, "c1")
    assert raised.value.details == {"line": line, "reason": reason}


def test_a_repeated_key_is_corruption() -> None:
    chain = _chain(2)
    forged = {**chain[1], "key": "k1"}
    with pytest.raises(LedgerCorruptError, match="idempotency key 'k1' repeated"):
        state_module.fold([chain[0], forged])


def test_to_json_turns_sets_into_sorted_lists() -> None:
    state = state_module.empty_state("c1")
    state["intents"]["branch_pauses"] = {"b02", "b01"}
    state["decisions"] = [("a", {"x"})]
    plain = state_module.to_json(state)
    assert plain["intents"]["branch_pauses"] == ["b01", "b02"]
    assert plain["decisions"] == [["a", ["x"]]]

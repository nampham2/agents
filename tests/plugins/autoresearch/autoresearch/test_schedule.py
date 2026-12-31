"""The pure phase plans of the search policies (section 6.9, D-FORK-SCHEDULE)."""

from __future__ import annotations

from typing import Any

import pytest
from autoresearch_contract import FORK_PRESETS
from autoresearch_schedule import Phase, allocation, fork_phases, next_phase, plan, spent_fraction

SEARCH = {"fresh_starts": {"width": 4}, "fork": {"preset": "paper", **FORK_PRESETS["paper"]}}


def test_paper_preset_produces_the_recorded_rounds() -> None:
    assert plan("fork", SEARCH) == [
        Phase("round", 0.33, 4, 0.0825, "baseline"),
        Phase("round", 0.57, 4, 0.06, "leader"),
        Phase("trunk", 0.66),
        Phase("round", 0.9, 4, 0.06, "leader"),
        Phase("trunk", 1.0),
    ]


def test_local_pilot_fresh_starts_serial_and_optimizer_plans() -> None:
    pilot = {"fork": {"preset": "local-pilot", **FORK_PRESETS["local-pilot"]}}
    assert plan("fork", pilot) == [Phase("trunk", 0.5), Phase("round", 0.7, 2, 0.1, "leader"), Phase("trunk", 1.0)]
    assert plan("fresh-starts", SEARCH) == [Phase("round", 1.0, 4, 0.25, "baseline")]
    assert plan("serial", SEARCH) == plan("optimizer", SEARCH) == [Phase("trunk", 1.0)]


@pytest.mark.parametrize(
    ("override", "expected"),
    [
        ({"fanout_at": []}, [Phase("trunk", 1.0)]),
        ({"trunk_until": 1.0}, [Phase("trunk", 1.0)]),
        ({"fanout_at": [0.2], "branch_fraction": 0.5}, [Phase("trunk", 0.5), Phase("round", 1.0, 2, 0.5, "leader")]),
    ],
)
def test_overrides_recompute_the_phases(override: dict[str, Any], expected: list[Phase]) -> None:
    assert fork_phases({**FORK_PRESETS["local-pilot"], **override}) == expected


def _state(rounds: dict[str, Any], tokens: int = 0, trials: int = 0) -> dict[str, Any]:
    budget = {"charged": {"tokens": tokens}, "reserved": {"tokens": 0, "trials": trials}}
    return {"rounds": rounds, "budget": budget}


def test_next_phase_skips_finished_trunks_and_opened_rounds() -> None:
    phases = plan("fork", SEARCH)
    assert next_phase(phases, 0.0, _state({})) == (0, phases[0])
    opened = {"r001": {"phase": 0}}
    assert next_phase(phases, 0.1, _state(opened)) == (1, phases[1])
    assert next_phase(phases, 0.6, _state({"r002": {"phase": 1}})) == (2, phases[2])
    assert next_phase(phases, 0.7, _state({"r002": {"phase": 1}})) == (3, phases[3])
    assert next_phase(phases, 1.0, _state({"r003": {"phase": 3}})) is None


def test_spent_fraction_and_allocation() -> None:
    budget: dict[str, Any] = {"model_token_cap": 1000, "max_trials": 8, "per_attempt_tokens": 100}
    budget["maximum_active_workers"] = 2
    resolved = {"budget": budget, "host": {"timeout_minutes": 1}}
    assert spent_fraction(_state({}, tokens=200, trials=1), resolved) == 0.2
    assert spent_fraction(_state({}, tokens=0, trials=4), resolved) == 0.5
    assert allocation(Phase("round", 0.7, 2, 0.1), resolved) == {"tokens": 100, "trials": 1, "seconds": 60}
    assert allocation(Phase("round", 1.0, 4, 0.25), resolved) == {"tokens": 250, "trials": 2, "seconds": 240}
    budget["max_trials"] = None
    assert allocation(Phase("round", 1.0, 4, 0.25), resolved)["trials"] == 2
    assert spent_fraction(_state({}, tokens=300), resolved) == 0.3

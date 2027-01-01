"""Worker packets (design section 5): the fresh branch packet and the recovery packet."""

from __future__ import annotations

from typing import Any

import autoresearch_packets as packets

RESOLVED: dict[str, Any] = {
    "objective": "Reduce packaged bytes while preserving behavior.",
    "mutable_paths": ["src/"],
    "allow_symlinks": False,
    "allow_mode_changes": True,
    "required_checks": ["toy-check"],
    "evaluation": {
        "mode": "deterministic",
        "metric": "bytes",
        "direction": "lower",
        "minimum_gain": 0,
        "search_workload": "dev",
    },
    "budget": {"max_trials": 5},
    "search": {"max_submissions_per_attempt": 1},
    "resolution": {"profile": {"name": "toy-v1"}, "protected_paths": [".autoresearch/", ".gitmodules"]},
}
STATE: dict[str, Any] = {
    "leader": {"submission": "sub-0001", "commit": "c" * 40, "score": 12, "stage": "development"},
    "submissions": {"sub-0001": {"artifacts": [{"path": "model.bin", "sha256": "d" * 64, "size": 3}]}},
    "budget": {"reserved": {"trials": 2}},
    "branches": {"b01": {"question": "may I?", "answer": "yes", "tip": "e" * 40}},
}
ATTEMPT: dict[str, Any] = {
    "attempt": "att-0003",
    "branch": "b01",
    "parent_commit": "c" * 40,
    "reservation": {"tokens": 1000, "seconds": 600.0},
    "session_id": "s-1",
}


def test_the_fresh_packet_carries_the_contract_and_omits_history() -> None:
    text = packets.fresh_packet(STATE, RESOLVED, ATTEMPT, {"schema_version": 1})
    for expected in (
        RESOLVED["objective"],
        "c" * 40,
        "sub-0001",
        "model.bin",
        "d" * 64,
        "`src/`",
        ".autoresearch/",
        "toy-v1",
        "bytes (lower is better)",
        "development",
        "1000",
        "2 of 5",
        '"$AUTORESEARCH_BIN" submit --hypothesis',
        '"$AUTORESEARCH_BIN" ask --question',
    ):
        assert expected in text, expected
    for omitted in ("may I?", "transcript:", "Recommended", "strategy:"):
        assert omitted not in text
    assert text.startswith("# Autoresearch attempt att-0003")


def test_the_fresh_packet_from_the_baseline_and_without_trial_cap() -> None:
    state = {**STATE, "leader": None, "submissions": {}}
    resolved = {**RESOLVED, "budget": {"max_trials": None}}
    text = packets.fresh_packet(state, resolved, ATTEMPT, {})
    assert "no artifacts" in text and "unlimited" in text and "baseline" in text


def test_the_recovery_packet_restores_tip_session_and_answer() -> None:
    text = packets.recovery_packet(STATE, RESOLVED, ATTEMPT, {}, answer="yes")
    assert "Recovery" in text
    assert "e" * 40 in text and "s-1" in text
    assert "may I?" in text and "yes" in text
    plain = packets.recovery_packet(STATE, RESOLVED, ATTEMPT, {}, answer=None)
    assert "Operator answer" not in plain


def test_the_overlay_appends_its_prompt_and_selects_the_handoff() -> None:
    overlay = {"prompt": {"append": "Prefer small diffs."}, "handoff": {"format": "full"}}
    text = packets.fresh_packet(STATE, RESOLVED, ATTEMPT, overlay)
    assert text.rstrip().endswith("Prefer small diffs.")
    assert "allow_mode_changes" in text  # the full handoff lists every constraint
    compact = packets.fresh_packet(STATE, RESOLVED, ATTEMPT, {})
    assert "allow_mode_changes" not in compact

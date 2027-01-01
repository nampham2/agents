"""Overlay revisions (section 4.7.2) and the retro scope's pointer."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import autoresearch_overlays as overlays
import pytest
from autoresearch_errors import ConfigError, LedgerCorruptError, RefusedError
from autoresearch_files import canonical_json
from autoresearch_ledger import Ledger
from autoresearch_workspace import Layout

from .conftest import Clock

CAPS = {
    "search_defaults": {"max_consecutive_branch_failures": 3, "reset_after_rejections": 3},
    "tools": {"h": ["a", "b"]},
}
SCOPE = {"task_family": ["t-"], "evaluation_profile": "p", "repo": "/r"}


def test_a_narrowing_overlay_validates() -> None:
    overlay = {
        "schema_version": 1,
        "prompt": {"append": "x"},
        "handoff": {"format": "full", "log_tail_lines": 20},
        "search_defaults": {"max_consecutive_branch_failures": 2},
        "tools": {"h": ["a"]},
    }
    assert overlays.validate_overlay(overlay, CAPS) == []


@pytest.mark.parametrize(
    ("overlay", "problem"),
    [
        ({"schema_version": 2}, "schema_version"),
        ({"schema_version": 1, "prompt": "x"}, "prompt"),
        ({"schema_version": 1, "handoff": {"style": 1}}, "handoff allows"),
        ({"schema_version": 1, "handoff": {"format": "verbose"}}, "handoff.format"),
        ({"schema_version": 1, "handoff": {"log_tail_lines": 0}}, "log_tail_lines"),
        ({"schema_version": 1, "search_defaults": []}, "search_defaults must"),
        ({"schema_version": 1, "search_defaults": {"reset_after_rejections": 4}}, "outside 1..3"),
        ({"schema_version": 1, "search_defaults": {"max_trials": 1}}, "outside 1..None"),
        ({"schema_version": 1, "tools": ["a"]}, "tools must"),
        ({"schema_version": 1, "tools": {"h": ["a", "c"]}}, "subset"),
    ],
)
def test_an_overlay_may_only_narrow(overlay: dict, problem: str) -> None:
    problems = overlays.validate_overlay(overlay, CAPS)
    assert len(problems) == 1 and problem in problems[0], problems


def test_protected_areas_are_the_keys_outside_the_editable_scope() -> None:
    overlay = {"schema_version": 1, "prompt": {}, "tools": {}, "evaluator": 1, "budget": 2}
    assert overlays.protected_areas(overlay, ["prompt"]) == ["budget", "evaluator", "tools"]


def test_revisions_are_immutable_and_checked_against_their_content(tmp_path: Path) -> None:
    layout = Layout(tmp_path)
    overlay = {"schema_version": 1, "prompt": {"append": "x"}}
    assert overlays.store_revision(layout, dict(overlays.REV0), "rev-0", "b0") == "rev-0"
    rev = overlays.store_revision(layout, overlay, "rev-0", "b1")
    assert rev == overlays.store_revision(layout, overlay, "rev-0", "b1") == overlays.revision_id(overlay)
    assert overlays.load_revision(layout, rev) == overlay
    assert overlays.load_revision(layout, "rev-0") == {"schema_version": 1}
    path = layout.revision_dir(rev) / "overlay.json"
    path.chmod(0o600)
    path.write_text(canonical_json({"schema_version": 1, "prompt": {"append": "y"}}))
    for name in (rev, "rev-000000000000"):
        with pytest.raises(ConfigError) as raised:
            overlays.load_revision(layout, name)
        assert raised.value.code == "overlay_invalid"


def _pointer_ledger(tmp_path: Path, clock: Clock) -> Ledger:
    path = Layout(tmp_path).retro_ledger("rp")
    path.parent.mkdir(parents=True)
    return Ledger(path, "retro:rp", now=clock)


def _activation(expected: dict, revision: str = "rev-a") -> dict:
    canary = {"size": 1, "expires_at": "2027-01-30T12:00:00.123Z"}
    return {
        "scope_key": overlays.scope_key(SCOPE),
        "revision": revision,
        "expected_previous": expected,
        "mode": "canary",
        "canary": canary,
    }


def test_expected_previous_mismatch_refused(tmp_path: Path, clock: Clock) -> None:
    ledger = _pointer_ledger(tmp_path, clock)
    key = overlays.scope_key(SCOPE)
    incumbent = {"incumbent": "rev-0", "canary": None}
    with ledger.transaction("retro") as transaction:
        overlays.check_pointer(transaction.state, key, incumbent)
        transaction.append("overlay_activated", _activation(incumbent), key="activate:b1")
        with pytest.raises(RefusedError) as raised:
            overlays.check_pointer(transaction.state, key, incumbent)
    assert raised.value.code == "pointer_moved"
    assert raised.value.details["current"] == {"incumbent": "rev-0", "canary": "rev-a"}


def test_a_replayed_pointer_move_that_disagrees_is_corruption(tmp_path: Path, clock: Clock) -> None:
    ledger = _pointer_ledger(tmp_path, clock)
    stale = {"incumbent": "rev-9", "canary": None}
    with ledger.transaction("retro") as transaction, pytest.raises(LedgerCorruptError):
        transaction.append("overlay_activated", _activation(stale), key="activate:b1")


def test_assignment_alternates_during_the_canary_and_ends_at_its_size_or_expiry(tmp_path: Path, clock: Clock) -> None:
    layout = Layout(tmp_path)
    scope = {**SCOPE, "profile": "rp"}
    assert overlays.active_for(layout, scope, clock()) == ("rev-0", "incumbent", None, None)
    ledger = _pointer_ledger(tmp_path, clock)
    with ledger.transaction("retro") as transaction:
        transaction.append("overlay_activated", _activation({"incumbent": "rev-0", "canary": None}), key="activate:b1")
    assert overlays.active_for(layout, scope, clock()) == ("rev-a", "canary", "rev-0", "b1")
    campaign = layout.campaigns() / "c1"
    campaign.mkdir(parents=True)
    data = {"retro": False, "retro_profile": "rp", "retro_batch": "b1", "overlay_arm": "canary"}
    (campaign / "events.jsonl").write_text(canonical_json({"data": data}) + "\n")
    (layout.campaigns() / "empty").mkdir()
    assert overlays.active_for(layout, scope, clock()) == ("rev-0", "incumbent", None, None)  # size 1 reached
    (campaign / "events.jsonl").write_text(canonical_json({"data": {**data, "overlay_arm": "incumbent"}}) + "\n")
    assert overlays.active_for(layout, scope, clock()) == ("rev-0", "incumbent", None, "b1")
    assert overlays.active_for(layout, scope, clock() + timedelta(days=40)).arm == "incumbent"
    (campaign / "events.jsonl").write_text('{"data": ')
    assert overlays.first_event(campaign / "events.jsonl") is None


def test_in_scope_needs_family_profile_and_repository(tmp_path: Path) -> None:
    scope = {"task_family": ["t-"], "evaluation_profile": "p", "repo": str(tmp_path)}
    assert overlays.in_scope("t-1", "p", tmp_path, scope)
    assert not overlays.in_scope("u-1", "p", tmp_path, scope)
    assert not overlays.in_scope("t-1", "q", tmp_path, scope)
    assert not overlays.in_scope("t-1", "p", tmp_path / "x", scope)

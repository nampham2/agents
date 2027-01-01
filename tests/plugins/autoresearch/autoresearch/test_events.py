"""The event envelope (section 4.2): construction, writer checks and the reader's validation."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import autoresearch_events as events
import pytest
from autoresearch_errors import LedgerCorruptError

NOW = datetime(2026, 12, 31, 12, 0, tzinfo=UTC)


def _event(**overrides: Any) -> dict[str, Any]:
    arguments: dict[str, Any] = {
        "campaign": "c1",
        "sequence": 1,
        "prev": events.GENESIS,
        "type": "cancel_requested",
        "actor": "operator",
        "data": {"reason": "done"},
        "ids": {},
        "key": "cancel",
        "now": NOW,
    }
    arguments.update(overrides)
    return events.make_event(**arguments)


def test_make_event_fills_the_whole_envelope() -> None:
    event = _event(type="attempt_fenced", data={"reason": "cancelled"}, ids={"attempt": "att-0001"}, key="fence:x")
    assert event.keys() == events.ENVELOPE
    assert event["schema_version"] == events.SCHEMA_VERSION == 1
    assert len(event["id"]) == 32
    assert event["timestamp"] == "2026-12-31T12:00:00.000Z"
    assert {name: event[name] for name in events.ID_FIELDS} == {
        "segment": None,
        "round": None,
        "job": None,
        "attempt": "att-0001",
        "submission": None,
        "evaluation": None,
    }
    events.validate_event(event, line=1)


def test_every_registered_type_has_disjoint_required_and_optional_fields() -> None:
    assert len(events.EVENT_TYPES) == 61  # the 48 campaign and 12 retro-only types of section 4.2, plus
    # retro_proposal_recorded (D-T11-PROPOSAL, task T15)
    for name, spec in events.EVENT_TYPES.items():
        assert not spec.required & spec.optional, name
        assert set(spec.ids) <= set(events.ID_FIELDS), name


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"type": "nonsense"}, "unknown event type"),
        ({"data": {}}, "missing data field reason"),
        ({"data": {"reason": "x", "extra": 1}}, "unknown data field extra"),
        ({"ids": {"bogus": "x"}}, "unknown id bogus"),
        ({"type": "attempt_fenced", "data": {"reason": "x"}}, "missing id attempt"),
        ({"key": None}, "missing idempotency key"),
        ({"actor": "stranger"}, "unknown actor"),
    ],
)
def test_a_writer_mistake_is_a_value_error(overrides: dict[str, Any], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        _event(**overrides)


def test_an_unkeyed_type_needs_no_key() -> None:
    assert _event(type="campaign_resumed", data={}, key=None)["key"] is None


def _mutated(**changes: Any) -> dict[str, Any]:
    event = _event()
    event.update(changes)
    return event


@pytest.mark.parametrize(
    ("event", "reason"),
    [
        ([], "envelope fields differ"),
        ({**_event(), "extra": 1}, "envelope fields differ"),
        (_mutated(schema_version="1"), "schema_version '1'"),
        (_mutated(schema_version=True), "schema_version True"),
        (_mutated(id="xyz"), "malformed id"),
        (_mutated(campaign=""), "malformed campaign"),
        (_mutated(sequence=0), "malformed sequence"),
        (_mutated(sequence=True), "malformed sequence"),
        (_mutated(prev="0"), "malformed prev"),
        (_mutated(timestamp="2026-12-31"), "malformed timestamp"),
        (_mutated(actor="nobody"), "malformed actor"),
        (_mutated(key=3), "malformed key or ids"),
        (_mutated(round=3), "malformed key or ids"),
        (_mutated(data=[]), "malformed data"),
        (_mutated(type="unknown_type"), "unknown event type 'unknown_type'"),
        (_mutated(data={}), "cancel_requested lacks reason"),
    ],
)
def test_a_malformed_line_is_ledger_corruption(event: Any, reason: str) -> None:
    with pytest.raises(LedgerCorruptError) as raised:
        events.validate_event(event, line=7)
    assert (raised.value.code, raised.value.exit_code) == ("ledger_corrupt", 6)
    assert raised.value.details == {"line": 7, "reason": reason}


def test_a_newer_schema_version_is_its_own_code() -> None:
    with pytest.raises(LedgerCorruptError) as raised:
        events.validate_event(_mutated(schema_version=2, type="from_the_future"), line=3)
    assert raised.value.code == "ledger_schema_newer"


def test_a_reader_accepts_an_unknown_optional_data_field() -> None:
    events.validate_event(_mutated(data={"reason": "x", "added_later": True}), line=1)

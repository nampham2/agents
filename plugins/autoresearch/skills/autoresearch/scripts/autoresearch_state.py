"""Fold a ledger's events into the campaign state (section 4.3).

The fold is pure: the same events give the same state. Each owning module registers one small
handler per event type with `register`; a type without a handler changes only the bookkeeping
(sequence, digest, keys). The fold checks the chain itself, so a forged or reordered list fails.
"""

import importlib
from collections.abc import Callable, Iterable
from typing import Any

from autoresearch_errors import LedgerCorruptError
from autoresearch_events import GENESIS
from autoresearch_files import canonical_json, sha256_bytes

Handler = Callable[[dict[str, Any], dict[str, Any]], None]
HANDLERS: dict[str, Handler] = {}
# The modules that register fold handlers; imported once this module is ready, so every fold sees them.
HANDLER_MODULES = (
    "autoresearch_contract",
    "autoresearch_budget",
    "autoresearch_submit",
    "autoresearch_evaluate",
    "autoresearch_decide",
    "autoresearch_runner",
    "autoresearch_backend",
    "autoresearch_rounds",
    "autoresearch_optimizer",
    "autoresearch_overlays",
)
COUNTERS = ("branch", "round", "job", "attempt", "submission", "evaluation", "decision")


def register(type: str) -> Callable[[Handler], Handler]:
    """Decorator: make the function the fold handler of one event type."""

    def decorate(handler: Handler) -> Handler:
        if type in HANDLERS:
            raise ValueError(f"a handler for {type} is already registered")
        HANDLERS[type] = handler
        return handler

    return decorate


def empty_state(campaign: str) -> dict[str, Any]:
    return {
        "campaign": campaign,
        "repo": None,
        "status": "initializing",
        "intents": {"pause": False, "cancel": False, "branch_pauses": set()},
        "last_sequence": 0,
        "last_digest": GENESIS,
        "keys": {},
        "counters": dict.fromkeys(COUNTERS, 0),
        "resolved_sha256": None,
        "segment": None,
        "segments": {},
        "baseline": None,
        "leader": None,
        "branches": {},
        "attempts": {},
        "submissions": {},
        "evaluations": {},
        "rounds": {},
        "decisions": [],
        "budget": {
            "reserved": {
                "tokens": 0,
                "evaluator_seconds_search": 0,
                "evaluator_seconds_confirmation": 0,
                "trials": 0,
            },
            "charged": {"tokens": 0, "evaluator_seconds": 0, "worker_seconds": 0, "cost_usd": 0},
            "overshoot_tokens": 0,
        },
        "started_at": None,
        "closed_reason": None,
    }


def event_digest(event: dict[str, Any]) -> str:
    """The digest the next event's `prev` names: sha256 of the canonical line without its newline."""
    return sha256_bytes(canonical_json(event).encode())


def apply(state: dict[str, Any], event: dict[str, Any]) -> None:
    """Fold one event in place, after checking it continues the chain."""
    line = state["last_sequence"] + 1
    reason = None
    if event["campaign"] != state["campaign"]:
        reason = f"campaign {event['campaign']!r} in the ledger of {state['campaign']!r}"
    elif event["sequence"] != line:
        reason = f"sequence {event['sequence']} where {line} was expected"
    elif event["prev"] != state["last_digest"]:
        reason = "prev does not match the previous line's digest"
    elif event["key"] is not None and event["key"] in state["keys"]:
        reason = f"idempotency key {event['key']!r} repeated"
    if reason:
        raise LedgerCorruptError("ledger_corrupt", f"ledger line {line}: {reason}", {"line": line, "reason": reason})
    handler = HANDLERS.get(event["type"])
    if handler is not None:
        handler(state, event)
    if event["key"] is not None:
        state["keys"][event["key"]] = event["sequence"]
    state["last_sequence"] = event["sequence"]
    state["last_digest"] = event_digest(event)


def fold(events: Iterable[dict[str, Any]], campaign: str | None = None) -> dict[str, Any]:
    """The state after `events`; `campaign` names an empty ledger's campaign."""
    items = list(events)
    state = empty_state(campaign if campaign is not None else (items[0]["campaign"] if items else ""))
    for event in items:
        apply(state, event)
    return state


def to_json(value: Any) -> Any:
    """The state as plain JSON (sets become sorted lists), for derived views."""
    if isinstance(value, dict):
        return {key: to_json(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [to_json(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return sorted(value)
    return value


def load_handlers() -> None:
    """Import every handler-owning module (each registers its handlers on first import)."""
    for name in HANDLER_MODULES:
        importlib.import_module(name)


load_handlers()

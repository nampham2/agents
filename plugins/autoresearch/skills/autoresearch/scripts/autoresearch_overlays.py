"""Immutable overlay revisions (section 4.7.2) and the active pointer of a retro scope.

A revision is a small framework overlay (worker prompt, handoff format, search defaults within the
contract's caps, a selection among approved tools) stored write-once under `WS/retro/revisions/<rev>`
with an id derived from its content. The pointer a new campaign pins is folded from the retro ledger
(`WS/retro/ledgers/<profile>/events.jsonl`); only pointer events move it, each checked against the
pointer it expects, so a concurrent move is refused and a replay that disagrees is corruption.
"""

import json
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, NamedTuple

from autoresearch_errors import ConfigError, LedgerCorruptError, RefusedError
from autoresearch_files import DIRECTORY_MODE, canonical_json, sha256_bytes, write_once
from autoresearch_state import register
from autoresearch_workspace import Layout

REV0: dict[str, Any] = {"schema_version": 1}
EDITABLE_KEYS = ("prompt", "handoff", "search_defaults", "tools")
HANDOFF_FORMATS = ("compact", "full")
POINTER_EVENTS = ("overlay_activated", "overlay_expanded", "overlay_rolled_back")


class Assignment(NamedTuple):
    revision: str
    arm: Literal["incumbent", "canary"]
    canary_of: str | None
    batch: str | None = None


def revision_id(overlay: dict[str, Any]) -> str:
    """`rev-0` for the empty overlay, else `rev-<12 hex of its canonical sha256>` (section 4.1)."""
    if overlay == REV0:
        return "rev-0"
    return "rev-" + sha256_bytes(canonical_json(overlay).encode())[:12]


def protected_areas(overlay: dict[str, Any], editable: list[str]) -> list[str]:
    """Top-level keys an overlay may not change here: outside the schema or the profile's `editable`."""
    return sorted(key for key in overlay if key != "schema_version" and key not in editable)


def _is_count(value: Any, cap: Any) -> bool:
    return type(value) is int and cap is not None and 1 <= value <= cap


def _prompt_problems(prompt: Any) -> list[str]:
    if not isinstance(prompt, dict) or set(prompt) - {"append"} or not isinstance(prompt.get("append", ""), str):
        return ["prompt must be {append: text}"]
    return []


def _handoff_problems(handoff: Any) -> list[str]:
    if not isinstance(handoff, dict) or set(handoff) - {"format", "log_tail_lines"}:
        return ["handoff allows only format and log_tail_lines"]
    problems = []
    if handoff.get("format", "compact") not in HANDOFF_FORMATS:
        problems.append(f"handoff.format must be one of {', '.join(HANDOFF_FORMATS)}")
    if "log_tail_lines" in handoff and not _is_count(handoff["log_tail_lines"], 10000):
        problems.append("handoff.log_tail_lines must be a positive count")
    return problems


def _search_problems(search: Any, caps: dict[str, Any]) -> list[str]:
    if not isinstance(search, dict):
        return ["search_defaults must be a mapping"]
    limits = caps.get("search_defaults", {})
    return [
        f"search_defaults.{key}={value!r} is outside 1..{limits.get(key)}"
        for key, value in sorted(search.items())
        if not _is_count(value, limits.get(key))
    ]


def _tools_problems(tools: Any, caps: dict[str, Any]) -> list[str]:
    if not isinstance(tools, dict):
        return ["tools must map a host to its tools"]
    approved = caps.get("tools", {})
    return [
        f"tools.{host} must be a subset of the approved tools"
        for host, names in sorted(tools.items())
        if not isinstance(names, list) or not set(names) <= set(approved.get(host, ()))
    ]


CHECKS = {
    "prompt": lambda value, caps: _prompt_problems(value),
    "handoff": lambda value, caps: _handoff_problems(value),
    "search_defaults": _search_problems,
    "tools": _tools_problems,
}


def validate_overlay(overlay: dict[str, Any], caps: dict[str, Any]) -> list[str]:
    """Every problem of an overlay's editable keys against the caps (empty when it only narrows).

    `caps` is `{"search_defaults": {key: cap}, "tools": {host: [approved]}}`; keys outside the
    schema are `protected_areas`, reported there, not here.
    """
    if not isinstance(overlay, dict) or overlay.get("schema_version") != 1:
        return ["schema_version must be 1"]
    problems: list[str] = []
    for key, check in CHECKS.items():
        if key in overlay:
            problems += check(overlay[key], caps)
    return problems


def store_revision(layout: Layout, overlay: dict[str, Any], parent: str, batch: str) -> str:
    """Write the overlay once under its content id (plus the batch that proposed it); the id."""
    rev = revision_id(overlay)
    if rev == "rev-0":
        return rev
    directory = layout.revision_dir(rev)
    directory.mkdir(mode=DIRECTORY_MODE, parents=True, exist_ok=True)
    write_once(directory / "overlay.json", canonical_json(overlay).encode())
    write_once(directory / f"origin-{batch}.json", canonical_json({"parent": parent, "batch": batch}).encode())
    return rev


def load_revision(layout: Layout, rev: str) -> dict[str, Any]:
    """The overlay of a revision, checked against its id; `overlay_invalid` when missing or altered."""
    if rev == "rev-0":
        return dict(REV0)
    path = layout.revision_dir(rev) / "overlay.json"
    try:
        overlay = json.loads(path.read_bytes())
    except (OSError, ValueError):
        raise ConfigError("overlay_invalid", f"revision {rev} cannot be read at {path}", {"revision": rev}) from None
    if revision_id(overlay) != rev:
        raise ConfigError("overlay_invalid", f"revision {rev} does not match its content", {"revision": rev})
    return overlay


def scope_key(scope: dict[str, Any]) -> str:
    """`sha256(canonical({task_family, evaluation_profile, repo}))[:16]` (section 5.8)."""
    fields = {name: scope[name] for name in ("task_family", "evaluation_profile", "repo")}
    return sha256_bytes(canonical_json(fields).encode())[:16]


def in_scope(task_id: str, profile_name: str | None, repo: str | Path, scope: dict[str, Any]) -> bool:
    """Whether a campaign is comparable work of a retro scope: task family, evaluation profile, repo."""
    import os

    return (
        any(task_id.startswith(prefix) for prefix in scope["task_family"])
        and profile_name == scope["evaluation_profile"]
        and os.path.realpath(repo) == os.path.realpath(scope["repo"])
    )


# The retro ledger's fold: the registered handlers keep `state["retro"]`, so the ledger's own replay
# checks every pointer move, as the promotion handler checks the leader.


def empty_retro() -> dict[str, Any]:
    return {"passes": 0, "cursor": None, "last_batch_at": None, "batches": {}, "pointers": {}, "observed": {}}


def retro_state(state: dict[str, Any]) -> dict[str, Any]:
    """The retro part of a folded ledger state (empty for a new ledger)."""
    return state.setdefault("retro", empty_retro())


def pointer(retro: dict[str, Any], key: str) -> dict[str, Any]:
    """The pointer of a scope: `incumbent`, `canary` (None outside a canary) and the activation."""
    return retro["pointers"].get(key) or {"incumbent": "rev-0", "canary": None, "activation": None}


def pointer_view(retro: dict[str, Any], key: str) -> dict[str, Any]:
    """What a pointer event names as `expected_previous`."""
    current = pointer(retro, key)
    return {"incumbent": current["incumbent"], "canary": current["canary"]}


def check_pointer(state: dict[str, Any], key: str, expected: dict[str, Any]) -> None:
    """Refuse a move whose expected pointer is not the folded one (`pointer_moved`)."""
    current = pointer_view(retro_state(state), key)
    if current != expected:
        raise RefusedError(
            "pointer_moved",
            f"the overlay pointer of scope {key} moved",
            {"scope_key": key, "expected": expected, "current": current},
        )


def _moved(state: dict[str, Any], event: dict[str, Any], new: dict[str, Any]) -> None:
    data = event["data"]
    retro = retro_state(state)
    if pointer_view(retro, data["scope_key"]) != data["expected_previous"]:
        line = event["sequence"]
        reason = "a pointer event's expected previous pointer is not the pointer"
        raise LedgerCorruptError("ledger_corrupt", f"ledger line {line}: {reason}", {"line": line, "reason": reason})
    retro["pointers"][data["scope_key"]] = new


@register("overlay_activated")
def _on_activated(state: dict[str, Any], event: dict[str, Any]) -> None:
    data = event["data"]
    activation = {"batch": event["key"].removeprefix("activate:"), "at": event["timestamp"], **data["canary"]}
    incumbent = data["expected_previous"]["incumbent"]
    _moved(state, event, {"incumbent": incumbent, "canary": data["revision"], "activation": activation})


@register("overlay_expanded")
def _on_expanded(state: dict[str, Any], event: dict[str, Any]) -> None:
    _moved(state, event, {"incumbent": event["data"]["revision"], "canary": None, "activation": None})


@register("overlay_rolled_back")
def _on_rolled_back(state: dict[str, Any], event: dict[str, Any]) -> None:
    _moved(state, event, {"incumbent": event["data"]["restored"], "canary": None, "activation": None})


def _batch(state: dict[str, Any], batch: str) -> dict[str, Any]:
    return retro_state(state)["batches"].setdefault(
        batch, {"opened": None, "proposal": None, "arms": {}, "decision": None, "completed": None}
    )


@register("retro_batch_opened")
def _on_batch_opened(state: dict[str, Any], event: dict[str, Any]) -> None:
    _batch(state, event["data"]["batch"])["opened"] = event["data"]


@register("retro_candidate_proposed")
def _on_proposed(state: dict[str, Any], event: dict[str, Any]) -> None:
    _batch(state, event["data"]["batch"])["proposal"] = event["data"]


@register("retro_arm_launched")
def _on_arm(state: dict[str, Any], event: dict[str, Any]) -> None:
    _batch(state, event["data"]["batch"])["arms"][event["key"]] = event["data"]


@register("retro_decision")
def _on_retro_decision(state: dict[str, Any], event: dict[str, Any]) -> None:
    _batch(state, event["data"]["batch"])["decision"] = event["data"]


@register("retro_batch_completed")
def _on_batch_completed(state: dict[str, Any], event: dict[str, Any]) -> None:
    _batch(state, event["data"]["batch"])["completed"] = event["data"]["outcome"]
    retro_state(state)["last_batch_at"] = event["timestamp"]


@register("retro_cursor_advanced")
def _on_cursor(state: dict[str, Any], event: dict[str, Any]) -> None:
    retro_state(state)["cursor"] = event["data"]["to"]


@register("retro_pass_started")
def _on_pass(state: dict[str, Any], event: dict[str, Any]) -> None:
    retro_state(state)["passes"] += 1


@register("canary_observed")
def _on_observed(state: dict[str, Any], event: dict[str, Any]) -> None:
    retro_state(state)["observed"][event["data"]["campaign"]] = event["data"]


def parse_time(text: str) -> datetime:
    return datetime.fromisoformat(text)


def read_retro(layout: Layout, name: str) -> dict[str, Any]:
    """The folded retro state of a profile's ledger, read without its lock."""
    from autoresearch_ledger import Ledger

    events = Ledger(layout.retro_ledger(name), f"retro:{name}").read()
    from autoresearch_state import fold

    return retro_state(fold(events, f"retro:{name}"))


def first_event(path: Path) -> dict[str, Any] | None:
    """The first committed line of a ledger (`campaign_initialized`), or None."""
    try:
        with path.open("rb") as handle:
            line = handle.readline()
    except OSError:
        return None
    return json.loads(line) if line.endswith(b"\n") else None


def _canary_count(layout: Layout, name: str, batch: str) -> tuple[int, int]:
    """Campaigns initialized in scope during the canary of `batch`: all of them, and the canary arm's."""
    root = layout.campaigns()
    total = canaries = 0
    for directory in sorted(root.iterdir()) if root.is_dir() else ():
        event = first_event(directory / "events.jsonl")
        data = (event or {}).get("data", {})
        if data.get("retro") is False and data.get("retro_profile") == name and data.get("retro_batch") == batch:
            total += 1
            canaries += data.get("overlay_arm") == "canary"
    return total, canaries


def active_for(layout: Layout, scope: dict[str, Any], now: datetime) -> Assignment:
    """The revision a campaign initialized now in `scope` pins (D-CANARY-ASSIGN).

    `scope` is the retro profile's scope plus `profile` (its name) and `size` (`canary.size`).
    During an unexpired canary with room left the arms alternate, canary first; otherwise the
    active revision is the incumbent.
    """
    current = pointer(read_retro(layout, scope["profile"]), scope_key(scope))
    activation = current["activation"]
    if current["canary"] is None or now > parse_time(activation["expires_at"]):
        return Assignment(current["incumbent"], "incumbent", None)
    total, canaries = _canary_count(layout, scope["profile"], activation["batch"])
    if canaries >= activation["size"]:
        return Assignment(current["incumbent"], "incumbent", None)
    if total % 2 == 0:
        return Assignment(current["canary"], "canary", current["incumbent"], activation["batch"])
    return Assignment(current["incumbent"], "incumbent", None, activation["batch"])

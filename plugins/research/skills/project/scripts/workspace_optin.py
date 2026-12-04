"""The lightweight opt-in (policy 7) and the standing consent it gives.

One prompt turns lightweight mode on. Its text is stored verbatim as `opt_in` with its sha256, and while the mode
is on each tool gate that needs the user's words accepts `{"standing": "<opt-in id>"}` instead. The normalizer
here turns that form into the ordinary stored confirmation, whose source is `standing:<opt-in id>`, before any
site reads it; no stored shape gains a key.

"Standing" names two older things too: the standing review fallback and the standing answer of `decide`. This
module's form appears only where a confirmation goes, so the three never meet.
"""

from __future__ import annotations

import copy
import hashlib
import re
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any, TypeAlias

from workspace_fields import DANGEROUS_CATEGORIES, DANGEROUS_ENTRY_FIELDS, OPT_IN_FIELDS
from workspace_lib import WorkspaceError, project_mode

OPT_IN_ID = re.compile(r"optin-([1-9][0-9]*)")
STANDING_PREFIX = "standing:"
# The actions whose nested `confirmation` may take the standing form. `decide` keeps the stored shape.
CONFIRMATION_ACTIONS = ("retarget", "settings", "gates", "worktree", "maintenance", "cancel", "goldfish")
DANGEROUS_ACTION_LIMIT = 500
DANGEROUS_UNDO_LIMIT = 2000

# The contracts of the per-action rule tables `workspace_workflows` composes (design 4.4). A pre-rule refuses or
# returns a changed copy of the request; a builder returns the operation or None to defer to the shared build; a
# post-rule adds to the patch only fields the action may write, and to the result.
Built: TypeAlias = "tuple[dict[str, str], dict[str, Any] | None, dict[str, Any]]"
PreRule: TypeAlias = Callable[[Path, dict[str, Any], dict[str, Any]], dict[str, Any]]
Builder: TypeAlias = Callable[[Path, str, dict[str, Any], dict[str, Any]], "Built | None"]
PostRule: TypeAlias = Callable[[Path, dict[str, Any], dict[str, Any], Built], Built]

STANDING_MIXED = (
    'standing consent replaces source and response; send {"standing": "<opt-in id>"} alone where the user\'s words '
    "would go"
)
STANDING_WRITTEN = (
    "a source starting with 'standing:' is written by the tool; send {\"standing\": \"<opt-in id>\"} instead, or "
    "the user's own words"
)


def text_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def marker_safe_errors(text: object, field: str = "opt_in_text") -> list[str]:
    """Why `text` cannot be stored as a record: blank, a record marker, or a line that would be a heading."""
    if not isinstance(text, str) or not text.strip():
        return [f"{field} is blank; it must be non-empty text"]
    errors = []
    if "<!--" in text:
        errors.append(f"{field} contains '<!--', which could forge a record marker")
    if any(line.lstrip().startswith("#") for line in text.splitlines()):
        errors.append(f"{field} has a line that starts with '#', which would add a heading to the record")
    return errors


def _aware(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        return datetime.fromisoformat(value).tzinfo is not None
    except ValueError:
        return False


def _revision_in_range(value: object, state: dict[str, Any]) -> "str | None":
    """The finding for a record revision outside 0 to the state's revision, else None."""
    stored = state.get("revision")
    top = stored if isinstance(stored, int) else 0
    if type(value) is int and 0 <= value <= top:
        return None
    return f"revision must be 0 to {top}"


def opt_in_errors(value: object, state: dict[str, Any]) -> list[str]:
    """What is wrong with a stored `opt_in`: exact keys, its id, marker-safe text, the digest, time and revision."""
    if not isinstance(value, dict):
        return ["opt_in must be an object"]
    if set(value) != OPT_IN_FIELDS:
        return ["opt_in must have exactly the keys " + ", ".join(sorted(OPT_IN_FIELDS))]
    errors = []
    if not isinstance(value["id"], str) or OPT_IN_ID.fullmatch(value["id"]) is None:
        errors.append("opt_in id must be optin-<n>")
    text_errors = marker_safe_errors(value["text"], "opt_in text")
    errors += text_errors
    if not text_errors and value["sha256"] != text_sha256(value["text"]):
        errors.append("opt_in sha256 does not match its text; record a new opt-in")
    if not _aware(value["recorded_at"]):
        errors.append("opt_in recorded_at must be an aware ISO time")
    revision = _revision_in_range(value["revision"], state)
    if revision:
        errors.append(f"opt_in {revision}")
    return errors


def _entry_text_errors(entry: dict[str, Any]) -> list[str]:
    """The `action` and `undo` of a ledger entry: marker-safe text within its limit."""
    errors = []
    for key, limit in (("action", DANGEROUS_ACTION_LIMIT), ("undo", DANGEROUS_UNDO_LIMIT)):
        errors += marker_safe_errors(entry[key], key)
        if isinstance(entry[key], str) and len(entry[key]) > limit:
            errors.append(f"{key} must be at most {limit} characters")
    return errors


def _entry_errors(entry: object, state: dict[str, Any]) -> list[str]:
    """What is wrong with one ledger entry's shape; the evidence pointer is resolved by its writer."""
    if not isinstance(entry, dict):
        return ["must be an object"]
    if set(entry) != DANGEROUS_ENTRY_FIELDS:
        return ["must have exactly the keys " + ", ".join(sorted(DANGEROUS_ENTRY_FIELDS))]
    errors: list[str] = []
    if not (isinstance(entry["id"], str) and entry["id"].strip() and len(entry["id"]) <= 64):
        errors.append("id must be non-empty text of at most 64 characters")
    if entry["category"] not in DANGEROUS_CATEGORIES:
        errors.append("category must be one of " + ", ".join(DANGEROUS_CATEGORIES))
    errors += _entry_text_errors(entry)
    if not (isinstance(entry["evidence"], str) and entry["evidence"].strip()):
        errors.append("evidence must be one pointer")
    if not _aware(entry["recorded_at"]):
        errors.append("recorded_at must be an aware ISO time")
    revision = _revision_in_range(entry["revision"], state)
    if revision:
        errors.append(revision)
    standing = entry["standing"]
    if standing is not None and not (isinstance(standing, str) and OPT_IN_ID.fullmatch(standing)):
        errors.append("standing must be null or an opt-in id")
    return errors


def dangerous_errors(value: object, state: dict[str, Any]) -> list[str]:
    """What is wrong with a stored `dangerous_actions` ledger: a list of entries with unique ids."""
    if not isinstance(value, list):
        return ["dangerous_actions must be a list of entries"]
    errors = []
    seen: set[str] = set()
    for index, entry in enumerate(value):
        label = f"dangerous_actions[{index}]"
        errors += [
            f"{label} {error}" if error.startswith("must ") else f"{label}: {error}"
            for error in _entry_errors(entry, state)
        ]
        identity = entry.get("id") if isinstance(entry, dict) else None
        if not isinstance(identity, str):
            continue
        if identity in seen:
            errors.append(f"dangerous_actions[{index}]: duplicate id {identity}")
        seen.add(identity)
    return errors


def next_opt_in_id(state: dict[str, Any]) -> str:
    """`optin-<n>`: the stored record's number plus 1, or 1 when none is stored (or it is malformed)."""
    stored = state.get("opt_in")
    identity = stored.get("id") if isinstance(stored, dict) else None
    match = OPT_IN_ID.fullmatch(identity) if isinstance(identity, str) else None
    return f"optin-{int(match.group(1)) + 1 if match else 1}"


def opt_in_record(state: dict[str, Any], text: str, recorded_at: str) -> dict[str, Any]:
    """The opt-in record a turn-on writes, read at the revision of `state`."""
    return {
        "id": next_opt_in_id(state), "text": text, "sha256": text_sha256(text), "recorded_at": recorded_at,
        "revision": state["revision"],
    }


def standing_confirmation(state: dict[str, Any], opt_in_id: object) -> dict[str, str]:
    """The confirmation standing consent gives, or its refusal: lightweight on, the named opt-in, unchanged."""
    if project_mode(state) != "lightweight":
        raise WorkspaceError(
            "standing consent needs options.mode lightweight; this project is in normal mode, so send the user's words"
        )
    record = state.get("opt_in")
    stored = record.get("id") if isinstance(record, dict) else None
    if stored != opt_in_id:
        found = f"its opt-in is {stored!r}" if stored is not None else "the project has no opt-in"
        raise WorkspaceError(f"standing consent names {opt_in_id!r}, but {found}; cite the current opt_in id")
    assert isinstance(record, dict)
    errors = opt_in_errors(record, state)
    if any("sha256 does not match" in error for error in errors):
        raise WorkspaceError(
            "the opt-in text no longer matches its sha256; standing consent is refused until a new opt-in is recorded"
        )
    if errors:
        raise WorkspaceError(f"the stored opt_in is malformed: {errors[0]}")
    return {
        "source": f"{STANDING_PREFIX}{opt_in_id}",
        "response": (
            f"standing consent of opt-in {opt_in_id} (sha256 {record['sha256']}, recorded {record['recorded_at']}); "
            "no new user words"
        ),
    }


def _written_citation(request: dict[str, Any]) -> bool:
    """Whether the caller wrote a `standing:` source itself: top level, in a confirmation or an authorization."""
    sources = [request.get("source")]
    sources += [
        request[key].get("source") for key in ("confirmation", "authorization") if isinstance(request.get(key), dict)
    ]
    return any(isinstance(source, str) and source.startswith(STANDING_PREFIX) for source in sources)


def _standing_only(value: dict[str, Any]) -> object:
    """The opt-in id of a standing form that holds nothing else, or the mixed-form refusal."""
    if set(value) != {"standing"}:
        raise WorkspaceError(STANDING_MIXED)
    return value["standing"]


def normalize_standing_forms(state: dict[str, Any], action: str, request: dict[str, Any]) -> dict[str, Any]:
    """`request` with each standing form replaced by the confirmation it gives, on a copy; refusals first.

    The raw request stays as it was, so the journal signature covers what the caller sent.
    """
    if _written_citation(request):
        raise WorkspaceError(STANDING_WRITTEN)
    changed = copy.deepcopy(request)
    confirmation = request.get("confirmation")
    if action in CONFIRMATION_ACTIONS and isinstance(confirmation, dict) and "standing" in confirmation:
        changed["confirmation"] = standing_confirmation(state, _standing_only(confirmation))
    if action == "confirm" and "standing" in request:
        if "source" in request or "response" in request:
            raise WorkspaceError(STANDING_MIXED)
        changed.update(standing_confirmation(state, changed.pop("standing")))
    authorization = request.get("authorization")
    if action == "authorize" and isinstance(authorization, dict) and isinstance(authorization.get("source"), dict):
        given = standing_confirmation(state, _standing_only(authorization["source"]))
        changed["authorization"]["source"] = given["source"]
    return changed

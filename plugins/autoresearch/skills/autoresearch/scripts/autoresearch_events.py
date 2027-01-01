"""The ledger's event envelope and type registry (section 4.2).

Each type names its required and optional `data` fields, the envelope ids a writer must set and
whether the writer must pass an idempotency key. Readers accept unknown optional fields (a newer
writer may add one); writers may not, so a misspelt field fails at append, not at replay.
"""

import re
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from autoresearch_errors import LedgerCorruptError
from autoresearch_files import iso

SCHEMA_VERSION = 1
ID_FIELDS = ("segment", "round", "job", "attempt", "submission", "evaluation")
ACTORS = frozenset({"operator", "worker", "poller", "supervisor", "recover", "retro"})
GENESIS = "0" * 64
ENVELOPE = frozenset(
    {"schema_version", "id", "campaign", "sequence", "prev", "timestamp", "type", "actor", "key", "data", *ID_FIELDS}
)
_HEX32 = re.compile(r"[0-9a-f]{32}")
_HEX64 = re.compile(r"[0-9a-f]{64}")
_TIMESTAMP = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z")


@dataclass(frozen=True)
class EventSpec:
    required: frozenset[str]
    optional: frozenset[str]
    ids: tuple[str, ...]
    keyed: bool


def _spec(required: str = "", optional: str = "", ids: str = "", keyed: bool = True) -> EventSpec:
    return EventSpec(frozenset(required.split()), frozenset(optional.split()), tuple(ids.split()), keyed)


_USAGE = _spec("target_kind target known charged reservation overshoot_tokens pool")

EVENT_TYPES: dict[str, EventSpec] = {
    # Campaign ledger.
    "campaign_initialized": _spec(
        "task_id objective repo base_commit workspace contract_path contract_sha256 cli_version"
        " overlay_revision overlay_arm retro",
        "retro_profile retro_batch retro_arm retro_set",
    ),
    "contract_frozen": _spec(
        "resolved_sha256 profile_name profile_blob profile_sha256 harness_blobs check_names workloads environment"
        " host prompt_version framework_version",
        ids="segment",
    ),
    "segment_opened": _spec("reason environment_sha256 baseline_commit", ids="segment"),
    "baseline_pinned": _spec("commit tree ref", ids="segment"),
    "baseline_established": _spec("evaluation score metrics", ids="segment evaluation"),
    "baseline_invalid": _spec("evaluation reason", ids="segment evaluation"),
    "worktree_created": _spec("path commit purpose", "branch"),
    "worktree_removed": _spec("path"),
    "worktree_preserved": _spec("path reason"),
    "branch_opened": _spec("branch parent_commit origin worktree", "round"),
    "branch_tip_moved": _spec("branch tip", "reason", keyed=False),
    "branch_best_updated": _spec("branch submission stage score", keyed=False),
    "branch_blocked": _spec("branch question tip", ids="attempt"),
    "branch_answered": _spec("branch answer"),
    "branch_paused": _spec("branch reason", keyed=False),
    "branch_resumed": _spec("branch", keyed=False),
    "branch_closed": _spec("branch reason"),
    "attempt_reserved": _spec(
        "branch dispatch_key host mode packet parent_commit worktree token_sha256 session_id reservation",
        "resume_session",
        ids="job attempt",
    ),
    "attempt_started": _spec("pid pgid argv_sha256 prompt_path", "leader_started", ids="attempt"),
    "attempt_ended": _spec(
        "outcome exit_code signal seconds stdout_path stderr_path", "session_id transcript error", ids="attempt"
    ),
    "attempt_fenced": _spec("reason", ids="attempt"),
    "usage_reconciled": _USAGE,
    "submission_received": _spec(
        "branch commit tree parent hypothesis dirty_worktree artifacts", ids="attempt submission"
    ),
    "submission_pinned": _spec("ref commit", ids="submission"),
    "submission_rejected": _spec("code violations", ids="attempt submission"),
    "submission_unreproducible": _spec("", "missing missing_commit mismatched", ids="submission"),
    "dev_score_recorded": _spec("commit workload passed metrics score seconds log_path", ids="attempt", keyed=False),
    "evaluation_requested": _spec(
        "role stage commit workload backend reservation",
        "incumbent_commit repeat_of workload_sha256",
        ids="segment evaluation",
    ),
    "evaluation_submitted": _spec("handle state", ids="evaluation"),
    "evaluation_status": _spec("state", ids="evaluation"),
    "evaluation_completed": _spec(
        "valid checks checks_passed metrics score result_sha256 measurements_sha256 fenced",
        "fence_reason paired final",
        ids="evaluation",
    ),
    "evaluation_invalid": _spec("reason score fenced", "fence_reason final", ids="evaluation"),
    "evaluation_unknown": _spec("reason", ids="evaluation"),
    "evaluation_cancel_requested": _spec(ids="evaluation"),
    "evaluation_cancelled": _spec("confirmed", ids="evaluation"),
    "decision_recorded": _spec("decision kind rule expected_leader new_leader evaluations reason stats"),
    "round_opened": _spec(
        "kind width parent_commit parent_submission allocation cutoff_at result_deadline_at branches",
        "phase expected_leader",
        ids="round",
    ),
    "round_cutoff": _spec("admitted missing_branches fenced_attempts", ids="round"),
    "round_closed": _spec("decision late_submissions unconfirmed", ids="round"),
    "optimizer_asked": _spec("trial params optimizer_sha256", ids="job"),
    "optimizer_told": _spec("trial score status", "reason", ids="job"),
    "pause_requested": _spec("scope reason", "branch", keyed=False),
    "campaign_paused": _spec("reason", keyed=False),
    "resume_requested": _spec("scope", "branch", keyed=False),
    "campaign_resumed": _spec(keyed=False),
    "cancel_requested": _spec("reason"),
    "campaign_cancelled": _spec("outstanding_evaluations"),
    "campaign_closed": _spec("reason leader final_evaluation"),
    # Retro ledger (campaign "retro:<profile>"); usage_reconciled is shared.
    "retro_pass_started": _spec("pass cursor incumbent_revision", keyed=False),
    "retro_skipped": _spec("reason", keyed=False),
    "retro_batch_opened": _spec("batch cursor_from cursor_to campaigns incumbent_revision"),
    "retro_candidate_proposed": _spec(
        "batch revision parent_revision hypothesis mechanism cites falsifier scope proposal_campaign submission"
    ),
    "retro_proposal_recorded": _spec("batch areas notes document submission proposal_campaign"),
    "retro_arm_launched": _spec("batch revision arm set task seed campaign"),
    "retro_decision": _spec("batch kind primary_outcome rows stats reason"),
    "overlay_activated": _spec("scope_key revision expected_previous mode canary"),
    "canary_observed": _spec("scope_key revision campaign arm outcome"),
    "overlay_expanded": _spec("scope_key revision expected_previous"),
    "overlay_rolled_back": _spec("scope_key revision restored expected_previous reason"),
    "retro_batch_completed": _spec("batch outcome"),
    "retro_cursor_advanced": _spec("to batch"),
}


def check_append(type: str, data: dict[str, Any], ids: dict[str, str | None], key: str | None) -> None:
    """A writer's own mistake (unknown type or field, missing field, id or key) is a ValueError."""
    spec = EVENT_TYPES.get(type)
    if spec is None:
        raise ValueError(f"unknown event type {type!r}")
    problems = [
        *(f"missing data field {name}" for name in sorted(spec.required - data.keys())),
        *(f"unknown data field {name}" for name in sorted(data.keys() - spec.required - spec.optional)),
        *(f"unknown id {name}" for name in sorted(ids.keys() - set(ID_FIELDS))),
        *(f"missing id {name}" for name in spec.ids if not ids.get(name)),
    ]
    if spec.keyed and not key:
        problems.append("missing idempotency key")
    if problems:
        raise ValueError(f"{type}: " + "; ".join(problems))


def make_event(
    *,
    campaign: str,
    sequence: int,
    prev: str,
    type: str,
    actor: str,
    data: dict[str, Any],
    ids: dict[str, str | None],
    key: str | None,
    now: datetime,
) -> dict[str, Any]:
    """The envelope for one new event; every id field is present, null when not applicable."""
    if actor not in ACTORS:
        raise ValueError(f"unknown actor {actor!r}")
    check_append(type, data, ids, key)
    return {
        "schema_version": SCHEMA_VERSION,
        "id": uuid.uuid4().hex,
        "campaign": campaign,
        "sequence": sequence,
        "prev": prev,
        "timestamp": iso(now),
        "type": type,
        "actor": actor,
        "key": key,
        **{name: ids.get(name) for name in ID_FIELDS},
        "data": data,
    }


def _corrupt(line: int, reason: str, code: str = "ledger_corrupt") -> LedgerCorruptError:
    return LedgerCorruptError(code, f"ledger line {line}: {reason}", {"line": line, "reason": reason})


def _is_text(value: Any, pattern: re.Pattern[str]) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _optional_texts(event: dict[str, Any], names: Iterable[str]) -> bool:
    return all(event[name] is None or isinstance(event[name], str) for name in names)


def _envelope_problem(event: dict[str, Any]) -> str | None:
    checks = (
        (_is_text(event["id"], _HEX32), "id"),
        (isinstance(event["campaign"], str) and event["campaign"] != "", "campaign"),
        (type(event["sequence"]) is int and event["sequence"] >= 1, "sequence"),
        (_is_text(event["prev"], _HEX64), "prev"),
        (_is_text(event["timestamp"], _TIMESTAMP), "timestamp"),
        (event["actor"] in ACTORS, "actor"),
        (_optional_texts(event, ("key", *ID_FIELDS)), "key or ids"),
        (isinstance(event["data"], dict), "data"),
    )
    return next((f"malformed {name}" for ok, name in checks if not ok), None)


def validate_event(event: dict[str, Any], *, line: int) -> None:
    """Raise `LedgerCorruptError` unless `event` is a well-formed version-1 envelope of a known type."""
    if not isinstance(event, dict) or event.keys() != ENVELOPE:
        raise _corrupt(line, "envelope fields differ")
    version = event["schema_version"]
    if type(version) is int and version > SCHEMA_VERSION:
        raise _corrupt(line, f"schema_version {version} is newer than {SCHEMA_VERSION}", "ledger_schema_newer")
    if version != SCHEMA_VERSION or type(version) is not int:
        raise _corrupt(line, f"schema_version {version!r}")
    problem = _envelope_problem(event)
    if problem:
        raise _corrupt(line, problem)
    spec = EVENT_TYPES.get(event["type"])
    if spec is None:
        raise _corrupt(line, f"unknown event type {event['type']!r}")
    missing = sorted(spec.required - event["data"].keys())
    if missing:
        raise _corrupt(line, f"{event['type']} lacks {', '.join(missing)}")

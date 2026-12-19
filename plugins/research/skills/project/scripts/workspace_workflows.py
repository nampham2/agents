"""Named lifecycle compositions. Agents supply judgment; scripts persist and validate facts."""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from memory_search import memory_health
from workspace_ci import ci_checks
from workspace_context import (
    WORKER_KEYS,
    checkpoint_freshness,
    fingerprint,
    infer_stop_reason,
    next_hint,
    render_checkpoint,
    resume_bundle,
    selected_read,
    worktree_closure_findings,
    worktree_observation,
    worktree_registered,
)
from workspace_delivery import (
    COMMIT_PATTERN,
    CONFIRM_HINTS,
    DELIVERY_OPERATIONS,
    KEY_HINTS,
    PATH_HINT,
    REMOVAL_ORDER,
    RETARGET_HINTS,
    abandoned_note,
    delivery_operation,
    removal_findings,
    required_for,
)
from workspace_documents import (
    LEGACY_PLANNING_HINT,
    _check_record_body,
    _replace_sections,
    _section_span,
    append_staged_section,
    follow_up_items,
    names_only_staged,
    near_follow_up_titles,
    reflection_lesson_sections,
)
from workspace_durability import (
    EFFECT_OUTCOMES,
    HELD_FREE_EVENTS,
    KEY_LIMIT,
    PACKET_HASH,
    SIDE_EFFECT_KINDS,
    WORKER_EVENT_FIELDS,
    WORKER_EVENT_REQUIRED,
    WORKER_EVENTS,
    attempts,
    aware_instant,
    open_intents,
    silent_minutes,
    task_attempts,
    valid_key,
    worker_lines,
)
from workspace_evidence import evidence_rows_by_id, selectable_evidence_row
from workspace_fields import (
    ACTION_NESTED,
    CONSEQUENTIAL_KINDS,
    DANGEROUS_CATEGORIES,
    DECIDE_AGENT_REQUIRED,
    DECIDE_FIELDS,
    DECIDE_REQUIRED,
    DECISION_CHOICES,
    DECISION_THRESHOLD,
    MAX_EVIDENCE_ROUNDS,
    NESTED_INPUTS,
    NESTED_REQUIRED,
)
from workspace_gates import GATE_PRE_RULES, gates_change, gates_discover, gates_run, missing_kinds
from workspace_goldfish import (
    GOLDFISH_PRE_RULES,
    OPERATION_FIELDS,
    OPERATION_REQUIRED,
    OPERATIONS,
    PASSING,
    _artifact_exists,
    amendment_details,
    confirm_gate_errors,
    delivery_gate_errors,
    goldfish_findings,
    goldfish_operation,
    residual_findings,
    round_documents,
    stale_round_warnings,
)
from workspace_invocations import note
from workspace_journal import (
    READ_INPUTS,
    document_path,
    journal_path,
    list_input,
    object_input,
    recover_operation,
    run_operation,
    schema_input,
    snapshot,
    string_input,
)
from workspace_lib import (
    DELIVERY_TARGETS,
    PLANNING_STATUS_PATTERN,
    PROJECT_TRANSITIONS,
    TASK_PACKET_FIELDS,
    DeliveryRules,
    WorkspaceConflict,
    WorkspaceError,
    automated_enabled,
    check_state_candidate,
    confirmation_marker,
    decision_mode_enabled,
    delivery_rules,
    document_conflict_message,
    document_sha256,
    fallback_errors,
    has_review_rules,
    has_target_rules,
    is_legacy_planning_layout,
    is_retro_gated,
    load_json,
    memory_staging_warnings,
    modes_enabled,
    needs_merge,
    now_iso,
    options_errors,
    planning_path,
    project_mode,
    project_options,
    proposal_digest,
    proposal_marker,
    reason_reference_warnings,
    retro_section_findings,
    risk_errors,
    staging_enabled,
    stale_confirmations,
    task_durable_enabled,
    task_packets_enabled,
    validate_project,
)
from workspace_occupancy import _query
from workspace_operations import _task, migration_plan, research_task_conflicts, rules_diff, target_conflicts
from workspace_optin import (
    DANGEROUS_ACTION_LIMIT,
    DANGEROUS_UNDO_LIMIT,
    STANDING_PREFIX,
    Builder,
    Built,
    PostRule,
    PreRule,
    marker_safe_errors,
    next_opt_in_id,
    normalize_standing_forms,
    opt_in_record,
    standing_confirmation,
    text_sha256,
)
from workspace_session import (
    DELETE,
    EXHAUSTED_DETAIL,
    _headings,
    _load_state,
    decision_state,
    mode_counter_values,
    prepare_update,
)

# Shortest reflection `finalize` accepts: enough for an outcome and a limitation, not a bare token.
REFLECTION_MIN_CHARS = 200
COMMON = {"id", "expected_revision", "tokens"}
# Every write action needs these two; per-action rules are checked when the operation runs.
WRITE_REQUIRED = {"id", "expected_revision"}
FIELDS = {
    "checkpoint": {"continuation"},
    "round": {"sections", "decisions", "planning", "architecture", "continuation"},
    "confirm": {
        "kind", "proposal_sha256", "requirements_sha256", "planning_sha256", "architecture_sha256", "review_id",
        "response", "source", "scope", "continuation", "delivery_target", "standing",
    },
    "retarget": {"delivery_target", "reason", "confirmation"},
    "settings": {"review_risk", "review_fallback", "options", "confirmation", "opt_in_text"},
    "gates": {"operation", "commands", "remove", "confirmation", "reason", "kinds"},
    "correct": {"task", "replacement", "reason", "continuation"},
    "reconcile": {"patch", "decision", "continuation"},
    "worker-event": set(WORKER_EVENT_FIELDS),
    "authorize": {"task", "authorization", "continuation"},
    "receipt": {"task", "receipt"},
    "effect": {"operation", "task", "key", "effect", "outcome", "note"},
    "wait": {"task", "on", "until", "reason"},
    "review": {"reviewer", "version", "scope", "findings", "status", "evidence", "required"},
    "goldfish": set().union(*OPERATION_FIELDS.values()),
    "finalize": {"reflection", "continuation"},
    "report": {"sections", "graph"},
    "maintenance": {"tasks", "reason", "continuation", "confirmation"},
    "cancel": {"tasks", "reason", "continuation", "confirmation", "dangerous_id"},
    "decide": set(DECIDE_FIELDS),
    "dangerous": {"category", "action", "evidence", "undo"},
    "assess": {"topic", "disposition", "reason", "application"},
    "worktree": {
        "operation", "kind", "role", "repository", "path", "branch", "name", "confirmation", "decision",
        "continuation", "host", "url", "number", "exempt", "files", "base", "base_moved", "alpha", "reason",
        "version", "merge_state", "method", "evidence", "merged_head", "merged_commit", "fix_commits",
        "replaces_exemption",
    },
}
# Derived, not listed twice: an action is a read action exactly when it has an input table.
READ_ACTIONS = set(READ_INPUTS)

# Some actions have a discriminator value whose keys the runtime demands on top of the universal
# ones, and `workflow <action> --schema` must print them per value: a caller that never learns
# `path`, `branch` or `review_id` until a refusal has already staged the operation learns it too
# late for a clean retry. Each entry is the complete sorted key set of that variant, so the whole
# request can be built from one entry. Listing a key the value does not always need (alpha's
# `files`, merge's `method` and `evidence`) can only over-report: the runtime ignores an extra
# allowed key outside its condition, while omitting one is the recorded friction. `architecture` is
# `kind=planning` under the name the runtime still accepts, and an alignment carries either
# `planning_sha256` or its old name `architecture_sha256`, never both, so the table names the
# current one.
CONFIRM_REQUIRED = frozenset({"kind", "response", "scope", "source"})
WORKTREE_REQUIRED = frozenset({"confirmation", "operation", "path"})
RETARGET_REQUIRED = frozenset({"confirmation", "delivery_target", "reason"})
SETTINGS_REQUIRED = frozenset({"confirmation"})
GATES_REQUIRED = frozenset({"confirmation", "operation"})
GATES_REQUIRED_BY = {
    "operation=approve": frozenset(),
    "operation=waive": frozenset({"kinds", "reason"}),
}
# A variant named by a bare key applies when the request carries that key, and replaces `required`
# instead of adding to it. The opt-in is routed before validation (`apply_opt_in`) and takes its own
# keys: no confirmation, and no `id`, which that path never reads.
REQUIRED_INSTEAD = {
    "settings": {"opt_in_text": (frozenset({"confirmation", "id"}), frozenset({"opt_in_text", "options"}))},
}
REPLACING_NOTE = "; a required_by variant named by a bare key replaces required when the request has that key"
CONFIRM_REQUIRED_BY = {
    # A planning confirmation takes its id from the planning round (the pre-rule); the other kinds still
    # name one, because nothing else records the identifier their markers carry.
    "kind=requirements": frozenset({"proposal_sha256", "review_id"}),
    "kind=planning": frozenset({"proposal_sha256"}),
    "kind=architecture": frozenset({"proposal_sha256", "review_id"}),
    "kind=alignment": frozenset({"planning_sha256", "requirements_sha256", "review_id"}),
}
WORKTREE_REQUIRED_BY = {
    "operation=record": frozenset({"branch"}),
    "operation=close": frozenset({"decision"}),
    "operation=pull_request": frozenset({"host", "number", "url"}),
    "operation=pull_request,exempt=no_remote": frozenset({"exempt"}),
    "operation=pull_request,exempt=local_only": frozenset({"exempt"}),
    "operation=pull_request,replaces_exemption=true": frozenset({"host", "number", "replaces_exemption", "url"}),
    "operation=alpha": frozenset({"alpha", "base", "files", "reason"}),
    "operation=alpha,exempt=true": frozenset({"exempt", "reason"}),
    "operation=release": frozenset({"version"}),
    "operation=release,replaces_exemption=true": frozenset({"files", "replaces_exemption", "version"}),
    "operation=merge": frozenset({"evidence", "merge_state", "merged_head", "method"}),
}
GOLDFISH_REQUIRED = frozenset({"operation"})
GOLDFISH_REQUIRED_BY = {f"operation={name}": frozenset(keys) for name, keys in OPERATION_REQUIRED.items()}
# Every worker-event field is required for every event (the constants live in `workspace_durability`). The
# `event=<name>` entries add no key; they are how `--schema` names the closed event vocabulary without a new
# top-level schema key.
# The events each latest state accepts (section 5 of the design); `stopped` is the only one a superseded
# attempt accepts, and `failed` stays held until it is stopped.
WORKER_EVENT_FROM = {
    "launched": ("intent",),
    "observed": ("intent", "launched", "observed"),
    "completed": ("intent", "launched", "observed"),
    "failed": ("intent", "launched", "observed"),
    "stopped": ("intent", "launched", "observed", "failed"),
}
WORKER_EVENT_REQUIRED_BY = {f"event={name}": frozenset() for name in WORKER_EVENTS}
# P1: an effect intent before an external or destructive effect, and its resolve once checked.
EFFECT_REQUIRED = frozenset({"operation", "task", "key"})
EFFECT_REQUIRED_BY = {"operation=intent": frozenset({"effect"}), "operation=resolve": frozenset({"outcome"})}
# Automated mode: `by` tells the agent's record from the user's answer. A free kind names its options; a listed
# kind takes its pair from DECISION_CHOICES, and a consequential one needs an assessor.
DECIDE_REQUIRED_BY = {
    "by=agent": DECIDE_AGENT_REQUIRED | {"options"},
    **{
        f"by=agent,kind={kind}": DECIDE_AGENT_REQUIRED | ({"assessor"} if kind in CONSEQUENTIAL_KINDS else set())
        for kind in DECISION_CHOICES
    },
    "by=user": frozenset({"confirmation", "options"}),
    **{f"by=user,kind={kind}": frozenset({"confirmation"}) for kind in DECISION_CHOICES},
}
# The ledger of dangerous actions (policy 7 or later): every key of a `workflow dangerous` request is needed.
DANGEROUS_REQUIRED = frozenset({"category", "action", "evidence", "undo"})
# P5: what a BLOCKED task waits for; no operation, no variants and no clear (leaving BLOCKED ends it).
WAIT_REQUIRED = frozenset({"task", "on"})
ALWAYS_REQUIRED = {
    "confirm": CONFIRM_REQUIRED, "worktree": WORKTREE_REQUIRED, "goldfish": GOLDFISH_REQUIRED,
    "retarget": RETARGET_REQUIRED, "settings": SETTINGS_REQUIRED, "gates": GATES_REQUIRED,
    "worker-event": WORKER_EVENT_REQUIRED, "effect": EFFECT_REQUIRED, "wait": WAIT_REQUIRED,
    "decide": DECIDE_REQUIRED, "dangerous": DANGEROUS_REQUIRED,
}
REQUIRED_BY = {
    "confirm": CONFIRM_REQUIRED_BY, "worktree": WORKTREE_REQUIRED_BY, "goldfish": GOLDFISH_REQUIRED_BY,
    "worker-event": WORKER_EVENT_REQUIRED_BY, "effect": EFFECT_REQUIRED_BY, "decide": DECIDE_REQUIRED_BY,
    "gates": GATES_REQUIRED_BY,
}
# Workflow writes that name a task put it on their invocation line; a receipt there is crash-loop progress.
TASK_NOTED_ACTIONS = ("effect", "wait", "receipt", "authorize", "worker-event")


def input_schema(action: str) -> dict[str, Any]:
    """Allowed and required top-level keys of a workflow action, from the tables validation uses."""
    if action in FIELDS:
        allowed = COMMON | FIELDS[action]
        required = WRITE_REQUIRED | ALWAYS_REQUIRED.get(action, frozenset())
        variants = {name: sorted(required | keys) for name, keys in REQUIRED_BY.get(action, {}).items()}
        replacing = REQUIRED_INSTEAD.get(action, {})
        for name, (dropped, added) in replacing.items():
            variants[name] = sorted((required - dropped) | added)
        note = (
            "write action: further per-action rules are checked when it runs "
            "(see references/automation.md)"
        ) + (REPLACING_NOTE if replacing else "")
    else:
        allowed, required = READ_INPUTS[action]
        variants = {}
        note = "read action: the keys below are the whole request"
    nested = {
        key: {"allowed": sorted(NESTED_INPUTS[shape][0]), "required": sorted(NESTED_INPUTS[shape][1])}
        for key, shape in ACTION_NESTED.get(action, ())
    }
    return {
        "action": action,
        "allowed": sorted(allowed),
        "required": sorted(required),
        "required_by": variants,
        "nested": nested,
        "note": note,
    }


COMMENT_SPAN = re.compile(r"<!--.*?-->", re.DOTALL)


def _check_entry_body(body: str) -> None:
    """The shared record-body guard on the Markdown `body` carries.

    An HTML comment is raw HTML, not Markdown: a backtick inside `<!-- ... -->` opens no code span, so the
    comment spans are removed before the guard. Every other line is guarded as written; user words are
    never rewritten.
    """
    _check_record_body(COMMENT_SPAN.sub("", body))


def _entry(text: str, entry_id: str, body: str, *, decision: bool = False) -> str:
    journal_path(Path("."), entry_id)
    body = string_input(body).strip()
    _check_entry_body(body)
    marker = f"<!-- research-entry: {entry_id} -->"
    if marker in text:
        raise WorkspaceError("entry ID already exists; use the original operation ID for retries")
    entry = (
        f"{marker}\n<!-- research-body-sha256: {document_sha256(body)} -->\n"
        f'<a id="{entry_id}"></a>\n### {now_iso()} — {entry_id}\n\n{body}\n'
    )
    end = _section_span(text, "Decision history")[3] if decision else len(text)
    return text[:end].rstrip() + "\n\n" + entry + text[end:]


def preview(project: Path, patch: dict[str, Any], expected_revision: int) -> dict[str, Any]:
    """Show only changed fields and canonical validation; never write candidate files."""
    current = _load_state(project)
    candidate = prepare_update(current, patch)
    report = check_state_candidate(project, candidate, expected_revision=expected_revision)
    before = {task["id"]: task for task in current["tasks"]}
    return {
        "revision": current["revision"],
        "valid": report.valid,
        "errors": report.errors,
        "warnings": report.warnings
        + reason_reference_warnings(current["tasks"], candidate["tasks"], project.resolve().parent),
        "project": {
            key: {"before": current[key], "after": value}
            for key, value in candidate.items()
            if key != "tasks" and current[key] != value
        },
        "tasks": [
            {
                "id": task["id"],
                "changes": {
                    key: {"before": before.get(task["id"], {}).get(key), "after": value}
                    for key, value in task.items()
                    if before.get(task["id"], {}).get(key) != value
                },
            }
            for task in candidate["tasks"]
            if before.get(task["id"]) != task
        ],
    }


def impact(project: Path, request: dict[str, Any]) -> dict[str, Any]:
    """Compute graph candidates and declared path overlaps, not semantic invalidation."""
    schema_input(request, "impact")
    state = _load_state(project)
    ids = {string_input(value, "tasks") for value in list_input(request["tasks"], field="tasks")}
    for task_id in ids:
        _task(state, task_id)
    while True:
        expanded = ids | {task["id"] for task in state["tasks"] if ids.intersection(task["depends_on"])}
        if expanded == ids:
            break
        ids = expanded
    paths = list_input(request.get("paths", []))
    for ref in paths:
        object_input(ref, {"root", "path"}, {"root", "path"})
        string_input(ref["root"], "root")
        string_input(ref["path"], "path")
    overlaps = []
    for task in state["tasks"]:
        reads = [{"root": "target", "path": path} for path in task.get("reads", [])]
        for declared in [*reads, *task["outputs"]]:
            for ref in paths:
                left, right = Path(declared["path"]), Path(ref["path"])
                if declared["root"] == ref["root"] and (left.is_relative_to(right) or right.is_relative_to(left)):
                    overlaps.append({"task": task["id"], "reference": declared})
    return {
        "revision": state["revision"],
        "candidates": [
            {key: task[key] for key in ("id", "status", "depends_on", "outputs", "evidence")}
            for task in state["tasks"]
            if task["id"] in ids
        ],
        "overlaps": overlaps,
        "review": state["review"],
        "coverage": "declared dependencies and paths only; no automatic invalidation",
    }


def readiness_worktrees(state: dict[str, Any], *, rules: DeliveryRules) -> list[dict[str, Any]]:
    """Active or kept repository worktrees with whether they exist and which delivery records removal lacks.

    Only well-formed entries are read: readiness reports on a project whose state may be malformed.
    `exists` is None when Git could not be consulted.
    """
    items = state.get("worktrees")
    listed: list[dict[str, Any]] = []
    for item in items if isinstance(items, list) else []:
        if not (isinstance(item, dict) and isinstance(item.get("path"), str)):
            continue
        if item.get("status") not in ("active", "kept") or item.get("kind") in (None, "none"):
            continue
        seen = worktree_observation(Path(item["path"]))
        listed.append({
            "path": item["path"],
            "exists": seen["exists"] if seen["available"] else None,
            "missing": removal_findings(item, rules=rules),
        })
    return listed


MERGED_HEAD_FORMAT = "40 or 64 lowercase hex"


def _branch_head(entry: dict[str, Any]) -> str | None:
    """The full hex head of the recorded branch, or None when Git cannot read it."""
    head = _query(Path(entry["repository"]), "rev-parse", f"refs/heads/{entry['branch']}")
    return head if head is not None and COMMIT_PATTERN.match(head) else None


def _diff_round_errors(
    project: Path, state: dict[str, Any], entry: dict[str, Any], rules: DeliveryRules, head: str | None
) -> list[str]:
    """What the diff gate would say at the merge. A branch with no readable head gets its own text, not the gate's
    `needs merged_head`, which would hide the cause."""
    if head is None:
        if "merge" not in rules.diff_events:
            return []
        return [f"branch {entry['branch']} has no readable head in {entry['repository']}"]
    return delivery_gate_errors(project, state, entry, "merge", {"merged_head": head})


def _merge_requirement(
    project: Path, state: dict[str, Any], entry: dict[str, Any], rules: DeliveryRules
) -> dict[str, Any]:
    """The release record, the full-hash gate and the Goldfish diff gate that the merge of `entry` will check."""
    line = entry.get("version_line")
    head: str | None = None
    errors: list[str] = []
    try:
        head = _branch_head(entry)
        errors = _diff_round_errors(project, state, entry, rules, head)
    except (WorkspaceError, OSError) as error:  # readiness reports on damaged state; it never raises
        errors = [f"the diff round could not be checked: {error}"]
    return {
        "worktree": entry["path"],
        "release": {
            "required": rules.release_demanded and "version_exemption" not in entry,
            "recorded": isinstance(line, dict) and line.get("release") is not None,
        },
        "merged_head": {"format": MERGED_HEAD_FORMAT, "branch_head": head},
        "diff_round": {"owed": "merge" in rules.diff_events, "errors": errors},
    }


def merge_requirements(project: Path, state: dict[str, Any]) -> list[dict[str, Any]]:
    """One entry per active repository worktree with a merge basis, listing what its merge will check."""
    items = state.get("worktrees")
    rules = delivery_rules(state)
    return [
        _merge_requirement(project, state, item, rules)
        for item in (items if isinstance(items, list) else [])
        if isinstance(item, dict) and item.get("status") == "active" and item.get("kind") not in (None, "none")
        and all(isinstance(item.get(key), str) for key in ("path", "repository", "branch")) and needs_merge(item)
    ]


def readiness_checks(state: dict[str, Any], required: Any) -> dict[str, Any]:
    """Required check names against the CI jobs of the active target worktree's recorded path."""
    if required is not None and not (isinstance(required, list) and all(isinstance(n, str) and n for n in required)):
        raise WorkspaceError("required_checks must be an array of non-empty strings")
    items = state.get("worktrees")
    entry = next(
        (
            item
            for item in (items if isinstance(items, list) else [])
            if isinstance(item, dict) and item.get("role") == "target" and item.get("status") == "active"
            and item.get("kind") not in (None, "none") and isinstance(item.get("path"), str)
        ),
        None,
    )
    if entry is None:
        return ci_checks(None, required, reason="no active target worktree entry; no CI file was read")
    root = Path(entry["path"])
    if not root.is_dir():
        return ci_checks(None, required, reason=f"worktree {root} no longer exists; no CI file was read")
    return ci_checks(root, required)


def readiness(project: Path, request: dict[str, Any] | None = None) -> dict[str, Any]:
    """Group existing closure findings without introducing a second gate."""
    report = validate_project(project, close=True, check_index=True)
    groups: dict[str, list[dict[str, str]]] = {}
    for level, findings in (("error", report.errors), ("warning", report.warnings)):
        for finding in findings:
            group = next(
                (
                    key
                    for key in (
                        "worktree", "receipt", "review", "retro", "reflection", "memory", "index", "output", "task",
                    )
                    if key in finding.lower()
                ),
                "project",
            )
            groups.setdefault(group, []).append({"level": level, "finding": finding})
    try:
        state = load_json(project / "project.json")
    except WorkspaceError:
        state = {}
    return {
        "valid": report.valid,
        "groups": groups,
        "worktrees": readiness_worktrees(state, rules=delivery_rules(state)),
        "merge_requirements": merge_requirements(project, state),
        "checks": readiness_checks(state, (request or {}).get("required_checks")),
    }


def worker_events(project: Path, warnings: "list[str] | None" = None) -> list[dict[str, Any]]:
    """Project the unresolved workers; opaque host liveness remains unknown.

    A line without `attempt_id` keeps the earlier rule: the last event per task and handle, dropped once it is
    `completed`, `stopped` or `failed`. An attempt is held unless its latest event is `completed` or `stopped`:
    one item per attempt, with `reason` (`failed` or `no terminal event`) and `superseded`. Held attempts come
    first, so the caller's cap never hides one. A task whose notes hold a damaged line at policy 4 is listed too,
    with `reason` `damaged notes` and the first `detail`.
    """
    state = _load_state(project)
    latest: dict[tuple[str, str], dict[str, Any]] = {}
    held: list[dict[str, Any]] = []
    for task in state["tasks"]:
        lines, found, damage = task_attempts(project, state, task["id"])
        if damage:
            if warnings is not None:
                warnings.extend(damage)
            # A damaged line may hide a live attempt, so the task is listed as unresolved, first, uncapped.
            held.append({"task": task["id"], "reason": "damaged notes", "detail": damage[0], "superseded": False})
        for event in lines:
            if "attempt_id" not in event:
                latest[(event["task"], event["handle"])] = event
        for event in found.values():
            if event["event"] in HELD_FREE_EVENTS:
                continue
            counter = task.get("assignment_counter")
            superseded = type(counter) is int and event["counter"] < counter
            reason = "failed" if event["event"] == "failed" else "no terminal event"
            held.append({**event, "reason": reason, "superseded": superseded})
    others = [item for item in latest.values() if item["event"] not in ("completed", "stopped", "failed")]
    return [*held, *others]


def _attempt_keys(
    task: dict[str, Any], request: dict[str, Any], notes: str, packets: bool = False,
) -> dict[str, Any]:
    """The `attempt_id` and `counter` of a policy-4 worker event, after every refusal; nothing is written here.

    `intent` opens an attempt: the tool issues the id from the task's `assignment_counter`. Every other event
    names an attempt that exists, is not terminal, and is in a state that accepts it; a superseded attempt
    (counter below the task's) accepts only `stopped`.
    """
    event = request["event"]
    damage: list[str] = []
    lines = worker_lines(notes, True, damage, task["id"], packets)
    if damage:
        # The builder decides from these lines, so a skipped one could hide a live attempt: refuse, never guess.
        raise WorkspaceError(
            f"{damage[0]}; no command edits worker lines, so repair or remove that line in the notes by hand and "
            "retry (this refuses every worker event for the task, `stopped` included, because a skipped line could "
            "hide the attempt it names)"
        )
    found = attempts(lines)
    if event == "intent":
        if "attempt_id" in request:
            raise WorkspaceError("attempt_id is issued by the tool at intent; do not supply one")
        if task["status"] != "RUNNING":
            raise WorkspaceError(f"task is not RUNNING: {task['id']} is {task['status']}")
        if any(line["event"] not in HELD_FREE_EVENTS for line in found.values()):
            raise WorkspaceError(
                f"held attempt blocks a new intent on {task['id']}: record stopped for it first"
            )
        counter = task["assignment_counter"]
        number = 1 + sum(1 for line in lines if line["event"] == "intent" and "attempt_id" in line)
        while f"{task['id']}-{counter}-{number}" in found:
            number += 1  # an id already in the notes is never issued again
        return {"attempt_id": f"{task['id']}-{counter}-{number}", "counter": counter}
    attempt_id = request.get("attempt_id")
    if attempt_id is None:
        raise WorkspaceError("attempt_id is required at policy 4 for every event except intent")
    latest = found.get(string_input(attempt_id, "attempt_id"))
    if latest is None:
        raise WorkspaceError(f"unknown attempt: {attempt_id}")
    if latest["event"] in HELD_FREE_EVENTS:
        raise WorkspaceError(f"attempt already terminal: {attempt_id} is {latest['event']}")
    if latest["counter"] < task["assignment_counter"] and event != "stopped":
        raise WorkspaceError(f"superseded attempt: {attempt_id} predates an assignment change; record stopped")
    if latest["event"] not in WORKER_EVENT_FROM[event]:
        raise WorkspaceError(f"event not valid from {latest['event']}: {event} on {attempt_id}")
    return {"attempt_id": attempt_id, "counter": latest["counter"]}


def _packet_hash(request: dict[str, Any], packets: bool) -> None:
    """Refuse `packet_sha256` below policy 5, off an `intent` event, or when it is not 64 lowercase hex."""
    if not packets:
        raise WorkspaceError("packet_sha256 needs policy_version 5; this project is at an earlier policy")
    value = request["packet_sha256"]
    if request["event"] != "intent":
        raise WorkspaceError("packet_sha256 belongs to an intent event")
    if type(value) is not str or PACKET_HASH.fullmatch(value) is None:
        raise WorkspaceError("packet_sha256 must be 64 lowercase hex characters")


def _confirmation(value: object) -> dict[str, str]:
    # `confirmation` is printed by `--schema` as required, so its refusal has to name it; without
    # `where` a caller saw "expected a JSON object, got NoneType" with no field to fill.
    confirmation = object_input(value, *NESTED_INPUTS["confirmation"], where="confirmation")
    return {key: string_input(confirmation[key], f"confirmation.{key}") for key in ("source", "response")}


REMOVE_REFUSED = (
    "worktree close: recording remove is refused while options.automated is on. Removing a worktree is the user's "
    "own step: the tool does not run `git worktree remove`, it only refuses this record. If the worktree is still "
    "there, record keep with the user's standing words. If it is already gone, keep is refused too ('the worktree "
    "is missing'): stop for the user, turn automated off with 'workflow settings' and the user's words, then record "
    "remove with their confirmation"
)


REMOVE_REFUSED_LIGHTWEIGHT = (
    "worktree close: recording remove is refused in lightweight mode. Removing a worktree is the user's own step: "
    "the tool does not run `git worktree remove`, it only refuses this record. Record keep with "
    '{"standing": "<opt-in id>"}, or stop for the user: turn lightweight off with \'workflow settings\' and the '
    "user's words, then record remove with their confirmation"
)


def _remove_refusal(state: dict[str, Any]) -> str:
    """The refusal text of a `remove` record: the lightweight one at policy 7 or later, else the policy-6 text."""
    return REMOVE_REFUSED_LIGHTWEIGHT if project_mode(state) == "lightweight" else REMOVE_REFUSED


def _below(base: str, directory: str) -> "Path | None":
    """`directory` relative to `base` when it is `base` or lies below it (by path parts, not by prefix)."""
    try:
        return Path(directory).relative_to(base)
    except ValueError:
        return None


def _target_root(path: str, repository: str, kind: str, working_directory: str) -> str:
    """The target root a recorded target worktree gets: the worktree path, or a directory below it.

    The project may sit at the worktree itself or at a directory below it (an `existing` worktree), or at the
    repository or a directory below it (a `created` one). The subdirectory carries over, so output paths keep
    their meaning; the directory must exist in the worktree, which a created one may lack (untracked, ignored).
    """
    for base in (path,) if kind == "existing" else (path, repository):
        relative = _below(base, working_directory)
        if relative is None:
            continue
        target = Path(path) / relative
        if not target.is_dir():
            raise WorkspaceError(f"working directory does not exist in the worktree: {target}")
        return str(target)
    raise WorkspaceError(
        f"a target worktree must be recorded from its repository {repository} or from itself; "
        f"working_directory is {working_directory}"
    )


def _removed_root(entry: dict[str, Any], working_directory: str) -> str:
    """The target root after the target worktree is removed: the same subdirectory of the repository if it is there."""
    relative = _below(entry["path"], working_directory)
    if relative is not None and (Path(entry["repository"]) / relative).is_dir():
        return str(Path(entry["repository"]) / relative)
    return str(entry["repository"])


def _worktree_path_input(request: dict[str, Any]) -> str:
    raw_path = request.get("path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise WorkspaceError(PATH_HINT)
    path = string_input(raw_path, "path")
    if not Path(path).is_absolute():
        raise WorkspaceError("worktree path must be absolute")
    return str(Path(path).resolve())


def _none_worktree_entry(role: str, path: str, working_directory: str, seen: dict[str, Any]) -> dict[str, Any]:
    if role != "target" or path != working_directory or seen["is_repository"]:
        raise WorkspaceError(
            "kind none records that the target itself is not a repository; "
            f"observed is_repository={seen['is_repository']} for {path}, target {working_directory}"
        )
    return {"repository": None, "branch": None, "base_commit": None}


def _checked_repository(request: dict[str, Any], path: str, branch: str, seen: dict[str, Any]) -> str:
    """The repository Git reports for `path`, after the refusals for what Git contradicts."""
    if not seen["exists"] or not seen["is_repository"] or seen["toplevel"] != path:
        raise WorkspaceError(f"path is not the root of a Git working tree: {path}")
    if not seen["is_worktree"]:
        raise WorkspaceError(f"path is a main checkout, not a linked worktree: {path}")
    if seen["branch"] != branch:
        raise WorkspaceError(f"branch mismatch: requested {branch!r}, observed {seen['branch']!r}")
    requested = (
        str(Path(string_input(request["repository"], "repository")).resolve()) if "repository" in request else None
    )
    if requested is not None and requested != seen["repository"]:
        raise WorkspaceError(
            f"repository mismatch: requested {requested}, observed {seen['repository']}; "
            f"send repository {seen['repository']}"
        )
    if not seen["head"]:
        raise WorkspaceError("the worktree has no commit to record as its base")
    return str(seen["repository"])


def _record_worktree(
    state: dict[str, Any],
    worktrees: list[dict[str, Any]],
    request: dict[str, Any],
    path: str,
    confirmation: dict[str, str],
) -> tuple[dict[str, Any], dict[str, Any]]:
    working_directory = state["working_directory"]
    kind = request.get("kind", "created")
    role = request.get("role", "target")
    if kind not in ("created", "existing", "none") or role not in ("target", "additional"):
        raise WorkspaceError("worktree kind must be created, existing or none; role target or additional")
    if any(item["path"] == path for item in worktrees):
        raise WorkspaceError(
            f"worktree already recorded: {path}; a path stays recorded as history even after the worktree is "
            "removed, so a new worktree needs a new path"
        )
    seen = worktree_observation(Path(path))
    if not seen["available"]:
        raise WorkspaceError("Git could not be consulted for the worktree path; retry when it is available")
    target_root = path
    if kind == "none":
        entry = _none_worktree_entry(role, path, working_directory, seen)
    else:
        branch = string_input(request.get("branch"), "branch")
        repository = _checked_repository(request, path, branch, seen)
        if role == "target":
            target_root = _target_root(path, repository, kind, working_directory)
        if role == "additional" and path == working_directory:
            raise WorkspaceError("an additional worktree cannot be the target root")
        entry = {"repository": repository, "branch": branch, "base_commit": seen["head"]}
    if "name" in request:
        # A name makes this entry a reference root; the path guard above already refused a second record.
        entry["name"] = string_input(request["name"], "name")
    entry.update(
        path=path, kind=kind, role=role, status="active", recorded_at=now_iso(),
        confirmation=confirmation, closure=None,
    )
    worktrees.append(entry)
    patch: dict[str, Any] = {"worktrees": worktrees}
    if role == "target" and kind != "none":
        patch["working_directory"] = target_root
    return patch, {"worktree": entry, "observed": seen}


def _removal_notes(entry: dict[str, Any], seen: dict[str, Any]) -> list[str]:
    """The notes of a recorded removal, after the refusal for a directory that still stands.

    A directory that is gone is accepted whether Git still lists it or not; only a directory that
    exists, or a registration Git cannot answer for, refuses. A stale registration adds a prune note.
    """
    registered = worktree_registered(Path(entry["repository"]), Path(entry["path"]))
    if seen["exists"] or registered is None:
        raise WorkspaceError(
            "the worktree is still present or registered; the user-authorized "
            f"`git worktree remove` must run before recording removal. {REMOVAL_ORDER}"
        )
    if not registered:
        return []
    return [
        "the directory is gone but Git still lists the worktree; run `git worktree prune` in "
        f"{entry['repository']} to drop the stale registration"
    ]


def _closure_dirty(entry: dict[str, Any], decision: str, seen: dict[str, Any]) -> list[str]:
    """The dirty snapshot a keep closure stores, after the refusals for what Git contradicts."""
    if not seen["exists"] or not seen["is_repository"]:
        raise WorkspaceError(
            f"the worktree is missing; restore it or record its removal: {entry['path']} {REMOVAL_ORDER}"
        )
    dirty = list(seen["dirty"])
    if decision == "keep" and dirty:
        raise WorkspaceError(
            "the worktree has uncommitted changes; commit them (only when the user asks) or record "
            "accept_dirty with the user's explicit acceptance:\n" + "\n".join(dirty[:50])
        )
    return dirty


def _closing_entry(
    state: dict[str, Any], worktrees: list[dict[str, Any]], path: str, decision: str, gate: Any
) -> dict[str, Any]:
    """The recorded worktree a closure may decide, after the closure gate and the removal findings."""
    entry = next((item for item in worktrees if item["path"] == path), None)
    # A kept worktree stays decidable: the user may change their mind, work may resume after
    # maintenance reopens the project, and removal can happen outside the tool. Replacing a closure
    # would erase the earlier consent, so the caller saves the superseded decision to the decision
    # history (`superseded` below) and only then is the new one recorded. A removed worktree is final.
    if entry is None or entry["status"] not in ("active", "kept") or entry["kind"] == "none":
        raise WorkspaceError(f"no active or kept repository worktree is recorded at {path}")
    if entry["status"] == "active" or decision == "remove":
        gate("closure", entry)
    if decision == "remove":
        missing = removal_findings(entry, rules=delivery_rules(state))
        if missing:
            raise WorkspaceError(
                "the worktree cannot be removed before its delivery records are complete:\n- "
                + "\n- ".join(missing)
                + f"\n{REMOVAL_ORDER}"
            )
    return entry


def _close_worktree(
    state: dict[str, Any],
    worktrees: list[dict[str, Any]],
    request: dict[str, Any],
    path: str,
    confirmation: dict[str, str],
    gate: Any,
) -> tuple[dict[str, Any], dict[str, Any]]:
    decision = request.get("decision")
    if decision not in ("keep", "accept_dirty", "remove"):
        raise WorkspaceError("worktree decision must be keep, accept_dirty or remove")
    if decision == "remove" and decision_mode_enabled(state):
        raise WorkspaceError(_remove_refusal(state))
    entry = _closing_entry(state, worktrees, path, decision, gate)
    superseded = copy.deepcopy(entry["closure"]) if entry["status"] == "kept" else None
    seen = worktree_observation(Path(path))
    if not seen["available"]:
        raise WorkspaceError("Git could not be consulted for the worktree; retry when it is available")
    removing = decision == "remove"
    pruning = _removal_notes(entry, seen) if removing else []
    dirty = [] if removing else _closure_dirty(entry, decision, seen)
    entry.update(
        status="removed" if decision == "remove" else "kept",
        closure={"decision": decision, "dirty": dirty, "observed_at": now_iso(), **confirmation},
    )
    patch: dict[str, Any] = {"worktrees": worktrees}
    if entry["role"] == "target" and decision == "remove":
        patch["working_directory"] = _removed_root(entry, state["working_directory"])
    outcome: dict[str, Any] = {"worktree": entry, "observed": seen}
    if superseded is not None:
        outcome["superseded"] = superseded
    notes = [item for item in (abandoned_note(entry) if removing else None, *pruning) if item]
    if notes:
        outcome["notes"] = notes
    return patch, outcome


def _worktree(
    state: dict[str, Any], request: dict[str, Any], workspace_root: Path
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Record or close a repository worktree from what Git reports, never from what was claimed.

    `record` stores a worktree the agent created after the user confirmed it (or the linked
    worktree the target already was, or the fact that the target is no repository) and repoints
    the target root at it. `close` stores the user's keep/remove/accept-dirty decision beside the
    dirty snapshot observed at that moment. Neither runs a Git write: creation and removal are the
    agent's, under the user's authorization, and this only refuses to record what Git contradicts.
    """
    worktrees = copy.deepcopy(state.get("worktrees", []))
    path = _worktree_path_input(request)
    operation = request.get("operation")
    confirmation = _confirmation(request.get("confirmation"))
    if operation == "record":
        return _record_worktree(state, worktrees, request, path, confirmation)

    def gate(event: str, item: dict[str, Any]) -> None:
        errors = delivery_gate_errors(workspace_root / state["project"], state, item, event, request)
        if errors:
            raise WorkspaceError(" | ".join(errors))

    if operation in DELIVERY_OPERATIONS:
        entry, notes = delivery_operation(
            worktrees, path, operation, request, confirmation, workspace_root=workspace_root, project=state["project"],
            gate=gate, rules=delivery_rules(state),
        )
        return {"worktrees": worktrees}, {"worktree": entry, **({"notes": notes} if notes else {})}
    if operation != "close":
        raise WorkspaceError("worktree operation must be record, close, pull_request, alpha, release or merge")
    return _close_worktree(state, worktrees, request, path, confirmation, gate)


def _effect(project: Path, state: dict[str, Any], request: dict[str, Any]) -> tuple[str, str]:
    """The notes document and `research-effect` entry body of an intent or resolve, after its refusals."""
    task = _task(state, string_input(request.get("task"), "task"))
    operation = request.get("operation")
    if operation not in ("intent", "resolve"):
        raise WorkspaceError("effect operation must be intent or resolve")
    key = request.get("key")
    if not valid_key(key):
        raise WorkspaceError(f"effect key must be 1-{KEY_LIMIT} characters on one line")
    opened = open_intents(project, task)
    recorded = datetime.now().astimezone().isoformat(timespec="microseconds")
    if operation == "intent":
        kind = task["effect"]["kind"]
        if kind not in SIDE_EFFECT_KINDS:
            raise WorkspaceError(
                f"effect intents are for external or destructive tasks; {task['id']} has effect kind {kind}"
            )
        entry = {"op": "intent", "key": key, "effect": string_input(request.get("effect"), "effect")}
        receipts = task.get("receipts")
        if isinstance(receipts, list) and any(isinstance(item, dict) and item.get("value") == key for item in receipts):
            # A receipt with the key's value closes the intent at once, so recording one would show nothing.
            raise WorkspaceError(
                f"{task['id']} already has a receipt with value {key!r}, so that effect is recorded as done; "
                "use another key for a new effect"
            )
        if key in opened:
            raise WorkspaceError(
                f"an open intent with key {key!r} already exists on {task['id']}; check whether the effect happened, "
                "then resolve it or record its receipt"
            )
    else:
        if request.get("outcome") not in EFFECT_OUTCOMES:
            raise WorkspaceError(f"effect outcome must be one of: {', '.join(EFFECT_OUTCOMES)}")
        if key not in opened:
            raise WorkspaceError(f"no open intent with key {key!r} on {task['id']}")
        entry = {"op": "resolve", "key": key, "outcome": request["outcome"]}
        if "note" in request:
            entry["note"] = string_input(request["note"], "note")
    entry["recorded"] = recorded
    # `>` only occurs inside JSON strings, so escaping it keeps any `-->` in the text from closing the comment.
    return "tasks/" + task["id"], "<!-- research-effect " + json.dumps(entry).replace(">", "\\u003e") + " -->"


def _wait(state: dict[str, Any], request: dict[str, Any]) -> tuple[str, str]:
    """The notes document and `research-wait` entry body of a wait, after its refusals."""
    task = _task(state, string_input(request.get("task"), "task"))
    if task["status"] != "BLOCKED":
        raise WorkspaceError(
            f"a wait is recorded on a BLOCKED task; {task['id']} is {task['status']}, so run task block first"
        )
    entry: dict[str, Any] = {"on": string_input(request.get("on"), "on"), "until": None, "reason": None}
    until = request.get("until")
    if until is not None:
        if aware_instant(until) is None:
            raise WorkspaceError("wait until must be a timezone-aware ISO 8601 time, such as 2026-11-07T09:00:00+01:00")
        entry["until"] = until.strip()
    if request.get("reason") is not None:
        entry["reason"] = string_input(request["reason"], "reason")
    if task_durable_enabled(state):
        generation = task.get("block_generation")
        if type(generation) is not int:
            raise WorkspaceError(f"{task['id']} has no integer block_generation; repair the task record first")
        entry["generation"] = generation
    entry["recorded"] = datetime.now().astimezone().isoformat(timespec="microseconds")
    return "tasks/" + task["id"], "<!-- research-wait " + json.dumps(entry).replace(">", "\\u003e") + " -->"


def _alignment_target(state: dict[str, Any], kind: str, request: dict[str, Any]) -> "str | None":
    """The target an alignment confirmation records, after its refusals; None when it records none."""
    rules = delivery_rules(state)
    supplied = request.get("delivery_target")
    if kind != "alignment":
        if "delivery_target" in request:
            raise WorkspaceError(
                "only kind alignment takes delivery_target; set it with 'workflow retarget' after this confirmation"
            )
        return None
    if not has_target_rules(rules.policy):
        if "delivery_target" in request:
            raise WorkspaceError(
                f"delivery_target needs policy_version 2 or later, but this project is at policy {rules.policy}"
            )
        return None
    if "delivery_target" not in request:
        if rules.target is None:
            raise WorkspaceError(
                f"an alignment confirmation records the delivery_target: {', '.join(DELIVERY_TARGETS)}"
            )
        return None
    if supplied not in DELIVERY_TARGETS:
        raise WorkspaceError(f"delivery_target must be one of: {', '.join(DELIVERY_TARGETS)}")
    if "delivery_target" in state:
        raise WorkspaceError("this project already has a delivery_target; change it with 'workflow retarget'")
    return str(supplied)


def _policy_body(head: str, response: str, source: str, diff: dict[str, list[str]], *extra: str) -> str:
    """The decision-history text of a target change: what changed, the user's words, obligations gained and dropped."""
    return "\n".join(
        [
            head,
            f"response: {response}\nsource: {source}",
            "gained: " + ("; ".join(diff["gained"]) or "none"),
            "dropped: " + ("; ".join(diff["dropped"]) or "none"),
            *extra,
        ]
    )


def _retarget(state: dict[str, Any], request: dict[str, Any]) -> "tuple[dict[str, Any], str, dict[str, Any]]":
    """The patch, decision body and result of a target change, after its refusals."""
    old = delivery_rules(state)
    if not has_target_rules(old.policy):
        raise WorkspaceError(f"retarget needs policy_version 2 or later, but this project is at policy {old.policy}")
    if state["status"] in ("DONE", "CANCELLED"):
        raise WorkspaceError(f"a {state['status']} project keeps its delivery_target")
    target = request.get("delivery_target")
    if target not in DELIVERY_TARGETS:
        raise WorkspaceError(f"delivery_target must be one of: {', '.join(DELIVERY_TARGETS)}")
    if target == state.get("delivery_target"):
        raise WorkspaceError(f"the delivery_target is already {target}")
    reason = string_input(request.get("reason"), "reason")
    confirmation = _confirmation(request.get("confirmation"))
    new = delivery_rules({**state, "delivery_target": target})
    blockers = target_conflicts(state, target, new)
    if target == "research":
        blockers += research_task_conflicts(state)
    if blockers:
        raise WorkspaceError("retarget would drop records: " + "; ".join(blockers))
    diff = rules_diff(old, new)
    body = _policy_body(
        f"kind: retarget\nfrom: {state.get('delivery_target') or 'unset'}\nto: {target}\nreason: {reason}",
        confirmation["response"],
        confirmation["source"],
        diff,
    )
    outcome = {"delivery_target": {"from": state.get("delivery_target"), "to": target}, **diff}
    return {"delivery_target": target}, body, outcome


def _settings(state: dict[str, Any], request: dict[str, Any]) -> "tuple[dict[str, Any], str, dict[str, Any]]":
    """The patch, decision body and result of a settings change, after its refusals."""
    policy = delivery_rules(state).policy
    if not has_review_rules(policy):
        raise WorkspaceError(f"settings needs policy_version 3 or later, but this project is at policy {policy}")
    if state["status"] in ("DONE", "CANCELLED"):
        raise WorkspaceError(f"a {state['status']} project keeps its settings")
    confirmation = _confirmation(request.get("confirmation"))
    patch: dict[str, Any] = {}
    if "review_risk" in request:
        risk = request["review_risk"]
        problems = [] if risk is None else risk_errors(risk)
        if problems:
            raise WorkspaceError(problems[0])
        patch["review_risk"] = risk
    if "review_fallback" in request:
        fallback = request["review_fallback"]
        problems = [] if fallback is None else fallback_errors(fallback)
        if problems:
            raise WorkspaceError(problems[0])
        patch["review_fallback"] = fallback
    if "options" in request:
        options = request["options"]
        problems = [] if options is None else options_errors(options, state)
        if problems:
            raise WorkspaceError(problems[0])
        patch["options"] = options
    if not patch:
        raise WorkspaceError("settings needs at least one of review_risk, review_fallback and options")
    changes = "; ".join(f"{key} = {json.dumps(value, sort_keys=True)}" for key, value in patch.items())
    body = f"kind: settings\n{changes}\nsource: {confirmation['source']}\nresponse: {confirmation['response']}"
    outcome = {"settings": dict(patch)}
    if "options" in patch and automated_enabled(state):
        # Turning automated off ends every decision window; the counter is how a later reader sees it.
        if not automated_enabled(prepare_update(state, {"options": patch["options"]}, internal=True)):
            off, reopens = mode_counter_values(state)
            patch["mode_counters"] = {"automated_off": off + 1, "reopens": reopens}
    return patch, body, outcome


MIGRATE_SOURCE = "migrate-policy --confirm"
LIGHTWEIGHT_ON = {"mode": "lightweight"}
STANDING_SETTINGS = (
    "a settings change with standing consent is refused; turning lightweight on needs opt_in_text, anything else "
    "needs the user's words"
)


def _standing_settings(project: Path, state: dict[str, Any], request: dict[str, Any]) -> dict[str, Any]:
    """Refuse every settings change under standing consent. The standing form needs lightweight on already, so a
    turn-on can only come with `opt_in_text`, and any other change needs the user's words."""
    confirmation = request.get("confirmation")
    source = confirmation.get("source") if isinstance(confirmation, dict) else None
    if isinstance(source, str) and source.startswith(STANDING_PREFIX):
        raise WorkspaceError(STANDING_SETTINGS)
    return request


OPT_IN_AGAIN = (
    "turning options.mode lightweight on needs a new opt-in prompt: send workflow settings with opt_in_text, the "
    "prompt that opted in; the words of an earlier opt-in do not carry over"
)


def _lightweight_turn_on(project: Path, state: dict[str, Any], request: dict[str, Any]) -> dict[str, Any]:
    """R-OPT14: a settings request that turns lightweight on from another mode needs `opt_in_text`."""
    options = request.get("options")
    if "opt_in_text" in request or not isinstance(options, dict) or project_mode(state) == "lightweight":
        return request
    if project_mode(prepare_update(state, {"options": options}, internal=True)) == "lightweight":
        raise WorkspaceError(OPT_IN_AGAIN)
    return request


def _opt_in_settings(project: Path, state: dict[str, Any], request: dict[str, Any]) -> dict[str, Any]:
    """A routed opt-in: risk `standard`, and the prompt as the user's words, cited under the next opt-in id."""
    if "opt_in_text" not in request:
        return request
    confirmation = {"source": f"{STANDING_PREFIX}{next_opt_in_id(state)}", "response": request["opt_in_text"]}
    return {**request, "review_risk": "standard", "confirmation": confirmation}


def _opt_in_record(project: Path, state: dict[str, Any], request: dict[str, Any], built: Built) -> Built:
    """A routed opt-in also writes the `opt_in` record and names it in the result."""
    if "opt_in_text" not in request:
        return built
    documents, patch, result = built
    record = opt_in_record(state, request["opt_in_text"], now_iso())
    return documents, {**(patch or {}), "opt_in": record}, {**result, "opt_in": record["id"]}


DECIDE_KIND = re.compile(r"[a-z][a-z0-9-]{0,39}")
AGENT_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,63}")
EVIDENCE_RECORD = re.compile(r"ev-[0-9a-f]{32}")
EVIDENCE_FILE = re.compile(r"(?P<path>[^#\r\n]+)(?:#(?P<anchor>[A-Za-z0-9._:-]+))?")
DECIDE_EVIDENCE_RULE = (
    "evidence must be a list of 1 to 20 pointers: an evidence record ID (ev-<32 hex>) or a file of this project, "
    "optionally with #<anchor>; every agent round needs at least one"
)
# The caps of a stored record, so a record cannot grow without bound; `decide` alone applies them to a confirmation.
DECIDE_CONFIRMATION_CAPS = {"source": 200, "response": 2000}


def _one_line(value: object, limit: int) -> bool:
    return (
        isinstance(value, str) and bool(value.strip()) and len(value) <= limit and "\n" not in value
        and "\r" not in value
    )


def _agent_label(request: dict[str, Any], field: str) -> str:
    value = request[field]
    if not isinstance(value, str) or AGENT_LABEL.fullmatch(value) is None:
        raise WorkspaceError(
            f"{field} must be a short agent label such as 'coordinator' or a subagent handle: letters, digits, '.', "
            "'_', ':' and '-', at most 64 characters"
        )
    if value.casefold() == "user":
        raise WorkspaceError(
            f"{field} 'user' is reserved for the user's answer; send by user with confirmation and the user's words "
            "instead"
        )
    return value


def _evidence_pointers(project: Path, value: object) -> list[str]:
    """1 to 20 pointers of the grammar, each resolving to an evidence record or a file of this project."""
    if not isinstance(value, list) or not 1 <= len(value) <= 20 or not all(
        isinstance(item, str) and len(item) <= 200 and (
            EVIDENCE_RECORD.fullmatch(item) is not None or EVIDENCE_FILE.fullmatch(item) is not None
        )
        for item in value
    ):
        raise WorkspaceError(DECIDE_EVIDENCE_RULE)
    by_id = None
    for pointer in value:
        if EVIDENCE_RECORD.fullmatch(pointer):
            by_id = evidence_rows_by_id(project) if by_id is None else by_id
            try:
                selectable_evidence_row(by_id, pointer)
            except WorkspaceError as error:
                raise WorkspaceError(f"evidence pointer does not resolve: {pointer} ({error})") from error
            continue
        match = EVIDENCE_FILE.fullmatch(pointer)
        assert match is not None
        path, anchor = match["path"], match["anchor"]
        if not _artifact_exists(project, path):
            raise WorkspaceError(f"evidence pointer does not resolve: {pointer} (not a file of this project)")
        if anchor is None:
            continue
        try:
            text = (project / path).read_text(encoding="utf-8")
        except UnicodeDecodeError as error:
            raise WorkspaceError(f"evidence pointer does not resolve: {pointer} ({path} is not a text file)") from error
        if f'id="{anchor}"' not in text:
            raise WorkspaceError(f'evidence pointer does not resolve: {pointer} ({path} has no id="{anchor}")')
    return list(value)


def _decide(
    project: Path, state: dict[str, Any], request: dict[str, Any]
) -> tuple[dict[str, str], dict[str, Any], dict[str, Any]]:
    """Record one automated decision: the agent's judgment, rated against the threshold, or the user's answer.

    Every refusal is raised before the journal record, so a malformed record writes nothing. The pair state is
    derived from the kind, the subject and the written counters; the request ID plays no part (section 6).
    """
    if not automated_enabled(state):
        raise WorkspaceError("decide needs options.automated on; with it off the choice is the user's")
    by = request.get("by")
    if by not in ("agent", "user"):
        raise WorkspaceError(
            "by must be agent (a record of the agent's judgment) or user (the user's answer, with confirmation)"
        )
    kind = request.get("kind")
    if not isinstance(kind, str) or DECIDE_KIND.fullmatch(kind) is None:
        raise WorkspaceError("kind must be lowercase letters, digits and hyphens, at most 40 characters")
    subject = request.get("subject")
    tasks = {task["id"]: task for task in state["tasks"]}
    if subject != "project" and (not isinstance(subject, str) or subject not in tasks):
        raise WorkspaceError("subject must be a task ID of this project or 'project'")
    if subject != "project" and tasks[subject]["status"] in ("DONE", "SKIPPED"):
        raise WorkspaceError(
            f"subject {subject} is {tasks[subject]['status']}; a decision about a finished or skipped task has "
            "nothing left to decide"
        )
    pair = DECISION_CHOICES.get(kind)
    if pair is not None:
        wants_project = kind == "project-close"
        if wants_project != (subject == "project"):
            expected = "'project'" if wants_project else "a task ID"
            raise WorkspaceError(f"kind {kind} takes {expected} as subject")
        given = request.get("options", list(pair))
        if not _is_gate_pair(given, pair):
            raise WorkspaceError(f"kind {kind} takes the options {pair[0]} and {pair[1]}; a gate reads no other choice")
        options = list(pair)
    else:
        given = request.get("options")
        if not (
            isinstance(given, list) and 2 <= len(given) <= 8 and all(_one_line(item, 80) for item in given)
            and len(set(given)) == len(given)
        ):
            raise WorkspaceError("options must be a list of 2 to 8 distinct one-line strings of at most 80 characters")
        options = list(given)
    choice = request.get("choice")
    if choice not in options:
        raise WorkspaceError("choice must be one of options")
    unfinished = [task for task in state["tasks"] if task["status"] not in ("DONE", "SKIPPED")]
    if kind == "project-close" and unfinished and (by == "agent" or choice == "close"):
        raise WorkspaceError(
            "project-close is refused while a task is not terminal: "
            + ", ".join(f"{task['id']} {task['status']}" for task in unfinished)
        )
    name, standing, next_round = decision_state(state, kind, subject)
    confirmation = None
    evidence: list[str] = []
    confidence: Any = None
    proposer: "str | None" = None
    assessor: "str | None" = None
    rounds: "int | None" = None
    if by == "user":
        if DECIDE_AGENT_REQUIRED & request.keys() or "assessor" in request:
            raise WorkspaceError("a user answer takes by, kind, subject, options, choice and confirmation only")
        confirmation = _confirmation(request.get("confirmation"))
        for key, limit in DECIDE_CONFIRMATION_CAPS.items():
            if len(confirmation[key]) > limit:
                raise WorkspaceError(f"confirmation.{key} is longer than {limit} characters")
        proposer, outcome, rounds = "user", "decision", None
    else:
        if "confirmation" in request:
            raise WorkspaceError("an agent record carries no confirmation; the user's words go in a by user answer")
        evidence = _evidence_pointers(project, request.get("evidence"))
        rated = request.get("confidence")
        if isinstance(rated, bool) or not isinstance(rated, int | float) or not 0 <= rated <= 1:
            raise WorkspaceError("confidence must be a number from 0 to 1")
        confidence = rated
        proposer = _agent_label(request, "proposer")
        if kind in CONSEQUENTIAL_KINDS and "assessor" not in request:
            raise WorkspaceError(f"kind {kind} is consequential: assessor is required")
        assessor = _agent_label(request, "assessor") if "assessor" in request else None
        if kind in CONSEQUENTIAL_KINDS and assessor == proposer:
            raise WorkspaceError(f"kind {kind} is consequential: assessor must differ from proposer")
        if name == "answered":
            assert standing is not None
            until = (
                "the project is reopened with workflow maintenance" if subject == "project"
                else "the task is finished or skipped"
            )
            raise WorkspaceError(
                f"the user answered {kind} for {subject} with '{standing['choice']}'; the answer binds until {until}, "
                "a new user answer, or automated turned off"
            )
        if name == "exhausted":
            raise WorkspaceError(
                f"decision exhausted: {kind} for {subject} used {MAX_EVIDENCE_ROUNDS} evidence rounds; only the user's "
                "answer is accepted: send by user with confirmation and the user's words"
            )
        rounds = next_round
        outcome = (
            "decision" if rated >= DECISION_THRESHOLD
            else "evidence-round" if rounds < MAX_EVIDENCE_ROUNDS else "exhausted"
        )
    off, reopens = mode_counter_values(state)
    judged = (
        {"task_count": len(state["tasks"]), "reopens": reopens} if subject == "project"
        else {"assignment_counter": tasks[subject].get("assignment_counter")}
    )
    record = {
        "id": request["id"], "kind": kind, "subject": subject, "options": options, "choice": choice,
        "evidence": evidence, "confidence": confidence, "proposer": proposer, "assessor": assessor,
        "round": rounds, "outcome": outcome, "recorded": now_iso(), "confirmation": confirmation,
        "revision": state["revision"], "judged": judged, "automated_off": off,
    }
    stored = state.get("automated_decisions", [])
    patch = {"automated_decisions": [*stored, record]}
    result: dict[str, Any] = {"decision": record, "outcome": outcome, "round": rounds}
    documents: dict[str, str] = {}
    if by == "user":
        assert confirmation is not None
        lines = [
            "kind: automated-decision", f"decision: {kind} for {subject}", f"choice: {choice}",
            "options: " + ", ".join(options), f"source: {confirmation['source']}",
            f"response: {confirmation['response']}",
        ]
        if name == "answered":
            assert standing is not None
            lines.append(f"supersedes: {standing['id']}")
        spec = snapshot(document_path(project, "spec"))[0]
        documents["spec"] = _entry(spec, request["id"], "\n".join(lines), decision=True)
        return documents, patch, result
    if outcome != "decision":
        result["rounds_left"] = MAX_EVIDENCE_ROUNDS - next_round
    if outcome == "exhausted":
        quoted = [f"'{option}'" for option in options]
        listed = ", ".join(quoted[:-1]) + " or " + quoted[-1]
        result["stop_reason"] = "user-decision"
        result["move_detail"] = EXHAUSTED_DETAIL.format(
            rounds=MAX_EVIDENCE_ROUNDS, items=f"{kind} for {subject}: {listed}"
        )
    return documents, patch, result


LIGHTWEIGHT_KINDS = ("task-change", "replan", "task-accept", "project-close")
DECIDE_NORMAL_MODE = (
    "decide at policy 7 or later records the agent's judgment in lightweight mode only; this project is in "
    "normal mode, where the choice is the user's: ask them, or turn lightweight on with an opt-in"
)
DECIDE_BY_AGENT = (
    "lightweight decide records the agent's own judgment: by must be agent; the user's words go through the "
    "confirmation sites, never through decide"
)
DECIDE_KINDS = (
    "lightweight decide takes kind " + ", ".join(LIGHTWEIGHT_KINDS[:-1]) + " or " + LIGHTWEIGHT_KINDS[-1]
)
DECIDE_NO_ASSESSOR = "lightweight decide takes no assessor; the agent rates its own confidence"
DECIDE_NO_CONFIRMATION = "an agent record carries no confirmation; the user's words go in a by user answer"


def _decision_subject(state: dict[str, Any], request: dict[str, Any]) -> "tuple[Any, dict[str, Any]]":
    """The subject of a decision and the tasks by id; refused when it is unknown or already finished."""
    subject = request.get("subject")
    tasks = {task["id"]: task for task in state["tasks"]}
    if subject != "project" and (not isinstance(subject, str) or subject not in tasks):
        raise WorkspaceError("subject must be a task ID of this project or 'project'")
    if subject != "project" and tasks[subject]["status"] in ("DONE", "SKIPPED"):
        raise WorkspaceError(
            f"subject {subject} is {tasks[subject]['status']}; a decision about a finished or skipped task has "
            "nothing left to decide"
        )
    return subject, tasks


def _is_gate_pair(given: Any, pair: tuple[str, ...]) -> bool:
    """True when `given` is a list of exactly the gate's two option strings, in any order."""
    return (
        isinstance(given, list) and len(given) == 2 and all(isinstance(item, str) for item in given)
        and set(given) == set(pair)
    )


def _decision_options(kind: str, subject: Any, request: dict[str, Any]) -> list[str]:
    """The options of a decision: the closed pair of a gate kind, else 2 to 8 distinct one-line strings."""
    pair = DECISION_CHOICES.get(kind)
    if pair is None:
        given = request.get("options")
        if not (
            isinstance(given, list) and 2 <= len(given) <= 8 and all(_one_line(item, 80) for item in given)
            and len(set(given)) == len(given)
        ):
            raise WorkspaceError("options must be a list of 2 to 8 distinct one-line strings of at most 80 characters")
        return list(given)
    if (kind == "project-close") != (subject == "project"):
        expected = "'project'" if kind == "project-close" else "a task ID"
        raise WorkspaceError(f"kind {kind} takes {expected} as subject")
    given = request.get("options", list(pair))
    if not _is_gate_pair(given, pair):
        raise WorkspaceError(f"kind {kind} takes the options {pair[0]} and {pair[1]}; a gate reads no other choice")
    return list(pair)


def _decision_choice(
    state: dict[str, Any], request: dict[str, Any]
) -> "tuple[str, Any, list[str], Any, dict[str, Any]]":
    """The kind, subject, options and choice of an agent decision, and the tasks by id, with `_decide`'s refusals.

    A copy of the checks in `_decide` (which is too complex to split), in the same order and with the same texts; a
    parity test runs both on the same malformed requests.
    """
    kind = request.get("kind")
    if not isinstance(kind, str) or DECIDE_KIND.fullmatch(kind) is None:
        raise WorkspaceError("kind must be lowercase letters, digits and hyphens, at most 40 characters")
    subject, tasks = _decision_subject(state, request)
    options = _decision_options(kind, subject, request)
    choice = request.get("choice")
    if choice not in options:
        raise WorkspaceError("choice must be one of options")
    unfinished = [task for task in state["tasks"] if task["status"] not in ("DONE", "SKIPPED")]
    if kind == "project-close" and unfinished:
        raise WorkspaceError(
            "project-close is refused while a task is not terminal: "
            + ", ".join(f"{task['id']} {task['status']}" for task in unfinished)
        )
    return kind, subject, options, choice, tasks


def _lightweight_request(request: dict[str, Any]) -> None:
    """R-DEC2 to R-DEC4: the shape of a lightweight decide request, before any state is read."""
    if request.get("by") != "agent":
        raise WorkspaceError(DECIDE_BY_AGENT)
    if request.get("kind") not in LIGHTWEIGHT_KINDS:
        raise WorkspaceError(DECIDE_KINDS)
    if "assessor" in request:
        raise WorkspaceError(DECIDE_NO_ASSESSOR)
    if "confirmation" in request:
        raise WorkspaceError(DECIDE_NO_CONFIRMATION)


def _agent_judgment(project: Path, request: dict[str, Any]) -> "tuple[list[str], Any, str]":
    """The evidence pointers, the self-rated confidence and the proposer of an agent record."""
    evidence = _evidence_pointers(project, request.get("evidence"))
    rated = request.get("confidence")
    if isinstance(rated, bool) or not isinstance(rated, int | float) or not 0 <= rated <= 1:
        raise WorkspaceError("confidence must be a number from 0 to 1")
    return evidence, rated, _agent_label(request, "proposer")


def _standing_id(state: dict[str, Any]) -> str:
    """The opt-in id a lightweight record cites, after the standing check (a malformed opt-in refuses here)."""
    record = state.get("opt_in")
    identity = record.get("id") if isinstance(record, dict) else None
    standing_confirmation(state, identity)
    return str(identity)


def _lightweight_judged(state: dict[str, Any], subject: Any, tasks: dict[str, Any]) -> dict[str, Any]:
    """What a lightweight record judged: the project's size and reopens, or the task's assignment, and the opt-in."""
    standing = _standing_id(state)
    if subject == "project":
        return {"task_count": len(state["tasks"]), "reopens": mode_counter_values(state)[1], "standing": standing}
    return {"assignment_counter": tasks[subject].get("assignment_counter"), "standing": standing}


def _decide_by_mode(project: Path, action: str, request: dict[str, Any], state: dict[str, Any]) -> "Built | None":
    """`decide` at policy 7 or later: refused in normal mode, the agent's own record in lightweight mode.

    Below policy 7 it returns None and the shared build keeps the automated path.
    """
    if delivery_rules(state).policy < 7:
        return None
    if project_mode(state) != "lightweight":
        raise WorkspaceError(DECIDE_NORMAL_MODE)
    _lightweight_request(request)
    kind, subject, options, choice, tasks = _decision_choice(state, request)
    evidence, confidence, proposer = _agent_judgment(project, request)
    record = {
        "id": request["id"], "kind": kind, "subject": subject, "options": options, "choice": choice,
        "evidence": evidence, "confidence": confidence, "proposer": proposer, "assessor": None, "round": None,
        "outcome": "decision", "recorded": now_iso(), "confirmation": None, "revision": state["revision"],
        "judged": _lightweight_judged(state, subject, tasks), "automated_off": mode_counter_values(state)[0],
    }
    patch = {"automated_decisions": [*state.get("automated_decisions", []), record]}
    return {}, patch, {"decision": record, "outcome": "decision", "round": None}


DANGEROUS_POLICY = (
    "workflow dangerous needs policy_version 7 or later; this project is at policy {policy}. Run migrate-policy --to 7"
)
DANGEROUS_CATEGORY = "category must be one of: " + ", ".join(DANGEROUS_CATEGORIES)
DANGEROUS_UNDO = "undo must say how to reverse the action; send the steps that undo it, not blank text"


def _dangerous_text(value: object, key: str, limit: int) -> str:
    """R-DNG3 and R-DNG4: the `action` or `undo` text of a ledger entry: not blank, no marker, no heading, in limit."""
    if key == "undo" and not (isinstance(value, str) and value.strip()):
        raise WorkspaceError(DANGEROUS_UNDO)
    errors = marker_safe_errors(value, key)
    if errors:
        raise WorkspaceError(errors[0])
    text = str(value)
    if len(text) > limit:
        raise WorkspaceError(f"{key} must be at most {limit} characters")
    return text


def _dangerous(project: Path, action: str, request: dict[str, Any], state: dict[str, Any]) -> "Built | None":
    """`workflow dangerous`: one entry of the `dangerous_actions` ledger, in both modes at policy 7 or later.

    Refused below policy 7 (R-DNG1), for an unknown category (R-DNG2), a blank undo (R-DNG3), text that could forge
    a marker or a heading (R-DNG4) and an evidence pointer that does not resolve.
    """
    policy = delivery_rules(state).policy
    if policy < 7:
        raise WorkspaceError(DANGEROUS_POLICY.format(policy=policy))
    if request["category"] not in DANGEROUS_CATEGORIES:
        raise WorkspaceError(DANGEROUS_CATEGORY)
    entry = {
        "id": request["id"], "category": request["category"],
        "action": _dangerous_text(request["action"], "action", DANGEROUS_ACTION_LIMIT),
        "evidence": "", "undo": _dangerous_text(request["undo"], "undo", DANGEROUS_UNDO_LIMIT),
        "recorded_at": now_iso(), "revision": state["revision"],
        "standing": _standing_id(state) if project_mode(state) == "lightweight" else None,
    }
    entry["evidence"] = _evidence_pointers(project, [request["evidence"]])[0]
    return {}, {"dangerous_actions": [*state.get("dangerous_actions", []), entry]}, {"dangerous": entry}


def _round_texts(project: Path) -> dict[str, str]:
    """The spec and planning text on disk now."""
    return {name: snapshot(document_path(project, name))[0] for name in ("spec", "planning")}


def _round_warning(project: Path, before: dict[str, str]) -> dict[str, list[str]]:
    """The `warnings` key for a `round` write that made a closed passing spec or planning round stale."""
    warnings = stale_round_warnings(project, before, _round_texts(project))
    return {"warnings": warnings} if warnings else {}


def _build(
    project: Path, action: str, request: dict[str, Any], state: dict[str, Any]
) -> tuple[dict[str, str], dict[str, Any] | None, dict[str, Any]]:
    documents: dict[str, str] = {}
    patch: dict[str, Any] | None = None
    result: dict[str, Any] = {}

    def read(name: str) -> str:
        return documents.get(name, snapshot(document_path(project, name))[0])

    def decision(body: str, entry_id: str | None = None) -> None:
        documents["spec"] = _entry(read("spec"), entry_id or request["id"], body, decision=True)

    if action == "round":
        if "sections" in request:
            if not isinstance(request["sections"], dict) or not all(
                isinstance(key, str) and isinstance(value, str) for key, value in request["sections"].items()
            ):
                raise WorkspaceError("sections must map headings to text")
            documents["spec"] = _replace_sections(read("spec"), request["sections"])
        if "planning" in request:
            documents["planning"] = string_input(request["planning"], "planning").strip() + "\n"
        if "architecture" in request:
            if is_legacy_planning_layout(project):
                raise WorkspaceError(LEGACY_PLANNING_HINT)
            documents["architecture"] = string_input(request["architecture"], "architecture").strip() + "\n"
        for item in list_input(request.get("decisions", []), field="decisions"):
            object_input(item, {"id", "body"}, {"id", "body"})
            documents["spec"] = _entry(read("spec"), item["id"], item["body"], decision=True)
        stale = stale_confirmations(read("spec"), read("planning"))
        if stale:
            result["stale_confirmations"] = stale
        notes = goldfish_findings(project)
        if notes:
            result["goldfish_findings"] = notes
    elif action == "confirm":
        kind = string_input(request.get("kind"), "kind")
        # `architecture` is the name this kind had before the planning document was split from the
        # design; it still means the planning document, and so does `architecture_sha256`.
        if kind == "architecture":
            kind = "planning"
        if kind not in ("requirements", "planning", "alignment"):
            raise WorkspaceError("confirmation kind must be requirements, planning or alignment")
        # `alignment` is one reply covering both documents, for a proposal small enough to be read and
        # agreed in one message. It records exactly what two separate confirmations would: each kind's
        # own marker, content digest and effect, against that document's current token.
        if kind == "alignment":
            if "proposal_sha256" in request:
                raise WorkspaceError("alignment takes requirements_sha256 and planning_sha256, not proposal_sha256")
            if "planning_sha256" in request and "architecture_sha256" in request:
                raise WorkspaceError("give planning_sha256 or its old name architecture_sha256, not both")
            planning_field = "architecture_sha256" if "architecture_sha256" in request else "planning_sha256"
            tokens = {
                "requirements": string_input(request.get("requirements_sha256"), "requirements_sha256"),
                "planning": string_input(request.get(planning_field), planning_field),
            }
            source = {"requirements": "requirements_sha256", "planning": planning_field}
        else:
            if "requirements_sha256" in request or "planning_sha256" in request or "architecture_sha256" in request:
                raise WorkspaceError("only kind alignment takes requirements_sha256 and planning_sha256")
            tokens = {kind: string_input(request.get("proposal_sha256"), "proposal_sha256")}
            # A single-kind confirmation reads its token from `proposal_sha256`, not from the
            # per-document key, and a refusal must name the field the retry can actually fill.
            source = {kind: "proposal_sha256"}
        for confirmed in tokens:
            name = "spec" if confirmed == "requirements" else "planning"
            current = snapshot(document_path(project, name))[1]
            if current != tokens[confirmed]:
                raise WorkspaceConflict(
                    document_conflict_message(
                        name, tokens[confirmed], current, project, use=source[confirmed],
                        prefix="proposal token changed",
                    )
                )
        for field in ("review_id", "response", "source", "scope"):
            string_input(request.get(field), field)
        confirmed_target = _alignment_target(state, kind, request)
        gate_errors = confirm_gate_errors(project, state, tuple(tokens), read("spec"), read("planning"))
        if gate_errors:
            raise WorkspaceError(" | ".join(gate_errors))
        review_id = str(request["review_id"])
        for confirmed, token in tokens.items():
            name = "spec" if confirmed == "requirements" else "planning"
            body = (
                confirmation_marker(confirmed, review_id, token)
                + "\n"
                + proposal_marker(confirmed, review_id, proposal_digest(confirmed, read(name)))
                + "\n"
                + "\n".join(
                    f"{key}: {value}"
                    for key, value in (
                        ("kind", confirmed), ("review_id", review_id), ("proposal_sha256", token),
                        ("response", request["response"]), ("source", request["source"]),
                        ("scope", request["scope"]),
                        *(
                            (("delivery_target", confirmed_target),)
                            if confirmed_target and confirmed == "planning"
                            else ()
                        ),
                    )
                )
            )
            decision(body, f"{request['id'][:50]}-{confirmed}" if kind == "alignment" else None)
            if confirmed == "planning":
                planning = read("planning")
                match = PLANNING_STATUS_PATTERN.search(planning)
                if match is None or review_id not in planning:
                    raise WorkspaceError("the planning document must declare its status and reviewed identifier")
                documents["planning"] = planning[: match.start("status")] + "agreed" + planning[match.end("status") :]
                documents["planning"] += f"\nConfirmation ({now_iso()}):\n\n{body}\n"
                heading = "Constraints and important assumptions"
                _, _, begin, finish = _section_span(read("spec"), heading)
                documents["spec"] = _replace_sections(
                    read("spec"),
                    {
                        heading: read("spec")[begin:finish].rstrip()
                        + f"\n\nAgreed planning: [revision {review_id}]({planning_path(project).name})."
                    },
                )
        if confirmed_target:
            patch = {"delivery_target": confirmed_target}
            result["delivery_target"] = confirmed_target
        notes = goldfish_findings(project)
        if notes:
            result["goldfish_findings"] = notes
        amendments = amendment_details(project)
        if amendments:
            result["amendments"] = amendments
    elif action == "retarget":
        patch, body, outcome = _retarget(state, request)
        decision(body)
        result.update(outcome)
    elif action == "settings":
        patch, body, outcome = _settings(state, request)
        decision(body)
        result.update(outcome["settings"])
    elif action == "gates":
        patch, body, outcome = gates_change(project, state, request)
        decision(body)
        result.update(outcome)
    elif action == "correct":
        old = _task(state, string_input(request.get("task"), "task"))
        if old["status"] not in ("DONE", "SKIPPED"):
            raise WorkspaceError("correction source must be terminal")
        replacement = object_input(
            request.get("replacement"),
            {
                "name", "success_criteria", "verification", "effect", "outputs", "depends_on", "reads",
                *TASK_PACKET_FIELDS,
            },
        )
        if task_packets_enabled(state):
            for field in TASK_PACKET_FIELDS:
                if field in old:
                    replacement.setdefault(field, old[field])
        number = 1
        occupied = {task["id"] for task in state["tasks"]}
        while f"T{number:02d}" in occupied:
            number += 1
        task_id = f"T{number:02d}"
        patch = {"tasks": [{"id": task_id, **replacement}]}
        documents["tasks/" + task_id] = _entry(
            f"# Task {task_id} notes\n", request["id"], f"Corrects {old['id']}: {string_input(request.get('reason'))}"
        )
        result["task"] = task_id
        result["assignment"] = prepare_update(state, patch)["tasks"][-1]
    elif action == "reconcile":
        patch = object_input(
            request.get("patch"), {"title", "status", "review", "cancellation_reason", "predecessor", "tasks"}
        )
        decision(string_input(request.get("decision"), "decision"))
    elif action == "worker-event":
        task = _task(state, string_input(request.get("task"), "task"))
        for field in ("handle", "scope", "observation"):
            string_input(request.get(field), field)
        if request.get("event") not in WORKER_EVENTS:
            raise WorkspaceError("unsupported worker observation")
        if (
            type(request.get("assignment_revision")) is not int
            or not 0 <= request["assignment_revision"] <= state["revision"]
        ):
            raise WorkspaceError("invalid assignment revision")
        name = "tasks/" + request["task"]
        event = {key: request[key] for key in WORKER_EVENT_REQUIRED}
        if task_durable_enabled(state):
            event.update(_attempt_keys(task, request, read(name), task_packets_enabled(state)))
            if "packet_sha256" in request:
                _packet_hash(request, task_packets_enabled(state))
                event["packet_sha256"] = request["packet_sha256"]
            if request["event"] == "intent":
                result["attempt_id"] = event["attempt_id"]
        elif "attempt_id" in request:
            raise WorkspaceError("attempt_id needs policy_version 4; this project is at an earlier policy")
        elif "packet_sha256" in request:
            raise WorkspaceError("packet_sha256 needs policy_version 5; this project is at an earlier policy")
        event["recorded"] = now_iso()
        documents[name] = _entry(
            read(name), request["id"], "<!-- research-worker " + json.dumps(event, sort_keys=True) + " -->"
        )
    elif action == "effect":
        name, body = _effect(project, state, request)
        documents[name] = _entry(read(name) or f"# Task {request['task']} notes\n", request["id"], body)
    elif action == "wait":
        name, body = _wait(state, request)
        documents[name] = _entry(read(name) or f"# Task {request['task']} notes\n", request["id"], body)
    elif action in ("authorize", "receipt"):
        task = _task(state, string_input(request.get("task"), "task"))
        if action == "authorize":
            value = object_input(request.get("authorization"), *NESTED_INPUTS["authorization"], where="authorization")
            change = {"authorization": value}
        else:
            value = object_input(request.get("receipt"), *NESTED_INPUTS["receipt"], where="receipt")
            change = {"receipts": task["receipts"] + ([] if value in task["receipts"] else [value])}
        patch = {"tasks": [{"id": task["id"], **change}]}
    elif action == "review":
        for field in ("reviewer", "version", "scope", "findings", "status"):
            string_input(request.get(field), field)
        cycle = state["review"]["cycle"] + 1
        name = f"reviews/review_{cycle:02d}"
        documents[name] = (
            f"# Delivery review {cycle}\n\n"
            + "\n\n".join(
                f"## {key.title()}\n\n{request[key]}" for key in ("reviewer", "version", "scope", "findings", "status")
            )
            + "\n"
        )
        evidence = list_input(request.get("evidence", []))
        patch = {
            "review": {
                "cycle": cycle,
                "required": request.get("required", state["review"]["required"]),
                "status": request["status"],
                "evidence": [{"root": "workspace", "path": name + ".md", "anchor": None}, *evidence],
            }
        }
        result["review"] = patch["review"]
    elif action == "goldfish":
        written, result = goldfish_operation(project, state, request)
        documents.update(written)
    elif action == "finalize":
        errors, warnings = worktree_closure_findings(state)
        if errors:
            raise WorkspaceError("closure blocked by recorded worktrees:\n- " + "\n- ".join(errors))
        result["worktree_warnings"] = warnings
        reflection = string_input(request.get("reflection"), "reflection").strip()
        # A reflection that is one token or one line is not a post-mortem; one was saved that was a
        # 64-character hash. The check is on shape only: whether it is any good is the reader's call.
        if len(reflection) < REFLECTION_MIN_CHARS or not any(level for level, _, _ in _headings(reflection)):
            raise WorkspaceError(
                f"the reflection must be a post-mortem of at least {REFLECTION_MIN_CHARS} characters with a "
                "Markdown heading (for example '# Reflection'); nothing was committed"
            )
        # The retro section is what the next retro reads first. Refused after the cutoff; before it the
        # finding comes back as a warning so an old project still closes.
        retro_findings = retro_section_findings(reflection)
        if retro_findings and is_retro_gated(state):
            raise WorkspaceError("; ".join(retro_findings) + "; nothing was committed")
        result["retro_warnings"] = retro_findings
        documents["reflection"] = reflection + "\n"
        # What this project leaves for a follow-up: the reflection's `## Follow-up` bullets, then the findings
        # a Goldfish round accepted as residual. The skill suggests a follow-up only when the list is not empty.
        bullets, loose = follow_up_items(reflection)
        result["follow_up"] = [{"kind": "reflection", "text": text, "pointer": "reflection.md"} for text in bullets]
        result["follow_up"] += residual_findings(project)
        result["follow_up_warnings"] = (
            [
                "the reflection's Follow-up section could not be read in full (text with no bullet, or a fenced "
                "block that is never closed); write one bullet per item and close every fence"
            ]
            if loose else []
        ) + [
            f"the reflection title {title!r} is not read as the follow-up section, so its bullets are not "
            "carried over; name it 'Follow-up' or 'Follow-ups'"
            for title in near_follow_up_titles(reflection)
        ]
        # Stage what the reflection taught while this operation still holds the project lock, so a
        # concurrent `stage` cannot be lost by the merge and the close warning can describe content
        # it has not committed yet. Nothing staged means nothing to write.
        planned = read("memory-staging")
        staged: list[str] = []
        skipped: list[dict[str, str]] = []
        # Titles staged before this close: a section that only lists them is a pointer, not a lesson.
        staged_titles = [name for level, name, _ in _headings(planned) if level == 2]
        for title, body in reflection_lesson_sections(reflection) if staging_enabled(state) else []:
            if names_only_staged(body, staged_titles):
                skipped.append({"title": title, "reason": "names only items already staged"})
                continue
            if any(name == title for _, name, _ in _headings(planned)):
                level, _, body_start, end = _section_span(planned, title)
                same = level == 2 and planned[body_start:end].strip() == body
                skipped.append({"title": title, "reason": "already staged" if same else "title conflict"})
                continue
            try:
                planned = append_staged_section(planned, title, body)
            except WorkspaceError as error:
                skipped.append({"title": title, "reason": str(error)})
                continue
            staged.append(title)
        if staged:
            documents["memory-staging"] = planned
        result["reflected_lessons"] = {"staged": staged, "skipped": skipped}
        result["memory_staging_warnings"] = memory_staging_warnings(project, content=planned, state=state)
        # A verify batch without an observed-firing control never proved its checks can fail, so
        # finalize surfaces that gap as a warning - same non-blocking shape as the staging warning.
        from workspace_checks import control_warnings

        result["control_warnings"] = control_warnings(project, state)
        # c3: a task whose only evidence is a deliberately failing control proved the guard fires but
        # not that the real check passes. Warning, not refusal: the task may legitimately finish on it.
        from workspace_evidence import failing_evidence_warnings

        result["failing_evidence_warnings"] = failing_evidence_warnings(project, state)
        patch = {"status": "DONE"}
        result["_after_commit"] = ["handoff"]
    elif action in ("maintenance", "cancel"):
        reason = string_input(request.get("reason"), "reason")
        patch = {
            "status": "PLANNING" if action == "maintenance" else "CANCELLED",
            "tasks": list_input(request.get("tasks", [])),
        }
        if action == "maintenance" and state["status"] != "DONE":
            raise WorkspaceError("maintenance requires a completed project")
        if "confirmation" not in request and automated_enabled(state):
            raise WorkspaceError(
                f"workflow {action} needs the user's words while options.automated is on: send confirmation with "
                "the source and the user's response; the agent never writes its own words there"
            )
        if action == "cancel":
            patch["cancellation_reason"] = reason
        if action == "maintenance" and modes_enabled(state):
            # A reopen ends the project's decision window and makes every earlier close decision stale.
            off, reopens = mode_counter_values(state)
            patch["mode_counters"] = {"automated_off": off, "reopens": reopens + 1}
        body = f"{action}: {reason}"
        if "confirmation" in request:
            words = _confirmation(request["confirmation"])
            body += f"\nsource: {words['source']}\nresponse: {words['response']}"
        decision(body)
        result["legal_next"] = sorted(PROJECT_TRANSITIONS[patch["status"]])
    elif action == "decide":
        decided, patch, result = _decide(project, state, request)
        documents.update(decided)
    elif action == "assess":
        from workspace_lib import read_memory_topic

        topic = read_memory_topic(project.parent, string_input(request.get("topic"), "topic"))
        if request.get("disposition") not in ("apply", "reject", "defer"):
            raise WorkspaceError("lesson disposition must be apply, reject or defer")
        body = f"Lesson {request['topic']} ({topic['sha256']}): {request['disposition']}\n"
        body += (
            string_input(request.get("reason"), "reason")
            + "\n"
            + string_input(request.get("application"), "application")
        )
        decision(body)
        result["topic"] = {"name": request["topic"], "sha256": topic["sha256"]}
    elif action == "worktree":
        patch, result = _worktree(state, request, project.parent)
        if "superseded" in result:
            before, after = result["superseded"], result["worktree"]["closure"]
            decision(
                f"Worktree {result['worktree']['path']}: closure decision superseded. Previous: "
                f"{before['decision']} observed {before['observed_at']}, source {before['source']!r}, response "
                f"{before['response']!r}, accepted dirty paths {before['dirty']!r}. New: {after['decision']}, "
                f"source {after['source']!r}, response {after['response']!r}, dirty paths {after['dirty']!r}. "
                "The earlier decision stays in this history; only the latest one governs closure."
            )
    elif action == "report":
        from workspace_reports import render_report

        if has_review_rules(delivery_rules(state).policy) and not project_options(state)["reports"]:
            result["notice"] = (
                "reports are off for this project (options.reports); the report was not written. "
                "Turn them on with 'workflow settings' and the user's words"
            )
        else:
            documents["artifacts/report"], result = render_report(project, state, request)
    if "continuation" in request or action in ("checkpoint", "finalize", "maintenance", "cancel", "reconcile"):
        target = prepare_update(state, patch, internal=True) if patch else copy.deepcopy(state)
        target["revision"] += int(patch is not None)
        continuation = request.get("continuation", {})
        inferred = infer_stop_reason(project, target, continuation)
        if inferred is not None:
            continuation = {**continuation, "stop_reason": inferred}
            result["stop_reason_inferred"] = inferred
        documents["handoff"], metadata = render_checkpoint(
            project, target, continuation, documents, next_hint=next_hint(project, target)
        )
        result["resume_prompt"] = (
            f"Use the project skill to resume {project}. Run workflow resume with selected sources; "
            f"reconcile ownership first. Checkpoint revision {target['revision']}; "
            f"handoff SHA-256 {document_sha256(documents['handoff'])}. Next: {metadata['continuation']['next']}"
        )
    return documents, patch, result


def migrate_policy(
    project: Path,
    *,
    target: object,
    apply: bool = False,
    expected_revision: "int | None" = None,
    confirm: "str | None" = None,
) -> dict[str, Any]:
    """Preview, or with `apply` commit, the move of a project to policy 2 with a delivery target.

    The preview writes nothing. Apply is one journaled operation named `migrate_policy`, which is what lets
    it write the two guarded fields, and it records the user's words in the decision history. A retry of the
    same apply finishes or replays its journal, so the plan is checked only when no journal exists yet.
    """
    try:
        return _migrate_policy(project.resolve(), target, apply, expected_revision, confirm)
    except OSError as error:
        raise WorkspaceError(f"migrate-policy filesystem failure: {error}") from error


def _migrate_policy(
    project: Path, target: object, apply: bool, expected_revision: "int | None", confirm: "str | None"
) -> dict[str, Any]:
    state = _load_state(project)
    words, revision = _apply_words(apply, expected_revision, confirm)
    if not apply:
        return {**migration_plan(state, target), "applied": False, "revision": state["revision"]}
    if not isinstance(target, str) or target not in DELIVERY_TARGETS:
        raise WorkspaceError(f"target must be one of: {', '.join(DELIVERY_TARGETS)}")
    operation_id = f"migrate-policy-r{revision}-{target}"
    # A retry finishes or replays its journal, so the plan is checked only when no journal exists yet.
    plan = None if journal_path(project, operation_id).exists() else migration_plan(state, target)

    def build(request: dict[str, Any], current: dict[str, Any]) -> Built:
        fresh = plan if plan is not None else migration_plan(current, target)
        body = _policy_body(
            f"kind: migrate-policy\nfrom: policy {fresh['from_policy']}\nto: policy 2\n"
            f"delivery_target: {fresh['delivery_target']}",
            words,
            MIGRATE_SOURCE,
            fresh,
            "unsatisfied: " + ("; ".join(fresh["unsatisfied"]) or "none"),
        )
        spec = snapshot(document_path(project, "spec"))[0]
        documents = {"spec": _entry(spec, operation_id, body, decision=True)}
        return documents, {"policy_version": 2, "delivery_target": fresh["delivery_target"]}, {**fresh, "applied": True}

    fields = {"delivery_target": target, "confirmation": {"source": MIGRATE_SOURCE, "response": words}}
    return _journaled_write(project, "migrate_policy", operation_id, revision, fields, build)


def _compose(*tables: "dict[str, tuple[Any, ...]]") -> "dict[str, tuple[Any, ...]]":
    """One rule table from the tables of the modules that own the rules, in order, per action."""
    composed: dict[str, tuple[Any, ...]] = {}
    for table in tables:
        for action, rules in table.items():
            composed[action] = (*composed.get(action, ()), *rules)
    return composed


LIGHTWEIGHT_WORDS = (
    "workflow cancel and maintenance need the user's consent in lightweight mode: send confirmation with "
    '{"standing": "<opt-in id>"} (the standing consent) or the user\'s words'
)


def _lightweight_confirmation(project: Path, state: dict[str, Any], request: dict[str, Any]) -> dict[str, Any]:
    """R-LW1: `cancel` and `maintenance` in lightweight mode carry a confirmation (the standing form is normalized)."""
    if project_mode(state) == "lightweight" and "confirmation" not in request:
        raise WorkspaceError(LIGHTWEIGHT_WORDS)
    return request


def _turn_off_counter(project: Path, state: dict[str, Any], request: dict[str, Any], built: Built) -> Built:
    """Turning lightweight off ends the decision window: `mode_counters.automated_off` + 1."""
    documents, patch, result = built
    if patch is None or "options" not in patch or project_mode(state) != "lightweight":
        return built
    if project_mode(prepare_update(state, {"options": patch["options"]}, internal=True)) == "lightweight":
        return built
    off, reopens = mode_counter_values(state)
    return documents, {**patch, "mode_counters": {"automated_off": off + 1, "reopens": reopens}}, result


DANGEROUS_CANCEL = (
    "workflow cancel needs dangerous_id naming a 'scope' entry of the dangerous-action ledger: record the "
    "cancellation with workflow dangerous (category scope) first, then send its id as dangerous_id"
)
DANGEROUS_CALLER = (
    "the ledger is written by the tool: remove continuation.dangerous_actions; record each dangerous action with "
    "workflow dangerous and finalize renders them"
)


def _cancel_dangerous(project: Path, state: dict[str, Any], request: dict[str, Any]) -> dict[str, Any]:
    """R-DNG5: lightweight `cancel` needs `dangerous_id` naming a `scope` ledger entry; one given elsewhere must too."""
    if "dangerous_id" not in request and project_mode(state) != "lightweight":
        return request
    named = request.get("dangerous_id")
    if not any(entry["id"] == named and entry["category"] == "scope" for entry in state.get("dangerous_actions", [])):
        raise WorkspaceError(DANGEROUS_CANCEL)
    return request


def _ledger_bullet(entry: dict[str, Any]) -> str:
    """One handover line of a ledger entry: what was done, its evidence, how to undo it, and what it stood on."""
    standing = f", standing {entry['standing']}" if entry["standing"] else ""
    words = {key: " ".join(str(entry[key]).split()) for key in ("action", "undo")}
    return (
        f"- {entry['id']} [{entry['category']}] {words['action']} Evidence: {entry['evidence']}. "
        f"Undo: {words['undo']} (recorded {entry['recorded_at']}, revision {entry['revision']}{standing})"
    )


def _finalize_ledger(project: Path, state: dict[str, Any], request: dict[str, Any]) -> dict[str, Any]:
    """`finalize` writes the ledger into the handover itself: a caller-written one is refused, and each entry is a
    bullet (lightweight with none says so; normal mode without entries writes no section)."""
    continuation = request.get("continuation", {})
    if "dangerous_actions" in continuation:
        raise WorkspaceError(DANGEROUS_CALLER)
    entries = state.get("dangerous_actions", [])
    if entries:
        text = "\n".join(_ledger_bullet(entry) for entry in entries)
    elif project_mode(state) == "lightweight":
        text = "None recorded."
    else:
        return request
    return {**request, "continuation": {**continuation, "dangerous_actions": text}}


def _finalize_result(project: Path, state: dict[str, Any], request: dict[str, Any], built: Built) -> Built:
    """The closure report: the ledger, as a list, in the `finalize` result."""
    documents, patch, result = built
    return documents, patch, {**result, "dangerous_actions": copy.deepcopy(state.get("dangerous_actions", []))}


GATE_WORDS_ASK = (
    "gates-not-approved: once the tasks exist (the project is in PLANNING), approve the gate commands with "
    "`workflow <project-dir> gates` (operation approve, or waive), the user's words and tokens.spec"
)


def _gate_words(state: dict[str, Any]) -> dict[str, Any]:
    """What the first code task start would accept: the approved commands, or the approval ask.

    A command list alone is not enough: `task start` also needs a base commit and a command or waiver for every
    mandatory kind, so a partial approval asks instead of claiming one.
    """
    stored = state.get("gates")
    gates = stored if isinstance(stored, dict) else {}
    commands = gates.get("commands")
    commands = [item for item in commands if isinstance(item, dict)] if isinstance(commands, list) else []
    waiver = gates.get("waiver") if isinstance(gates.get("waiver"), dict) else None
    approved = [
        {"id": item.get("id"), "kind": item.get("kind"), "argv": item.get("argv")} for item in commands
    ]
    if approved and gates.get("base_commit") and not missing_kinds(commands, waiver):
        return {"approved": approved}
    return {"ask": GATE_WORDS_ASK}


def _default_planning_review_id(
    project: Path, state: dict[str, Any], request: dict[str, Any]
) -> dict[str, Any]:
    """P9aaWLPb: a planning confirmation takes the latest passing planning round's id when none is given.

    An explicit id is kept; the gate still checks the planning round is current for the proposal digest.
    """
    if request.get("kind") != "planning" or "review_id" in request:
        return request
    rounds = [item for item in round_documents(project) if item.target == "planning" and item.outcome in PASSING]
    if not rounds:
        raise WorkspaceError("run a planning Goldfish round first")
    return {**request, "review_id": f"goldfish_{rounds[-1].number:02d}"}


NO_SESSION_NEXT = "No session handoff was written. Run workflow resume and trust project.json and the records."


def _default_continuation(project: Path, state: dict[str, Any], request: dict[str, Any]) -> dict[str, Any]:
    """A project that never checkpointed can still close: with no continuation and no handoff.md, the next
    step is to read the records, since this rule sees the state from before the action."""
    if "continuation" in request or document_path(project, "handoff").exists():
        return request
    return {**request, "continuation": {"next": NO_SESSION_NEXT}}


# The per-action rules around the shared build. Each module owns its own table and later tasks fill
# their entries: this module's, `GOLDFISH_PRE_RULES` and `GATE_PRE_RULES`.
WORKFLOW_PRE_RULES: dict[str, tuple[PreRule, ...]] = {
    "confirm": (_default_planning_review_id,),
    "settings": (_standing_settings, _opt_in_settings, _lightweight_turn_on),
    "cancel": (_lightweight_confirmation, _cancel_dangerous, _default_continuation),
    "maintenance": (_lightweight_confirmation, _default_continuation),
    "finalize": (_finalize_ledger, _default_continuation),
    "reconcile": (_default_continuation,),
}
WORKFLOW_POST_RULES: dict[str, tuple[PostRule, ...]] = {
    "settings": (_opt_in_record, _turn_off_counter),
    "finalize": (_finalize_result,),
}
ACTION_PRE_RULES: dict[str, tuple[PreRule, ...]] = _compose(WORKFLOW_PRE_RULES, GOLDFISH_PRE_RULES, GATE_PRE_RULES)
ACTION_BUILDERS: dict[str, Builder] = {"decide": _decide_by_mode, "dangerous": _dangerous}
ACTION_POST_RULES: dict[str, tuple[PostRule, ...]] = _compose(WORKFLOW_POST_RULES)


def _dispatch(project: Path, action: str, request: dict[str, Any], state: dict[str, Any]) -> Built:
    """Normalize the standing forms, run the action's pre-rules, its builder or the shared build, and its post-rules.

    A builder returns None to defer to `_build`. Runs inside the journaled operation on the locked state; the
    journal signature stays on the raw request.
    """
    request = normalize_standing_forms(state, action, request)
    for rule in ACTION_PRE_RULES.get(action, ()):
        request = rule(project, state, request)
    builder = ACTION_BUILDERS.get(action)
    built = builder(project, action, request, state) if builder is not None else None
    built = built if built is not None else _build(project, action, request, state)
    for post in ACTION_POST_RULES.get(action, ()):
        built = post(project, state, request, built)
    return built


def _retitle_reconcile(built: Built) -> Built:
    """Re-render the H1 documents of a reconcile patch that changes the title.

    The specification is retitled inside the journaled documents, because the journal owns that file. The
    briefing is not a journal document: its title is recorded in the result and written by
    `workspace_journal._finish_operation` once the journal has advanced, so a later refusal cannot leave a new
    H1 behind a journal that says nothing was saved.
    """
    documents, patch, result = built
    if not patch or "title" not in patch:
        return built
    from workspace_documents import _retitled  # function-local: workspace_documents imports workspace_session

    title = patch["title"]
    if "spec" in documents:
        documents["spec"] = _retitled(documents["spec"], title)
    return documents, patch, {**result, "_briefing_title": title}


def _journaled_write(
    project: Path,
    action: str,
    operation_id: str,
    expected_revision: int,
    fields: dict[str, Any],
    build: "Callable[[dict[str, Any], dict[str, Any]], Built]",
) -> dict[str, Any]:
    """Assemble a tool-built request with the spec token and run it as one journaled operation.

    A retry takes the journal's own spec token: the first run changed spec.md, and the journal's signature covers
    the request, so a fresh token would read as different input.
    """
    stored = journal_path(project, operation_id)
    token = snapshot(document_path(project, "spec"))[1]
    if stored.exists():
        token = load_json(stored).get("documents", {}).get("spec", {}).get("before", token)
    request = {"id": operation_id, "expected_revision": expected_revision, "tokens": {"spec": token}, **fields}
    return run_operation(project, action, request, lambda state: build(request, state))


def _apply_words(apply: bool, expected_revision: "int | None", confirm: "str | None") -> "tuple[str, int]":
    """The user's words and the expected revision of an apply; a preview takes neither."""
    if not apply:
        if expected_revision is not None or confirm is not None:
            raise WorkspaceError("--expected-revision and --confirm are read only with --apply; add --apply to write")
        return "", 0
    words = confirm.strip() if isinstance(confirm, str) else ""
    if not words:
        raise WorkspaceError("apply needs --confirm with the user's words approving the migration")
    if expected_revision is None:
        raise WorkspaceError("apply needs --expected-revision, the revision the preview was read at")
    return words, expected_revision


def migrate_policy_seven(
    project: Path,
    *,
    apply: bool = False,
    expected_revision: "int | None" = None,
    confirm: "str | None" = None,
    source: str = MIGRATE_SOURCE,
) -> dict[str, Any]:
    """Preview, or with `apply` commit, the move of a policy-6 project to policy 7 in `normal` mode.

    `automated` is removed and `mode` becomes `normal`; turning automated off counts in `mode_counters`. No consent
    is carried: authorizations, receipts and pending states stay as they are. Apply is one journaled operation
    named `migrate_policy_seven`; `source` is `migrate-policy --confirm`, or `standing:<id>` under an opt-in.
    """
    try:
        return _migrate_policy_seven(project.resolve(), apply, expected_revision, confirm, source)
    except OSError as error:
        raise WorkspaceError(f"migrate-policy filesystem failure: {error}") from error


def _seven_plan(state: dict[str, Any]) -> dict[str, Any]:
    """What moving `state` to policy 7 changes, or the refusal: policy 6 only, and a closed project keeps its policy."""
    policy = delivery_rules(state).policy
    if policy != 6:
        raise WorkspaceError(f"migrate-policy --to 7 needs policy_version 6; this project is at policy {policy}")
    if state.get("status") in ("DONE", "CANCELLED"):
        raise WorkspaceError(f"a {state['status']} project keeps its policy")
    options = state.get("options")
    automated = isinstance(options, dict) and options.get("automated") is True
    return {"from_policy": 6, "to_policy": 7, "automated": automated, "mode": "normal", "consent": "none carried"}


def _seven_patch(state: dict[str, Any], automated: bool) -> dict[str, Any]:
    """Policy 7, `automated` deleted and `mode: normal`; a turned-off automated mode bumps its counter."""
    stored = isinstance(state.get("options"), dict)
    patch: dict[str, Any] = {
        "policy_version": 7, "options": {"automated": DELETE, "mode": "normal"} if stored else {"mode": "normal"},
    }
    if automated:
        off, reopens = mode_counter_values(state)
        patch["mode_counters"] = {"automated_off": off + 1, "reopens": reopens}
    return patch


def _migrate_policy_seven(
    project: Path, apply: bool, expected_revision: "int | None", confirm: "str | None", source: str
) -> dict[str, Any]:
    state = _load_state(project)
    words, revision = _apply_words(apply, expected_revision, confirm)
    if not apply:
        return {**_seven_plan(state), "applied": False, "revision": state["revision"]}
    operation_id = f"migrate-policy-r{revision}-7"

    def build(request: dict[str, Any], current: dict[str, Any]) -> Built:
        plan = _seven_plan(current)
        body = (
            f"kind: migrate-policy\nfrom: policy 6\nto: policy 7\nautomated: {plan['automated']} -> mode: normal\n"
            f"consent: none carried\nresponse: {words}\nsource: {source}"
        )
        documents = {"spec": _entry(snapshot(document_path(project, "spec"))[0], operation_id, body, decision=True)}
        return documents, _seven_patch(current, plan["automated"]), {**plan, "applied": True}

    fields = {"confirmation": {"source": source, "response": words}}
    return _journaled_write(project, "migrate_policy_seven", operation_id, revision, fields, build)


OPT_IN_KEYS = COMMON | {"options", "opt_in_text"}


def _opt_in_request(request: dict[str, Any]) -> "tuple[str, int]":
    """The prompt and the expected revision of a routed opt-in, after its refusals."""
    extra = sorted(set(request) - OPT_IN_KEYS)
    if extra:
        raise WorkspaceError(
            "an opt-in request takes only id, expected_revision, tokens, options and opt_in_text; remove "
            + ", ".join(extra)
        )
    if request.get("options") != LIGHTWEIGHT_ON:
        raise WorkspaceError('an opt-in request sets options exactly to {"mode": "lightweight"}')
    expected = request.get("expected_revision")
    if type(expected) is not int:
        raise WorkspaceError("an opt-in request needs expected_revision, the revision it was read at (an integer)")
    problems = marker_safe_errors(request.get("opt_in_text"))
    if problems:
        raise WorkspaceError(problems[0])
    return request["opt_in_text"], expected


def _migration_entry(journal: dict[str, Any], expected: int) -> str:
    """The text of the migration's own entry in the spec a journal holds; "" when the journal has another shape
    or no such entry. The entry runs from its marker to the next entry marker or `## ` heading."""
    node: object = journal
    for key in ("documents", "spec", "text"):
        node = node.get(key) if isinstance(node, dict) else None
    marker = f"<!-- research-entry: migrate-policy-r{expected}-7 -->"
    if not isinstance(node, str) or marker not in node:
        return ""
    entry = node.split(marker, 1)[1]
    stops = [entry.find(stop) for stop in ("<!-- research-entry: ", "\n## ")]
    return entry[: min((index for index in stops if index >= 0), default=len(entry))]


def _stale_second_prompt(project: Path, state: dict[str, Any], text: str, expected: int) -> None:
    """The migration of `expected` is journaled and the project is at policy 7: refuse a caller that is stale.

    A recorded `opt_in` means an opt-in finished (the same prompt while lightweight is on replays before this),
    whether another prompt or the same one after a turn-off. Without a record, only the prompt the migration was
    journaled with may finish it: another prompt would cite words the migration never carried.
    """
    if isinstance(state.get("opt_in"), dict):
        raise WorkspaceConflict(
            f"expected_revision must match current state: expected {expected}, found {state['revision']}"
        )
    entry = _migration_entry(load_json(journal_path(project, f"migrate-policy-r{expected}-7")), expected)
    # Format coupling: `_migrate_policy_seven` writes the words as `response: <words>` then `source: ` in the body
    # of this entry (`_apply_words` strips them), so the prompt is compared inside that entry and nowhere else.
    if f"\nresponse: {text.strip()}\nsource: " not in entry:
        raise WorkspaceConflict(
            f"the migration journaled for revision {expected} came from another prompt; send that prompt to "
            "finish the opt-in, or read the project again"
        )


def _migration_revision(migrated: dict[str, Any]) -> int:
    """The revision a migration result carries; a journal written by an older tool may lack it."""
    revision = migrated.get("revision")
    if type(revision) is not int:
        raise WorkspaceError(
            "the opt-in stopped: the migration to policy 7 returned no revision (its journal is from an older "
            "tool); read the project again and send the opt-in at its current revision"
        )
    return revision


def _opt_in_migration(project: Path, state: dict[str, Any], text: str, expected: int) -> int:
    """The revision the settings write expects: the migration's own result when the opt-in moved the project from
    policy 6 to 7 (now, or on an earlier try), else `expected`."""
    started = journal_path(project, f"migrate-policy-r{expected}-7").exists()
    if not started and state["revision"] != expected:
        raise WorkspaceConflict(
            f"expected_revision must match current state: expected {expected}, found {state['revision']}"
        )
    policy = delivery_rules(state).policy
    if not started and policy >= 7:
        return expected
    if not started and policy != 6:
        raise WorkspaceError(f"an opt-in needs policy_version 6 or later; this project is at policy {policy}")
    if started and policy == 7:
        _stale_second_prompt(project, state, text, expected)
    try:
        migrated = migrate_policy_seven(
            project, apply=True, expected_revision=expected, confirm=text,
            source=f"{STANDING_PREFIX}{next_opt_in_id(state)}",
        )
    except WorkspaceError as error:
        raise WorkspaceError(f"the opt-in stopped: the migration to policy 7 was refused: {error}") from error
    return _migration_revision(migrated)


def apply_opt_in(project: Path, request: dict[str, Any]) -> dict[str, Any]:
    """Turn lightweight on with the prompt that opted in: the one writer of `opt_in`.

    The same prompt again replays and writes nothing. A policy-6 project migrates to policy 7 first, with the
    prompt as its words; then a settings write records the mode, risk `standard` and the opt-in. Both writes are
    named from the caller's revision and the prompt, so a retry finishes what an earlier try started.
    """
    project = project.resolve()
    text, expected = _opt_in_request(request)
    state = _load_state(project)
    digest = text_sha256(text)
    stored = state.get("opt_in")
    if isinstance(stored, dict) and stored.get("sha256") == digest and project_mode(state) == "lightweight":
        return {"replayed": True, "opt_in": stored.get("id")}
    revision = _opt_in_migration(project, state, text, expected)
    result = _journaled_write(
        project, "settings", f"opt-in-r{expected}-{digest[:12]}", revision,
        {"options": LIGHTWEIGHT_ON, "opt_in_text": text},
        lambda built, current: _dispatch(project, "settings", built, current),
    )
    return {**result, "replayed": False}


def workflow(project: Path, action: str, request: dict[str, Any]) -> dict[str, Any]:
    """Dispatch a closed vocabulary of operations; never evaluate workspace instructions."""
    try:
        if action == "settings" and isinstance(request, dict) and "opt_in_text" in request:
            return apply_opt_in(project, request)
        before = _round_texts(project) if action == "round" else {}
        result = _workflow(project, action, request)
        if action == "confirm":
            result = {**result, "gate_words": _gate_words(_load_state(project))}
        # Computed at first application only: a journal replay returns the stored result without it.
        return {**result, **_round_warning(project, before)} if before else result
    except OSError as error:
        raise WorkspaceError(f"workflow filesystem failure: {error}") from error


def _variant_required(project: Path, action: str, request: Any) -> frozenset[str]:
    """The keys the request's own discriminator demands, so one refusal can name them with the rest.

    Only the unconditional part of a variant is enforced here: the operation code keeps the checks that
    read project state (an existing alpha line, a recorded entry) and raises their own message.
    """
    if isinstance(request, dict) and action == "confirm":
        wanted = CONFIRM_REQUIRED | CONFIRM_REQUIRED_BY.get(f"kind={request.get('kind')}", frozenset())
        # An alignment may carry the planning digest under its old name; the runtime accepts either.
        if "architecture_sha256" in request and "planning_sha256" in wanted:
            wanted = (wanted - {"planning_sha256"}) | {"architecture_sha256"}
        return wanted
    if action == "gates":
        operation = request.get("operation") if isinstance(request, dict) else None
        return GATES_REQUIRED | GATES_REQUIRED_BY.get(f"operation={operation}", frozenset())
    if action == "worker-event":
        return WORKER_EVENT_REQUIRED
    if action == "wait":
        return WAIT_REQUIRED
    if isinstance(request, dict) and action == "decide":
        by, kind = request.get("by"), request.get("kind")
        listed = isinstance(kind, str) and kind in DECISION_CHOICES
        row = DECIDE_REQUIRED_BY.get(f"by={by},kind={kind}" if listed else f"by={by}", frozenset())
        return DECIDE_REQUIRED | row
    if isinstance(request, dict) and action == "effect":
        return EFFECT_REQUIRED | EFFECT_REQUIRED_BY.get(f"operation={request.get('operation')}", frozenset())
    if not isinstance(request, dict) or action != "worktree":
        return frozenset()
    entry = None
    path = request.get("path")
    if isinstance(path, str) and Path(path).is_absolute():
        try:
            worktrees = _load_state(project).get("worktrees", [])
        except WorkspaceError:
            worktrees = []
        resolved = str(Path(path).resolve())
        entry = next((item for item in worktrees if item.get("path") == resolved), None)
    return required_for(request.get("operation"), request, entry)


def _adjusted_required(project: Path, action: str, request: Any, required: frozenset[str]) -> frozenset[str]:
    """`required` without the keys a policy-7-or-later form replaces: a `confirm` with `standing` sends no
    source or response, and `decide` at policy 7 or later has no assessor; `dangerous` needs all four of its
    keys."""
    if action == "confirm" and isinstance(request, dict) and "standing" in request:
        return required - NESTED_INPUTS["confirmation"][1]
    if action == "decide" and _stored_policy(project) >= 7:
        return required - {"assessor"}
    if action == "dangerous":
        return required | DANGEROUS_REQUIRED
    return required


def _stored_policy(project: Path) -> int:
    """The project's policy, or 0 when its state cannot be read (the write then refuses on its own)."""
    try:
        return delivery_rules(_load_state(project)).policy
    except WorkspaceError:
        return 0


def _nested_shapes(action: str, request: Any) -> "tuple[tuple[str, str], ...] | None":
    """The nested shapes to check: a confirmation without `standing` is checked against the stored shape."""
    shapes = ACTION_NESTED.get(action)
    confirmation = request.get("confirmation") if isinstance(request, dict) else None
    if shapes is None or (isinstance(confirmation, dict) and "standing" in confirmation):
        return shapes
    return tuple((key, "confirmation" if shape == "confirmation_input" else shape) for key, shape in shapes)


def _write_workflow(project: Path, action: str, request: dict[str, Any]) -> dict[str, Any]:
    """A write action: validate the request's shape, note it, and run the journaled operation."""
    required = WRITE_REQUIRED | _variant_required(project, action, request)
    required = _adjusted_required(project, action, request, frozenset(required))
    object_input(
        request,
        COMMON | FIELDS[action],
        required,
        where=f"workflow {action}",
        nested=_nested_shapes(action, request),
        nested_required=NESTED_REQUIRED.get(action, frozenset()),
        hints=KEY_HINTS if action == "worktree" else CONFIRM_HINTS if action == "confirm"
        else RETARGET_HINTS if action == "retarget" else None,
    )
    if action in TASK_NOTED_ACTIONS and isinstance(request.get("task"), str):
        note(task=request["task"])
    if action == "goldfish" and request.get("operation") in OPERATIONS:
        note(operation=request["operation"])
    after_guards = _retitle_reconcile if action == "reconcile" else None
    return run_operation(
        project, action, request, lambda state: _dispatch(project, action, request, state), after_guards
    )


def _resume_workflow(project: Path, action: str, request: dict[str, Any]) -> dict[str, Any]:
    """`resume` and `packet`: the bundle plus the unresolved workers, held attempts first."""
    schema_input(request, action)
    if action == "resume" and any(key in request for key in WORKER_KEYS):
        note(worker_packet=True)
    result = resume_bundle(project, request, action=action)
    worker_warnings: list[str] = []
    events = worker_events(project, worker_warnings)
    for event in events:
        silent = silent_minutes(event.get("recorded"))
        if silent is not None:
            event["silent_minutes"] = silent
    # Held attempts are always listed; the cap applies to the other items only.
    held = [event for event in events if "reason" in event]
    others = [event for event in events if "reason" not in event]
    result["unresolved_workers"] = [*held, *others[:20]]
    result["omitted_workers"] = max(0, len(others) - 20)
    if worker_warnings:
        result["durability_warnings"] = [*result.get("durability_warnings", []), *worker_warnings]
    return result


def _lookup_workflow(project: Path, action: str, request: dict[str, Any]) -> dict[str, Any]:
    """The verify, triage, read, impact, preview, fingerprint and recover actions."""
    if action == "verify":
        from workspace_checks import verify

        return verify(project, request)
    if action == "triage":
        from workspace_lessons import triage

        return triage(project, request)
    if action == "read":
        return selected_read(project, request)
    if action == "impact":
        return impact(project, request)
    if action == "preview":
        schema_input(request, "preview")
        return preview(project, request["patch"], request["expected_revision"])
    if action == "fingerprint":
        schema_input(request, "fingerprint")
        return {"fingerprints": fingerprint(project, request["references"])}
    # Only recover is left: the caller sends these seven actions and no other.
    schema_input(request, "recover")
    if "apply" in request and type(request["apply"]) is not bool:
        raise WorkspaceError("recover apply must be boolean")
    return recover_operation(project, request["id"], apply=request.get("apply", False))


def _gate_workflow(project: Path, action: str, request: dict[str, Any]) -> dict[str, Any]:
    """The gate-discover, gate-run, freshness and readiness actions, and the memory health read."""
    if action == "gate-discover":
        schema_input(request, action)
        return gates_discover(project)
    if action == "gate-run":
        result = gates_run(project, request)
        if "run" in result:
            note(run=result["run"])
        return result
    schema_input(request, action)
    if action == "freshness":
        return checkpoint_freshness(project)
    if action == "readiness":
        return readiness(project, request)
    # Every other action returned above, and the unknown ones were refused at the top.
    return memory_health(project.parent, _load_state(project)["title"])


def _workflow(project: Path, action: str, request: dict[str, Any]) -> dict[str, Any]:
    project = project.resolve()
    if action not in FIELDS and action not in READ_INPUTS:
        raise WorkspaceError(f"unknown workflow action: {action}")
    if action in FIELDS:
        return _write_workflow(project, action, request)
    if action in ("resume", "packet"):
        return _resume_workflow(project, action, request)
    if action in ("verify", "triage", "read", "impact", "preview", "fingerprint", "recover"):
        return _lookup_workflow(project, action, request)
    return _gate_workflow(project, action, request)

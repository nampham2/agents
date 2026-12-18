"""Small, revision-checked edits and bounded context for the sequential coordinator."""

from __future__ import annotations

import copy
import hashlib
import json
import re
from collections import Counter
from collections.abc import Iterable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from memory_search import memory_candidates, objective_text
from workspace_fields import CONSEQUENTIAL_KINDS, DECISION_CHOICES, MAX_EVIDENCE_ROUNDS
from workspace_lib import (
    CLOSURE_STEPS,
    DESIGN_DOCUMENT,
    LIGHTWEIGHT_PROJECT_FIELDS,
    MODE_PROJECT_FIELDS,
    SETTINGS_FIELDS,
    TASK_DURABLE_FIELDS,
    WorkspaceConflict,
    WorkspaceError,
    atomic_write_json,
    automated_enabled,
    commit_state,
    coordinator_enabled,
    delivery_rules,
    document_sha256,
    load_json,
    modes_enabled,
    now_iso,
    option_keys,
    planning_path,
    project_mode,
    read_text,
    stamp_transitions,
    tags_of,
    task_durable_enabled,
    task_packets_enabled,
    task_stamps_enabled,
    task_start_bases,
    validate_project,
    validate_v3_state,
    validate_v4_state,
)


def _load_state(project_dir: Path) -> dict[str, Any]:
    state = load_json(project_dir / "project.json")
    if state.get("schema_version") not in (3, 4):
        raise WorkspaceError("context/update require schema v3 or v4; inspect legacy state before migration")
    validator = validate_v4_state if state["schema_version"] == 4 else validate_v3_state
    report = validator(state, project_dir, check_files=False)
    if report.errors:
        raise WorkspaceError("invalid project state:\n- " + "\n- ".join(report.errors))
    return state


# The documents a guarded write names in its `tokens` field. Their tokens are whole-document SHA-256
# values, so a write guard needs no external hashing command to be answered.
TOKEN_DOCUMENTS = ("spec", "planning", "architecture", "reflection", "handoff", "memory-staging")
# The policy that hands out a token handle, and the store of the handles it recorded: one JSON file per
# handle under the project's `.operations/`, beside the journals and never read as one (its name is not
# an operation ID). A handle names hashes already in the project, so it is not a secret; it lives for
# the session that recorded it and stops resolving the moment one of its documents changes. The store
# is a cache: recording prunes a handle once it is stale or its session recorded a newer one, and a
# write that fails (a read-only checkout) just omits the handle.
TOKEN_HANDLE_POLICY = 8
TOKEN_HANDLE_NAME = re.compile(r"^th-[0-9a-f]{12}$")
TOKEN_HANDLE_DIR = ".operations/handles"


def document_token_path(project_dir: Path, name: str) -> Path:
    """Where one managed document lives, matching `document_path` in workspace_journal.py.

    `workspace_journal` imports this module, so the resolution cannot live there and be imported back.
    The two must agree, or `context` would hand out a token for a file the guard never reads.
    """
    if name == "planning":
        return planning_path(project_dir)
    if name == "architecture":
        return project_dir / DESIGN_DOCUMENT
    return project_dir / f"{name}.md"


def document_tokens(project_dir: Path) -> dict[str, str]:
    """Current token of each guarded document and of each existing task notes file.

    The write guards that ask for them get `missing` for a document that does not exist, which is
    the value a write that creates it supplies. The value equals `snapshot()` in
    workspace_journal.py, which compares it. Each task notes file on disk adds a `tasks/T0n` token,
    whatever the task's status; an absent file is omitted.
    """
    tokens: dict[str, str] = {}
    for name in TOKEN_DOCUMENTS:
        path = document_token_path(project_dir, name)
        tokens[name] = document_sha256(read_text(path, preserve_newlines=True)) if path.exists() else "missing"
    for path in sorted((project_dir / "tasks").glob("*.md")):
        tokens[f"tasks/{path.stem}"] = document_sha256(read_text(path, preserve_newlines=True))
    return tokens


def _session_identity() -> dict[str, str] | None:
    """The agent session this process runs in, from the host adapter, or None outside a host."""
    from workspace_context import session_observation  # function-local: it imports this module

    return session_observation()


def _session_key(observation: dict[str, str] | None) -> str:
    return "local" if observation is None else f"{observation['host']}:{observation['id']}"


def token_handle_path(project_dir: Path, handle: str) -> Path:
    """Resolve a handle name inside the project's handle store; a name is never a path."""
    if not isinstance(handle, str) or TOKEN_HANDLE_NAME.fullmatch(handle) is None:
        raise WorkspaceError(
            f"unknown token handle {handle!r}; run 'research-project context {project_dir}' for a fresh one"
        )
    return project_dir / TOKEN_HANDLE_DIR / f"{handle}.json"


def record_token_handle(project_dir: Path, tokens: dict[str, str]) -> str | None:
    """Record the current tokens under a session-scoped handle and return the handle.

    The handle is derived from the session and the token map, so reading the same documents twice
    reuses one file and any changed document yields a different handle. It names hashes already in
    the project; it never replaces the write guard's own before-hash comparison. None when the cache
    cannot be written, which changes only the convenience, not the guard.
    """
    observation = _session_identity()
    digest = hashlib.sha256(
        json.dumps({"session": _session_key(observation), "tokens": tokens}, sort_keys=True).encode("utf-8")
    ).hexdigest()
    handle = "th-" + digest[:12]
    path = token_handle_path(project_dir, handle)
    if not path.exists():
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_json(
                path, {"handle": handle, "session": observation, "tokens": tokens, "recorded": now_iso()}
            )
        except OSError:
            return None
    _prune_token_handles(path, tokens)
    return handle


def _prune_token_handles(path: Path, tokens: dict[str, str]) -> None:
    """Drop the stale handles: one whose documents changed can never resolve again."""
    for other in path.parent.glob("th-*.json"):
        if other == path:
            continue
        try:
            record = load_json(other)
        except (OSError, ValueError, WorkspaceError):
            # A damaged or vanished cache file must not break the read it was meant to speed up.
            continue
        if not isinstance(record, dict) or not isinstance(record.get("tokens"), dict):
            continue
        if any(tokens.get(name, "missing") != token for name, token in record["tokens"].items()):
            try:
                other.unlink()
            except OSError:
                continue


def resolve_token_handle(project_dir: Path, handle: str) -> dict[str, str]:
    """Expand a recorded handle to the tokens it names; refuse once a named document changed.

    The handle is a convenience at the guarded-write entry, not a guard of its own: the journal
    still compares each document's before-hash with the document.
    """
    path = token_handle_path(project_dir, handle)
    record = load_json(path) if path.exists() else None
    if not isinstance(record, dict) or not isinstance(record.get("tokens"), dict):
        raise WorkspaceError(
            f"unknown token handle {handle!r}; run 'research-project context {project_dir}' for a fresh one"
        )
    recorded_session = record.get("session")
    observation = _session_identity()
    if (
        isinstance(recorded_session, dict)
        and observation is not None
        and _session_key(recorded_session) != _session_key(observation)
    ):
        raise WorkspaceConflict(
            f"token handle {handle!r} belongs to another session; "
            f"run 'research-project context {project_dir}' in this session"
        )
    current = document_tokens(project_dir)
    for name, token in record["tokens"].items():
        if current.get(name, "missing") != token:
            raise WorkspaceConflict(
                f"token handle {handle!r} is stale: {name} changed since it was recorded; "
                f"run 'research-project context {project_dir}' for fresh tokens and a new handle"
            )
    return record["tokens"]


def _worker_context(
    project_dir: Path, state: dict[str, Any], task: dict[str, Any], packet: bool = False,
) -> dict[str, Any]:
    """Project one assignment without loading logs or unrelated tasks.

    This projection holds no specification text. With `packet` true (a worker view at policy 5) the caller
    adds the `packet` key, which carries the referenced sections and decisions, and the two texts that
    say what the coordinator still owes change with it.
    """
    by_id = {item["id"]: item for item in state["tasks"]}
    return {
        "role": "worker",
        "project": state["project"],
        "status": state["status"],
        "revision": state["revision"],
        "schema_version": state["schema_version"],
        "working_directory": state["working_directory"],
        "roots": {
            "target": state["working_directory"],
            "workspace": str(project_dir),
            "workspace_root": str(project_dir.parent),
        },
        "selected_task": task,
        "dependencies": [
            {key: by_id[task_id][key] for key in ("id", "name", "status", "outputs", "evidence", "receipts")}
            for task_id in task["depends_on"]
        ],
        "specification": {"root": "workspace", "path": "spec.md", "anchor": "Current specification"},
        "context_required": (
            "The packet carries the specification sections and decisions this task references, its acceptance "
            "and write scope. Coordinator still supplies input references and dependency findings it does "
            "not list. The packet does not grant authorization."
            if packet else
            "Coordinator must supply applicable specification constraints, user decisions, input references, "
            "and dependency findings. This projection does not select them or grant authorization."
        ),
        "execution_active": bool(
            state.get("execution", {}).get("coordinator_run") or state.get("execution", {}).get("attempts")
        ),
        "validation": (
            "references checked against the current spec.md; coordinator checks files, current authorization, "
            "and ownership before dispatch"
            if packet else
            "structure only; coordinator checks files, current authorization, and ownership before dispatch"
        ),
    }


def _context_options(limit: int, task_id: str | None, worker: bool, task_only: bool) -> None:
    """Refuse an unusable context request before any document is read."""
    if not 1 <= limit <= 20:
        raise WorkspaceError("context limit must be between 1 and 20")
    if worker and task_id is None:
        raise WorkspaceError("context --worker requires --task")
    if task_only and task_id is None:
        raise WorkspaceError("context --task-only requires --task")
    if task_only and worker:
        raise WorkspaceError("choose --task-only or --worker")


def _find_task(tasks: list[dict[str, Any]], task_id: str) -> dict[str, Any]:
    selected = next((task for task in tasks if task["id"] == task_id), None)
    if selected is None:
        raise WorkspaceError(f"unknown task: {task_id}")
    return selected


def _task_projection(
    project_dir: Path, state: dict[str, Any], selected: dict[str, Any], *, worker: bool, task_only: bool,
) -> dict[str, Any] | None:
    """The worker or task-only view of one task; None when the caller also wants the resume view."""
    if not (worker or task_only):
        return None
    with_packet = task_packets_enabled(state) and not task_only
    result = _worker_context(project_dir, state, selected, with_packet)
    if task_only:
        result["role"] = "coordinator"
    elif with_packet:
        from workspace_packets import build_packet  # function-local: it imports this module

        result["packet"] = build_packet(project_dir, state, selected)
    return result


def _current_spec(spec: str) -> str:
    """The specification without its decision history: old decisions need not be loaded to resume."""
    history = next(
        (pos for level, title, pos in _headings(spec) if level == 2 and title == "Decision history"), len(spec)
    )
    return spec[:history]


def _context_memory_candidates(
    project_dir: Path, state: dict[str, Any], spec: str,
) -> list[dict[str, Any]] | None:
    """At most three ranked topics, absent when the workspace root has no memory layer.

    Memory is consulted once per project here, without anyone remembering to search: bounded in
    bytes, and it can never make a project unresumable because the lookup swallows its own failures.
    """
    workspace_root = project_dir.parent
    if not (workspace_root / "memory").is_dir():
        return None
    return memory_candidates(workspace_root, title=state["title"], objective=objective_text(spec))


def _closure_hint(state: dict[str, Any]) -> str | None:
    """The closing advice when every task is finished in an executing or reviewing project."""
    tasks = state["tasks"]
    if not tasks or not all(task["status"] in ("DONE", "SKIPPED") for task in tasks):
        return None
    if state["status"] not in ("EXECUTING", "REVIEW"):
        return None
    review = state["review"]
    if review["required"] and review["status"] != "accepted":
        return (
            "every task is finished but a required delivery review is not accepted: save it with "
            "workflow review, then close with workflow finalize"
        )
    return "every task is finished: close the project with workflow finalize"


def _resume_context(project_dir: Path, state: dict[str, Any], *, limit: int) -> dict[str, Any]:
    """The bounded project view: active tasks first, then ready ones, the current spec and the token map."""
    tasks = state["tasks"]
    active = [task for task in tasks if task["status"] not in ("DONE", "SKIPPED")]
    ready = ready_task_ids(tasks)
    # Running and blocked work comes first; TODO ordering remains the plan's ordering.
    active.sort(key=lambda task: {"RUNNING": 0, "BLOCKED": 1, "TODO": 2}[task["status"]])
    summaries = [
        {
            "id": task["id"],
            "name": task["name"][:160],
            "status": task["status"],
            "effect": task["effect"]["kind"],
            "authorization": task["authorization"]["status"],
            "block_reason": (task["block_reason"] or "")[:300],
        }
        for task in active[:limit]
    ]
    spec_path = project_dir / "spec.md"
    spec = _current_spec(read_text(spec_path) if spec_path.exists() else "")
    tokens = document_tokens(project_dir)
    result: dict[str, Any] = {
        "project": state["project"],
        "title": state["title"][:200],
        "status": state["status"],
        "revision": state["revision"],
        "schema_version": state["schema_version"],
        "working_directory": state["working_directory"],
        # The one producer of the map: the view projects it unchanged, adding no token and dropping none.
        "tokens": tokens,
        "task_counts": dict(Counter(t["status"] for t in tasks)),
        "tasks": summaries,
        "omitted_active_tasks": max(0, len(active) - limit),
        "ready": ready[:limit],
        "omitted_ready_tasks": max(0, len(ready) - limit),
        "review": {key: state["review"][key] for key in ("required", "status", "cycle")},
        "execution_active": bool(
            state.get("execution", {}).get("coordinator_run") or state.get("execution", {}).get("attempts")
        ),
        "spec": spec[:6000],
        "spec_truncated": len(spec) > 6000,
        "validation": "structure only; run research-validate on resume and at closure",
    }
    candidates = _context_memory_candidates(project_dir, state, spec)
    if candidates is not None:
        result["memory_candidates"] = candidates
    if delivery_rules(state).policy >= TOKEN_HANDLE_POLICY:
        handle = record_token_handle(project_dir, tokens)
        if handle is not None:
            result["token_handle"] = handle
    hint = _closure_hint(state)
    if hint is not None:
        result["closure_hint"] = hint
    return result


def project_context(
    project_dir: Path, *, limit: int = 5, task_id: str | None = None, worker: bool = False,
    task_only: bool = False,
) -> dict[str, Any]:
    """Read one canonical snapshot; omit terminal history and cap the normal resume payload.

    Structural validation precedes traversal. This is a context view, not a substitute for file,
    evidence, or execution-journal validation. An explicitly selected task is returned in full.
    Worker mode omits the general resume view and returns only the task and direct dependency references.
    """
    _context_options(limit, task_id, worker, task_only)
    project_dir = project_dir.resolve()
    state = _load_state(project_dir)
    selected = _find_task(state["tasks"], task_id) if task_id is not None else None
    if selected is not None:
        projection = _task_projection(project_dir, state, selected, worker=worker, task_only=task_only)
        if projection is not None:
            return projection
    result = _resume_context(project_dir, state, limit=limit)
    if selected is not None:
        result["selected_task"] = selected
    return result


def validated_project_context(project_dir: Path, *, limit: int = 5) -> dict[str, Any]:
    """Return bounded resume context plus full project validation findings."""
    project_dir = project_dir.resolve()
    result = project_context(project_dir, limit=limit)
    report = validate_project(project_dir)
    after = _load_state(project_dir)
    if after["revision"] != result["revision"]:
        raise WorkspaceError("project changed while context was validated; reload context")
    documents: dict[str, Any] = {}
    for name in ("spec", "evidence", "reflection", "planning", "architecture", "handoff", "memory-staging"):
        path = document_token_path(project_dir, name)
        if path.exists():
            content = read_text(path, preserve_newlines=True)
            documents[name] = {
                "path": str(path),
                "exists": True,
                "sha256": document_sha256(content),
            }
        else:
            documents[name] = {"path": str(path), "exists": False, "sha256": "missing"}
    result.update({
        "roots": {
            "target": result["working_directory"],
            "workspace": str(project_dir),
            "workspace_root": str(project_dir.parent),
        },
        "documents": documents,
        "validation": {"valid": report.valid, "errors": report.errors, "warnings": report.warnings},
    })
    from workspace_context import handoff_banner

    banner = handoff_banner(project_dir, after)
    if banner:
        result["handoff_banner"] = banner
    return result


def _headings(text: str) -> list[tuple[int, str, int]]:
    """Return ATX headings outside fenced code, including their character offsets."""
    headings = []
    for offset, line, fenced in _fence_scan(text):
        if not fenced:
            heading = re.match(r"^ {0,3}(#{1,6})\s+(.+?)\s*#*\s*$", line)
            if heading:
                headings.append((len(heading[1]), heading[2], offset))
    return headings


def _fence_scan(text: str) -> "list[tuple[int, str, bool]]":
    """Each line with its character offset and whether it is a fence line or inside a fenced block.

    The one fence rule: a fence opens on three or more backticks or tildes and closes on the same
    character, at least as many, with nothing after it. An unclosed fence runs to the end of the text.
    """
    lines = []
    fence = ""
    offset = 0
    for line in text.splitlines(keepends=True):
        marker = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", line)
        fenced = bool(fence) or bool(marker)
        if fence:
            if marker and marker[1][0] == fence[0] and len(marker[1]) >= len(fence) and not marker[2].strip():
                fence = ""
        elif marker:
            fence = marker[1]
        lines.append((offset, line, fenced))
        offset += len(line)
    return lines


def read_project_text(
    project_dir: Path, document: str, *, section: str | None = None,
    task_id: str | None = None, step: str | None = None, offset: int = 0, max_chars: int = 4000,
) -> dict[str, Any]:
    """Page selected specification sections or actual evidence; never summarize the source."""
    if document not in ("spec", "evidence"):
        raise WorkspaceError("document must be spec or evidence")
    if offset < 0 or not 1 <= max_chars <= 20000:
        raise WorkspaceError("offset must be nonnegative; max-chars must be between 1 and 20000")
    if (document == "spec" and (task_id is not None or step is not None)) or (
        document == "evidence" and section is not None
    ) or (task_id is not None and step is not None):
        raise WorkspaceError("use --section for spec; --task or --step for evidence")
    project_dir = project_dir.resolve()
    state = _load_state(project_dir)
    if task_id is not None and not any(task["id"] == task_id for task in state["tasks"]):
        raise WorkspaceError(f"unknown task: {task_id}")
    if step is not None and step not in CLOSURE_STEPS:
        raise WorkspaceError(f"unknown closure step: {step}")
    path = project_dir / f"{document}.md"
    text = read_text(path)
    headings = _headings(text)
    if document == "spec":
        # Ordinary reads exclude decision history. It remains explicitly retrievable.
        history = next((pos for level, title, pos in headings if level == 2 and title == "Decision history"), len(text))
        if section != "Decision history":
            text = text[:history]
            headings = [heading for heading in headings if heading[2] < history]
        if section is not None:
            matches = [(level, pos) for level, title, pos in headings if title == section]
            if len(matches) != 1:
                raise WorkspaceError(f"section must match exactly one heading: {section}")
            level, start = matches[0]
            end = next((pos for depth, _, pos in headings if pos > start and depth <= level), len(text))
            text = text[start:end]
    elif task_id is not None or step is not None:
        owner = task_id if task_id is not None else step
        entries = [(title, pos) for level, title, pos in headings if level == 2]
        text = "".join(
            text[pos:entries[index + 1][1] if index + 1 < len(entries) else len(text)]
            for index, (title, pos) in enumerate(entries)
            if title == owner or title.startswith(f"{owner} — ")
        )
    if offset > len(text):
        raise WorkspaceError("offset is beyond the selected text; reload after source changes")
    end = min(len(text), offset + max_chars)
    return {
        "path": str(path), "revision": state["revision"], "text": text[offset:end],
        "total_chars": len(text), "offset": offset, "next_offset": end if end < len(text) else None,
        "truncated": offset > 0 or end < len(text),
    }


def _older_than(stamp: str | None, days: int) -> bool:
    """Whether `stamp` is more than `days` days ago; anything that cannot be judged counts as old.

    Used to find parked projects, so a record whose age is unknown must be listed, not hidden: the
    point of the filter is to show what nobody has looked at.
    """
    if stamp is None:
        return True
    try:
        moment = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return True
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - moment > timedelta(days=days)


def _matches_query(query: str, values: Iterable[str]) -> bool:
    """True when every whitespace-separated word of the query occurs somewhere in the row.

    One literal substring of the whole query never matched a multi-word objective. A query that was a
    substring of the row text still matches, because each of its words does.
    """
    haystack = " ".join(values).casefold()
    return all(word in haystack for word in query.casefold().split())


# The only reasons the coordinator may stop and wait after a task. A checkpoint that records a waiting,
# blocked or ready-for-handoff session names one of them; see references/stopping.md.
STOP_REASONS = ("user-decision", "authorization", "blocked", "context-pressure", "closure-step", "closed")


def ready_task_ids(tasks: list[dict[str, Any]]) -> list[str]:
    """Tasks that can start now: `TODO`, every dependency `DONE`, and no authorization still pending."""
    done = {task["id"] for task in tasks if task["status"] == "DONE"}
    return [
        task["id"]
        for task in tasks
        if task["status"] == "TODO"
        and set(task["depends_on"]) <= done
        and task["authorization"]["status"] in ("not_required", "explicit")
    ]


OFFER_NOTE = (
    "automated mode is not answered: ask the user once whether to turn it on, and for the two "
    "standing words; record the answer with 'workflow settings' (options.automated true or false)"
)
EXHAUSTED_DETAIL = (
    "automated decision exhausted after {rounds} evidence rounds: {items}; ask the user to choose "
    "and show them these options, then record the answer with 'workflow decide' and a confirmation"
)
TERMINAL = ("DONE", "SKIPPED")


def automated_offer(state: dict[str, Any]) -> bool:
    """Whether the automated-mode offer is pending: coordinator on, no stored `automated` answer, an agreed plan
    (status PLANNING, EXECUTING or REVIEW) and a task that is ready or RUNNING. Policy 6 only: policy 7 has no
    `automated` option, so nothing is offered."""
    stored = state.get("options")
    tasks = state["tasks"]
    return (
        coordinator_enabled(state)
        and "automated" in option_keys(state)
        and not (isinstance(stored, dict) and "automated" in stored)
        and state["status"] in ("PLANNING", "EXECUTING", "REVIEW")
        and (bool(ready_task_ids(tasks)) or any(task["status"] == "RUNNING" for task in tasks))
    )


def mode_counter_values(state: dict[str, Any]) -> tuple[int, int]:
    """`mode_counters` as (automated_off, reopens); absent or malformed reads as zero."""
    counters = state.get("mode_counters")
    counters = counters if isinstance(counters, dict) else {}
    values = [counters.get(key) for key in ("automated_off", "reopens")]
    off, reopens = (value if type(value) is int else 0 for value in values)
    return off, reopens


def _decision_records(state: dict[str, Any]) -> list[dict[str, Any]]:
    stored = state.get("automated_decisions")
    return [record for record in stored if isinstance(record, dict)] if isinstance(stored, list) else []


def _judged(record: dict[str, Any], key: str) -> Any:
    judged = record.get("judged")
    return judged.get(key) if isinstance(judged, dict) else None


def _pair(state: dict[str, Any], kind: str, subject: str) -> list[dict[str, Any]]:
    return [
        record for record in _decision_records(state) if (record.get("kind"), record.get("subject")) == (kind, subject)
    ]


def _window(state: dict[str, Any], kind: str, subject: str) -> list[dict[str, Any]]:
    """The records of the pair since `automated` was last turned off and, for the project, since the last reopen."""
    off, reopens = mode_counter_values(state)
    return [
        record for record in _pair(state, kind, subject)
        if record.get("automated_off") == off and (subject != "project" or _judged(record, "reopens") == reopens)
    ]


def _is_user(record: dict[str, Any]) -> bool:
    return record.get("proposer") == "user"


def _series(window: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The agent records of the window after its latest agent decision, or all of them."""
    agents = [record for record in window if not _is_user(record)]
    decided = [index for index, record in enumerate(agents) if record.get("outcome") == "decision"]
    return agents[decided[-1] + 1:] if decided else agents


def _task_by_id(state: dict[str, Any], task_id: Any) -> "dict[str, Any] | None":
    tasks = state.get("tasks")
    tasks = tasks if isinstance(tasks, list) else []
    return next((task for task in tasks if isinstance(task, dict) and task.get("id") == task_id), None)


def decision_valid(state: dict[str, Any], record: dict[str, Any]) -> bool:
    """Whether an agent decision still counts: the state it judged is unchanged."""
    if record.get("outcome") != "decision" or not isinstance(record.get("judged"), dict):
        return False
    if record.get("subject") == "project":
        tasks = state.get("tasks")
        return (
            isinstance(tasks, list) and len(tasks) == _judged(record, "task_count")
            and mode_counter_values(state)[1] == _judged(record, "reopens")
        )
    task = _task_by_id(state, record.get("subject"))
    return (
        task is not None and task.get("status") not in TERMINAL
        and task.get("assignment_counter") == _judged(record, "assignment_counter")
    )


def decision_state(state: dict[str, Any], kind: str, subject: str) -> tuple[str, "dict[str, Any] | None", int]:
    """(`open`, `rounds`, `exhausted` or `answered`; the standing answer or the last record of the series; the next
    round)."""
    window = _window(state, kind, subject)
    answers = [record for record in window if _is_user(record)]
    series = _series(window)
    last = series[-1] if series else None
    if answers:
        return "answered", answers[-1], len(series) + 1
    if last is None:
        return "open", None, 1
    if last.get("outcome") == "exhausted":
        return "exhausted", last, len(series) + 1
    return "rounds", last, len(series) + 1


def exhausted_pairs(state: dict[str, Any]) -> list[tuple[str, str]]:
    """Every pair whose state is `exhausted` and whose subject is not terminal, in the order of each pair's first
    record."""
    pairs: list[tuple[str, str]] = []
    for record in _decision_records(state):
        pair = (record.get("kind"), record.get("subject"))
        if pair in pairs or not all(isinstance(value, str) for value in pair):
            continue
        kind, subject = str(pair[0]), str(pair[1])
        task = _task_by_id(state, subject)
        if subject != "project" and (task is None or task.get("status") in TERMINAL):
            continue
        if decision_state(state, kind, subject)[0] == "exhausted":
            pairs.append((kind, subject))
    return pairs


def _quoted(options: Any) -> str:
    values = [f"'{option}'" for option in options] if isinstance(options, list) else []
    return values[0] if len(values) < 2 else ", ".join(values[:-1]) + " or " + values[-1]


def exhausted_detail(state: dict[str, Any], pairs: list[tuple[str, str]]) -> str:
    """The `user-decision` text of the exhausted pairs, each with the options of its last record."""
    items = "; ".join(
        f"{kind} for {subject}: {_quoted(_pair(state, kind, subject)[-1].get('options'))}" for kind, subject in pairs
    )
    return EXHAUSTED_DETAIL.format(rounds=MAX_EVIDENCE_ROUNDS, items=items)


def _gate_prefix(state: dict[str, Any]) -> str:
    """The refusal prefix of a decision gate: the mode that reads it."""
    if project_mode(state) == "lightweight":
        return "lightweight mode needs a valid decision: "
    return "automated mode needs a valid decision: "


def _gate_pair(state: dict[str, Any], kind: str, subject: str) -> list[dict[str, Any]]:
    """The records a gate reads: the window since the last turn-off at policy 7, the whole pair at policy 6."""
    return _window(state, kind, subject) if project_mode(state) == "lightweight" else _pair(state, kind, subject)


def decide_call(state: dict[str, Any], kind: str, subject: str, choice: str) -> str:
    """The exact `workflow decide` payload for `choice`, with the values only the agent can supply marked."""
    options = ", ".join(f'"{item}"' for item in DECISION_CHOICES.get(kind, (choice,)))
    revision = state.get("revision")
    shown = str(revision) if isinstance(revision, int) else "<from context>"
    assessor = ', "assessor": "<another agent>"' if kind in CONSEQUENTIAL_KINDS else ""
    return (
        "workflow decide - "
        '{"id": "<new operation id>", "expected_revision": ' + shown + ', "by": "agent", '
        '"kind": "' + kind + '", "subject": "' + subject + '", "choice": "' + choice + '", '
        '"options": [' + options + '], "evidence": ["<record id or project file>"], '
        '"confidence": <0 to 1>, "proposer": "<your name>"' + assessor + "}"
    )


def decision_gate(state: dict[str, Any], kind: str, subject: str, choice: str) -> "str | None":
    """None when the standing user answer, or else the pair's last agent record after the latest answer, is a valid
    decision for this choice; else the refusal text."""
    prefix = _gate_prefix(state)
    name, standing, _ = decision_state(state, kind, subject)
    if name == "answered":
        assert standing is not None
        if standing.get("choice") == choice:
            return None
        return prefix + f"the user's decision for {subject} chose '{standing.get('choice')}', not '{choice}'"
    if name == "exhausted":
        return (
            prefix + f"'{kind}' for {subject} is exhausted after {MAX_EVIDENCE_ROUNDS} evidence rounds; "
            "the user decides"
        )
    if name == "rounds":
        assert standing is not None
        return (
            prefix + f"'{kind}' for {subject} is at evidence round {standing.get('round')} of {MAX_EVIDENCE_ROUNDS}; "
            "collect evidence and record it again"
        )
    pair = _gate_pair(state, kind, subject)
    users = [index for index, record in enumerate(pair) if _is_user(record)]
    after = pair[users[-1] + 1:] if users else pair
    last = after[-1] if after else None
    if last is not None and last.get("outcome") == "decision":
        if not decision_valid(state, last):
            return (
                prefix + f"the '{kind}' decision for {subject} is stale, {subject} changed after it was recorded; "
                "record it again"
            )
        if last.get("choice") == choice:
            return None
        return prefix + f"the agent's decision for {subject} chose '{last.get('choice')}', not '{choice}'"
    return (
        prefix + f"no current '{kind}' decision for {subject}; record one with 'workflow decide' (choice '{choice}'); "
        f"the exact call: {decide_call(state, kind, subject, choice)}"
    )


def next_move(state: dict[str, Any]) -> dict[str, Any]:
    """What the coordinator does next, or the one listed reason it may stop.

    Derived from the records and advisory: it grants no authority. `continue` is a task id, `plan` or
    `finalize`; `stop_reason` is one of `STOP_REASONS`. Exactly one of the two is set. At policy 6 an
    exhausted automated decision stops for the user, and a pending automated-mode offer is a suffix of
    `move_detail`.
    """
    move = _base_move(state)
    if move["stop_reason"] == "closed" or not modes_enabled(state):
        return move
    pairs = exhausted_pairs(state) if automated_enabled(state) else []
    if pairs:
        detail = exhausted_detail(state, pairs)
        running = {task["id"] for task in state["tasks"] if task["status"] == "RUNNING"}
        if move["stop_reason"] is not None or move["continue"] in running:
            detail += "; " + move["move_detail"]
        return {"continue": None, "stop_reason": "user-decision", "move_detail": detail}
    if automated_offer(state):
        return {**move, "move_detail": move["move_detail"] + "; " + OFFER_NOTE}
    return move


def _aligning_move(state: dict[str, Any]) -> dict[str, Any]:
    """The ALIGNING advice: the user's agreement, or the standing consent that answers it in lightweight mode."""
    if project_mode(state) == "lightweight":
        record = state.get("opt_in")
        opt_in = record.get("id") if isinstance(record, dict) else None
        return {
            "continue": None, "stop_reason": "user-decision",
            "move_detail": (
                "lightweight mode: record the requirements, planning and alignment confirmations with "
                f"'workflow confirm' under the standing consent (opt-in {opt_in}), which answers the agreement; "
                "the move continues once they are recorded"
            ),
        }
    return {
        "continue": None, "stop_reason": "user-decision",
        "move_detail": "requirements and design need the user's agreement before planning",
    }


def _base_move(state: dict[str, Any]) -> dict[str, Any]:
    """The move from the task graph and the closure steps alone."""
    tasks = state["tasks"]
    status = state["status"]
    if status in ("DONE", "CANCELLED"):
        return {"continue": None, "stop_reason": "closed", "move_detail": f"the project is {status}"}
    if status == "ALIGNING":
        return _aligning_move(state)
    running = [task["id"] for task in tasks if task["status"] == "RUNNING"]
    if running:
        return {"continue": running[0], "stop_reason": None, "move_detail": f"{running[0]} is running; keep working it"}
    unfinished = [task for task in tasks if task["status"] not in ("DONE", "SKIPPED")]
    if not tasks:
        return {"continue": "plan", "stop_reason": None, "move_detail": "derive tasks from the agreed design"}
    if not unfinished:
        from workspace_delivery import closure_findings

        waiting = closure_findings(state) + [
            f"worktree {item['path']} needs the user's keep or remove decision"
            for item in state.get("worktrees", [])
            if item["kind"] != "none" and item["status"] == "active"
        ]
        review = state["review"]
        if review["required"] and review["status"] != "accepted":
            waiting.append("a required delivery review is not accepted")
        if waiting:
            return {"continue": None, "stop_reason": "closure-step", "move_detail": "; ".join(waiting)}
        return {"continue": "finalize", "stop_reason": None, "move_detail": "every task is finished: close it"}
    ready = ready_task_ids(tasks)
    if ready:
        return {"continue": ready[0], "stop_reason": None, "move_detail": f"{ready[0]} is ready: start it"}
    done = {task["id"] for task in tasks if task["status"] == "DONE"}
    unauthorized = [
        task["id"] for task in unfinished if task["status"] == "TODO" and set(task["depends_on"]) <= done
    ]
    if unauthorized:
        return {
            "continue": None, "stop_reason": "authorization",
            "move_detail": f"{', '.join(unauthorized)} needs the user's authorization for its effect",
        }
    return {
        "continue": None, "stop_reason": "blocked",
        "move_detail": "no task is ready: " + ", ".join(f"{task['id']} {task['status']}" for task in unfinished),
    }


def list_projects(
    workspace_root: Path, *, query: str = "", status: str | None = None, limit: int = 10, offset: int = 0,
    older_than_days: int | None = None,
) -> dict[str, Any]:
    """Bound discovery output without trusting the generated index or hiding unreadable records.

    Rows also carry `created` and `updated` for readable projects. They are strings on purpose, and
    kept out of the query match: the row handling slices and joins its values, and a search for text
    should not start matching dates. `older_than_days` keeps readable projects not updated for that
    long; unreadable and legacy rows are always listed, as they are for every other filter.
    """
    if not 1 <= limit <= 100 or offset < 0:
        raise WorkspaceError("limit must be between 1 and 100; offset must be nonnegative")
    if older_than_days is not None and older_than_days < 0:
        raise WorkspaceError("older-than-days must not be negative")
    rows: list[dict[str, Any]] = []
    try:
        for directory in sorted(workspace_root.resolve().iterdir(), reverse=True):
            if not directory.is_dir() or directory.name.startswith("."):
                continue
            times: dict[str, str] = {}
            # Kept apart from `row`: the row is joined for the query match and sliced to 500 characters,
            # and a list breaks both.
            extras: dict[str, Any] = {"tags": []}
            if (directory / "project.json").is_file():
                try:
                    state = load_json(directory / "project.json")
                    fields = ("project", "title", "status", "working_directory")
                    if any(not isinstance(state.get(key), str) or not state[key].strip() for key in fields):
                        raise WorkspaceError("missing or malformed discovery fields")
                    row = {key: state[key] for key in fields}
                    times = {key: state[key] for key in ("created", "updated") if isinstance(state.get(key), str)}
                    extras["tags"] = tags_of(state)
                    predecessor = state.get("predecessor")
                    if isinstance(predecessor, str) and predecessor.strip():
                        extras["predecessor"] = predecessor
                except WorkspaceError:
                    row = {"project": directory.name, "title": "Unreadable project.json", "status": "INVALID"}
            elif (directory / "00_meta.yaml").is_file() and (directory / "02_task_plan.md").is_file():
                row = {"project": directory.name, "title": "Legacy project; inspect files", "status": "LEGACY"}
            else:
                continue
            row["path"] = str(directory)
            if row["status"] not in ("INVALID", "LEGACY") and (
                (status is not None and row["status"] != status)
                or not _matches_query(query, row.values())
                or (older_than_days is not None and not _older_than(times.get("updated"), older_than_days))
            ):
                continue
            rows.append({
                **{key: value[:500] for key, value in row.items() if key != "path"}, **times, **extras,
                "path": row["path"],
                "truncated_fields": [key for key, value in row.items() if key != "path" and len(value) > 500],
            })
    except OSError as error:
        raise WorkspaceError(f"cannot list projects: {error}") from error
    return {"projects": rows[offset:offset + limit], "total": len(rows), "offset": offset,
            "next_offset": offset + limit if offset + limit < len(rows) else None}


class _Delete:
    """The marker an internal patch uses to remove a key: `_merge` pops it. It is never serialized, because the
    journal stores the candidate, not the patch; a copy of it is itself, so a deep-copied patch keeps it."""

    def __deepcopy__(self, memo: dict[int, Any]) -> "_Delete":
        return self

    def __copy__(self) -> "_Delete":
        return self


DELETE = _Delete()


def _merge(destination: dict[str, Any], changes: dict[str, Any]) -> None:
    """Merge objects, replace lists/scalars, preserve explicit nulls for validator checks; `DELETE` pops a key."""
    for key, value in changes.items():
        if value is DELETE:
            destination.pop(key, None)
        elif isinstance(value, dict) and isinstance(destination.get(key), dict):
            _merge(destination[key], value)
        else:
            destination[key] = copy.deepcopy(value)


def default_authorization(kind: Any) -> dict[str, Any]:
    """The authorization a new task of effect kind `kind` starts with: pending for an external or destructive one."""
    required = kind in ("destructive", "external")
    return {
        "required": required,
        "status": "pending" if required else "not_required",
        "scope": None,
        "source": None,
        "authorized_at": None,
    }


def _new_task(changes: dict[str, Any], durable: bool = False) -> dict[str, Any]:
    effect = changes.get("effect")
    if not isinstance(effect, dict) or effect.get("kind") not in ("none", "local_write", "destructive", "external"):
        raise WorkspaceError("new tasks need an explicit effect.kind: none, local_write, destructive, or external")
    task: dict[str, Any] = {
        "status": "TODO",
        "depends_on": [],
        "outputs": [],
        "evidence": [],
        "receipts": [],
        "skip_reason": None,
        "block_reason": None,
        "effect": {"description": None},
        "authorization": default_authorization(effect["kind"]),
    }
    _merge(task, changes)
    if durable:
        task.update(stamp_transitions(None, task))
    return task


def retitle_documents(
    project_dir: Path, title: str, *, names: Iterable[str] | None = None,
    locked: bool = False, lock_timeout: float = 5.0,
) -> dict[str, str]:
    """Write `title` as the first H1 of each named document, returning each changed document's token.

    This can run before a commit, while project.json still holds the old title. `locked` says the
    caller already holds `.project.lock`; the directory lock is not reentrant, so taking it again
    would time out. It delegates to `rerender_title` in workspace_documents, which owns the write.
    """
    from workspace_documents import TITLE_DOCUMENTS, rerender_title  # function-local: circular import

    return rerender_title(
        project_dir, title, names=TITLE_DOCUMENTS if names is None else names,
        locked=locked, lock_timeout=lock_timeout,
    )


def update_project(
    project_dir: Path,
    patch_path: Path,
    *,
    expected_revision: int,
    lock_timeout: float = 5.0,
    warnings: list[str] | None = None,
) -> dict[str, Any]:
    """Apply only named changes, then use the existing transaction and all its guards."""
    project_dir = project_dir.resolve()
    changes = load_json(patch_path)
    return update_project_data(
        project_dir,
        changes,
        expected_revision=expected_revision,
        lock_timeout=lock_timeout,
        warnings=warnings,
    )


def update_project_data(
    project_dir: Path,
    patch: dict[str, Any],
    *,
    expected_revision: int,
    lock_timeout: float = 5.0,
    warnings: list[str] | None = None,
) -> dict[str, Any]:
    """Apply a mapping patch without requiring the caller to create a temporary file.

    A `title` patch re-renders the H1 documents under the commit's own lock, before project.json is
    written, so a failed re-render leaves the state unchanged and the update retryable. The returned
    state carries the re-rendered documents' tokens under `title_documents`.
    """
    project_dir = project_dir.resolve()
    before = _load_state(project_dir)
    state = prepare_update(before, patch, warnings=warnings)
    changed: dict[str, str] = {}

    def retitle(current: dict[str, Any]) -> None:
        changed.update(retitle_documents(project_dir, state["title"], locked=True))

    committed = commit_state(
        project_dir, state, expected_revision=expected_revision, lock_timeout=lock_timeout,
        warnings=warnings, locked_guard=retitle if "title" in patch else None,
    )
    if "title" in patch:
        committed["title_documents"] = changed
    # A patch that starts a task is a start path too: at policy 8 it gets the same dispatch event
    # as `task start`, so the finish gate finds the attempt it expects.
    started = [
        task["id"] for task in committed["tasks"]
        if task.get("status") == "RUNNING"
        and next(
            (old for old in before["tasks"] if old.get("id") == task.get("id")), {"status": None}
        ).get("status") != "RUNNING"
    ]
    if started:
        from workspace_operations import record_dispatch_event  # function-local: it imports this module

        for task_id in started:
            record_dispatch_event(project_dir, task_id, committed)
    return committed


UPDATE_FIELDS = {"title", "status", "review", "cancellation_reason", "predecessor", "tasks"}
# Fields whose silent merge is reported: a patched name or effect that differs from the stored task.
REPORTED_MERGE_FIELDS = ("name", "effect")
# Fields only a verifying operation may patch: `update` must not be able to declare a worktree or
# move the target root without the Git observations the `worktree` action insists on.
INTERNAL_UPDATE_FIELDS = UPDATE_FIELDS | {
    "worktrees", "working_directory", "policy_version", "delivery_target", "gates", *SETTINGS_FIELDS,
    *MODE_PROJECT_FIELDS, *LIGHTWEIGHT_PROJECT_FIELDS,
}


def _merge_reported(task: dict[str, Any], change: dict[str, Any], warnings: list[str] | None) -> None:
    """Merge one task change, reporting a differing name or effect that the merge would apply silently."""
    before = {field: copy.deepcopy(task.get(field)) for field in REPORTED_MERGE_FIELDS}
    _merge(task, change)
    if warnings is None:
        return
    for field in REPORTED_MERGE_FIELDS:
        if field in change and task.get(field) != before[field]:
            warnings.append(
                f"task {task['id']} update changes {field} from {before[field]!r} to {task.get(field)!r}"
            )


def _validate_task_change(change: object) -> dict[str, Any]:
    """Refuse a task change that is malformed or writes a tool-managed field."""
    if not isinstance(change, dict) or not isinstance(change.get("id"), str) or not change["id"].strip():
        raise WorkspaceError("each task update needs a non-empty id")
    if set(TASK_DURABLE_FIELDS) & change.keys():
        raise WorkspaceError(
            "generation and counter are tool-managed: block_generation and assignment_counter cannot be set"
        )
    if "replan" in change:
        raise WorkspaceError("replan is written by task finish; it cannot be set")
    return change


def _merge_task_changes(
    changes: list[Any], state: dict[str, Any], *, durable: bool, warnings: list[str] | None,
) -> None:
    """Merge validated task changes by id, appending each new task, and report a differing name or effect."""
    by_id = {task["id"]: task for task in state["tasks"]}
    originals = copy.deepcopy(by_id)
    seen: set[str] = set()
    for change in changes:
        change = _validate_task_change(change)
        task_id = change["id"]
        if task_id in seen:
            raise WorkspaceError(f"duplicate task update: {task_id}")
        seen.add(task_id)
        if task_id in by_id:
            _merge_reported(by_id[task_id], change, warnings)
            started = (
                task_stamps_enabled(state)
                and by_id[task_id].get("status") == "RUNNING"
                and originals[task_id].get("status") != "RUNNING"
            )
            if started and "started_at" not in by_id[task_id]:
                # A patch that starts a task is a start: the stamp keeps the recorded base readable.
                by_id[task_id]["started_at"] = now_iso()
            if durable:
                by_id[task_id].update(stamp_transitions(originals[task_id], by_id[task_id]))
            if started:
                by_id[task_id]["start_bases"] = task_start_bases(state, by_id[task_id])
        else:
            state["tasks"].append(_new_task(change, durable))


def _drop_replaced_settings(state: dict[str, Any], changes: dict[str, Any]) -> None:
    """Drop the settings a patch replaces before it merges: a null leaves the field unset."""
    for key in SETTINGS_FIELDS[:2]:
        if key in changes:
            state.pop(key, None)


def _drop_none_settings(state: dict[str, Any]) -> None:
    """Remove the settings a patch unset, after the merge."""
    for key in SETTINGS_FIELDS:
        if key in state and state[key] is None:
            del state[key]


def prepare_update(
    current: dict[str, Any], patch: dict[str, Any], *, internal: bool = False,
    warnings: list[str] | None = None,
) -> dict[str, Any]:
    """Build a candidate without writing or mutating the caller's state.

    `warnings`, when given, receives a report of each patched task name or effect that differs from the
    stored task: the merge applies it, so the report is the only sign of the change.
    """
    state = copy.deepcopy(current)
    if not isinstance(patch, dict):
        raise WorkspaceError("update patch must be a JSON object")
    changes = copy.deepcopy(patch)
    unknown = changes.keys() - (INTERNAL_UPDATE_FIELDS if internal else UPDATE_FIELDS)
    if unknown:
        raise WorkspaceError("unsupported update fields: " + ", ".join(sorted(unknown)))
    task_changes = changes.pop("tasks", [])
    if not isinstance(task_changes, list):
        raise WorkspaceError("update tasks must be an array of objects with unique ids")
    # The candidate decides, so an internal patch that sets `policy_version` with tasks stamps for the new policy.
    candidate_policy = {**state, "policy_version": changes["policy_version"]} if "policy_version" in changes else state
    _merge_task_changes(
        task_changes, state, durable=task_durable_enabled(candidate_policy), warnings=warnings,
    )
    if internal:
        _drop_replaced_settings(state, changes)
    _merge(state, changes)
    if internal:
        _drop_none_settings(state)
    state["current_tasks"] = [task["id"] for task in state["tasks"] if task.get("status") == "RUNNING"]
    return state

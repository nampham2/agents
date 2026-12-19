"""Recoverable, named metadata operations; never replays commands or external effects."""

from __future__ import annotations

import copy
import json
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

from workspace_fields import NESTED_INPUTS, FieldErrors, field_errors
from workspace_lib import (
    DirectoryLock,
    WorkspaceConflict,
    WorkspaceError,
    _commit_state_locked,
    _rebuild_index_after_commit,
    atomic_write_json,
    atomic_write_text,
    blocked_replay_message,
    check_state_candidate,
    document_conflict_message,
    document_sha256,
    load_json,
    planning_path,
    read_text,
)
from workspace_session import _load_state, prepare_update, resolve_token_handle, retitle_documents

if TYPE_CHECKING:
    from collections.abc import Callable

    Built = tuple[dict[str, str], dict[str, Any] | None, dict[str, Any]]
    Builder = Callable[[dict[str, Any]], Built]
    AfterGuards = Callable[[Built], Built]

DOCUMENT = re.compile(
    r"^(spec|planning|architecture|reflection|handoff|memory-staging|tasks/[A-Za-z0-9_-]+|reviews/review_[0-9]+|reviews/goldfish_(?:[0-9]{2}|[1-9][0-9]{2,})|artifacts/report)$"
)
IDENTIFIER = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")


class OperationError(WorkspaceError):
    """Expose partial outcomes without claiming failed persistence succeeded."""

    def __init__(self, message: str, result: dict[str, Any]) -> None:
        super().__init__(message)
        self.result = result


def _group_messages(
    errors: FieldErrors, allowed: Any, required: Any, prefix: str, hints: dict[str, str] | None = None
) -> list[str]:
    """One sentence per kind of key error, in the order a caller fixes them: shape, unknown, missing."""
    if errors.not_object:
        return [f"{prefix}expected a JSON object, got {errors.not_object}"]
    groups = []
    if errors.unknown:
        groups.append(f"{prefix}unknown field(s) {errors.unknown}; allowed: {sorted(allowed)}")
    if errors.missing:
        said = "; ".join(dict.fromkeys(hints[key] for key in errors.missing if hints and key in hints))
        groups.append(
            f"{prefix}missing required field(s) {errors.missing}; required: {sorted(required)}"
            + (f" ({said})" if said else "")
        )
    return groups


def _nested_items(key: str, value: Any) -> list[tuple[str, Any]]:
    """The labelled objects behind one nested key; a list key names each item `key[i]`."""
    if key.endswith("[]"):
        base = key[:-2]
        if not isinstance(value, list):
            return [(base, value)]
        return [(f"{base}[{index}]", item) for index, item in enumerate(value)]
    return [(key, value)]


def object_input(
    value: Any,
    allowed: set[str] | frozenset[str],
    required: set[str] | frozenset[str] = frozenset(),
    where: str | None = None,
    nested: tuple[tuple[str, str], ...] | None = None,
    nested_required: frozenset[str] = frozenset(),
    hints: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Validate closed object fields before traversal, naming the field and the action that failed.

    `where` is the action or object being read (`workflow resume`). With `nested`, every nested
    object present in the request is checked too, whatever the top-level result, and one refusal
    names every group: unknown fields, missing fields, then each nested object by its label. Without
    it the first group found is the refusal, as before.
    """
    prefix = f"{where}: " if where else ""
    errors = field_errors(value, allowed, required)
    if nested is None:
        groups = _group_messages(errors, allowed, required, prefix)[:1]
    else:
        groups = _group_messages(errors, allowed, required, prefix, hints)
        if isinstance(value, dict):
            for key, shape in nested:
                base = key[:-2] if key.endswith("[]") else key
                if base not in value and base not in nested_required:
                    continue
                shape_allowed, shape_required = NESTED_INPUTS[shape]
                for label, item in _nested_items(key, value.get(base)):
                    found = field_errors(item, shape_allowed, shape_required)
                    groups += _group_messages(found, shape_allowed, shape_required, f"{label}: ")
    if groups:
        raise WorkspaceError("\n".join(groups))
    return value


def string_input(value: Any, field: str | None = None) -> str:
    """Require meaningful caller-authored text, naming the field when the caller knows it."""
    if not isinstance(value, str) or not value.strip():
        raise WorkspaceError(f"{field} must be non-empty text" if field else "expected non-empty text")
    return value


def list_input(value: Any, maximum: int = 50, field: str | None = None) -> list[Any]:
    """Bound request fanout, naming the field when the caller knows it."""
    if not isinstance(value, list) or len(value) > maximum:
        what = f"{field} must be" if field else "expected"
        raise WorkspaceError(f"{what} an array of at most {maximum} items")
    return value


# The input of every read-style workflow action: (allowed keys, required keys). One table, read by
# the modules that validate their own request and by `workflow <action> --schema`, so the help a
# caller sees cannot drift from what the action accepts. Write actions are derived from FIELDS in
# workspace_workflows; those are `COMMON` plus their own keys, with `id` and `expected_revision` required.
READ_INPUTS: dict[str, tuple[frozenset[str], frozenset[str]]] = {
    "resume": (frozenset({"task", "selections", "max_chars", "worker", "scope", "lessons"}), frozenset()),
    "packet": (frozenset({"task", "selections", "max_chars", "worker", "scope", "lessons"}), frozenset()),
    "read": (
        frozenset({"document", "section", "entry", "offset", "max_chars", "if_sha256"}),
        frozenset({"document"}),
    ),
    "verify": (
        frozenset({"id", "checks", "control", "continue_on_failure", "fingerprints"}),
        frozenset({"id", "checks"}),
    ),
    "triage": (
        frozenset({"id", "expected_revision", "tokens", "items"}),
        frozenset({"id", "expected_revision", "tokens", "items"}),
    ),
    "impact": (frozenset({"tasks", "paths"}), frozenset({"tasks"})),
    "preview": (frozenset({"patch", "expected_revision"}), frozenset({"patch", "expected_revision"})),
    "fingerprint": (frozenset({"references"}), frozenset({"references"})),
    "recover": (frozenset({"id", "apply"}), frozenset({"id"})),
    "freshness": (frozenset(), frozenset()),
    "readiness": (frozenset({"required_checks"}), frozenset()),
    "memory-health": (frozenset(), frozenset()),
    # The gate profile: `gate-discover` lists candidates and writes nothing; `gate-run` runs the approved gates for
    # a task outside the project lock (workspace_gates.py).
    "gate-discover": (frozenset(), frozenset()),
    "gate-run": (frozenset({"task", "scope"}), frozenset({"task"})),
}


def schema_input(value: Any, action: str) -> dict[str, Any]:
    """Validate a read-style action's request against its entry in `READ_INPUTS`."""
    allowed, required = READ_INPUTS[action]
    return object_input(value, allowed, required, where=f"workflow {action}")


def contained(root: Path, relative: str) -> Path:
    """Resolve a relative path without allowing symlink or traversal escapes."""
    relative = string_input(relative)
    path = Path(relative)
    if path.is_absolute() or ".." in path.parts:
        raise WorkspaceError("path must be relative without '..'")
    resolved = (root / path).resolve()
    if not resolved.is_relative_to(root.resolve()):
        raise WorkspaceError("path escapes its root")
    return resolved


def document_path(project: Path, name: str) -> Path:
    """Resolve only managed prose documents, never state or evidence logs."""
    if not isinstance(name, str) or not DOCUMENT.fullmatch(name):
        raise WorkspaceError(f"unsupported managed document: {name}")
    if name == "planning":
        return contained(project, planning_path(project).name)
    # The design document keeps the id it always had, but lives under artifacts/.
    return contained(project, ("artifacts/" + name if name == "architecture" else name) + ".md")


def snapshot(path: Path) -> tuple[str, str]:
    """Return contents and a conflict token, preserving original newline bytes."""
    if not path.exists():
        return "", "missing"
    text = read_text(path, preserve_newlines=True)
    return text, document_sha256(text)


def journal_path(project: Path, operation_id: str) -> Path:
    """Resolve a caller-selected retry identity."""
    if not isinstance(operation_id, str) or not IDENTIFIER.fullmatch(operation_id):
        raise WorkspaceError("operation ID must be lowercase letters, digits and hyphens, at most 64 characters")
    return contained(project, f".operations/{operation_id}.json")


def ensure_writable(state: dict[str, Any]) -> None:
    """Retain the legacy executor ownership refusal for all new writes."""
    execution = state.get("execution", {})
    if execution.get("coordinator_run") is not None or execution.get("attempts"):
        raise WorkspaceError("project execution is active; resolve legacy ownership first")


def _payload(state: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in state.items() if key not in ("revision", "updated")}


def _landed(project: Path, journal: dict[str, Any]) -> bool:
    candidate = journal.get("candidate")
    current = _load_state(project)
    return (
        isinstance(candidate, dict)
        and type(journal.get("expected_revision")) is int
        and current["revision"] == journal["expected_revision"] + 1
        and _payload(current) == _payload(candidate)
    )


def _validate_journal(journal: dict[str, Any]) -> None:
    """Refuse damaged journals rather than treating missing data as consent to replay."""
    required = {
        "kind",
        "id",
        "signature",
        "expected_revision",
        "documents",
        "candidate",
        "saved",
        "state_committed",
        "complete",
        "result",
        "after_commit",
    }
    object_input(journal, required | {"input_signature"}, required)
    # `input_signature` is optional: a journal written before it existed still recovers on its exact
    # signature, but can never be resumed by a tokens-only retry (its absence is a mismatch).
    journal_path(Path("."), journal["id"])
    if (
        journal["kind"] != "metadata"
        or type(journal["expected_revision"]) is not int
        or not isinstance(journal["documents"], dict)
        or not isinstance(journal["result"], dict)
        or not isinstance(journal["saved"], list)
        or not isinstance(journal["after_commit"], list)
        or type(journal["state_committed"]) is not bool
        or type(journal["complete"]) is not bool
        or ("input_signature" in journal and not isinstance(journal["input_signature"], str))
        or (journal["candidate"] is not None and not isinstance(journal["candidate"], dict))
    ):
        raise WorkspaceError("invalid metadata journal")
    for name, item in journal["documents"].items():
        document_path(Path("."), name)
        object_input(item, {"before", "text"}, {"before", "text"})
        string_input(item["before"])
        if not isinstance(item["text"], str):
            raise WorkspaceError("invalid journal document")
    if any(
        not isinstance(name, str) or name not in journal["documents"]
        for name in [*journal["saved"], *journal["after_commit"]]
    ):
        raise WorkspaceError("invalid journal document selection")


def _advance(project: Path, path: Path, journal: dict[str, Any]) -> dict[str, Any]:
    _validate_journal(journal)
    current = _load_state(project)
    ensure_writable(current)
    expected = journal["expected_revision"]
    candidate = journal["candidate"]
    landed = candidate is not None and current["revision"] == expected + 1 and _payload(current) == _payload(candidate)
    if journal["complete"]:
        return journal["result"]
    if current["revision"] != expected and not landed and not journal["state_committed"]:
        raise WorkspaceConflict("state changed during operation; inspect saved operation before recovery")
    if not landed and not journal["state_committed"]:
        # Preflight every token before writing any member of the batch.
        for name, item in journal["documents"].items():
            actual = snapshot(document_path(project, name))[1]
            if actual not in (item["before"], document_sha256(item["text"])):
                raise WorkspaceConflict(f"document changed during operation: {name}")
        for name, item in journal["documents"].items():
            if name in journal["after_commit"]:
                continue
            destination = document_path(project, name)
            if snapshot(destination)[1] != document_sha256(item["text"]):
                atomic_write_text(destination, item["text"])
            journal["saved"] = list(dict.fromkeys([*journal["saved"], name]))
            atomic_write_json(path, journal)
        if candidate is not None:
            _commit_state_locked(project, copy.deepcopy(candidate), expected, action=journal["result"].get("operation"))
            landed = True
    journal["state_committed"] = landed or journal["state_committed"]
    atomic_write_json(path, journal)
    for name in journal["after_commit"]:
        item = journal["documents"][name]
        destination = document_path(project, name)
        if snapshot(destination)[1] == document_sha256(item["text"]):
            journal["saved"] = list(dict.fromkeys([*journal["saved"], name]))
            continue
        if current["revision"] != expected + 1 and journal["state_committed"] and not landed:
            raise WorkspaceConflict("state advanced before final note recovery; reconcile continuation explicitly")
        if snapshot(destination)[1] not in (item["before"], document_sha256(item["text"])):
            raise WorkspaceConflict(f"post-commit document changed: {name}")
        atomic_write_text(destination, item["text"])
        journal["saved"] = list(dict.fromkeys([*journal["saved"], name]))
        atomic_write_json(path, journal)
    journal["result"].update(
        operation_id=journal["id"],
        revision=_load_state(project)["revision"],
        committed=journal["state_committed"],
        saved=journal["saved"],
        tokens={key: document_sha256(item["text"]) for key, item in journal["documents"].items()},
    )
    atomic_write_json(path, journal)
    return journal["result"]


def run_operation(
    project: Path,
    action: str,
    request: dict[str, Any],
    builder: Builder,
    after_guards: AfterGuards | None = None,
) -> dict[str, Any]:
    """Preflight and apply a named document/state operation with a durable retry journal."""
    path = journal_path(project, string_input(request.get("id")))
    ensure_writable(_load_state(project))
    path.parent.mkdir(exist_ok=True)
    with DirectoryLock(path.with_suffix(".lock")):
        return _run_operation(project, action, request, builder, after_guards)


def _run_operation(
    project: Path,
    action: str,
    request: dict[str, Any],
    builder: Builder,
    after_guards: AfterGuards | None = None,
) -> dict[str, Any]:
    project = project.resolve()
    operation_id = string_input(request.get("id"))
    path = journal_path(project, operation_id)
    signature = _signature(action, request)
    input_signature = _signature(action, {key: value for key, value in request.items() if key != "tokens"})
    journal: dict[str, Any] = {}
    try:
        with DirectoryLock(project / ".project.lock"):
            resumed = _resume_journal(project, path, signature, input_signature)
            if resumed is not None:
                journal = resumed
            else:
                prepared = _prepare_operation(
                    project, action, request, builder, path, operation_id, signature, input_signature, after_guards
                )
                if "replayed_documents" in prepared:
                    from workspace_invocations import note  # function-local: workspace_invocations imports us

                    note(replayed_documents=prepared["replayed_documents"])
                    return prepared
                journal = prepared
            result = _advance(project, path, journal)
        return _finish_operation(project, path, journal, result)
    except (OSError, WorkspaceError) as error:
        raise OperationError(str(error), _failure_result(project, action, operation_id, journal, str(error))) from error


def _signature(action: str, request: dict[str, Any]) -> str:
    """The hash that identifies one operation input; callers choose what the input includes."""
    return document_sha256(json.dumps({"action": action, "request": request}, sort_keys=True))


def _resume_journal(
    project: Path, path: Path, signature: str, input_signature: str
) -> dict[str, Any] | None:
    """The saved journal for this input, or None when the operation has not run yet.

    A retry that differs only in `tokens` resumes when the journal is complete or every journaled
    document still holds its recorded `before` hash: the tokens guard the documents, they do not
    identify the operation. Any other difference keeps the refusal.
    """
    if not path.exists():
        return None
    journal = load_json(path)
    if journal.get("kind") != "metadata":
        raise WorkspaceConflict("operation ID already used with different input")
    if journal.get("signature") == signature:
        return journal
    if journal.get("input_signature") != input_signature:
        raise WorkspaceConflict("operation ID already used with different input")
    if journal.get("complete") is True or _unchanged_documents(project, journal):
        return journal
    raise WorkspaceConflict("operation ID already used with different input")


def _unchanged_documents(project: Path, journal: dict[str, Any]) -> bool:
    """Whether every document the journal names still holds the `before` hash it recorded."""
    documents = journal.get("documents")
    if not isinstance(documents, dict):
        return False
    for name, item in documents.items():
        if not isinstance(item, dict) or not isinstance(item.get("before"), str):
            return False
        try:
            if snapshot(document_path(project, name))[1] != item["before"]:
                return False
        except WorkspaceError:
            return False
    return True


def _expand_token_handle(project: Path, request: dict[str, Any]) -> dict[str, Any]:
    """Expand a `tokens` value that names a recorded handle to the tokens it names.

    A mapping passes through unchanged. The handle resolves only while every document it names
    still holds its recorded hash, so an edit invalidates it before its tokens reach the guard;
    the journal's own before-hash comparison then runs unchanged.
    """
    tokens = request.get("tokens")
    if not isinstance(tokens, str):
        return request
    return {**request, "tokens": resolve_token_handle(project, tokens)}


def _prepare_operation(
    project: Path,
    action: str,
    request: dict[str, Any],
    builder: Builder,
    path: Path,
    operation_id: str,
    signature: str,
    input_signature: str,
    after_guards: AfterGuards | None,
) -> dict[str, Any]:
    """Preflight a new operation, run its post-guard hook, and journal it before any document is written."""
    request = _expand_token_handle(project, request)
    state = _load_state(project)
    ensure_writable(state)
    expected = request.get("expected_revision")
    if type(expected) is not int or expected != state["revision"]:
        raise WorkspaceConflict("expected_revision must match current state")
    documents, patch, result = builder(state)
    before, replayed = _checked_documents(project, documents, request.get("tokens", {}))
    candidate = _candidate(state, patch)
    if after_guards is not None:
        documents, patch, result = after_guards((documents, patch, result))
        # The hook may add, drop or replace a document: re-check every entry that is now journaled against
        # the request's tokens, so a hook-added document is guarded instead of raising KeyError on `before`.
        before, replayed = _checked_documents(project, documents, request.get("tokens", {}))
    if replayed:
        return _replay(project, action, operation_id, request, state, documents, before, replayed, candidate, result)
    candidate = _checked_candidate(project, action, state, expected, candidate, result)
    journal = {
        "kind": "metadata",
        "id": operation_id,
        "signature": signature,
        "input_signature": input_signature,
        "expected_revision": expected,
        "documents": {name: {"before": before[name], "text": text} for name, text in documents.items()},
        "candidate": candidate,
        "saved": [],
        "state_committed": False,
        "complete": False,
        "after_commit": result.pop("_after_commit", []),
        "result": {**result, "operation": action},
    }
    atomic_write_json(path, journal)
    return journal


def _checked_documents(
    project: Path, documents: dict[str, str], tokens: Any
) -> tuple[dict[str, str], dict[str, str]]:
    """Each journaled document's current token and the stale ones already holding their intended text.

    A stale supplied token is accepted only when the document already holds exactly the text this operation
    would write; every other mismatch is refused before anything is written.
    """
    if not isinstance(tokens, dict):
        raise WorkspaceError("tokens must be a document-to-hash object")
    before: dict[str, str] = {}
    replayed: dict[str, str] = {}
    for name, text in documents.items():
        current = snapshot(document_path(project, name))[1]
        supplied = tokens.get(name, "missing")
        if supplied == current:
            before[name] = current
        elif name in tokens and current == document_sha256(text):
            before[name] = current
            replayed[name] = current
        else:
            raise WorkspaceConflict(document_conflict_message(name, supplied, current, project))
    return before, replayed


def _candidate(state: dict[str, Any], patch: dict[str, Any] | None) -> dict[str, Any] | None:
    """The unvalidated candidate state, so a replay can be decided before the gate runs."""
    return None if patch is None else prepare_update(state, patch, internal=True)


def _replay(
    project: Path,
    action: str,
    operation_id: str,
    request: dict[str, Any],
    state: dict[str, Any],
    documents: dict[str, str],
    before: dict[str, str],
    replayed: dict[str, str],
    candidate: dict[str, Any] | None,
    result: dict[str, Any],
) -> dict[str, Any]:
    """Acknowledge a write that already landed, or refuse naming the document that still blocks it."""
    if all(before[name] == document_sha256(text) for name, text in documents.items()) and (
        candidate is None or _payload(candidate) == _payload(state)
    ):
        # Every journaled document already holds the operation's output and the state already holds its
        # patch: the write landed and only its acknowledgement was lost, so nothing is written again.
        # A document still short of its intended text (a fresh token that would be rewritten) blocks the
        # replay, because accepting it would skip that write.
        result.pop("_after_commit", None)
        result.pop("_briefing_title", None)
        return {
            **result,
            "operation": action,
            "operation_id": operation_id,
            "replayed_documents": sorted(replayed),
            # `before` already holds each document's token read in this call (I1): no extra read or hash.
            "tokens": dict(before),
        }
    raise _blocked_replay(project, request, documents, before, replayed)


def _blocked_replay(
    project: Path,
    request: dict[str, Any],
    documents: dict[str, str],
    before: dict[str, str],
    replayed: dict[str, str],
) -> WorkspaceConflict:
    """The conflict for the document that still needs its write, not one that already landed."""
    tokens = request.get("tokens", {})
    blocking = next((name for name, text in documents.items() if before[name] != document_sha256(text)), None)
    name = blocking if blocking is not None else next(iter(replayed))
    sent = tokens.get(name, "missing") if isinstance(tokens, dict) else "missing"
    if sent == before[name]:
        return WorkspaceConflict(blocked_replay_message(name, before[name], project))
    return WorkspaceConflict(document_conflict_message(name, sent, before[name], project))


def _checked_candidate(
    project: Path,
    action: str,
    state: dict[str, Any],
    expected: int,
    candidate: dict[str, Any] | None,
    result: dict[str, Any],
) -> dict[str, Any] | None:
    """The candidate state, validated and gated, or None when the operation changes no state."""
    if candidate is None:
        return None
    report = check_state_candidate(project, candidate, expected_revision=expected, check_files=False, action=action)
    if report.errors:
        raise WorkspaceError("; ".join(report.errors))
    from workspace_lib import transition_gate_errors

    # The commit paths run these gates too, but only after the documents are written; the
    # preflight refuses before anything is journaled.
    gated, gate_warnings = transition_gate_errors(project, state, candidate, action)
    if gated:
        raise WorkspaceError("; ".join(gated))
    if gate_warnings:
        result["warnings"] = gate_warnings
    return candidate


def _finish_operation(project: Path, path: Path, journal: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
    """Settle the journal after the advance: rebuild the index once, mark the operation complete, retitle the briefing.

    The briefing is retitled last, after the completed journal is persisted: a hook that wrote it earlier could
    leave a new H1 behind while the journal said nothing was saved. The journal's completeness is written before
    the retitle, and the retitle's own failure is reported beside it, never as an incomplete operation.
    """
    if journal["state_committed"] and not journal["complete"]:
        _rebuild_index_after_commit(project.parent, "operation state is committed", 5.0)
    journal["complete"] = True
    result["complete"] = True
    atomic_write_json(path, journal)
    title = result.pop("_briefing_title", None)
    if title is not None:
        _retitle_briefing(project, title, result)
    return result


def _retitle_briefing(project: Path, title: str, result: dict[str, Any]) -> None:
    """Retitle the briefing under the project lock, reporting a failure in `result` instead of raising it.

    The caller already wrote a complete journal, so an error here must not reach `_run_operation` as an
    incomplete operation. The directory lock is not reentrant: this holds it and tells `retitle_documents`
    so, and the operator retries the title with an `update` title patch.
    """
    try:
        with DirectoryLock(project / ".project.lock"):
            changed = retitle_documents(project, title, names=("briefing.md",), locked=True)
    except (OSError, WorkspaceError) as error:
        result["retitle_error"] = (
            f"briefing.md was not retitled: {error}; retry the title with an `update` title patch"
        )
        return
    if changed:
        result["title_documents"] = changed


def _failure_result(
    project: Path, action: str, operation_id: str, journal: dict[str, Any], message: str
) -> dict[str, Any]:
    """What a refused or interrupted operation did and did not persist, for its OperationError."""
    saved = _saved_names(project, journal)
    return {
        "operation": action,
        "operation_id": operation_id,
        "complete": False,
        "committed": _committed(project, journal),
        "saved": saved,
        "revision": _load_state(project)["revision"],
        "tokens": {name: snapshot(document_path(project, name))[1] for name in saved},
        "recovery": "inspect operation; retry the same ID/input or use recover; never replay commands",
        "error": message,
    }


def _committed(project: Path, journal: dict[str, Any]) -> bool:
    """Whether the state commit landed, read from the journal and, for a candidate, from the tree."""
    landed = journal.get("state_committed", False)
    if journal.get("candidate") is not None:
        landed = landed or _landed(project, journal)
    return landed


def _saved_names(project: Path, journal: dict[str, Any]) -> list[str]:
    """The documents the journal saved, plus any already holding their journaled text."""
    stored = journal.get("saved")
    saved = list(stored) if isinstance(stored, list) else []
    documents = journal.get("documents")
    if isinstance(documents, dict):
        for name, item in documents.items():
            if (
                isinstance(item, dict)
                and isinstance(item.get("text"), str)
                and DOCUMENT.fullmatch(name)
                and snapshot(document_path(project, name))[1] == document_sha256(item["text"])
                and name not in saved
            ):
                saved.append(name)
    return saved


def recover_operation(project: Path, operation_id: str, *, apply: bool = False) -> dict[str, Any]:
    """Inspect any saved operation; repair only metadata/index writes when explicitly requested."""
    project = project.resolve()
    path = journal_path(project, operation_id)
    with DirectoryLock(path.with_suffix(".lock")):
        return _recover_operation(project, path, apply=apply)


def _recover_operation(project: Path, path: Path, *, apply: bool) -> dict[str, Any]:
    journal = load_json(path)
    if not apply:
        return {key: journal.get(key) for key in ("kind", "id", "complete", "saved", "state_committed", "result")}
    if journal.get("kind") != "metadata":
        raise WorkspaceError("command/memory attempts require their own same-ID recovery; never generic replay")
    with DirectoryLock(project / ".project.lock"):
        result = _advance(project, path, journal)
    return _finish_operation(project, path, journal, result)

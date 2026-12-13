"""Retry-safe selected memory triage, preserving unresolved staging and promotion receipts."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from workspace_documents import _headings, _section_span
from workspace_fields import NESTED_INPUTS
from workspace_journal import (
    OperationError,
    document_path,
    ensure_writable,
    journal_path,
    list_input,
    object_input,
    run_operation,
    schema_input,
    snapshot,
    string_input,
)
from workspace_lib import (
    MEMORY_DIRECTORY,
    MEMORY_SLUG_PATTERN,
    DirectoryLock,
    MemoryIndexBudgetError,
    WorkspaceConflict,
    WorkspaceError,
    amend_memory_topic,
    atomic_write_json,
    document_conflict_message,
    document_sha256,
    load_json,
    memory_entry_digests,
    rebuild_index,
)
from workspace_session import _load_state


def _triage_items(request: dict[str, Any]) -> list[Any]:
    """The selected items, after the request-level bounds that fail before any journal is touched."""
    if len(request["id"]) > 45:
        raise WorkspaceError("triage ID must be at most 45 characters")
    items = list_input(request["items"], 20, "items")
    if not items:
        raise WorkspaceError("triage needs selected items")
    return items


def _validate_journal_promotions(promotions: list[Any]) -> None:
    for promotion in promotions:
        object_input(promotion, *NESTED_INPUTS["triage_promotion_journal"])
        for value in promotion.values():
            string_input(value)


def _validate_existing_journal(path: Path, signature: str, journal: dict[str, Any]) -> None:
    """Load a journal from an earlier attempt into `journal` and refuse one that is damaged."""
    journal.update(load_json(path))
    if journal.get("kind") != "memory" or journal.get("signature") != signature:
        raise WorkspaceError("operation ID already used with different input")
    object_input(
        journal,
        {
            "kind",
            "id",
            "signature",
            "complete",
            "documents",
            "promotions",
            "receipts",
            "items",
            "project",
            "result",
            "skipped_duplicates",
        },
        {"documents", "promotions", "receipts", "project"},
    )
    if not isinstance(journal["documents"], dict) or not isinstance(journal["project"], str):
        raise WorkspaceError("damaged memory journal")
    for name, body in journal["documents"].items():
        if name not in ("memory-staging", "reflection") or not isinstance(body, str):
            raise WorkspaceError("damaged memory document plan")
    promotions = list_input(journal["promotions"], 20)
    list_input(journal["receipts"], len(promotions))
    _validate_journal_promotions(promotions)


def _plan_promotion(
    project: Path,
    request: dict[str, Any],
    state: dict[str, Any],
    item: dict[str, Any],
    index: int,
    digests: dict[str, dict[str, str]],
    skipped: list[dict[str, str]],
    promotions: list[dict[str, Any]],
) -> None:
    """Plan one promote item: a duplicate is skipped, a new body gets a durable entry id."""
    promotion = object_input(item.get("promotion"), *NESTED_INPUTS["triage_promotion"])
    for value in promotion.values():
        string_input(value)
    topic = promotion["topic"]
    if topic not in digests:
        topic_file = project.parent / MEMORY_DIRECTORY / f"{topic}.md"
        if not MEMORY_SLUG_PATTERN.match(topic):
            raise WorkspaceError(f"topic slug must be lowercase-hyphenated: {topic!r}")
        digests[topic] = memory_entry_digests(topic_file.read_text(encoding="utf-8")) if topic_file.is_file() else {}
    digest = document_sha256(promotion["body"])
    if digest in digests[topic]:
        skipped.append({"section": item["section"], "topic": topic, "matched": digests[topic][digest]})
    else:
        digests[topic][digest] = f"item {index + 1}"
        promotions.append({**promotion, "entry_id": f"{state['project']}-{request['id']}-{index}"})


def _plan_triage_item(
    project: Path,
    request: dict[str, Any],
    state: dict[str, Any],
    staging: str,
    item: dict[str, Any],
    index: int,
    spans: list[tuple[int, int, str]],
    promotions: list[dict[str, Any]],
    skipped: list[dict[str, str]],
    digests: dict[str, dict[str, str]],
    seen: set[str],
    reflection: str,
) -> str:
    """Plan one selected item, returning the reflection text with any lesson appended."""
    object_input(item, *NESTED_INPUTS["triage_item"])
    section = string_input(item["section"], "section")
    reason = string_input(item["reason"], "reason")
    if section in seen:
        raise WorkspaceError("duplicate staged selection")
    seen.add(section)
    level, start, _, end = _section_span(staging, section)
    if level != 2 or any(depth > 2 for depth, _, _ in _headings(staging[start:end])):
        raise WorkspaceError("staged items must be independent level-two sections")
    disposition = item["disposition"]
    if disposition not in ("promote", "reflection", "discard"):
        raise WorkspaceError("triage disposition must be promote, reflection or discard")
    if disposition == "promote":
        _plan_promotion(project, request, state, item, index, digests, skipped, promotions)
    elif "promotion" in item:
        raise WorkspaceError("promotion details require promote disposition")
    if disposition == "reflection":
        reflection += f"\n## Lesson: {section}\n\n{reason}\n\n{staging[start:end]}\n"
    spans.append((start, end, ""))
    return reflection


def _write_new_journal(
    project: Path,
    request: dict[str, Any],
    path: Path,
    items: list[Any],
    signature: str,
    journal: dict[str, Any],
) -> None:
    """Plan a first attempt from the staging document and record it, incomplete, in `journal`."""
    with DirectoryLock(project / ".project.lock"):
        state = _load_state(project)
        ensure_writable(state)
        if type(request["expected_revision"]) is not int or request["expected_revision"] != state["revision"]:
            raise WorkspaceError("revision conflict")
        tokens = object_input(request["tokens"], {"memory-staging", "reflection"})
        staging, token = snapshot(document_path(project, "memory-staging"))
        reflection, reflection_token = snapshot(document_path(project, "reflection"))
        supplied_staging = tokens.get("memory-staging", "missing")
        if supplied_staging != token:
            raise WorkspaceConflict(document_conflict_message("memory-staging", supplied_staging, token, project))
        spans: list[tuple[int, int, str]] = []
        promotions: list[dict[str, Any]] = []
        skipped: list[dict[str, str]] = []
        digests: dict[str, dict[str, str]] = {}
        seen: set[str] = set()
        for index, item in enumerate(items):
            reflection = _plan_triage_item(
                project, request, state, staging, item, index, spans, promotions, skipped, digests, seen, reflection
            )
        for start, end, replacement in sorted(spans, reverse=True):
            staging = staging[:start] + replacement + staging[end:]
        staging += "\n<!-- Resolved lesson records: .operations/" + request["id"] + ".json -->\n"
        documents = {"memory-staging": staging}
        if any(item["disposition"] == "reflection" for item in items):
            supplied_reflection = tokens.get("reflection", "missing")
            if supplied_reflection != reflection_token:
                raise WorkspaceConflict(
                    document_conflict_message("reflection", supplied_reflection, reflection_token, project)
                )
            documents["reflection"] = reflection
        journal.update(
            {
                "kind": "memory",
                "id": request["id"],
                "signature": signature,
                "complete": False,
                "documents": documents,
                "promotions": promotions,
                "receipts": [],
                "items": items,
                "project": state["project"],
                "skipped_duplicates": skipped,
            }
        )
        atomic_write_json(path, journal)


def _replay_promotions(project: Path, path: Path, journal: dict[str, Any]) -> list[dict[str, str]]:
    """Promote unreceipted entries in order, stopping at the first index-budget refusal."""
    for promotion in journal["promotions"][len(journal["receipts"]) :]:
        fields: dict[str, Any] = {key: value for key, value in promotion.items() if key != "topic"}
        try:
            destination = amend_memory_topic(project.parent, promotion["topic"], sources=[journal["project"]], **fields)
        except MemoryIndexBudgetError as error:
            # Stop at the first refusal: the journal stays incomplete, so the next replay retries
            # this same entry once the index has headroom.
            return [{"entry_id": promotion["entry_id"], "topic": promotion["topic"], "reason": str(error)}]
        journal["receipts"].append(
            {"path": str(destination), "sha256": snapshot(destination)[1], "entry_id": promotion["entry_id"]}
        )
        atomic_write_json(path, journal)
    return []


def _record_triage(project: Path, request: dict[str, Any], path: Path, journal: dict[str, Any]) -> dict[str, Any]:
    """Commit the resolved staging document and mark the journal complete."""
    local = {
        "id": request["id"] + "-local",
        "expected_revision": request["expected_revision"],
        "tokens": request["tokens"],
    }
    result = run_operation(
        project,
        "triage-record",
        local,
        lambda state: (journal["documents"], None, {"receipts": journal["receipts"]}),
    )
    rebuild_index(project.parent)
    journal["complete"] = True
    journal["result"] = result
    atomic_write_json(path, journal)
    return result


def triage(project: Path, request: dict[str, Any]) -> dict[str, Any]:
    """Promote selected items before marking them resolved; retries deduplicate by durable identity."""
    schema_input(request, "triage")
    path = journal_path(project, request["id"])
    items = _triage_items(request)
    signature = document_sha256(json.dumps(request, sort_keys=True))
    journal: dict[str, Any] = {}
    try:
        ensure_writable(_load_state(project))
        path.parent.mkdir(exist_ok=True)
        with DirectoryLock(path.with_suffix(".lock")):
            if path.exists():
                _validate_existing_journal(path, signature, journal)
            else:
                _write_new_journal(project, request, path, items, signature, journal)
            skipped = _replay_promotions(project, path, journal)
            if skipped:
                return {
                    "operation_id": request["id"],
                    "complete": False,
                    "receipts": journal["receipts"],
                    "skipped": skipped,
                }
            result = _record_triage(project, request, path, journal)
            return {
                **result,
                "operation_id": request["id"],
                "complete": True,
                "skipped_duplicates": journal.get("skipped_duplicates", []),
            }
    except (OSError, WorkspaceError) as error:
        raise OperationError(
            str(error),
            {
                "operation_id": request["id"],
                "complete": False,
                "receipts": journal.get("receipts", []),
                "error": str(error),
                "recovery": "retry identical triage ID/input; promotions deduplicate; unresolved staging is retained",
            },
        ) from error

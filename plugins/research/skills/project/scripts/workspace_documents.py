"""Guarded reads and deterministic edits for project-owned Markdown documents."""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from workspace_lib import (
    DESIGN_DOCUMENT,
    MEMORY_STAGING_FILENAME,
    MEMORY_STAGING_PLACEHOLDER,
    MEMORY_STAGING_SKELETON,
    SPEC_CANONICAL_SECTIONS,
    DirectoryLock,
    WorkspaceConflict,
    WorkspaceError,
    atomic_write_text,
    document_conflict_message,
    document_sha256,
    is_legacy_planning_layout,
    load_json,
    now_iso,
    planning_path,
    read_text,
    stale_confirmations,
    task_packets_enabled,
)
from workspace_session import _fence_scan, _headings, _load_state

# Documents replaced whole under the content-token guard, as opposed to `spec`, which is edited by
# section, and `notes`, which are append-only.
WHOLE_DOCUMENTS = ("reflection", "planning", "architecture", "handoff")
# What a project that still keeps its agreement in a root `architecture.md` is told when it names the
# design document: the old habit would otherwise write into, or read as missing, the wrong file.
LEGACY_PLANNING_HINT = (
    "this project keeps its agreement in a root architecture.md, which is the planning document; "
    "use the document id planning. The design document is " + DESIGN_DOCUMENT
)
FRICTION_FILENAME = "friction.md"
# What the tool or the skill cost the agent, in a fixed vocabulary so a retro can count it across
# projects. A finding is about the work; a friction entry is about the tool.
FRICTION_KINDS = (
    "unclear-instruction", "missing-information", "gate-refusal", "wasted-command", "reference-not-useful",
    "user-correction", "tool-defect",
)
FRICTION_POINTER_CHARS = 200
FRICTION_HEADER = "# Friction\n"
FRICTION_FIELD_PATTERN = re.compile(r"^(?P<name>Kind|Pointer): (?P<value>.*)$")
ENTRY_HEADING_PATTERN = re.compile(r"^### (?P<at>\S+) — (?P<id>[a-z0-9][a-z0-9-]{0,63})$", re.MULTILINE)

ENTRY_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
ENTRY_MARKER_PATTERN = re.compile(r"^<!-- research-entry: (?P<id>[a-z0-9][a-z0-9-]{0,63}) -->$", re.MULTILINE)
ENTRY_BODY_PATTERN = re.compile(r"^<!-- research-body-sha256: (?P<digest>[0-9a-f]{64}) -->$", re.MULTILINE)


def _managed_path(project_dir: Path, document: str, task_id: str | None = None) -> Path:
    project_dir = project_dir.resolve()
    if document == "spec":
        path = project_dir / "spec.md"
    elif document == "reflection":
        path = project_dir / "reflection.md"
    elif document == "planning":
        path = planning_path(project_dir)
    elif document == "architecture":
        path = project_dir / DESIGN_DOCUMENT
    elif document == "handoff":
        path = project_dir / "handoff.md"
    elif document == "friction":
        path = project_dir / FRICTION_FILENAME
    elif document == "notes":
        if task_id is None or not ENTRY_ID_PATTERN.fullmatch(task_id.lower()):
            raise WorkspaceError("notes require a safe task ID")
        state = _load_state(project_dir)
        if not any(task["id"] == task_id for task in state["tasks"]):
            raise WorkspaceError(f"unknown task: {task_id}")
        path = project_dir / "tasks" / f"{task_id}.md"
    else:
        raise WorkspaceError("document must be spec, reflection, planning, architecture, handoff, friction, or notes")
    try:
        path.resolve(strict=False).relative_to(project_dir)
    except (OSError, ValueError) as error:
        raise WorkspaceError(f"managed document escapes the project: {path}") from error
    return path


def document_snapshot(
    project_dir: Path,
    document: str,
    *,
    task_id: str | None = None,
    outline: bool = False,
    offset: int = 0,
    max_chars: int = 4000,
) -> dict[str, Any]:
    """Read a bounded managed document and return its whole-document content token."""
    if offset < 0 or not 1 <= max_chars <= 20000:
        raise WorkspaceError("offset must be nonnegative; max-chars must be between 1 and 20000")
    project_dir = project_dir.resolve()
    state = _load_state(project_dir)
    path = _managed_path(project_dir, document, task_id)
    if not path.exists():
        missing = {
            "path": str(path), "revision": state["revision"], "exists": False, "document_sha256": "missing",
            "text": "", "total_chars": 0, "offset": 0, "next_offset": None, "truncated": False,
        }
        if document == "architecture" and is_legacy_planning_layout(project_dir):
            missing["hint"] = LEGACY_PLANNING_HINT
        return missing
    text = read_text(path, preserve_newlines=True)
    if outline:
        rows = [{"level": level, "title": title} for level, title, _ in _headings(text)]
        return {
            "path": str(path), "revision": state["revision"], "exists": True,
            "document_sha256": document_sha256(text), "headings": rows,
        }
    if offset > len(text):
        raise WorkspaceError("offset is beyond the document; reload after source changes")
    end = min(len(text), offset + max_chars)
    return {
        "path": str(path), "revision": state["revision"], "exists": True,
        "document_sha256": document_sha256(text), "text": text[offset:end], "total_chars": len(text),
        "offset": offset, "next_offset": end if end < len(text) else None,
        "truncated": offset > 0 or end < len(text),
    }


def _line_end(text: str, offset: int) -> int:
    newline = text.find("\n", offset)
    return len(text) if newline < 0 else newline + 1


def _section_span(text: str, heading: str) -> tuple[int, int, int, int]:
    headings = _headings(text)
    matches = [(index, level, offset) for index, (level, title, offset) in enumerate(headings) if title == heading]
    if len(matches) != 1:
        available = ", ".join(title for _, title, _ in headings) or "(none)"
        raise WorkspaceError(f"section must match exactly one heading: {heading}; available: {available}")
    index, level, start = matches[0]
    body_start = _line_end(text, start)
    end = next((pos for depth, _, pos in headings[index + 1 :] if depth <= level), len(text))
    return level, start, body_start, end


def _newline(text: str) -> str:
    return "\r\n" if "\r\n" in text else "\n"


def _normal_body(body: str, newline: str) -> str:
    body = body.replace("\r\n", "\n").replace("\r", "\n").strip("\n")
    return body.replace("\n", newline) + newline + newline


def _check_body_headings(body: str, selected_level: int) -> None:
    invalid = [title for level, title, _ in _headings(body) if level <= selected_level]
    if invalid:
        raise WorkspaceError("replacement body contains a heading at or above the selected level: " + invalid[0])


def _replace_sections(text: str, sections: dict[str, str]) -> str:
    if not sections:
        raise WorkspaceError("sections mapping must not be empty")
    newline = _newline(text)
    outline = _headings(text)
    # The H1 is the project title, which `update title` re-renders; selecting it as a section would
    # replace the whole document under the title's name.
    titles = {name for level, name, _ in outline if level == 1}
    title = next((heading for heading in sections if heading in titles), None)
    if title is not None:
        raise WorkspaceError(f"section '{title}' is the document's title; change it with update title")
    canonical = [name for name, _ in SPEC_CANONICAL_SECTIONS]
    headings = {name for _, name, _ in outline}
    if set(sections) == set(canonical) and not set(canonical) <= headings:
        level, _, body_start, end = _section_span(text, "Current specification")
        if level != 2:
            raise WorkspaceError("Current specification must be a level-two heading")
        rendered = "".join(
            f"### {heading}{newline}{newline}{_normal_body(sections[heading], newline)}" for heading in canonical
        )
        return text[:body_start] + newline + rendered + text[end:]
    spans: list[tuple[int, int, str]] = []
    for heading, body in sections.items():
        level, _, body_start, end = _section_span(text, heading)
        _check_body_headings(body, level)
        spans.append((body_start, end, _normal_body(body, newline)))
    spans.sort()
    for index in range(len(spans) - 1):
        _, left_end, _ = spans[index]
        right_start, _, _ = spans[index + 1]
        if right_start < left_end:
            raise WorkspaceError("section replacements overlap; select only parent or child headings")
    result = text
    for start, end, replacement in reversed(spans):
        result = result[:start] + replacement + result[end:]
    return result


def _retitled(text: str, title: str) -> str:
    """The document text with its first level-1 line naming `title`, or that line inserted first.

    A briefing heading keeps its ` \u2014 briefing` suffix. A document with no level-1 line gains one.
    """
    newline = _newline(text)
    first = next(((heading, offset) for level, heading, offset in _headings(text) if level == 1), None)
    if first is None:
        return f"# {title}{newline}{text}"
    heading, offset = first
    end = _line_end(text, offset)
    line = text[offset:end]
    ending = line[len(line.rstrip("\r\n")):]
    suffix = " \u2014 briefing" if heading.endswith("\u2014 briefing") else ""
    return text[:offset] + f"# {title}{suffix}{ending}" + text[end:]


TITLE_DOCUMENTS = ("spec.md", "briefing.md")


def rerender_title(
    project_dir: Path,
    title: str | None = None,
    *,
    names: Iterable[str] = TITLE_DOCUMENTS,
    locked: bool = False,
    lock_timeout: float = 5.0,
) -> dict[str, str]:
    """Rewrite the level-1 title line of each named document from `title`.

    `title` defaults to the stored project title. `locked` says the caller already holds
    `.project.lock`; the directory lock is not reentrant, so taking it again would time out. A
    document is rewritten only when its first level-1 line differs; a missing document is left alone.
    Returns the new token of each changed document, keyed by file name.
    """
    project_dir = project_dir.resolve()
    if locked:
        return _write_title_documents(project_dir, title, names)
    with DirectoryLock(project_dir / ".project.lock", timeout=lock_timeout):
        return _write_title_documents(project_dir, title, names)


def _write_title_documents(project_dir: Path, title: str | None, names: Iterable[str]) -> dict[str, str]:
    """Rewrite the H1 of each existing named document; the caller holds the project lock."""
    if title is None:
        title = load_json(project_dir / "project.json")["title"]
    changed: dict[str, str] = {}
    try:
        for name in names:
            path = project_dir / name
            if not path.exists():
                continue
            text = read_text(path, preserve_newlines=True)
            updated = _retitled(text, title)
            if updated == text:
                continue
            atomic_write_text(path, updated)
            changed[name] = document_sha256(updated)
    except OSError as error:
        raise WorkspaceError(f"cannot re-render the title: {error}") from error
    return changed


def _check_edit_request(document: str, body: str | None, sections: dict[str, str] | None) -> None:
    if (body is None) == (sections is None):
        raise WorkspaceError("provide exactly one of body or sections")
    if document == "spec" and sections is None:
        raise WorkspaceError("spec edits require a sections mapping")
    if document in WHOLE_DOCUMENTS and body is None:
        raise WorkspaceError(f"{document} edits require a body")
    if document not in ("spec", *WHOLE_DOCUMENTS):
        raise WorkspaceError("editable document must be spec, reflection, planning, architecture, or handoff")


def _replacement(document: str, current: str, body: str | None, sections: dict[str, str] | None) -> str:
    if document not in WHOLE_DOCUMENTS:
        return _replace_sections(current, sections or {})
    replacement = (body or "").strip()
    if not replacement:
        raise WorkspaceError(f"{document} body must not be empty")
    return replacement + "\n"


def _dangling_warnings(project_dir: Path, state: dict[str, Any]) -> list[str]:
    from workspace_packets import reference_errors  # function-local: that module imports this one

    try:  # advisory only: the edit is already written, so a failed check never fails it
        dangling = reference_errors(project_dir, state, dangling_only=True)
    except (WorkspaceError, OSError, ValueError) as error:
        dangling = [f"the references could not be checked: {error}"]
    return [f"a spec edit left references that no longer resolve: {error}" for error in dangling]


def _add_edit_advice(
    result: dict[str, Any], project_dir: Path, state: dict[str, Any], document: str, texts: tuple[str, str]
) -> None:
    """Add the advisory keys to an edit result; the edit is already written, so none of them refuses."""
    current, replacement = texts
    warnings: list[str] = []
    if document in ("spec", "planning"):
        spec_path, planning_file = project_dir / "spec.md", planning_path(project_dir)
        spec_text = replacement if document == "spec" else (read_text(spec_path) if spec_path.is_file() else "")
        planning_text = (
            replacement
            if document == "planning"
            else (read_text(planning_file) if planning_file.is_file() else "")
        )
        stale = stale_confirmations(spec_text, planning_text)
        if stale:
            result["stale_confirmations"] = stale
        from workspace_goldfish import stale_round_warnings  # function-local: that module imports this one

        warnings += stale_round_warnings(project_dir, {document: current}, {document: replacement})
    if document == "spec" and task_packets_enabled(state):
        warnings += _dangling_warnings(project_dir, state)
    if warnings:
        result["warnings"] = warnings


def edit_document(
    project_dir: Path,
    document: str,
    *,
    expected_sha256: str,
    body: str | None = None,
    sections: dict[str, str] | None = None,
    lock_timeout: float = 5.0,
) -> dict[str, Any]:
    """Replace a whole managed document, or selected specification bodies.

    Every write is guarded by the whole-document content token, so a stale draft cannot overwrite
    an edit made by another session.
    """
    _check_edit_request(document, body, sections)
    project_dir = project_dir.resolve()
    if document == "architecture" and is_legacy_planning_layout(project_dir):
        raise WorkspaceError(LEGACY_PLANNING_HINT)
    path = _managed_path(project_dir, document)
    try:
        with DirectoryLock(project_dir / ".project.lock", timeout=lock_timeout):
            state = _load_state(project_dir)
            if state.get("execution", {}).get("coordinator_run") or state.get("execution", {}).get("attempts"):
                raise WorkspaceError("project execution is active; resolve executor ownership before editing documents")
            exists = path.exists()
            current = read_text(path, preserve_newlines=True) if exists else ""
            actual = document_sha256(current) if exists else "missing"
            if actual != expected_sha256:
                raise WorkspaceConflict(
                    document_conflict_message(document, expected_sha256, actual, project_dir, use="--expected-sha256")
                )
            replacement = _replacement(document, current, body, sections)
            atomic_write_text(path, replacement)
    except OSError as error:
        raise WorkspaceError(f"cannot write {path}: {error}") from error
    written = document_sha256(replacement)
    result = {
        "operation": "document.edit", "document": document, "path": str(path), "revision": state["revision"],
        "previous_sha256": actual, "document_sha256": written, "tokens": {document: written},
    }
    _add_edit_advice(result, project_dir, state, document, (current, replacement))
    return result


def _record_body(kind: str, body: str, friction_kind: str | None, pointer: str | None) -> str:
    """The final stored body, refused when it would corrupt the record's Markdown.

    The guard runs on the text that is stored, after `_friction_body` prepends `Kind:` and `Pointer:`, so a
    corrupting pointer is refused like a corrupting sentence. Every writer reaches it through `append_record`.
    """
    body = body.strip()
    if not body:
        raise WorkspaceError("record body must not be empty")
    if kind == "friction":
        body = _friction_body(body, friction_kind, pointer)
    elif friction_kind is not None or pointer is not None:
        raise WorkspaceError("--kind and --pointer belong to a friction entry")
    _check_record_body(body)
    return body


def _record_entry_id(entry_id: str | None) -> str:
    if entry_id is None:
        entry_id = f"entry-{uuid.uuid4().hex}"
    if ENTRY_ID_PATTERN.fullmatch(entry_id) is None:
        raise WorkspaceError("entry ID must contain only lowercase letters, digits, and hyphens")
    return entry_id


def _record_document(project_dir: Path, kind: str, task_id: str | None) -> tuple[str, Path]:
    document = {"decision": "spec", "finding": "notes", "friction": "friction"}.get(kind, "")
    if not document:
        raise WorkspaceError("record kind must be decision, finding or friction")
    if kind == "friction" and task_id is not None:
        raise WorkspaceError("a friction entry belongs to the project, not to a task")
    return document, _managed_path(project_dir, document, task_id)


def _replayed_record(
    kind: str, current: str, marker: str, entry_id: str, body_digest: str, path: Path
) -> dict[str, Any] | None:
    """The stored result when this entry ID already holds this body, a conflict when it holds another."""
    if entry_id not in [match.group("id") for match in ENTRY_MARKER_PATTERN.finditer(current)]:
        return None
    start = current.index(marker)
    end = current.find("\n<!-- research-entry: ", start + len(marker))
    existing = current[start:end if end >= 0 else len(current)]
    if ENTRY_BODY_PATTERN.findall(existing) != [body_digest]:
        raise WorkspaceConflict(f"entry ID already exists with different content: {entry_id}")
    return {
        "operation": f"{kind}.append", "entry_id": entry_id, "path": str(path),
        "anchor": entry_id, "document_sha256": document_sha256(current), "existing": True,
    }


def _entry_block(marker: str, body_digest: str, entry_id: str, body: str) -> str:
    newline = "\n"
    return (
        f"{marker}{newline}<!-- research-body-sha256: {body_digest} -->{newline}"
        f"<a id=\"{entry_id}\"></a>{newline}"
        f"### {now_iso()} \u2014 {entry_id}{newline}{newline}{body}{newline}"
    )


def _record_replacement(kind: str, current: str, entry: str) -> str:
    newline = "\n"
    if kind == "decision":
        _, _, _, end = _section_span(current, "Decision history")
        return current[:end].rstrip("\r\n") + newline + newline + entry + current[end:]
    return current.rstrip("\r\n") + newline + newline + entry


def append_record(
    project_dir: Path,
    kind: str,
    body: str,
    *,
    task_id: str | None = None,
    entry_id: str | None = None,
    lock_timeout: float = 5.0,
    friction_kind: str | None = None,
    pointer: str | None = None,
) -> dict[str, Any]:
    """Append an idempotent decision, task finding or friction entry under the project lock.

    This is the one writer, so its corrupting-body guard covers the CLI and every internal caller.
    """
    body = _record_body(kind, body, friction_kind, pointer)
    entry_id = _record_entry_id(entry_id)
    project_dir = project_dir.resolve()
    _, path = _record_document(project_dir, kind, task_id)
    marker = f"<!-- research-entry: {entry_id} -->"
    body_digest = document_sha256(body)
    try:
        with DirectoryLock(project_dir / ".project.lock", timeout=lock_timeout):
            state = _load_state(project_dir)
            if state.get("execution", {}).get("coordinator_run") or state.get("execution", {}).get("attempts"):
                raise WorkspaceError("project execution is active; resolve executor ownership before appending records")
            fresh = FRICTION_HEADER if kind == "friction" else f"# Task {task_id} notes\n"
            current = read_text(path, preserve_newlines=True) if path.exists() else fresh
            replayed = _replayed_record(kind, current, marker, entry_id, body_digest, path)
            if replayed is not None:
                return replayed
            replacement = _record_replacement(kind, current, _entry_block(marker, body_digest, entry_id, body))
            atomic_write_text(path, replacement)
    except OSError as error:
        raise WorkspaceError(f"cannot write {path}: {error}") from error
    return {
        "operation": f"{kind}.append", "entry_id": entry_id, "path": str(path), "anchor": entry_id,
        "document_sha256": document_sha256(replacement), "existing": False,
    }


def _check_record_body(body: str) -> None:
    """Refuse a body that would break the record's Markdown structure or anchoring.

    A level-1/2 heading reopens the document outline, and an inline backtick or `$` opens a code or
    math span that swallows the entries after it. Fenced blocks are literal, so their content is kept.
    """
    if any(level <= 2 for level, _, _ in _headings(body)):
        raise WorkspaceError("record body must not contain a level-1 or level-2 heading")
    for _, line, fenced in _fence_scan(body):
        if fenced:
            continue
        if "`" in line:
            raise WorkspaceError("record body must not contain a bare backtick; put code in a fenced block")
        if "$" in line:
            raise WorkspaceError("record body must not contain a dollar sign; put it in a fenced block")


def append_record_with_tokens(
    project_dir: Path,
    kind: str,
    body: str,
    *,
    task_id: str | None = None,
    entry_id: str | None = None,
    lock_timeout: float = 5.0,
    friction_kind: str | None = None,
    pointer: str | None = None,
) -> dict[str, Any]:
    """`append_record` plus the refreshed token of the document it wrote, for the CLI result."""
    result = append_record(
        project_dir, kind, body, task_id=task_id, entry_id=entry_id, lock_timeout=lock_timeout,
        friction_kind=friction_kind, pointer=pointer,
    )
    document = {"decision": "spec", "finding": "notes", "friction": "friction"}[kind]
    return {**result, "tokens": {document: result["document_sha256"]}}


def _friction_body(body: str, friction_kind: str | None, pointer: str | None) -> str:
    """The stored body of a friction entry: the two fixed lines, then the agent's sentences."""
    if friction_kind not in FRICTION_KINDS:
        raise WorkspaceError(f"friction kind must be one of: {', '.join(FRICTION_KINDS)}")
    pointer = (pointer or "").strip()
    if not pointer or "\n" in pointer or len(pointer) > FRICTION_POINTER_CHARS:
        raise WorkspaceError(
            f"a friction entry needs --pointer: one line of at most {FRICTION_POINTER_CHARS} characters naming the "
            "reference, command or record"
        )
    return f"Kind: {friction_kind}\nPointer: {pointer}\n\n{body}"


def _fenced_spans(text: str) -> list[tuple[int, int]]:
    """Character ranges of fenced code blocks, from the one fence rule in `_fence_scan`."""
    spans: list[tuple[int, int]] = []
    for offset, line, fenced in _fence_scan(text):
        if not fenced:
            continue
        if spans and spans[-1][1] == offset:
            spans[-1] = (spans[-1][0], offset + len(line))
        else:
            spans.append((offset, offset + len(line)))
    return spans


def _entry_chunks(text: str, *, skip_fenced: bool = False) -> list[tuple[re.Match[str], str]]:
    """Each entry marker with the text after it, up to the next marker or the end of the text.

    `skip_fenced` ignores a marker line inside a fenced block, so quoted example text is not an entry.
    """
    markers = list(ENTRY_MARKER_PATTERN.finditer(text))
    if skip_fenced:
        spans = _fenced_spans(text)
        markers = [m for m in markers if not any(start <= m.start() < end for start, end in spans)]
    return [
        (marker, text[marker.end():markers[index + 1].start() if index + 1 < len(markers) else len(text)])
        for index, marker in enumerate(markers)
    ]


def entry_body(text: str, entry_id: str) -> dict[str, Any]:
    """The body of one entry: the text after its `### <stamp> — <id>` line, stripped.

    Returns `body` and `digest_ok`, which is false when the stored `research-body-sha256` line is
    missing or does not match the body. A mismatch does not hide the body. A repeated ID or an
    unknown ID raises `WorkspaceError`.
    """
    chunks = [(m, chunk) for m, chunk in _entry_chunks(text, skip_fenced=True) if m.group("id") == entry_id]
    if not chunks:
        raise WorkspaceError(f"no decision entry with ID: {entry_id}")
    if len(chunks) > 1:
        raise WorkspaceError(f"decision entry ID appears more than once: {entry_id}")
    chunk = chunks[0][1]
    heading = ENTRY_HEADING_PATTERN.search(chunk)
    body = (chunk[heading.end():] if heading else chunk).strip()
    digests = ENTRY_BODY_PATTERN.findall(chunk)
    return {"body": body, "digest_ok": digests == [document_sha256(body)]}


def friction_entries(text: str) -> list[dict[str, str]]:
    """Every friction entry in document order: id, at, kind, pointer, body.

    A hand-written entry without the two lines is kept with empty kind and pointer rather than
    dropped: the retro counts it as friction of unknown kind, which is still friction.
    """
    entries: list[dict[str, str]] = []
    for marker, chunk in _entry_chunks(text):
        heading = ENTRY_HEADING_PATTERN.search(chunk)
        entry = {"id": marker.group("id"), "at": heading.group("at") if heading else "", "kind": "", "pointer": ""}
        rest = chunk[heading.end():] if heading else chunk
        lines = rest.strip("\n").split("\n")
        while lines:
            field = FRICTION_FIELD_PATTERN.match(lines[0])
            if field is None:
                break
            entry[field.group("name").lower()] = field.group("value").strip()
            lines.pop(0)
        entry["body"] = "\n".join(lines).strip()
        entries.append(entry)
    return entries


# Words a level-two reflection title must carry to be staged at close. Measured against the 20
# closed reflections on 2026-10-16: 20 of 82 headings across 13 projects, longest title 82
# characters, and no matched body containing a heading. `Outcome` and `What worked` carry none of
# them, so a close does not open with sections nobody wrote down as a lesson.
LESSON_TITLE_TOKENS = (
    "did not work",
    "went wrong",
    "got wrong",
    "failure",
    "cost time",
    "lesson",
    "differently",
    "wrong",
)


# A list marker, shared by the staged-lesson check and the follow-up reader so the two cannot drift apart.
MARKER = r"(?:[-*+]|\d+[.)])"
LIST_ITEM_PATTERN = re.compile(rf"{MARKER}\s+(?P<text>.*)")
LINK_PATTERN = re.compile(r"\[(?P<text>[^\]]*)\]\([^)]*\)")
# A short label such as `(P1)`, `(P3, P4)` or `(R2 and R3)`: letters then digits, joined by separators.
SHORT_LABEL_PATTERN = re.compile(
    r"\(\s*[A-Za-z]{1,3}\d+(?:\s*(?:[,/&;+]|and)\s*[A-Za-z]{1,3}\d+)*\s*\)"
)


def _names_only(item: str, patterns: list[re.Pattern[str]]) -> bool:
    """Whether one list item names a staged title and carries nothing but formatting besides it."""
    text = LINK_PATTERN.sub(lambda match: match["text"], item)
    text = re.sub(r"[`*~]", "", text)
    named = False
    for pattern in patterns:
        text, count = pattern.subn(" ", text)
        named = named or count > 0
    text = SHORT_LABEL_PATTERN.sub(" ", text.replace("_", " "))
    return named and not re.search(r"\w", text)


def names_only_staged(body: str, staged_titles: list[str]) -> bool:
    """Whether a section body is only a list of items already staged, so staging it again adds nothing.

    The body qualifies when it has at least one list item, every list item names a staged title and
    nothing else, and every other line is either a lead-in ending with a colon or, after an item, an
    indented line that continues it. A list item starts with `-`, `*`, `+` or a number followed by
    `.` or `)`. It names a staged title when the title occurs in its text with no letter, digit,
    hyphen or underscore directly on either side, so `x-v2` does not name `x`; a link counts by its
    text, not its target. It names nothing else when, after removing link wrappers, backticks,
    asterisks and tildes, every staged title, underscores, and short labels such as `(P1)` or
    `(P3, P4)`, no letter or digit remains: only punctuation and separators. A described item such as
    `- slug (P1): record the intent first` carries words the staged section may not, so it is prose
    and the section is staged, as is any other line. Project 2026-11-06-001 closed with a `Lessons
    folded here` list of its staged slugs, which finalize then staged as a fifth lesson; a list of
    bare slugs and labels is now skipped, while that list's one-line descriptions still stage it.
    """
    patterns = [re.compile(rf"(?<![\w-]){re.escape(title)}(?![\w-])") for title in staged_titles if title]
    if not patterns:
        return False
    items: list[str] = []
    for line in body.splitlines():
        if not line.strip():
            continue
        item = LIST_ITEM_PATTERN.fullmatch(line)
        if item is not None:
            items.append(item.group("text"))
        elif line[0].isspace() and items:
            items[-1] += " " + line.strip()
        elif not line.rstrip().endswith(":"):
            return False
    return bool(items) and all(_names_only(item, patterns) for item in items)


FOLLOW_UP_TITLES = frozenset({"follow-up", "follow-ups"})
BULLET = re.compile(rf"({MARKER})([ \t]+)(.*)")
BARE_MARKER = re.compile(MARKER)
FENCE_RUN = re.compile(r"(`{3,}|~{3,})(.*)")  # the run and whatever follows it, info string included
# The deepest indent at which `_headings` sees a fence. Outer fences open and close at this limit, an item fence
# ends at a fence run within it, and item fences live only beyond it; that keeps the reader inside a fence
# whenever `_headings` is. A module constant so the property test's negative control can move it.
_OUTER_FENCE_MAX_INDENT = 3
FOLLOW_UP_START = re.compile(r"follow[\s_-]?ups?\b")


def is_follow_up_title(title: str) -> bool:
    """Whether a level-two reflection title names the follow-up section: `Follow-up` or `Follow-ups`, any case."""
    return title.strip().lower() in FOLLOW_UP_TITLES


def follow_up_items(reflection: str) -> "tuple[list[str], bool]":
    """The items of the reflection's `## Follow-up` section, and whether it holds text but no bullet.

    Each top-level bullet is one item: `-`, `*`, `+` or a number followed by `.` or `)`, at column 0, then
    spaces or tabs. A line holding only a marker is an empty item and is skipped. A wrapped line, an indented
    line and a nested bullet join the item above, separated by one space. The first such section wins, and a
    level-three heading is not the section.

    Fenced blocks are skipped. Indents are counted in spaces after expanding tabs to multiples of 4.
    - An outer fence opens and closes at indent 0 to 3, exactly where `_headings` sees one.
    - An item fence opens at indent 4 or more, 0 to 3 past the current item's content indent (the marker and
      the spaces after it). It closes on a matching run with the same two properties. It also ends at a
      non-blank line indented less than the content indent, or at a fence run at indent 0 to 3; that line is
      then read again as an ordinary line.
    So the reader is inside a fence whenever `_headings` is, and a section that `_headings` runs to the end of
    the document is flagged, never harvested. A fence more than 3 columns past the content indent, under a
    nested item for example, is read as text, since nesting is flattened.

    A missing or empty section gives no items and no flag. The flag is set for text with no bullet at all, and
    for a fence still open at the end of the section (it hides what follows), so `finalize` can say so.
    """
    headings = _headings(reflection)
    body = None
    for index, (level, title, offset) in enumerate(headings):
        if level == 2 and is_follow_up_title(title):
            end = next((position for depth, _, position in headings[index + 1 :] if depth <= level), len(reflection))
            # The heading line ends where `_headings` ends it: at any `str.splitlines` boundary, not only `\n`.
            heading_line = reflection[offset:].splitlines(keepends=True)[0]
            body = reflection[offset + len(heading_line) : end]
            break
    if body is None:
        return [], False
    items: list[str] = []
    loose = False
    fence = ""  # the opening run of the open fenced block, or empty
    item_fence = False  # whether the open fence is an item fence
    content = 0  # the current top-level item's content indent; 0 before the first item
    for line in body.splitlines():
        expanded = line.expandtabs(4)
        indent = len(expanded) - len(expanded.lstrip(" "))
        run = FENCE_RUN.match(expanded, indent)
        blank = not line.strip()
        if fence:
            closes = bool(run) and run.group(1)[0] == fence[0] and len(run.group(1)) >= len(fence)
            closes = closes and not run.group(2).strip()
            if not item_fence:
                if closes and indent <= _OUTER_FENCE_MAX_INDENT:
                    fence = ""
                continue
            if closes and indent > _OUTER_FENCE_MAX_INDENT and 0 <= indent - content <= 3:
                fence = ""
                continue
            if blank or not (indent < content or (run and indent <= _OUTER_FENCE_MAX_INDENT)):
                continue
            fence = ""  # the item ends here; read this line again below
        if run and indent <= _OUTER_FENCE_MAX_INDENT:
            fence, item_fence = run.group(1), False
            continue
        if run and indent > _OUTER_FENCE_MAX_INDENT and 0 <= indent - content <= 3:
            fence, item_fence = run.group(1), True
            continue
        stripped = line.strip()
        # An empty item: a marker alone at column 0, or a bare `-`, `*` or `+` anywhere. An indented `2025.`
        # is text that continues the bullet above.
        if blank or BARE_MARKER.fullmatch(line.rstrip()) or stripped in ("-", "*", "+"):
            continue
        top = BULLET.fullmatch(line)
        if top:
            content = len((top.group(1) + top.group(2)).expandtabs(4))
            if top.group(3).strip():
                items.append(top.group(3).strip())
        elif items:
            nested = BULLET.fullmatch(stripped)
            items[-1] += " " + (nested.group(3).strip() if nested else stripped)
        else:
            loose = True
    # A fence still open hides every bullet below it: flag that even when some items were read.
    return items, (loose and not items) or bool(fence)


def near_follow_up_titles(reflection: str) -> "list[str]":
    """Level-two titles that start with `Follow-up` but are not the section, such as `Follow-up work`.

    Their bullets are not read as follow-up items and the title is never staged as a lesson, so `finalize`
    names them in a warning rather than lose the carry-over silently.
    """
    return [
        title.strip()
        for level, title, _ in _headings(reflection)
        if level == 2 and FOLLOW_UP_START.match(title.strip().lower()) and not is_follow_up_title(title)
    ]


def reflection_lesson_sections(reflection: str) -> list[tuple[str, str]]:
    """The reflection's level-two sections whose title names a lesson, in document order.

    Candidate c3 asks finalize to hand these to staging so the triage gate decides what leaves the
    project. The rule is a vocabulary match rather than an exact title list: `Lessons` and `The
    failure mode that recurred four times` are lessons without repeating the words c3 quoted.
    """
    headings = _headings(reflection)
    sections: list[tuple[str, str]] = []
    for index, (level, title, offset) in enumerate(headings):
        # A follow-up section lists work left over, not what the project taught, whatever words its title has.
        if level != 2 or FOLLOW_UP_START.match(title.strip().lower()):
            continue
        if not any(token in title.lower() for token in LESSON_TITLE_TOKENS):
            continue
        end = next((position for depth, _, position in headings[index + 1 :] if depth <= level), len(reflection))
        sections.append((title.strip(), reflection[_line_end(reflection, offset) : end].strip()))
    return sections


def append_staged_section(content: str, title: str, body: str) -> str:
    """Return `content` with one staged lesson section appended, in the shape `workflow triage` selects.

    Triage selects an independent level-two section by its exact title, so the title and the body
    are held to that shape here. Empty content is a staging file that does not exist yet, and the
    scaffold is what its first section lands in.
    """
    title = title.strip()
    body = body.strip()
    if not title or "\n" in title or title.startswith("#") or len(title) > 120:
        raise WorkspaceError("a lesson title must be one non-empty line of at most 120 characters, without a leading #")
    if not body:
        raise WorkspaceError("a staged lesson needs a non-empty body")
    if _headings(body):
        raise WorkspaceError("a staged lesson may not contain headings: triage selects a section by its title alone")
    kept = (content or MEMORY_STAGING_SKELETON).replace(MEMORY_STAGING_PLACEHOLDER + "\n", "", 1).rstrip("\r\n")
    return f"{kept}\n\n## {title}\n\n{body}\n"


def stage_lesson(project_dir: Path, title: str, body: str, *, lock_timeout: float = 5.0) -> dict[str, Any]:
    """Add one candidate lesson to `memory-staging.md` as a section `workflow triage` can select.

    Nothing wrote this file but a hand edit, and a hand edit is a step that gets skipped: most
    projects closed with the skeleton untouched and rebuilt their lessons from memory at the end.
    Triage selects items by an exact, unique level-two title and refuses any heading below it, so
    the section is written in exactly that shape and the title and body are held to it here.
    """
    title = title.strip()
    body = body.strip()
    project_dir = project_dir.resolve()
    path = project_dir / MEMORY_STAGING_FILENAME
    try:
        with DirectoryLock(project_dir / ".project.lock", timeout=lock_timeout):
            current = read_text(path, preserve_newlines=True) if path.exists() else MEMORY_STAGING_SKELETON
            matches = [(level, offset) for level, name, offset in _headings(current) if name == title]
            if matches:
                if len(matches) != 1 or matches[0][0] != 2:
                    raise WorkspaceError(f"the title {title!r} collides with another heading in {path.name}")
                _, start, _, end = _section_span(current, title)
                if current[start:end].split("\n", 1)[1].strip() == body:
                    return {
                        "operation": "lesson.stage", "title": title, "path": str(path),
                        "document_sha256": document_sha256(current), "existing": True,
                    }
                raise WorkspaceConflict(
                    f"a staged lesson titled {title!r} already exists with different text; choose another title"
                )
            replacement = append_staged_section(current, title, body)
            atomic_write_text(path, replacement)
    except OSError as error:
        raise WorkspaceError(f"cannot write {path}: {error}") from error
    return {
        "operation": "lesson.stage", "title": title, "path": str(path),
        "document_sha256": document_sha256(replacement), "existing": False,
    }

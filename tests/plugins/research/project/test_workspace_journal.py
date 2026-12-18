"""The journal's replay decision: before the candidate gate, and naming the blocking document.

Design: artifacts/architecture.md (project 2026-12-18-009) section 4 (the T02 contract) and
section 5 (replay on retry).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import workspace_journal as journal
import workspace_lib as lib
from workspace_session import _load_state

STALE = "0" * 64


@pytest.fixture
def project(tmp_path: Path) -> Path:
    target = tmp_path / "target"
    target.mkdir()
    return lib.allocate_project(
        tmp_path / "workspace", title="Journal replay", working_directory=target, create_root=True
    )


def write(project: Path, name: str, text: str) -> str:
    """Put `text` on disk as the managed document and return its current token."""
    path = journal.document_path(project, name)
    path.write_text(text, encoding="utf-8")
    return journal.snapshot(path)[1]


def request(project: Path, identity: str, tokens: dict[str, Any], **fields: Any) -> dict[str, Any]:
    return {"id": identity, "expected_revision": _load_state(project)["revision"], "tokens": tokens, **fields}


def builder(
    documents: dict[str, str], patch: dict[str, Any] | None = None, result: dict[str, Any] | None = None
) -> Any:
    def build(state: dict[str, Any]) -> tuple[dict[str, str], dict[str, Any] | None, dict[str, Any]]:
        return dict(documents), patch, dict(result or {})

    return build


def journals(project: Path) -> list[Path]:
    return sorted((project / ".operations").glob("*.json"))


def interrupted_journal(project: Path, monkeypatch: pytest.MonkeyPatch, text: str) -> str:
    """Run one operation whose advance fails, leaving its journal incomplete; return the spec token."""
    current = journal.snapshot(journal.document_path(project, "spec"))[1]
    original = journal._advance

    def interrupted(*args: Any) -> dict[str, Any]:
        raise lib.WorkspaceError("interrupted")

    monkeypatch.setattr(journal, "_advance", interrupted)
    try:
        with pytest.raises(journal.OperationError):
            journal.run_operation(
                project, "test", request(project, "retry", {"spec": current}), builder({"spec": text})
            )
    finally:
        monkeypatch.setattr(journal, "_advance", original)
    assert len(journals(project)) == 1
    return current


def test_replay_is_decided_before_the_candidate_gate(project: Path) -> None:
    """A gate refusal must not hide that one document's write already landed."""
    landed = "# Spec\n\nLanded.\n"
    write(project, "spec", landed)
    planning_current = write(project, "planning", "# Planning\n\nOld text.\n")
    with pytest.raises(journal.OperationError) as refused:
        journal.run_operation(
            project,
            "test",
            request(project, "gate-before-replay", {"spec": STALE, "planning": planning_current}),
            builder({"spec": landed, "planning": "# Planning\n\nNew text.\n"}, {"status": "DONE"}),
        )
    assert str(refused.value) == lib.document_conflict_message(
        "planning", planning_current, planning_current, project
    )
    assert (project / "planning.md").read_text(encoding="utf-8") == "# Planning\n\nOld text.\n"
    assert journals(project) == []


def test_a_blocked_replay_names_the_document_that_still_needs_its_write(project: Path) -> None:
    """The refusal names planning, which would be rewritten, not spec, which already landed."""
    landed = "# Spec\n\nLanded.\n"
    write(project, "spec", landed)
    planning_current = write(project, "planning", "# Planning\n\nOld text.\n")
    with pytest.raises(journal.OperationError) as refused:
        journal.run_operation(
            project,
            "test",
            request(project, "blocked", {"spec": STALE, "planning": planning_current}),
            builder(
                {"spec": landed, "planning": "# Planning\n\nNew text.\n"},
                {"title": _load_state(project)["title"]},
            ),
        )
    assert str(refused.value) == lib.document_conflict_message(
        "planning", planning_current, planning_current, project
    )
    assert (project / "planning.md").read_text(encoding="utf-8") == "# Planning\n\nOld text.\n"
    assert journals(project) == []


def test_a_completed_journal_replays_its_result_before_the_builder(project: Path) -> None:
    """Refreshed tokens retry a completed operation: its recorded result comes back, nothing rebuilds."""
    text = "# Spec\n\nWritten once.\n"
    current = journal.snapshot(journal.document_path(project, "spec"))[1]
    first = journal.run_operation(
        project, "test", request(project, "retry-complete", {"spec": current}), builder({"spec": text})
    )
    assert first["complete"] is True

    def must_not_build(state: dict[str, Any]) -> tuple[dict[str, str], dict[str, Any] | None, dict[str, Any]]:
        raise AssertionError("a completed journal must replay before the builder runs")

    replayed = journal.run_operation(
        project, "test", request(project, "retry-complete", {"spec": STALE}), must_not_build
    )
    assert replayed["operation_id"] == "retry-complete"
    assert replayed["complete"] is True
    assert (project / "spec.md").read_text(encoding="utf-8") == text
    assert len(journals(project)) == 1


def test_a_token_only_retry_resumes_an_unchanged_journal(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The tokens differ but every journaled before-hash still matches: the retry finishes the write."""
    interrupted_journal(project, monkeypatch, "# Spec\n\nFinished by the retry.\n")
    result = journal.run_operation(
        project,
        "test",
        request(project, "retry", {"spec": STALE}),
        builder({"spec": "# Spec\n\nFinished by the retry.\n"}),
    )
    assert result["complete"] is True
    assert (project / "spec.md").read_text(encoding="utf-8") == "# Spec\n\nFinished by the retry.\n"


def test_a_token_only_retry_refuses_a_changed_journal_document(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A before-hash that no longer matches the document keeps the same-ID refusal."""
    interrupted_journal(project, monkeypatch, "# Spec\n\nNever written.\n")
    write(project, "spec", "# Spec\n\nAnother writer changed this.\n")
    with pytest.raises(journal.OperationError) as refused:
        journal.run_operation(
            project, "test", request(project, "retry", {"spec": STALE}), builder({"spec": "# Spec\n\nNever written.\n"})
        )
    assert "operation ID already used with different input" in str(refused.value)


def test_a_retry_with_a_non_token_change_is_refused(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Only a tokens difference resumes; a changed expected revision is still different input."""
    interrupted_journal(project, monkeypatch, "# Spec\n\nNever written.\n")
    changed = {**request(project, "retry", {"spec": STALE}), "expected_revision": _load_state(project)["revision"] + 3}
    with pytest.raises(journal.OperationError) as refused:
        journal.run_operation(project, "test", changed, builder({"spec": "# Spec\n\nNever written.\n"}))
    assert "operation ID already used with different input" in str(refused.value)


@pytest.mark.parametrize(
    "documents",
    [
        [],
        {"spec": {"before": 1, "text": ""}},
        {"not-a-managed-document": {"before": "x", "text": ""}},
    ],
    ids=["not-an-object", "before-is-not-a-hash", "unknown-document"],
)
def test_a_damaged_journal_is_never_resumed(
    project: Path, monkeypatch: pytest.MonkeyPatch, documents: Any
) -> None:
    """A tokens-only retry reads the journal's documents first: damaged ones refuse, never resume."""
    interrupted_journal(project, monkeypatch, "# Spec\n\nNever written.\n")
    path = journals(project)[0]
    stored = lib.load_json(path)
    stored["documents"] = documents
    lib.atomic_write_json(path, stored)
    with pytest.raises(journal.OperationError) as refused:
        journal.run_operation(
            project, "test", request(project, "retry", {"spec": STALE}), builder({"spec": "# Spec\n\nNever written.\n"})
        )
    assert "operation ID already used with different input" in str(refused.value)


def test_a_retry_with_the_exact_request_reuses_the_journal(project: Path) -> None:
    """The same id and input replays the completed journal: the builder does not run twice."""
    text = "# Spec\n\nWritten once.\n"
    current = journal.snapshot(journal.document_path(project, "spec"))[1]
    identity = request(project, "exact", {"spec": current})
    first = journal.run_operation(project, "test", identity, builder({"spec": text}))
    assert first["complete"] is True

    def must_not_build(state: dict[str, Any]) -> tuple[dict[str, str], dict[str, Any] | None, dict[str, Any]]:
        raise AssertionError("an exact retry must replay the journal before the builder runs")

    second = journal.run_operation(project, "test", identity, must_not_build)
    assert second["operation_id"] == "exact"
    assert len(journals(project)) == 1


def test_a_non_metadata_journal_is_refused(project: Path) -> None:
    """An operation id owned by another journal kind is different input, not a resume."""
    path = journal.journal_path(project, "foreign")
    path.parent.mkdir(exist_ok=True)
    lib.atomic_write_json(path, {"kind": "checks", "id": "foreign", "signature": "x"})
    with pytest.raises(journal.OperationError) as refused:
        journal.run_operation(project, "test", request(project, "foreign", {}), builder({}))
    assert "operation ID already used with different input" in str(refused.value)

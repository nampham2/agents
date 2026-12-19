"""The guarded-document token check: a stale token on an already-landed write is replayed, not refused.

Design: artifacts/architecture.md (project 2026-12-18-006) sections 5, 6 and 10. A replay writes no
journal, no document and no state; every other mismatch keeps the existing conflict message.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import pytest
import workspace_journal as journal
import workspace_lib as lib
from workspace_invocations import INVOCATIONS_FILENAME, Invocation
from workspace_session import _load_state

STALE = "0" * 64


@pytest.fixture
def project(tmp_path: Path) -> Path:
    target = tmp_path / "target"
    target.mkdir()
    return lib.allocate_project(
        tmp_path / "workspace", title="Guarded documents", working_directory=target, create_root=True
    )


def write(project: Path, name: str, text: str) -> str:
    """Put `text` on disk as the managed document and return its current token."""
    path = journal.document_path(project, name)
    path.write_text(text, encoding="utf-8")
    return journal.snapshot(path)[1]


def token(project: Path, name: str) -> str:
    return journal.snapshot(journal.document_path(project, name))[1]


def request(project: Path, identity: str, tokens: dict[str, Any] | str, **fields: Any) -> dict[str, Any]:
    return {"id": identity, "expected_revision": _load_state(project)["revision"], "tokens": tokens, **fields}


def builder(
    documents: dict[str, str], patch: dict[str, Any] | None = None, result: dict[str, Any] | None = None
) -> Any:
    def build(state: dict[str, Any]) -> tuple[dict[str, str], dict[str, Any] | None, dict[str, Any]]:
        return dict(documents), patch, dict(result or {})

    return build


def journals(project: Path) -> list[Path]:
    return sorted((project / ".operations").glob("*.json"))


def state_bytes(project: Path) -> bytes:
    return (project / "project.json").read_bytes()


def test_replay_accepts_landed_document(project: Path) -> None:
    text = "# Spec\n\nAlready written by the lost attempt.\n"
    current = write(project, "spec", text)
    state_before = state_bytes(project)
    title = _load_state(project)["title"]
    result = journal.run_operation(
        project, "test", request(project, "replay-one", {"spec": STALE}), builder({"spec": text}, {"title": title})
    )
    assert result["replayed_documents"] == ["spec"]
    assert result["tokens"] == {"spec": current}
    assert result["operation"] == "test"
    assert result["operation_id"] == "replay-one"
    assert (project / "spec.md").read_text(encoding="utf-8") == text
    assert state_bytes(project) == state_before
    assert journals(project) == []


def test_replay_accepts_two_documents(project: Path) -> None:
    spec = "# Spec\n\nLanded.\n"
    planning = "# Planning\n\nLanded too.\n"
    spec_token = write(project, "spec", spec)
    planning_token = write(project, "planning", planning)
    state_before = state_bytes(project)
    result = journal.run_operation(
        project, "test", request(project, "replay-two", {"spec": STALE, "planning": STALE}),
        builder({"spec": spec, "planning": planning}),
    )
    assert result["replayed_documents"] == ["planning", "spec"]
    assert result["tokens"] == {"spec": spec_token, "planning": planning_token}
    assert (project / "spec.md").read_text(encoding="utf-8") == spec
    assert (project / "planning.md").read_text(encoding="utf-8") == planning
    assert state_bytes(project) == state_before
    assert journals(project) == []


def test_replay_refuses_when_state_pending(project: Path) -> None:
    text = "# Spec\n\nThe document landed, the state patch did not.\n"
    current = write(project, "spec", text)
    state_before = state_bytes(project)
    with pytest.raises(journal.OperationError) as refused:
        journal.run_operation(
            project, "test", request(project, "replay-pending", {"spec": STALE}),
            builder({"spec": text}, {"title": "Renamed"}),
        )
    assert str(refused.value) == lib.document_conflict_message("spec", STALE, current, project)
    assert (project / "spec.md").read_text(encoding="utf-8") == text
    assert state_bytes(project) == state_before
    assert journals(project) == []


def test_stale_changed_document_still_refused(project: Path) -> None:
    current = write(project, "spec", "# Spec\n\nAnother writer changed this.\n")
    state_before = state_bytes(project)
    with pytest.raises(journal.OperationError) as refused:
        journal.run_operation(
            project, "test", request(project, "changed", {"spec": STALE}),
            builder({"spec": "# Spec\n\nThe intended text.\n"}),
        )
    assert str(refused.value) == lib.document_conflict_message("spec", STALE, current, project)
    assert token(project, "spec") == current
    assert state_bytes(project) == state_before
    assert journals(project) == []


def test_omitted_token_does_not_replay(project: Path) -> None:
    text = "# Spec\n\nLanded, but the request sent no token.\n"
    current = write(project, "spec", text)
    with pytest.raises(journal.OperationError) as refused:
        journal.run_operation(project, "test", request(project, "omitted", {}), builder({"spec": text}))
    assert str(refused.value) == lib.document_conflict_message("spec", "missing", current, project)
    assert (project / "spec.md").read_text(encoding="utf-8") == text
    assert journals(project) == []


def test_mixed_batch_writes_nothing(project: Path) -> None:
    spec = "# Spec\n\nLanded.\n"
    write(project, "spec", spec)
    planning_current = write(project, "planning", "# Planning\n\nChanged after the request.\n")
    spec_before = (project / "spec.md").read_bytes()
    state_before = state_bytes(project)
    with pytest.raises(journal.OperationError) as refused:
        journal.run_operation(
            project, "test", request(project, "mixed", {"spec": STALE, "planning": STALE}),
            builder({"spec": spec, "planning": "# Planning\n\nThe intended text.\n"}),
        )
    assert str(refused.value) == lib.document_conflict_message("planning", STALE, planning_current, project)
    assert (project / "spec.md").read_bytes() == spec_before
    assert state_bytes(project) == state_before
    assert journals(project) == []


def test_a_fresh_document_that_still_needs_its_write_blocks_the_replay(project: Path) -> None:
    landed = "# Spec\n\nLanded.\n"
    write(project, "spec", landed)
    planning_current = write(project, "planning", "# Planning\n\nOld text.\n")
    state_before = state_bytes(project)
    with pytest.raises(journal.OperationError) as refused:
        journal.run_operation(
            project, "test", request(project, "mixed-fresh", {"spec": STALE, "planning": planning_current}),
            builder(
                {"spec": landed, "planning": "# Planning\n\nNew text.\n"},
                {"title": _load_state(project)["title"]},
            ),
        )
    assert str(refused.value) == lib.blocked_replay_message("planning", planning_current, project)
    assert (project / "planning.md").read_text(encoding="utf-8") == "# Planning\n\nOld text.\n"
    assert state_bytes(project) == state_before
    assert journals(project) == []


def test_missing_document_is_not_replayed(project: Path) -> None:
    """A supplied token on a missing document is refused even when the intended text is empty."""
    journal.document_path(project, "spec").unlink()
    state_before = state_bytes(project)
    with pytest.raises(journal.OperationError) as refused:
        journal.run_operation(
            project, "test", request(project, "missing", {"spec": STALE}), builder({"spec": ""})
        )
    assert str(refused.value) == lib.document_conflict_message("spec", STALE, "missing", project)
    assert not (project / "spec.md").exists()
    assert state_bytes(project) == state_before
    assert journals(project) == []


def test_replay_accepts_a_current_token_and_a_stale_landed_document(project: Path) -> None:
    """One document at its current token, another stale but landed: the batch replays."""
    spec = "# Spec\n\nCurrent, nothing to write.\n"
    planning = "# Planning\n\nLanded under a lost acknowledgement.\n"
    spec_token = write(project, "spec", spec)
    planning_token = write(project, "planning", planning)
    state_before = state_bytes(project)
    result = journal.run_operation(
        project, "test", request(project, "mixed-landed", {"spec": spec_token, "planning": STALE}),
        builder({"spec": spec, "planning": planning}),
    )
    assert result["replayed_documents"] == ["planning"]
    assert result["tokens"] == {"spec": spec_token, "planning": planning_token}
    assert (project / "spec.md").read_text(encoding="utf-8") == spec
    assert (project / "planning.md").read_text(encoding="utf-8") == planning
    assert state_bytes(project) == state_before
    assert journals(project) == []


def test_replay_writes_no_document(project: Path) -> None:
    """A landed write leaves one journal; the replay adds none and changes neither the document nor the state."""
    text = "# Spec\n\nFirst write.\n"
    initial = token(project, "spec")
    journal.run_operation(
        project, "test", request(project, "first", {"spec": initial}), builder({"spec": text})
    )
    [path] = journals(project)
    journal_before = path.read_bytes()
    document_before = (project / "spec.md").read_bytes()
    state_before = state_bytes(project)
    result = journal.run_operation(
        project, "test", request(project, "replay", {"spec": initial}), builder({"spec": text})
    )
    assert result["replayed_documents"] == ["spec"]
    assert journals(project) == [path]
    assert path.read_bytes() == journal_before
    assert (project / "spec.md").read_bytes() == document_before
    assert state_bytes(project) == state_before


def test_fresh_token_write_still_lands(project: Path) -> None:
    text = "# Spec\n\nA normal write.\n"
    current = token(project, "spec")
    revision = _load_state(project)["revision"]
    result = journal.run_operation(
        project, "test", request(project, "fresh", {"spec": current}), builder({"spec": text}, {"title": "Renamed"})
    )
    assert "replayed_documents" not in result
    assert result["saved"] == ["spec"]
    assert result["complete"] is True
    assert (project / "spec.md").read_text(encoding="utf-8") == text
    assert _load_state(project)["revision"] == revision + 1
    assert _load_state(project)["title"] == "Renamed"
    assert len(journals(project)) == 1


def test_a_replay_notes_its_documents_on_the_invocation_line(project: Path) -> None:
    text = "# Spec\n\nLanded.\n"
    write(project, "spec", text)
    invocation = Invocation(
        "research-project",
        argparse.Namespace(project_directory=project, command="workflow", action="test", expected_revision=0),
    )
    journal.run_operation(project, "test", request(project, "noted", {"spec": STALE}), builder({"spec": text}))
    invocation.record(0)
    [line] = [
        json.loads(raw)
        for raw in (project / INVOCATIONS_FILENAME).read_text(encoding="utf-8").splitlines()
        if raw.strip()
    ]
    assert line["replayed_documents"] == ["spec"]


# --- the session token handle (T12, card g4WPiSSO) ------------------------------------------------


def handle(project: Path) -> str:
    """Record the current tokens under a handle, as a context call does."""
    from workspace_session import document_tokens, record_token_handle

    handle = record_token_handle(project, document_tokens(project))
    assert handle is not None
    return handle


def test_a_token_handle_expands_to_the_current_tokens(project: Path) -> None:
    """A request may name a handle instead of a per-document token map."""
    text = "# Spec\n\nWritten through a handle.\n"
    identity = handle(project)
    result = journal.run_operation(
        project, "test", request(project, "handle-ok", identity), builder({"spec": text})
    )
    assert result["saved"] == ["spec"]
    assert (project / "spec.md").read_text(encoding="utf-8") == text


def test_a_token_handle_is_invalidated_when_a_named_document_changes(project: Path) -> None:
    """After an edit the handle is stale: the refusal names the document and one refresh command."""
    identity = handle(project)
    write(project, "spec", "# Spec\n\nEdited after the handle was recorded.\n")
    with pytest.raises(journal.OperationError) as refused:
        journal.run_operation(
            project, "test", request(project, "handle-stale", identity), builder({"spec": "# Spec\n\nNew.\n"})
        )
    message = str(refused.value)
    assert "spec" in message and "changed" in message
    assert message.count("research-project context") == 1


def test_a_handle_is_scoped_to_the_session_that_recorded_it(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.setenv("PI_SESSION_ID", "session-a")
    identity = handle(project)
    monkeypatch.setenv("PI_SESSION_ID", "session-b")
    with pytest.raises(journal.OperationError, match="another session"):
        journal.run_operation(
            project, "test", request(project, "handle-foreign", identity), builder({"spec": "# Spec\n\nX.\n"})
        )


@pytest.mark.parametrize("identity", ["not-a-handle", "th-000000000000"])
def test_an_unusable_handle_is_refused(project: Path, identity: str) -> None:
    """A malformed name and a well-formed one that names nothing give the same refusal."""
    with pytest.raises(journal.OperationError, match="token handle"):
        journal.run_operation(
            project, "test", request(project, "handle-missing", identity), builder({"spec": "# Spec\n\nX.\n"})
        )


def test_a_handle_is_recorded_once_per_token_map(project: Path) -> None:
    assert handle(project) == handle(project)


def test_a_damaged_handle_record_is_refused(project: Path) -> None:
    from workspace_session import resolve_token_handle, token_handle_path

    path = token_handle_path(project, "th-000000000001")
    path.parent.mkdir(parents=True, exist_ok=True)
    lib.atomic_write_json(path, {"handle": "th-000000000001", "tokens": []})
    with pytest.raises(lib.WorkspaceError, match="token handle"):
        resolve_token_handle(project, "th-000000000001")

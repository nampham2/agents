"""High-level workflow helpers remove coordinator bookkeeping without weakening guards."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any
from unittest.mock import patch

import manage_workspace
import pytest
import workspace_documents
import workspace_lib
import workspace_operations
import workspace_session
from workspace_documents import append_record, document_snapshot, edit_document
from workspace_evidence import evidence_entries, selected_evidence_references
from workspace_journal import OperationError
from workspace_lib import (
    SPEC_CANONICAL_SECTIONS,
    WorkspaceConflict,
    WorkspaceError,
    allocate_project,
    record_evidence_result,
)
from workspace_operations import CloseOperationError, close_project, task_operation
from workspace_session import update_project_data, validated_project_context
from workspace_workflows import GATE_WORDS_ASK, workflow

from tests.conftest import MANAGER, REPO_ROOT, backdate_project


def invoke(arguments: list[str], *, stdin: str = "") -> tuple[int, str, str]:
    stdout = StringIO()
    stderr = StringIO()
    with (
        patch.object(sys, "argv", ["research-project", *arguments]),
        patch.object(sys, "stdin", StringIO(stdin)),
        redirect_stdout(stdout),
        redirect_stderr(stderr),
    ):
        code = manage_workspace.main()
    return code, stdout.getvalue(), stderr.getvalue()


def task(task_id: str, *, depends_on: list[str] | None = None) -> dict[str, object]:
    return {
        "id": task_id,
        "name": f"Complete {task_id}",
        "success_criteria": f"{task_id} is verified",
        "verification": "Run a real command",
        "depends_on": depends_on or [],
        "effect": {"kind": "none"},
        "outputs": [],
    }


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "workspace"
    root.mkdir()
    target = tmp_path / "target"
    target.mkdir()
    return allocate_project(root, title="Automated lifecycle", working_directory=target)


def fill_spec(project: Path) -> dict[str, Any]:
    snapshot = document_snapshot(project, "spec")
    sections = {heading: f"Content for {heading}." for heading, _ in SPEC_CANONICAL_SECTIONS}
    return edit_document(project, "spec", expected_sha256=snapshot["document_sha256"], sections=sections)


def plan(project: Path) -> dict[str, object]:
    fill_spec(project)
    return update_project_data(
        project,
        {"status": "PLANNING", "tasks": [task("T01"), task("T02", depends_on=["T01"])]},
        expected_revision=0,
    )


@pytest.fixture(params=["bin", "skills/project/scripts"])
def launcher(request: pytest.FixtureRequest) -> Path:
    return REPO_ROOT / "plugins/research" / request.param / "research-project"


def test_lazy_task_notes_and_retired_commands_through_both_hosts(tmp_path: Path, launcher: Path) -> None:
    initialized = subprocess.run(
        [str(launcher), "init", "--tag", "test", str(tmp_path / "workspace"), "--create-root",
         "--title", "Lean layout", "--working-directory", str(tmp_path)],
        text=True, capture_output=True, check=True,
    )
    project = Path(initialized.stdout.strip())
    assert {path.name for path in project.iterdir()} == {
        "project.json", "spec.md", "evidence.md", "memory-staging.md",
    }
    backdate_project(project)  # this test plans without alignment, which a policy-2 project cannot do
    plan(project)
    # Definitions and bounded reads do not create empty note files or directories.
    result = subprocess.run(
        [str(launcher), "context", str(project), "--validate"],
        text=True, capture_output=True, check=True,
    )
    assert json.loads(result.stdout)["validation"]["valid"] is True
    assert not (project / "tasks").exists()
    result = subprocess.run(
        [str(launcher), "append", str(project), "finding", "--task", "T01",
         "--body", "Worker finished; inspect src/parser.py before acceptance."],
        text=True, capture_output=True, check=True,
    )
    assert Path(json.loads(result.stdout)["path"]) == project / "tasks" / "T01.md"
    assert [path.name for path in (project / "tasks").iterdir()] == ["T01.md"]
    before = {path.relative_to(project): path.read_bytes() for path in project.rglob("*") if path.is_file()}
    for command in ("run-auto", "run-once", "run-parallel", "enable-execution"):
        refused = subprocess.run([str(launcher), command, str(project)], text=True, capture_output=True)
        assert refused.returncode == 2
        assert "invalid choice" in refused.stderr
    assert before == {path.relative_to(project): path.read_bytes() for path in project.rglob("*") if path.is_file()}
    assert not any((project / name).exists() for name in ("artifacts", "reviews", "execution"))


def test_idle_legacy_store_is_preserved_during_normal_work(project: Path) -> None:
    legacy = project / "execution"
    legacy.mkdir()
    config = legacy / "config.json"
    config.write_text('{"max_concurrent": 2}\n', encoding="utf-8")
    state = json.loads((project / "project.json").read_text(encoding="utf-8"))
    state["execution"]["ownership_generation"] = 3
    (project / "project.json").write_text(json.dumps(state), encoding="utf-8")
    original = config.read_bytes()
    plan(project)
    task_operation(project, "start", "T01", expected_revision=1)
    append_record(project, "finding", "Continue without the retired executor.", task_id="T01")
    assert config.read_bytes() == original
    assert [path.name for path in legacy.iterdir()] == ["config.json"]
    assert validated_project_context(project)["execution_active"] is False
    assert json.loads((project / "project.json").read_text(encoding="utf-8"))["execution"] == state["execution"]


def test_resume_context_keeps_constraints_after_heading_examples(project: Path, launcher: Path) -> None:
    plan(project)
    snapshot = document_snapshot(project, "spec")
    example = (
        "```markdown\n## Decision history\nExample only.\n```\n\n"
        "~~~markdown\n## Decision history\nAnother example.\n~~~\n\n"
        "### Decision history\nA nested heading.\n\n"
        "### Decision history examples\nA longer heading.\n"
    )
    constraint = "Preserve original input files."
    edit_document(project, "spec", expected_sha256=snapshot["document_sha256"], sections={
        "Current specification": example + "\n### Constraints\n" + constraint,
    })
    result = subprocess.run(
        [str(launcher), "context", str(project), "--validate"],
        text=True, capture_output=True, check=True,
    )
    context = json.loads(result.stdout)
    assert context["validation"]["valid"] is True
    assert example in context["spec"]
    assert constraint in context["spec"]
    assert "Project initialized" not in context["spec"]
    assert context["spec_truncated"] is False


def test_context_crlf_tokens_allow_guarded_edits_and_close(project: Path, launcher: Path) -> None:
    plan(project)
    task_operation(project, "start", "T01", expected_revision=1)
    first = record_evidence_result(project, "T01", [sys.executable, "-c", "pass"])
    task_operation(
        project, "finish", "T01", expected_revision=2, evidence_record_ids=[first.record_id], start_next="T02",
    )
    second = record_evidence_result(project, "T02", [sys.executable, "-c", "pass"])
    task_operation(project, "finish", "T02", expected_revision=3, evidence_record_ids=[second.record_id])
    edit_document(project, "reflection", expected_sha256="missing", body="# Reflection\n\nComplete.")
    for name in ("spec", "evidence", "reflection"):
        path = project / f"{name}.md"
        path.write_bytes(path.read_bytes().replace(b"\n", b"\r\n"))
    result = subprocess.run(
        [str(launcher), "context", str(project), "--validate"],
        text=True, capture_output=True, check=True,
    )
    context = json.loads(result.stdout)
    for name in ("spec", "evidence", "reflection"):
        assert context["documents"][name]["sha256"] == hashlib.sha256((project / f"{name}.md").read_bytes()).hexdigest()
    subprocess.run(
        [str(launcher), "edit", str(project), "spec", "--section", "Objective and audience",
         "--body", "Deliver verified work to maintainers.",
         "--expected-sha256", context["documents"]["spec"]["sha256"]],
        text=True, capture_output=True, check=True,
    )
    result = subprocess.run(
        [str(launcher), "close", str(project), "--expected-revision", str(context["revision"]),
         "--reflection", "# Reflection\n\nVerified and complete.\n\n## Retro\n\nNothing got in the way of this "
         "run. No reference was loaded without need. Plugin change: none. The close gate reads this section.",
         "--expected-reflection-sha256", context["documents"]["reflection"]["sha256"]],
        text=True, capture_output=True, check=True,
    )
    assert json.loads(result.stdout)["validation"]["valid"] is True


@pytest.mark.parametrize("exit_code", [0, 3])
def test_evidence_records_non_utf8_output_and_real_exit_code(project: Path, launcher: Path, exit_code: int) -> None:
    plan(project)
    script = (
        "import sys; sys.stdout.buffer.write(b'caf\\xc3\\xa9 \\xff\\n'); "
        "sys.stderr.buffer.write(b'error \\xfe\\n'); "
        f"sys.exit({exit_code})"
    )
    result = subprocess.run(
        [str(launcher), "record-evidence", str(project), "--task", "T01", "--json", "--",
         sys.executable, "-c", script],
        text=True, capture_output=True,
    )
    assert result.returncode == (0 if exit_code == 0 else 1), result.stderr
    record = json.loads(result.stdout)
    assert record["exit_code"] == exit_code
    assert record["passed"] is (exit_code == 0)
    entry = evidence_entries(project, record_id=record["record_id"], include_text=True)["entries"][0]
    assert entry["selectable"] is True
    assert entry["passed"] is (exit_code == 0)
    assert "café \\xff" in entry["text"]
    assert "error \\xfe" in entry["text"]


def test_complete_lifecycle_uses_structured_evidence_and_one_finish_transition(project: Path) -> None:
    plan(project)
    assert task_operation(project, "start", "T01", expected_revision=1)["revision"] == 2
    first = record_evidence_result(project, "T01", [sys.executable, "-c", "print('verified')"])
    finished = task_operation(
        project, "finish", "T01", expected_revision=2,
        evidence_record_ids=[first.record_id], start_next="T02",
    )
    assert finished["changed_tasks"] == [{"id": "T01", "status": "DONE"}, {"id": "T02", "status": "RUNNING"}]
    second = record_evidence_result(project, "T02", [sys.executable, "-c", "pass"])
    task_operation(project, "finish", "T02", expected_revision=3, evidence_record_ids=[second.record_id])
    closed = close_project(
        project, expected_revision=4,
        reflection="# Reflection\n\nOutcome complete. No known limitations.\n\n## Retro\n\nNothing got in the way "
        "of this run. No reference was loaded without need. Plugin change: none. The gate reads this section.\n",
        expected_reflection_sha256="missing",
    )
    assert closed["status"] == "DONE"
    assert closed["validation"]["valid"] is True


def test_failed_or_wrong_task_evidence_cannot_finish(project: Path) -> None:
    plan(project)
    task_operation(project, "start", "T01", expected_revision=1)
    failed = record_evidence_result(project, "T01", [sys.executable, "-c", "raise SystemExit(3)"])
    with pytest.raises(WorkspaceError, match="did not pass"):
        task_operation(project, "finish", "T01", expected_revision=2, evidence_record_ids=[failed.record_id])
    other = record_evidence_result(project, "T02", [sys.executable, "-c", "pass"])
    with pytest.raises(WorkspaceError, match="belongs to T02"):
        task_operation(project, "finish", "T01", expected_revision=2, evidence_record_ids=[other.record_id])


def test_evidence_listing_preserves_failure_and_pass(project: Path) -> None:
    plan(project)
    record_evidence_result(project, "T01", [sys.executable, "-c", "raise SystemExit(1)"])
    passed = record_evidence_result(project, "T01", [sys.executable, "-c", "pass"])
    result = evidence_entries(project, task_id="T01")
    assert [entry["passed"] for entry in result["entries"]] == [False, True]
    exact = evidence_entries(project, record_id=passed.record_id, include_text=True)
    assert exact["entries"][0]["record_id"] == passed.record_id
    assert "Exit code: 0" in exact["entries"][0]["text"]


def test_batch_spec_edit_preserves_history_and_rejects_stale_token(project: Path) -> None:
    before = (project / "spec.md").read_text(encoding="utf-8")
    result = fill_spec(project)
    after = (project / "spec.md").read_text(encoding="utf-8")
    assert "Project initialized" in before and "Project initialized" in after
    assert all(f"### {heading}" in after for heading, _ in SPEC_CANONICAL_SECTIONS)
    with pytest.raises(WorkspaceConflict, match="document conflict"):
        edit_document(
            project, "spec", expected_sha256=result["previous_sha256"],
            sections={"Objective and audience": "Changed"},
        )


def test_an_out_of_band_edit_names_the_token_to_reload(project: Path) -> None:
    """The refusal states what it wanted, what it found, and the command that returns the current token."""
    planning = project / "planning.md"
    planning.write_text("# Planning\n\nStatus: draft\n", encoding="utf-8")
    stale = validated_project_context(project)["tokens"]["planning"]
    # A second session writes the file out of band: no operation ran, so no record holds its token.
    planning.write_text("# Planning\n\nStatus: agreed\n", encoding="utf-8")
    fresh = validated_project_context(project)["tokens"]["planning"]
    assert fresh != stale
    request = {
        "id": "round-out-of-band",
        "expected_revision": 0,
        "tokens": {"planning": stale},
        # The intended text differs from what is on disk, so this is a real conflict, not a landed write.
        "planning": "# Planning\n\nStatus: draft\n",
    }
    with pytest.raises(OperationError) as refused:
        workflow(project, "round", request)
    message = str(refused.value)
    assert "document conflict: planning" in message
    assert f"expected token {stale}" in message
    assert f"found {fresh}" in message
    # The command the refusal names is the command that returns the token that then works.
    assert f"research-project context {project}" in message
    assert "supply tokens.planning as the current token" in message
    replay = workflow(
        project,
        "round",
        {**request, "tokens": {"planning": fresh}, "planning": planning.read_text(encoding="utf-8")},
    )
    assert replay["complete"] is True
    assert replay["tokens"]["planning"] == fresh


def test_section_edit_preserves_crlf_and_rejects_parent_heading(project: Path) -> None:
    fill_spec(project)
    path = project / "spec.md"
    path.write_bytes(path.read_bytes().replace(b"\n", b"\r\n"))
    snapshot = document_snapshot(project, "spec")
    edit_document(
        project, "spec", expected_sha256=snapshot["document_sha256"],
        sections={"Objective and audience": "Audience is maintainers."},
    )
    assert b"\r\n" in path.read_bytes()
    snapshot = document_snapshot(project, "spec")
    with pytest.raises(WorkspaceError, match="at or above"):
        edit_document(
            project, "spec", expected_sha256=snapshot["document_sha256"],
            sections={"Objective and audience": "## Escapes the section"},
        )


def test_decisions_and_findings_are_idempotent_and_preserve_notes(project: Path) -> None:
    plan(project)
    decision = append_record(project, "decision", "Use the guarded writer.", entry_id="decision-one")
    repeated = append_record(project, "decision", "Use the guarded writer.", entry_id="decision-one")
    assert decision["existing"] is False and repeated["existing"] is True
    with pytest.raises(WorkspaceConflict, match="different content"):
        append_record(project, "decision", "Different", entry_id="decision-one")
    notes = project / "tasks" / "T01.md"
    notes.parent.mkdir()
    notes.write_text("# Existing worker note\n\nHandle: worker-1\n", encoding="utf-8")
    append_record(project, "finding", "Parser behavior confirmed.", task_id="T01", entry_id="finding-one")
    assert "worker-1" in notes.read_text(encoding="utf-8")


def test_validated_context_combines_bounded_context_and_findings(project: Path) -> None:
    plan(project)
    result = validated_project_context(project)
    assert result["revision"] == 1
    assert result["validation"]["valid"] is True
    assert result["documents"]["spec"]["sha256"]
    assert result["roots"]["workspace"] == str(project)


@pytest.mark.parametrize("schema_version", [3, 4])
def test_fresh_session_reads_alignment_handoff_through_both_hosts(
    project: Path, launcher: Path, schema_version: int,
) -> None:
    state_path = project / "project.json"
    state = json.loads(state_path.read_text())
    if schema_version == 3:
        state["schema_version"] = 3
        del state["execution"]
        state_path.write_text(json.dumps(state), encoding="utf-8")
    before = {name: (project / name).read_bytes() for name in ("project.json", "spec.md", "evidence.md")}
    context = json.loads(subprocess.run(
        [str(launcher), "context", str(project), "--validate"],
        text=True, capture_output=True, check=True,
    ).stdout)
    assert context["documents"]["handoff"] == {
        "path": str(project / "handoff.md"), "exists": False, "sha256": "missing",
    }
    body = (
        "# Handoff\n\nRevision: 0; phase: ALIGNING.\n"
        f"Specification SHA-256: {context['documents']['spec']['sha256']}\n\n"
        "## Next action\nAsk which audience the report should address.\n\n"
        "## Open decisions\nRequirements and architecture agreement are pending.\n\n"
        "## Ownership and effects\nNo workers, commands or external effects.\n"
    )
    saved = json.loads(subprocess.run(
        [str(launcher), "edit", str(project), "handoff", "--body-file", "-",
         "--expected-sha256", "missing"],
        input=body, text=True, capture_output=True, check=True,
    ).stdout)
    # Separate processes share only durable files, as an outgoing and incoming session would.
    resumed = json.loads(subprocess.run(
        [str(launcher), "context", str(project), "--validate"],
        text=True, capture_output=True, check=True,
    ).stdout)
    note = json.loads(subprocess.run(
        [str(launcher), "read", str(project), "handoff"],
        text=True, capture_output=True, check=True,
    ).stdout)
    assert resumed["validation"]["valid"] is True
    assert resumed["status"] == "ALIGNING" and resumed["revision"] == 0
    assert resumed["documents"]["handoff"]["sha256"] == saved["document_sha256"] == note["document_sha256"]
    assert note["text"] == body
    assert "Ask which audience" not in json.dumps(resumed)
    assert before == {name: (project / name).read_bytes() for name in before}


def test_handoff_preserves_running_task_partial_work_and_failed_evidence(project: Path) -> None:
    plan(project)
    task_operation(project, "start", "T01", expected_revision=1)
    failed = record_evidence_result(project, "T01", [sys.executable, "-c", "raise SystemExit(1)"])
    state_path = project / "project.json"
    state = json.loads(state_path.read_text())
    target_file = Path(state["working_directory"]) / "partial.txt"
    target_file.write_text("Incomplete output.\n", encoding="utf-8")
    before_state = state_path.read_bytes()
    before_evidence = (project / "evidence.md").read_bytes()
    context = validated_project_context(project)
    note = (
        f"# Handoff\n\nRevision: {context['revision']}\n"
        f"Specification SHA-256: {context['documents']['spec']['sha256']}\n"
        f"T01 remains unfinished; partial.txt is agent work. Check {failed.record_id}, which failed.\n"
        "Worker and command ownership: all stopped. Next: fix the partial output.\n"
    )
    saved = edit_document(project, "handoff", expected_sha256="missing", body=note)
    assert state_path.read_bytes() == before_state
    assert (project / "evidence.md").read_bytes() == before_evidence
    assert target_file.read_text() == "Incomplete output.\n"
    assert validated_project_context(project)["tasks"][0]["status"] == "RUNNING"
    # Subsequent canonical changes stay visible; the note cannot assert freshness or override them.
    append_record(project, "decision", "The user changed the audience.")
    current = validated_project_context(project)
    assert current["documents"]["spec"]["sha256"] != context["documents"]["spec"]["sha256"]
    assert current["documents"]["handoff"]["sha256"] == saved["document_sha256"]
    assert evidence_entries(project, record_id=failed.record_id)["entries"][0]["passed"] is False


def test_handoff_guarded_replacement_pagination_and_cli_errors(project: Path) -> None:
    body = "# Handoff\n\n" + "Necessary continuation detail.\n" * 200
    code, output, err = invoke([
        "edit", str(project), "handoff", "--body-file", "-", "--expected-sha256", "missing",
    ], stdin=body)
    assert code == 0, err
    token = json.loads(output)["document_sha256"]
    code, output, _ = invoke(["read", str(project), "handoff"])
    first = json.loads(output)
    assert code == 0 and first["truncated"]
    code, output, _ = invoke(["read", str(project), "handoff", "--offset", str(first["next_offset"])])
    assert code == 0 and first["text"] + json.loads(output)["text"] == body
    code, _, err = invoke([
        "edit", str(project), "handoff", "--body", "Stale writer", "--expected-sha256", "missing",
    ])
    assert code == 1 and "document conflict: handoff" in err
    assert "--expected-sha256" in err and f"research-project context {project}" in err
    assert (project / "handoff.md").read_text() == body
    assert invoke([
        "edit", str(project), "handoff", "--body", "  ", "--expected-sha256", token,
    ])[0] == 1
    assert invoke(["read", str(project), "handoff", "--section", "Next"])[0] == 1
    updated = "# Handoff\n\nUpdated.\n"
    code, _, err = invoke([
        "edit", str(project), "handoff", "--body", updated, "--expected-sha256", token,
    ])
    assert code == 1
    assert f"from {len(body)} to {len(updated)}" in err
    assert "--force" in err
    assert (project / "handoff.md").read_text() == body
    code, output, _ = invoke([
        "edit", str(project), "handoff", "--body", updated, "--expected-sha256", token, "--force",
    ])
    assert code == 0
    assert json.loads(output)["previous_sha256"] == token
    assert document_snapshot(project, "handoff")["text"] == updated


def test_handoff_cannot_release_executor_ownership(project: Path) -> None:
    saved = edit_document(project, "handoff", expected_sha256="missing", body="Previous checkpoint.")
    state_path = project / "project.json"
    state = json.loads(state_path.read_text())
    state["execution"]["coordinator_run"] = "still-running"
    state_path.write_text(json.dumps(state), encoding="utf-8")
    before = state_path.read_bytes()
    with pytest.raises(WorkspaceError, match="execution is active"):
        edit_document(project, "handoff", expected_sha256=saved["document_sha256"], body="Ready to resume.")
    assert state_path.read_bytes() == before
    assert document_snapshot(project, "handoff")["text"] == "Previous checkpoint.\n"


def test_task_block_skip_and_revision_guards(project: Path) -> None:
    plan(project)
    blocked = task_operation(project, "block", "T01", expected_revision=1, reason="Need input")
    assert blocked["changed_tasks"][0]["status"] == "BLOCKED"
    with pytest.raises(WorkspaceError, match="revision conflict"):
        task_operation(project, "start", "T01", expected_revision=1)
    assert task_operation(project, "start", "T01", expected_revision=2)["status"] == "EXECUTING"
    skipped = task_operation(project, "skip", "T01", expected_revision=3, reason="Withdrawn")
    assert skipped["changed_tasks"][0]["status"] == "SKIPPED"


@pytest.mark.parametrize("schema_version", [3, 4])
def test_review_corrections_resume_through_both_hosts(
    project: Path, launcher: Path, schema_version: int,
) -> None:
    state_path = project / "project.json"
    if schema_version == 3:
        state = json.loads(state_path.read_text())
        state["schema_version"] = 3
        del state["execution"]
        state_path.write_text(json.dumps(state), encoding="utf-8")
    plan(project)
    task_operation(project, "start", "T01", expected_revision=1)
    for revision, task_id, successor in ((2, "T01", "T02"), (3, "T02", None)):
        evidence = record_evidence_result(project, task_id, [sys.executable, "-c", "assert 1 + 1 == 2"])
        task_operation(
            project, "finish", task_id, expected_revision=revision,
            evidence_record_ids=[evidence.record_id], start_next=successor,
        )
    reviewed = update_project_data(project, {
        "status": "REVIEW", "review": {"required": True, "status": "pending"},
    }, expected_revision=4)
    update_project_data(project, {"tasks": [
        task("T03", depends_on=["T02"]),
        task("T04", depends_on=["T03"]),
        {**task("T05"), "effect": {"kind": "external", "description": "Publish correction"}},
    ]}, expected_revision=5)
    before = state_path.read_bytes()
    # Resuming review must preserve the dependency, authorization and stale-revision guards.
    for task_id, revision in (("T04", 6), ("T05", 6), ("T03", 5)):
        refused = subprocess.run([
            str(launcher), "task", str(project), "start", task_id, "--expected-revision", str(revision),
        ], text=True, capture_output=True)
        assert refused.returncode == 1, refused.stdout
        assert state_path.read_bytes() == before
    started = subprocess.run([
        str(launcher), "task", str(project), "start", "T03", "--expected-revision", "6",
    ], text=True, capture_output=True, check=True)
    result = json.loads(started.stdout)
    assert result["status"] == "EXECUTING"
    assert result["selected_task"]["status"] == "RUNNING"
    current = json.loads(state_path.read_text())
    assert current["tasks"][:2] == reviewed["tasks"]
    assert current["review"] == reviewed["review"]
    assert current["current_tasks"] == ["T03"]
    assert validated_project_context(project)["validation"]["valid"] is True


def test_cli_accepts_stdin_updates_and_validated_context(project: Path) -> None:
    fill_spec(project)
    backdate_project(project)  # a subprocess reads the production cutoff; this test plans without alignment
    patch = json.dumps({"status": "PLANNING", "tasks": [task("T01")]})
    updated = subprocess.run(
        [sys.executable, str(MANAGER), "update", str(project), "-", "--expected-revision", "0", "--json"],
        input=patch, text=True, capture_output=True, check=True,
    )
    assert json.loads(updated.stdout)["revision"] == 1
    context = subprocess.run(
        [sys.executable, str(MANAGER), "context", str(project), "--validate"],
        text=True, capture_output=True, check=True,
    )
    assert json.loads(context.stdout)["validation"]["valid"] is True


def test_cli_rejects_non_object_stdin_and_incompatible_context(project: Path) -> None:
    invalid = subprocess.run(
        [sys.executable, str(MANAGER), "update", str(project), "-", "--expected-revision", "0"],
        input="[]", text=True, capture_output=True,
    )
    assert invalid.returncode == 1
    assert "must be an object" in invalid.stderr
    invalid_context = subprocess.run(
        [sys.executable, str(MANAGER), "context", str(project), "--validate", "--task", "T01"],
        text=True, capture_output=True,
    )
    assert invalid_context.returncode == 1
    assert "cannot be combined" in invalid_context.stderr


def test_in_process_cli_covers_the_automated_lifecycle(project: Path) -> None:
    snapshot = document_snapshot(project, "spec")
    sections = {heading: heading for heading, _ in SPEC_CANONICAL_SECTIONS}
    code, output, _ = invoke([
        "edit", str(project), "spec", "--sections-json", "-", "--expected-sha256",
        snapshot["document_sha256"],
    ], stdin=json.dumps(sections))
    assert code == 0 and json.loads(output)["document"] == "spec"
    code, output, _ = invoke(
        ["update", str(project), "-", "--expected-revision", "0", "--json"],
        stdin=json.dumps({"status": "PLANNING", "tasks": [task("T01")]}),
    )
    assert code == 0 and json.loads(output)["revision"] == 1
    assert invoke(["context", str(project), "--validate"])[0] == 0
    assert invoke(["read", str(project), "spec", "--outline"])[0] == 0
    assert invoke(["append", str(project), "decision", "--body", "Decision", "--entry-id", "cli-decision"])[0] == 0
    assert invoke([
        "append", str(project), "finding", "--task", "T01", "--body", "Finding", "--entry-id", "cli-finding",
    ])[0] == 0
    assert invoke(["read", str(project), "notes", "--task", "T01"])[0] == 0
    assert invoke(["task", str(project), "start", "T01", "--expected-revision", "1"])[0] == 0
    code, output, _ = invoke([
        "record-evidence", str(project), "--task", "T01", "--json", "--",
        sys.executable, "-c", "pass",
    ])
    assert code == 0
    record_id = json.loads(output)["record_id"]
    assert invoke(["read", str(project), "evidence", "--entries", "--task", "T01"])[0] == 0
    assert invoke([
        "task", str(project), "finish", "T01", "--evidence", record_id, "--expected-revision", "2",
    ])[0] == 0
    code, output, _ = invoke([
        "close", str(project), "--expected-revision", "3", "--reflection", "# Reflection\n\nDone.",
        "--expected-reflection-sha256", "missing",
    ])
    assert code == 0 and json.loads(output)["status"] == "DONE"


def test_cli_validation_errors_are_actionable(project: Path) -> None:
    assert invoke(["update", str(project), "-", "--expected-revision", "0"], stdin="{")[0] == 1
    assert invoke(["update", str(project), "-", "--expected-revision", "0"], stdin="[]")[0] == 1
    assert invoke(["context", str(project), "--validate", "--task", "T01"])[0] == 1
    snapshot = document_snapshot(project, "spec")
    assert invoke([
        "edit", str(project), "spec", "--sections-json", "-", "--section", "x",
        "--expected-sha256", snapshot["document_sha256"],
    ], stdin="{}")[0] == 1
    assert invoke(["edit", str(project), "spec", "--expected-sha256", snapshot["document_sha256"]])[0] == 1
    assert invoke([
        "edit", str(project), "reflection", "--section", "x", "--body", "x",
        "--expected-sha256", "missing",
    ])[0] == 1
    assert invoke(["append", str(project), "finding", "--body", "x"])[0] == 1
    assert invoke(["append", str(project), "decision", "--task", "T01", "--body", "x"])[0] == 1


def test_cli_document_body_files_and_remaining_read_guards(project: Path, tmp_path: Path) -> None:
    assert invoke(["read", str(project), "reflection", "--section", "x"])[0] == 1
    snapshot = document_snapshot(project, "spec")
    assert invoke([
        "edit", str(project), "spec", "--sections-json", "-", "--expected-sha256",
        snapshot["document_sha256"],
    ], stdin=json.dumps({"Objective and audience": 1}))[0] == 1
    assert invoke([
        "edit", str(project), "reflection", "--expected-sha256", "missing",
    ])[0] == 1
    body_file = tmp_path / "body.md"
    body_file.write_text("Updated objective.", encoding="utf-8")
    code, output, _ = invoke([
        "edit", str(project), "spec", "--section", "Current specification", "--body-file", str(body_file),
        "--expected-sha256", snapshot["document_sha256"],
    ])
    assert code == 0 and json.loads(output)["document"] == "spec"
    reflection_file = tmp_path / "reflection.md"
    reflection_file.write_text("# Reflection\n\nChecked.", encoding="utf-8")
    close_result = {"validation": {"valid": True}, "status": "DONE"}
    with patch.object(manage_workspace, "close_project", return_value=close_result) as mocked_close:
        code, output, _ = invoke([
            "close", str(project), "--expected-revision", "0", "--reflection-file", str(reflection_file),
            "--expected-reflection-sha256", "missing",
        ])
    assert code == 0 and json.loads(output)["status"] == "DONE"
    assert mocked_close.call_args.kwargs["reflection"] == "# Reflection\n\nChecked."


def test_document_and_evidence_error_contracts(project: Path) -> None:
    with pytest.raises(WorkspaceError, match="safe task"):
        document_snapshot(project, "notes", task_id="../bad")
    with pytest.raises(WorkspaceError, match="unknown task"):
        document_snapshot(project, "notes", task_id="T99")
    with pytest.raises(WorkspaceError, match="document must"):
        document_snapshot(project, "other")
    with pytest.raises(WorkspaceError, match="offset"):
        document_snapshot(project, "spec", offset=-1)
    assert document_snapshot(project, "reflection")["exists"] is False
    assert document_snapshot(project, "spec", outline=True)["headings"]
    with pytest.raises(WorkspaceError, match="beyond"):
        document_snapshot(project, "spec", offset=100000)
    with pytest.raises(WorkspaceError, match="exactly one"):
        edit_document(
            project, "spec", expected_sha256=document_snapshot(project, "spec")["document_sha256"],
            sections={"Missing": "body"},
        )
    with pytest.raises(WorkspaceError, match="must not be empty"):
        edit_document(
            project, "spec", expected_sha256=document_snapshot(project, "spec")["document_sha256"], sections={},
        )
    with pytest.raises(WorkspaceError, match="exactly one"):
        edit_document(project, "spec", expected_sha256="x", body="x", sections={"x": "x"})
    with pytest.raises(WorkspaceError, match="sections mapping"):
        edit_document(project, "spec", expected_sha256="x", body="x")
    with pytest.raises(WorkspaceError, match="reflection edits"):
        edit_document(project, "reflection", expected_sha256="missing", sections={"x": "x"})
    with pytest.raises(WorkspaceError, match="editable document"):
        edit_document(project, "other", expected_sha256="x", body="x")
    with pytest.raises(WorkspaceError, match="must not be empty"):
        edit_document(project, "reflection", expected_sha256="missing", body="")
    with pytest.raises(WorkspaceError, match="must not be empty"):
        append_record(project, "decision", "")
    assert append_record(project, "decision", "generated id")["entry_id"].startswith("entry-")
    with pytest.raises(WorkspaceError, match="entry ID"):
        append_record(project, "decision", "x", entry_id="Bad ID")
    with pytest.raises(WorkspaceError, match="record kind"):
        append_record(project, "other", "x")
    with pytest.raises(WorkspaceError, match="choose task"):
        evidence_entries(project, task_id="T01", step="report")
    with pytest.raises(WorkspaceError, match="limit"):
        evidence_entries(project, limit=0)
    with pytest.raises(WorkspaceError, match="unknown task"):
        evidence_entries(project, task_id="T99")
    with pytest.raises(WorkspaceError, match="unknown closure"):
        evidence_entries(project, step="bad")
    with pytest.raises(WorkspaceError, match="exactly one"):
        evidence_entries(project, record_id="ev-00000000000000000000000000000000")
    with pytest.raises(WorkspaceError, match="at least one"):
        selected_evidence_references(project, "T01", [])
    update_project_data(project, {"status": "PLANNING", "tasks": [task("T01")]}, expected_revision=0)
    with pytest.raises(WorkspaceError, match="unknown task"):
        task_operation(project, "start", "T99", expected_revision=1)
    with pytest.raises(WorkspaceError, match="non-empty reason"):
        task_operation(project, "block", "T01", expected_revision=1, reason="")
    with pytest.raises(WorkspaceError, match="task action"):
        task_operation(project, "other", "T01", expected_revision=1)
    with pytest.raises(WorkspaceError, match="requires --expected"):
        close_project(project, expected_revision=0, reflection="x")


def test_document_filesystem_and_active_execution_errors(project: Path) -> None:
    spec = project / "spec.md"
    spec.write_bytes(b"\xff")
    with pytest.raises(WorkspaceError, match="cannot read"):
        document_snapshot(project, "spec")
    spec.write_text("# x\n\n## Current specification\n\nx\n\n## Decision history\n\nx\n", encoding="utf-8")
    state = json.loads((project / "project.json").read_text(encoding="utf-8"))
    state["execution"]["coordinator_run"] = "active"
    (project / "project.json").write_text(json.dumps(state), encoding="utf-8")
    with pytest.raises(WorkspaceError, match="execution is active"):
        edit_document(
            project, "spec", expected_sha256=document_snapshot(project, "spec")["document_sha256"],
            sections={"Current specification": "x"},
        )
    with pytest.raises(WorkspaceError, match="execution is active"):
        append_record(project, "decision", "x")


def test_document_os_errors_are_normalized(project: Path) -> None:
    fill_spec(project)
    snapshot = document_snapshot(project, "spec")
    with patch.object(workspace_documents, "atomic_write_text", side_effect=OSError("disk full")):
        with pytest.raises(WorkspaceError, match="cannot write"):
            edit_document(
                project, "spec", expected_sha256=snapshot["document_sha256"],
                sections={"Objective and audience": "x"},
            )
        with pytest.raises(WorkspaceError, match="cannot write"):
            append_record(project, "decision", "x")


def test_overlapping_sections_bad_structure_and_symlink_escape(project: Path, tmp_path: Path) -> None:
    fill_spec(project)
    snapshot = document_snapshot(project, "spec")
    with pytest.raises(WorkspaceError, match="overlap"):
        edit_document(
            project,
            "spec",
            expected_sha256=snapshot["document_sha256"],
            sections={"Current specification": "parent", "Objective and audience": "child"},
        )
    (project / "spec.md").write_text(
        "# Current specification\n\nbody\n\n## Decision history\n\nhistory\n", encoding="utf-8"
    )
    snapshot = document_snapshot(project, "spec")
    sections = {heading: heading for heading, _ in SPEC_CANONICAL_SECTIONS}
    with pytest.raises(WorkspaceError, match="level-two"):
        edit_document(project, "spec", expected_sha256=snapshot["document_sha256"], sections=sections)
    external = tmp_path / "outside.md"
    external.write_text("outside", encoding="utf-8")
    (project / "spec.md").unlink()
    (project / "spec.md").symlink_to(external)
    with pytest.raises(WorkspaceError, match="escapes"):
        document_snapshot(project, "spec")


def test_append_retry_finds_a_nonfinal_entry(project: Path) -> None:
    plan(project)
    append_record(project, "decision", "first", entry_id="first-entry")
    append_record(project, "decision", "second", entry_id="second-entry")
    assert append_record(project, "decision", "first", entry_id="first-entry")["existing"] is True
    with pytest.raises(WorkspaceConflict, match="different content"):
        append_record(project, "decision", "fir", entry_id="first-entry")


def test_evidence_metadata_ambiguity_duplicates_and_pagination(project: Path) -> None:
    plan(project)
    first = record_evidence_result(project, "T01", [sys.executable, "-c", "pass"])
    second = record_evidence_result(project, "T01", [sys.executable, "-c", "pass"])
    page = evidence_entries(project, task_id="T01", limit=1)
    assert page["next_offset"] == 1
    assert evidence_entries(project, task_id="T01", offset=1, limit=1)["entries"][0]["record_id"] == second.record_id
    with pytest.raises(WorkspaceError, match="duplicate"):
        selected_evidence_references(project, "T01", [first.record_id, first.record_id])
    path = project / "evidence.md"
    text = path.read_text(encoding="utf-8")
    path.write_text(text.replace(first.reference["anchor"], "evidence-00000000000000000000000000000000", 1))
    with pytest.raises(WorkspaceError, match="malformed"):
        selected_evidence_references(project, "T01", [first.record_id])
    duplicate = path.read_text(encoding="utf-8")
    path.write_text(duplicate + duplicate[duplicate.index("## T01"):], encoding="utf-8")
    with pytest.raises(WorkspaceError, match="exactly one"):
        selected_evidence_references(project, "T01", [second.record_id])


def test_evidence_label_and_start_next_guards(project: Path) -> None:
    plan(project)
    task_operation(project, "start", "T01", expected_revision=1)
    result = record_evidence_result(project, "T01", [sys.executable, "-c", "pass"])
    path = project / "evidence.md"
    path.write_text(path.read_text(encoding="utf-8").replace("Exit code: 0 (passed)", "Exit code: 0 (FAILED)"))
    with pytest.raises(WorkspaceError, match="malformed"):
        selected_evidence_references(project, "T01", [result.record_id])
    path.write_text(path.read_text(encoding="utf-8").replace("Exit code: 0 (FAILED)", "Exit code: 0 (passed)"))
    with pytest.raises(WorkspaceError, match="different task"):
        task_operation(
            project,
            "finish",
            "T01",
            expected_revision=2,
            evidence_record_ids=[result.record_id],
            start_next="T01",
        )


def test_evidence_change_guard_and_context_revision_conflict(project: Path) -> None:
    plan(project)
    task_operation(project, "start", "T01", expected_revision=1)
    result = record_evidence_result(project, "T01", [sys.executable, "-c", "pass"])
    first = [{"root": "workspace", "path": "evidence.md", "anchor": result.reference["anchor"]}]
    second = [{"root": "workspace", "path": "evidence.md", "anchor": "changed"}]
    with patch.object(workspace_operations, "selected_evidence_references", side_effect=[first, second]):
        with pytest.raises(WorkspaceError, match="changed before"):
            task_operation(project, "finish", "T01", expected_revision=2, evidence_record_ids=[result.record_id])
    with patch.object(workspace_session, "project_context", return_value={"revision": -1}):
        with pytest.raises(WorkspaceError, match="changed while"):
            validated_project_context(project)


def test_remaining_mapping_and_close_branches(project: Path) -> None:
    bad_patch: Any = []
    with pytest.raises(WorkspaceError, match="JSON object"):
        update_project_data(project, bad_patch, expected_revision=0)
    with pytest.raises(WorkspaceError):
        close_project(project, expected_revision=0)


def test_close_reports_saved_reflection_when_state_commit_fails(project: Path) -> None:
    plan(project)
    with pytest.raises(WorkspaceConflict, match="revision conflict"):
        close_project(
            project,
            expected_revision=0,
            reflection="# Stale reflection",
            expected_reflection_sha256="missing",
        )
    assert not (project / "reflection.md").exists()

    with patch.object(workspace_operations, "commit_state", side_effect=WorkspaceConflict("revision race")):
        with pytest.raises(CloseOperationError) as caught:
            close_project(
                project,
                expected_revision=1,
                reflection="# Saved reflection",
                expected_reflection_sha256="missing",
            )
    assert caught.value.result["reflection_saved"] is True
    assert caught.value.result["committed"] is False
    assert caught.value.result["state"] == {"revision": 1, "status": "PLANNING"}
    assert (project / "reflection.md").read_text(encoding="utf-8") == "# Saved reflection\n"

    with patch.object(manage_workspace, "close_project", side_effect=caught.value):
        code, output, error = invoke(["close", str(project), "--expected-revision", "1"])
    assert code == 1
    assert json.loads(output)["reflection_saved"] is True
    assert "state was not committed" in error


def test_close_reports_a_commit_that_landed_before_index_failure(project: Path) -> None:
    plan(project)
    task_operation(project, "start", "T01", expected_revision=1)
    first = record_evidence_result(project, "T01", [sys.executable, "-c", "pass"])
    task_operation(
        project,
        "finish",
        "T01",
        expected_revision=2,
        evidence_record_ids=[first.record_id],
        start_next="T02",
    )
    second = record_evidence_result(project, "T02", [sys.executable, "-c", "pass"])
    task_operation(project, "finish", "T02", expected_revision=3, evidence_record_ids=[second.record_id])

    with patch.object(workspace_lib, "_rebuild_index_after_commit", side_effect=WorkspaceError("index unavailable")):
        with pytest.raises(CloseOperationError) as caught:
            close_project(
                project,
                expected_revision=4,
                reflection="# Reflection\n\nVerified.",
                expected_reflection_sha256="missing",
            )
    assert caught.value.result["committed"] is True
    assert caught.value.result["revision"] == 5
    assert caught.value.result["recovery"].startswith("run rebuild-index")
    state = json.loads((project / "project.json").read_text(encoding="utf-8"))
    assert state["status"] == "DONE"


@pytest.mark.parametrize("scenario,max_calls,max_bytes", [
    ("ordinary", 19, 30000),
    ("routine-correction", 21, 32000),
    ("interrupted", 28, 45000),
])
def test_automated_cli_lifecycle_interaction_budget(
    project: Path, scenario: str, max_calls: int, max_bytes: int,
) -> None:
    """Scripted user agreement and agent bookkeeping from initialized workspace through closure.

    Count command arguments/stdin as well as results. Implementation writes and user/model reasoning
    are not measured. Human confirmations below are fixture inputs, not inferred by the CLI.
    """
    observations: list[str] = []
    requests: list[str] = []

    def call(arguments: list[str], *, stdin: str = "", expected: int = 0) -> dict[str, Any]:
        code, output, error = invoke(arguments, stdin=stdin)
        assert code == expected, error
        requests.append(json.dumps(arguments) + stdin)
        observations.append(output + error)
        return json.loads(output)

    context = call(["context", str(project), "--validate"])
    target = Path(context["working_directory"])
    tokens = {name: item["sha256"] for name, item in context["documents"].items()}
    revision = context["revision"]

    def edit(document: str, body: str) -> None:
        result = call([
            "edit", str(project), document, "--body-file", "-", "--expected-sha256", tokens[document],
        ], stdin=body)
        tokens[document] = result["document_sha256"]

    def checkpoint(phase: str, next_action: str, session: str = "working") -> None:
        edit("handoff", (
            f"# Continuation\nSession state: {session}\nPhase: {phase}; revision: {revision}\n"
            f"Spec: {tokens['spec']}\nPlanning: {tokens['planning']}\n"
            f"Next: {next_action}\nRead spec.md constraints and planning.md A1.\n"
            "No workers or external effects; commands observed terminal. Prior lessons: no candidates.\n"
        ))

    # A precise request needs zero interview questions, but still records explicit confirmation.
    sections = {heading: f"Fixture agreement: {heading}." for heading, _ in SPEC_CANONICAL_SECTIONS}
    sections["Objective and audience"] = "Produce three verified local fixture files."
    sections["Success and verification criteria"] = "Each task file must contain its task ID exactly."
    sections["Constraints and important assumptions"] = "Preserve unrelated files; no external effects."
    sections["Deliverables and roots"] = "Target: T01.txt, T02.txt, T03.txt. Workspace: planning.md A1."
    result = call([
        "edit", str(project), "spec", "--sections-json", "-", "--expected-sha256", tokens["spec"],
    ], stdin=json.dumps(sections))
    tokens["spec"] = result["document_sha256"]
    result = call(["append", str(project), "decision", "--body",
                   "Fixture user confirmed requirements. Current workspace has no memory candidates."])
    tokens["spec"] = result["document_sha256"]
    checkpoint("ALIGNING", "Review design A1.")

    planning = (
        "# Planning A1\nStatus: draft\n"
        "One module writes three local text files, preserving unrelated paths. "
        "Sequential tasks verify exact text; failed assertions require correction. "
        "No migration or external actions. Effort: low overall.\n"
    )
    edit("planning", planning)
    checkpoint("ALIGNING", "Await fixture user's planning A1 confirmation.", "waiting")
    # The simulated user confirms this concrete proposal, rather than a task runner granting consent.
    edit("planning", planning.replace("Status: draft", "Status: agreed"))
    result = call(["append", str(project), "decision", "--body",
                   "Fixture user confirmed planning A1 and its effort; no external actions authorized."])
    tokens["spec"] = result["document_sha256"]
    tasks = [{
        **task(task_id, depends_on=[f"T0{index - 1}"] if index > 1 else []),
        "success_criteria": f"{task_id}.txt contains exactly {task_id}",
        "verification": "Assert exact file contents",
        "effect": {"kind": "local_write", "description": f"Write {task_id}.txt"},
        "outputs": [{"root": "target", "path": f"{task_id}.txt", "required": True}],
    } for index, task_id in enumerate(("T01", "T02", "T03"), 1)]
    result = call(["update", str(project), "-", "--expected-revision", str(revision), "--json"],
                  stdin=json.dumps({"status": "PLANNING", "tasks": tasks}))
    revision = result["revision"]
    checkpoint("PLANNING", "Start T01; continue through the agreed tasks in this session.")
    result = call(["task", str(project), "start", "T01", "--expected-revision", str(revision)])
    revision = result["revision"]
    failed_id = None
    for index, task_id in enumerate(("T01", "T02", "T03")):
        check = [
            "record-evidence", str(project), "--task", task_id, "--json", "--", sys.executable, "-c",
            f"from pathlib import Path; assert Path('{task_id}.txt').read_text() == '{task_id}'",
        ]
        if task_id == "T02" and scenario != "ordinary":
            (target / "T02.txt").write_text("typo", encoding="utf-8")
            failed = call(check, expected=1)
            failed_id = failed["record_id"]
            call(["append", str(project), "finding", "--task", task_id, "--body",
                  f"Exact-text check {failed_id} failed. Correct typo; assignment and criteria unchanged."])
            if scenario == "interrupted":
                checkpoint("EXECUTING", f"Fix T02.txt after failed check {failed_id}; partial file is agent work.")
                # A new session recovers from files; no whole history read or repeated agreement.
                resumed = call(["context", str(project), "--validate"])
                note = call(["read", str(project), "handoff"])
                assert note["document_sha256"] == resumed["documents"]["handoff"]["sha256"]
                assert failed_id in note["text"]
                design = call(["read", str(project), "planning"])
                assert "Status: agreed" in design["text"]
                assignment = call(["context", str(project), "--task", task_id, "--task-only"])
                assert assignment["selected_task"]["status"] == "RUNNING"
                failed_entry = call(["read", str(project), "evidence", "--entry", failed_id])
                assert failed_entry["entries"][0]["passed"] is False
                tokens = {name: item["sha256"] for name, item in resumed["documents"].items()}
                revision = resumed["revision"]
                checkpoint("EXECUTING", "Continue T02 after inspecting the partial file and failed check.")
        (target / f"{task_id}.txt").write_text(task_id, encoding="utf-8")
        evidence = call(check)
        finish = [
            "task", str(project), "finish", task_id, "--evidence", evidence["record_id"],
            "--expected-revision", str(revision),
        ]
        if index < 2:
            finish.extend(["--start-next", f"T0{index + 2}"])
        result = call(finish)
        revision = result["revision"]
    closed = call([
        "close", str(project), "--expected-revision", str(revision),
        "--reflection", "# Reflection\n\nAll files verified. No reusable new lessons or pending staging.",
        "--expected-reflection-sha256", tokens["reflection"],
    ])
    assert closed["validation"]["valid"]
    revision = closed["revision"]
    checkpoint("DONE", "No open work; all three exact-text checks passed.")
    assert all((target / f"{task_id}.txt").read_text() == task_id for task_id in ("T01", "T02", "T03"))
    if failed_id is not None:
        assert evidence_entries(project, record_id=failed_id)["entries"][0]["passed"] is False
    metrics = {
        "scenario": scenario, "observations": len(observations),
        "input_bytes": sum(len(item.encode()) for item in requests),
        "output_bytes": sum(len(item.encode()) for item in observations),
    }
    assert metrics["observations"] <= max_calls
    assert metrics["input_bytes"] + metrics["output_bytes"] <= max_bytes
    print(json.dumps(metrics, sort_keys=True))


NOTE = "verification ran while drafting; no separate start"


def _state(project: Path) -> dict[str, Any]:
    return json.loads((project / "project.json").read_text(encoding="utf-8"))


def _status(project: Path, task_id: str) -> str:
    return next(item for item in _state(project)["tasks"] if item["id"] == task_id)["status"]


def _evidence(project: Path, task_id: str) -> str:
    return record_evidence_result(project, task_id, [sys.executable, "-c", "pass"]).record_id


def test_a_todo_task_finishes_directly_when_nothing_is_running(project: Path) -> None:
    plan(project)
    result = task_operation(
        project, "finish", "T01", expected_revision=1, evidence_record_ids=[_evidence(project, "T01")],
    )
    assert result["changed_tasks"] == [{"id": "T01", "status": "DONE"}]
    finished = next(item for item in _state(project)["tasks"] if item["id"] == "T01")
    assert finished["status"] == "DONE"
    assert _state(project)["current_tasks"] == []
    # A direct finish never started the task, so it records no start of its own.
    assert "started_at" not in finished


def test_a_direct_finish_is_refused_while_another_task_is_running(project: Path) -> None:
    plan(project)
    task_operation(project, "start", "T01", expected_revision=1)
    with pytest.raises(
        WorkspaceError,
        match="direct TODO -> DONE needs no task RUNNING before the commit; running: T01",
    ):
        task_operation(
            project, "finish", "T02", expected_revision=2, evidence_record_ids=[_evidence(project, "T02")],
        )
    assert _status(project, "T02") == "TODO"


def test_a_direct_finish_can_start_the_next_task(project: Path) -> None:
    plan(project)
    result = task_operation(
        project, "finish", "T01", expected_revision=1,
        evidence_record_ids=[_evidence(project, "T01")], start_next="T02",
    )
    assert result["changed_tasks"] == [{"id": "T01", "status": "DONE"}, {"id": "T02", "status": "RUNNING"}]
    assert _state(project)["current_tasks"] == ["T02"]
    # The successor is RUNNING, so the project left PLANNING exactly as `task start` would take it.
    assert _state(project)["status"] == "EXECUTING"


def test_a_direct_finish_still_needs_its_dependencies_done(project: Path) -> None:
    plan(project)
    with pytest.raises(WorkspaceError, match="unsatisfied dependency"):
        task_operation(
            project, "finish", "T02", expected_revision=1, evidence_record_ids=[_evidence(project, "T02")],
        )
    assert _status(project, "T02") == "TODO"


def test_a_direct_update_still_needs_evidence(project: Path) -> None:
    plan(project)
    with pytest.raises(WorkspaceError, match="DONE task requires evidence"):
        update_project_data(project, {"tasks": [{"id": "T01", "status": "DONE"}]}, expected_revision=1)
    assert _status(project, "T01") == "TODO"


def test_backfill_is_a_start_and_a_finish_with_the_reason_on_record(project: Path) -> None:
    plan(project)
    record = _evidence(project, "T01")
    result = task_operation(
        project, "finish", "T01", expected_revision=1, evidence_record_ids=[record], backfill=True, note=NOTE
    )
    assert result["backfilled"] is True
    assert result["revisions"] == [2, 3]
    assert _status(project, "T01") == "DONE"
    assert _state(project)["status"] == "EXECUTING"
    notes = (project / "tasks" / "T01.md").read_text(encoding="utf-8")
    assert "Backfilled" in notes and NOTE in notes
    # The ordinary path still works for the rest of the plan.
    second = _evidence(project, "T02")
    task_operation(project, "start", "T02", expected_revision=3)
    task_operation(project, "finish", "T02", expected_revision=4, evidence_record_ids=[second])


def test_backfill_can_start_the_next_task(project: Path) -> None:
    plan(project)
    result = task_operation(
        project, "finish", "T01", expected_revision=1, evidence_record_ids=[_evidence(project, "T01")],
        start_next="T02", backfill=True, note=NOTE,
    )
    assert result["changed_tasks"] == [{"id": "T01", "status": "DONE"}, {"id": "T02", "status": "RUNNING"}]


def test_backfill_refusals_change_nothing(project: Path) -> None:
    plan(project)
    update_project_data(
        project,
        {"tasks": [{**task("T03"), "effect": {"kind": "external", "description": "push"}}]},
        expected_revision=1,
    )
    revision = _state(project)["revision"]
    refusals = [
        ("T02", [_evidence(project, "T02")], "dependenc", NOTE),  # T01 is not DONE
        ("T03", [_evidence(project, "T03")], "authoriz", NOTE),
        ("T01", [], "explicit evidence record", NOTE),
        ("T01", [_evidence(project, "T01")], "non-empty --note", "  "),
    ]
    for task_id, records, message, note in refusals:
        with pytest.raises(WorkspaceError, match=message):
            task_operation(
                project, "finish", task_id, expected_revision=revision, evidence_record_ids=records,
                backfill=True, note=note,
            )
        assert _state(project)["revision"] == revision
        assert _status(project, task_id) == "TODO"
    with pytest.raises(WorkspaceError, match="non-empty --note"):
        task_operation(project, "finish", "T01", expected_revision=revision, backfill=True)
    assert not (project / "tasks" / "T01.md").exists(), "a refused backfill must not leave a note"


def test_backfill_applies_only_to_finish_and_only_to_a_task_never_started(project: Path) -> None:
    plan(project)
    with pytest.raises(WorkspaceError, match="only to task finish"):
        task_operation(project, "start", "T01", expected_revision=1, backfill=True, note=NOTE)
    task_operation(project, "start", "T01", expected_revision=1)
    with pytest.raises(WorkspaceError, match="T01 is RUNNING"):
        task_operation(
            project, "finish", "T01", expected_revision=2, evidence_record_ids=[_evidence(project, "T01")],
            backfill=True, note=NOTE,
        )


def test_an_interrupted_backfill_leaves_a_running_task_that_a_plain_finish_completes(project: Path) -> None:
    plan(project)
    record = _evidence(project, "T01")
    real = task_operation

    def finish_fails(project_dir: Path, action: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
        if action == "finish":
            raise WorkspaceError("simulated failure of the second commit")
        return real(project_dir, action, *args, **kwargs)

    with patch.object(workspace_operations, "task_operation", side_effect=finish_fails):
        with pytest.raises(WorkspaceError, match="started by --backfill but not finished"):
            real(project, "finish", "T01", expected_revision=1, evidence_record_ids=[record], backfill=True, note=NOTE)
    assert _status(project, "T01") == "RUNNING"
    assert NOTE in (project / "tasks" / "T01.md").read_text(encoding="utf-8"), "the reason is saved before finish"
    done = task_operation(project, "finish", "T01", expected_revision=2, evidence_record_ids=[record])
    assert done["changed_tasks"] == [{"id": "T01", "status": "DONE"}]


def test_a_backfill_whose_note_cannot_be_saved_leaves_the_task_running(project: Path) -> None:
    plan(project)
    record = _evidence(project, "T01")
    with patch.object(workspace_operations, "append_record", side_effect=WorkspaceError("disk full")):
        with pytest.raises(WorkspaceError, match=r"not finished \(disk full\)"):
            task_operation(
                project, "finish", "T01", expected_revision=1, evidence_record_ids=[record],
                backfill=True, note=NOTE,
            )
    assert _status(project, "T01") == "RUNNING"


def test_backfill_through_the_cli(project: Path) -> None:
    plan(project)
    record = _evidence(project, "T01")
    code, stdout, _ = invoke([
        "task", str(project), "finish", "T01", "--backfill", "--note", NOTE,
        "--evidence", record, "--expected-revision", "1",
    ])
    assert code == 0
    assert json.loads(stdout)["backfilled"] is True
    assert _status(project, "T01") == "DONE"


def _out(path: str) -> dict[str, object]:
    return {"root": "target", "path": path, "required": True}


def _planned_task(
    task_id: str, verification: str, outputs: list[str], depends_on: list[str] | None = None
) -> dict[str, Any]:
    return {"id": task_id, "verification": verification, "outputs": [_out(path) for path in outputs],
            "depends_on": depends_on or [], "status": "TODO"}


class TestVerificationOrderWarnings:
    # Resolved when called, not when the module is imported: a build without the function must fail
    # these tests one by one, not fail to import and hide every test in the module.
    @staticmethod
    def warn(tasks: object) -> list[str]:
        return workspace_lib.verification_order_warnings(tasks)

    def test_a_check_naming_a_later_tasks_output_is_flagged_by_path_or_by_name(self) -> None:
        for verification in ("pytest tests/unit/test_parser.py", "run test_parser.py"):
            tasks = [
                _planned_task("T01", verification, ["src/parser.py"]),
                _planned_task("T02", "review", ["tests/unit/test_parser.py"], ["T01"]),
            ]
            found = self.warn(tasks)
            assert len(found) == 1
            assert "T01" in found[0] and "tests/unit/test_parser.py" in found[0] and "T02" in found[0]

    def test_a_dependency_chain_is_followed_and_a_cycle_terminates(self) -> None:
        tasks = [
            _planned_task("T01", "run test_parser.py", ["a.txt"]),
            _planned_task("T02", "x", ["b.txt"], ["T01"]),
            _planned_task("T03", "x", ["tests/test_parser.py"], ["T02"]),
        ]
        assert len(self.warn(tasks)) == 1
        tasks[0]["depends_on"] = ["T03"]  # a cycle: it must still finish
        assert isinstance(self.warn(tasks), list)

    def test_shared_short_finished_and_unrelated_outputs_are_not_flagged(self) -> None:
        shared = [
            _planned_task("T01", "pytest tests/test_parser.py", ["tests/test_parser.py"]),
            _planned_task("T02", "x", ["tests/test_parser.py"], ["T01"]),
        ]
        assert self.warn(shared) == [], "a later task extending the same file is ordinary"
        short = [_planned_task("T01", "run a.py", []), _planned_task("T02", "x", ["a.py"], ["T01"])]
        assert self.warn(short) == []
        done = [
            {**_planned_task("T01", "pytest test_parser.py", []), "status": "DONE"},
            _planned_task("T02", "x", ["test_parser.py"], ["T01"]),
        ]
        assert self.warn(done) == []
        unrelated = [_planned_task("T01", "pytest", []), _planned_task("T02", "x", ["test_parser.py"])]
        assert self.warn(unrelated) == []

    def test_arbitrary_json_never_raises(self) -> None:
        assert self.warn("nope") == []
        assert self.warn([1, {"id": 3}, {"id": "T01", "verification": 5, "depends_on": "x", "outputs": 7}]) == []
        assert self.warn([
            {"id": "T01", "verification": "test_parser.py", "depends_on": [3]},
            {"id": "T02", "depends_on": ["T01"], "outputs": [3, {"path": 4}, {"path": "test_parser.py"}]},
        ]) != []


class TestReasonReferenceWarnings:
    @staticmethod
    def warn(before: object, after: object, workspace_root: Path) -> list[str]:
        return workspace_lib.reason_reference_warnings(before, after, workspace_root)

    def test_a_new_reason_naming_a_missing_project_is_flagged_once_per_id(self, tmp_path: Path) -> None:
        (tmp_path / "2026-10-01-001").mkdir()
        before = [{"id": "T01", "skip_reason": None, "block_reason": None}]
        after = [{"id": "T01", "skip_reason": "see 2026-10-01-009, 2026-10-01-009 and 2026-10-01-001",
                  "block_reason": None}]
        found = self.warn(before, after, tmp_path)
        assert len(found) == 1 and "2026-10-01-009" in found[0] and "skip_reason" in found[0]

    def test_an_unchanged_reason_and_arbitrary_json_are_left_alone(self, tmp_path: Path) -> None:
        same = [{"id": "T01", "skip_reason": "see 2026-10-01-009", "block_reason": 3}]
        assert self.warn(same, same, tmp_path) == []
        assert self.warn("x", same, tmp_path) == [] and self.warn(same, "x", tmp_path) == []
        assert self.warn([5], [5, {"id": 7}, {"id": "T01", "skip_reason": None}], tmp_path) == []


def test_plan_warnings_reach_preview_committed_update_and_task_skip_and_block(project: Path) -> None:
    plan(project)
    patch = {"tasks": [{"id": "T01", "verification": "pytest tests/test_late.py"},
                       {"id": "T02", "outputs": [_out("tests/test_late.py")]}]}
    code, stdout, _ = invoke(["update", str(project), "-", "--expected-revision", "1", "--dry-run"],
                             stdin=json.dumps(patch))
    assert code == 0
    assert any("tests/test_late.py" in warning for warning in json.loads(stdout)["warnings"])

    code, stdout, _ = invoke(
        ["update", str(project), "-", "--expected-revision", "1", "--json"], stdin=json.dumps(patch)
    )
    assert code == 0
    assert any("tests/test_late.py" in warning for warning in json.loads(stdout)["warnings"])

    code, _, stderr = invoke(["update", str(project), "-", "--expected-revision", "2"], stdin=json.dumps(
        {"tasks": [{"id": "T02", "status": "BLOCKED", "block_reason": "waits for 2099-01-01-009"}]}))
    assert code == 0
    assert "WARNING:" in stderr and "2099-01-01-009" in stderr and "tests/test_late.py" in stderr

    blocked = task_operation(project, "block", "T01", expected_revision=3, reason="waits for 2099-01-01-008")
    assert "2099-01-01-008" in blocked["warnings"][0]
    skipped = task_operation(project, "skip", "T02", expected_revision=4, reason=f"replaced by {project.name}")
    assert skipped["warnings"] == []

    preview_patch = {"tasks": [{"id": "T01", "block_reason": "waits for 2099-01-01-007"}]}
    code, stdout, _ = invoke(["update", str(project), "-", "--expected-revision", "5", "--dry-run"],
                             stdin=json.dumps(preview_patch))
    assert any("2099-01-01-007" in warning for warning in json.loads(stdout)["warnings"])


def test_a_refused_check_is_stored_as_that_attempt_error(project: Path) -> None:
    """c2 reaches the batch route as the attempt's error: both resolutions, the cwd, no exit code."""
    plan(project)
    before = (project / "evidence.md").read_bytes()
    result = workflow(
        project,
        "verify",
        {
            "id": "misrooted",
            "checks": [{"task": "T01", "argv": [sys.executable, "-c", "pass", "spec.md"]}],
        },
    )
    attempt = result["attempts"][0]
    assert attempt["status"] == "rejected"
    assert "cwd the command would use" in attempt["error"]
    assert str(project / "spec.md") in attempt["error"]
    assert "does not resolve in the target" in attempt["error"]
    assert "result" not in attempt
    assert result["passed"] is False
    assert (project / "evidence.md").read_bytes() == before


PLANNING_TEXT = "# Planning goldfish_01\n\nStatus: draft\n\n## Modules\n\nOne parser.\n"


def draft(project: Path) -> dict[str, str]:
    """A filled spec and a drafted planning document, with their tokens."""
    fill_spec(project)
    (project / "planning.md").write_text(PLANNING_TEXT, encoding="utf-8")
    return {name: document_snapshot(project, name)["document_sha256"] for name in ("spec", "planning")}


def gate_state(project: Path, gates: dict[str, Any] | None) -> None:
    path = project / "project.json"
    state = json.loads(path.read_text(encoding="utf-8"))
    if gates is None:
        state.pop("gates", None)
    else:
        state["gates"] = gates
    path.write_text(json.dumps(state), encoding="utf-8")


def confirm_alignment(
    project: Path, current: dict[str, str], identity: str = "confirm-1", **overrides: Any
) -> dict[str, Any]:
    request = {
        "id": identity,
        "expected_revision": 0,
        "tokens": current,
        "kind": "alignment",
        "requirements_sha256": current["spec"],
        "planning_sha256": current["planning"],
        "review_id": "goldfish_01",
        "response": "Yes, proceed",
        "source": "user reply in the test",
        "scope": "requirements and design",
    }
    request.update(overrides)
    return workflow(project, "confirm", request)


@pytest.mark.parametrize(
    ("gates", "expected"),
    [
        (
            {
                "enabled": True,
                "base_commit": "a" * 40,
                "commands": [
                    {"id": "lint", "kind": "lint", "argv": ["uv", "run", "ruff", "check", "."]},
                    {"id": "types", "kind": "types", "argv": ["uv", "run", "ty", "check", "."]},
                    {"id": "tests", "kind": "tests", "argv": ["uv", "run", "pytest", "-q"]},
                ],
                "approval": None,
                "waiver": None,
            },
            {
                "approved": [
                    {"id": "lint", "kind": "lint", "argv": ["uv", "run", "ruff", "check", "."]},
                    {"id": "types", "kind": "types", "argv": ["uv", "run", "ty", "check", "."]},
                    {"id": "tests", "kind": "tests", "argv": ["uv", "run", "pytest", "-q"]},
                ]
            },
        ),
        (
            {
                "enabled": True,
                "base_commit": "a" * 40,
                "commands": [{"id": "lint", "kind": "lint", "argv": ["uv", "run", "ruff", "check", "."]}],
                "approval": None,
                "waiver": {
                    "kinds": ["types", "tests"], "granted_at": "2026-12-14T00:00:00+01:00",
                    "reason": "types and tests are covered elsewhere", "response": "yes", "source": "user reply",
                },
            },
            {"approved": [{"id": "lint", "kind": "lint", "argv": ["uv", "run", "ruff", "check", "."]}]},
        ),
        # One approved command is not enough to start a task: the kinds it lacks are asked for.
        (
            {
                "enabled": True,
                "base_commit": "a" * 40,
                "commands": [{"id": "lint", "kind": "lint", "argv": ["uv", "run", "ruff", "check", "."]}],
                "approval": None,
                "waiver": None,
            },
            {"ask": GATE_WORDS_ASK},
        ),
        # No base commit means no approved gate run either.
        (
            {
                "enabled": True,
                "commands": [
                    {"id": "lint", "kind": "lint", "argv": ["uv", "run", "ruff", "check", "."]},
                    {"id": "types", "kind": "types", "argv": ["uv", "run", "ty", "check", "."]},
                    {"id": "tests", "kind": "tests", "argv": ["uv", "run", "pytest", "-q"]},
                ],
                "approval": None,
                "waiver": None,
            },
            {"ask": GATE_WORDS_ASK},
        ),
        ({"enabled": True, "commands": [], "approval": None, "waiver": None}, {"ask": GATE_WORDS_ASK}),
        # No gates record at all: task start would ask for one, not stay silent.
        (None, {"ask": GATE_WORDS_ASK}),
    ],
)
def test_the_confirmation_carries_the_gate_words(
    project: Path, gates: dict[str, Any] | None, expected: dict[str, Any]
) -> None:
    gate_state(project, gates)
    assert confirm_alignment(project, draft(project))["gate_words"] == expected


def test_the_gate_words_ask_names_the_order_and_the_spec_token() -> None:
    # 2026-12-19-002 friction: the ask sent the reader to `gates` approve while the project was still ALIGNING,
    # and did not say that the approval appends to spec.md.
    assert "once the tasks exist (the project is in PLANNING)" in GATE_WORDS_ASK
    assert "tokens.spec" in GATE_WORDS_ASK


def test_a_stale_journal_token_refuses_the_confirm_before_it_writes(project: Path) -> None:
    current = draft(project)
    with pytest.raises(WorkspaceError, match="planning"):
        confirm_alignment(project, current, tokens={**current, "planning": "0" * 64})
    assert {name: document_snapshot(project, name)["document_sha256"] for name in ("spec", "planning")} == current

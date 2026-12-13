"""Staging a lesson is one command, and promoting one twice adds it once.

Most projects closed with `memory-staging.md` untouched and rebuilt their lessons from memory at the
end, because the only way to stage one was to hand-edit a file. A promotion whose output was lost was
retried and appended its incident a second time. These tests pin the replacements.
"""

from __future__ import annotations

import contextlib
import io
import json
import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch

import manage_workspace
import pytest
import workspace_documents
import workspace_lib as lib
import workspace_operations
from workspace_lib import MEMORY_STAGING_PLACEHOLDER, WorkspaceConflict, WorkspaceError
from workspace_operations import task_operation
from workspace_workflows import workflow

from tests.plugins.research.project.test_workflow_automation import invoke, plan


@pytest.fixture
def project(tmp_path: Path) -> Path:
    target = tmp_path / "target"
    target.mkdir()
    return lib.allocate_project(tmp_path / "workspace", title="Staging", working_directory=target, create_root=True)


def stage_lesson(*arguments: Any, **keywords: Any) -> dict[str, Any]:
    """Resolved when called, so a build without the command fails each test instead of the import."""
    return workspace_documents.stage_lesson(*arguments, **keywords)


def select(reflection: str) -> list[tuple[str, str]]:
    """Resolved when called, so a build without the rule fails each test instead of the import."""
    return workspace_documents.reflection_lesson_sections(reflection)


def append_section(content: str, title: str, body: str) -> str:
    """Resolved when called, so a build without the builder fails each test instead of the import."""
    return workspace_documents.append_staged_section(content, title, body)


def staging(project: Path) -> str:
    return (project / "memory-staging.md").read_text(encoding="utf-8")


class TestStageLesson:
    def test_the_first_lesson_replaces_the_placeholder_and_becomes_a_section(self, project: Path) -> None:
        assert MEMORY_STAGING_PLACEHOLDER in staging(project)
        result = stage_lesson(project, "Sync before reading", "Conditions: x. Lesson: y. Evidence: T01.")
        text = staging(project)
        assert result["existing"] is False and result["title"] == "Sync before reading"
        assert MEMORY_STAGING_PLACEHOLDER not in text
        assert "\n## Sync before reading\n\nConditions: x. Lesson: y. Evidence: T01.\n" in text
        assert text.startswith("# Staged lessons"), "the scaffold's own heading survives"
        assert lib.memory_staging_warnings(project), "a staged lesson is reported at close"

    def test_several_lessons_accumulate_in_order(self, project: Path) -> None:
        stage_lesson(project, "First", "one")
        stage_lesson(project, "Second", "two")
        text = staging(project)
        assert text.index("## First") < text.index("## Second")
        assert text.count("## ") == 2

    def test_a_missing_file_is_created_from_the_scaffold(self, project: Path) -> None:
        (project / "memory-staging.md").unlink()
        stage_lesson(project, "Only", "body")
        assert staging(project).startswith("# Staged lessons") and "## Only" in staging(project)

    def test_the_same_lesson_twice_is_a_no_op_and_a_changed_one_conflicts(self, project: Path) -> None:
        first = stage_lesson(project, "Retry safe", "same text")
        before = staging(project)
        again = stage_lesson(project, "Retry safe", "  same text\n")
        assert again["existing"] is True and again["document_sha256"] == first["document_sha256"]
        assert staging(project) == before
        with pytest.raises(WorkspaceConflict, match="different text"):
            stage_lesson(project, "Retry safe", "other text")
        assert staging(project) == before

    @pytest.mark.parametrize(
        ("title", "body", "message"),
        [
            ("", "b", "title must be one"),
            ("two\nlines", "b", "title must be one"),
            ("# heading", "b", "title must be one"),
            ("x" * 121, "b", "title must be one"),
            ("ok", "   ", "non-empty body"),
            ("ok", "text\n\n### Deeper\n\nmore", "may not contain headings"),
            ("ok", "# Top", "may not contain headings"),
            ("Staged lessons", "b", "collides with another heading"),
        ],
    )
    def test_a_title_or_body_triage_could_not_select_is_refused(
        self, project: Path, title: str, body: str, message: str
    ) -> None:
        before = staging(project)
        with pytest.raises(WorkspaceError, match=message):
            stage_lesson(project, title, body)
        assert staging(project) == before

    def test_a_fenced_hash_line_is_not_a_heading(self, project: Path) -> None:
        stage_lesson(project, "Code sample", "```\n# just a comment\n```")
        assert "# just a comment" in staging(project)

    def test_a_duplicate_heading_in_the_file_is_reported_as_a_collision(self, project: Path) -> None:
        stage_lesson(project, "Twice", "a")
        (project / "memory-staging.md").write_text(staging(project) + "\n## Twice\n\nb\n", encoding="utf-8")
        with pytest.raises(WorkspaceError, match="collides"):
            stage_lesson(project, "Twice", "a")

    def test_an_unwritable_file_is_a_workspace_error(self, project: Path) -> None:
        with patch.object(lib.os, "replace", side_effect=OSError("disk full")):
            with pytest.raises(WorkspaceError, match="cannot write"):
                stage_lesson(project, "Cannot", "write")


class TestSelectionRule:
    """Which reflection headings finalize turns into staged lessons, and which it leaves alone."""

    def test_a_lesson_title_is_taken_with_its_whole_section_in_document_order(self) -> None:
        reflection = (
            "# Reflection\n\n## Outcome\n\nfine\n\n## What went wrong\n\nfirst body\n\n"
            "## Lessons\n\nsecond body\n"
        )
        assert select(reflection) == [("What went wrong", "first body"), ("Lessons", "second body")]

    def test_titles_that_name_no_lesson_stay_in_the_reflection(self) -> None:
        reflection = (
            "# Reflection\n\n## Outcome\n\nkept\n\n## What worked\n\nkept\n\n"
            "## Decisions for next time\n\nkept\n\n## Retro\n\nkept\n"
        )
        assert select(reflection) == []

    def test_the_rule_ignores_case_and_takes_only_level_two_titles(self) -> None:
        reflection = (
            "# Reflection\n\n## WHAT DID NOT WORK\n\ntop\n\n## Outcome\n\n### nested\n\nbody\n\n"
            "# Lessons\n\none\n"
        )
        assert select(reflection) == [("WHAT DID NOT WORK", "top")]

    def test_a_deeper_heading_below_a_matched_title_stays_in_its_body(self) -> None:
        assert select("# R\n\n## What cost time\n\ntop\n\n### Detail\n\nmore\n") == [
            ("What cost time", "top\n\n### Detail\n\nmore")
        ]


class TestAppendStagedSection:
    """The pure builder both the stage command and finalize append through."""

    def test_the_placeholder_is_replaced_and_the_scaffold_heading_survives(self) -> None:
        text = append_section(lib.MEMORY_STAGING_SKELETON, "Retry safely", "Conditions: x. Lesson: y.")
        assert MEMORY_STAGING_PLACEHOLDER not in text
        assert text.startswith("# Staged lessons")
        assert text.endswith("## Retry safely\n\nConditions: x. Lesson: y.\n")

    def test_a_second_section_is_appended_after_the_first(self) -> None:
        first = append_section(lib.MEMORY_STAGING_SKELETON, "First", "one")
        assert append_section(first, "Second", "two").endswith("## First\n\none\n\n## Second\n\ntwo\n")

    def test_empty_content_is_the_missing_file_and_starts_from_the_scaffold(self) -> None:
        text = append_section("", "Only", "body")
        assert text.startswith("# Staged lessons") and text.endswith("## Only\n\nbody\n")

    def test_a_body_with_any_heading_is_refused(self) -> None:
        with pytest.raises(WorkspaceError, match="may not contain headings"):
            append_section(lib.MEMORY_STAGING_SKELETON, "Retry", "text\n\n### Deeper\n\nmore")

    def test_an_empty_body_is_refused(self) -> None:
        with pytest.raises(WorkspaceError, match="non-empty body"):
            append_section(lib.MEMORY_STAGING_SKELETON, "Retry", "   ")

    @pytest.mark.parametrize("title", ["", "two\nlines", "# Top", "x" * 121])
    def test_a_title_triage_could_not_select_is_refused(self, title: str) -> None:
        with pytest.raises(WorkspaceError, match="title must be one"):
            append_section(lib.MEMORY_STAGING_SKELETON, title, "body")


class TestTriageDrain:
    def test_staged_lessons_triage_and_leave_the_file_reading_as_empty(self, project: Path) -> None:
        from tests.plugins.research.project.test_lifecycle_commands import done, request

        done(project)
        stage_lesson(project, "Reuse", "A general lesson.")
        stage_lesson(project, "Drop", "Duplicate of another.")
        payload = request(
            project,
            "drain",
            items=[
                {
                    "section": "Reuse",
                    "disposition": "promote",
                    "reason": "Reusable",
                    "promotion": {
                        "topic": "staged-topic", "body": "A general lesson.", "description": "Staged",
                        "scope": "any", "kind": "method", "expected_sha256": "missing",
                    },
                },
                {"section": "Drop", "disposition": "discard", "reason": "Duplicate"},
            ],
        )
        payload["tokens"] = {k: v for k, v in payload["tokens"].items() if k in ("memory-staging", "reflection")}
        workflow(project, "triage", payload)
        assert "Resolved lesson records" in staging(project), "triage leaves its own record behind"
        assert lib.staged_lesson_lines(project) == []
        assert lib.memory_staging_warnings(project) == [], "a drained file must not warn at close"

    def test_a_triage_record_alone_is_not_a_lesson_but_a_real_line_beside_it_is(self, project: Path) -> None:
        (project / "memory-staging.md").write_text(
            lib.MEMORY_STAGING_SKELETON.replace(MEMORY_STAGING_PLACEHOLDER, "")
            + "<!-- Resolved lesson records: .operations/x.json -->\n",
            encoding="utf-8",
        )
        assert lib.staged_lesson_lines(project) == []
        (project / "memory-staging.md").write_text(staging(project) + "\n## Still open\n\nbody\n", encoding="utf-8")
        assert lib.staged_lesson_lines(project) == ["body"]

    def test_no_file_and_an_unreadable_file_hold_no_lessons(self, project: Path) -> None:
        (project / "memory-staging.md").unlink()
        assert lib.staged_lesson_lines(project) == []
        (project / "memory-staging.md").write_bytes(b"\xff\xfe\x00bad")
        with patch.object(lib, "read_text", side_effect=WorkspaceError("unreadable")):
            assert lib.staged_lesson_lines(project) == []


class TestStageCli:
    def test_stage_through_the_cli_with_a_body_and_with_stdin(self, project: Path) -> None:
        code, stdout, _ = invoke(["stage", str(project), "--title", "From body", "--body", "inline lesson"])
        assert code == 0 and json.loads(stdout)["existing"] is False
        code, stdout, _ = invoke(
            ["stage", str(project), "--title", "From stdin", "--body-file", "-"], stdin="piped lesson\n"
        )
        assert code == 0
        assert "inline lesson" in staging(project) and "piped lesson" in staging(project)
        code, stdout, _ = invoke(["stage", str(project), "--title", "From body", "--body", "inline lesson"])
        assert code == 0 and json.loads(stdout)["existing"] is True

    def test_a_refused_stage_exits_one_with_a_message_and_writes_nothing(self, project: Path) -> None:
        before = staging(project)
        code, _, stderr = invoke(["stage", str(project), "--title", "Bad", "--body", "## heading"])
        assert code == 1 and "may not contain headings" in stderr
        assert staging(project) == before


class TestIdempotentPromotion:
    @pytest.fixture
    def workspace(self, tmp_path: Path) -> Path:
        root = tmp_path / "ws"
        (root / "memory").mkdir(parents=True)
        return root

    def promote(
        self, workspace: Path, *extra: str, body: str = "A lesson about retries."
    ) -> tuple[int, dict[str, Any], str]:
        stdout, stderr = io.StringIO(), io.StringIO()
        arguments = [
            "promote-memory", "retry-topic", "--body", body, "--description", "Retries", "--kind", "method",
            "--scope", "any retry", "--create", "--workspace-root", str(workspace), *extra,
        ]
        with (
            patch.object(sys, "argv", ["research-project", *arguments]),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            code = manage_workspace.main()
        return code, json.loads(stdout.getvalue()) if stdout.getvalue().strip() else {}, stderr.getvalue()

    def topic(self, workspace: Path) -> str:
        return (workspace / "memory" / "retry-topic.md").read_text(encoding="utf-8")

    def test_a_retry_adds_nothing_and_says_so(self, workspace: Path) -> None:
        code, first, _ = self.promote(workspace)
        assert code == 0 and first["duplicate"] is False and first["entry_id"].startswith("promote-")
        once = self.topic(workspace)
        code, second, stderr = self.promote(workspace)
        assert code == 0 and second["duplicate"] is True and second["entry_id"] == first["entry_id"]
        assert "already recorded" in stderr
        assert self.topic(workspace) == once
        assert once.count("A lesson about retries.") == 1

    def test_a_different_body_is_a_new_entry_not_a_conflict(self, workspace: Path) -> None:
        self.promote(workspace)
        code, second, _ = self.promote(workspace, body="A second, different lesson.")
        assert code == 0 and second["duplicate"] is False
        text = self.topic(workspace)
        assert "A lesson about retries." in text and "A second, different lesson." in text

    def test_an_explicit_entry_id_is_honoured_and_a_changed_body_under_it_conflicts(self, workspace: Path) -> None:
        code, result, _ = self.promote(workspace, "--entry-id", "my-entry")
        assert code == 0 and result["entry_id"] == "my-entry"
        code, _, stderr = self.promote(workspace, "--entry-id", "my-entry", body="changed")
        assert code == 1 and "different content" in stderr
        code, _, stderr = self.promote(workspace, "--entry-id", "Bad ID")
        assert code == 1 and "invalid memory entry ID" in stderr

    def test_a_retry_after_the_index_rebuild_failed_does_not_duplicate_the_incident(self, workspace: Path) -> None:
        with patch.object(manage_workspace, "rebuild_index", side_effect=WorkspaceError("index failed")):
            code, _, stderr = self.promote(workspace)
        assert code == 1 and "index failed" in stderr
        assert self.topic(workspace).count("A lesson about retries.") == 1, "the amendment landed before the failure"
        code, result, _ = self.promote(workspace)
        assert code == 0 and result["duplicate"] is True
        assert self.topic(workspace).count("A lesson about retries.") == 1

    def test_the_default_id_is_a_function_of_the_body_alone(self) -> None:
        assert lib.promotion_entry_id("a") == lib.promotion_entry_id("a") != lib.promotion_entry_id("b")
        assert lib.memory_entry_marker("id", "a") != lib.memory_entry_marker("id", "b")


class TestLessonHint:
    def finish_after(self, project: Path, *attempts: int) -> dict[str, Any]:
        plan(project)
        task_operation(project, "start", "T01", expected_revision=1)
        record = ""
        for code in attempts:
            record = lib.record_evidence_result(project, "T01", [sys.executable, "-c", f"raise SystemExit({code})"])
            record = record.record_id
        return task_operation(project, "finish", "T01", expected_revision=2, evidence_record_ids=[record])

    def test_a_task_that_failed_before_it_passed_is_pointed_at_stage(self, project: Path) -> None:
        result = self.finish_after(project, 3, 0)
        assert "research-project stage" in result["lesson_hint"] and "T01" in result["lesson_hint"]

    def test_a_clean_task_gets_no_hint(self, project: Path) -> None:
        assert "lesson_hint" not in self.finish_after(project, 0)

    def test_nothing_is_said_when_a_lesson_is_already_staged(self, project: Path) -> None:
        stage_lesson(project, "Already", "staged")
        assert "lesson_hint" not in self.finish_after(project, 3, 0)

    def test_every_page_of_evidence_is_searched(self, project: Path) -> None:
        pages = [
            {"entries": [{"passed": True}] * 100, "next_offset": 100},
            {"entries": [{"passed": False}], "next_offset": None},
        ]
        with patch.object(workspace_operations, "evidence_entries", side_effect=pages) as listing:
            assert workspace_operations._had_failed_attempt(project, "T01") is True
        assert [call.kwargs["offset"] for call in listing.call_args_list] == [0, 100]
        with patch.object(
            workspace_operations, "evidence_entries", return_value={"entries": [{"passed": True}], "next_offset": None}
        ):
            assert workspace_operations._had_failed_attempt(project, "T01") is False


class TestTriageSkipsDuplicates:
    """c11: a promotion whose body a topic already holds under another entry id is skipped, not appended."""

    BODY = "A lesson already recorded."

    def promotion(self, topic: str = "dup-topic", body: str = BODY) -> dict[str, Any]:
        return {
            "topic": topic, "body": body, "description": "Dup", "scope": "any", "kind": "method",
            "expected_sha256": self.expected,
        }

    expected = "missing"

    def triage(self, project: Path, titles: list[str], bodies: list[str], operation: str = "dup") -> dict[str, Any]:
        from tests.plugins.research.project.test_lifecycle_commands import done, request

        done(project)
        for title, body in zip(titles, bodies, strict=True):
            stage_lesson(project, title, body)
        items = [
            {"section": t, "disposition": "promote", "reason": "r", "promotion": self.promotion(body=b)}
            for t, b in zip(titles, bodies, strict=True)
        ]
        payload = request(project, operation, items=items)
        payload["tokens"] = {k: v for k, v in payload["tokens"].items() if k in ("memory-staging", "reflection")}
        self.payload = payload
        return workflow(project, "triage", payload)

    def seed(self, project: Path, body: str) -> Path:
        path = lib.amend_memory_topic(
            project.parent, "dup-topic", body=body, description="Dup", kind="method", scope="any",
            sources=["2026-01-01-001"], entry_id="earlier-entry",
        )
        return path

    def test_a_body_the_topic_holds_under_another_id_is_skipped_and_still_resolved(self, project: Path) -> None:
        topic = self.seed(project, self.BODY)
        before = topic.read_text(encoding="utf-8")
        result = self.triage(project, ["Again"], [self.BODY])
        assert result["skipped_duplicates"] == [{"section": "Again", "topic": "dup-topic", "matched": "earlier-entry"}]
        assert result["receipts"] == []
        assert topic.read_text(encoding="utf-8") == before
        assert "## Again" not in staging(project)
        journal = json.loads((project / ".operations" / "dup.json").read_text(encoding="utf-8"))
        assert journal["promotions"] == [] and journal["skipped_duplicates"] == result["skipped_duplicates"]

    def test_a_retry_returns_the_same_skips(self, project: Path) -> None:
        self.seed(project, self.BODY)
        first = self.triage(project, ["Again"], [self.BODY])
        assert workflow(project, "triage", self.payload)["skipped_duplicates"] == first["skipped_duplicates"]

    def test_two_identical_bodies_in_one_triage_promote_once(self, project: Path) -> None:
        result = self.triage(project, ["One", "Two"], [self.BODY, self.BODY])
        assert result["skipped_duplicates"] == [{"section": "Two", "topic": "dup-topic", "matched": "item 1"}]
        assert len(result["receipts"]) == 1
        text = (project.parent / "memory" / "dup-topic.md").read_text(encoding="utf-8")
        assert text.count(self.BODY) == 1

    def test_a_new_body_and_an_unmarked_topic_are_not_skipped(self, project: Path) -> None:
        topic = lib.amend_memory_topic(
            project.parent, "dup-topic", body=self.BODY, description="Dup", kind="method", scope="any",
            sources=["2026-01-01-001"],
        )
        memory = topic.parent
        assert lib.memory_entry_digests(topic.read_text(encoding="utf-8")) == {}
        self.expected = lib.document_sha256((memory / "dup-topic.md").read_text(encoding="utf-8"))
        result = self.triage(project, ["Fresh"], [self.BODY])
        assert result["skipped_duplicates"] == [] and len(result["receipts"]) == 1

    def test_an_over_budget_promotion_is_skipped_and_the_journal_stays_incomplete(self, project: Path) -> None:
        from tests.plugins.research.project.test_lifecycle_commands import done, request

        done(project)
        stage_lesson(project, "Budget", "A lesson that will not fit.")
        for index in range(3):
            lib.amend_memory_topic(
                project.parent,
                f"filler-{index}",
                body="Filler.",
                description="f" * 100,
                kind="method",
                scope="any",
                sources=["2026-01-01-001"],
            )
        item = {
            "section": "Budget",
            "disposition": "promote",
            "reason": "r",
            "promotion": self.promotion(topic="budget-topic", body="A lesson that will not fit."),
        }
        payload = request(project, "budget", items=[item])
        payload["tokens"] = {k: v for k, v in payload["tokens"].items() if k in ("memory-staging", "reflection")}
        with patch.object(lib, "MEMORY_INDEX_MAX_BYTES", 300):
            result = workflow(project, "triage", payload)
        assert result["complete"] is False and result["receipts"] == []
        journal = json.loads((project / ".operations" / "budget.json").read_text(encoding="utf-8"))
        assert journal["complete"] is False and journal["receipts"] == []
        assert [entry["entry_id"] for entry in result["skipped"]] == [
            promotion["entry_id"] for promotion in journal["promotions"]
        ]
        assert [entry["topic"] for entry in result["skipped"]] == ["budget-topic"]
        assert "above the" in result["skipped"][0]["reason"]
        assert not (project.parent / "memory" / "budget-topic.md").exists()
        for index in range(3):
            (project.parent / "memory" / f"filler-{index}.md").unlink()
        with patch.object(lib, "MEMORY_INDEX_MAX_BYTES", 1000):
            retried = workflow(project, "triage", payload)
        assert retried["complete"] is True and len(retried["receipts"]) == 1
        assert (project.parent / "memory" / "budget-topic.md").is_file()

    def test_a_malformed_topic_slug_is_refused(self, project: Path) -> None:
        from tests.plugins.research.project.test_lifecycle_commands import done, request

        done(project)
        stage_lesson(project, "Bad", "Body.")
        promotion = self.promotion(topic="Bad Slug")
        item = {"section": "Bad", "disposition": "promote", "reason": "r", "promotion": promotion}
        payload = request(project, "bad", items=[item])
        payload["tokens"] = {k: v for k, v in payload["tokens"].items() if k in ("memory-staging", "reflection")}
        with pytest.raises(WorkspaceError, match="lowercase-hyphenated"):
            workflow(project, "triage", payload)

    def test_the_marker_pattern_reads_id_and_digest(self) -> None:
        marker = lib.memory_entry_marker("abc", "body")
        assert lib.memory_entry_digests(f"x\n{marker}\ny") == {lib.document_sha256("body"): "abc"}

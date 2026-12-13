"""Tests for `record-evidence`.

The subcommand exists because four evidence records across three projects claimed a verification
that had not passed. So these tests pin the property that matters: what lands in `evidence.md` is
derived from the completed process, and a failing command can never be recorded as a pass.
"""

from __future__ import annotations

import contextlib
import io
import json
import shlex
import subprocess
import sys
import tempfile
import time
import unittest
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import patch

import manage_workspace
import workspace_lib
from workspace_evidence import evidence_entries
from workspace_lib import (
    EVIDENCE_HEADING_MAX_CHARS,
    WorkspaceError,
    allocate_project,
    command_runs_precommit,
    record_evidence,
    record_evidence_result,
)
from workspace_operations import _had_failed_attempt

from tests.conftest import MANAGER


def _call_manage(args: list[str]) -> int:
    with patch.object(sys, "argv", ["manage", *args]):
        return manage_workspace.main()


@contextmanager
def _failing_evidence_write(reason: str) -> Iterator[None]:
    """Make the atomic write of `evidence.md`, and only that write, fail."""
    real = workspace_lib.atomic_write_text

    def write(path: Path, content: str) -> None:
        if path.name == "evidence.md":
            raise OSError(reason)
        real(path, content)

    with patch.object(workspace_lib, "atomic_write_text", side_effect=write):
        yield


@contextmanager
def _interrupted_evidence_replace() -> Iterator[None]:
    """Fail the final rename of `evidence.md`, as a crash between write and replace would."""
    real = workspace_lib.os.replace

    def replace(source: Path, destination: Path) -> None:
        if destination.name == "evidence.md":
            raise OSError("interrupted before the rename")
        real(source, destination)

    with patch.object(workspace_lib.os, "replace", side_effect=replace):
        yield


class _ProjectFixture(unittest.TestCase):
    """A project with a single TODO task and a real working directory."""

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.workspace_root = self.root / "workspace"
        self.workspace_root.mkdir()
        self.target = self.root / "target"
        self.target.mkdir()
        self.project_dir = allocate_project(self.workspace_root, title="Recording", working_directory=self.target)
        self.evidence = self.project_dir / "evidence.md"
        state = self._state()
        state["tasks"] = [self._task("T01")]
        self._write(state)

    def _state(self) -> dict[str, Any]:
        return json.loads((self.project_dir / "project.json").read_text(encoding="utf-8"))

    def _write(self, state: dict[str, Any]) -> None:
        (self.project_dir / "project.json").write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")

    @staticmethod
    def _task(task_id: str) -> dict[str, Any]:
        return {
            "id": task_id,
            "name": "Do the thing",
            "status": "TODO",
            "depends_on": [],
            "outputs": [],
            "success_criteria": "It is done",
            "verification": "A command says so",
            "evidence": [],
            "effect": {"kind": "local_write", "description": "write"},
            "authorization": {
                "required": False,
                "status": "not_required",
                "scope": None,
                "source": None,
                "authorized_at": None,
            },
            "receipts": [],
            "skip_reason": None,
            "block_reason": None,
        }


class RecordEvidenceTests(_ProjectFixture):
    def test_a_passing_command_is_recorded_with_its_real_exit_code(self) -> None:
        code = record_evidence(self.project_dir, "T01", [sys.executable, "-c", "print('hello')"])
        self.assertEqual(code, 0)
        text = self.evidence.read_text(encoding="utf-8")
        self.assertIn("## T01", text)
        self.assertIn("Exit code: 0 (passed)", text)
        self.assertIn("hello", text)

    def test_a_failing_command_is_recorded_as_a_failure_not_a_pass(self) -> None:
        code = record_evidence(
            self.project_dir,
            "T01",
            [sys.executable, "-c", "import sys; sys.stderr.write('boom\\n'); sys.exit(3)"],
        )
        self.assertEqual(code, 3)
        text = self.evidence.read_text(encoding="utf-8")
        self.assertIn("Exit code: 3 (FAILED)", text)
        self.assertIn("boom", text)
        self.assertNotIn("(passed)", text)

    def test_canonical_state_is_never_touched(self) -> None:
        before = (self.project_dir / "project.json").read_bytes()
        record_evidence(self.project_dir, "T01", [sys.executable, "-c", "pass"])
        record_evidence(self.project_dir, "T01", [sys.executable, "-c", "raise SystemExit(1)"])
        self.assertEqual((self.project_dir / "project.json").read_bytes(), before)

    def test_no_shell_is_interposed(self) -> None:
        # If a shell ran this, the metacharacters would redirect and the marker would not appear
        # in the recorded output as literal text.
        record_evidence(self.project_dir, "T01", [sys.executable, "-c", "print('a > b && c')"])
        self.assertIn("a > b && c", self.evidence.read_text(encoding="utf-8"))
        self.assertFalse((self.target / "b").exists())

    def test_an_empty_command_is_refused(self) -> None:
        with self.assertRaises(WorkspaceError) as caught:
            record_evidence(self.project_dir, "T01", [])
        self.assertIn("requires a command", str(caught.exception))

    def test_an_unknown_task_names_the_tasks_that_exist(self) -> None:
        with self.assertRaises(WorkspaceError) as caught:
            record_evidence(self.project_dir, "T99", [sys.executable, "-c", "pass"])
        message = str(caught.exception)
        self.assertIn("T99", message)
        self.assertIn("T01", message)

    def test_a_missing_executable_is_an_actionable_error(self) -> None:
        with self.assertRaises(WorkspaceError) as caught:
            record_evidence(self.project_dir, "T01", ["definitely-not-a-real-binary-xyz"])
        self.assertIn("definitely-not-a-real-binary-xyz", str(caught.exception))

    def test_a_timeout_is_an_actionable_error(self) -> None:
        with self.assertRaises(WorkspaceError) as caught:
            record_evidence(
                self.project_dir,
                "T01",
                [sys.executable, "-c", "import time; time.sleep(5)"],
                timeout=0.2,
            )
        self.assertIn("timed out", str(caught.exception))

    def test_a_long_output_keeps_its_head_and_tail_with_a_count(self) -> None:
        record_evidence(
            self.project_dir,
            "T01",
            [sys.executable, "-c", "for i in range(200): print('line', i)"],
            tail_lines=5,
        )
        text = self.evidence.read_text(encoding="utf-8")
        marker = "[190 line(s) elided, 10 of 200 shown]"
        self.assertIn(marker, text)
        self.assertIn("line 0\n", text)
        self.assertIn("line 199", text)
        self.assertLess(text.index("line 0\n"), text.index(marker), "the head comes before the marker")
        self.assertLess(text.index(marker), text.index("line 199"), "the tail comes after the marker")

    def test_output_at_the_boundary_is_printed_whole_with_no_marker(self) -> None:
        record_evidence(
            self.project_dir,
            "T01",
            [sys.executable, "-c", "for i in range(10): print('line', i)"],
            tail_lines=5,
        )
        text = self.evidence.read_text(encoding="utf-8")
        self.assertNotIn("elided", text)
        for i in range(10):
            self.assertEqual(text.count(f"line {i}\n"), 1, f"line {i} is printed exactly once")

    def test_a_zero_tail_keeps_nothing_and_says_so(self) -> None:
        record_evidence(
            self.project_dir,
            "T01",
            [sys.executable, "-c", "print('a'); print('b')"],
            tail_lines=0,
        )
        text = self.evidence.read_text(encoding="utf-8")
        self.assertIn("```\n[2 line(s) elided, 0 of 2 shown]\n```\n", text)

    def test_a_silent_command_says_so(self) -> None:
        record_evidence(self.project_dir, "T01", [sys.executable, "-c", "pass"])
        self.assertIn("No output.", self.evidence.read_text(encoding="utf-8"))

    def test_a_missing_working_directory_is_refused(self) -> None:
        state = self._state()
        state["working_directory"] = str(self.root / "gone")
        self._write(state)
        with self.assertRaises(WorkspaceError) as caught:
            record_evidence(self.project_dir, "T01", [sys.executable, "-c", "pass"])
        self.assertIn("working_directory", str(caught.exception))

    def test_a_relative_working_directory_is_refused(self) -> None:
        state = self._state()
        state["working_directory"] = "."
        self._write(state)
        with self.assertRaises(WorkspaceError) as caught:
            record_evidence(self.project_dir, "T01", [sys.executable, "-c", "pass"])
        self.assertIn("working_directory", str(caught.exception))

    def test_a_project_without_a_task_list_is_refused(self) -> None:
        state = self._state()
        state["tasks"] = "not a list"
        self._write(state)
        with self.assertRaises(WorkspaceError) as caught:
            record_evidence(self.project_dir, "T01", [sys.executable, "-c", "pass"])
        self.assertIn("task list", str(caught.exception))

    def test_the_skeleton_placeholder_gives_way_to_the_first_entry(self) -> None:
        self.assertIn("No task evidence recorded yet.", self.evidence.read_text(encoding="utf-8"))
        record_evidence(self.project_dir, "T01", [sys.executable, "-c", "print('x')"])
        text = self.evidence.read_text(encoding="utf-8")
        self.assertNotIn("No task evidence recorded yet.", text)
        self.assertIn("## T01", text)

    def test_a_missing_evidence_file_is_created_with_a_heading(self) -> None:
        self.evidence.unlink()
        record_evidence(self.project_dir, "T01", [sys.executable, "-c", "print('x')"])
        text = self.evidence.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("# Evidence"))
        self.assertIn("## T01", text)

    def test_an_unwritable_evidence_file_is_an_actionable_error(self) -> None:
        # Scoped to `evidence.md`: since T06 the append runs under the project lock, whose own
        # owner.json goes through the same writer, and failing that instead would prove nothing
        # about the file this test is named for.
        with _failing_evidence_write("read-only"):
            with self.assertRaises(WorkspaceError) as caught:
                record_evidence(self.project_dir, "T01", [sys.executable, "-c", "pass"])
        self.assertIn("cannot write", str(caught.exception))
        self.assertFalse((self.project_dir / ".project.lock").exists(), "the lock must be released")

    def test_an_os_error_starting_the_command_is_actionable(self) -> None:
        with patch("workspace_lib.subprocess.run", side_effect=OSError("exec format error")):
            with self.assertRaises(WorkspaceError) as caught:
                record_evidence(self.project_dir, "T01", ["/bin/sh"])
        self.assertIn("exec format error", str(caught.exception))


class EvidenceHeadingTests(_ProjectFixture):
    """A Markdown heading is one line; a command is not obliged to be."""

    def _heading(self) -> str:
        headings = [
            line for line in self.evidence.read_text(encoding="utf-8").splitlines() if line.startswith("## T01")
        ]
        self.assertEqual(len(headings), 1, "expected exactly one recorded entry")
        return headings[0]

    def test_a_single_line_command_is_left_exactly_as_it_was(self) -> None:
        record_evidence(self.project_dir, "T01", [sys.executable, "-c", "print(1)"])
        self.assertEqual(self._heading(), f"## T01 — {shlex.join([sys.executable, '-c', 'print(1)'])}")
        # Nothing was collapsed or cut, so there is no reason to repeat the command in the body.
        self.assertNotIn("Command:", self.evidence.read_text(encoding="utf-8"))

    def test_a_multi_line_command_becomes_one_heading_line(self) -> None:
        script = "import sys\nfor value in (1, 2):\n    print(value)\n"
        # The interpreter path is part of the heading, and a checkout under a long directory (a
        # git worktree, a deep CI path) is long enough to push the script past the heading limit.
        # This case is about newline collapsing, so give it room and leave truncation to its own test.
        with patch.object(workspace_lib, "EVIDENCE_HEADING_MAX_CHARS", 400):
            record_evidence(self.project_dir, "T01", [sys.executable, "-c", script])
        text = self.evidence.read_text(encoding="utf-8")
        heading = self._heading()
        self.assertNotIn("\n", heading)
        self.assertIn("for value in (1, 2):", heading)
        # The script's own lines must not have escaped the heading into the document.
        self.assertNotIn("\n    print(value)\n", text.split("- Recorded:")[0])
        self.assertIn("Command:", text)
        self.assertIn(shlex.join([sys.executable, "-c", script]), text)

    def test_a_long_command_is_truncated_with_an_ellipsis(self) -> None:
        record_evidence(self.project_dir, "T01", [sys.executable, "-c", "print('x')  #" + " y" * 300])
        heading = self._heading()
        self.assertTrue(heading.endswith("\u2026"), heading)
        self.assertLessEqual(len(heading) - len("## T01 — "), EVIDENCE_HEADING_MAX_CHARS)

    def test_a_command_at_the_limit_is_not_truncated(self) -> None:
        padding = "#" * (EVIDENCE_HEADING_MAX_CHARS - len(shlex.join([sys.executable, "-c", ""])))
        command = [sys.executable, "-c", padding]
        self.assertEqual(len(shlex.join(command)), EVIDENCE_HEADING_MAX_CHARS)
        record_evidence(self.project_dir, "T01", command)
        self.assertEqual(self._heading(), f"## T01 — {shlex.join(command)}")

    def test_a_command_containing_a_fence_does_not_end_the_block_early(self) -> None:
        record_evidence(self.project_dir, "T01", [sys.executable, "-c", "print('```')\n# " + "z" * 200])
        text = self.evidence.read_text(encoding="utf-8")
        # Scoped to the command block: the recorded output contains the same fence, and since T20
        # its block is sized too, so counting across the whole entry would count both.
        body = text.split("Command:", 1)[1].split("stdout:", 1)[0]
        fence = body.split("\n")[2]
        self.assertGreaterEqual(len(fence), 4, "the fence must be longer than the backticks inside it")
        self.assertEqual(body.count(fence), 2, "the block must open and close on the sized fence")

    def test_output_containing_a_fence_does_not_close_its_block_early(self) -> None:
        record_evidence(self.project_dir, "T01", [sys.executable, "-c", "print('```')\nprint('after')"])
        text = self.evidence.read_text(encoding="utf-8")
        block = text.split("stdout:", 1)[1]
        fence = block.split("\n")[2]
        self.assertEqual(fence, "````", "the fence must outgrow the backticks in the output")
        self.assertEqual(block.count(fence), 2, "the block must open and close on the sized fence")
        self.assertIn("after", block.split(fence)[1], "output after the fence stays inside the block")

    def test_output_without_a_fence_is_written_as_before(self) -> None:
        record_evidence(self.project_dir, "T01", [sys.executable, "-c", "print('plain')"])
        block = self.evidence.read_text(encoding="utf-8").split("stdout:", 1)[1]
        self.assertEqual(block.split("\n")[2], "```")


class RecordEvidenceCliTests(_ProjectFixture):
    def test_the_cli_returns_zero_and_names_the_evidence_file(self) -> None:
        code = _call_manage(
            [
                "record-evidence",
                str(self.project_dir),
                "--task",
                "T01",
                "--",
                sys.executable,
                "-c",
                "print('ok')",
            ]
        )
        self.assertEqual(code, 0)
        self.assertIn("Exit code: 0 (passed)", self.evidence.read_text(encoding="utf-8"))

    def test_the_cli_returns_one_for_a_failing_command(self) -> None:
        code = _call_manage(
            [
                "record-evidence",
                str(self.project_dir),
                "--task",
                "T01",
                "--",
                sys.executable,
                "-c",
                "raise SystemExit(2)",
            ]
        )
        self.assertEqual(code, 1)
        self.assertIn("Exit code: 2 (FAILED)", self.evidence.read_text(encoding="utf-8"))

    def test_the_cli_accepts_a_command_carrying_its_own_options(self) -> None:
        # The reason the separator is split off before argparse sees it: a real verification
        # command is full of flags, and one of them may be a bare `--`.
        code = _call_manage(
            [
                "record-evidence",
                str(self.project_dir),
                "--task",
                "T01",
                "--tail-lines",
                "3",
                "--",
                sys.executable,
                "-c",
                "import sys; print(sys.argv[1:])",
                "--flag",
                "--",
                "trailing",
            ]
        )
        self.assertEqual(code, 0)
        self.assertIn("['--flag', '--', 'trailing']", self.evidence.read_text(encoding="utf-8"))

    def test_the_cli_refuses_a_missing_separator_instead_of_guessing(self) -> None:
        code = _call_manage(["record-evidence", str(self.project_dir), "--task", "T01"])
        self.assertEqual(code, 1)
        self.assertFalse(self.evidence.read_text(encoding="utf-8").strip().endswith("passed)"))

    def test_the_cli_reports_an_unknown_task_without_a_traceback(self) -> None:
        result = subprocess.run(
            [
                sys.executable,
                str(MANAGER),
                "record-evidence",
                str(self.project_dir),
                "--task",
                "T99",
                "--",
                sys.executable,
                "-c",
                "pass",
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("ERROR:", result.stderr)
        self.assertNotIn("Traceback", result.stderr)


class MisrootedPathTests(_ProjectFixture):
    """The most repeated mistake in this workspace: a path relative to the wrong directory.

    Six incidents across five projects, three of them after the lesson was written down and one with
    the reflection entry on screen. Documentation demonstrably did not stop it, so the refusal below
    is the fix, and these tests pin both halves of it: it fires on the real mistake, and it stays
    silent on every invocation that already worked.
    """

    def test_a_project_relative_path_is_refused_before_the_command_runs(self) -> None:
        artifacts = self.project_dir / "artifacts"
        artifacts.mkdir(exist_ok=True)
        (artifacts / "check.sh").write_text("exit 0\n", encoding="utf-8")
        before = self.evidence.read_text(encoding="utf-8") if self.evidence.exists() else ""

        with self.assertRaises(WorkspaceError) as caught:
            record_evidence(self.project_dir, "T01", ["bash", "artifacts/check.sh"])

        message = str(caught.exception)
        self.assertIn("artifacts/check.sh", message)
        self.assertIn("'artifacts/check.sh' (argv)", message)
        self.assertIn(str(artifacts / "check.sh"), message)
        self.assertIn(str(self.target), message)
        self.assertIn("cwd the command would use:", message)
        after = self.evidence.read_text(encoding="utf-8") if self.evidence.exists() else ""
        self.assertEqual(after, before, "a refused command must not be recorded")

    def test_a_target_relative_path_still_runs(self) -> None:
        (self.target / "script.py").write_text("print('from target')\n", encoding="utf-8")

        code = record_evidence(self.project_dir, "T01", [sys.executable, "script.py"])

        self.assertEqual(code, 0)
        self.assertIn("from target", self.evidence.read_text(encoding="utf-8"))

    def test_a_path_present_in_both_places_is_not_refused(self) -> None:
        (self.target / "both.py").write_text("print('target copy')\n", encoding="utf-8")
        (self.project_dir / "both.py").write_text("print('project copy')\n", encoding="utf-8")

        code = record_evidence(self.project_dir, "T01", [sys.executable, "both.py"])

        self.assertEqual(code, 0)
        text = self.evidence.read_text(encoding="utf-8")
        self.assertIn("target copy", text)
        self.assertNotIn("project copy", text)

    def test_an_option_that_matches_a_project_file_is_not_treated_as_a_path(self) -> None:
        (self.project_dir / "spec.md").write_text("# spec\n", encoding="utf-8")

        code = record_evidence(
            self.project_dir, "T01", [sys.executable, "-c", "print('ok')", "--spec.md"]
        )

        self.assertEqual(code, 0)

    def test_an_argument_too_long_to_be_a_filename_is_left_to_the_command(self) -> None:
        # Probing this as a path raises OSError rather than returning False. The existing
        # truncation test caught it, which is the argument for negative controls: the guard was
        # correct about the mistake and wrong about everything else.
        code = record_evidence(
            self.project_dir, "T01", [sys.executable, "-c", "print('x')  #" + " y" * 300]
        )

        self.assertEqual(code, 0)

    def test_a_parent_relative_path_is_left_to_the_command(self) -> None:
        code = record_evidence(
            self.project_dir, "T01", [sys.executable, "-c", "pass", "../elsewhere.txt"]
        )

        self.assertEqual(code, 0)


class WorkspaceRootPathTests(_ProjectFixture):
    """The third root: a path that resolves under the workspace root but not under the target.

    c2 widens the misroot rule from the project directory alone to its parent as well, because the
    workspace root holds `memory/` and the launchers — the same mistake as a project-relative path,
    one level up. Both resolutions and the cwd are printed, and nothing is recorded.
    """

    def _at_root(self, relative: str) -> Path:
        path = self.project_dir.parent / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("workspace copy\n", encoding="utf-8")
        return path

    def test_a_workspace_root_relative_path_is_refused_with_both_resolutions(self) -> None:
        topic = self._at_root("memory/topic.md")
        before = self.evidence.read_text(encoding="utf-8") if self.evidence.exists() else ""

        with self.assertRaises(WorkspaceError) as caught:
            record_evidence(self.project_dir, "T01", [sys.executable, "-c", "pass", "memory/topic.md"])

        message = str(caught.exception)
        self.assertIn("'memory/topic.md' (argv)", message)
        self.assertIn(str(topic), message)
        self.assertIn(str(self.target / "memory" / "topic.md"), message)
        self.assertIn("cwd the command would use:", message)
        after = self.evidence.read_text(encoding="utf-8") if self.evidence.exists() else ""
        self.assertEqual(after, before, "a refused command must not be recorded")

    def test_a_workspace_root_path_present_in_the_target_still_runs(self) -> None:
        self._at_root("shared.py")
        (self.target / "shared.py").write_text("print('target copy')\n", encoding="utf-8")

        code = record_evidence(self.project_dir, "T01", [sys.executable, "shared.py"])

        self.assertEqual(code, 0)
        text = self.evidence.read_text(encoding="utf-8")
        self.assertIn("target copy", text)
        self.assertNotIn("workspace copy", text)

    def test_every_refused_site_appears_in_one_message(self) -> None:
        (self.project_dir / "a.md").write_text("a\n", encoding="utf-8")
        self._at_root("b.md")
        before = self.evidence.read_text(encoding="utf-8") if self.evidence.exists() else ""

        with self.assertRaises(WorkspaceError) as caught:
            record_evidence(self.project_dir, "T01", [sys.executable, "-c", "pass", "a.md", "b.md"])

        message = str(caught.exception)
        self.assertIn("argument 'a.md' (argv)", message)
        self.assertIn("argument 'b.md' (argv)", message)
        self.assertIn(str(self.project_dir / "a.md"), message)
        self.assertIn(str(self.project_dir.parent / "b.md"), message)
        self.assertEqual(message.count("cwd the command would use:"), 1)
        after = self.evidence.read_text(encoding="utf-8") if self.evidence.exists() else ""
        self.assertEqual(after, before, "a refused command must not be recorded")


class ShellOperatorTests(_ProjectFixture):
    """A pipeline written into argv, where no shell exists to interpret it.

    `record-evidence` runs with `shell=False`, so `-- pytest -q | tail -2` hands `pytest` the three
    extra arguments `|`, `tail` and `-2`. What the caller then sees is pytest's own complaint about
    an unrecognised path, which reads as the verification failing rather than as the invocation being
    wrong. Both halves are pinned here: the refusal fires on a bare operator, and stays silent for
    the same characters carried inside an argument.
    """

    def test_a_bare_pipe_is_refused_and_names_the_wrapper(self) -> None:
        before = self.evidence.read_text(encoding="utf-8")

        with self.assertRaises(WorkspaceError) as caught:
            record_evidence(self.project_dir, "T01", [sys.executable, "-c", "print(1)", "|", "tail", "-2"])

        message = str(caught.exception)
        self.assertIn("argv element #4: '|'", message)
        self.assertIn("bash -lc", message)
        # The suggestion has to be runnable, not merely indicative: the whole intended pipeline is
        # quoted as one argument to the shell.
        self.assertIn(shlex.quote(f"{sys.executable} -c print(1) | tail -2"), message)
        self.assertEqual(self.evidence.read_text(encoding="utf-8"), before, "nothing may be recorded")

    def test_every_operator_is_refused(self) -> None:
        for operator in ("|", "||", "&&", ";", ">", ">>"):
            with self.subTest(operator=operator):
                with self.assertRaises(WorkspaceError) as caught:
                    record_evidence(self.project_dir, "T01", [sys.executable, "-c", "pass", operator, "out"])
                self.assertIn(repr(operator), str(caught.exception))

    def test_the_refusal_precedes_every_other_check(self) -> None:
        # An unknown task and a bare operator are both wrong; the operator is the one the caller can
        # act on, so it must not be masked by the task lookup.
        with self.assertRaises(WorkspaceError) as caught:
            record_evidence(self.project_dir, "T99", [sys.executable, "-c", "pass", "&&", "true"])
        self.assertIn("&&", str(caught.exception))
        self.assertNotIn("unknown task", str(caught.exception))

    def test_an_operator_inside_a_quoted_argument_still_runs(self) -> None:
        # The negative control, and the reason the check looks at whole argv elements: this command
        # is correct as written, and `test_no_shell_is_interposed` already relies on it running.
        code = record_evidence(self.project_dir, "T01", [sys.executable, "-c", "print('a | b > c && d; e')"])

        self.assertEqual(code, 0)
        self.assertIn("a | b > c && d; e", self.evidence.read_text(encoding="utf-8"))

    def test_an_argument_that_merely_contains_an_operator_still_runs(self) -> None:
        code = record_evidence(self.project_dir, "T01", [sys.executable, "-c", "pass", "--filter=a||b"])

        self.assertEqual(code, 0)

    def test_the_cli_refuses_without_a_traceback(self) -> None:
        code = _call_manage(
            [
                "record-evidence",
                str(self.project_dir),
                "--task",
                "T01",
                "--",
                sys.executable,
                "-c",
                "print(1)",
                ">",
                "out.txt",
            ]
        )

        self.assertEqual(code, 1)
        self.assertFalse((self.target / "out.txt").exists())


class EvidenceAppendDurabilityTests(_ProjectFixture):
    """Appending an entry is a read-modify-write of a file that is the project's only record.

    The previous form did it with an unlocked `write_text`, which truncates before writing. Two
    failures follow from that and both have precedent in this workspace: an interruption mid-write
    destroys every earlier entry along with the one being added, and two concurrent appends both read
    the same file and the second silently discards the first.
    """

    def _record(self, marker: str) -> int:
        return record_evidence(self.project_dir, "T01", [sys.executable, "-c", f"print({marker!r})"])

    def test_an_interrupted_write_leaves_the_previous_file_intact(self) -> None:
        self._record("first")
        before = self.evidence.read_bytes()

        with _interrupted_evidence_replace():
            with self.assertRaises(WorkspaceError) as caught:
                self._record("second")

        self.assertIn("cannot write", str(caught.exception))
        self.assertEqual(self.evidence.read_bytes(), before, "the earlier entry must survive")
        self.assertNotIn("second", before.decode("utf-8"))

    def test_a_failed_write_leaves_no_temporary_file_behind(self) -> None:
        with _interrupted_evidence_replace():
            with self.assertRaises(WorkspaceError):
                self._record("first")

        leftovers = [path.name for path in self.project_dir.iterdir() if path.name.endswith(".tmp")]
        self.assertEqual(leftovers, [])

    def test_two_serialized_appends_both_survive(self) -> None:
        self._record("first")
        self._record("second")

        text = self.evidence.read_text(encoding="utf-8")
        self.assertIn("first", text)
        self.assertIn("second", text)
        self.assertLess(text.index("first"), text.index("second"), "entries append in order")
        self.assertEqual(text.count("## T01"), 2)

    def test_the_append_takes_the_project_lock(self) -> None:
        # The lock is what makes "serialized" true rather than hopeful. Held by someone else, the
        # append refuses instead of overwriting whatever that holder is about to write.
        lock = self.project_dir / ".project.lock"
        lock.mkdir()
        (lock / "owner.json").write_text(json.dumps({"pid": 1, "created": "held"}), encoding="utf-8")
        before = self.evidence.read_bytes()

        with self.assertRaises(WorkspaceError) as caught:
            record_evidence(
                self.project_dir, "T01", [sys.executable, "-c", "print('x')"], lock_timeout=0.05
            )

        self.assertIn("lock is busy", str(caught.exception))
        self.assertEqual(self.evidence.read_bytes(), before)

    def test_the_lock_is_released_for_the_next_append(self) -> None:
        self._record("first")
        self.assertFalse((self.project_dir / ".project.lock").exists())
        self._record("second")
        self.assertFalse((self.project_dir / ".project.lock").exists())

    def test_the_recorded_entry_format_is_unchanged(self) -> None:
        # The atomic write replaces how the bytes land, not what they are.
        self._record("hello")

        text = self.evidence.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("# Evidence\n"))
        self.assertIn("- Working directory: ", text)
        self.assertIn("- Exit code: 0 (passed)", text)
        self.assertIn("stdout:", text)
        self.assertTrue(text.endswith("\n"))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()


class WorkspaceAwareToolTests(_ProjectFixture):
    """`research-validate .` recorded from the target: seven incidents, four after the lesson existed.

    The 0.4.5 guard cannot see it, because `.` exists under both the project directory and the
    target. The refusal is tied to the tool name, not the argument, because `ruff check .` and
    `pytest .` are the same spelling and are right.
    """

    def _tool(self, name: str) -> str:
        directory = self.root / "bin"
        directory.mkdir(exist_ok=True)
        script = directory / name
        script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        script.chmod(0o755)
        return str(script)

    def _refused(self, command: list[str]) -> str:
        before = self.evidence.read_text(encoding="utf-8")
        with self.assertRaises(WorkspaceError) as caught:
            record_evidence(self.project_dir, "T01", command)
        self.assertEqual(self.evidence.read_text(encoding="utf-8"), before, "a refusal must not be recorded")
        message = str(caught.exception)
        # The older misroot guard also raises WorkspaceError; pin that this refusal is the new one.
        self.assertIn("would not name the project or workspace", message)
        return message

    def test_a_bare_dot_is_refused_and_the_message_names_the_absolute_project_directory(self) -> None:
        message = self._refused(["research-validate", ".", "--report"])
        self.assertIn("'.'", message)
        self.assertIn(str(self.project_dir), message)
        self.assertIn(str(self.target), message)

    def test_the_launcher_may_be_named_by_its_absolute_path(self) -> None:
        message = self._refused([self._tool("research-project"), "context", "./project"])
        self.assertIn("'./project'", message)

    def test_a_parent_relative_and_a_dot_slash_argument_are_refused(self) -> None:
        self.assertIn("'..'", self._refused(["research-validate", ".."]))
        self.assertIn("'../x'", self._refused(["research-validate", "../x"]))

    def test_an_option_value_is_checked_by_value(self) -> None:
        message = self._refused(["research-project", "search-memory", "q", "--workspace-root=."])
        self.assertIn("'--workspace-root=.'", message)

    def test_a_relative_name_that_exists_in_the_project_directory_is_refused(self) -> None:
        # Present in both places, so the older misroot guard stays silent and only this one can fire.
        (self.project_dir / "spec.md").write_text("# spec\n", encoding="utf-8")
        (self.target / "spec.md").write_text("# target spec\n", encoding="utf-8")
        self.assertIn("'spec.md'", self._refused(["research-validate", "spec.md"]))

    def test_a_workspace_root_argument_is_refused_even_when_the_target_has_it(self) -> None:
        # Also present in both places: only the tool rule can see the workspace-root spelling.
        index = self.project_dir.parent / "INDEX.md"
        index.write_text("#\n", encoding="utf-8")
        (self.target / "INDEX.md").write_text("#\n", encoding="utf-8")
        message = self._refused(["research-validate", "INDEX.md"])
        self.assertIn(str(index), message)
        self.assertIn("resolves in the target", message)

    def test_a_shape_that_resolves_nowhere_says_so_on_both_sides(self) -> None:
        message = self._refused(["research-validate", "./nope"])
        self.assertIn("does not resolve in the project workspace", message)
        self.assertIn("does not resolve in the target", message)

    def test_the_same_spelling_is_accepted_for_any_other_tool(self) -> None:
        (self.target / "x.py").write_text("pass\n", encoding="utf-8")
        for command in (
            [sys.executable, "-c", "pass", "."],
            [sys.executable, "-c", "pass", "./x.py"],
            [sys.executable, "-c", "pass", "--root=."],
        ):
            with self.subTest(command=command[3:]):
                self.assertEqual(record_evidence(self.project_dir, "T01", command), 0)

    def test_absolute_options_words_and_empty_arguments_are_left_alone(self) -> None:
        tool = self._tool("research-project")
        for arguments in (
            [str(self.project_dir)],
            ["context", "--validate"],
            ["context", ""],
            ["x" * 300],  # too long to be a filename: probing it raises, which means "not a path"
        ):
            with self.subTest(arguments=[argument[:20] for argument in arguments]):
                self.assertEqual(record_evidence(self.project_dir, "T01", [tool, *arguments]), 0)

    def test_the_command_sees_the_project_directory_and_the_workspace_root(self) -> None:
        code = record_evidence(
            self.project_dir,
            "T01",
            [
                sys.executable,
                "-c",
                "import os; print(os.environ['RESEARCH_PROJECT_DIR']); print(os.environ['RESEARCH_WORKSPACE_ROOT'])",
            ],
        )
        self.assertEqual(code, 0)
        text = self.evidence.read_text(encoding="utf-8")
        self.assertIn(str(self.project_dir.resolve()), text)
        self.assertIn(str(self.workspace_root.resolve()), text)


class ShellScriptSiteTests(_ProjectFixture):
    """An inline shell script is a second argv surface, and the recorded incident is the wrapper.

    ev-e70dfb… named `out=$(research-validate . 2>&1)` and `docker exec x bash -c …` as the shapes
    that actually happen. Both are covered by scanning every token of every script the shell helpers
    find — at any argv position, with separators cut before tokenizing so `out=$(` cannot hide the
    tool from a naive split. The refusal still prints both resolutions and the cwd, and records
    nothing.
    """

    def _refused(self, command: list[str]) -> str:
        before = self.evidence.read_text(encoding="utf-8") if self.evidence.exists() else ""
        with self.assertRaises(WorkspaceError) as caught:
            record_evidence(self.project_dir, "T01", command)
        after = self.evidence.read_text(encoding="utf-8") if self.evidence.exists() else ""
        self.assertEqual(after, before, "a refused command must not be recorded")
        return str(caught.exception)

    def test_a_project_relative_path_inside_an_inline_script_is_refused(self) -> None:
        for shell in ("bash", "sh"):
            with self.subTest(shell=shell):
                message = self._refused([shell, "-c", "cat spec.md"])
                self.assertIn("argument 'spec.md' (inline shell script)", message)
                self.assertIn(str(self.project_dir / "spec.md"), message)
                self.assertIn(str(self.target / "spec.md"), message)
                self.assertIn("cwd the command would use:", message)

    def test_a_workspace_root_path_inside_an_inline_script_is_refused(self) -> None:
        topic = self.project_dir.parent / "memory" / "topic.md"
        topic.parent.mkdir(exist_ok=True)
        topic.write_text("note\n", encoding="utf-8")

        message = self._refused(["bash", "-c", "cat memory/topic.md"])

        self.assertIn("argument 'memory/topic.md' (inline shell script)", message)
        self.assertIn(str(topic), message)
        self.assertIn(str(self.target / "memory" / "topic.md"), message)

    def test_a_tool_and_a_dot_inside_command_substitution_are_refused(self) -> None:
        message = self._refused(["bash", "-c", "out=$(research-validate . 2>&1)"])
        self.assertIn("would not name the project or workspace", message)
        self.assertIn("'.'", message)
        self.assertIn("(inline shell script)", message)
        self.assertIn(str(self.project_dir), message)
        self.assertIn(str(self.target), message)

    def test_a_shell_wrapper_outside_argv_zero_is_scanned_before_the_command_runs(self) -> None:
        message = self._refused(["docker", "exec", "x", "bash", "-c", "research-validate ."])
        self.assertIn("would not name the project or workspace", message)
        self.assertIn("(inline shell script)", message)

    def test_an_unbalanced_quote_still_surfaces_the_tool_and_its_argument(self) -> None:
        # The naive split raises here; the whitespace fallback must still name the tool and the dot.
        message = self._refused(["bash", "-c", "research-validate . 'x"])
        self.assertIn("would not name the project or workspace", message)
        self.assertIn("'.'", message)

    def test_a_heredoc_body_naming_a_workspace_file_is_refused(self) -> None:
        message = self._refused(["bash", "-c", "cat <<EOF\nspec.md\nEOF"])
        self.assertIn("argument 'spec.md' (inline shell script)", message)

    def test_a_wrapper_shares_one_script_site_between_the_warnings_and_the_refusal(self) -> None:
        self.assertIn("pipefail", self._refused(["docker", "exec", "x", "bash", "-c", "echo a | cat"]))
        self.assertIn("would not name the project or workspace", self._refused(
            ["docker", "exec", "x", "bash", "-c", "research-validate ."]
        ))

    def test_a_target_relative_path_inside_a_script_still_runs(self) -> None:
        (self.target / "notes.txt").write_text("hello from target\n", encoding="utf-8")

        code = record_evidence(self.project_dir, "T01", ["bash", "-c", "cat notes.txt"])

        self.assertEqual(code, 0)
        self.assertIn("hello from target", self.evidence.read_text(encoding="utf-8"))

    def test_an_ordinary_command_with_a_dot_inside_a_script_is_left_alone(self) -> None:
        result = record_evidence_result(self.project_dir, "T01", ["bash", "-c", "echo ."])
        self.assertEqual(result.exit_code, 0)
        self.assertIn(result.record_id, self.evidence.read_text(encoding="utf-8"))

    def test_a_non_shell_dash_c_program_is_not_a_script_site(self) -> None:
        code = record_evidence(self.project_dir, "T01", [sys.executable, "-c", "print('spec.md')"])
        self.assertEqual(code, 0)

    def test_a_shell_without_an_inline_script_has_no_script_sites(self) -> None:
        (self.target / "check.sh").write_text("exit 0\n", encoding="utf-8")

        code = record_evidence(self.project_dir, "T01", ["bash", "check.sh"])

        self.assertEqual(code, 0)


class LaunchHintTests(_ProjectFixture):
    """A recorded 126/127 says only that something was not found; the hint says where it looked."""

    def test_exit_127_carries_a_hint_naming_both_directories(self) -> None:
        result = record_evidence_result(self.project_dir, "T01", ["bash", "-c", "exit 127"])
        self.assertEqual(result.exit_code, 127)
        self.assertIn(str(self.target), result.hint)
        self.assertIn(str(self.project_dir.resolve()), result.hint)
        self.assertIn("RESEARCH_PROJECT_DIR", result.hint)

    def test_a_no_such_file_message_carries_the_hint_whatever_the_exit_code(self) -> None:
        result = record_evidence_result(self.project_dir, "T01", ["ls", "no-such-file-anywhere"])
        self.assertNotEqual(result.exit_code, 0)
        self.assertNotIn(result.exit_code, (126, 127))
        self.assertTrue(result.hint)

    def test_a_passing_or_ordinary_failure_has_no_hint(self) -> None:
        passing = record_evidence_result(self.project_dir, "T01", [sys.executable, "-c", "pass"])
        failing = record_evidence_result(self.project_dir, "T01", [sys.executable, "-c", "raise SystemExit(3)"])
        self.assertEqual((passing.hint, failing.hint), ("", ""))
        self.assertNotIn("hint", passing.as_dict())

    def test_the_json_result_gains_an_empty_warnings_list_and_the_hint_only_when_set(self) -> None:
        state = self._state()
        state["tasks"][0]["status"] = "RUNNING"  # a TODO task would add its own warning
        self._write(state)
        passing = record_evidence_result(self.project_dir, "T01", [sys.executable, "-c", "pass"]).as_dict()
        hinted = record_evidence_result(self.project_dir, "T01", ["bash", "-c", "exit 127"]).as_dict()
        self.assertEqual(passing["warnings"], [])
        self.assertEqual(passing["recorded"], True)
        self.assertIn("hint", hinted)

    def test_the_cli_prints_the_hint_on_stderr_for_a_human_reader(self) -> None:
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = _call_manage(
                ["record-evidence", str(self.project_dir), "--task", "T01", "--", "bash", "-c", "exit 127"]
            )
        self.assertEqual(code, 1)
        self.assertIn("HINT:", stderr.getvalue())
        self.assertIn(str(self.target), stderr.getvalue())


class _ScriptedClock:
    """Stand-in for `workspace_lib.time`: `monotonic` returns the scripted values, then the real clock."""

    def __init__(self, *values: float) -> None:
        self.values = list(values)

    def monotonic(self) -> float:
        return self.values.pop(0) if self.values else time.monotonic()

    def __getattr__(self, name: str) -> Any:
        return getattr(time, name)


class ObservedDurationTests(_ProjectFixture):
    """The `observe` callback gets `ms` for a command that ran, from one clock read after the run."""

    def _observed(self, argv: list[str], clock: _ScriptedClock, run_error: "BaseException | None" = None) -> list[Any]:
        seen: list[dict[str, Any]] = []
        with patch.object(workspace_lib, "time", clock):
            if run_error is None:
                record_evidence_result(self.project_dir, "T01", argv, observe=seen.append)
            else:
                with patch.object(workspace_lib.subprocess, "run", side_effect=run_error):
                    with self.assertRaises(WorkspaceError):
                        record_evidence_result(self.project_dir, "T01", argv, observe=seen.append, timeout=1)
        return seen

    def test_the_persistable_observation_holds_the_truncated_difference_of_two_reads(self) -> None:
        seen = self._observed([sys.executable, "-c", "pass"], _ScriptedClock(5.0, 5.0019))
        self.assertEqual([item["status"] for item in seen], ["running", "persistable"])
        self.assertNotIn("ms", seen[0])
        self.assertEqual(seen[1]["ms"], 1)
        seen = self._observed([sys.executable, "-c", "pass"], _ScriptedClock(10.0, 12.5))
        self.assertEqual(seen[1]["ms"], 2500)

    def test_a_timed_out_command_reports_ms_and_a_launch_error_does_not(self) -> None:
        timeout = subprocess.TimeoutExpired(["slow"], 1)
        seen = self._observed(["slow"], _ScriptedClock(1.0, 4.0), run_error=timeout)
        self.assertEqual(seen[-1]["status"], "timeout")
        self.assertEqual(seen[-1]["ms"], 3000)
        for error in (FileNotFoundError("missing"), PermissionError("denied")):
            seen = self._observed(["broken"], _ScriptedClock(1.0, 4.0), run_error=error)
            self.assertEqual(seen[-1]["status"], "launch_error")
            self.assertNotIn("ms", seen[-1])


class CwdAndDryRunTests(_ProjectFixture):
    """`--cwd` and `--dry-run`: the two ways to find out where a command will run before it is permanent."""

    def setUp(self) -> None:
        super().setUp()
        self.elsewhere = self.root / "elsewhere"
        self.elsewhere.mkdir()

    def test_cwd_runs_the_command_there_and_records_that_directory(self) -> None:
        result = record_evidence_result(
            self.project_dir,
            "T01",
            [sys.executable, "-c", "import os; print(os.getcwd())"],
            cwd=self.elsewhere,
        )
        self.assertEqual(result.working_directory, str(self.elsewhere))
        text = self.evidence.read_text(encoding="utf-8")
        self.assertIn(f"- Working directory: {self.elsewhere}", text)
        self.assertIn(str(self.elsewhere.resolve()), text)

    def test_cwd_must_be_an_absolute_existing_directory(self) -> None:
        (self.root / "a-file").write_text("x", encoding="utf-8")
        for bad in (Path("elsewhere"), self.root / "missing", self.root / "a-file"):
            with self.subTest(cwd=str(bad)):
                with self.assertRaises(WorkspaceError) as caught:
                    record_evidence_result(self.project_dir, "T01", [sys.executable, "-c", "pass"], cwd=bad)
                self.assertIn("--cwd", str(caught.exception))

    def test_the_misroot_guard_judges_against_the_chosen_directory(self) -> None:
        (self.project_dir / "check.sh").write_text("exit 0\n", encoding="utf-8")
        with self.assertRaises(WorkspaceError) as caught:
            record_evidence_result(self.project_dir, "T01", ["bash", "check.sh"], cwd=self.elsewhere)
        self.assertIn(str(self.elsewhere), str(caught.exception))

    def test_a_dry_run_runs_nothing_records_nothing_and_has_no_exit_code(self) -> None:
        before = self.evidence.read_text(encoding="utf-8")
        with patch.object(workspace_lib.subprocess, "run", side_effect=AssertionError("must not run")):
            result = record_evidence_result(
                self.project_dir, "T01", ["bash", "-c", "echo $(ls)"], dry_run=True, cwd=self.elsewhere
            )
        self.assertEqual(self.evidence.read_text(encoding="utf-8"), before)
        payload = result.as_dict()
        self.assertEqual(
            (payload["recorded"], payload["dry_run"], payload["exit_code"], payload["passed"]),
            (False, True, None, None),
        )
        self.assertEqual(payload["command"], ["bash", "-c", "echo $(ls)"])
        self.assertEqual(payload["working_directory"], str(self.elsewhere))
        self.assertTrue(payload["warnings"], "the warnings are the point of a dry run")

    def test_a_dry_run_still_refuses_what_a_real_run_would_refuse(self) -> None:
        with self.assertRaises(WorkspaceError):
            record_evidence_result(self.project_dir, "T01", ["research-validate", "."], dry_run=True)

    def test_a_dry_run_refuses_a_workspace_only_path_before_it_reports_anything(self) -> None:
        (self.project_dir / "only-in-project.md").write_text("x\n", encoding="utf-8")

        with patch.object(workspace_lib.subprocess, "run", side_effect=AssertionError("must not run")):
            with self.assertRaises(WorkspaceError) as caught:
                record_evidence_result(
                    self.project_dir, "T01", [sys.executable, "-c", "pass", "only-in-project.md"], dry_run=True
                )

        message = str(caught.exception)
        self.assertIn("resolves in the project workspace", message)
        self.assertIn("does not resolve in the target", message)
        self.assertIn("cwd the command would use:", message)

    def test_the_cli_reports_a_dry_run_in_both_output_modes(self) -> None:
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = _call_manage(
                ["record-evidence", str(self.project_dir), "--task", "T01", "--dry-run", "--cwd", str(self.elsewhere),
                 "--", "bash", "-c", "cat <<EOF\nx\nEOF"]
            )
        self.assertEqual(code, 0)
        self.assertIn("Dry run: would run", stdout.getvalue())
        self.assertIn(str(self.elsewhere), stdout.getvalue())
        self.assertIn("WARNING:", stderr.getvalue())

        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = _call_manage(
                ["record-evidence", str(self.project_dir), "--task", "T01", "--dry-run", "--json",
                 "--", sys.executable, "-c", "pass"]
            )
        self.assertEqual(code, 0)
        self.assertFalse(json.loads(stdout.getvalue())["recorded"])


class CommandWarningTests(_ProjectFixture):
    """Warnings for the shapes that are sometimes intended; an unguarded pipe is refused, see its test."""

    def _warnings(self, command: list[str]) -> list[str]:
        return record_evidence_result(self.project_dir, "T01", command, dry_run=True).warnings

    def _shell_warnings(self, script: str) -> list[str]:
        return [w for w in self._warnings(["bash", "-c", script]) if "task T01" not in w]

    def test_a_heredoc_inside_an_inline_script_is_warned_about(self) -> None:
        found = self._shell_warnings("cat <<EOF\nx\nEOF")
        self.assertEqual(len(found), 1)
        self.assertIn("'<<'", found[0])

    def test_command_substitution_inside_an_inline_script_is_warned_about(self) -> None:
        found = self._shell_warnings("echo $(date)")
        self.assertEqual(len(found), 1)
        self.assertIn("'$('", found[0])

    def _refusal(self, command: list[str]) -> str:
        with self.assertRaises(WorkspaceError) as caught:
            record_evidence_result(self.project_dir, "T01", command, dry_run=True)
        return str(caught.exception)

    def test_an_unguarded_pipe_is_refused_before_it_runs_and_pipefail_or_or_passes(self) -> None:
        for script in ("pytest | tail -5", "pytest|tail -5", "pytest | tail -5; true"):
            with self.subTest(script=script):
                self.assertIn("pipefail", self._refusal(["bash", "-c", script]))
        for script in (
            "set -o pipefail; pytest | tail -5", "set -eo pipefail\npytest | tail -5", "a || b",
            "echo 'a | b'", 'echo "a | b"', "echo a \\| b",
        ):
            with self.subTest(script=script):
                self.assertEqual(self._shell_warnings(script), [])

    def test_every_inline_shell_refuses_an_unguarded_pipe_and_the_option_form_passes(self) -> None:
        for shell in ("sh", "zsh", "dash"):
            with self.subTest(shell=shell):
                self.assertIn("pipefail", self._refusal([shell, "-c", "pytest | tail -5"]))
        option = self._warnings(["bash", "-o", "pipefail", "-c", "pytest | tail -5"])
        self.assertEqual([w for w in option if "task T01" not in w], [])

    def test_a_later_inline_script_is_scanned_and_pipefail_may_follow_other_options(self) -> None:
        self.assertIn("pipefail", self._refusal(["bash", "-c", "true", "bash", "-c", "pytest | tail -5"]))
        for script in ("set -o errexit -o pipefail; a | b", "set -u -o nounset -o pipefail\na | b"):
            with self.subTest(script=script):
                self.assertEqual(self._shell_warnings(script), [])

    def test_pipefail_in_a_comment_still_refuses(self) -> None:
        self.assertIn("pipefail", self._refusal(["bash", "-c", "# set -o pipefail\npytest | tail -5"]))

    def test_an_unbalanced_quote_falls_back_to_the_pipe_check(self) -> None:
        self.assertIn("pipefail", self._refusal(["bash", "-c", "echo 'x | tail -5"]))
        self.assertEqual(self._shell_warnings("echo 'x'; set -o pipefail; echo 'a | b"), [])

    def test_the_refusal_names_both_ways_out_and_a_script_file_by_absolute_path_runs(self) -> None:
        message = self._refusal(["bash", "-c", "pytest | tail -5"])
        self.assertIn("set -o pipefail", message)
        self.assertIn("script file", message)
        check = self.project_dir / "check.sh"
        check.write_text("pytest | tail -5\n", encoding="utf-8")
        result = record_evidence_result(self.project_dir, "T01", ["bash", str(check)], dry_run=True)
        self.assertEqual([w for w in result.warnings if "task T01" not in w], [])

    def test_other_interpreters_flag_spellings_and_non_inline_commands_are_left_alone(self) -> None:
        for command in (
            ["bash", "check.sh"],
            ["bash", "-c"],
            ["bash", "--norc", "check.sh", "x | y"],
            [sys.executable, "-c", "print(1 | 2)"],
        ):
            with self.subTest(command=command):
                self.assertEqual([w for w in self._warnings(command) if "task T01" not in w], [])
        self.assertTrue(self._warnings(["sh", "-lc", "cat <<X\nX"]))

    def test_a_task_that_is_not_running_is_warned_about_with_its_verification_and_still_recorded(self) -> None:
        result = record_evidence_result(self.project_dir, "T01", [sys.executable, "-c", "pass"])
        self.assertEqual(len(result.warnings), 1)
        self.assertIn("TODO", result.warnings[0])
        self.assertIn("A command says so", result.warnings[0])
        self.assertIn(result.record_id, self.evidence.read_text(encoding="utf-8"))

    def test_a_running_task_and_a_closure_step_get_no_task_warning(self) -> None:
        state = self._state()
        state["tasks"][0]["status"] = "RUNNING"
        self._write(state)
        self.assertEqual(self._warnings([sys.executable, "-c", "pass"]), [])
        step = record_evidence_result(self.project_dir, None, [sys.executable, "-c", "pass"], step="report")
        self.assertEqual(step.warnings, [])

    def test_the_cli_prints_warnings_on_stderr_for_a_real_run(self) -> None:
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = _call_manage(
                ["record-evidence", str(self.project_dir), "--task", "T01", "--", sys.executable, "-c", "pass"]
            )
        self.assertEqual(code, 0)
        self.assertIn("WARNING: task T01 is TODO", stderr.getvalue())


class SecretReadGuardTests(_ProjectFixture):
    """c4: a secret read must not be captured into `evidence.md`.

    The recorded incident is a Keychain bearer token written to `evidence.md` by
    `security find-generic-password -w` with no redirect. The guard refuses before the command runs
    and prints the redirect form; a redirected spelling is accepted. No real secret command is run:
    every refusal happens before execution, and the accepted cases use `echo`.
    """

    def _refused(self, command: list[str]) -> str:
        before = self.evidence.read_text(encoding="utf-8")
        with self.assertRaises(WorkspaceError) as caught:
            record_evidence(self.project_dir, "T01", command)
        self.assertEqual(self.evidence.read_text(encoding="utf-8"), before, "a refusal must not be recorded")
        return str(caught.exception)

    def test_a_keychain_password_read_is_refused_with_the_redirect_form(self) -> None:
        message = self._refused(["security", "find-generic-password", "-s", "svc", "-a", "user", "-w"])
        self.assertIn("reads a secret into stdout", message)
        self.assertIn("find-generic-password", message)
        self.assertIn("> /dev/null", message)
        self.assertIn("bash -lc", message)

    def test_the_redirected_inline_form_is_accepted(self) -> None:
        code = record_evidence(
            self.project_dir,
            "T01",
            ["bash", "-lc", "echo security find-generic-password -w > /dev/null"],
        )
        self.assertEqual(code, 0)
        self.assertIn("> /dev/null", self.evidence.read_text(encoding="utf-8"))

    def test_the_named_readers_are_refused(self) -> None:
        for command in (
            ["bw", "get", "password", "item"],
            ["op", "read", "op://vault/item/password"],
            ["bash", "-c", "echo $BW_SESSION"],
        ):
            with self.subTest(command=command):
                self.assertIn("secret", self._refused(command))

    def test_a_security_read_without_w_is_not_the_secret(self) -> None:
        code = record_evidence(
            self.project_dir, "T01", ["bash", "-c", "echo security find-generic-password -s svc"]
        )
        self.assertEqual(code, 0)

    def test_a_redirected_stderr_is_not_a_stdout_redirect(self) -> None:
        self.assertIn("secret", self._refused(["bash", "-c", "echo security find-generic-password -w 2>/dev/null"]))

    def test_a_command_that_merely_mentions_the_reader_is_left_alone(self) -> None:
        code = record_evidence(
            self.project_dir, "T01", [sys.executable, "-c", "print('security find-generic-password')"]
        )
        self.assertEqual(code, 0)

    def test_a_secret_read_inside_command_substitution_is_refused(self) -> None:
        message = self._refused(["bash", "-c", "out=$(security find-generic-password -w); echo ${#out}"])
        self.assertIn("security find-generic-password", message)


class PreCommitRewriteTests(_ProjectFixture):
    """c9: a `pre-commit` run that rewrote files is recorded as outcome `rewrite`, still a failure."""

    PHRASE = "files were modified by this hook"

    def _fake_hook(self, *, phrase: bool, exit_code: int = 1) -> str:
        """An executable named pre-commit, so the basename rule applies without a real hook installed."""
        hook = self.target / "pre-commit"
        message = f"echo '{self.PHRASE}' >&2\n" if phrase else "echo 'trailing whitespace' >&2\n"
        hook.write_text(f"#!/bin/sh\n{message}exit {exit_code}\n", encoding="utf-8")
        hook.chmod(0o755)
        return str(hook)

    def test_a_rewriting_hook_is_recorded_as_rewrite_and_stays_a_failure(self) -> None:
        result = record_evidence_result(self.project_dir, "T01", [self._fake_hook(phrase=True)])

        self.assertEqual(result.exit_code, 1)
        self.assertEqual(result.outcome, "rewrite")
        self.assertTrue(any("run the check again" in warning for warning in result.warnings))
        text = self.evidence.read_text(encoding="utf-8")
        self.assertIn("- Outcome: rewrite\n", text)
        self.assertLess(text.index("- Outcome: rewrite\n"), text.index("```"))

    def test_the_rewrite_outcome_reaches_the_json_result_and_the_entry_rows(self) -> None:
        result = record_evidence_result(self.project_dir, "T01", [self._fake_hook(phrase=True)])

        payload = result.as_dict()
        self.assertEqual(payload["outcome"], "rewrite")
        self.assertFalse(payload["passed"])
        rows = evidence_entries(self.project_dir, task_id="T01")["entries"]
        self.assertEqual([row["outcome"] for row in rows], ["rewrite"])
        self.assertEqual(rows[0]["passed"], False)

    def test_a_plain_failure_gets_no_outcome(self) -> None:
        result = record_evidence_result(self.project_dir, "T01", [self._fake_hook(phrase=False)])

        self.assertIsNone(result.outcome)
        self.assertNotIn("outcome", result.as_dict())
        self.assertEqual(evidence_entries(self.project_dir, task_id="T01")["entries"][0]["outcome"], None)
        self.assertNotIn("- Outcome:", self.evidence.read_text(encoding="utf-8"))

    def test_the_phrase_from_a_command_that_is_not_pre_commit_gets_no_outcome(self) -> None:
        command = [sys.executable, "-c", f"import sys; print({self.PHRASE!r}, file=sys.stderr); sys.exit(1)"]
        result = record_evidence_result(self.project_dir, "T01", command)

        self.assertEqual(result.exit_code, 1)
        self.assertIsNone(result.outcome)

    def test_a_pre_commit_run_that_passes_gets_no_outcome(self) -> None:
        result = record_evidence_result(self.project_dir, "T01", [self._fake_hook(phrase=True, exit_code=0)])

        self.assertEqual(result.exit_code, 0)
        self.assertIsNone(result.outcome)

    def test_a_rewrite_counts_as_a_failed_attempt(self) -> None:
        record_evidence_result(self.project_dir, "T01", [self._fake_hook(phrase=True)])

        self.assertTrue(_had_failed_attempt(self.project_dir, "T01"))

    def test_the_cli_json_reports_the_rewrite_outcome(self) -> None:
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = _call_manage(
                ["record-evidence", str(self.project_dir), "--task", "T01", "--json", "--",
                 self._fake_hook(phrase=True)]
            )

        self.assertEqual(code, 1)
        self.assertEqual(json.loads(stdout.getvalue())["outcome"], "rewrite")

    def test_the_cli_prints_the_run_again_summary_on_stderr(self) -> None:
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            _call_manage(
                ["record-evidence", str(self.project_dir), "--task", "T01", "--", self._fake_hook(phrase=True)]
            )

        self.assertIn("run the check again", stderr.getvalue())

    def test_pre_commit_is_matched_by_basename_in_argv_or_an_unquoted_word_of_a_script(self) -> None:
        self.assertTrue(command_runs_precommit(["/usr/local/bin/pre-commit", "run", "--all-files"]))
        self.assertTrue(command_runs_precommit(["bash", "-c", "cd x && pre-commit run"]))
        self.assertFalse(command_runs_precommit(["bash", "-c", "echo 'pre-commit'"]))
        self.assertFalse(command_runs_precommit(["bash", "-c", "# pre-commit\nuv run pytest"]))
        self.assertTrue(command_runs_precommit(["uv", "run", "pre-commit", "run", "--all-files"]))
        self.assertTrue(command_runs_precommit(["uvx", "pre-commit", "run"]))
        self.assertTrue(command_runs_precommit(["uv", "run", "--frozen", "pre-commit", "run"]))
        self.assertTrue(command_runs_precommit(["pipx", "run", "pre-commit"]))
        self.assertFalse(command_runs_precommit(["uv", "run", "pytest", "-q"]))
        self.assertFalse(command_runs_precommit(["cat", "pre-commit"]))
        self.assertFalse(command_runs_precommit(["ls", ".git/hooks/pre-commit"]))
        self.assertFalse(command_runs_precommit([]))
        self.assertFalse(command_runs_precommit(["git", "commit", "-m", "pre-commit hook"]))
        self.assertFalse(command_runs_precommit(["python3", "-m", "pre_commit"]))

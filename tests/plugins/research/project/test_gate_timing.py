"""Gate timing (Phase A): `durations_ms` in a gate record and the `run` note of a `gate-run` invocation line."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import workspace_gates as gates
import workspace_lib as lib

from tests.plugins.research.project.test_invocations import _lines, _manage, _stdin
from tests.plugins.research.project.test_workspace_gates import (
    FULL_SET,
    GATE_FILES,
    PYTEST,
    approve,
    finish,
    make_project,
    make_repo,
    ok_command,
    refused_text,
    run_gates,
    set_worktrees,
    start,
    waive,
    work,
)


@pytest.fixture
def gated_project(tmp_path: Path) -> tuple[Path, Path]:
    """The `gated` fixture of test_workspace_gates: approved lint, types and tests commands, T01 running."""
    repo = make_repo(tmp_path, GATE_FILES)
    project = make_project(tmp_path, repo)
    approve(project, FULL_SET)
    start(project)
    return project, repo


def durations_of(project: Path) -> "dict[str, Any] | None":
    record = json.loads((project / "observability" / "T01.json").read_text(encoding="utf-8"))
    return record.get("durations_ms")


class TestDurations:
    def test_a_run_writes_one_integer_per_command_and_the_record_validates(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path, GATE_FILES)
        project = make_project(tmp_path, repo)
        approve(project, [ok_command("lint", "lint"), ok_command("types", "types")])
        waive(project, ["tests"])
        start(project)
        work(repo)
        run_gates(project)
        durations = durations_of(project)
        assert durations is not None and set(durations) == {"lint", "types"}
        assert all(type(value) is int and value >= 0 for value in durations.values())
        journal = json.loads((project / ".operations" / "gates-t01-1.json").read_text(encoding="utf-8"))
        assert durations == {"lint": journal["attempts"][0]["ms"], "types": journal["attempts"][1]["ms"]}
        record = json.loads((project / "observability" / "T01.json").read_text(encoding="utf-8"))
        assert gates.observe.validate_record(record) == []

    def test_a_launch_error_on_a_middle_command_leaves_only_it_without_a_key(
        self, tmp_path: Path
    ) -> None:
        # Commands run in parallel, so a launch error does not keep the later ones from running or timing.
        repo = make_repo(tmp_path, GATE_FILES)
        project = make_project(tmp_path, repo)
        missing = {"id": "types", "kind": "types", "argv": ["definitely-not-installed-tool"]}
        approve(project, [ok_command("lint", "lint"), missing, {"id": "tests", "kind": "tests", "argv": PYTEST}])
        start(project)
        run_gates(project)
        durations = durations_of(project)
        assert durations is not None and set(durations) == {"lint", "tests"}

    def test_a_launch_error_on_the_first_command_leaves_the_others_with_a_key(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path, GATE_FILES)
        project = make_project(tmp_path, repo)
        missing = {"id": "lint", "kind": "lint", "argv": ["definitely-not-installed-tool"]}
        approve(project, [missing, ok_command("types", "types"), {"id": "tests", "kind": "tests", "argv": PYTEST}])
        start(project)
        run_gates(project)
        durations = durations_of(project)
        assert durations is not None and set(durations) == {"types", "tests"}
        record = json.loads((project / "observability" / "T01.json").read_text(encoding="utf-8"))
        assert gates.observe.validate_record(record) == []

    def test_a_timed_out_command_has_a_key(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        repo = make_repo(tmp_path, GATE_FILES)
        project = make_project(tmp_path, repo)
        slow = {"id": "lint", "kind": "lint", "argv": [sys.executable, "-c", "pass", "slow-marker"]}
        approve(project, [slow, ok_command("types", "types"), {"id": "tests", "kind": "tests", "argv": PYTEST}])
        start(project)
        real = subprocess.run

        def run(argv: Any, *args: Any, **kwargs: Any) -> Any:
            if "slow-marker" in argv:
                raise subprocess.TimeoutExpired(argv, 1)
            return real(argv, *args, **kwargs)

        monkeypatch.setattr(lib.subprocess, "run", run)
        run_gates(project)
        durations = durations_of(project)
        assert durations is not None and "lint" in durations

    def test_a_run_with_no_approved_command_omits_the_field(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path, GATE_FILES)
        project = make_project(tmp_path, repo)
        waive(project, ["lint", "types", "tests"])
        start(project)
        work(repo)
        run_gates(project)
        assert durations_of(project) is None

    def test_edited_durations_change_the_hash(self, gated_project: tuple[Path, Path]) -> None:
        project, repo = gated_project
        work(repo)
        result = run_gates(project)
        record_path = project / "observability" / "T01.json"
        record = json.loads(record_path.read_text(encoding="utf-8"))
        assert record["durations_ms"]["lint"] != 987654321
        record["durations_ms"]["lint"] = 987654321
        record_path.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        assert "gate-failed: the record changed since the run" in refused_text(
            lambda: finish(project, record=result["evidence"][0])
        )


def _gated_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    monkeypatch.delenv("COVERAGE_RCFILE", raising=False)
    repo = make_repo(tmp_path, GATE_FILES)
    project = make_project(tmp_path, repo)
    approve(project, [ok_command("lint", "lint")])
    waive(project, ["types", "tests"])
    start(project)
    return project, repo


def test_a_gate_run_line_holds_the_run_of_the_result_and_no_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project, repo = _gated_project(tmp_path, monkeypatch)
    work(repo)
    capsys.readouterr()
    with patch("sys.stdin", new=_stdin('{"task": "T01"}')):
        assert _manage(["workflow", project, "gate-run", "-"]) == 0
    result = json.loads(capsys.readouterr().out)
    line = _lines(project)[-1]
    assert line["action"] == "gate-run" and line["exit"] == 0
    assert result["run"] == "gates-t01-1"
    assert line["run"] == result["run"]
    assert "task" not in line


def test_a_refused_gate_run_notes_no_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project, _ = _gated_project(tmp_path, monkeypatch)
    with patch("sys.stdin", new=_stdin('{"task": "T02"}')):
        assert _manage(["workflow", project, "gate-run", "-"]) == 1
    line = _lines(project)[-1]
    assert line["action"] == "gate-run" and "run" not in line


def test_a_gate_run_under_the_no_repository_waiver_notes_no_run(tmp_path: Path) -> None:
    project = make_project(tmp_path)
    set_worktrees(project, [])
    waive(project, ["no-repository"])
    start(project)
    with patch("sys.stdin", new=_stdin('{"task": "T01"}')):
        assert _manage(["workflow", project, "gate-run", "-"]) == 0
    line = _lines(project)[-1]
    assert line["action"] == "gate-run" and line["exit"] == 0
    assert "run" not in line

"""The `task start` hint: a file the design document names for a task that the task does not list.

The hint matches text, like `verification_order_warnings`, so it is a warning and never an error,
and it reads only the `Module and files` cell of the task's own row in `Implementation status`.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import workspace_lib as lib
from workspace_operations import task_operation

from tests.plugins.research.project.test_lifecycle_commands import planned

HEADER = "| Task | Module and files | Status | Deviation |\n| --- | --- | --- | --- |\n"


def design(rows: str, *, section: str = "## 13. Implementation status") -> str:
    later = "## 14. Later\n\n| T07 | `late/never.py` | x | y |\n"
    return f"# Design\n\n## 12. Decisions\n\nNone.\n\n{section}\n\n{HEADER}{rows}\n{later}"


def task(*paths: str) -> dict[str, Any]:
    return {"id": "T07", "outputs": [{"root": "target", "path": path, "required": True} for path in paths]}


def write(project: Path, text: str) -> None:
    (project / "artifacts").mkdir(exist_ok=True)
    (project / "artifacts" / "architecture.md").write_text(text, encoding="utf-8")


def hints(tmp_path: Path, text: str | None, *paths: str) -> list[str]:
    if text is not None:
        write(tmp_path, text)
    return lib.design_file_hints(tmp_path, task(*paths))


def test_a_missing_path_warns_once_per_path_in_order(tmp_path: Path) -> None:
    rows = "| T07 | `a/one.py`, `b/two.md`, `a/one.py` and `c/three.json` | not started | none |\n"
    found = hints(tmp_path, design(rows), "b/two.md")
    assert [w.split(" names ")[1].split(" for ")[0] for w in found] == ["a/one.py", "c/three.json"]


def test_the_warning_wording_is_conditional_on_the_lock(tmp_path: Path) -> None:
    (warning,) = hints(tmp_path, design("| T07 | `a/one.py` | x | none |\n"))
    assert warning == (
        "task T07: artifacts/architecture.md names a/one.py for T07, which is not among its outputs; "
        "if this project locks outputs at the first start (a gated project does), skip the task and add "
        "a new one that lists the file; otherwise add the file to the task's outputs"
    )


def test_a_listed_path_does_not_warn(tmp_path: Path) -> None:
    assert hints(tmp_path, design("| T07 | `a/one.py` | x | none |\n"), "a/one.py") == []


def test_matching_is_exact_not_a_suffix(tmp_path: Path) -> None:
    assert len(hints(tmp_path, design("| T07 | `a/one.py` | x | none |\n"), "src/a/one.py")) == 1


def test_a_bare_name_or_version_in_the_deviation_cell_does_not_warn(tmp_path: Path) -> None:
    rows = "| T07 | `a/one.py` | done | also touched `extra.py` and bumped `0.44.0` |\n"
    assert hints(tmp_path, design(rows), "a/one.py") == []


def test_a_version_or_prose_in_the_files_cell_is_skipped(tmp_path: Path) -> None:
    rows = "| T07 | `0.44.0` and plain.py, `README.md`, `notes` | x | none |\n"
    assert hints(tmp_path, design(rows), "README.md") == []


def test_the_design_file_itself_is_dropped(tmp_path: Path) -> None:
    assert hints(tmp_path, design("| T07 | `artifacts/architecture.md` | x | none |\n")) == []


def test_a_row_for_another_task_is_ignored(tmp_path: Path) -> None:
    rows = "| T08 | `a/one.py` | x | mentions T07 `b/two.py` |\n| T070 | `c/three.py` | x | none |\n"
    assert hints(tmp_path, design(rows)) == []


def test_the_task_id_may_be_in_backticks(tmp_path: Path) -> None:
    assert len(hints(tmp_path, design("| `T07` | `a/one.py` | x | none |\n"))) == 1


def test_no_design_file_means_no_hint(tmp_path: Path) -> None:
    assert lib.design_file_hints(tmp_path, task()) == []


def test_an_unreadable_design_file_means_no_hint(tmp_path: Path) -> None:
    (tmp_path / "artifacts").mkdir()
    (tmp_path / "artifacts" / "architecture.md").write_bytes(b"\xff\xfe\x00bad")
    assert lib.design_file_hints(tmp_path, task()) == []


def test_no_section_means_no_hint(tmp_path: Path) -> None:
    assert hints(tmp_path, "# Design\n\n| T07 | `a/one.py` | x | none |\n") == []


def test_no_row_for_the_task_means_no_hint(tmp_path: Path) -> None:
    assert hints(tmp_path, design("| T01 | `a/one.py` | x | none |\n")) == []


def test_a_row_without_a_path_means_no_hint(tmp_path: Path) -> None:
    assert hints(tmp_path, design("| T07 | prose only |\n| T07 |\n")) == []


def test_a_task_without_a_string_id_is_ignored(tmp_path: Path) -> None:
    write(tmp_path, design("| T07 | `a/one.py` | x | none |\n"))
    assert lib.design_file_hints(tmp_path, {"outputs": []}) == []


def test_task_start_reports_the_hint_and_never_blocks(tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.mkdir()
    project = lib.allocate_project(tmp_path / "workspace", title="Hint", working_directory=target, create_root=True)
    planned(project)
    write(project, design("| T01 | `src/new.py` | x | none |\n"))
    started = task_operation(project, "start", "T01", expected_revision=1)
    assert started["selected_task"]["status"] == "RUNNING"
    assert any("names src/new.py for T01" in warning for warning in started["warnings"])


@pytest.mark.parametrize("operation", ["start"])
def test_task_start_without_a_design_file_has_no_hint(tmp_path: Path, operation: str) -> None:
    target = tmp_path / "target"
    target.mkdir()
    project = lib.allocate_project(tmp_path / "workspace", title="Hint", working_directory=target, create_root=True)
    planned(project)
    started = task_operation(project, operation, "T01", expected_revision=1)
    assert not any("artifacts/architecture.md names" in warning for warning in started["warnings"])

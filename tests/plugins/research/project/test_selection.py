"""Changed-scope test selection (design 6.1): name tokens, non-hub importers, and the cases that mean `full`."""

from __future__ import annotations

from pathlib import Path

import workspace_selection as selection
from workspace_selection import Change


def make_tree(root: Path, files: "dict[str, str]") -> Path:
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text, encoding="utf-8")
    return root


def src(path: str, *, deleted: bool = False) -> Change:
    return Change(path, "source", deleted)


def test_a_changed_test_file_that_exists_is_selected(tmp_path: Path) -> None:
    make_tree(tmp_path, {"tests/test_a.py": "", "tests/test_b.py": ""})
    assert selection.select(tmp_path, [Change("tests/test_a.py", "test")]) == ["tests/test_a.py"]


def test_a_changed_test_file_that_was_deleted_selects_nothing(tmp_path: Path) -> None:
    make_tree(tmp_path, {"tests/test_b.py": ""})
    assert selection.select(tmp_path, [Change("tests/test_a.py", "test", True)]) == []


def test_a_test_named_for_the_module_is_selected(tmp_path: Path) -> None:
    make_tree(tmp_path, {"pkg/parser.py": "", "tests/test_parser.py": "", "tests/test_other.py": ""})
    assert selection.select(tmp_path, [src("pkg/parser.py")]) == ["tests/test_parser.py"]


def test_a_leading_token_shared_by_three_siblings_is_dropped(tmp_path: Path) -> None:
    make_tree(
        tmp_path,
        {
            "s/workspace_gates.py": "",
            "s/workspace_lib.py": "",
            "s/workspace_goldfish.py": "",
            "tests/test_gates.py": "",
            "tests/test_workspace_lib.py": "",
            "tests/test_workspace_unrelated.py": "",
        },
    )
    assert selection.select(tmp_path, [src("s/workspace_gates.py")]) == ["tests/test_gates.py"]


def test_a_leading_token_shared_by_two_siblings_is_kept(tmp_path: Path) -> None:
    make_tree(
        tmp_path,
        {"s/work_a.py": "", "s/work_b.py": "", "tests/test_a.py": "", "tests/test_work_a.py": ""},
    )
    assert selection.select(tmp_path, [src("s/work_a.py")]) == ["tests/test_work_a.py"]


def test_a_module_that_is_one_shared_token_keeps_it(tmp_path: Path) -> None:
    make_tree(
        tmp_path,
        {"s/work.py": "", "s/work_a.py": "", "s/work_b.py": "", "tests/test_work.py": "", "tests/test_x.py": ""},
    )
    assert selection.select(tmp_path, [src("s/work.py")]) == ["tests/test_work.py"]


def test_the_tokens_must_be_a_contiguous_run(tmp_path: Path) -> None:
    make_tree(
        tmp_path,
        {"s/manage_workspace.py": "", "tests/test_manage_x_workspace.py": "", "tests/test_manage_workspace_cli.py": ""},
    )
    assert selection.select(tmp_path, [src("s/manage_workspace.py")]) == ["tests/test_manage_workspace_cli.py"]


def test_a_suffix_style_test_name_is_read(tmp_path: Path) -> None:
    make_tree(tmp_path, {"pkg/parser.py": "", "tests/parser_test.py": ""})
    assert selection.select(tmp_path, [src("pkg/parser.py")]) == ["tests/parser_test.py"]


def test_importers_are_selected_whatever_their_name(tmp_path: Path) -> None:
    make_tree(
        tmp_path,
        {
            "s/core.py": "",
            "tests/test_one.py": "import core\n",
            "tests/test_two.py": "from core import thing\n",
            "tests/test_three.py": "from s import core\n",
            "tests/test_four.py": "def t():\n    import s.core as c\n",
            "tests/test_five.py": "import other\n",
            "tests/test_six.py": "import core_extras\nfrom coreish import x\n",
            "tests/test_seven.py": "x = 1\n",
            "tests/test_eight.py": "x = 1\n",
            "tests/test_nine.py": "x = 1\n",
            "tests/test_ten.py": "x = 1\n",
            "tests/test_eleven.py": "x = 1\n",
        },
    )
    assert selection.select(tmp_path, [src("s/core.py")]) == [
        "tests/test_four.py",
        "tests/test_one.py",
        "tests/test_three.py",
        "tests/test_two.py",
    ]


def test_a_hub_imported_by_more_than_half_the_tests_means_full(tmp_path: Path) -> None:
    files = {"s/hub.py": "", "tests/test_hub.py": "x = 1\n"}
    files.update({f"tests/test_u{index}.py": "import hub\n" for index in range(3)})
    files["tests/test_free.py"] = "x = 1\n"
    make_tree(tmp_path, files)
    # 3 of 5 test files import it (60 percent): a hub, whose change reaches too much to select from: full.
    assert selection.select(tmp_path, [src("s/hub.py")]) == []


def test_a_hub_beside_another_python_file_means_full(tmp_path: Path) -> None:
    files = {"s/hub.py": "", "s/parser.py": "", "tests/test_parser.py": "x = 1\n"}
    files.update({f"tests/test_u{index}.py": "import hub\n" for index in range(4)})
    make_tree(tmp_path, files)
    assert selection.select(tmp_path, [src("s/parser.py")]) == ["tests/test_parser.py"]
    assert selection.select(tmp_path, [src("s/parser.py"), src("s/hub.py")]) == []
    assert selection.select(tmp_path, [src("s/parser.py"), src("s/hub.py", deleted=True)]) == []


def test_a_module_imported_by_exactly_half_the_tests_is_not_a_hub(tmp_path: Path) -> None:
    make_tree(
        tmp_path,
        {
            "s/mid.py": "",
            "tests/test_a.py": "import mid\n",
            "tests/test_b.py": "import mid\n",
            "tests/test_c.py": "x = 1\n",
            "tests/test_d.py": "x = 1\n",
        },
    )
    assert selection.select(tmp_path, [src("s/mid.py")]) == ["tests/test_a.py", "tests/test_b.py"]


def test_the_result_is_sorted_and_free_of_duplicates(tmp_path: Path) -> None:
    make_tree(
        tmp_path,
        {
            "s/core.py": "",
            "tests/test_core.py": "import core\n",
            "tests/test_a.py": "x = 1\n",
            "tests/test_b.py": "x = 1\n",
            "tests/test_c.py": "x = 1\n",
        },
    )
    chosen = selection.select(tmp_path, [src("s/core.py"), Change("tests/test_core.py", "test")])
    assert chosen == ["tests/test_core.py"]


def test_a_deleted_source_selects_nothing(tmp_path: Path) -> None:
    make_tree(tmp_path, {"tests/test_parser.py": ""})
    assert selection.select(tmp_path, [src("pkg/parser.py", deleted=True)]) == []


def test_a_config_file_means_full(tmp_path: Path) -> None:
    make_tree(tmp_path, {"pkg/parser.py": "", "tests/test_parser.py": ""})
    changes = [src("pkg/parser.py"), Change("pyproject.toml", "config")]
    assert selection.select(tmp_path, changes) == []


def test_a_conftest_means_full(tmp_path: Path) -> None:
    make_tree(tmp_path, {"pkg/parser.py": "", "tests/test_parser.py": "", "tests/conftest.py": ""})
    assert selection.select(tmp_path, [src("pkg/parser.py"), Change("tests/conftest.py", "test")]) == []


def test_an_init_module_means_full(tmp_path: Path) -> None:
    make_tree(tmp_path, {"pkg/__init__.py": "", "tests/test___init__.py": ""})
    assert selection.select(tmp_path, [src("pkg/__init__.py")]) == []


def test_documents_and_other_files_alone_mean_full(tmp_path: Path) -> None:
    make_tree(tmp_path, {"tests/test_parser.py": ""})
    assert selection.select(tmp_path, [Change("README.md", "doc"), Change("data.bin", "other")]) == []


def test_a_document_beside_a_python_file_means_full(tmp_path: Path) -> None:
    """Doc tests read references/*.md, so a change beside a Python one cannot be covered by the Python tests."""
    make_tree(tmp_path, {"pkg/parser.py": "", "tests/test_parser.py": ""})
    assert selection.select(tmp_path, [src("pkg/parser.py")]) == ["tests/test_parser.py"]
    for extra in (Change("docs/x.md", "doc"), Change("data.json", "other"), Change("old.md", "doc", True)):
        assert selection.select(tmp_path, [src("pkg/parser.py"), extra]) == []


def test_a_helper_module_under_the_tests_directory_selects_its_importers(tmp_path: Path) -> None:
    make_tree(
        tmp_path,
        {
            "tests/helpers.py": "",
            "tests/test_a.py": "from tests.helpers import make\n",
            "tests/test_b.py": "x = 1\n",
            "tests/test_c.py": "x = 1\n",
        },
    )
    assert selection.select(tmp_path, [Change("tests/helpers.py", "test")]) == ["tests/test_a.py"]


def test_a_missing_tests_directory_means_full(tmp_path: Path) -> None:
    make_tree(tmp_path, {"pkg/parser.py": ""})
    assert selection.select(tmp_path, [src("pkg/parser.py")]) == []


def test_a_custom_tests_directory_is_searched_and_the_default_is_not(tmp_path: Path) -> None:
    make_tree(tmp_path, {"pkg/parser.py": "", "tests/test_parser.py": "", "spec/test_parser.py": ""})
    assert selection.select(tmp_path, [src("pkg/parser.py")], "spec/") == ["spec/test_parser.py"]
    assert selection.select(tmp_path, [src("pkg/parser.py")]) == ["tests/test_parser.py"]


def test_an_unparsable_test_file_is_skipped_not_fatal(tmp_path: Path) -> None:
    make_tree(
        tmp_path,
        {
            "s/core.py": "",
            "tests/test_bad.py": "def broken(:\n",
            "tests/test_good.py": "import core\n",
            "tests/test_c.py": "x = 1\n",
            "tests/test_d.py": "x = 1\n",
        },
    )
    assert selection.select(tmp_path, [src("s/core.py")]) == ["tests/test_good.py"]


def test_an_unreadable_test_file_is_skipped_not_fatal(tmp_path: Path) -> None:
    make_tree(tmp_path, {"s/core.py": "", "tests/test_good.py": "import core\n"})
    (tmp_path / "tests/test_binary.py").write_bytes(b"\xff\xfe\x00")
    (tmp_path / "tests/test_c.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "tests/test_d.py").write_text("x = 1\n", encoding="utf-8")
    assert selection.select(tmp_path, [src("s/core.py")]) == ["tests/test_good.py"]


def test_a_tests_directory_without_a_test_file_means_full(tmp_path: Path) -> None:
    make_tree(tmp_path, {"s/core.py": "", "tests/helpers.py": ""})
    assert selection.select(tmp_path, [src("s/core.py")]) == []


def test_a_path_that_names_a_directory_is_not_a_test(tmp_path: Path) -> None:
    make_tree(tmp_path, {"s/core.py": "", "tests/test_dir.py/x.txt": "", "tests/test_core.py": ""})
    assert selection.select(tmp_path, [src("s/core.py")]) == ["tests/test_core.py"]


def test_the_selection_is_the_same_on_every_call(tmp_path: Path) -> None:
    make_tree(tmp_path, {"s/core.py": "", "tests/test_core.py": "", "tests/test_x_core.py": ""})
    first = selection.select(tmp_path, [src("s/core.py")])
    assert first == selection.select(tmp_path, [src("s/core.py")]) == ["tests/test_core.py", "tests/test_x_core.py"]


def test_a_deleted_init_module_does_not_force_full(tmp_path: Path) -> None:
    make_tree(tmp_path, {"tests/test_a.py": ""})
    changes = [Change("pkg/__init__.py", "source", True), Change("tests/test_a.py", "test")]
    assert selection.select(tmp_path, changes) == ["tests/test_a.py"]


def test_a_python_file_of_another_class_selects_nothing(tmp_path: Path) -> None:
    make_tree(tmp_path, {"pkg/parser.py": "", "tests/test_parser.py": ""})
    assert selection.select(tmp_path, [Change("pkg/parser.py", "other")]) == []

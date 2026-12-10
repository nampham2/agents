"""Standing consent at the delivery and gates input sites (T05, sites 12-16 and 21-23).

In a lightweight project each site takes `confirmation: {"standing": "<opt-in id>"}` where the user's words would go,
and stores an ordinary record whose source is `standing:<id>`. In a normal-mode project the form is refused (R-STD1),
mixing it with `source` or `response` is refused (R-STD5), and a hand-typed `standing:` source is refused (R-STD4),
at every site and without writing anything.
"""

from __future__ import annotations

import json
import shlex
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import workspace_gates as gates
import workspace_lib as lib
from workspace_lib import DeliveryRules, WorkspaceError
from workspace_workflows import workflow

from tests.plugins.research.project.test_delivery import FILES, URL, entry_of, fetched, op, write_versions
from tests.plugins.research.project.test_goldfish import close as close_round
from tests.plugins.research.project.test_goldfish import open_round, report
from tests.plugins.research.project.test_lifecycle_commands import request
from tests.plugins.research.project.test_lightweight_opt_in import opt_in
from tests.plugins.research.project.test_packets import HEADING, _set
from tests.plugins.research.project.test_policy_five import _rewrite
from tests.plugins.research.project.test_workspace_gates import (
    LINT,
    TESTS,
    TYPES,
    make_project,
    make_repo,
    worktree_entry,
)
from tests.plugins.research.project.test_worktrees import add_worktree, git, make_repository, record
from tests.plugins.research.project.test_worktrees import make_project as worktree_project

STANDING = {"standing": "optin-1"}
SOURCE = "standing:optin-1"
FORMAT = {"id": "fmt", "kind": "format", "argv": [sys.executable, "-m", "ruff", "format", "."]}
FORMAT_TWO = {**FORMAT, "id": "fmt2"}
USER = {"source": "user reply", "response": "approve"}


@pytest.fixture(autouse=True)
def policy_seven(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lib, "NEW_PROJECT_POLICY", 7)


ORIGINAL_ACCEPTS = DeliveryRules.accepts_new_local_only


@pytest.fixture(autouse=True)
def local_only_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Policy 7 records no new local_only exemption (workspace_delivery.py:121); let the sites run to their words."""
    monkeypatch.setattr(DeliveryRules, "accepts_new_local_only", property(lambda self: True))


def _state(project: Path) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((project / "project.json").read_text(encoding="utf-8"))
    return data


def _bytes(project: Path) -> dict[str, bytes]:
    return {str(path.relative_to(project)): path.read_bytes() for path in sorted(project.rglob("*")) if path.is_file()}


@dataclass
class Env:
    """One project at one site: `call(words)` sends the site's request with `words` as its confirmation."""

    project: Path
    call: Callable[[dict[str, Any]], Any]
    stored: Callable[[], dict[str, Any]]


# --- delivery sites -----------------------------------------------------------------------------------------


def _delivery(tmp_path: Path, light: bool, *, remote: bool = True) -> tuple[Path, Path]:
    repository = make_repository(tmp_path)
    linked = add_worktree(repository)
    if remote:
        git(repository, "remote", "add", "origin", "https://github.com/o/r.git")
        fetched(repository)
    project = worktree_project(tmp_path, repository)
    if light:
        opt_in(project)
    record(project, linked)
    return project, linked


def _send(project: Path, linked: Path, operation: str, **fields: Any) -> Callable[[dict[str, Any]], Any]:
    return lambda words: op(project, linked, operation, **{**fields, "confirmation": words})


def _diff_round(project: Path, linked: Path) -> str:
    """Record a passing diff round on the worktree's head and return it; the release and the merge owe one."""
    head = git(linked, "rev-parse", "HEAD")
    opened = open_round(project, "diff", ("combined",), worktree=str(linked), commit=head)
    close_round(project, opened, reports=report(("combined",)))
    return head


def site_12_no_remote(tmp_path: Path, light: bool) -> Env:
    project, linked = _delivery(tmp_path, light, remote=False)
    return Env(
        project, _send(project, linked, "pull_request", exempt="no_remote"), lambda: entry_of(project)["pr_exemption"]
    )


def site_12_local_only(tmp_path: Path, light: bool) -> Env:
    project, linked = _delivery(tmp_path, light)
    return Env(
        project, _send(project, linked, "pull_request", exempt="local_only"), lambda: entry_of(project)["pr_exemption"]
    )


def site_13_replacing_local_only(tmp_path: Path, light: bool) -> Env:
    project, linked = _delivery(tmp_path, light)
    op(project, linked, "pull_request", exempt="local_only", confirmation=USER)
    return Env(
        project,
        _send(project, linked, "pull_request", replaces_exemption=True, host="github", url=URL, number=7),
        lambda: {"source": entry_of(project)["pr_exemption_replaced"]["replaced_source"]},
    )


def site_14_version_exemption(tmp_path: Path, light: bool) -> Env:
    project, linked = _delivery(tmp_path, light)
    return Env(
        project,
        _send(project, linked, "alpha", exempt=True, reason="docs-only project"),
        lambda: entry_of(project)["version_exemption"],
    )


def site_15_release_replacing_exemption(tmp_path: Path, light: bool) -> Env:
    project, linked = _delivery(tmp_path, light)
    op(project, linked, "alpha", exempt=True, reason="docs-only project", confirmation=USER)
    write_versions(linked, "0.24.0", None)
    git(linked, "add", "pyproject.toml", "plugin.json")
    git(linked, "commit", "-q", "-m", "release 0.24.0")
    _diff_round(project, linked)
    return Env(
        project,
        _send(project, linked, "release", version="0.24.0", files=FILES, replaces_exemption=True),
        lambda: {"source": entry_of(project)["version_exemption_replaced"]["replaced_source"]},
    )


def site_16_merge(tmp_path: Path, light: bool) -> Env:
    project, linked = _delivery(tmp_path, light)
    op(project, linked, "pull_request", host="github", url=URL, number=7, confirmation=USER)
    merged_head = _diff_round(project, linked)
    return Env(
        project,
        _send(project, linked, "merge", merge_state="merged", method="squash", evidence="abc123",
              merged_head=merged_head),
        lambda: entry_of(project)["merge"],
    )


# --- gates sites --------------------------------------------------------------------------------------------


REPOSITORY_FILES = {
    "README.md": "hello\n",
    "src/app.py": "def f():\n    return 1\n",
    "app.py": "x = 1\n",
    "NOTES.md": "n\n",
    # The discovery reads the commands the three gate kinds are approved from.
    "AGENTS.md": f"```bash\nruff check .\nty check .\n{shlex.join(TESTS['argv'])}\n```\n",
}


def _gates(tmp_path: Path, light: bool) -> Path:
    with patch.object(lib, "NEW_PROJECT_POLICY", None):  # a PLANNING project, moved to policy 7 below
        project = make_project(tmp_path, make_repo(tmp_path, REPOSITORY_FILES))
    _rewrite(project, 7)
    for task_id in ("T01", "T02"):
        _set(project, task_id, spec_refs=[HEADING])
    if light:
        opt_in(project)
    return project


def _gate(project: Path, operation: str, **fields: Any) -> Callable[[dict[str, Any]], Any]:
    def call(words: dict[str, Any]) -> Any:
        revision = _state(project)["revision"]
        body = request(project, f"g{revision}", operation=operation, confirmation=words, **fields)
        return workflow(project, "gates", {**body, "expected_revision": revision})

    return call


def site_21_gates_approve(tmp_path: Path, light: bool) -> Env:
    project = _gates(tmp_path, light)
    return Env(
        project, _gate(project, "approve", commands=[LINT, TYPES, TESTS]), lambda: _state(project)["gates"]["approval"]
    )


def site_22_gates_approve_remove(tmp_path: Path, light: bool) -> Env:
    project = _gates(tmp_path, light)
    _gate(project, "approve", commands=[LINT, TYPES, TESTS, FORMAT, FORMAT_TWO])(USER)
    # A removal under standing consent needs a replacement of its kind (R-GATE8): fmt2 is already approved.
    replacement = {**FORMAT_TWO, "argv": [*FORMAT_TWO["argv"], "-q"]}
    return Env(
        project,
        _gate(project, "approve", commands=[replacement], remove=["fmt"]),
        lambda: _state(project)["gates"]["approval"],
    )


def site_23_gates_waive(tmp_path: Path, light: bool) -> Env:
    project = _gates(tmp_path, light)
    return Env(
        project,
        _gate(project, "waive", kinds=["types"], reason="no checker"),
        lambda: _state(project)["gates"]["waiver"],
    )


SITES = [
    site_12_no_remote,
    site_12_local_only,
    site_13_replacing_local_only,
    site_14_version_exemption,
    site_15_release_replacing_exemption,
    site_16_merge,
    site_21_gates_approve,
    site_22_gates_approve_remove,
    site_23_gates_waive,
]
EVERY_SITE = pytest.mark.parametrize("site", SITES, ids=[site.__name__[5:] for site in SITES])
# A standing waiver is refused except for no-repository (R-GATE5), so the waive site takes standing in its own test.
STANDING_SITES = [site for site in SITES if site is not site_23_gates_waive]


@pytest.mark.parametrize("site", STANDING_SITES, ids=[site.__name__[5:] for site in STANDING_SITES])
def test_the_standing_form_is_stored_as_a_citation_of_the_opt_in(tmp_path: Path, site: Callable[..., Env]) -> None:
    env = site(tmp_path, True)
    env.call(STANDING)
    record_ = env.stored()
    assert record_["source"] == SOURCE
    if "response" in record_:
        assert "no new user words" in record_["response"] and "optin-1" in record_["response"]
    assert lib.validate_project(env.project).valid


@EVERY_SITE
def test_the_standing_form_is_refused_in_normal_mode(tmp_path: Path, site: Callable[..., Env]) -> None:
    env = site(tmp_path, False)
    before = _bytes(env.project)
    with pytest.raises(WorkspaceError, match=r"standing consent needs options\.mode lightweight"):
        env.call(STANDING)
    assert _bytes(env.project) == before


@EVERY_SITE
@pytest.mark.parametrize("extra", [{"source": "user reply"}, {"response": "yes"}, {"source": "u", "response": "y"}])
def test_the_standing_form_mixed_with_words_is_refused(
    tmp_path: Path, site: Callable[..., Env], extra: dict[str, str]
) -> None:
    env = site(tmp_path, True)
    before = _bytes(env.project)
    with pytest.raises(WorkspaceError, match="standing consent replaces source and response"):
        env.call({**STANDING, **extra})
    assert _bytes(env.project) == before


@EVERY_SITE
@pytest.mark.parametrize("light", [True, False], ids=["lightweight", "normal"])
def test_a_standing_source_typed_by_hand_is_refused(tmp_path: Path, site: Callable[..., Env], light: bool) -> None:
    env = site(tmp_path, light)
    before = _bytes(env.project)
    with pytest.raises(WorkspaceError, match="a source starting with 'standing:' is written by the tool"):
        env.call({"source": SOURCE, "response": "I stand by the opt-in"})
    assert _bytes(env.project) == before


@EVERY_SITE
def test_a_site_still_takes_the_users_own_words(tmp_path: Path, site: Callable[..., Env]) -> None:
    env = site(tmp_path, True)
    env.call(USER)
    assert (env.stored()["source"], lib.validate_project(env.project).valid) == ("user reply", True)


@EVERY_SITE
def test_a_standing_citation_of_another_opt_in_is_refused(tmp_path: Path, site: Callable[..., Env]) -> None:
    env = site(tmp_path, True)
    with pytest.raises(WorkspaceError, match="standing consent names 'optin-2'"):
        env.call({"standing": "optin-2"})


def test_policy_seven_records_no_new_local_only_exemption(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The standing form reaches site 12 and passes the normalizer; the site then refuses local_only as before."""
    monkeypatch.setattr(DeliveryRules, "accepts_new_local_only", ORIGINAL_ACCEPTS)
    env = site_12_local_only(tmp_path, True)
    with pytest.raises(WorkspaceError, match="a local_only exemption is no longer recorded at policy 2"):
        env.call(STANDING)


# --- R-GATE5: a standing waiver only for no-repository --------------------------------------------------------

STANDING_WAIVER = "a standing confirmation can only waive no-repository; waiving any other check needs the user's words"


@pytest.mark.parametrize(
    "kinds", [["tests"], ["lint"], ["types"], ["lint", "types", "tests"], ["no-repository", "types"]]
)
def test_a_standing_waiver_of_a_check_is_refused(tmp_path: Path, kinds: list[str]) -> None:
    project = _gates(tmp_path, True)
    before = _bytes(project)
    call = _gate(project, "waive", kinds=kinds, reason="no checker")
    with pytest.raises(WorkspaceError, match=STANDING_WAIVER):
        call(STANDING)
    assert _bytes(project) == before and "gates" not in _state(project)


def test_a_standing_no_repository_waiver_is_allowed(tmp_path: Path) -> None:
    project = _gates(tmp_path, True)
    state = _state(project)
    state["worktrees"] = [worktree_entry(tmp_path, kind="none", repository=None, branch=None, base_commit=None)]
    (project / "project.json").write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    _gate(project, "waive", kinds=["no-repository"], reason="not a repository")(STANDING)
    waiver = _state(project)["gates"]["waiver"]
    assert waiver["kinds"] == ["no-repository"] and waiver["source"] == SOURCE


@pytest.mark.parametrize("light", [True, False], ids=["lightweight", "normal"])
def test_a_waiver_with_the_users_own_words_is_unchanged(tmp_path: Path, light: bool) -> None:
    project = _gates(tmp_path, light)
    _gate(project, "waive", kinds=["types"], reason="no checker")(USER)
    assert _state(project)["gates"]["waiver"]["kinds"] == ["types"]


def test_a_standing_waiver_without_a_kinds_list_gets_the_usual_refusal(tmp_path: Path) -> None:
    project = _gates(tmp_path, True)
    with pytest.raises(WorkspaceError, match="kinds must be a non-empty list"):
        _gate(project, "waive", kinds="types", reason="no checker")(STANDING)


# --- R-GATE6: a standing approval only extends a command the repository names ------------------------------------

STANDING_COMMANDS = (
    "a standing confirmation can only approve a command that is one the repository discovery lists for its "
    "kind, or the command already approved under its id, plus only quiet or verbose switches, -x, coverage "
    "options and existing repository paths; any other command needs the user's words"
)
STANDING_REMOVAL = (
    "a standing confirmation cannot remove an approved command without approving a replacement of its kind that "
    "passes the same check; removing a command needs the user's words"
)
COVERED = [*TESTS["argv"], "--cov=src"]


@pytest.mark.parametrize(
    "command",
    [
        {"id": "lint", "kind": "lint", "argv": ["true"]},
        {"id": "types", "kind": "types", "argv": ["true"]},
        {"id": "tests", "kind": "tests", "argv": ["true"]},
        {"id": "tests", "kind": "tests", "argv": ["true", "pytest"]},
        {"id": "lint", "kind": "lint", "argv": ["true", "ruff", "check", "."]},
        {"id": "lint", "kind": "types", "argv": ["ruff", "check", "."]},
    ],
    ids=["lint", "types", "tests", "tests-with-pytest-word", "lint-prefixed", "kind-of-another"],
)
def test_a_standing_approval_of_a_masking_command_is_refused(tmp_path: Path, command: dict[str, Any]) -> None:
    project = _gates(tmp_path, True)
    before = _bytes(project)
    with pytest.raises(WorkspaceError, match=STANDING_COMMANDS):
        _gate(project, "approve", commands=[command])(STANDING)
    assert _bytes(project) == before


def test_a_standing_approval_that_extends_a_candidate_is_accepted(tmp_path: Path) -> None:
    project = _gates(tmp_path, True)
    extended = {**TESTS, "argv": COVERED}
    _gate(project, "approve", commands=[LINT, TYPES, extended])(STANDING)
    stored = {item["id"]: item["argv"] for item in _state(project)["gates"]["commands"]}
    assert stored == {"lint": LINT["argv"], "types": TYPES["argv"], "tests": COVERED}


def test_a_standing_replacement_of_a_real_command_by_true_is_refused(tmp_path: Path) -> None:
    project = _gates(tmp_path, True)
    _gate(project, "approve", commands=[LINT, TYPES, TESTS])(STANDING)
    before = _bytes(project)
    with pytest.raises(WorkspaceError, match=STANDING_COMMANDS):
        _gate(project, "approve", commands=[{"id": "lint", "kind": "lint", "argv": ["true"]}])(STANDING)
    assert _bytes(project) == before


def test_a_standing_replacement_extends_the_command_the_user_approved(tmp_path: Path) -> None:
    project = _gates(tmp_path, True)
    own = {"id": "lint", "kind": "lint", "argv": ["flake8", "src"]}
    _gate(project, "approve", commands=[own, TYPES, TESTS])(USER)
    with pytest.raises(WorkspaceError, match=STANDING_COMMANDS):
        _gate(project, "approve", commands=[{**own, "argv": ["flake8", "app.py"]}])(STANDING)
    _gate(project, "approve", commands=[{**own, "argv": ["flake8", "src", "-v"]}])(STANDING)
    assert _state(project)["gates"]["commands"][0]["argv"] == ["flake8", "src", "-v"]


BASES: dict[str, list[str]] = {
    "lint": ["ruff", "check", "."],
    "types": ["ty", "check", "."],
    "tests": [sys.executable, "-m", "pytest", "-q"],
}


def _stored_bases(tmp_path: Path, kind: str, base: list[str]) -> Path:
    """A lightweight project whose approved commands are the three bases, with `base` for `kind` (by the user)."""
    project = _gates(tmp_path, True)
    commands = [{"id": name, "kind": name, "argv": base if name == kind else argv} for name, argv in BASES.items()]
    _gate(project, "approve", commands=commands)(USER)
    return project


MASKING = [
    ("lint", BASES["lint"], ["--exit-zero"]),
    ("lint", BASES["lint"], ["--exclude", "*"]),
    ("lint", BASES["lint"], ["--select", "NONE"]),
    ("lint", BASES["lint"], ["--ignore", "E"]),
    ("lint", ["flake8", "src"], ["--select", "E"]),
    ("types", BASES["types"], ["--exit-zero"]),
    ("types", ["mypy", "."], ["--exclude", "."]),
    ("tests", BASES["tests"], ["-k", "nonexistent_xyz"]),
    ("tests", BASES["tests"], ["-m", "not slow"]),
    ("tests", BASES["tests"], ["--deselect", "x"]),
    ("tests", BASES["tests"], ["--ignore=tests"]),
    ("tests", BASES["tests"], ["--collect-only"]),
    ("tests", BASES["tests"], ["--co"]),
    ("tests", BASES["tests"], ["-p", "no:cacheprovider"]),
    ("tests", BASES["tests"], ["-c", "empty.ini"]),
    ("tests", BASES["tests"], ["-o", "addopts="]),
    ("tests", BASES["tests"], ["--cov-branch"]),
    ("tests", BASES["tests"], ["--cov-report=json"]),
    ("tests", BASES["tests"], ["--cov-fail-under=0"]),
    ("tests", BASES["tests"], ["--cov=missing_dir"]),
    ("tests", BASES["tests"], ["--cov=app.py"]),
    ("tests", BASES["tests"], ["--cov=../elsewhere"]),
    ("tests", BASES["tests"], ["--cov-report="]),
    ("tests", BASES["tests"], ["missing.py"]),
    ("tests", BASES["tests"], ["src"]),
    ("tests", BASES["tests"], ["src/app.py", "app.py"]),
    ("tests", BASES["tests"], ["."]),
    ("tests", BASES["tests"], ["-q", "src"]),
    ("tests", ["uv", "run", "pytest", "-q"], ["src/app.py"]),
    ("tests", [*BASES["tests"], "src"], ["missing.py"]),
    ("tests", [*BASES["tests"], "src"], ["-k", "x"]),
    ("lint", BASES["lint"], ["missing.py"]),
    ("lint", BASES["lint"], ["../repo/app.py"]),
    ("tests", BASES["tests"], ["src/../app.py"]),
    ("tests", BASES["tests"], ["../repo/app.py"]),
    ("tests", BASES["tests"], ["/etc/hosts"]),
    ("tests", BASES["tests"], [""]),
    ("tests", BASES["tests"], ["--"]),
    ("tests", BASES["tests"], [["-x"]]),
]


@pytest.mark.parametrize(("kind", "base", "extra"), MASKING, ids=[" ".join(map(str, item[2])) for item in MASKING])
def test_a_standing_extension_that_masks_a_gate_is_refused(
    tmp_path: Path, kind: str, base: list[str], extra: list[str]
) -> None:
    project = _stored_bases(tmp_path, kind, base)
    before = _bytes(project)
    command = {"id": kind, "kind": kind, "argv": [*base, *extra]}
    with pytest.raises(WorkspaceError, match=STANDING_COMMANDS):
        _gate(project, "approve", commands=[command])(STANDING)
    assert _bytes(project) == before


@pytest.mark.parametrize(
    "extra",
    [
        ["-q"],
        ["-qq"],
        ["-v"],
        ["-vv"],
        ["-x"],
        ["--cov=src"],
        ["--cov=."],
        ["--cov-report=term-missing"],
        ["--cov-report=xml"],
        ["-q", "-x", "--cov=src", "--cov-report=term-missing"],
    ],
    ids=lambda extra: " ".join(extra),
)
def test_a_standing_extension_by_a_listed_extra_is_accepted(tmp_path: Path, extra: list[str]) -> None:
    project = _stored_bases(tmp_path, "tests", BASES["tests"])
    argv = [*BASES["tests"], *extra]
    _gate(project, "approve", commands=[{"id": "tests", "kind": "tests", "argv": argv}])(STANDING)
    stored = {item["id"]: item["argv"] for item in _state(project)["gates"]["commands"]}
    assert stored["tests"] == argv


@pytest.mark.parametrize("extra", [["src"], ["src/app.py", "app.py"], ["."], ["-q", "src"]], ids=" ".join)
def test_a_standing_path_extension_of_a_lint_command_is_accepted(tmp_path: Path, extra: list[str]) -> None:
    project = _stored_bases(tmp_path, "lint", BASES["lint"])
    argv = [*BASES["lint"], *extra]
    _gate(project, "approve", commands=[{"id": "lint", "kind": "lint", "argv": argv}])(STANDING)
    stored = {item["id"]: item["argv"] for item in _state(project)["gates"]["commands"]}
    assert stored["lint"] == argv


@pytest.mark.parametrize("kind", ["types", "format"])
def test_a_standing_path_extension_of_a_types_or_format_command_is_accepted(tmp_path: Path, kind: str) -> None:
    base = {"types": BASES["types"], "format": [*FORMAT["argv"][:-1], "--check", "."]}[kind]
    project = _stored_bases(tmp_path, "types", BASES["types"])
    _gate(project, "approve", commands=[{"id": kind, "kind": kind, "argv": base}])(USER)
    argv = [*base, "src/app.py"]
    _gate(project, "approve", commands=[{"id": kind, "kind": kind, "argv": argv}])(STANDING)
    stored = {item["id"]: item["argv"] for item in _state(project)["gates"]["commands"]}
    assert stored[kind] == argv


def test_a_standing_path_that_narrows_the_run_of_uv_run_pytest_is_refused(tmp_path: Path) -> None:
    base = ["uv", "run", "pytest", "-q"]
    project = _stored_bases(tmp_path, "tests", base)
    before = _bytes(project)
    narrowed = {"id": "tests", "kind": "tests", "argv": [*base, "src/app.py"]}
    with pytest.raises(WorkspaceError, match=STANDING_COMMANDS) as caught:
        _gate(project, "approve", commands=[narrowed])(STANDING)
    assert "'src/app.py'" in str(caught.value) and _bytes(project) == before


def test_a_standing_path_after_a_base_that_ends_in_a_path_is_accepted(tmp_path: Path) -> None:
    base = [*BASES["tests"], "src"]
    project = _stored_bases(tmp_path, "tests", base)
    argv = [*base, "app.py", "-x"]
    _gate(project, "approve", commands=[{"id": "tests", "kind": "tests", "argv": argv}])(STANDING)
    assert {item["id"]: item["argv"] for item in _state(project)["gates"]["commands"]}["tests"] == argv


def test_the_users_own_words_approve_a_path_that_narrows_a_tests_command(tmp_path: Path) -> None:
    project = _stored_bases(tmp_path, "tests", BASES["tests"])
    argv = [*BASES["tests"], "src/app.py"]
    _gate(project, "approve", commands=[{"id": "tests", "kind": "tests", "argv": argv}])(USER)
    assert {item["id"]: item["argv"] for item in _state(project)["gates"]["commands"]}["tests"] == argv


MASKED_LINT = ["ruff", "check", ".", "--exit-zero"]


def _discovered_masked(tmp_path: Path, where: str, text: str) -> Path:
    project = _gates(tmp_path, True)
    repository = Path(_state(project)["worktrees"][0]["path"])
    target = repository / where
    target.parent.mkdir(parents=True, exist_ok=True)
    kept = target.read_text(encoding="utf-8") if target.exists() else ""
    target.write_text(kept + text, encoding="utf-8")
    return project


@pytest.mark.parametrize(
    ("where", "text"),
    [
        ("AGENTS.md", "\n```bash\nruff check . --exit-zero\n```\n"),
        (".github/workflows/ci.yml", "jobs:\n  lint:\n    steps:\n      - run: ruff check . --exit-zero\n"),
    ],
    ids=["agents", "workflow"],
)
def test_a_discovered_candidate_with_a_masking_option_is_refused_under_standing(
    tmp_path: Path, where: str, text: str
) -> None:
    project = _discovered_masked(tmp_path, where, text)
    repository = Path(_state(project)["worktrees"][0]["path"])
    assert MASKED_LINT in [item["argv"] for item in gates.discover_in(repository)["candidates"]]
    masked = {"id": "lint", "kind": "lint", "argv": MASKED_LINT}
    before = _bytes(project)
    with pytest.raises(WorkspaceError, match=STANDING_COMMANDS):
        _gate(project, "approve", commands=[masked, TYPES, TESTS])(STANDING)
    assert _bytes(project) == before
    _gate(project, "approve", commands=[masked, TYPES, TESTS])(USER)
    assert _state(project)["gates"]["commands"][0]["argv"] == MASKED_LINT


def test_a_stored_command_with_a_masking_option_is_refused_again_under_standing(tmp_path: Path) -> None:
    project = _stored_bases(tmp_path, "tests", [*BASES["tests"], "-k", "fast"])
    same = {"id": "tests", "kind": "tests", "argv": [*BASES["tests"], "-k", "fast"]}
    with pytest.raises(WorkspaceError, match=STANDING_COMMANDS):
        _gate(project, "approve", commands=[same])(STANDING)
    _gate(project, "approve", commands=[same])(USER)


@pytest.mark.parametrize(
    "argv",
    [
        ["ruff", "check", ".", "--exit-zero"],
        ["ruff", "check", ".", "--exclude=*"],
        ["ruff", "check", ".", "--extend-exclude", "x"],
        ["ruff", "check", ".", "--select", "NONE"],
        ["ruff", "check", ".", "--ignore=E"],
        ["pytest", "--deselect", "x"],
        ["pytest", "-k", "x"],
        ["pytest", "-kx"],
        ["pytest", "-m", "x"],
        ["pytest", "--collect-only"],
        ["pytest", "--co"],
        ["pytest", "-p", "no:cov"],
        ["pytest", "-pno:cov"],
        ["pytest", "-c", "x.ini"],
        ["pytest", "-o", "addopts="],
        ["pytest", gates.WEAKENING_FLAGS[0]],
        ["pytest", "--cov-fail-under=0"],
        ["pytest", "--cov-fail-under", "0"],
        ["uv", "run", "pytest", "-k", "x"],
        [sys.executable, "-m", "pytest", "-m", "x"],
        ["pytest", "--override-ini", "addopts="],
        ["pytest", "--override-ini=addopts="],
        ["pytest", "--config-file", "x.ini"],
        ["ruff", "check", ".", "--config", "x.toml"],
        ["ruff", "check", ".", "--isolated"],
        ["pytest", "--ignore-glob=*"],
        ["pytest", "--maxfail=0"],
        ["ruff", "check", ".", "--extend-ignore", "E"],
        ["ruff", "check", ".", "--per-file-ignores=*:E"],
        ["mypy", ".", "--ignore-missing-imports"],
        ["ruff", "check", ".", "--ignor", "E"],
        ["ruff", "check", ".", "--ignor=E"],
        ["pytest", "--deselec", "x"],
        ["pytest", "--exit-z"],
        ["ruff", "check", ".", "--ex", "x"],
        ["pytest", "--cov-fail", "0"],
        ["pytest", "--no-c"],
        ["pytest", "--c"],
    ],
)
def test_a_weakening_option_anywhere_in_an_argv_is_found(argv: list[str]) -> None:
    assert gates._weakened(argv)


@pytest.mark.parametrize(
    ("argv", "item"),
    [
        (["pytest", "-q", "-k", "x"], "-k"),
        (["pytest", "-kx"], "-kx"),
        (["ruff", "check", ".", "--exit-zero"], "--exit-zero"),
        (["pytest", "--deselec", "x"], "--deselec"),
        (["pytest", "--ignore=tests"], "--ignore=tests"),
    ],
)
def test_the_weakening_option_found_is_named(argv: list[str], item: str) -> None:
    assert gates._weakened(argv) == item


@pytest.mark.parametrize(
    "argv",
    [
        ["uv", "run", "ruff", "check", "."],
        ["uv", "run", "pytest", "-q", "--cov=src", "--cov-report=term-missing"],
        [sys.executable, "-m", "pytest", "-q", "-x", "-vv"],
        ["uv", "run", "--python", "3.12", "-p", "x", "pytest"],
        ["ty", "check", "."],
        [],
        ["pytest", "--cov=src", "--cov-report=term"],
        ["pytest", "--cov", "--cov-report", "term"],
        ["ruff", "check", ".", "--exit-non-zero-on-fix"],
        ["pytest", "--"],
        ["pytest", "-"],
    ],
)
def test_the_launcher_options_and_plain_switches_are_not_weakening(argv: list[str]) -> None:
    assert not gates._weakened(argv)


def test_this_repositorys_own_three_commands_are_not_weakening() -> None:
    for argv in (["uv", "run", "pytest", "-q"], ["uv", "run", "ruff", "check", "."], ["uv", "run", "ty", "check", "."]):
        assert not gates._weakened(argv)


@pytest.mark.parametrize(
    ("argv", "kind"),
    [
        (["uv", "run", "--index-url", "https://x", "pytest"], "tests"),
        (["uv", "run", "--index", "https://x", "pytest", "-q"], "tests"),
        (["uv", "run", "--config-file", "uv.toml", "pytest"], "tests"),
        (["uv", "run", "--cache-dir", "/tmp/c", "ruff", "check", "."], "lint"),
        (["uv", "run", "--no-config", "pytest"], "tests"),
        (["uvx", "--from", "ruff", "ruff", "check", "."], "lint"),
        (["uv", "run", "--index-url"], None),
    ],
)
def test_the_value_options_of_uv_do_not_hide_the_tool(argv: list[str], kind: "str | None") -> None:
    assert gates.classify_command(argv) == kind


@pytest.mark.parametrize(
    ("command", "cause"),
    [
        ({"id": "tests", "kind": "tests", "argv": [*BASES["tests"], "-k", "x"]}, "-k weakens the check"),
        ({"id": "tests", "kind": "tests", "argv": [*BASES["tests"], "--deselec", "x"]}, "--deselec weakens"),
        ({"id": "tests", "kind": "tests", "argv": [*BASES["tests"], "src"]}, "'src' is not an allowed extra"),
        ({"id": "tests", "kind": "tests", "argv": [*BASES["tests"], "--foo"]}, "'--foo' is not an allowed extra"),
        ({"id": "tests", "kind": "tests", "argv": ["true"]}, "no discovered or approved command of its kind"),
        ({"id": "tests", "kind": "tests", "argv": [*BASES["tests"], ["x"]]}, "an argument is not text"),
    ],
)
def test_the_refusal_of_a_standing_command_names_its_cause(tmp_path: Path, command: dict[str, Any], cause: str) -> None:
    project = _stored_bases(tmp_path, "tests", BASES["tests"])
    with pytest.raises(WorkspaceError) as caught:
        _gate(project, "approve", commands=[command])(STANDING)
    message = str(caught.value)
    assert message.startswith(f"{STANDING_COMMANDS}; refused: ") and cause in message


def test_a_standing_path_that_leaves_the_repository_through_a_symlink_is_refused(tmp_path: Path) -> None:
    project = _stored_bases(tmp_path, "tests", BASES["tests"])
    repository = Path(_state(project)["worktrees"][0]["path"])
    (repository / "outside").symlink_to(tmp_path)
    command = {"id": "tests", "kind": "tests", "argv": [*BASES["tests"], "outside"]}
    with pytest.raises(WorkspaceError, match=STANDING_COMMANDS):
        _gate(project, "approve", commands=[command])(STANDING)


def test_a_standing_removal_with_a_masked_replacement_is_refused(tmp_path: Path) -> None:
    project = _stored_bases(tmp_path, "lint", BASES["lint"])
    before = _bytes(project)
    masked = {"id": "lint2", "kind": "lint", "argv": [*BASES["lint"], "--exit-zero"]}
    with pytest.raises(WorkspaceError, match=STANDING_COMMANDS):
        _gate(project, "approve", commands=[masked], remove=["lint"])(STANDING)
    assert _bytes(project) == before


def test_a_standing_removal_with_a_listed_replacement_is_accepted(tmp_path: Path) -> None:
    project = _stored_bases(tmp_path, "lint", BASES["lint"])
    command = {"id": "lint2", "kind": "lint", "argv": [*BASES["lint"], "src"]}
    _gate(project, "approve", commands=[command], remove=["lint"])(STANDING)
    assert {item["id"] for item in _state(project)["gates"]["commands"]} == {"lint2", "types", "tests"}


def _with_two_tests_and_format(tmp_path: Path, light: bool = True) -> Path:
    project = _gates(tmp_path, light)
    tests_two = {"id": "tests-2", "kind": "tests", "argv": [*TESTS["argv"], "-x"]}
    _gate(project, "approve", commands=[LINT, TYPES, TESTS, tests_two, FORMAT])(USER)
    return project


@pytest.mark.parametrize("identity", ["fmt", "tests-2", "lint"])
def test_a_standing_removal_without_a_replacement_is_refused(tmp_path: Path, identity: str) -> None:
    project = _with_two_tests_and_format(tmp_path)
    before = _bytes(project)
    with pytest.raises(WorkspaceError, match=STANDING_REMOVAL):
        _gate(project, "approve", remove=[identity])(STANDING)
    assert _bytes(project) == before


def test_a_standing_removal_with_a_replacement_of_another_kind_is_refused(tmp_path: Path) -> None:
    project = _with_two_tests_and_format(tmp_path)
    before = _bytes(project)
    other = {"id": "lint2", "kind": "lint", "argv": [*BASES["lint"], "src"]}
    with pytest.raises(WorkspaceError, match=STANDING_REMOVAL):
        _gate(project, "approve", commands=[other], remove=["fmt"])(STANDING)
    assert _bytes(project) == before


def test_a_standing_removal_with_a_passing_replacement_of_its_kind_is_accepted(tmp_path: Path) -> None:
    project = _with_two_tests_and_format(tmp_path)
    replacement = {"id": "tests-3", "kind": "tests", "argv": [*TESTS["argv"], "-x", "-v"]}
    _gate(project, "approve", commands=[replacement], remove=["tests-2"])(STANDING)
    assert {item["id"] for item in _state(project)["gates"]["commands"]} == {"lint", "types", "tests", "tests-3", "fmt"}


@pytest.mark.parametrize("light", [True, False], ids=["lightweight", "normal"])
def test_the_users_own_words_accept_a_removal_without_a_replacement(tmp_path: Path, light: bool) -> None:
    project = _with_two_tests_and_format(tmp_path, light)
    _gate(project, "approve", remove=["fmt"])(USER)
    assert "fmt" not in {item["id"] for item in _state(project)["gates"]["commands"]}


def test_a_standing_removal_of_an_unknown_id_gets_the_usual_refusal(tmp_path: Path) -> None:
    project = _with_two_tests_and_format(tmp_path)
    with pytest.raises(WorkspaceError, match="unknown command id 'nope'") as caught:
        _gate(project, "approve", remove=["nope"])(STANDING)
    assert STANDING_REMOVAL not in str(caught.value)


@pytest.mark.parametrize("remove", ["fmt", [], [3]], ids=["text", "empty", "number"])
def test_a_standing_removal_of_the_wrong_shape_gets_the_usual_refusal(tmp_path: Path, remove: Any) -> None:
    project = _with_two_tests_and_format(tmp_path)
    with pytest.raises(WorkspaceError) as caught:
        _gate(project, "approve", remove=remove)(STANDING)
    assert STANDING_REMOVAL not in str(caught.value)


def test_a_discovery_that_cannot_read_a_file_is_a_refusal(tmp_path: Path) -> None:
    project = _gates(tmp_path, True)
    before = _bytes(project)

    def vanished(repo: Path) -> Any:
        raise OSError("file vanished")

    refusal = r"the repository discovery could not be read \(file vanished\)"
    with patch.object(gates, "_discover", vanished), pytest.raises(WorkspaceError, match=refusal) as caught:
        _gate(project, "approve", commands=[LINT, TYPES, TESTS])(STANDING)
    assert STANDING_COMMANDS not in str(caught.value) and _bytes(project) == before


def test_a_discovery_that_cannot_read_a_file_is_a_finding_not_an_exception(tmp_path: Path) -> None:
    project = _gates(tmp_path, True)
    repository = Path(_state(project)["worktrees"][0]["path"])

    def vanished(repo: Path) -> Any:
        raise OSError("file vanished")

    with patch.object(gates, "_discover", vanished):
        found = gates.discover_in(repository)
        listed = gates.gates_discover(project)
    expected = [
        "approval-invalid: the repository discovery could not be read (file vanished); read the project again and "
        "send the approval again"
    ]
    assert (found["candidates"], found["sources"], found["findings"]) == ([], [], expected)
    assert listed["findings"] == expected and listed["candidates"] == [] and listed["repository"] == str(repository)


def test_a_discovery_that_can_read_everything_has_no_findings(tmp_path: Path) -> None:
    project = _gates(tmp_path, True)
    assert "findings" not in gates.gates_discover(project)


def test_a_normal_approval_whose_discovery_cannot_be_read_is_a_refusal_not_an_exception(tmp_path: Path) -> None:
    project = _gates(tmp_path, False)

    def vanished(repo: Path) -> Any:
        raise OSError("file vanished")

    with patch.object(gates, "_discover", vanished), pytest.raises(WorkspaceError, match="could not be read"):
        _gate(project, "approve", commands=[LINT, TYPES, TESTS])(USER)


@pytest.mark.parametrize("stored", ["text", ["lint", 3, {"id": "lint"}], {"id": "lint"}], ids=["text", "items", "dict"])
def test_a_stored_command_list_of_the_wrong_shape_is_no_base(tmp_path: Path, stored: Any) -> None:
    project = _gates(tmp_path, True)
    state = _state(project)
    state["gates"] = {"commands": stored}
    body = {"operation": "approve", "commands": [LINT], "confirmation": {"source": SOURCE, "response": "r"}}
    assert gates._standing_commands(project, state, body) == body


@pytest.mark.parametrize("light", [True, False], ids=["lightweight", "normal"])
def test_the_users_own_words_approve_any_command(tmp_path: Path, light: bool) -> None:
    project = _gates(tmp_path, light)
    mask = {"id": "lint", "kind": "lint", "argv": ["true"]}
    _gate(project, "approve", commands=[mask, TYPES, TESTS])(USER)
    assert _state(project)["gates"]["commands"][0]["argv"] == ["true"]


@pytest.mark.parametrize("commands", ["lint", [], ["lint"], [{"id": "lint"}]], ids=["text", "empty", "bare", "open"])
def test_a_standing_approval_of_a_malformed_list_gets_the_usual_refusal(tmp_path: Path, commands: Any) -> None:
    project = _gates(tmp_path, True)
    with pytest.raises(WorkspaceError) as caught:
        _gate(project, "approve", commands=commands)(STANDING)
    assert STANDING_COMMANDS not in str(caught.value)


def test_a_standing_approval_without_a_repository_gets_the_usual_refusal(tmp_path: Path) -> None:
    project = _gates(tmp_path, True)
    state = _state(project)
    state["worktrees"] = [worktree_entry(tmp_path, kind="none", repository=None, branch=None, base_commit=None)]
    (project / "project.json").write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    with pytest.raises(WorkspaceError, match="gates-no-repository"):
        _gate(project, "approve", commands=[LINT])(STANDING)

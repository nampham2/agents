"""Standing consent at the delivery and gates input sites (T05, design 4.1 sites 12-16 and 21-23, 4.4).

In a lightweight project each site takes `confirmation: {"standing": "<opt-in id>"}` where the user's words would go,
and stores an ordinary record whose source is `standing:<id>`. In a normal-mode project the form is refused (R-STD1),
mixing it with `source` or `response` is refused (R-STD5), and a hand-typed `standing:` source is refused (R-STD4),
at every site and without writing anything.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import workspace_lib as lib
from workspace_lib import DeliveryRules, WorkspaceError
from workspace_workflows import workflow

from tests.plugins.research.project.test_delivery import FILES, URL, entry_of, fetched, op, write_versions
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
    return Env(
        project,
        _send(project, linked, "release", version="0.24.0", files=FILES, replaces_exemption=True),
        lambda: {"source": entry_of(project)["version_exemption_replaced"]["replaced_source"]},
    )


def site_16_merge(tmp_path: Path, light: bool) -> Env:
    project, linked = _delivery(tmp_path, light)
    op(project, linked, "pull_request", host="github", url=URL, number=7, confirmation=USER)
    return Env(
        project,
        _send(project, linked, "merge", merge_state="merged", method="squash", evidence="abc123"),
        lambda: entry_of(project)["merge"],
    )


# --- gates sites --------------------------------------------------------------------------------------------


def _gates(tmp_path: Path, light: bool) -> Path:
    with patch.object(lib, "NEW_PROJECT_POLICY", None):  # a PLANNING project, moved to policy 7 below
        project = make_project(tmp_path, make_repo(tmp_path))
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
    _gate(project, "approve", commands=[LINT, TYPES, TESTS, FORMAT])(USER)
    return Env(project, _gate(project, "approve", remove=["fmt"]), lambda: _state(project)["gates"]["approval"])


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

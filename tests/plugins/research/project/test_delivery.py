"""Delivery records of a worktree: the MR, the alpha line, the release, the merge, and their gates."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, ClassVar
from unittest.mock import patch

import pytest
import workspace_lib
from workspace_delivery import closure_findings, delivery_errors, spelling, start_findings
from workspace_lib import WorkspaceError, delivery_rules, is_delivery_gated
from workspace_operations import task_operation
from workspace_session import update_project_data
from workspace_workflows import workflow

from tests.conftest import REPO_ROOT
from tests.plugins.research.project.test_lifecycle_commands import done, planned
from tests.plugins.research.project.test_workflow_automation import task
from tests.plugins.research.project.test_worktrees import (
    REFLECTION,
    add_worktree,
    close,
    entry,
    errors_for,
    git,
    load_state,
    make_project,
    make_repository,
    record,
    run,
)

URL = "https://github.com/o/r/pull/7"
POLICY_ZERO = delivery_rules({"policy_version": 0})
POLICY_ONE = delivery_rules({"policy_version": 1})
FILES = [{"path": "pyproject.toml", "style": "pep440"}, {"path": "plugin.json", "style": "semver"}]


def write_versions(root: Path, base: str, alpha: int | None) -> None:
    """Write the two version files; `alpha` None writes the plain release version."""
    python = base if alpha is None else spelling(base, alpha, "pep440")
    manifest = base if alpha is None else spelling(base, alpha, "semver")
    (root / "pyproject.toml").write_text(f'[project]\nversion = "{python}"\n', encoding="utf-8")
    (root / "plugin.json").write_text(json.dumps({"version": manifest}), encoding="utf-8")


def op(project: Path, linked: Path, operation: str, **fields: Any) -> dict[str, Any]:
    request = {
        "operation": operation,
        "path": str(linked),
        "confirmation": {"source": "user reply", "response": "approve"},
        **fields,
    }
    return run(project, request)


def refuse(project: Path, linked: Path, fragment: str, operation: str, **fields: Any) -> None:
    before = load_state(project)
    with pytest.raises(WorkspaceError, match=fragment):
        op(project, linked, operation, **fields)
    assert load_state(project) == before


def fetched(repository: Path) -> None:
    """Give `origin` what a fetched clone has: remote-tracking refs for the default branch. No network."""
    git(repository, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(repository, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")


def exempt(project: Path, linked: Path) -> dict[str, Any]:
    """The user's exemption from a version record, with the reason the tool now requires."""
    return op(project, linked, "alpha", exempt=True, reason="docs-only project; no version change")


def entry_of(project: Path) -> dict[str, Any]:
    return load_state(project)["worktrees"][0]


@pytest.fixture
def repository(tmp_path: Path) -> Path:
    return make_repository(tmp_path)


@pytest.fixture
def linked(repository: Path) -> Path:
    return add_worktree(repository)


@pytest.fixture
def recorded(tmp_path: Path, repository: Path, linked: Path) -> Path:
    git(repository, "remote", "add", "origin", "https://github.com/o/r.git")
    fetched(repository)
    project = make_project(tmp_path, repository)
    record(project, linked)
    return project


@pytest.fixture
def gated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(workspace_lib, "DELIVERY_GATES_FROM", "2000-01-01T00:00:00+00:00")


def alpha(project: Path, linked: Path, number: int, **fields: Any) -> dict[str, Any]:
    write_versions(linked, "0.24.0", number)
    request: dict[str, Any] = {"base": "0.24.0", "alpha": number, "reason": f"alpha {number}"}
    if number == 1:
        request["files"] = FILES
    return op(project, linked, "alpha", **{**request, **fields})


class TestSpelling:
    def test_both_spellings_and_the_boundary(self) -> None:
        assert spelling("0.24.0", 3, "pep440") == "0.24.0a3"
        assert spelling("0.24.0", 3, "semver") == "0.24.0-alpha.3"


class TestPullRequest:
    def test_a_github_pull_request_is_recorded(self, recorded: Path, linked: Path) -> None:
        op(recorded, linked, "pull_request", host="github", url=URL, number=7)
        item = entry_of(recorded)["pull_request"]
        assert (item["host"], item["url"], item["number"]) == ("github", URL, 7)

    def test_a_gitlab_merge_request_on_an_ssh_remote(self, tmp_path: Path, repository: Path, linked: Path) -> None:
        git(repository, "remote", "add", "origin", "git@gitlab.example.com:group/repo.git")
        project = make_project(tmp_path, repository)
        record(project, linked)
        url = "https://gitlab.example.com/group/repo/-/merge_requests/12"
        op(project, linked, "pull_request", host="gitlab", url=url, number=12)
        assert entry_of(project)["pull_request"]["host"] == "gitlab"

    def test_a_remote_with_a_scheme_is_read(self, tmp_path: Path, repository: Path, linked: Path) -> None:
        git(repository, "remote", "add", "origin", "ssh://git@github.com/o/r.git")
        project = make_project(tmp_path, repository)
        record(project, linked)
        op(project, linked, "pull_request", host="github", url=URL, number=7)

    @pytest.mark.parametrize(
        ("fields", "fragment"),
        [
            ({"host": "bitbucket", "url": URL, "number": 7}, "host must be github or gitlab"),
            ({"host": "github", "url": "https://github.com/o/r/pull/8", "number": 7}, "must end with /pull/7"),
            ({"host": "github", "url": "https://gitlab.com/o/r/pull/7", "number": 7}, "host of the origin remote"),
            ({"host": "github", "url": "http://github.com/o/r/pull/7", "number": 7}, "https URL"),
            ({"host": "github", "url": URL, "number": 0}, "number must be a whole number"),
            ({"host": "github", "url": URL, "number": True}, "number must be a whole number"),
            ({"host": "gitlab", "url": URL, "number": 7}, "must end with /-/merge_requests/7"),
            ({"exempt": "other"}, "exempt must be no_remote"),
            ({"exempt": "no_remote"}, "has a remote"),
        ],
    )
    def test_refusals(self, recorded: Path, linked: Path, fields: dict[str, Any], fragment: str) -> None:
        refuse(recorded, linked, fragment, "pull_request", **fields)

    def test_no_origin_remote(self, tmp_path: Path, repository: Path, linked: Path) -> None:
        project = make_project(tmp_path, repository)
        record(project, linked)
        refuse(project, linked, "no `origin` remote", "pull_request", host="github", url=URL, number=7)

    def test_an_unreadable_remote_host(self, tmp_path: Path, repository: Path, linked: Path) -> None:
        git(repository, "remote", "add", "origin", "file:///srv/repo.git")
        project = make_project(tmp_path, repository)
        record(project, linked)
        refuse(project, linked, "cannot read a host", "pull_request", host="github", url=URL, number=7)

    def test_a_second_record_is_refused(self, recorded: Path, linked: Path) -> None:
        op(recorded, linked, "pull_request", host="github", url=URL, number=7)
        refuse(recorded, linked, "already has", "pull_request", host="github", url=URL, number=7)

    def test_an_exemption_needs_a_repository_with_no_remote(
        self, tmp_path: Path, repository: Path, linked: Path
    ) -> None:
        project = make_project(tmp_path, repository)
        record(project, linked)
        op(project, linked, "pull_request", exempt="no_remote")
        assert entry_of(project)["pr_exemption"]["reason"] == "no_remote"
        assert entry_of(project)["pr_exemption"]["response"] == "approve"

    def test_git_unavailable_for_the_exemption(self, recorded: Path, linked: Path, monkeypatch: Any) -> None:
        import workspace_delivery

        monkeypatch.setattr(workspace_delivery, "_git", lambda *args: None)
        refuse(recorded, linked, "Git could not be consulted", "pull_request", exempt="no_remote")

    def test_the_operation_needs_an_active_repository_worktree(self, recorded: Path, tmp_path: Path) -> None:
        refuse(recorded, tmp_path / "nowhere", "no active repository worktree", "pull_request", exempt="no_remote")


class TestAlphaLine:
    def test_the_first_alpha_and_a_bump(self, recorded: Path, linked: Path) -> None:
        alpha(recorded, linked, 1)
        alpha(recorded, linked, 2, reason="before the plugin refresh")
        line = entry_of(recorded)["version_line"]
        assert (line["base"], line["alpha"], line["release"]) == ("0.24.0", 2, None)
        assert [item["alpha"] for item in line["history"]] == [1, 2]
        assert line["files"] == FILES

    def test_the_number_may_skip_but_never_fall_or_repeat(self, recorded: Path, linked: Path) -> None:
        alpha(recorded, linked, 1)
        alpha(recorded, linked, 5)
        write_versions(linked, "0.24.0", 4)
        refuse(recorded, linked, "only goes up", "alpha", base="0.24.0", alpha=4, reason="lower")
        write_versions(linked, "0.24.0", 5)
        refuse(recorded, linked, "only goes up", "alpha", base="0.24.0", alpha=5, reason="again")

    def test_the_base_is_fixed(self, recorded: Path, linked: Path) -> None:
        alpha(recorded, linked, 1)
        write_versions(linked, "0.25.0", 2)
        refuse(recorded, linked, "base stays 0.24.0", "alpha", base="0.25.0", alpha=2, reason="new base")

    def test_the_base_moves_only_when_said_so_and_only_up(self, recorded: Path, linked: Path) -> None:
        alpha(recorded, linked, 1)
        write_versions(linked, "0.24.0", 2)
        refuse(recorded, linked, "must be true or false", "alpha", base="0.24.0", alpha=2, reason="r", base_moved="yes")
        refuse(recorded, linked, "needs a base different", "alpha", base="0.24.0", alpha=2, reason="r", base_moved=True)
        write_versions(linked, "0.23.9", 2)
        refuse(recorded, linked, "greater than 0.24.0", "alpha", base="0.23.9", alpha=2, reason="r", base_moved=True)
        # A moved base restarts the alpha number at 1: any other number is refused.
        write_versions(linked, "0.25.0", 2)
        refuse(recorded, linked, "restarts the alpha number at 1", "alpha", base="0.25.0", alpha=2, reason="r",
               base_moved=True)
        write_versions(linked, "0.25.0", 1)
        op(recorded, linked, "alpha", base="0.25.0", alpha=1, reason="main released 0.24.0", base_moved=True)
        line = entry_of(recorded)["version_line"]
        assert (line["base"], line["alpha"]) == ("0.25.0", 1)
        assert [(item["base"], item["alpha"]) for item in line["history"]] == [("0.24.0", 1), ("0.25.0", 1)]
        assert [(m["from"], m["to"], m["reason"]) for m in line["base_moves"]] == [
            ("0.24.0", "0.25.0", "main released 0.24.0")
        ]
        assert delivery_errors(entry_of(recorded), "worktree #1") == []
        # While the base stays, the number goes up and a repeat is refused.
        refuse(recorded, linked, "only goes up while the base stays", "alpha", base="0.25.0", alpha=1, reason="r")
        write_versions(linked, "0.25.0", 2)
        op(recorded, linked, "alpha", base="0.25.0", alpha=2, reason="alpha 2")
        assert len(entry_of(recorded)["version_line"]["base_moves"]) == 1
        assert delivery_errors(entry_of(recorded), "worktree #1") == []

    def test_the_files_are_fixed_and_a_repeat_may_omit_them(self, recorded: Path, linked: Path) -> None:
        alpha(recorded, linked, 1)
        write_versions(linked, "0.24.0", 2)
        refuse(
            recorded,
            linked,
            "cannot change",
            "alpha",
            base="0.24.0",
            alpha=2,
            reason="r",
            files=[{"path": "pyproject.toml", "style": "pep440"}],
        )
        alpha(recorded, linked, 2, files=FILES)

    @pytest.mark.parametrize(
        ("fields", "fragment"),
        [
            ({"base": "0.24", "alpha": 1, "reason": "r", "files": FILES}, "plain X.Y.Z"),
            ({"base": "0.24.0", "alpha": 0, "reason": "r", "files": FILES}, "alpha must be a whole number"),
            ({"base": "0.24.0", "alpha": 1, "reason": "r"}, "files are required"),
            ({"base": "0.24.0", "alpha": 1, "reason": "r", "files": []}, "at least one version file"),
            ({"base": "0.24.0", "alpha": 1, "reason": "r", "files": [{"path": "a", "style": "x"}]}, "pep440 or semver"),
            (
                {"base": "0.24.0", "alpha": 1, "reason": "r", "files": [{"path": "/etc/hosts", "style": "pep440"}]},
                "relative to the worktree",
            ),
            ({"base": "0.24.0", "alpha": 1, "reason": "r", "files": [{"path": "../x", "style": "pep440"}]}, "no '..'"),
            (
                {"base": "0.24.0", "alpha": 1, "reason": "r", "files": [{"path": "absent.toml", "style": "pep440"}]},
                "missing in the worktree",
            ),
            ({"base": "0.24.0", "alpha": 2, "reason": "r", "files": FILES}, "does not contain 0.24.0a2"),
        ],
    )
    def test_first_alpha_refusals(self, recorded: Path, linked: Path, fields: dict[str, Any], fragment: str) -> None:
        write_versions(linked, "0.24.0", 1)
        refuse(recorded, linked, fragment, "alpha", **fields)

    def test_a_longer_number_does_not_satisfy_a_shorter_one(self, recorded: Path, linked: Path) -> None:
        write_versions(linked, "0.24.0", 10)
        refuse(recorded, linked, "does not contain 0.24.0a1", "alpha", base="0.24.0", alpha=1, reason="r", files=FILES)

    def test_an_exemption_excludes_the_line(self, recorded: Path, linked: Path) -> None:
        exempt(recorded, linked)
        assert entry_of(recorded)["version_exemption"]["response"] == "approve"
        assert entry_of(recorded)["version_exemption"]["reason"] == "docs-only project; no version change"
        refuse(recorded, linked, "no alpha line applies", "alpha", base="0.24.0", alpha=1, reason="r", files=FILES)
        refuse(recorded, linked, "already has", "alpha", exempt=True, reason="again")

    def test_an_exemption_needs_a_reason(self, recorded: Path, linked: Path) -> None:
        refuse(recorded, linked, "reason must be non-empty text", "alpha", exempt=True)
        assert "version_exemption" not in entry_of(recorded)

    def test_an_exemption_after_a_line_is_refused(self, recorded: Path, linked: Path) -> None:
        alpha(recorded, linked, 1)
        refuse(recorded, linked, "already has", "alpha", exempt=True, reason="r")

    def test_a_bump_after_the_release_clears_it_and_keeps_the_history(self, recorded: Path, linked: Path) -> None:
        alpha(recorded, linked, 1)
        write_versions(linked, "0.24.0", None)
        op(recorded, linked, "release", version="0.24.0")
        assert entry_of(recorded)["version_line"]["release"]["version"] == "0.24.0"
        alpha(recorded, linked, 2, reason="fix after review")
        line = entry_of(recorded)["version_line"]
        assert line["release"] is None and [item["alpha"] for item in line["history"]] == [1, 2]

    def test_no_bump_after_the_merge(self, recorded: Path, linked: Path) -> None:
        merged(recorded, linked)
        write_versions(linked, "0.24.0", 9)
        refuse(recorded, linked, "line is closed", "alpha", base="0.24.0", alpha=9, reason="r")


def merged(project: Path, linked: Path) -> None:
    op(project, linked, "pull_request", host="github", url=URL, number=7)
    alpha(project, linked, 1)
    write_versions(linked, "0.24.0", None)
    op(project, linked, "release", version="0.24.0")
    op(project, linked, "merge", merge_state="merged", method="squash", evidence="commit abc123")


class TestRelease:
    def test_a_plain_release_is_recorded(self, recorded: Path, linked: Path) -> None:
        alpha(recorded, linked, 1)
        write_versions(linked, "0.24.0", None)
        op(recorded, linked, "release", version="0.24.0")
        assert entry_of(recorded)["version_line"]["release"]["version"] == "0.24.0"

    def test_a_release_may_move_the_base_when_said_so(self, recorded: Path, linked: Path) -> None:
        alpha(recorded, linked, 1)
        write_versions(linked, "0.25.1", None)
        refuse(recorded, linked, "must equal the base 0.24.0", "release", version="0.25.1")
        refuse(recorded, linked, "reason", "release", version="0.25.1", base_moved=True)
        op(recorded, linked, "release", version="0.25.1", base_moved=True, reason="main released 0.25.0")
        line = entry_of(recorded)["version_line"]
        assert (line["base"], line["release"]["version"], line["alpha"]) == ("0.25.1", "0.25.1", 1)
        assert [(m["from"], m["to"]) for m in line["base_moves"]] == [("0.24.0", "0.25.1")]
        assert delivery_errors(entry_of(recorded), "worktree #1") == []
        # The release moved the base, so the next alpha on it restarts at 1 as well.
        write_versions(linked, "0.25.1", 2)
        refuse(recorded, linked, "restarts the alpha number at 1", "alpha", base="0.25.1", alpha=2, reason="alpha 2")
        write_versions(linked, "0.25.1", 1)
        op(recorded, linked, "alpha", base="0.25.1", alpha=1, reason="alpha 1 on the new base")
        line = entry_of(recorded)["version_line"]
        assert line["release"] is None and len(line["base_moves"]) == 1
        assert delivery_errors(entry_of(recorded), "worktree #1") == []

    def test_refusals(self, recorded: Path, linked: Path) -> None:
        refuse(recorded, linked, "files are required for the first alpha or release", "release", version="0.24.0")
        alpha(recorded, linked, 1)
        refuse(recorded, linked, "must equal the base", "release", version="0.24.1")
        refuse(recorded, linked, "plain X.Y.Z", "release", version="0.24.0a1")
        refuse(recorded, linked, "still carries an alpha", "release", version="0.24.0")
        (linked / "pyproject.toml").write_text('version = "0.23.9"\n', encoding="utf-8")
        (linked / "plugin.json").write_text('{"version": "0.24.0"}', encoding="utf-8")
        refuse(recorded, linked, "pyproject.toml does not contain 0.24.0", "release", version="0.24.0")


class TestMerge:
    def test_merged_and_declined(self, recorded: Path, linked: Path) -> None:
        merged(recorded, linked)
        item = entry_of(recorded)["merge"]
        assert (item["state"], item["method"], item["evidence"]) == ("merged", "squash", "commit abc123")
        refuse(recorded, linked, "final", "merge", merge_state="declined")

    def test_declined_then_merged(self, recorded: Path, linked: Path) -> None:
        op(recorded, linked, "pull_request", host="github", url=URL, number=7)
        op(recorded, linked, "merge", merge_state="declined")
        assert entry_of(recorded)["merge"] == {
            **entry_of(recorded)["merge"],
            "state": "declined",
            "method": None,
            "evidence": None,
        }
        exempt(recorded, linked)
        op(recorded, linked, "merge", merge_state="merged", method="rebase", evidence="https://github.com/o/r/pull/7")
        assert entry_of(recorded)["merge"]["method"] == "rebase"

    @pytest.mark.parametrize(
        ("fields", "fragment"),
        [
            ({"merge_state": "later"}, "merged or declined"),
            ({"merge_state": "merged", "evidence": "x"}, "method squash, merge or rebase"),
            ({"merge_state": "merged", "method": "squash"}, "evidence must be non-empty"),
        ],
    )
    def test_refusals(self, recorded: Path, linked: Path, fields: dict[str, Any], fragment: str) -> None:
        op(recorded, linked, "pull_request", host="github", url=URL, number=7)
        refuse(recorded, linked, fragment, "merge", **fields)

    def test_a_merge_needs_a_pull_request(self, recorded: Path, linked: Path) -> None:
        refuse(recorded, linked, "no pull_request", "merge", merge_state="declined")

    def test_squash_merge_records_branch_head_and_squash_commit(self, recorded: Path, linked: Path) -> None:
        op(recorded, linked, "pull_request", host="github", url=URL, number=7)
        branch_head, squash_commit = "a" * 40, "b" * 40
        op(
            recorded, linked, "merge", merge_state="merged", method="squash", evidence=squash_commit,
            merged_head=branch_head, merged_commit=squash_commit,
        )
        merge = entry_of(recorded)["merge"]
        assert (merge["merged_head"], merge["merged_commit"]) == (branch_head, squash_commit)

    def test_a_merge_needs_the_release_when_a_line_exists(self, recorded: Path, linked: Path) -> None:
        op(recorded, linked, "pull_request", host="github", url=URL, number=7)
        alpha(recorded, linked, 1)
        refuse(
            recorded,
            linked,
            "release version before the merge",
            "merge",
            merge_state="merged",
            method="merge",
            evidence="x",
        )


class TestRemovalFollowsTheMerge:
    def test_remove_is_refused_until_the_merge_is_recorded(
        self, recorded: Path, repository: Path, linked: Path
    ) -> None:
        op(recorded, linked, "pull_request", host="github", url=URL, number=7)
        git(repository, "worktree", "remove", str(linked))
        before = load_state(recorded)
        with pytest.raises(WorkspaceError, match="not merged"):
            close(recorded, linked, "remove")
        assert load_state(recorded) == before

    def test_remove_follows_a_recorded_merge(self, recorded: Path, repository: Path, linked: Path) -> None:
        merged(recorded, linked)
        git(repository, "worktree", "remove", "--force", str(linked))
        close(recorded, linked, "remove")
        assert entry_of(recorded)["status"] == "removed"

    def test_a_declined_merge_cannot_be_removed_but_can_be_kept(self, recorded: Path, linked: Path) -> None:
        op(recorded, linked, "pull_request", host="github", url=URL, number=7)
        op(recorded, linked, "merge", merge_state="declined")
        with pytest.raises(WorkspaceError, match="not merged"):
            close(recorded, linked, "remove")
        close(recorded, linked, "keep")
        assert entry_of(recorded)["status"] == "kept"


class TestRemovalNamesEveryMissingRecord:
    """c5: removal is last, and the refusal names the release or merge that is still missing."""

    def test_a_gated_removal_refuses_until_each_record_exists(
        self, tmp_path: Path, repository: Path, linked: Path, gated: None
    ) -> None:
        git(repository, "remote", "add", "origin", "https://github.com/o/r.git")
        fetched(repository)
        project = make_project(tmp_path, repository)
        record(project, linked)
        with pytest.raises(WorkspaceError, match="no merge request"):
            close(project, linked, "remove")
        op(project, linked, "pull_request", host="github", url=URL, number=7)
        with pytest.raises(WorkspaceError, match="no release record"):
            close(project, linked, "remove")
        alpha(project, linked, 1)
        write_versions(linked, "0.24.0", None)
        op(project, linked, "release", version="0.24.0")
        with pytest.raises(WorkspaceError, match="not merged"):
            close(project, linked, "remove")
        op(project, linked, "merge", merge_state="merged", method="squash", evidence="abc")
        git(repository, "worktree", "remove", "--force", str(linked))
        close(project, linked, "remove")
        assert entry_of(project)["status"] == "removed"

    def test_exemptions_satisfy_their_half_of_the_guard(
        self, tmp_path: Path, repository: Path, linked: Path, gated: None
    ) -> None:
        project = make_project(tmp_path, repository)
        record(project, linked)
        op(project, linked, "pull_request", exempt="no_remote")
        exempt(project, linked)
        git(repository, "worktree", "remove", "--force", str(linked))
        close(project, linked, "remove")
        assert entry_of(project)["status"] == "removed"

    def test_the_reference_states_the_order(self) -> None:
        for name in ("worktrees.md", "pull-requests.md"):
            text = " ".join(
                (REPO_ROOT / "plugins/research/skills/project/references" / name)
                .read_text(encoding="utf-8")
                .split()
            )
            assert "release, merge on the host, record the merge" in text
            assert "close/remove" in text


LINE = {
    "files": FILES,
    "base": "0.24.0",
    "alpha": 2,
    "release": None,
    "history": [
        {"alpha": 1, "recorded_at": "2026-01-01T10:00:00+00:00", "reason": "first"},
        {"alpha": 2, "recorded_at": "2026-01-01T11:00:00+00:00", "reason": "second"},
    ],
}
MOVE = {"from": "0.23.0", "to": "0.24.0", "reason": "main released 0.23.0", "recorded_at": "2026-01-01T10:30:00+00:00"}
PR = {"host": "github", "url": URL, "number": 7, "recorded_at": "2026-01-01T10:00:00+00:00"}
MERGE = {
    "state": "merged",
    "method": "squash",
    "evidence": "abc",
    "source": "user",
    "response": "merge",
    "recorded_at": "2026-01-02T10:00:00+00:00",
}


def item(alpha: int, base: str | None = None, at: str = "10:00") -> dict[str, Any]:
    record: dict[str, Any] = {"alpha": alpha, "recorded_at": f"2026-01-01T{at}:00+00:00", "reason": f"alpha {alpha}"}
    if base is not None:
        record["base"] = base
    return record


def move(source: str, target: str) -> dict[str, str]:
    return {"from": source, "to": target, "reason": "moved", "recorded_at": "2026-01-01T10:30:00+00:00"}


class TestHistoryRules:
    """The history of an alpha line: rising inside one base, restarting at 1 where the base moves."""

    def errors(self, line: dict[str, Any]) -> list[str]:
        return delivery_errors({**entry(), "version_line": {**LINE, **line}}, "worktree #1")

    def test_a_history_with_a_base_reset_is_valid(self) -> None:
        history = [item(1, "0.24.0", "10:00"), item(2, "0.24.0", "11:00"), item(1, "0.25.0", "12:00")]
        line = {"base": "0.25.0", "alpha": 1, "history": history, "base_moves": [move("0.24.0", "0.25.0")]}
        assert self.errors(line) == []

    def test_a_legacy_history_that_carried_its_number_across_a_move_still_validates(self) -> None:
        # Recorded before items carried a base: alpha 8 after a move, as project 2026-10-19-002 did.
        history = [item(1, at="10:00"), item(5, at="11:00"), item(8, at="12:00")]
        line = {"base": "0.25.0", "alpha": 8, "history": history, "base_moves": [move("0.24.0", "0.25.0")]}
        assert self.errors(line) == []

    def test_a_legacy_history_must_still_rise(self) -> None:
        line = {"alpha": 1, "history": [item(2, at="10:00"), item(1, at="11:00")]}
        assert any("must increase while the base stays" in problem for problem in self.errors(line))

    def test_a_legacy_line_may_continue_on_the_same_base_or_restart_on_a_moved_one(self) -> None:
        history = [item(1, at="10:00"), item(2, at="11:00"), item(3, "0.24.0", "12:00")]
        assert self.errors({"alpha": 3, "history": history}) == []
        history = [item(1, at="10:00"), item(2, at="11:00"), item(1, "0.25.0", "12:00")]
        line = {"base": "0.25.0", "alpha": 1, "history": history, "base_moves": [move("0.24.0", "0.25.0")]}
        assert self.errors(line) == []

    def test_a_base_change_must_restart_at_one(self) -> None:
        history = [item(1, "0.24.0", "10:00"), item(3, "0.25.0", "11:00")]
        line = {"base": "0.25.0", "alpha": 3, "history": history, "base_moves": [move("0.24.0", "0.25.0")]}
        assert any("restarts at alpha 1" in problem for problem in self.errors(line))

    def test_a_base_change_needs_its_base_move(self) -> None:
        history = [item(1, "0.24.0", "10:00"), item(1, "0.25.0", "11:00")]
        problems = self.errors({"base": "0.25.0", "alpha": 1, "history": history})
        assert any("needs a matching base_moves entry" in problem for problem in problems)

    def test_the_number_must_rise_while_the_base_stays(self) -> None:
        history = [item(2, "0.24.0", "10:00"), item(2, "0.24.0", "11:00")]
        problems = self.errors({"alpha": 2, "history": history})
        assert any("must increase while the base stays" in problem for problem in problems)

    def test_a_base_cannot_be_lost_once_recorded(self) -> None:
        history = [item(1, "0.24.0", "10:00"), item(2, at="11:00")]
        assert any("lacks the base" in problem for problem in self.errors({"alpha": 2, "history": history}))

    def test_the_history_must_end_at_the_current_alpha_and_base(self) -> None:
        for history in ([item(1, "0.24.0")], [item(2, "0.23.0")]):
            problems = self.errors({"history": history, "alpha": 2})
            assert any("must end at the current alpha and base" in problem for problem in problems)

    def test_a_release_may_move_the_base_without_a_new_item(self) -> None:
        release = {"version": "0.25.1", "recorded_at": "2026-01-02T10:00:00+00:00"}
        line = {
            "base": "0.25.1", "alpha": 1, "release": release, "history": [item(1, "0.24.0")],
            "base_moves": [move("0.24.0", "0.25.1")],
        }
        assert self.errors(line) == []

    def test_a_malformed_base_on_an_item_is_reported(self) -> None:
        line = {"history": [item(1, "not-a-version"), item(2, "0.24.0")]}
        assert any("history item 1 needs" in problem for problem in self.errors(line))


class TestReleaseWithoutAlpha:
    """An alpha line is optional: a release alone starts the line, and closure wants a release or an exemption."""

    def release(self, project: Path, linked: Path, version: str = "0.24.0", **fields: Any) -> dict[str, Any]:
        write_versions(linked, version, None)
        return op(project, linked, "release", version=version, files=FILES, **fields)

    def test_a_release_with_no_alpha_line_starts_a_release_only_line(self, recorded: Path, linked: Path) -> None:
        self.release(recorded, linked)
        line = entry_of(recorded)["version_line"]
        assert (line["base"], line["alpha"], line["history"], line["base_moves"]) == ("0.24.0", None, [], [])
        assert line["release"]["version"] == "0.24.0" and line["files"] == FILES
        assert delivery_errors(entry_of(recorded), "worktree #1") == []

    def test_a_release_only_line_may_be_merged(self, recorded: Path, linked: Path) -> None:
        self.release(recorded, linked)
        op(recorded, linked, "pull_request", host="github", url=URL, number=7)
        op(recorded, linked, "merge", merge_state="merged", method="squash", evidence="https://github.com/o/r/pull/7")
        assert entry_of(recorded)["merge"]["state"] == "merged"

    def test_an_alpha_may_follow_a_release_only_line_and_clears_the_release(self, recorded: Path, linked: Path) -> None:
        self.release(recorded, linked)
        write_versions(linked, "0.24.0", 1)
        op(recorded, linked, "alpha", base="0.24.0", alpha=1, reason="a test build after all")
        line = entry_of(recorded)["version_line"]
        assert (line["alpha"], line["release"], [item["alpha"] for item in line["history"]]) == (1, None, [1])
        assert delivery_errors(entry_of(recorded), "worktree #1") == []

    def test_a_release_only_line_refuses_a_moved_base_with_the_wrong_number(self, recorded: Path, linked: Path) -> None:
        self.release(recorded, linked)
        write_versions(linked, "0.25.0", 2)
        refuse(recorded, linked, "restarts the alpha number at 1", "alpha", base="0.25.0", alpha=2, reason="r",
               base_moved=True)

    @pytest.mark.parametrize(
        ("fields", "fragment"),
        [
            ({"files": None}, "files are required for the first alpha or release"),
            ({"version": "0.24.0a1"}, "plain X.Y.Z"),
            ({"version": "0.99.0"}, "does not contain 0.99.0"),
        ],
    )
    def test_refusals_without_a_line(self, recorded: Path, linked: Path, fields: dict[str, Any], fragment: str) -> None:
        write_versions(linked, "0.24.0", None)
        request: dict[str, Any] = {"version": "0.24.0", "files": FILES, **fields}
        request = {key: value for key, value in request.items() if value is not None}
        refuse(recorded, linked, fragment, "release", **request)
        assert "version_line" not in entry_of(recorded)

    def test_a_version_file_that_still_carries_an_alpha_is_refused(self, recorded: Path, linked: Path) -> None:
        write_versions(linked, "0.24.0", 3)
        refuse(recorded, linked, "still carries an alpha", "release", version="0.24.0", files=FILES)

    def test_an_exemption_and_a_release_exclude_each_other(self, recorded: Path, linked: Path) -> None:
        exempt(recorded, linked)
        write_versions(linked, "0.24.0", None)
        refuse(recorded, linked, "no release record applies", "release", version="0.24.0", files=FILES)

    def test_a_release_replaces_an_exemption_when_said_so(self, recorded: Path, linked: Path) -> None:
        exempt(recorded, linked)
        write_versions(linked, "0.24.0", None)
        refuse(recorded, linked, "no release record applies", "release", version="0.24.0", files=FILES)
        op(recorded, linked, "release", version="0.24.0", files=FILES, replaces_exemption=True)
        entry = entry_of(recorded)
        assert "version_exemption" not in entry
        assert entry["version_line"]["release"]["version"] == "0.24.0"
        replaced = entry["version_exemption_replaced"]
        assert replaced["reason"] == "docs-only project; no version change"
        assert (replaced["source"], replaced["response"]) == ("user reply", "approve")
        assert (replaced["replaced_source"], replaced["replaced_response"]) == ("user reply", "approve")
        assert delivery_errors(entry, "worktree #1") == []

    def test_replaces_exemption_needs_an_exemption_to_replace(self, recorded: Path, linked: Path) -> None:
        write_versions(linked, "0.24.0", None)
        refuse(recorded, linked, "needs a version_exemption to replace", "release",
               version="0.24.0", files=FILES, replaces_exemption=True)
        assert "version_exemption_replaced" not in entry_of(recorded)

    def test_replaces_exemption_is_true_or_false(self, recorded: Path, linked: Path) -> None:
        exempt(recorded, linked)
        write_versions(linked, "0.24.0", None)
        refuse(recorded, linked, "replaces_exemption must be true or false", "release",
               version="0.24.0", files=FILES, replaces_exemption="yes")

    def test_an_exemption_after_a_replaced_one_is_refused(self, recorded: Path, linked: Path) -> None:
        exempt(recorded, linked)
        write_versions(linked, "0.24.0", None)
        op(recorded, linked, "release", version="0.24.0", files=FILES, replaces_exemption=True)
        refuse(recorded, linked, "already has", "alpha", exempt=True, reason="again")

    def test_a_release_checks_that_the_base_is_still_free(self, recorded: Path, linked: Path, repository: Path) -> None:
        git(repository, "tag", "v0.25.0")
        write_versions(linked, "0.24.0", None)
        refuse(recorded, linked, "tag v0.25.0 releases 0.25.0", "release", version="0.24.0", files=FILES)

    def test_a_release_on_an_alpha_line_checks_the_base_again(
        self, recorded: Path, linked: Path, repository: Path
    ) -> None:
        alpha(recorded, linked, 1)
        git(repository, "tag", "v0.24.0")
        write_versions(linked, "0.24.0", None)
        refuse(recorded, linked, "base 0.24.0 is occupied", "release", version="0.24.0")

    def test_closure_wants_a_release_or_an_exemption(self, recorded: Path, linked: Path, gated: None) -> None:
        op(recorded, linked, "pull_request", host="github", url=URL, number=7)
        op(recorded, linked, "merge", merge_state="declined")

        def version_findings() -> list[str]:
            return [f for f in closure_findings(load_state(recorded)) if "release record or version_exemption" in f]

        assert version_findings()
        alpha(recorded, linked, 1)
        assert "release record or version_exemption" in version_findings()[0]
        write_versions(linked, "0.24.0", None)
        op(recorded, linked, "release", version="0.24.0")
        assert version_findings() == []

    def test_an_exemption_closes_the_version_gate(self, recorded: Path, linked: Path, gated: None) -> None:
        op(recorded, linked, "pull_request", host="github", url=URL, number=7)
        op(recorded, linked, "merge", merge_state="declined")
        exempt(recorded, linked)
        assert closure_findings(load_state(recorded)) == []


RELEASE_RECORD = {"version": "0.24.0", "recorded_at": "2026-01-02T10:00:00+00:00"}


class TestReleaseOnlyShape:
    def errors(self, line: dict[str, Any]) -> list[str]:
        return delivery_errors({**entry(), "version_line": line}, "worktree #1")

    def test_a_release_only_line_is_valid(self) -> None:
        line = {**LINE, "alpha": None, "history": [], "release": RELEASE_RECORD}
        assert self.errors(line) == []

    def test_a_line_with_no_alpha_needs_an_empty_history_and_a_release(self) -> None:
        for line in (
            {**LINE, "alpha": None, "history": [], "release": None},
            {**LINE, "alpha": None, "release": RELEASE_RECORD},
        ):
            assert any("no alpha needs an empty history and a release" in problem for problem in self.errors(line))

    def test_a_replaced_exemption_is_a_closed_record(self) -> None:
        replaced = {
            "reason": "docs only", "source": "user", "response": "no version",
            "replaced_at": RELEASE_RECORD["recorded_at"], "replaced_source": "user reply",
            "replaced_response": "approve",
        }
        line = {**LINE, "release": RELEASE_RECORD}
        record = {**entry(), "version_line": line, "version_exemption_replaced": replaced}
        assert delivery_errors(record, "worktree #1") == []
        for key in ("reason", "replaced_source", "replaced_response"):
            broken = {**replaced, key: ""}
            found = delivery_errors({**entry(), "version_exemption_replaced": broken}, "worktree #1")
            assert any("version_exemption_replaced: needs" in problem for problem in found), key
        extra = {**replaced, "other": "x"}
        assert delivery_errors({**entry(), "version_exemption_replaced": extra}, "worktree #1") != []

    def test_an_exemption_may_carry_a_reason_or_not(self) -> None:
        plain = {"source": "user", "response": "no version"}
        assert delivery_errors({**entry(), "version_exemption": plain}, "worktree #1") == []
        assert delivery_errors({**entry(), "version_exemption": {**plain, "reason": "docs only"}}, "worktree #1") == []
        extra = {**plain, "reason": "docs only", "other": "x"}
        assert delivery_errors({**entry(), "version_exemption": extra}, "worktree #1") != []


class TestOccupancyAtRecord:
    """The check runs through the real worktree action: first alpha, a moved base, a moved release."""

    def hold(self, repository: Path, name: str, branch: str, python: str, manifest: str) -> Path:
        other = add_worktree(repository, name, branch)
        (other / "pyproject.toml").write_text(f'[project]\nversion = "{python}"\n', encoding="utf-8")
        (other / "plugin.json").write_text(json.dumps({"version": manifest}), encoding="utf-8")
        return other

    def test_a_first_alpha_on_an_occupied_base_is_refused(self, recorded: Path, linked: Path, repository: Path) -> None:
        self.hold(repository, "2026-01-01-002", "npham/other", "0.24.0a4", "0.24.0-alpha.4")
        write_versions(linked, "0.24.0", 1)
        refuse(recorded, linked, "base 0.24.0 is occupied", "alpha", base="0.24.0", alpha=1, reason="r", files=FILES)
        assert "version_line" not in entry_of(recorded)

    def test_a_moved_base_that_another_worktree_holds_is_refused(
        self, recorded: Path, linked: Path, repository: Path
    ) -> None:
        alpha(recorded, linked, 1)
        other = self.hold(repository, "2026-01-01-002", "npham/other", "0.25.0a3", "0.25.0-alpha.3")
        write_versions(linked, "0.25.0", 1)
        refuse(
            recorded, linked, "base 0.25.0 is occupied", "alpha", base="0.25.0", alpha=1, reason="r", base_moved=True
        )
        (other / "pyproject.toml").write_text('[project]\nversion = "0.26.0a1"\n', encoding="utf-8")
        (other / "plugin.json").write_text(json.dumps({"version": "0.26.0-alpha.1"}), encoding="utf-8")
        op(recorded, linked, "alpha", base="0.25.0", alpha=1, reason="free now", base_moved=True)
        assert entry_of(recorded)["version_line"]["base"] == "0.25.0"

    def test_a_release_that_moves_the_base_checks_it(self, recorded: Path, linked: Path, repository: Path) -> None:
        alpha(recorded, linked, 1)
        self.hold(repository, "2026-01-01-002", "npham/other", "0.25.1a1", "0.25.1-alpha.1")
        write_versions(linked, "0.25.1", None)
        refuse(recorded, linked, "base 0.25.1 is occupied", "release", version="0.25.1", base_moved=True, reason="r")

    def test_a_stale_origin_is_noted_in_the_result(self, recorded: Path, linked: Path, repository: Path) -> None:
        fetch_head = Path(git(repository, "rev-parse", "--git-path", "FETCH_HEAD"))
        fetch_head = fetch_head if fetch_head.is_absolute() else repository / fetch_head
        fetch_head.write_text("", encoding="utf-8")
        old = time.time() - 5 * 24 * 3600
        os.utime(fetch_head, (old, old))
        result = alpha(recorded, linked, 1)
        assert any("last fetched" in note for note in result["notes"])
        write_versions(linked, "0.24.0", 2)
        assert "notes" not in op(recorded, linked, "alpha", base="0.24.0", alpha=2, reason="again")


class TestShape:
    def errors(self, **fields: Any) -> list[str]:
        return delivery_errors({**entry(), **fields}, "worktree #1")

    def test_valid_records_have_no_errors(self) -> None:
        assert self.errors() == []
        release = {"version": "0.24.0", "recorded_at": "2026-01-02T10:00:00+00:00"}
        assert self.errors(pull_request=PR, version_line={**LINE, "release": release}, merge=MERGE) == []
        exempt = {"source": "user", "response": "no remote"}
        assert self.errors(pr_exemption={"reason": "no_remote", **exempt}, version_exemption=exempt) == []
        assert self.errors(version_line={**LINE, "base_moves": []}) == []
        assert self.errors(version_line={**LINE, "base_moves": [MOVE]}) == []

    @pytest.mark.parametrize(
        ("field", "value", "fragment"),
        [
            ("pull_request", "x", "must be an object"),
            ("pull_request", {"host": "github"}, "missing number"),
            ("pull_request", {**PR, "host": "bitbucket"}, "needs host github or gitlab"),
            ("pull_request", {**PR, "number": True}, "needs host github or gitlab"),
            ("pull_request", {**PR, "number": 0}, "needs host github or gitlab"),
            ("pull_request", {**PR, "url": ""}, "needs host github or gitlab"),
            ("pull_request", {**PR, "recorded_at": "yesterday"}, "needs host github or gitlab"),
            ("pr_exemption", {"reason": "other", "source": "s", "response": "r"}, "quoted source and response"),
            ("pr_exemption", {"reason": "no_remote", "source": "", "response": "r"}, "quoted source and response"),
            ("version_exemption", {"source": "s"}, "missing response"),
            ("version_exemption", {"source": "s", "response": ""}, "quoted source and response"),
            ("version_line", "x", "must be an object"),
            ("version_line", {**LINE, "base": "0.24"}, "base must be a plain"),
            ("version_line", {**LINE, "alpha": 0}, "alpha must be a whole number"),
            ("version_line", {**LINE, "files": []}, "files must list objects"),
            ("version_line", {**LINE, "files": [{"path": "a", "style": "x"}]}, "files must list objects"),
            ("version_line", {**LINE, "history": []}, "history must be a non-empty list"),
            ("version_line", {**LINE, "history": [{"alpha": 2}]}, "history item 1 needs"),
            ("version_line", {**LINE, "history": [{**LINE["history"][0], "alpha": True}]}, "history item 1 needs"),
            ("version_line", {**LINE, "alpha": 3}, "must end at the current alpha"),
            ("version_line", {**LINE, "history": [LINE["history"][1], LINE["history"][0]]}, "must increase"),
            (
                "version_line",
                {**LINE, "release": {"version": "0.25.0", "recorded_at": "2026-01-02T10:00:00+00:00"}},
                "release needs version equal to base",
            ),
            ("version_line", {**LINE, "release": "x"}, "release needs version equal to base"),
            ("version_line", {**LINE, "base_moves": "x"}, "base_moves must be a list"),
            ("version_line", {**LINE, "base_moves": [{**MOVE, "reason": ""}]}, "base_moves item 1 needs"),
            ("version_line", {**LINE, "base_moves": [{**MOVE, "from": "0.24.0"}]}, "base_moves item 1 needs"),
            ("version_line", {**LINE, "base_moves": [{**MOVE, "to": "0.24"}]}, "base_moves item 1 needs"),
            ("version_line", {**LINE, "base_moves": [{**MOVE, "to": "0.23.5"}]}, "last base move must end"),
            ("merge", "x", "must be an object"),
            ("merge", {**MERGE, "state": "later"}, "needs state merged or declined"),
            ("merge", {**MERGE, "response": ""}, "needs state merged or declined"),
            ("merge", {**MERGE, "recorded_at": "x"}, "needs state merged or declined"),
            ("merge", MERGE, "needs a pull_request"),
        ],
    )
    def test_malformed_fields(self, field: str, value: Any, fragment: str) -> None:
        assert any(fragment in problem for problem in self.errors(**{field: value}))

    def test_exclusions_and_merged_requirements(self) -> None:
        exempt = {"source": "user", "response": "none"}
        assert any(
            "exclude each other" in p
            for p in self.errors(pull_request=PR, pr_exemption={"reason": "no_remote", **exempt})
        )
        assert any("exclude each other" in p for p in self.errors(version_line=LINE, version_exemption=exempt))
        incomplete = {**MERGE, "method": "other", "evidence": ""}
        assert any("method and evidence" in p for p in self.errors(pull_request=PR, merge=incomplete))
        assert any("needs a release" in p for p in self.errors(pull_request=PR, version_line=LINE, merge=MERGE))
        declined = {**MERGE, "state": "declined", "method": None, "evidence": None}
        assert self.errors(pull_request=PR, version_line=LINE, merge=declined) == []

    def test_state_validation_reports_the_shape_and_unknown_fields(self, tmp_path: Path) -> None:
        errors = errors_for(tmp_path, [entry(pull_request={"host": "github"}, surprise=1)])
        assert any("unexpected fields: surprise" in e for e in errors)
        assert any("pull_request: missing number" in e for e in errors)
        assert not any("pull_request" in e for e in errors_for(tmp_path, [entry(pull_request=PR)]))


class TestGates:
    def test_the_gate_is_off_before_the_cutoff_and_for_unjudgeable_states(self, monkeypatch: Any) -> None:
        state = {"created": "2026-06-01T10:00:00+00:00"}
        monkeypatch.setattr(workspace_lib, "DELIVERY_GATES_FROM", "2099-01-01T00:00:00+00:00")
        assert is_delivery_gated(state) is False
        monkeypatch.setattr(workspace_lib, "DELIVERY_GATES_FROM", "2026-01-01T00:00:00+00:00")
        assert is_delivery_gated(state) is True
        assert is_delivery_gated({"created": "2025-06-01T10:00:00+00:00"}) is False
        assert is_delivery_gated({"created": "not a time"}) is False

    def test_a_project_before_the_cutoff_is_not_gated(self, recorded: Path) -> None:
        state = load_state(recorded)
        assert start_findings(state) == [] and closure_findings(state) == []

    def write_plan(self, project: Path, *, first_writes: bool = True) -> None:
        planned(project)
        first = task("T01")
        if first_writes:
            first["outputs"] = [{"root": "target", "path": "x.txt", "required": False}]
            first["effect"] = {"kind": "local_write", "description": "Edit x"}
        second = task("T02", depends_on=["T01"])
        second["outputs"] = [{"root": "target", "path": "y.txt", "required": False}]
        second["effect"] = {"kind": "local_write", "description": "Edit y"}
        # A plan made before the c3 gate existed: the start gate is tested on its own here, and
        # test_planning_gate.py covers the planning refusal.
        with patch("workspace_delivery.mr_gate_errors", return_value=([], [])):
            update_project_data(project, {"tasks": [first, second]}, expected_revision=1)

    def planned_project(self, tmp_path: Path, repository: Path, linked: Path, *, first_writes: bool = True) -> Path:
        git(repository, "remote", "add", "origin", "https://github.com/o/r.git")
        fetched(repository)
        project = make_project(tmp_path, repository)
        self.write_plan(project, first_writes=first_writes)
        record(project, linked)
        return project

    def test_a_task_that_writes_needs_the_mr_and_no_alpha_line(
        self, tmp_path: Path, repository: Path, linked: Path, gated: None
    ) -> None:
        project = self.planned_project(tmp_path, repository, linked)

        def revision() -> int:
            return load_state(project)["revision"]

        task_operation(project, "start", "T01", expected_revision=revision())
        with pytest.raises(WorkspaceError, match=r"no merge request") as refusal:
            task_operation(project, "start", "T02", expected_revision=revision())
        assert "alpha" not in str(refusal.value)
        op(project, linked, "pull_request", host="github", url=URL, number=7)
        state = load_state(project)
        assert start_findings(state, state["tasks"][1]) == []

    def test_a_task_with_no_target_output_starts_without_them(
        self, tmp_path: Path, repository: Path, linked: Path, gated: None
    ) -> None:
        project = self.planned_project(tmp_path, repository, linked, first_writes=False)
        task_operation(project, "start", "T01", expected_revision=load_state(project)["revision"])

    def test_start_next_is_held_to_the_same_rule(
        self, tmp_path: Path, repository: Path, linked: Path, gated: None
    ) -> None:
        project = self.planned_project(tmp_path, repository, linked)
        task_operation(project, "start", "T01", expected_revision=load_state(project)["revision"])
        result = workflow(project, "verify", {"id": "check", "checks": [{"task": "T01", "argv": ["true"]}]})
        record_id = result["attempts"][0]["result"]["record_id"]
        before = load_state(project)
        with pytest.raises(WorkspaceError, match="T02 writes to the target"):
            task_operation(
                project,
                "finish",
                "T01",
                expected_revision=before["revision"],
                evidence_record_ids=[record_id],
                start_next="T02",
            )
        assert load_state(project) == before

    def test_an_exempt_worktree_starts_and_closes_without_a_merge(
        self, tmp_path: Path, repository: Path, linked: Path, gated: None
    ) -> None:
        project = make_project(tmp_path, repository)
        self.write_plan(project)
        record(project, linked)
        op(project, linked, "pull_request", exempt="no_remote")
        exempt(project, linked)
        assert start_findings(load_state(project)) == []
        assert closure_findings(load_state(project)) == []

    def test_a_non_repository_target_and_removed_worktrees_are_skipped(self, tmp_path: Path, gated: None) -> None:
        state, _ = errors_state(tmp_path)
        assert start_findings(state) == [] and closure_findings(state) == []

    def test_closure_names_each_missing_record(self, recorded: Path, linked: Path, gated: None) -> None:
        findings = closure_findings(load_state(recorded))
        assert [f for f in findings if "no pull_request or pr_exemption" in f]
        assert [f for f in findings if "no release record or version_exemption" in f]
        op(recorded, linked, "pull_request", host="github", url=URL, number=7)
        assert any("no merge decision" in f for f in closure_findings(load_state(recorded)))
        op(recorded, linked, "merge", merge_state="declined")
        exempt(recorded, linked)
        assert closure_findings(load_state(recorded)) == []

    def test_finalize_is_refused_until_the_records_exist(
        self, tmp_path: Path, repository: Path, linked: Path, gated: None
    ) -> None:
        from tests.plugins.research.project.test_lifecycle_commands import request

        project = make_project(tmp_path, repository)
        done(project)
        record(project, linked)
        close(project, linked, "keep")
        payload = request(project, "final-1", reflection=REFLECTION, continuation={"next": "none"})
        with pytest.raises(WorkspaceError, match="no pull_request or pr_exemption"):
            workflow(project, "finalize", payload)
        assert load_state(project)["status"] != "DONE"


def errors_state(tmp_path: Path) -> tuple[dict[str, Any], Path]:
    from tests.plugins.research.project.test_worktrees import state_with

    removed = entry(
        status="removed",
        closure={
            "decision": "remove",
            "dirty": [],
            "observed_at": "2026-01-02T10:00:00+00:00",
            "source": "s",
            "response": "r",
        },
    )
    none = entry(kind="none", repository=None, branch=None, base_commit=None, path="/t", role="additional")
    return state_with(tmp_path, [removed, none])


LOCKED = [{"path": "pyproject.toml", "style": "pep440"}, {"path": "uv.lock", "style": "pep440"}]


def write_lock(root: Path, own: str, dependency: str) -> None:
    """A `uv.lock` whose root project states `own` and whose dependency `regex` states `dependency`."""
    blocks = [
        ("regex", dependency, 'source = { registry = "https://pypi.org/simple" }'),
        ("agents", own, 'source = { virtual = "." }'),
    ]
    text = "version = 1\nrevision = 5\n\n" + "\n".join(
        f'[[package]]\nname = "{name}"\nversion = "{version}"\n{source}\n' for name, version, source in blocks
    )
    (root / "uv.lock").write_text(text, encoding="utf-8")


class TestUvLockIsReadAtTheProjectsOwnEntry:
    """A dependency whose version equals the base or its alpha spelling neither satisfies nor fails a record."""

    def release(self, project: Path, linked: Path, **fields: Any) -> dict[str, Any]:
        return op(project, linked, "release", version="0.24.0", files=LOCKED, **fields)

    def test_a_release_is_recorded_when_a_dependency_carries_an_alpha_of_the_base(
        self, recorded: Path, linked: Path
    ) -> None:
        write_versions(linked, "0.24.0", None)
        write_lock(linked, own="0.24.0", dependency="0.24.0a1")
        self.release(recorded, linked)
        assert entry_of(recorded)["version_line"]["release"]["version"] == "0.24.0"

    def test_a_release_is_refused_when_only_a_dependency_carries_the_base(self, recorded: Path, linked: Path) -> None:
        write_versions(linked, "0.24.0", None)
        write_lock(linked, own="0.23.9", dependency="0.24.0")
        refuse(recorded, linked, "uv.lock does not contain 0.24.0", "release", version="0.24.0", files=LOCKED)

    def test_a_release_is_refused_when_the_project_itself_still_carries_an_alpha(
        self, recorded: Path, linked: Path
    ) -> None:
        write_versions(linked, "0.24.0", None)
        write_lock(linked, own="0.24.0a1", dependency="2026.9.10")
        refuse(recorded, linked, "uv.lock still carries an alpha", "release", version="0.24.0", files=LOCKED)

    def test_an_alpha_is_refused_when_only_a_dependency_carries_it(self, recorded: Path, linked: Path) -> None:
        write_versions(linked, "0.24.0", 1)
        write_lock(linked, own="0.23.9", dependency="0.24.0a1")
        refuse(
            recorded, linked, "uv.lock does not contain 0.24.0a1", "alpha",
            base="0.24.0", alpha=1, reason="x", files=LOCKED,
        )

    def test_an_alpha_is_recorded_when_the_project_carries_it(self, recorded: Path, linked: Path) -> None:
        write_versions(linked, "0.24.0", 1)
        write_lock(linked, own="0.24.0a1", dependency="0.24.0a1")
        op(recorded, linked, "alpha", base="0.24.0", alpha=1, reason="x", files=LOCKED)
        assert entry_of(recorded)["version_line"]["alpha"] == 1


class TestLocalOnly:
    """c13: a worktree that is never pushed delivers with a pr_exemption of reason local_only."""

    HEAD = "a" * 40
    LOCAL: ClassVar[dict[str, str]] = {"reason": "local_only", "source": "user", "response": "no push to github"}

    def local(self, project: Path, linked: Path) -> dict[str, Any]:
        return op(project, linked, "pull_request", exempt="local_only")

    def test_it_is_recorded_although_the_repository_has_a_remote(self, recorded: Path, linked: Path) -> None:
        self.local(recorded, linked)
        item = entry_of(recorded)["pr_exemption"]
        assert (item["reason"], item["source"]) == ("local_only", "user reply")

    def test_it_is_refused_when_a_pull_request_exists(self, recorded: Path, linked: Path) -> None:
        op(recorded, linked, "pull_request", host="github", url=URL, number=7)
        refuse(recorded, linked, "already has", "pull_request", exempt="local_only")

    @pytest.mark.parametrize("value", ["other", None, False, ""])
    def test_other_exempt_values_are_refused(self, recorded: Path, linked: Path, value: Any) -> None:
        refuse(recorded, linked, "exempt must be no_remote or local_only", "pull_request", exempt=value)

    def test_no_remote_keeps_its_rule(self, recorded: Path, linked: Path) -> None:
        refuse(recorded, linked, "has a remote", "pull_request", exempt="no_remote")

    def test_the_validator_accepts_the_reason_and_a_merge_record(self) -> None:
        local = {**entry(), "pr_exemption": self.LOCAL}
        assert delivery_errors(local, "w") == []
        assert delivery_errors({**local, "merge": MERGE}, "w") == []
        assert delivery_errors({**local, "merge": {**MERGE, "merged_head": self.HEAD}}, "w") == []
        assert delivery_errors({**local, "merge": {**MERGE, "merged_head": "b" * 64}}, "w") == []
        assert delivery_errors({**local, "merge": {**MERGE, "merged_commit": self.HEAD}}, "w") == []
        declined = {**MERGE, "state": "declined", "method": None, "evidence": None}
        assert delivery_errors({**local, "merge": declined}, "w") == []

    @pytest.mark.parametrize("head", ["abc", "A" * 40, "a" * 41, 5, None, "", "a" * 40 + "\n"])
    def test_the_validator_refuses_a_malformed_merged_head(self, head: Any) -> None:
        local = {**entry(), "pr_exemption": self.LOCAL}
        assert any("merged_head" in p for p in delivery_errors({**local, "merge": {**MERGE, "merged_head": head}}, "w"))

    def test_the_validator_refuses_merged_head_on_a_declined_record(self) -> None:
        declined = {**MERGE, "state": "declined", "method": None, "evidence": None, "merged_head": self.HEAD}
        local = {**entry(), "pr_exemption": self.LOCAL, "merge": declined}
        assert any("merged_head" in p for p in delivery_errors(local, "w"))

    @pytest.mark.parametrize("commit", ["abc", "A" * 40, "a" * 41, 5, None, "", "a" * 40 + "\n"])
    def test_the_validator_refuses_a_malformed_merged_commit(self, commit: Any) -> None:
        local = {**entry(), "pr_exemption": self.LOCAL}
        problems = delivery_errors({**local, "merge": {**MERGE, "merged_commit": commit}}, "w")
        assert any("merged_commit" in p for p in problems)

    def test_the_validator_refuses_merged_commit_on_a_declined_record(self) -> None:
        declined = {**MERGE, "state": "declined", "method": None, "evidence": None, "merged_commit": self.HEAD}
        local = {**entry(), "pr_exemption": self.LOCAL, "merge": declined}
        assert any("merged_commit" in p for p in delivery_errors(local, "w"))

    def test_a_no_remote_exemption_cannot_hold_a_merge(self) -> None:
        exempt_record = {"reason": "no_remote", "source": "user", "response": "none"}
        problems = delivery_errors({**entry(), "pr_exemption": exempt_record, "merge": MERGE}, "w")
        assert any("needs a pull_request or a local_only exemption" in p for p in problems)

    def test_a_merge_is_recorded_for_a_local_only_worktree(self, recorded: Path, linked: Path) -> None:
        self.local(recorded, linked)
        op(recorded, linked, "merge", merge_state="merged", method="merge", evidence="abc1234", merged_head=self.HEAD)
        merge = entry_of(recorded)["merge"]
        assert (merge["state"], merge["method"], merge["merged_head"]) == ("merged", "merge", self.HEAD)

    def test_merged_head_none_is_absent(self, recorded: Path, linked: Path) -> None:
        self.local(recorded, linked)
        op(recorded, linked, "merge", merge_state="merged", method="merge", evidence="abc1234", merged_head=None)
        assert "merged_head" not in entry_of(recorded)["merge"]

    @pytest.mark.parametrize("head", ["abc", "A" * 40, "a" * 41, 5, "a" * 40 + "\n"])
    def test_a_malformed_merged_head_is_refused_before_storing(self, recorded: Path, linked: Path, head: Any) -> None:
        self.local(recorded, linked)
        refuse(recorded, linked, "merged_head must be a full lowercase hex commit", "merge",
               merge_state="merged", method="merge", evidence="abc1234", merged_head=head)

    def test_merged_head_is_refused_on_a_declined_record(self, recorded: Path, linked: Path) -> None:
        self.local(recorded, linked)
        refuse(recorded, linked, "merged_head", "merge", merge_state="declined", merged_head=self.HEAD)
        op(recorded, linked, "merge", merge_state="declined")
        assert entry_of(recorded)["merge"]["state"] == "declined"

    @pytest.mark.parametrize("commit", ["abc", "A" * 40, "a" * 41, 5, "a" * 40 + "\n"])
    def test_a_malformed_merged_commit_is_refused_before_storing(
        self, recorded: Path, linked: Path, commit: Any
    ) -> None:
        self.local(recorded, linked)
        refuse(recorded, linked, "merged_commit must be a full lowercase hex commit", "merge",
               merge_state="merged", method="merge", evidence="abc1234", merged_commit=commit)

    def test_merged_commit_is_refused_on_a_declined_record(self, recorded: Path, linked: Path) -> None:
        self.local(recorded, linked)
        refuse(recorded, linked, "merged_commit", "merge", merge_state="declined", merged_commit=self.HEAD)

    def test_a_no_remote_worktree_has_nothing_to_merge(self, tmp_path: Path, repository: Path, linked: Path) -> None:
        project = make_project(tmp_path, repository)
        record(project, linked)
        op(project, linked, "pull_request", exempt="no_remote")
        refuse(project, linked, "no pull_request or local_only exemption is recorded", "merge", merge_state="declined")

    def test_needs_merge_never_raises(self) -> None:
        from workspace_lib import needs_merge

        assert needs_merge({"pull_request": {}}) and needs_merge({"pr_exemption": {"reason": "local_only"}})
        assert not needs_merge({"pr_exemption": {"reason": "no_remote"}})
        malformed = ("x", None, [], 5, {"pr_exemption": "x"}, {"pr_exemption": ["local_only"]}, {"pr_exemption": None})
        assert not any(needs_merge(value) for value in malformed)

    def test_closure_needs_a_merge_decision(self, recorded: Path, linked: Path, gated: None) -> None:
        self.local(recorded, linked)
        exempt(recorded, linked)
        assert any("no merge decision" in f for f in closure_findings(load_state(recorded)))
        op(recorded, linked, "merge", merge_state="declined")
        assert closure_findings(load_state(recorded)) == []

    def test_closure_survives_a_malformed_exemption(self, recorded: Path, linked: Path, gated: None) -> None:
        state = load_state(recorded)
        state["worktrees"][0]["pr_exemption"] = "x"
        closure_findings(state)

    def test_removal_accepts_a_merge_decision_for_local_only_and_only_merged_for_a_pull_request(self) -> None:
        from workspace_delivery import removal_findings

        local = {**entry(), "pr_exemption": self.LOCAL, "version_exemption": {"source": "s", "response": "r"}}
        assert any("merge" in f for f in removal_findings(local, rules=POLICY_ONE))
        declined = {**MERGE, "state": "declined", "method": None, "evidence": None}
        assert removal_findings({**local, "merge": declined}, rules=POLICY_ONE) == []
        assert removal_findings({**local, "merge": MERGE}, rules=POLICY_ONE) == []
        pull = {**entry(), "pull_request": PR, "version_exemption": {"source": "s", "response": "r"}}
        assert any("is not merged" in f for f in removal_findings({**pull, "merge": declined}, rules=POLICY_ONE))

    def test_removal_survives_a_malformed_merge_record(self) -> None:
        from workspace_delivery import removal_findings

        for owner in ({"pull_request": PR}, {"pr_exemption": self.LOCAL}):
            assert removal_findings({**entry(), **owner, "merge": "x"}, rules=POLICY_ZERO)

    def test_the_start_message_names_the_exemption(self, recorded: Path, gated: None) -> None:
        findings = start_findings(load_state(recorded))
        assert any("exempt local_only" in f for f in findings)

    def test_the_abandoned_note_handles_every_case(self, tmp_path: Path) -> None:
        from workspace_delivery import abandoned_note

        declined = {**MERGE, "state": "declined", "method": None, "evidence": None}
        local = {**entry(), "pr_exemption": self.LOCAL, "merge": declined}
        assert abandoned_note({**local, "merge": MERGE}) is None
        assert abandoned_note({**entry(), "pull_request": PR, "merge": declined}) is None
        assert abandoned_note({**local, "repository": None}) is None
        unknown = abandoned_note({**local, "repository": str(tmp_path / "nowhere")})
        assert unknown is not None and "unknown" in unknown

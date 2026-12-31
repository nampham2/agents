"""The workspace: resolution, the section 4.4 layout, campaign ids and the inside-target refusal."""

from __future__ import annotations

import os
from datetime import UTC, datetime
from pathlib import Path

import pytest
from autoresearch_errors import ConfigError, RefusedError
from autoresearch_workspace import Layout, allocate_campaign_id, refuse_inside_target, resolve_workspace

from .conftest import git

NOW = datetime(2026, 12, 31, 23, 30, tzinfo=UTC)


def test_resolve_prefers_the_flag_then_the_variable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert resolve_workspace(str(tmp_path / "a"), {"AUTORESEARCH_WORKSPACE": str(tmp_path / "b")}) == tmp_path / "a"
    assert resolve_workspace(None, {"AUTORESEARCH_WORKSPACE": str(tmp_path / "b")}) == tmp_path / "b"
    monkeypatch.chdir(tmp_path)
    assert resolve_workspace("rel", {}) == tmp_path / "rel"


@pytest.mark.parametrize("env", [{}, {"AUTORESEARCH_WORKSPACE": ""}])
def test_no_workspace_is_refused(env: dict[str, str]) -> None:
    with pytest.raises(ConfigError) as raised:
        resolve_workspace(None, env)
    assert raised.value.code == "workspace_missing"
    assert raised.value.exit_code == 4


def test_layout_paths_follow_section_4_4(tmp_path: Path) -> None:
    layout = Layout(tmp_path)
    c = tmp_path / "campaigns" / "c"
    assert layout.campaigns() == tmp_path / "campaigns"
    assert layout.ledger("c") == c / "events.jsonl"
    assert layout.contract("c") == c / "contract.yaml"
    assert layout.resolved("c") == c / "resolved.json"
    assert layout.evidence_dir("c", "ev-0001") == c / "evidence/ev-0001"
    assert layout.attempt_dir("c", "att-0001") == c / "attempts/att-0001"
    assert layout.artifact("c", "ab") == c / "artifacts/ab"
    assert layout.worker_worktree("c", "b01") == tmp_path / "worktrees/c/b01"
    assert layout.eval_worktree("c", "ev-0002") == tmp_path / "worktrees/c/eval-ev-0002"
    assert layout.retro_profile("p") == tmp_path / "retro/profiles/p.yaml"
    assert layout.revision_dir("rev-0") == tmp_path / "retro/revisions/rev-0"
    assert layout.retro_ledger("p") == tmp_path / "retro/ledgers/p/events.jsonl"
    assert layout.timing_lock(0) == tmp_path / "locks/timing-0.lock"


def test_create_makes_private_top_directories(tmp_path: Path) -> None:
    layout = Layout(tmp_path / "ws")
    layout.create()
    layout.create()
    for name in ("campaigns", "worktrees", "retro"):
        assert (tmp_path / "ws" / name).is_dir()
        assert (tmp_path / "ws" / name).stat().st_mode & 0o777 == 0o700


def test_campaign_ids_are_dense_and_skip_taken_numbers(tmp_path: Path) -> None:
    layout = Layout(tmp_path)
    assert allocate_campaign_id(layout, "bundle-size", NOW) == "bundle-size-20261231-001"
    (tmp_path / "campaigns" / "bundle-size-20261231-002").mkdir()
    assert allocate_campaign_id(layout, "bundle-size", NOW) == "bundle-size-20261231-003"
    assert (tmp_path / "campaigns" / "bundle-size-20261231-003").is_dir()


@pytest.mark.parametrize("task_id", ["Bad", "-x", "a" * 49, "a_b", ""])
def test_a_malformed_task_id_is_refused(tmp_path: Path, task_id: str) -> None:
    with pytest.raises(ConfigError) as raised:
        allocate_campaign_id(Layout(tmp_path), task_id, NOW)
    assert raised.value.code == "contract_invalid"
    assert raised.value.details == {"field": "task_id", "problem": "pattern"}
    assert not (tmp_path / "campaigns").exists()


def test_workspace_inside_target_refused(toy_repo: Path, tmp_path: Path) -> None:
    worktree = tmp_path / "linked"
    git(toy_repo, "worktree", "add", "-q", "--detach", str(worktree))
    link = tmp_path / "link"
    os.symlink(toy_repo / "src", link)
    for inside in (toy_repo, toy_repo / "ws", worktree / "deep" / "ws", link / "ws"):
        with pytest.raises(RefusedError) as raised:
            refuse_inside_target(inside, toy_repo)
        assert raised.value.code == "workspace_inside_target"
        assert raised.value.exit_code == 3
    refuse_inside_target(tmp_path / "ws", toy_repo)
    refuse_inside_target(tmp_path / "repo-sibling", toy_repo)

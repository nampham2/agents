"""The workspace: where it is, its layout (section 4.4) and campaign id allocation.

The workspace is named by `--workspace` or `AUTORESEARCH_WORKSPACE`; there is no default. It never
lies inside the target repository's working tree or any of its registered worktrees.
"""

import os
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path

from autoresearch_errors import ConfigError, RefusedError
from autoresearch_files import DIRECTORY_MODE

WORKSPACE_VARIABLE = "AUTORESEARCH_WORKSPACE"
TASK_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,47}")
TOP_DIRECTORIES = ("campaigns", "worktrees", "retro")


def resolve_workspace(flag: str | Path | None, env: Mapping[str, str]) -> Path:
    """`--workspace`, else `AUTORESEARCH_WORKSPACE`, as an absolute path; `workspace_missing` otherwise."""
    variable = env.get(WORKSPACE_VARIABLE) or None
    chosen = flag if flag is not None else variable
    if chosen is None:
        raise ConfigError("workspace_missing", f"no workspace: pass --workspace PATH or set {WORKSPACE_VARIABLE}")
    return Path(chosen).expanduser().absolute()


class Layout:
    """Every path of section 4.4 under one workspace."""

    def __init__(self, ws: Path) -> None:
        self.ws = ws

    def create(self) -> None:
        """Make the top-level directories (mode 0700); existing ones are kept."""
        for name in TOP_DIRECTORIES:
            (self.ws / name).mkdir(mode=DIRECTORY_MODE, parents=True, exist_ok=True)

    def campaigns(self) -> Path:
        return self.ws / "campaigns"

    def campaign_dir(self, c: str) -> Path:
        return self.ws / "campaigns" / c

    def ledger(self, c: str) -> Path:
        return self.campaign_dir(c) / "events.jsonl"

    def contract(self, c: str) -> Path:
        return self.campaign_dir(c) / "contract.yaml"

    def resolved(self, c: str) -> Path:
        return self.campaign_dir(c) / "resolved.json"

    def evidence_dir(self, c: str, ev: str) -> Path:
        return self.campaign_dir(c) / "evidence" / ev

    def attempt_dir(self, c: str, at: str) -> Path:
        return self.campaign_dir(c) / "attempts" / at

    def artifact(self, c: str, digest: str) -> Path:
        return self.campaign_dir(c) / "artifacts" / digest

    def worker_worktree(self, c: str, branch: str) -> Path:
        return self.ws / "worktrees" / c / branch

    def eval_worktree(self, c: str, ev: str) -> Path:
        return self.ws / "worktrees" / c / f"eval-{ev}"

    def retro_profile(self, name: str) -> Path:
        return self.ws / "retro" / "profiles" / f"{name}.yaml"

    def revision_dir(self, rev: str) -> Path:
        return self.ws / "retro" / "revisions" / rev

    def retro_ledger(self, name: str) -> Path:
        return self.ws / "retro" / "ledgers" / name / "events.jsonl"

    def timing_lock(self, k: int) -> Path:
        return self.ws / "locks" / f"timing-{k}.lock"


def check_task_id(task_id: str) -> None:
    if not isinstance(task_id, str) or TASK_ID.fullmatch(task_id) is None:
        raise ConfigError(
            "contract_invalid",
            f"task_id {task_id!r} must match {TASK_ID.pattern}",
            {"field": "task_id", "problem": "pattern"},
        )


def allocate_campaign_id(layout: Layout, task_id: str, now: datetime) -> str:
    """`<task_id>-<YYYYMMDD>-<NNN>`, claimed by creating its directory; the next number on a clash."""
    check_task_id(task_id)
    layout.create()
    day = now.astimezone(UTC).strftime("%Y%m%d")
    number = 1
    while True:
        campaign = f"{task_id}-{day}-{number:03d}"
        try:
            os.mkdir(layout.campaign_dir(campaign), DIRECTORY_MODE)
        except FileExistsError:
            number += 1
            continue
        return campaign


def _inside(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def refuse_inside_target(ws: Path, repo: Path) -> None:
    """Refuse a workspace whose real path is inside the repository's toplevel or one of its worktrees."""
    from autoresearch_git import worktree_paths

    real = Path(os.path.realpath(ws))
    for root in worktree_paths(repo):
        if _inside(real, Path(os.path.realpath(root))):
            raise RefusedError(
                "workspace_inside_target",
                f"workspace {ws} is inside {root}, a working tree of the target repository",
                {"workspace": str(ws), "worktree": str(root)},
            )

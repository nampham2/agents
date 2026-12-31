"""Every git call the coordinator makes (catalogue entry T06; T05 lands the read-only subset).

Each call runs `git -c core.hooksPath=/dev/null -c core.fsmonitor=false -C <dir>` with
`GIT_TERMINAL_PROMPT=0` and `LC_ALL=C`, and reads PATH when it runs, not at import.
"""

import os
import subprocess
from pathlib import Path

from autoresearch_errors import ExternalError

SAFE_CONFIG = ("-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false")


def _environment(extra: dict[str, str] | None) -> dict[str, str]:
    return {**os.environ, "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C", **(extra or {})}


def git_bytes(cwd: Path, *args: str, check: bool = True, env: dict[str, str] | None = None) -> bytes:
    """Stdout of one git command as bytes; a failure raises `git_failed` unless `check` is False."""
    try:
        completed = subprocess.run(
            ["git", *SAFE_CONFIG, "-C", str(cwd), *args],
            capture_output=True,
            env=_environment(env),
            check=False,
        )
    except OSError as error:
        raise ExternalError("git_failed", f"git could not start: {error}", {"args": list(args)}) from None
    if check and completed.returncode != 0:
        stderr = completed.stderr.decode("utf-8", "replace").strip()
        raise ExternalError(
            "git_failed",
            f"git {' '.join(args)} failed: {stderr}",
            {"args": list(args), "exit_code": completed.returncode, "stderr": stderr},
        )
    return completed.stdout


def git(cwd: Path, *args: str, check: bool = True, env: dict[str, str] | None = None) -> str:
    """Stdout of one git command as text without its trailing newline."""
    return git_bytes(cwd, *args, check=check, env=env).decode("utf-8", "replace").rstrip("\n")


def rev_parse_commit(repo: Path, rev: str) -> str:
    """The full commit id `rev` names; `git_failed` when it names no commit."""
    return git(repo, "rev-parse", "--verify", "--quiet", "--end-of-options", f"{rev}^{{commit}}")


def toplevel(cwd: Path) -> Path:
    return Path(git(cwd, "rev-parse", "--show-toplevel"))


def show_blob(repo: Path, commit: str, path: str) -> tuple[bytes, str]:
    """The bytes and blob id of `path` at `commit`; `git_failed` when it is absent there."""
    blob = git(repo, "rev-parse", "--verify", "--quiet", f"{commit}:{path}")
    return git_bytes(repo, "cat-file", "blob", blob), blob


def blob_ids(repo: Path, commit: str, paths: list[str]) -> dict[str, str]:
    """`{path: blob id}` of every file under `paths` at `commit`."""
    listing = git_bytes(repo, "ls-tree", "-r", "-z", "--full-tree", commit, "--", *paths)
    result: dict[str, str] = {}
    for entry in listing.decode("utf-8", "replace").split("\0"):
        if entry:
            meta, name = entry.split("\t", 1)
            result[name] = meta.split()[2]
    return result


def worktree_paths(repo: Path) -> list[Path]:
    """Every registered worktree of the repository, the main one first."""
    listing = git_bytes(repo, "worktree", "list", "--porcelain", "-z").decode("utf-8", "replace")
    return [Path(field.removeprefix("worktree ")) for field in listing.split("\0") if field.startswith("worktree ")]


def is_dirty(path: Path) -> bool:
    return git(path, "status", "--porcelain", "--untracked-files=normal") != ""

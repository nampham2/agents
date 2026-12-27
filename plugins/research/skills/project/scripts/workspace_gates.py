"""The gate profile: discover, approve, run, scan, waive and the finish check.

A gated project cannot finish a code task without a passing run of the commands the user approved. Everything
that touches the target repository runs with the repository's absolute path as its working directory, taken from
the project's recorded `target` worktree, never from `working_directory`, which may be the main checkout.
"""

from __future__ import annotations

import ast
import configparser
import copy
import hashlib
import importlib.util
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import tomllib
import xml.etree.ElementTree as ElementTree
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any, NamedTuple

import workspace_observe as observe
from workspace_documents import append_record
from workspace_fields import GATE_NO_REPOSITORY, GATE_REQUIRED_KINDS, GATE_WAIVER_KINDS
from workspace_journal import list_input, object_input, schema_input, string_input
from workspace_lib import (
    GATE_COMMAND_FIELDS,
    SPANNING_WORKTREE_REMEDY,
    TERMINAL_TASK_STATUSES,
    DirectoryLock,
    ValidationReport,
    WorkspaceError,
    _validate_gate_commands,
    atomic_write_json,
    delivery_rules,
    is_code_task,
    load_json,
    now_iso,
    record_evidence_result,
    recorded_root_paths,
    task_worktree_span,
)
from workspace_optin import STANDING_PREFIX, PreRule
from workspace_selection import Change, select
from workspace_session import _load_state

GIT_TIMEOUT = 120


def _merge_needs_full_run(project: Path, state: dict[str, Any], request: dict[str, Any]) -> dict[str, Any]:
    """R-GATE3: a merge record needs a passing `full` gate run on the current tree (policy 7 or later)."""
    if request.get("operation") == "merge" and request.get("merge_state") == "merged":
        errors = full_run_errors(project, state)
        if errors:
            raise WorkspaceError(" | ".join(errors))
    return request


STANDING_WAIVER = (
    "a standing confirmation can only waive no-repository; waiving any other check needs the user's words"
)


def _is_standing(request: dict[str, Any]) -> bool:
    confirmation = request.get("confirmation")
    source = confirmation.get("source") if isinstance(confirmation, dict) else None
    return isinstance(source, str) and source.startswith(STANDING_PREFIX)


def _standing_waiver(project: Path, state: dict[str, Any], request: dict[str, Any]) -> dict[str, Any]:
    """R-GATE5: under standing consent a `gates waive` may waive only `no-repository`, never a check."""
    if request.get("operation") != "waive" or not _is_standing(request):
        return request
    kinds = request.get("kinds")
    if isinstance(kinds, list) and any(item != GATE_NO_REPOSITORY for item in kinds):
        raise WorkspaceError(STANDING_WAIVER)
    return request


STANDING_COMMANDS = (
    "a standing confirmation can only approve a command that is one the repository discovery lists for its "
    "kind, or the command already approved under its id, plus only quiet or verbose switches, -x, coverage "
    "options and existing repository paths; any other command needs the user's words"
)
STANDING_REMOVAL = (
    "a standing confirmation cannot remove an approved command without approving a replacement of its kind that "
    "passes the same check; removing a command needs the user's words"
)
# The only arguments an approved argv may add to its base: they cannot make a gate pass without running its check.
SAFE_SWITCHES = frozenset({"-q", "-qq", "-v", "-vv", "-x"})
STANDING_DISCOVERY = (
    "approval-invalid: the repository discovery could not be read ({error}); read the project again and send "
    "the approval again"
)
# The kinds whose path argument adds to what runs; a path after a tests command can narrow it to one file.
PATH_KINDS = frozenset({"lint", "types", "format"})


def _weak_item(item: str) -> bool:
    """Whether one argument is a weakening option: a long one by name, as `name=value` or as an abbreviation that
    argparse would expand (a proper prefix of one, unless it is an allowed name), or a short option by its first two
    characters, so a value attached to it (`-kexpr`, `-pno:cov`) is caught as well."""
    name = item.split("=", 1)[0]
    if not name.startswith("--"):
        return item[:2] in WEAKENING_OPTIONS
    if name in WEAKENING_OPTIONS:
        return True
    return len(name) > 2 and name not in ABBREVIABLE_OK and any(option.startswith(name) for option in LONG_WEAKENING)


def _weakened(argv: list[str]) -> "str | None":
    """The first argument of the tool (after any launcher) that is a weakening option, else None."""
    return next((item for item in _program(argv)[1:] if _weak_item(item)), None)


def _inside(repo: Path, text: str) -> "Path | None":
    """The existing path `text` names under `repo`, or None when it is missing, uses `..` or resolves outside."""
    if ".." in PurePosixPath(text).parts:
        return None
    try:
        target = (repo / text).resolve(strict=True)
        target.relative_to(repo.resolve())
    except (OSError, ValueError, RuntimeError):
        return None
    return target


def _extra_ok(repo: Path, item: str, paths: bool) -> bool:
    """Whether one argument beyond the base of a standing approval is allowed: a quiet, verbose or stop-first
    switch, a coverage option the gate run does not forbid, or, when `paths` is true, a path inside the repository."""
    if not item:
        return False
    if item in SAFE_SWITCHES:
        return True
    if item.startswith("--cov="):
        target = _inside(repo, item.removeprefix("--cov="))
        return target is not None and target.is_dir()
    if item.startswith("--cov-report="):
        return item != "--cov-report=" and not any(flag in item for flag in WEAKENING_FLAGS)
    return paths and not item.startswith("-") and _inside(repo, item) is not None


def _ends_in_path(repo: Path, base: list[str]) -> bool:
    """Whether the tool's own arguments in `base` end in a path that exists in the repository: such a base already
    names what it runs, so another path adds to it."""
    program = _program(base)
    return len(program) > 1 and not program[-1].startswith("-") and _inside(repo, program[-1]) is not None


def _bad_extra(repo: Path, kind: object, base: list[str], extras: list[str]) -> "str | None":
    """The first argument of `extras` that a standing approval may not add to `base`, else None. A path is allowed
    after a lint, types or format command, or after a base that already ends in a path, never after a bare tests
    command, where it would select what runs."""
    paths = kind in PATH_KINDS or _ends_in_path(repo, base)
    return next((item for item in extras if not _extra_ok(repo, item, paths)), None)


def _refusal_cause(
    command: object, candidates: "list[dict[str, Any]]", stored: "list[dict[str, Any]]", repo: Path
) -> "str | None":
    """Why a command to approve is not a base argv plus allowed extras, or None when it is. A base is the argv of a
    discovered candidate of its kind, or of the command already approved under its id. A malformed command is left
    to the usual refusals."""
    if not isinstance(command, dict) or not isinstance(command.get("argv"), list):
        return None
    argv = command["argv"]
    if not all(isinstance(item, str) for item in argv):
        return "an argument is not text"
    weak = _weakened(argv)
    if weak is not None:
        return f"{weak} weakens the check"
    kind, identity = command.get("kind"), command.get("id")
    bases = [item["argv"] for item in candidates if item["kind"] == kind]
    bases += [item["argv"] for item in stored if item.get("id") == identity and item.get("kind") == kind]
    matching = [base for base in bases if isinstance(base, list) and base and argv[: len(base)] == base]
    if not matching:
        return "the command is no discovered or approved command of its kind"
    bad = [_bad_extra(repo, kind, base, argv[len(base) :]) for base in matching]
    return None if None in bad else f"{bad[0]!r} is not an allowed extra of this command"


def _stored_commands(state: dict[str, Any]) -> "list[dict[str, Any]]":
    """The commands stored under `gates`, whatever the shape of the stored value: only objects count."""
    gates = state.get("gates")
    stored = gates.get("commands") if isinstance(gates, dict) else None
    return [item for item in stored if isinstance(item, dict)] if isinstance(stored, list) else []


def _standing_commands(project: Path, state: dict[str, Any], request: dict[str, Any]) -> dict[str, Any]:
    """R-GATE6: under standing consent a `gates approve` cannot mask a gate (`true`, `--exit-zero`, `-k nothing`).

    Each approved argv must be a base (a discovered candidate of its kind, or the argv already approved under its
    id) plus only the extras of `_extra_ok`; this holds for a `remove` call's replacements too. A removal needs a
    replacement of its kind in the same call (R-GATE8). It guards an agent that does not edit the repository: one
    that does can still edit the tool it runs.
    """
    commands = request.get("commands")
    repo = target_repository(state)
    # Approval needs a target repository, so with none the usual `gates-no-repository` refusal comes first.
    if request.get("operation") != "approve" or not _is_standing(request) or repo is None:
        return request
    if isinstance(commands, list):
        stored = _stored_commands(state)
        causes: list[str | None] = []
        for command in commands:
            name = command.get("worktree") if isinstance(command, dict) else None
            owner = _recorded_worktree(state, name) if name else None
            if name and owner is None:
                causes.append(None)  # an unknown worktree name is refused by `_approve` with its own message
                continue
            candidate_repo = Path(owner["path"]) if owner is not None else repo
            candidates = _discovery(candidate_repo)["candidates"]
            causes.append(_refusal_cause(command, candidates, stored, candidate_repo))
        refused = [cause for cause in causes if cause is not None]
        if refused:
            raise WorkspaceError(f"{STANDING_COMMANDS}; refused: {refused[0]}")
    if _removal_unreplaced(state, request):
        raise WorkspaceError(STANDING_REMOVAL)
    return request


def _removal_unreplaced(state: dict[str, Any], request: dict[str, Any]) -> bool:
    """R-GATE8: whether a `remove` names a stored command whose kind no command of the same call replaces. An
    unknown id or a `remove` of the wrong shape is left to the usual refusals."""
    remove, commands = request.get("remove"), request.get("commands")
    if not isinstance(remove, list):
        return False
    replaced = (
        {item.get("kind") for item in commands if isinstance(item, dict)} if isinstance(commands, list) else set()
    )
    kinds = {item["id"]: item.get("kind") for item in _stored_commands(state) if isinstance(item.get("id"), str)}
    return any(kinds[item] not in replaced for item in remove if isinstance(item, str) and item in kinds)


# The gate rules of other actions (the `worktree` merge record's full-run rule), run before the operation on the
# locked state (the standing and merge rules). `workspace_workflows` composes this table into its own.
GATE_PRE_RULES: dict[str, tuple[PreRule, ...]] = {
    "worktree": (_merge_needs_full_run,),
    "gates": (_standing_waiver, _standing_commands),
}
# The policy from which a passing `full` run is demanded before a merge record and before the project closes.
FULL_RUN_POLICY = 7
SCOPES = observe.SCOPES
# The diff-coverage note of a run that selected tests: coverage is measured only after a `full` run.
CHANGED_NOT_MEASURED = "not measured: changed scope"
# Config of every Git call: the same text whatever the user's config and attributes say. `diff.noprefix` and
# `diff.mnemonicPrefix` change the header paths; an attributes file can mark a path `-diff`.
GIT_CONFIG = (
    "-c",
    "core.quotepath=off",
    "-c",
    "diff.noprefix=false",
    "-c",
    "diff.mnemonicPrefix=false",
    "-c",
    f"core.attributesFile={os.devnull}",
)
# Options of every diff the gates parse. `--text` ignores attributes (also `.git/info/attributes`, which no config
# can switch off), so `-diff` and `binary` cannot hide a file; the prefixes are fixed; `diff.relative` is overridden;
# `--inter-hunk-context=0` keeps a user's `diff.interHunkContext` from fusing `-U0` hunks and adding context lines;
# `--ignore-submodules=none` keeps `diff.ignoreSubmodules` and `submodule.<name>.ignore` from hiding a changed commit.
DIFF_OPTIONS = (
    "--text",
    "--no-ext-diff",
    "--no-textconv",
    "--no-color",
    "--no-relative",
    "--src-prefix=a/",
    "--dst-prefix=b/",
    "--inter-hunk-context=0",
    "--ignore-submodules=none",
)
PATH_CHUNK = 200
# A changed file larger than this (either side) is never given to a text diff: a binary of any size would be read,
# decoded and held in memory. A Python or config file over it is a finding, since it cannot be scanned.
MAX_DIFF_BYTES = 8 * 1024 * 1024
GITLINK_MODE = "160000"


def _null_oid(oid: str) -> str:
    """The all-zero id of the same width as `oid`: 40 digits in a sha1 repository, 64 in a sha256 one."""
    return "0" * len(oid)


def _git_bytes(
    repo: Path,
    *arguments: str,
    environment: "dict[str, str] | None" = None,
    stdin: "bytes | None" = None,
) -> bytes:
    """One Git query in `repo`; `environment` adds variables, as a snapshot's private index and object store do.

    The `GIT_*` variables of the caller are dropped (a hook's `GIT_DIR` or a `GIT_WORK_TREE` would point Git at
    another repository) except `GIT_CONFIG_*`: a sandbox or CI may supply `safe.directory` or a global config file
    that way, and Git refuses the repository without it. The two set here and `environment` reach Git as well.
    """
    inherited = {
        key: value for key, value in os.environ.items() if not key.startswith("GIT_") or key.startswith("GIT_CONFIG_")
    }
    full = {**inherited, "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0", **(environment or {})}
    try:
        done = subprocess.run(
            ["git", *GIT_CONFIG, "-C", str(repo), *arguments],
            capture_output=True,
            input=stdin,
            env=full,
            timeout=GIT_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise WorkspaceError(f"gates-no-repository: git could not run in {repo}: {error}") from error
    if done.returncode:
        detail = done.stderr.decode("utf-8", "replace").strip().splitlines()
        raise WorkspaceError(f"git {arguments[0]} failed in {repo}: {detail[-1] if detail else done.returncode}")
    return done.stdout


def _git(repo: Path, *arguments: str) -> str:
    return _git_bytes(repo, *arguments).decode("utf-8", "replace").strip()


@contextmanager
def _snapshot(repo: Path, base_commit: str) -> Iterator[dict[str, str]]:
    """The environment of a private snapshot: an index holding the working tree, built from the base tree.

    Reading the repository through its own index is unsafe twice over. A plain `git diff` refreshes stale stat data
    in the real index even with optional locks off. And Git trusts a file whose size and mtime second match its
    index entry, so a quick edit of the same size can read as unchanged (a copy of the index loses Git's racy-clean
    protection). A snapshot starts from `read-tree <base>`, which has no stat data, and `add -A` then hashes every
    file, ignored paths excepted, so what a query sees is exactly the content. The snapshot writes blobs to a
    temporary object directory that reads the real one as an alternate, so the real index, the real object store
    and the working tree are never written.
    """
    try:
        scratch = tempfile.mkdtemp(prefix="gates-snapshot-")
    except OSError as error:
        raise WorkspaceError(f"gates-snapshot: the snapshot directory could not be created: {error}") from error
    try:
        objects = Path(scratch) / "objects"
        try:
            objects.mkdir()
        except OSError as error:
            raise WorkspaceError(f"gates-snapshot: the snapshot directory could not be written: {error}") from error
        common = Path(_git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir"))
        environment = {
            "GIT_INDEX_FILE": str(Path(scratch) / "index"),
            "GIT_OBJECT_DIRECTORY": str(objects),
            "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(common / "objects"),
        }
        _git_bytes(repo, "read-tree", base_commit, environment=environment)
        _reconcile_gitlinks(repo, environment)
        _git_bytes(repo, "add", "-A", "--", ".", environment=environment)
        _add_forced(repo, base_commit, environment)
        yield environment
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def _index_gitlinks(listing: bytes) -> list[bytes]:
    """The paths of the mode 160000 entries of a `git ls-files -s -z` listing."""
    found = []
    for entry in listing.split(b"\0"):
        meta, _, raw_path = entry.partition(b"\t")
        if meta.startswith(GITLINK_MODE.encode()):
            found.append(raw_path)
    return found


def _drop_from_snapshot(repo: Path, environment: dict[str, str], paths: list[bytes]) -> None:
    if paths:
        _git_bytes(
            repo,
            "update-index",
            "--force-remove",
            "-z",
            "--stdin",
            environment=environment,
            stdin=b"\0".join(paths) + b"\0",
        )


def _reconcile_gitlinks(repo: Path, environment: dict[str, str]) -> None:
    """Make `add -A` see a gitlink where the working tree has one, and files where it has files.

    `add -A` follows the snapshot index (the base tree). A base gitlink whose path is now a plain directory holding
    files would swallow those files, so it is removed. A nested repository (the real index holds its gitlink) over
    base files would be read file by file, so those files are removed and `add -A` records the gitlink. A missing
    path is left to `add -A`, and an empty directory stays a gitlink (a submodule that is not checked out).
    """
    snapshot = _git_bytes(repo, "ls-files", "-s", "-z", environment=environment)
    inlined = []
    for raw_path in _index_gitlinks(snapshot):
        path = repo / raw_path.decode("utf-8", "surrogateescape")
        if path.is_dir() and not os.path.lexists(path / ".git") and any(path.iterdir()):
            inlined.append(raw_path)
    _drop_from_snapshot(repo, environment, inlined)
    nested = [
        raw_path
        for raw_path in _index_gitlinks(_git_bytes(repo, "ls-files", "-s", "-z"))
        if os.path.lexists(repo / raw_path.decode("utf-8", "surrogateescape") / ".git")
    ]
    names = [entry.partition(b"\t")[2] for entry in snapshot.split(b"\0") if entry]
    under = [name for name in names if any(name.startswith(item + b"/") for item in nested)]
    _drop_from_snapshot(repo, environment, under)


def _add_forced(repo: Path, base_commit: str, environment: dict[str, str]) -> None:
    """Add what `add -A` skips because it is ignored: files committed or staged since the base (`add -f`).

    The paths come from the real repository (base to HEAD, and base to its index). Nothing is written to the real
    index or object store.
    """
    names: set[bytes] = set()
    for arguments in (("HEAD",), ("--cached",)):
        out = _git_bytes(repo, "diff", "--name-only", "-z", "--no-renames", *arguments, base_commit, "--")
        names.update(item for item in out.split(b"\0") if item)
    # A deletion is already in the snapshot (the base tree holds the path); only a file still on disk needs adding.
    ordered = sorted(
        name for name in (item.decode("utf-8", "surrogateescape") for item in names) if os.path.lexists(repo / name)
    )
    literal = {**environment, "GIT_LITERAL_PATHSPECS": "1"}
    for start in range(0, len(ordered), PATH_CHUNK):
        _git_bytes(repo, "add", "-A", "-f", "--", *ordered[start : start + PATH_CHUNK], environment=literal)


def _head_of_root(repo: Path) -> str:
    """The commit of `repo` when one Git call shows all three checks of `current_head` pass; else an empty string.

    One `rev-parse` asks for the Git directory, the top level and the commit. It succeeds only if each query would
    have succeeded alone, so a success is the answer of the three checks below it. Anything else (a refusal, a
    subdirectory, a path that holds a newline, so that the output is not three lines) is left to those checks, which
    then raise their own messages.
    """
    try:
        answers = _git(repo, "rev-parse", "--git-dir", "--show-toplevel", "HEAD^{commit}").split("\n")
    except WorkspaceError:
        return ""
    if len(answers) != 3 or not _same_directory(Path(answers[1].strip()), repo):
        return ""
    return answers[2]


def current_head(repo: Path) -> str:
    """The commit `repo` is at. An unborn repository and a directory that is no repository are refused."""
    head = _head_of_root(repo)
    if head:
        return head
    try:
        _git(repo, "rev-parse", "--git-dir")
    except WorkspaceError as error:
        raise WorkspaceError(f"gates-no-repository: {repo} is not a Git repository ({error})") from error
    top = _toplevel_problem(repo)
    if top:
        raise WorkspaceError(top)
    try:
        return _git(repo, "rev-parse", "--verify", "HEAD^{commit}")
    except WorkspaceError as error:
        raise WorkspaceError(
            f"gates-no-commit: {repo} has no commit yet; make an initial commit first, then approve the gates"
        ) from error


def _toplevel_problem(repo: Path) -> str:
    """Why `repo` is not the root of its repository (a subdirectory), or an empty string.

    Git reports paths from the repository root, and the snapshot would cover only part of the tree, so a target
    inside a repository is refused: record the repository root as the target instead.
    """
    try:
        top = Path(_git(repo, "rev-parse", "--show-toplevel"))
    except WorkspaceError:
        return ""  # not a repository, or a bare one: the other checks name that
    if not _same_directory(top, repo):
        return (
            f"gates-subdirectory: the target {repo} is inside the repository {top}; the gates read the whole "
            "repository, so record the repository root as the target"
        )
    return ""


def _same_directory(first: Path, second: Path) -> bool:
    """Whether two paths name one directory: a symlink, a trailing slash or a case-insensitive spelling is no change."""
    try:
        return os.path.samefile(first, second)
    except OSError:
        return first.resolve() == second.resolve()


def head_tree(repo: Path, base_commit: str) -> str:
    """A sha256 over the whole change since `base_commit`, committed or not, untracked files included.

    The text is `git diff --cached --raw` of the snapshot against the base: every path that differs, with both modes
    and both full object ids. An object id is a hash of the content, so the text follows every edit, and Git never
    reads the content of a large binary file to print it. Ignored paths are left out; untracked and unignored ones
    (`.coverage`, caches) are part of the tree and stay stable between a run and the finish that checks it.
    """
    with _snapshot(repo, base_commit) as environment:
        text = _git_bytes(
            repo,
            "diff",
            "--cached",
            "--raw",
            "-z",
            "--no-abbrev",
            "--no-renames",
            *(item for item in DIFF_OPTIONS if item != "--text"),
            base_commit,
            "--",
            environment=environment,
        )
    return hashlib.sha256(text).hexdigest()


# --- the target repository -----------------------------------------------------------------------------------


def target_repository(state: dict[str, Any]) -> "Path | None":
    """The repository the gates run in: the recorded `target` worktree, or None when there is none to gate.

    `working_directory` is not used: it may be the main checkout while the work happens in a worktree. A target
    entry of kind `none` (a target that is not a repository) and a project with no target entry both give None.
    """
    for entry in state.get("worktrees", []):
        if isinstance(entry, dict) and entry.get("role") == "target" and entry.get("status") != "removed":
            if entry.get("kind") == "none" or not isinstance(entry.get("path"), str):
                return None
            return Path(entry["path"])
    return None


def _worktree_candidates(state: dict[str, Any]) -> list[dict[str, Any]]:
    """The recorded repository worktrees that could be gated: not removed, not `none`, with a directory on disk."""
    entries = state.get("worktrees")
    return [
        entry
        for entry in (entries if isinstance(entries, list) else [])
        if isinstance(entry, dict)
        and entry.get("repository")
        and entry.get("kind") != "none"
        and entry.get("status") != "removed"
        and isinstance(entry.get("path"), str)
        and Path(entry["path"]).is_dir()
    ]


def _missing_target(state: dict[str, Any]) -> "str | None":
    """The path of a recorded repository `target` worktree that is not removed and whose directory is gone."""
    entries = state.get("worktrees")
    for entry in entries if isinstance(entries, list) else []:
        if (
            isinstance(entry, dict)
            and entry.get("role") == "target"
            and entry.get("repository")
            and entry.get("kind") != "none"
            and entry.get("status") != "removed"
            and isinstance(entry.get("path"), str)
            and not Path(entry["path"]).is_dir()
        ):
            return entry["path"]
    return None


def _has_commit(repository: str, commit: str) -> bool:
    try:
        _git(Path(repository), "cat-file", "-e", f"{commit}^{{commit}}")
    except WorkspaceError:
        return False
    return True


def _working_prefix(state: dict[str, Any], found: list[dict[str, Any]]) -> "PurePosixPath | None":
    """The working directory relative to the recorded worktree it lies in; None when it lies in none of them."""
    for entry in found:
        try:
            return PurePosixPath(Path(state["working_directory"]).relative_to(entry["path"]).as_posix())
        except (KeyError, TypeError, ValueError):
            continue
    return None


def _wanted_paths(
    entry: dict[str, Any],
    prefix: "PurePosixPath | None",
    task: dict[str, Any],
    named_roots: "dict[str, str]",
    *,
    required_only: bool = True,
) -> list[str]:
    """The outputs of `task` that belong to `entry`, as paths relative to that worktree's root.

    A `target` output resolves under the working directory, so it carries that directory's prefix inside the
    worktree. An output under a recorded name belongs to the entry the name records, whatever the working
    directory is, and needs no prefix: a working directory outside every recorded worktree is normal. Only a
    required output is judged by `_holds_outputs`; the task's whole write scope is read with `required_only=False`.
    """
    wanted: list[str] = []
    outputs = task.get("outputs")
    for item in outputs if isinstance(outputs, list) else []:
        if not (isinstance(item, dict) and isinstance(item.get("path"), str)):
            continue
        if required_only and item.get("required") is not True:
            continue
        root = item.get("root")
        relative = item["path"].rstrip("/")
        if root == "target":
            if prefix is not None:
                wanted.append((prefix / relative).as_posix())
        elif isinstance(root, str) and named_roots.get(root) == entry.get("path"):
            wanted.append(PurePosixPath(relative).as_posix())
    return wanted


def _task_paths(state: dict[str, Any], task: dict[str, Any], repo: Path) -> list[str]:
    """The paths the task's write scope names in `repo`, relative to its root; empty when they do not resolve."""
    found = _worktree_candidates(state)
    entry = next((item for item in found if Path(item["path"]) == repo), None)
    if entry is None:
        return []
    prefix = _working_prefix(state, found)
    return _wanted_paths(entry, prefix, task, recorded_root_paths(state), required_only=False)


def _under_path(path: str, wanted: list[str]) -> bool:
    """Whether `path` is one of `wanted` or lies below one of them (a directory output holds its files)."""
    return any(path == item or path.startswith(f"{item}/") for item in wanted)


def _holds_outputs(
    entry: dict[str, Any],
    prefix: "PurePosixPath | None",
    task: dict[str, Any],
    base_commit: str,
    named_roots: "dict[str, str]",
) -> bool:
    """Whether the changes in the worktree touch a required output of `task` that belongs to it.

    Outputs resolve under `working_directory` while `changed_files` paths are relative to the worktree root, so
    each `target` output is prefixed with the working directory relative to its worktree; a working directory
    outside every recorded worktree matches no `target` output. A named-root output maps to the entry its name
    records. A path below a directory output matches that output.
    """
    wanted = _wanted_paths(entry, prefix, task, named_roots)
    if not wanted:
        return False
    changed = changed_files(Path(entry["path"]), base_commit)
    return any(_under_path(item.path, wanted) for item in changed)


def _refuse_spanning_task(state: dict[str, Any], task: dict[str, Any]) -> None:
    """Refuse a task whose required code outputs span two recorded worktrees, whatever has changed."""
    span = task_worktree_span(state, task)
    if len(span) > 1:
        paths = ", ".join(str(entry["path"]) for entry in span)
        raise WorkspaceError(
            f"gates-ambiguous-worktree: task {task.get('id')} spans worktrees {paths}; {SPANNING_WORKTREE_REMEDY}"
        )


def task_worktree(state: dict[str, Any], task: dict[str, Any], base_commit: str) -> "Path | None":
    """The recorded worktree `task` is gated in; None when no repository worktree is recorded.

    One candidate is used whatever its role. Several: drop those whose repository lacks the approved base, keep those
    whose changes touch the task's outputs, and settle what remains on the role `target`. No target entry among them
    is a refusal, raised as a `WorkspaceError` that carries the problem text. So is a recorded target whose directory
    is missing while another candidate exists: the remaining one is never gated in silently. A task whose required
    code outputs span two recorded worktrees is refused before any of that: one approval gates one repository.
    """
    found = _worktree_candidates(state)
    missing = _missing_target(state) if found else None
    if missing:
        raise WorkspaceError(
            f"gates-missing-worktree: the recorded target worktree {missing} is missing on disk. "
            "The missing entry is removed first; then restore it or record another target"
        )
    _refuse_spanning_task(state, task)
    # A task whose required code outputs resolve to one worktree of a repository that does not hold the
    # approved base is gated in that worktree; a multi-repository project approves per worktree.
    span = task_worktree_span(state, task)
    if (
        len(span) == 1
        and isinstance(span[0].get("repository"), str)
        and not _has_commit(span[0]["repository"], base_commit)
        and any(_has_commit(entry["repository"], base_commit) for entry in found)
    ):
        return Path(span[0]["path"])
    if len(found) < 2:
        return Path(found[0]["path"]) if found else None
    kept = [entry for entry in found if _has_commit(entry["repository"], base_commit)]
    names = ", ".join(entry["path"] for entry in found)
    if not kept:
        raise WorkspaceError(
            f"gates-no-base: none of the recorded worktrees ({names}) holds the approved base commit {base_commit}; "
            "approve the gates again in the worktree that holds the work"
        )
    if len(kept) == 1:
        return Path(kept[0]["path"])
    prefix = _working_prefix(state, found)
    named_roots = recorded_root_paths(state)
    try:
        holders = [entry for entry in kept if _holds_outputs(entry, prefix, task, base_commit, named_roots)]
    except WorkspaceError as error:
        raise WorkspaceError(f"gates-stale: the tree cannot be read ({error}); {REMEDY}") from error
    if len(holders) == 1:
        return Path(holders[0]["path"])
    pool = holders or kept
    targets = [entry for entry in pool if entry.get("role") == "target"]
    if targets:
        return Path(targets[0]["path"])
    paths = ", ".join(entry["path"] for entry in pool)
    raise WorkspaceError(
        f"gates-ambiguous-worktree: task {task.get('id')} could be gated in any of {paths} "
        "and none has role target; record the worktree that holds the work as the target"
    )


def _recorded_worktree(state: dict[str, Any], name: object) -> "dict[str, Any] | None":
    """The live recorded worktree entry named `name` with a directory on disk, or None."""
    if not isinstance(name, str) or not name:
        return None
    entries = state.get("worktrees")
    for entry in entries if isinstance(entries, list) else []:
        if (
            isinstance(entry, dict)
            and entry.get("name") == name
            and entry.get("kind") != "none"
            and entry.get("status") != "removed"
            and isinstance(entry.get("path"), str)
            and Path(entry["path"]).is_dir()
        ):
            return entry
    return None


def _task_repo_entry(state: dict[str, Any], repo: Path) -> "dict[str, Any] | None":
    entries = state.get("worktrees")
    for entry in entries if isinstance(entries, list) else []:
        if isinstance(entry, dict) and isinstance(entry.get("path"), str) and Path(entry["path"]) == repo:
            return entry
    return None


def _worktree_gate_context(
    state: dict[str, Any], gates: dict[str, Any], repo: Path
) -> "tuple[list[dict[str, Any]], str | None, list[dict[str, Any]], Path, str | None]":
    """(commands, base_commit, sources, hashed repository, problem) for the task's worktree.

    A worktree of the target repository (or of a project with no target worktree) uses the unbound
    approval. An additional worktree of another repository uses the commands bound to its name and the
    base commit and sources recorded under `gates.worktrees[name]`; with none it cannot be gated.
    """
    entry = _task_repo_entry(state, repo)
    hashed = target_repository(state) or repo
    if entry is None or not isinstance(entry.get("repository"), str) or _has_commit(
        entry["repository"], gates.get("base_commit") or ""
    ):
        # A worktree of the approved base's repository (the target, or a clone sharing its base) uses the
        # unbound approval; an additional repository worktree without that base needs its own.
        missing = missing_kinds(gates["commands"], gates["waiver"])
        if missing:
            return gates["commands"], gates.get("base_commit"), gates.get("sources", []), hashed, (
                f"gates-not-approved: no approved command or waiver for kind(s) {', '.join(missing)}; approve a "
                "command of each kind, or waive the kind with the user's words"
            )
        return gates["commands"], gates.get("base_commit"), gates.get("sources", []), hashed, None
    name = entry.get("name")
    if not isinstance(name, str) or not name:
        return [], None, [], repo, (
            f"gates-not-approved: worktree {repo} is an additional repository worktree with no name; "
            "record a name on it and approve commands bound to that worktree"
        )
    bound = [command for command in gates["commands"] if command.get("worktree") == name]
    record = (gates.get("worktrees") or {}).get(name)
    if not isinstance(record, dict) or not record.get("base_commit"):
        return [], None, [], repo, (
            f"gates-not-approved: no approved command or waiver for worktree {name}; approve commands "
            f"bound to that worktree (worktree {name!r}) and the user's words"
        )
    missing = missing_kinds(bound, gates.get("waiver"))
    if missing:
        return [], None, [], repo, (
            f"gates-not-approved: worktree {name} has no approved command or waiver for kind(s) "
            f"{', '.join(missing)}; approve a command of each kind bound to that worktree, or waive the kind"
        )
    return bound, record["base_commit"], record.get("sources", []), repo, None


def _effective_gates(state: dict[str, Any], gates: dict[str, Any], repo: Path) -> dict[str, Any]:
    """`gates` narrowed to the task's worktree, with that worktree's base commit and sources."""
    commands, base_commit, sources, _, _ = _worktree_gate_context(state, gates, repo)
    return {**gates, "commands": commands, "base_commit": base_commit, "sources": sources}


def _need_repository(state: dict[str, Any]) -> Path:
    repo = target_repository(state)
    if repo is None:
        raise WorkspaceError(
            "gates-no-repository: this project records no target repository, so it cannot be gated; "
            'the only way to finish its code tasks is `gates waive` with kinds ["no-repository"] and the user\'s words'
        )
    return repo


# --- discovery ------------------------------------------------------------------------------------------------

TEXT_SOURCES = ("AGENTS.md", "CLAUDE.md")
SHELL_MARKERS = ("|", "&&", "||", ";", ">", "<", "$(", "`", "$", "...", "<project", "\\")
WEAKENING_FLAGS = ("--no-cov", "--cov-branch", "--cov-report=json")
# Options that narrow, skip or switch off what a gate checks; no standing approval may carry one, base included.
# The coverage-off name is read from WEAKENING_FLAGS so that the name is written once.
WEAKENING_OPTIONS = frozenset(
    {"--exit-zero", "--exclude", "--extend-exclude", "--select", "--ignore", "--deselect", "-k", "-m"}
    | {"--collect-only", "--co", "-p", "-c", "-o", WEAKENING_FLAGS[0], "--cov-fail-under"}
    | {"--override-ini", "--config-file", "--config", "--isolated", "--ignore-glob", "--maxfail"}
    | {"--extend-ignore", "--per-file-ignores", "--ignore-missing-imports"}
)
LONG_WEAKENING = tuple(sorted(option for option in WEAKENING_OPTIONS if option.startswith("--")))
# Names a long option may be abbreviated to although they prefix a weakening one: they are coverage options.
ABBREVIABLE_OK = frozenset({"--cov", "--cov-report"})
RUN_LINE = re.compile(r"^(?P<indent>\s*)(?:-\s+)?(?:\w[\w-]*:\s+)*run:\s*(?P<rest>.*)$")
INLINE_COMMAND = re.compile(r"`([^`\n]+)`")
TOOL_KINDS = {
    "flake8": "lint",
    "pylint": "lint",
    "mypy": "types",
    "pyright": "types",
    "pytest": "tests",
    "py.test": "tests",
}
PYPROJECT_TABLES = (
    ("ruff", "lint", ["ruff", "check", "."]),
    ("ty", "types", ["ty", "check", "."]),
    ("mypy", "types", ["mypy", "."]),
    ("pytest", "tests", ["pytest", "-q"]),
)


# Launchers a documented command may run a tool behind: `<runner> run [options] <tool>`, `uvx <tool>`, `python -m`.
RUN_LAUNCHERS = frozenset({"uv", "poetry", "pipenv", "pdm", "hatch", "rye"})
PYTHON_NAME = re.compile(r"python[\d.]*")
# The launcher options that take their value as the next argument.
LAUNCHER_VALUE_OPTIONS = frozenset(
    {"--with", "--with-editable", "--with-requirements", "--python", "-p", "--project", "--directory", "--group"}
    | {"--extra", "--package", "--env-file", "--index-url", "--index", "--config-file", "--cache-dir"}
)


def _after_options(args: list[str]) -> list[str]:
    """`args` without its leading options, and the value of an option that takes one."""
    index = 0
    while index < len(args) and args[index].startswith("-"):
        index += 2 if args[index] in LAUNCHER_VALUE_OPTIONS else 1
    return args[index:]


def _program(argv: list[str]) -> list[str]:
    """The command a launcher runs: `argv` with `uv run [options]`, `uvx [options]` and `python -m` peeled off, so
    its first element is the tool. A tool named anywhere else in a command (`echo ruff`) is not the program."""
    args = list(argv)
    while args:
        name = os.path.basename(args[0])
        if name in RUN_LAUNCHERS and args[1:2] == ["run"]:
            args = _after_options(args[2:])
        elif name == "uvx":
            args = _after_options(args[1:])
        elif PYTHON_NAME.fullmatch(name) and args[1:2] == ["-m"]:
            args = args[2:]
        else:
            break
    return args


def classify_command(argv: list[str]) -> "str | None":
    """The gate kind of a command line, or None when it does not run a check this profile runs: the tool must be
    the program (or sit behind a launcher), not a word elsewhere on the line."""
    program = _program(argv)
    if not program:
        return None
    name, rest = os.path.basename(program[0]), program[1:]
    if name == "ruff":
        if "check" in rest:
            return None if "--fix" in rest else "lint"
        if "format" in rest:
            return "format" if "--check" in rest or "--diff" in rest else None
        return None
    if name == "ty":
        return "types" if "check" in rest else None
    return TOOL_KINDS.get(name)


def _split(text: str) -> "list[str] | None":
    """The argv of one documented command line, or None when it is not a plain one."""
    text = re.sub(r"\s#.*$", "", text.strip().removeprefix("$ ").strip())
    if not text or any(marker in text for marker in SHELL_MARKERS):
        return None
    try:
        return shlex.split(text)
    except ValueError:
        return None


def _lines_of_commands(text: str) -> "list[tuple[int, str]]":
    """Command-like lines of a Markdown file: fenced lines and inline code spans, with their line numbers."""
    found: list[tuple[int, str]] = []
    fenced = False
    for number, line in enumerate(text.splitlines(), 1):
        if line.lstrip().startswith("```"):
            fenced = not fenced
        elif fenced:
            found.append((number, line))
        else:
            found.extend((number, match.group(1)) for match in INLINE_COMMAND.finditer(line))
    return found


def _workflow_lines(text: str) -> "list[tuple[int, str]]":
    """The `run:` command lines of a CI workflow, single-line and block-scalar forms."""
    found: list[tuple[int, str]] = []
    lines = text.splitlines()
    index = 0
    while index < len(lines):
        match = RUN_LINE.match(lines[index])
        index += 1
        if match is None:
            continue
        rest = match.group("rest").strip()
        if rest[:1] in ("|", ">"):
            indent = len(match.group("indent"))
            while index < len(lines) and (
                not lines[index].strip() or len(lines[index]) - len(lines[index].lstrip()) > indent
            ):
                found.append((index + 1, lines[index]))
                index += 1
        elif rest:
            found.append((index, rest))
    return found


def _usable(argv: "list[str] | None") -> bool:
    return bool(argv) and not any(flag in " ".join(argv or []) for flag in WEAKENING_FLAGS)


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _candidates_in(repo: Path, relative: str, lines: "list[tuple[int, str]]") -> "list[dict[str, Any]]":
    found = []
    for number, text in lines:
        argv = _split(text)
        kind = classify_command(argv) if _usable(argv) and argv else None
        if kind is not None and argv is not None:
            found.append({"kind": kind, "argv": argv, "source": relative, "line": number})
    del repo
    return found


def _pyproject_candidates(repo: Path) -> "list[dict[str, Any]]":
    path = repo / "pyproject.toml"
    if not path.is_file():
        return []
    try:
        tools = tomllib.loads(path.read_text(encoding="utf-8")).get("tool", {})
    except (OSError, ValueError):
        return []
    if not isinstance(tools, dict):
        return []
    return [
        {"kind": kind, "argv": list(argv), "source": "pyproject.toml", "line": 0}
        for table, kind, argv in PYPROJECT_TABLES
        if table in tools
    ]


def discover_in(repo: Path) -> dict[str, Any]:
    """Candidate commands and the source files they came from, read from `repo`; nothing is written. A file that
    cannot be read gives no candidate and a `findings` entry, not an exception."""
    try:
        return _discover(repo)
    except OSError as error:
        return {"candidates": [], "sources": [], "findings": [STANDING_DISCOVERY.format(error=error)]}


def _discovery(repo: Path) -> dict[str, Any]:
    """`discover_in` for an approval: a discovery with a finding is a refusal, so no approval records sources it
    could not read."""
    found = discover_in(repo)
    if found.get("findings"):
        raise WorkspaceError(found["findings"][0])
    return found


def _discover(repo: Path) -> dict[str, Any]:
    candidates: list[dict[str, Any]] = []
    sources: list[dict[str, str]] = []
    files = [(name, _lines_of_commands) for name in TEXT_SOURCES]
    workflows = (
        sorted((repo / ".github" / "workflows").glob("*.y*ml")) if (repo / ".github" / "workflows").is_dir() else []
    )
    files += [(str(path.relative_to(repo)), _workflow_lines) for path in workflows]
    for relative, reader in files:
        path = repo / relative
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        found = _candidates_in(repo, relative, reader(text))
        if found:
            candidates.extend(found)
            sources.append({"path": relative, "sha256": _file_sha256(path)})
    # A configured tool is a fallback for a kind no document names; it has no source hash to go stale.
    covered = {item["kind"] for item in candidates}
    candidates.extend(item for item in _pyproject_candidates(repo) if item["kind"] not in covered)
    unique: list[dict[str, Any]] = []
    counts: dict[str, int] = {}
    for item in candidates:
        if any(item["argv"] == other["argv"] for other in unique):
            continue
        counts[item["kind"]] = counts.get(item["kind"], 0) + 1
        unique.append(
            {"id": item["kind"] if counts[item["kind"]] == 1 else f"{item['kind']}-{counts[item['kind']]}", **item}
        )
    return {"candidates": unique, "sources": sources}


def _waiver_of(gates: dict[str, Any]) -> dict[str, Any]:
    """The waiver of a `gates` object as a dict; an absent one is empty."""
    waiver = gates.get("waiver")
    return waiver if isinstance(waiver, dict) else {}


def missing_kinds(commands: "list[dict[str, Any]]", waiver: "dict[str, Any] | None") -> list[str]:
    """The mandatory kinds with neither an approved command nor a waiver."""
    have = {item["kind"] for item in commands} | set((waiver or {}).get("kinds", []))
    return [kind for kind in GATE_REQUIRED_KINDS if kind not in have]


def gates_discover(project_dir: Path) -> dict[str, Any]:
    """`gate-discover`: the candidates, their sources and what an approval would still lack. Writes nothing."""
    state = load_json(project_dir.resolve() / "project.json")
    repo = target_repository(state)
    if repo is None or not repo.is_dir():
        return {
            "repository": None,
            "head": None,
            "candidates": [],
            "sources": [],
            "missing_kinds": list(GATE_REQUIRED_KINDS),
        }
    found = discover_in(repo)
    try:
        head: "str | None" = current_head(repo)
    except WorkspaceError:
        head = None
    stored = state.get("gates")
    gates: dict[str, Any] = stored if isinstance(stored, dict) else {}
    return {
        "repository": str(repo),
        "head": head,
        **found,
        "missing_kinds": missing_kinds(found["candidates"], _waiver_of(gates)),
    }


# --- approval and waiver --------------------------------------------------------------------------------------

GATE_STATUSES = ("PLANNING", "EXECUTING", "REVIEW")
# The next step a refused status has, appended to the refusal; a status without one gets none.
GATE_STATUS_NEXT = {"ALIGNING": "; confirm the alignment and add the tasks, then approve"}


def is_pytest(argv: list[str]) -> bool:
    """Whether the command is a pytest invocation: pytest is the program, or sits behind a launcher."""
    program = _program(argv)
    return bool(program) and os.path.basename(program[0]) in ("pytest", "py.test")


def _coverage_conflict(argv: list[str]) -> "str | None":
    for position, item in enumerate(argv):
        if item == "--no-cov" or item.startswith("--cov-branch") or item.startswith("--cov-report=json"):
            return item
        if (item == "-p" and argv[position + 1 : position + 2] == ["no:cov"]) or item == "-pno:cov":
            return "-p no:cov"
    return None


def _approved_commands(value: object) -> "list[dict[str, Any]]":
    """The request's command list after its refusals: closed objects, a known kind, a pytest tests command."""
    commands = list_input(value, 20, "commands")
    if not commands:
        raise WorkspaceError(
            "approval-invalid: commands must be a non-empty list; to only remove, leave commands out"
        )
    checked: list[dict[str, Any]] = []
    for index, command in enumerate(commands):
        object_input(command, GATE_COMMAND_FIELDS, {"id", "kind", "argv"}, where=f"commands[{index}]")
        report = ValidationReport()
        _validate_gate_commands([command], report)
        if report.errors:
            raise WorkspaceError(report.errors[0].replace("gates.commands[0]", f"commands[{index}]"))
        if any(command["id"] == other["id"] for other in checked):
            raise WorkspaceError(f"commands[{index}]: duplicate command id {command['id']!r}")
        if command["kind"] == "tests":
            if not is_pytest(command["argv"]):
                raise WorkspaceError(
                    f"approval-invalid: the tests command {command['id']!r} must be a pytest invocation "
                    "(pytest as the program, or behind `uv run` or `python -m`), so the run can measure coverage"
                )
            conflict = _coverage_conflict(command["argv"])
            if conflict:
                raise WorkspaceError(
                    f"approval-invalid: the tests command {command['id']!r} holds {conflict}; the gate run adds "
                    "its own coverage options and refuses an argv that switches coverage off or owns its report"
                )
        checked.append(command)
    return checked


def _gate_confirmation(request: dict[str, Any]) -> dict[str, str]:
    confirmation = request["confirmation"]
    return {key: string_input(confirmation[key], f"confirmation.{key}") for key in ("source", "response")}


def gates_change(
    project_dir: Path, state: dict[str, Any], request: dict[str, Any]
) -> "tuple[dict[str, Any], str, dict[str, Any]]":
    """The patch, decision body and result of `gates approve` or `gates waive`, after their refusals."""
    del project_dir
    if state["status"] not in GATE_STATUSES:
        raise WorkspaceError(
            f"gates change needs a PLANNING, EXECUTING or REVIEW project; this one is {state['status']}"
            + GATE_STATUS_NEXT.get(state["status"], "")
        )
    operation = request.get("operation")
    if operation not in ("approve", "waive"):
        raise WorkspaceError("gates operation must be approve or waive")
    if operation == "waive" and "remove" in request:
        raise WorkspaceError("approval-invalid: remove is only for approve")
    confirmation = _gate_confirmation(request)
    existing = state.get("gates")
    new: dict[str, Any] = (
        copy.deepcopy(existing)
        if isinstance(existing, dict)
        else {
            "enabled": True,
            "commands": [],
            "approval": None,
            "waiver": None,
        }
    )
    if operation == "approve":
        outcome = _approve(state, request, new, confirmation)
    else:
        outcome = _waive(state, request, new, confirmation)
    body = (
        f"kind: gates\noperation: {operation}\n{outcome.pop('summary')}\n"
        f"source: {confirmation['source']}\nresponse: {confirmation['response']}"
    )
    outcome["missing_kinds"] = missing_kinds(new["commands"], new["waiver"])
    return {"gates": new}, body, outcome


def _bound_worktree_records(state: dict[str, Any], commands: "list[dict[str, Any]]") -> dict[str, Any]:
    """The base commit and discovered sources of every worktree a command in `commands` is bound to."""
    bound = sorted(
        {item["worktree"] for item in commands if isinstance(item.get("worktree"), str) and item["worktree"]}
    )
    records: dict[str, Any] = {}
    for name in bound:
        entry = _recorded_worktree(state, name)
        if entry is None:
            raise WorkspaceError(
                f"gates-unknown-worktree: no recorded worktree is named {name!r}; record the worktree with "
                "that name or bind the command to the target worktree"
            )
        path = Path(entry["path"])
        records[name] = {"base_commit": current_head(path), "sources": _discovery(path)["sources"]}
    return records


def _approve(
    state: dict[str, Any], request: dict[str, Any], new: dict[str, Any], confirmation: dict[str, str]
) -> dict[str, Any]:
    if "remove" in request:
        return _approve_with_removal(state, request, new, confirmation)
    commands = _approved_commands(request.get("commands"))
    repo = _need_repository(state)
    head = current_head(repo)
    merged = {item["id"]: item for item in new["commands"]}
    for command in commands:
        merged[command["id"]] = command
    records = _bound_worktree_records(state, commands)
    found = _discovery(repo)
    new.update(
        enabled=True,
        commands=list(merged.values()),
        sources=found["sources"],
        base_commit=new.get("base_commit") or head,
        approval={"source": confirmation["source"], "response": confirmation["response"], "approved_at": now_iso()},
    )
    if records:
        new["worktrees"] = {**(new.get("worktrees") or {}), **records}
    return {
        "commands": [item["id"] for item in new["commands"]],
        "base_commit": new["base_commit"],
        "sources": [item["path"] for item in found["sources"]],
        "worktrees": sorted((new.get("worktrees") or {})),
        "summary": "commands: "
        + ", ".join(f"{item['id']} ({item['kind']}): {shlex.join(item['argv'])}" for item in commands),
    }


def _removal_ids(value: object, requested: "list[dict[str, Any]]", stored: "list[dict[str, Any]]") -> list[str]:
    """The ids a request removes: strings, each once, each stored, none also approved in the same call."""
    ids = list_input(value, 20, "remove")
    known = {item["id"] for item in stored}
    asked = {item["id"] for item in requested}
    seen: set[str] = set()
    for index, identity in enumerate(ids):
        string_input(identity, f"remove[{index}]")
        if identity in seen:
            raise WorkspaceError(f"approval-invalid: duplicate command id {identity!r} in remove")
        if identity in asked:
            raise WorkspaceError(f"approval-invalid: command id {identity!r} is in both commands and remove")
        if identity not in known:
            raise WorkspaceError(f"approval-invalid: unknown command id {identity!r}")
        seen.add(identity)
    return ids


def _refuse_new_gaps(
    stored: "list[dict[str, Any]]", final: "list[dict[str, Any]]", waiver: "dict[str, Any] | None"
) -> None:
    """Refuse a change that leaves a mandatory kind with no command and no waiver, unless it was already missing."""
    before = missing_kinds(stored, waiver)
    gaps = [kind for kind in missing_kinds(final, waiver) if kind not in before]
    if gaps:
        raise WorkspaceError(
            f"approval-invalid: the removal leaves no command for {', '.join(gaps)} and no waiver covers it; "
            "approve a replacement in the same call, or ask the user for a waiver"
        )


def _approve_with_removal(
    state: dict[str, Any], request: dict[str, Any], new: dict[str, Any], confirmation: dict[str, str]
) -> dict[str, Any]:
    """`gates approve` with a `remove` list, alone or beside `commands`; a remove-only call keeps base and sources."""
    commands = _approved_commands(request["commands"]) if "commands" in request else []
    ids = _removal_ids(request["remove"], commands, new["commands"])
    if not commands and not ids:
        raise WorkspaceError(
            "approval-invalid: nothing to do; give at least one command to approve or one id to remove"
        )
    merged = {item["id"]: item for item in new["commands"] if item["id"] not in ids}
    for command in commands:
        merged[command["id"]] = command
    _refuse_new_gaps(new["commands"], list(merged.values()), _waiver_of(new))
    records = _bound_worktree_records(state, commands) if commands else {}
    if commands:
        repo = _need_repository(state)
        head = current_head(repo)
        new.update(sources=_discovery(repo)["sources"], base_commit=new.get("base_commit") or head)
    if records:
        new["worktrees"] = {**(new.get("worktrees") or {}), **records}
    new.update(
        enabled=True,
        commands=list(merged.values()),
        approval={"source": confirmation["source"], "response": confirmation["response"], "approved_at": now_iso()},
    )
    lines = [f"commands: {_command_lines(commands)}"] if commands else []
    return {
        "commands": list(merged),
        "removed": ids,
        "base_commit": new.get("base_commit"),
        "sources": [item["path"] for item in new.get("sources", [])],
        "summary": "\n".join([*lines, f"removed: {', '.join(ids)}"] if ids else lines),
    }


def _command_lines(commands: "list[dict[str, Any]]") -> str:
    return ", ".join(f"{item['id']} ({item['kind']}): {shlex.join(item['argv'])}" for item in commands)


def _waive(
    state: dict[str, Any], request: dict[str, Any], new: dict[str, Any], confirmation: dict[str, str]
) -> dict[str, Any]:
    kinds = request.get("kinds")
    if not isinstance(kinds, list) or not kinds:
        raise WorkspaceError("gates waiver: kinds must be a non-empty list")
    if not all(item in GATE_WAIVER_KINDS for item in kinds):
        raise WorkspaceError(f"gates waiver: kinds must hold only {', '.join(GATE_WAIVER_KINDS)}")
    reason = string_input(request.get("reason"), "reason").strip()
    repo = target_repository(state)
    if GATE_NO_REPOSITORY in kinds and repo is not None:
        raise WorkspaceError(
            f"the {GATE_NO_REPOSITORY} waiver is for a target that is not a repository, but {repo} is a repository"
        )
    if repo is None and any(item != GATE_NO_REPOSITORY for item in kinds):
        _need_repository(state)
    if repo is not None and not new.get("base_commit"):
        new["base_commit"] = current_head(repo)
    union = list(dict.fromkeys([*(new["waiver"] or {}).get("kinds", []), *kinds]))
    new["waiver"] = {
        "reason": reason,
        "source": confirmation["source"],
        "response": confirmation["response"],
        "granted_at": now_iso(),
        "kinds": union,
    }
    return {"waived": union, "summary": f"waived: {', '.join(kinds)}\nreason: {reason}"}


# --- the change since the base: hunks, file classes -----------------------------------------------------------

HUNK = re.compile(r"^@@ -(?P<old>\d+)(?:,(?P<old_count>\d+))? \+(?P<new>\d+)(?:,(?P<new_count>\d+))? @@")
CONFIG_SUFFIXES = (".toml", ".yaml", ".yml", ".ini", ".cfg")
CONFIG_NAMES = ("pyproject.toml", "setup.cfg", "ruff.toml", ".coveragerc", "tox.ini")
PROSE_SUFFIXES = (".md", ".rst", ".txt")
LANGUAGES = {
    ".py": "python",
    ".md": "markdown",
    ".rst": "rst",
    ".txt": "text",
    ".toml": "toml",
    ".yml": "yaml",
    ".yaml": "yaml",
    ".ini": "ini",
    ".cfg": "ini",
    ".json": "json",
    ".sh": "shell",
    ".js": "javascript",
    ".ts": "typescript",
    ".go": "go",
    ".rs": "rust",
    ".java": "java",
}


@dataclass
class FileChange:
    """One file's change against the base: added lines by new line number, a removal count, binary or not.

    `skipped` is a file over `MAX_DIFF_BYTES`: it was listed and not read, so it has no added lines.
    `gitlink` is a submodule or nested repository (mode 160000): one changed path, never read, never a finding.
    """

    path: str
    old_path: "str | None" = None
    status: str = "modified"
    binary: bool = False
    skipped: bool = False
    gitlink: bool = False
    added: dict[int, str] = field(default_factory=dict)
    removed: int = 0
    deletions: list[int] = field(default_factory=list)

    @property
    def touched(self) -> set[int]:
        """New-file lines a change touches: the added ones, and the line before each pure deletion."""
        return set(self.added) | {line for line in self.deletions if line >= 1}


def classify_file(path: str) -> str:
    """`test`, `config`, `doc`, `source` or `other`, by path alone (design, gate-run mechanics item 8)."""
    parts = Path(path).parts
    name = parts[-1] if parts else path
    if any(part in ("tests", "test") for part in parts[:-1]) or (
        name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py"))
    ):
        return "test"
    if name in CONFIG_NAMES or name.endswith(CONFIG_SUFFIXES):
        return "config"
    if name.endswith(PROSE_SUFFIXES):
        return "doc"
    return "source" if name.endswith(".py") else "other"


def language_of(path: str) -> str:
    return LANGUAGES.get(Path(path).suffix, "other")


QUOTED_PATH = re.compile(r'"(?:[^"\\]|\\.)*"')
C_ESCAPES = {"a": 7, "b": 8, "f": 12, "n": 10, "r": 13, "t": 9, "v": 11, "\\": 92, '"': 34}


def unquote_path(text: str) -> str:
    """A path as Git prints it: a name with a quote, tab, newline or backslash comes in C-style quotes."""
    if not (len(text) >= 2 and text[0] == '"' and text[-1] == '"'):
        return text
    raw = bytearray()
    body = text[1:-1]
    index = 0
    while index < len(body):
        char = body[index]
        if char != "\\" or index + 1 >= len(body):
            raw.extend(char.encode("utf-8"))
            index += 1
            continue
        following = body[index + 1]
        octal = re.match(r"[0-7]{1,3}", body[index + 1 :])
        if octal is not None:
            raw.append(int(octal.group(0), 8) & 0xFF)
            index += 1 + len(octal.group(0))
        else:
            raw.append(C_ESCAPES.get(following, ord(following) if ord(following) < 128 else 63))
            index += 2
    return raw.decode("utf-8", "replace")


def _header_path(line: str) -> "str | None":
    """The path of a `---` or `+++` header line, None for /dev/null. The prefixes are fixed to `a/` and `b/`."""
    rest = line[4:]
    quoted = QUOTED_PATH.match(rest)
    text = unquote_path(quoted.group(0)) if quoted else rest.split("\t")[0]
    if text == "/dev/null":
        return None
    return text[2:] if text[:2] in ("a/", "b/") else text


def _diff_line_path(header: str) -> str:
    """The new path on a `diff --git a/<old> b/<new>` line, quoted or not."""
    quoted = re.search(r' ("b/(?:[^"\\]|\\.)*")$', header)
    text = unquote_path(quoted.group(1)) if quoted else (header.rsplit(" b/", 1)[-1] if " b/" in header else header)
    return text[2:] if quoted else text


GITLINK_HEADER = re.compile(rf"(?:(?:new|deleted) file mode {GITLINK_MODE}|index \S+ {GITLINK_MODE})$")


def _apply_header_line(current: FileChange, line: str) -> None:
    """One extended header line of a file's diff (mode, rename, binary, `---`, `+++`) applied to `current`."""
    if GITLINK_HEADER.match(line):
        current.gitlink = True
    if line.startswith("new file mode"):
        current.status = "added"
    elif line.startswith("deleted file mode"):
        current.status = "deleted"
    elif line.startswith("rename from "):
        current.old_path, current.status = unquote_path(line[len("rename from ") :]), "renamed"
    elif line.startswith("rename to "):
        current.path = unquote_path(line[len("rename to ") :])
    elif line.startswith("Binary files ") or line.startswith("GIT binary patch"):
        current.binary = True
    elif line.startswith("--- ") and current.status == "deleted":
        current.path = _header_path(line) or current.path
    elif line.startswith("+++ ") and (target := _header_path(line)) is not None:
        current.path = target


def _body_line(current: FileChange, line: str, new_line: int, old_left: int, new_left: int) -> bool:
    """Take `line` as a hunk body line of `current` when the hunk's counts say it is one."""
    if line.startswith("+") and new_left > 0:
        current.added[new_line] = line[1:]
        if "\x00" in line:
            current.binary = True  # `--text` shows every file as text; a NUL byte is what makes one binary
        return True
    if line.startswith("-") and old_left > 0:
        current.removed += 1
        return True
    return False


def parse_diff(text: str) -> list[FileChange]:
    """The `git diff -U0` text as file changes. Hunk line counts decide what is body and what is a header."""
    changes: list[FileChange] = []
    current: "FileChange | None" = None
    old_left = new_left = 0
    new_line = 0
    for line in text.splitlines():
        if current is not None and _body_line(current, line, new_line, old_left, new_left):
            if line.startswith("+"):
                new_line += 1
                new_left -= 1
            else:
                old_left -= 1
        elif line.startswith("diff --git "):
            old_left = new_left = 0
            current = FileChange(path=_diff_line_path(line[len("diff --git ") :]))
            changes.append(current)
        elif current is None:
            continue
        elif (hunk := HUNK.match(line)) is not None:
            old_left = int(hunk.group("old_count") or 1)
            new_left = int(hunk.group("new_count") or 1)
            new_line = int(hunk.group("new"))
            if new_left == 0:
                current.deletions.append(new_line)
        else:
            _apply_header_line(current, line)
    for change in changes:
        if change.gitlink:  # the only body is `Subproject commit <id>`: an id, not a line of code
            change.added.clear()
            change.deletions.clear()
            change.removed = 0
    return changes


class RawChange(NamedTuple):
    """One line of `git diff --raw`: the change of a path without its content."""

    status: str
    old_oid: str
    new_oid: str
    path: str
    old_mode: str = ""
    new_mode: str = ""

    @property
    def gitlink(self) -> bool:
        """A submodule or a nested repository: its id is a commit of another repository, never an object here."""
        return GITLINK_MODE in (self.old_mode, self.new_mode)


def _raw_changes(repo: Path, base_commit: str, environment: dict[str, str]) -> list[RawChange]:
    """Every changed path of the snapshot against the base, listed from tree entries only (no content is read)."""
    text = _git_bytes(
        repo,
        "diff",
        "--cached",
        "--raw",
        "-z",
        "--no-abbrev",
        "--no-renames",
        *DIFF_OPTIONS,
        base_commit,
        "--",
        environment=environment,
    )
    parts = text.split(b"\0")[:-1]  # every field ends in NUL, so the last piece is empty
    names = {"A": "added", "D": "deleted"}
    changes = []
    for meta, raw_path in zip(parts[0::2], parts[1::2], strict=True):
        fields = meta.decode("ascii").split()  # ":<old mode> <new mode> <old oid> <new oid> <status>"
        changes.append(
            RawChange(
                names.get(fields[4][0], "modified"), fields[2], fields[3], raw_path.decode("utf-8", "surrogateescape"),
                fields[0].lstrip(":"),
                fields[1],
            )
        )
    return changes


def _oversized(repo: Path, changes: list[RawChange], environment: dict[str, str]) -> list[RawChange]:
    """The changes with a side over `MAX_DIFF_BYTES`; sizes come from object headers, never from content."""
    oids = sorted(
        {
            oid
            for item in changes
            if not item.gitlink  # a gitlink names a commit of another repository: it is never read or sized
            for oid in (item.old_oid, item.new_oid)
            if oid != _null_oid(oid)
        }
    )
    if not oids:
        return []
    out = _git_bytes(
        repo,
        "cat-file",
        "--batch-check=%(objectsize)",
        environment=environment,
        stdin="".join(f"{oid}\n" for oid in oids).encode(),
    )
    lines = out.decode("ascii").splitlines()
    # "<size>" for a known object; "missing" (or a line this parse does not know) counts as 0
    size = dict(zip(oids, (int(line) if line.isdigit() else 0 for line in lines), strict=True))
    return [item for item in changes if any(size.get(oid, 0) > MAX_DIFF_BYTES for oid in (item.old_oid, item.new_oid))]


def _text_diff(repo: Path, base_commit: str, environment: dict[str, str], excluded: list[str]) -> str:
    """The `-U0` text diff of the snapshot against the base, without the `excluded` pathspecs."""
    return _git_bytes(
        repo,
        "diff",
        "--cached",
        "-U0",
        "--find-renames",
        *DIFF_OPTIONS,
        base_commit,
        "--",
        ".",
        *excluded,
        environment=environment,
    ).decode("utf-8", "replace")


def changed_files(repo: Path, base_commit: str) -> list[FileChange]:
    """Everything changed since `base_commit`, committed or not; an untracked file is a wholly added one.

    The text diff never covers a file with a side over `MAX_DIFF_BYTES` (an `exclude` pathspec names it); such a file
    is listed from the raw change as `skipped`, without its content.
    A gitlink (a submodule or nested repository) is one changed path with `gitlink` set, never read: its text diff
    is one `Subproject commit` line. It is not excluded, since an exclude pathspec also covers every path under it.
    """
    with _snapshot(repo, base_commit) as environment:
        raw = _raw_changes(repo, base_commit, environment)
        large = _oversized(repo, raw, environment)
        excluded = [f":(literal,exclude){item.path}" for item in large]
        # No raw change means the index equals the base tree, and a diff of that prints nothing.
        text = _text_diff(repo, base_commit, environment, excluded) if raw else ""
    changes = parse_diff(text)
    if large:
        changes += (
            FileChange(
                path=item.path.encode("utf-8", "surrogateescape").decode("utf-8", "replace"),
                status=item.status,
                skipped=True,
            )
            for item in large
        )
        changes.sort(key=lambda change: change.path)
    return changes


# --- the diff scan: bypasses on added lines -------------------------------------------------------------------

BYPASS_PATTERNS = (
    ("type: ignore", re.compile(r"#\s*type:\s*ignore")),
    ("noqa", re.compile(r"#\s*noqa")),
    ("pyright: ignore", re.compile(r"#\s*pyright:\s*ignore")),
    ("ty: ignore", re.compile(r"#\s*ty:\s*ignore")),
    ("cast", re.compile(r"\btyping\.cast\(")),
    ("pytest.mark.skip", re.compile(r"\bmark\.skip\b")),
    ("xfail", re.compile(r"\bxfail\b")),
    ("unittest.skip", re.compile(r"\bunittest\.skip\b")),
    ("unittest.skip", re.compile(r"^\s*from\s+unittest\s+import\s+[^#]*\bskip\b")),
    ("ruff: noqa", re.compile(r"#\s*ruff:\s*noqa")),
    ("flake8: noqa", re.compile(r"#\s*flake8[:=]\s*noqa")),
    ("mypy: ignore-errors", re.compile(r"#\s*mypy:\s*ignore-errors")),
    ("pyright: basic", re.compile(r"#\s*pyright:\s*(?:basic|off)\b")),
    ("pragma: no cover", re.compile(r"#\s*pragma:\s*no\s*cover")),
)
CONDITIONAL_PATTERNS = (
    ("pytest.mark.skipif", re.compile(r"\bmark\.skipif\b")),
    ("pytest.skip", re.compile(r"\bpytest\.skip\(")),
    ("unittest.skipif", re.compile(r"(?:\bunittest\.|(?<![\w.]))skip(?:If|Unless)\b")),
)
NO_COV = re.compile(r"--no-cov\b")
GUARD = re.compile(r"\s*(?:if|elif|else|except)\b")
REASON_KEYWORD = re.compile(r"\breason\s*=")
FIRST_STRING = re.compile(r"\(\s*[rRuUbB]*['\"]")
SECOND_STRING = re.compile(r",\s*[rRuU]*['\"]")


def _call_text(lines: list[str], number: int) -> str:
    """The text of the call that starts on line `number` (1-based), up to its closing parenthesis."""
    collected: list[str] = []
    depth = 0
    for text in lines[number - 1 : number + 9]:
        collected.append(text)
        depth += text.count("(") - text.count(")")
        if depth <= 0:
            break
    return "\n".join(collected)


def _guarded(lines: list[str], number: int) -> bool:
    """Whether the statement on line `number` sits under an `if`, `elif`, `else` or `except` block."""
    own = lines[number - 1]
    if re.match(r"\s*(?:if|elif)\b", own):
        return True
    indent = len(own) - len(own.lstrip())
    for text in reversed(lines[: number - 1]):
        if text.strip() and len(text) - len(text.lstrip()) < indent:
            return GUARD.match(text) is not None
    return False


SKIP_CALL = re.compile(r"skip(?:if|If|Unless)\s*\(")
CONSTANT_NODES = (
    ast.Expression,
    ast.Constant,
    ast.UnaryOp,
    ast.BoolOp,
    ast.Compare,
    ast.unaryop,
    ast.boolop,
    ast.cmpop,
)
IMPORT_AS = re.compile(r"^\s*import\s+(?P<module>pytest|unittest|typing)\s+as\s+(?P<alias>\w+)", re.MULTILINE)
MARK_AS = re.compile(r"^\s*from\s+pytest\s+import\s+mark\s+as\s+(?P<alias>\w+)", re.MULTILINE)


CAST_IMPORT = re.compile(
    r"^\s*from\s+(?:typing|typing_extensions)\s+import\s+(?:\([^)]*|[^\n#]*)\bcast\b(?:\s+as\s+(?P<alias>\w+))?",
    re.MULTILINE,
)
PRAGMA = "pragma: no cover"
EXCLUDED_GUARD = re.compile(r"^\s*if\s+(?:__name__\s*==\s*['\"]__main__['\"]|(?:typing\.)?TYPE_CHECKING)\s*:")


def _cast_names(source: str) -> set[str]:
    """The names `typing.cast` is called by in this file: every `from typing import cast [as name]`."""
    return {match.group("alias") or "cast" for match in CAST_IMPORT.finditer(source)}


def _first_argument(text: str) -> str:
    """The text of a call's first argument, up to its top-level comma or the closing parenthesis."""
    depth = 0
    quote = ""
    for position, char in enumerate(text):
        if quote:
            quote = "" if char == quote else quote
        elif char in "'\"":
            quote = char
        elif char in "([{":
            depth += 1
        elif char in ")]}" and depth:
            depth -= 1
        elif (char == "," and depth == 0) or char == ")":
            return text[:position]
    return text


def _constant_condition(name: str, call: str) -> bool:
    """Whether a skipif/skipIf/skipUnless condition is built from constants only and always skips."""
    found = SKIP_CALL.search(call)
    if found is None:
        return False
    argument = re.sub(r"^\s*condition\s*=\s*", "", _first_argument(call[found.end() :])).strip()
    try:
        tree = ast.parse(argument, mode="eval")
        if not all(isinstance(node, CONSTANT_NODES) for node in ast.walk(tree)):
            return False
        value = eval(compile(tree, "<condition>", "eval"), {"__builtins__": {}})
    except (SyntaxError, ValueError, TypeError):
        return False
    if isinstance(value, str) or value is None:
        return False  # a string condition is evaluated by pytest; None never skips
    return bool(value) is not call[found.start() :].startswith("skipUnless")


def _normalized(text: str, lines: list[str]) -> str:
    """`text` with this file's aliases of `pytest`, `unittest` and `pytest.mark` written out in full."""
    source = "\n".join(lines)
    aliases = [(item["alias"], item["module"]) for item in (m.groupdict() for m in IMPORT_AS.finditer(source))]
    aliases += [(item["alias"], "pytest.mark") for item in (m.groupdict() for m in MARK_AS.finditer(source))]
    for alias, target in aliases:
        text = re.sub(rf"\b{re.escape(alias)}\.", f"{target}.", text)
    return text


def _conditional(name: str, lines: list[str], number: int) -> bool:
    """Whether a skip carries its condition and a reason, so it is information and not a bypass."""
    call = _call_text(lines, number)
    if name in ("pytest.mark.skipif", "unittest.skipif") and _constant_condition(name, call):
        return False
    if name == "pytest.skip":
        return _guarded(lines, number) and bool(REASON_KEYWORD.search(call) or FIRST_STRING.search(call))
    if name == "unittest.skipif":
        return bool(REASON_KEYWORD.search(call) or SECOND_STRING.search(call))
    return bool(REASON_KEYWORD.search(call))


def _python_hits(lines: list[str], number: int, text: str) -> list[tuple[str, bool]]:
    """The Python bypasses on one added line, as `_line_hits` reports them."""
    names = _cast_names("\n".join(lines or [text]))
    hits = [name for name, pattern in BYPASS_PATTERNS if pattern.search(text)]
    if names and re.search(rf"(?<![\w.])(?:{'|'.join(map(re.escape, names))})\(", text):
        hits.append("cast")
    found = [(name, name == PRAGMA and EXCLUDED_GUARD.match(text) is not None) for name in hits]
    found.extend(
        (name, _conditional(name, lines or [text], number if lines else 1))
        for name, pattern in CONDITIONAL_PATTERNS
        if pattern.search(text)
    )
    return found


def _line_hits(path: str, lines: list[str], number: int, raw: str) -> list[tuple[str, bool]]:
    """The bypasses on one added line: (name, whether it only informs: a conditional skip or an excluded guard)."""
    text = _normalized(raw, lines)
    hits = _python_hits(lines, number, text) if path.endswith(".py") else []
    if NO_COV.search(text):
        hits.append(("--no-cov", False))
    return hits


def _scanned_name(path: str) -> bool:
    """Whether the scan or the config check reads this file by its name: Python and config files."""
    name = Path(path).name
    return name.endswith(".py") or name in CONFIG_NAMES or name.endswith(CONFIG_SUFFIXES)


def _file_notes(change: FileChange, kind: str) -> "tuple[list[dict[str, Any]], list[dict[str, Any]]]":
    """Findings and information about a changed file as a whole, before its lines are read."""
    findings: list[dict[str, Any]] = []
    info: list[dict[str, Any]] = []
    if change.gitlink:
        return findings, info
    name = Path(change.path).name
    if name == "conftest.py":
        info.append({"code": "conftest-changed", "file": change.path, "line": 0, "detail": "fixtures and hooks"})
    if change.status == "deleted" and kind == "test":
        info.append({"code": "test-deleted", "file": change.path, "line": 0, "detail": "test file deleted"})
    if name == ".gitattributes":
        detail = ".gitattributes changed: attributes can change what a diff shows"
        findings.append({"code": "bypass-added", "file": change.path, "line": 0, "detail": detail})
    if change.skipped and change.status != "deleted" and _scanned_name(change.path):
        detail = f"file over {MAX_DIFF_BYTES} bytes: it was not read, so it cannot be scanned"
        findings.append({"code": "bypass-added", "file": change.path, "line": 0, "detail": detail})
    if change.binary and change.path.endswith(".py"):
        detail = "python file with a NUL byte: it cannot be scanned"
        findings.append({"code": "bypass-added", "file": change.path, "line": 0, "detail": detail})
    return findings, info


def scan_changes(repo: Path, changes: list[FileChange]) -> "tuple[list[dict[str, Any]], list[dict[str, Any]]]":
    """Bypasses on lines the change added (findings) and what a reviewer should look at (information).

    Only added lines count, so an ignore already in the base never fails. Python patterns apply to `.py` files,
    `--no-cov` to every file that is not prose. A skip with a condition and a reason is information. A changed
    `.gitattributes` and a `.py` file with a NUL byte are findings: neither can be scanned reliably.
    """
    findings: list[dict[str, Any]] = []
    info: list[dict[str, Any]] = []
    for change in changes:
        kind = classify_file(change.path)
        more_findings, more_info = _file_notes(change, kind)
        findings.extend(more_findings)
        info.extend(more_info)
        if change.binary or kind == "doc" or not change.added:
            continue
        lines: list[str] = []
        if change.path.endswith(".py"):
            try:
                lines = (repo / change.path).read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                lines = []
        for number, raw in sorted(change.added.items()):
            for name, conditional in _line_hits(change.path, lines, number, raw):
                entry = {"file": change.path, "line": number, "detail": name}
                if conditional:
                    code = "excluded-guard" if name == PRAGMA else "conditional-skip"
                    info.append({"code": code, **entry})
                else:
                    findings.append({"code": "bypass-added", **entry})
    return findings, info


# --- the config thresholds ------------------------------------------------------------------------------------

GATE_CONFIG_FILES = ("pyproject.toml", "setup.cfg", "ruff.toml", ".coveragerc", "pytest.ini", "tox.ini")
KEY_ALIASES = {
    "fail-under": "fail_under",
    "max_complexity": "max-complexity",
    "line_length": "line-length",
    "max-line-length": "line-length",
    "extend_ignore": "extend-ignore",
    "extend_exclude": "extend-exclude",
    "per_file_ignores": "per-file-ignores",
}
FLOOR_KEYS = ("fail_under",)
LINE_TOTAL_KEYS = ("covered_lines", "num_statements")
CEILING_KEYS = ("max-complexity", "line-length")
REQUIRED_KEYS = ("select", "testpaths")
FORBID_KEYS = (
    "ignore",
    "extend-ignore",
    "omit",
    "exclude",
    "extend-exclude",
    "per-file-ignores",
    "exclude_lines",
    "exclude_also",
)
EXACT_KEYS = ("extend",)
OPTION_KEYS = ("addopts",)
WATCHED_KEYS = (*FLOOR_KEYS, *CEILING_KEYS, *REQUIRED_KEYS, *FORBID_KEYS, *EXACT_KEYS, *OPTION_KEYS)
WEAK_OPTIONS = ("--no-cov", "--ignore", "--deselect", "-pno:", "no:")


def _collect(data: dict[str, Any], found: dict[str, list[Any]]) -> None:
    """Every watched key at any depth, under its canonical name. Moving a key between tables is not a change."""
    for key, value in data.items():
        name = KEY_ALIASES.get(key, key)
        if name in WATCHED_KEYS:
            found.setdefault(name, []).append(value)
        elif isinstance(value, dict):
            _collect(value, found)
        elif isinstance(value, list):
            for item in value:  # an array of tables, as in [[tool.mypy.overrides]]
                if isinstance(item, dict):
                    _collect(item, found)


def _cfg_value(name: str, raw: str) -> Any:
    try:
        return float(raw)
    except ValueError:
        pass
    if name in OPTION_KEYS or name in EXACT_KEYS:
        return raw.strip()
    return [item.strip() for item in re.split(r"[\n,]", raw) if item.strip()]


def _config_values(name: str, text: str) -> dict[str, list[Any]]:
    """The watched values of one config file; raises ValueError when it does not parse."""
    found: dict[str, list[Any]] = {}
    if name.endswith(".toml"):
        _collect(tomllib.loads(text), found)
        return found
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    try:
        parser.read_string(text if re.search(r"^\[", text, re.MULTILINE) else f"[report]\n{text}")
    except configparser.Error as error:
        raise ValueError(str(error)) from error
    for section in parser.sections():
        _collect(
            {
                KEY_ALIASES.get(key, key): _cfg_value(KEY_ALIASES.get(key, key), raw)
                for key, raw in parser.items(section)
            },
            found,
        )
    return found


def _strings(values: list[Any]) -> set[str]:
    """Every entry of the lists behind a key; a table of lists (per-file-ignores) reads as `path:entry`."""
    found: set[str] = set()
    for value in values:
        if isinstance(value, dict):
            found.update(
                f"{key}:{item}"
                for key, entries in value.items()
                for item in (entries if isinstance(entries, list) else [entries])
            )
        elif isinstance(value, list):
            found.update(str(item) for item in value)
        else:
            found.add(str(value))
    return found


def _numbers(values: list[Any]) -> list[float]:
    return [float(item) for item in values if type(item) in (int, float)]


def _compare(name: str, old: "list[Any] | None", new: "list[Any] | None") -> list[str]:
    """What weakened between the base and the new values of one watched key."""
    if new is None:
        return [f"{name} removed"] if old is not None and name not in FORBID_KEYS else []
    if name in FLOOR_KEYS and old is not None and _numbers(new) and _numbers(old):
        if min(_numbers(new)) < min(_numbers(old)):
            return [f"{name} lowered from {min(_numbers(old)):g} to {min(_numbers(new)):g}"]
    if name in CEILING_KEYS and old is not None and _numbers(new) and _numbers(old):
        if max(_numbers(new)) > max(_numbers(old)):
            return [f"{name} raised from {max(_numbers(old)):g} to {max(_numbers(new)):g}"]
    before = _strings(old or [])
    after = _strings(new)
    if name in REQUIRED_KEYS and before - after:
        return [f"{name} lost {', '.join(sorted(before - after))}"]
    if name in FORBID_KEYS and after - before:
        return [f"{name} gained {', '.join(sorted(after - before))}"]
    if name in EXACT_KEYS and old is not None and before != after:
        return [f"{name} changed from {', '.join(sorted(before))} to {', '.join(sorted(after))}"]
    if name in OPTION_KEYS:
        tokens_before = {token for item in old or [] for token in shlex.split(str(item))}
        tokens_after = {token for item in new for token in shlex.split(str(item))}
        weak = sorted(token for token in tokens_after - tokens_before if token.startswith(WEAK_OPTIONS))
        lost = sorted(tokens_before - tokens_after)
        if weak or lost:
            return [
                f"{name} "
                + "; ".join(
                    part
                    for part in (f"lost {', '.join(lost)}" if lost else "", f"gained {', '.join(weak)}" if weak else "")
                    if part
                )
            ]
    return []


def scan_config(repo: Path, base_commit: str, changes: list[FileChange]) -> list[dict[str, Any]]:
    """`floor-lowered` findings: a changed gate config file compared with its text at the base commit."""
    findings: list[dict[str, Any]] = []
    for change in changes:
        name = Path(change.path).name
        if name not in GATE_CONFIG_FILES or change.binary or change.gitlink:
            continue

        def finding(detail: str, path: str = change.path) -> None:
            findings.append({"code": "floor-lowered", "file": path, "line": 0, "detail": detail})

        if change.status == "deleted":
            finding(f"{change.path} deleted")
            continue
        try:
            new_values = _config_values(name, (repo / change.path).read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            finding(f"{change.path} cannot parse: {error}")
            continue
        try:
            old_text = _git(repo, "show", f"{base_commit}:{change.old_path or change.path}")
            old_values = _config_values(name, old_text)
        except (WorkspaceError, ValueError):
            old_values = {}
        for key in sorted(new_values.keys() | old_values.keys()):
            for detail in _compare(key, old_values.get(key), new_values.get(key)):
                finding(f"{key}: {detail}" if not detail.startswith(key) else detail)
    return findings


# --- diff coverage ---------------------------------------------------------------------------------------------

FILE_COVERAGE_KEYS = ("executed_lines", "missing_lines", "executed_branches", "missing_branches")


def _coverage_format_problem(report: object) -> "str | None":
    """Why a coverage JSON cannot be read for diff coverage, or None. It must hold branch data per file."""
    if not isinstance(report, dict):
        return "the report is not a JSON object"
    meta = report.get("meta")
    if not isinstance(meta, dict) or meta.get("branch_coverage") is not True:
        return "meta.branch_coverage is not true; the run must measure branches (--cov-branch)"
    files = report.get("files")
    if not isinstance(files, dict):
        return "the report has no files object"
    for name, entry in files.items():
        if not isinstance(entry, dict) or any(not isinstance(entry.get(key), list) for key in FILE_COVERAGE_KEYS):
            return f"{name} lacks {', '.join(FILE_COVERAGE_KEYS)} as lists"
    return None


def _report_key(repo: Path, key: str) -> str:
    path = Path(key)
    if path.is_absolute():
        try:
            return path.resolve().relative_to(repo.resolve()).as_posix()
        except ValueError:
            return key
    return path.as_posix()


def _statement_lines(source: str) -> "set[int] | None":
    """The lines that start a statement (and decorators), as coverage counts them; None when it does not parse."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return None
    lines: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.stmt):
            lines.add(node.lineno)
            lines.update(item.lineno for item in getattr(node, "decorator_list", []))
    return lines


def _directory_option(argv: "list[str]") -> "str | None":
    """The directory the command names with `--directory`/`-C`, or None when it names none.

    Only the argv before the `--` separator is read: an option after it belongs to the tool, not to the
    command, so it is not the directory the command runs at.
    """
    if "--" in argv:
        argv = argv[: argv.index("--")]
    for index, item in enumerate(argv):
        for flag in ("--directory", "-C"):
            if item == flag and index + 1 < len(argv):
                return argv[index + 1]
            if item.startswith(flag + "="):
                return item.split("=", 1)[1]
    return None


def coverage_prefix(argv: "list[str]") -> str:
    """The directory an approved command chdirs into, as a report key's prefix; "" when it does not.

    A command may name its project 2 ways, and each moves the working directory the coverage keys are
    written from: `--directory <dir>` and its `uv` short form `-C <dir>`. Nothing else moves it, and
    anything unrecognised falls back to the repository root, which is where the keys are written today.
    Every full `tests` command's report is read, each with its own command's prefix. Only the argv before
    a `--` separator is read: an option after it belongs to the tool, not to the command.

    A `cd <dir> &&` inside a `shell -c '<script>'` token is deliberately not read: approval refuses a
    tests argv without its own `pytest` element, so such a command never reaches a gate run, and the
    coverage options this run appends would land after it as shell positionals.
    """
    raw = _directory_option(argv)
    return "" if raw is None else _clean_prefix(raw)


def _clean_prefix(raw: str) -> str:
    """`<dir>` as a key prefix: no leading `./`, no trailing slash, and nothing absolute or escaping."""
    value = raw.strip().strip("'\"")
    while value.startswith("./"):
        value = value[2:]
    value = value.rstrip("/")
    if value in ("", ".", "..") or value.startswith("/") or value.startswith("../"):
        return ""
    return value


def _coverable(prefix: str, key: str) -> str:
    """`key` as the change set spells it: prefixed when the report was written inside `prefix`."""
    if not prefix:
        return key
    return f"{prefix}/{key}"


def _measured_entries(repo: Path, report: dict[str, Any], prefix: str) -> dict[str, Any]:
    """One report's file entries by repo-relative key, under the bare and the prefixed spelling.

    A report written inside the directory the approved command chdirs into spells its keys without
    that directory (project 2026-12-02-005). Both spellings are kept, so a key that already carries
    the prefix -- or a report written at the root -- still matches, and a prefix can only add keys.
    """
    measured = {_report_key(repo, name): entry for name, entry in report["files"].items()}
    return {**measured, **{_coverable(prefix, name): entry for name, entry in measured.items()}}


def _source_changes(changes: list[FileChange]) -> list[FileChange]:
    """The changed files diff coverage measures: source Python files that still exist."""
    return [
        change
        for change in changes
        if change.status != "deleted"
        and not change.binary
        and not change.gitlink
        and change.path.endswith(".py")
        and classify_file(change.path) == "source"
    ]


def _union_line_counts(
    repo: Path, reports: "list[tuple[dict[str, Any], str]]", changes: list[FileChange]
) -> "tuple[dict[str, set[int]], dict[str, set[int]]]":
    """The executed and measured lines of each changed path, unioned over every report."""
    executed: dict[str, set[int]] = {}
    measured: dict[str, set[int]] = {}
    for report, prefix in reports:
        entries = _measured_entries(repo, report, prefix)
        for change in _source_changes(changes):
            entry = entries.get(change.path)
            if entry is None:
                continue
            executed.setdefault(change.path, set()).update(entry["executed_lines"])
            measured.setdefault(change.path, set()).update(entry["executed_lines"], entry["missing_lines"])
    return executed, measured


def _union_branch_counts(
    repo: Path, reports: "list[tuple[dict[str, Any], str]]", changes: list[FileChange]
) -> "tuple[set[tuple[str, int, int]], set[tuple[str, int, int]]]":
    """The covered and the measured branch pairs of each changed path, unioned over every report."""
    hit: set[tuple[str, int, int]] = set()
    all_pairs: set[tuple[str, int, int]] = set()
    for report, prefix in reports:
        entries = _measured_entries(repo, report, prefix)
        for change in _source_changes(changes):
            entry = entries.get(change.path)
            if entry is None:
                continue
            added = set(change.added)
            for pairs, target in ((entry["executed_branches"], hit), (entry["missing_branches"], all_pairs)):
                target.update(
                    (change.path, pair[0], pair[1])
                    for pair in pairs
                    if isinstance(pair, list) and len(pair) >= 2 and pair[0] in added
                )
    return hit, all_pairs


def _unmeasured_source(repo: Path, change: FileChange) -> bool:
    """Whether a changed source file with added statements has no measured entry in any report."""
    try:
        statements = _statement_lines((repo / change.path).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        statements = None
    return statements is None or bool(statements & set(change.added))


def diff_coverage_reports(
    repo: Path, changes: list[FileChange], reports: "list[tuple[object, str]]"
) -> dict[str, Any]:
    """Covered and total changed executable lines and branches over `reports`, each with its own prefix.

    Every readable report contributes to the union per changed path, so a line one report misses and
    another covers is covered once. Branches count when their source line is a changed line. A malformed
    report contributes its `coverage-format` failure and no lines. A changed `.py` source file with a
    changed statement that no report measured is `coverage-missing`. No changed executable lines is zero
    over zero.
    """
    failures: list[str] = []
    readable: list[tuple[dict[str, Any], str]] = []
    for report, prefix in reports:
        problem = _coverage_format_problem(report)
        if problem is not None:
            failures.append(f"coverage-format: {problem}")
            continue
        assert isinstance(report, dict)
        readable.append((report, prefix))
    executed, measured = _union_line_counts(repo, readable, changes)
    hit, all_pairs = _union_branch_counts(repo, readable, changes)
    covered = total = 0
    unmeasured: list[str] = []
    for change in _source_changes(changes):
        added = set(change.added)
        if change.path not in measured:
            if _unmeasured_source(repo, change):
                unmeasured.append(change.path)
            continue
        covered += len(added & executed.get(change.path, set()))
        total += len(added & measured[change.path])
    covered += len(hit)
    total += len(hit) + len(all_pairs - hit)
    if unmeasured:
        failures.append(f"coverage-missing: the run did not measure changed source file(s): {', '.join(unmeasured)}")
    return {"covered": covered, "total": total, "failures": failures}


def diff_coverage(
    repo: Path, changes: list[FileChange], report: object, prefix: str = ""
) -> dict[str, Any]:
    """`diff_coverage_reports` over one report, with its prefix."""
    return diff_coverage_reports(repo, changes, [(report, prefix)])


# --- touched-function complexity -------------------------------------------------------------------------------

COMPLEXITY_LIMIT = 10
COMPLEXITY_MESSAGE = re.compile(r"\((\d+) > \d+\)")


class Extent(NamedTuple):
    """A function: its name, its `def` line (where ruff reports it) and the lines it spans, decorators included."""

    name: str
    line: int
    start: int
    end: int


def function_extents(source: str) -> "list[Extent] | None":
    """Every function and method of `source` with its line extent, or None when the source does not parse."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return None
    extents = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            start = min([node.lineno, *(item.lineno for item in node.decorator_list)])
            extents.append(Extent(node.name, node.lineno, start, node.end_lineno or node.lineno))
    return sorted(extents, key=lambda item: item.line)


def prose_lines(source: str) -> set[int]:
    """The lines of every string-expression statement of `source`: a docstring or a bare string, no control flow.

    An edit that only changes these lines changes no branch, so it is not a complexity increase and does not
    touch the function that holds it.
    """
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return set()
    lines: set[int] = set()
    for node in ast.walk(tree):
        value = getattr(node, "value", None)
        if isinstance(node, ast.Expr) and isinstance(value, ast.Constant) and isinstance(value.value, str):
            lines.update(range(node.lineno, (node.end_lineno or node.lineno) + 1))
    return lines


def ruff_argv() -> list[str]:
    """How to run ruff for the complexity check: on the PATH, else this interpreter's module, else `uv run`."""
    found = shutil.which("ruff")
    if found:
        return [found]
    if importlib.util.find_spec("ruff") is not None:
        return [sys.executable, "-m", "ruff"]
    return ["uv", "run", "ruff"]


def _ruff_complexity(repo: Path, files: list[str]) -> "list[dict[str, Any]]":
    """The C901 violations of `files` at the fixed limit, ignoring every config file and every `# noqa`."""
    command = [
        *ruff_argv(),
        "check",
        "--isolated",
        "--ignore-noqa",
        "--no-cache",
        "--select",
        "C901",
        "--config",
        f"lint.mccabe.max-complexity={COMPLEXITY_LIMIT}",
        "--output-format",
        "json",
        "--",
        *files,
    ]
    try:
        done = subprocess.run(command, cwd=repo, capture_output=True, text=True, timeout=GIT_TIMEOUT, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise WorkspaceError(f"complexity check could not run ({command[0]}): {error}") from error
    if done.returncode not in (0, 1):
        raise WorkspaceError(
            f"complexity check could not run: ruff exited {done.returncode}: {done.stderr.strip()[-300:]}"
        )
    try:
        loaded = json.loads(done.stdout)
    except ValueError as error:
        raise WorkspaceError(f"complexity check output was not JSON: {done.stdout[:200]!r}") from error
    if not isinstance(loaded, list):
        raise WorkspaceError("complexity check output was not JSON list")
    return [item for item in loaded if isinstance(item, dict)]


def touched_complexity(
    repo: Path, changes: list[FileChange], own: "list[str] | None" = None
) -> dict[str, Any]:
    """Complexity of the functions the change touches: `touched`, `max`, `over_limit` and any `failures`.

    A ruff C901 violation counts only when its function's extent holds a touched line (an added line, or the line
    before a deletion) that is not prose (a docstring or a bare string): a docstring-only edit changes no branch.
    Legacy violations elsewhere in the file are not the change's. A file that does not parse fails the check.
    `own`, when given, is the task's own paths (its write scope): a change to any other file belongs to another
    task and is not graded.
    """
    if own is not None:
        changes = [change for change in changes if _under_path(change.path, own)]
    failures: list[str] = []
    extents: dict[str, list[Extent]] = {}
    touched = 0
    for change in changes:
        if change.status == "deleted" or change.binary or change.gitlink or not change.path.endswith(".py"):
            continue
        try:
            source = (repo / change.path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as error:
            failures.append(f"{change.path}: cannot be read: {error}")
            continue
        found = function_extents(source)
        if found is None:
            failures.append(f"{change.path}: does not parse, so its complexity cannot be checked")
            continue
        hit = [
            item
            for item in found
            if any(item.start <= line <= item.end for line in change.touched - prose_lines(source))
        ]
        extents[change.path] = hit
        touched += len(hit)
    over: list[dict[str, Any]] = []
    if any(extents.values()):
        try:
            violations = _ruff_complexity(repo, [path for path, hit in extents.items() if hit])
        except WorkspaceError as error:
            return {"touched": touched, "max": None, "over_limit": [], "failures": [*failures, str(error)]}
        for item in violations:
            raw_location = item.get("location")
            location: dict[str, Any] = raw_location if isinstance(raw_location, dict) else {}
            filename = _report_key(repo, str(item.get("filename", "")))
            measure = COMPLEXITY_MESSAGE.search(str(item.get("message", "")))
            match = next((hit for hit in extents.get(filename, []) if hit.line == location.get("row")), None)
            if match is not None and measure is not None:
                over.append(
                    {"file": filename, "function": match.name, "line": match.line, "complexity": int(measure.group(1))}
                )
    return {
        "touched": touched,
        "max": max((item["complexity"] for item in over), default=None),
        "over_limit": sorted(over, key=lambda item: (item["file"], item["line"])),
        "failures": failures,
    }


# --- the gate run ----------------------------------------------------------------------------------------------

DIFF_COVERAGE_FLOOR = 90.0
TESTS_TIMEOUT = 3600
GATE_TIMEOUT = 900
OBSERVABILITY = "observability"
SCRATCH = ".gates-scratch"
FINDING = re.compile(
    r"head_tree=(?P<tree>[0-9a-f]{64}) run=(?P<run>gates-[a-z0-9-]+) record_sha256=(?P<record>[0-9a-f]{64})"
)


def commands_sha256(commands: list[dict[str, Any]]) -> str:
    """The identity of an approved command set: a run is stale once the set it ran differs."""
    return hashlib.sha256(json.dumps(commands, sort_keys=True).encode("utf-8")).hexdigest()


# The cache of passing full runs, under `.operations/`: one entry per key, the key a hash of the tree, the
# approved command set and the tool version. It holds no output of its own, only the name and hash of a record
# already in `observability/`, so a cached result is always a record the project can re-read and validate.
GATE_CACHE = "gates-cache.json"


def _tool_version() -> str:
    """The version of the running plugin, from its manifest; a stable identity for the gate code."""
    from workspace_invocations import plugin_version  # function-local: keeps this module's imports flat

    return plugin_version()


def _cache_key(tree: str, commands: list[dict[str, Any]]) -> str:
    """The cache key: the tree, the approved command set and the tool version, hashed together."""
    parts = [tree, commands_sha256(commands), _tool_version()]
    return hashlib.sha256(json.dumps(parts).encode("utf-8")).hexdigest()


def _load_cache(project: Path) -> dict[str, Any]:
    """The stored cache entries; a missing or unreadable file is an empty cache."""
    try:
        data = json.loads((project / ".operations" / GATE_CACHE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _cache_entry(project: Path, key: str) -> "dict[str, Any] | None":
    entry = _load_cache(project).get(key)
    return entry if isinstance(entry, dict) else None


def _store_cache(
    project: Path,
    commands: list[dict[str, Any]],
    tree: str,
    task_id: str,
    run: str,
    digest: str,
    failures: list[str],
    scope: str,
) -> None:
    """Store a passing full run under its key; a failure, or a run that was not full, writes nothing."""
    if failures or scope != "full":
        return
    key = _cache_key(tree, commands)
    with DirectoryLock(project / ".operations" / "gates-cache.lock"):
        cache = _load_cache(project)
        cache[key] = {
            "task": task_id,
            "run": run,
            "record": f"{OBSERVABILITY}/{task_id}.json",
            "record_sha256": digest,
        }
        atomic_write_json(project / ".operations" / GATE_CACHE, cache)


def _journal_attempts(project: Path, run: str) -> list[dict[str, Any]]:
    """The attempts of a run journal, in command order; empty when it cannot be read."""
    try:
        journal = json.loads((project / ".operations" / f"{run}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    attempts = journal.get("attempts") if isinstance(journal, dict) else None
    return [item for item in attempts if isinstance(item, dict)] if isinstance(attempts, list) else []


def _record_from_entry(project: Path, entry: dict[str, Any]) -> "dict[str, Any] | None":
    """The record a cache entry names, read only when its bytes still hash to the stored digest."""
    name, expected = entry.get("record"), entry.get("record_sha256")
    if not isinstance(name, str) or not isinstance(expected, str):
        return None
    try:
        data = (project / name).read_bytes()
    except OSError:
        return None
    if hashlib.sha256(data).hexdigest() != expected:
        return None
    try:
        record = json.loads(data)
    except ValueError:
        return None
    return record if isinstance(record, dict) else None


def _record_matches(record: dict[str, Any], gates: dict[str, Any], tree: str) -> bool:
    """Whether a cached record is a passing full run of this tree and approval."""
    if observe.validate_record(record) or record_scope(record) != "full" or record.get("head_tree") != tree:
        return False
    if record.get("failures"):
        return False
    return (
        record.get("commands_sha256") == commands_sha256(gates["commands"])
        and record.get("base_commit") == gates["base_commit"]
    )


def _backed_attempts(
    project: Path, record: dict[str, Any], commands: list[dict[str, Any]]
) -> "list[dict[str, Any]] | None":
    """The run journal's attempts when they still back a passing record, else None."""
    attempts = _journal_attempts(project, str(record.get("run")))
    if len(attempts) != len(commands) or any(
        not _gate_outcome(command, attempt)[0] for command, attempt in zip(commands, attempts, strict=True)
    ):
        return None
    return attempts


def _cached_result(
    task_id: str,
    record: dict[str, Any],
    entry: dict[str, Any],
    commands: list[dict[str, Any]],
    attempts: list[dict[str, Any]],
) -> dict[str, Any]:
    """The run result rebuilt from a cached record and its journal, marked `cached`."""
    return {
        "task": task_id,
        "run": record["run"],
        "scope": "full",
        "passed": True,
        "cached": True,
        "failures": [],
        "gates": [{"id": command["id"], "kind": command["kind"], "passed": True} for command in commands],
        "evidence": [item["result"]["record_id"] for item in attempts if item.get("status") == "recorded"],
        "tests": record["tests"],
        "diff_coverage": record["diff_coverage"],
        "complexity": record["complexity"],
        "scan": record["scan"],
        "head_tree": record["head_tree"],
        "record": entry["record"],
        "record_sha256": entry["record_sha256"],
        "exit_code": 0,
        "output": _ordered_output(commands, attempts),
    }


def _cached_run(
    project: Path,
    gates: dict[str, Any],
    task_id: str,
    repo: Path,
    scope: "str | None",
    commands: list[dict[str, Any]],
    plan: _ScopePlan,
) -> "dict[str, Any] | None":
    """The result of an earlier passing full run of the same task, tree, command set and tool version.

    Only a run asked for as `full` looks in the cache, and only when every command would run full: a
    `changed` run keeps its selected tests and its own record. An entry belongs to the task that made
    it: the record's complexity is graded over that task's write scope, so another task never reuses it.
    """
    if scope != "full" or any(plan.scopes[command["id"]] != "full" for command in commands):
        return None
    tree = head_tree(repo, gates["base_commit"])
    entry = _cache_entry(project, _cache_key(tree, commands))
    if entry is None or entry.get("task") != task_id:
        return None
    record = _record_from_entry(project, entry)
    if record is None or not _record_matches(record, gates, tree):
        return None
    attempts = _backed_attempts(project, record, commands)
    if attempts is None:
        return None
    append_record(
        project,
        "finding",
        f"head_tree={tree} run={record['run']} record_sha256={entry['record_sha256']}",
        task_id=task_id,
        entry_id=record["run"],
    )
    return _cached_result(task_id, record, entry, commands, attempts)


def _pytest_position(argv: list[str]) -> int:
    for position, item in enumerate(argv):
        if os.path.basename(item) in ("pytest", "py.test") or (
            position and argv[position - 1] == "-m" and item == "pytest"
        ):
            return position
    return 0


def _separator(argv: list[str]) -> int:
    """The index of the first `--` after the pytest token, else `len(argv)`: where options stop and paths begin."""
    return next((index for index in range(_pytest_position(argv) + 1, len(argv)) if argv[index] == "--"), len(argv))


def _cov_named(argv: list[str], repo: "Path | None") -> bool:
    """Whether a `--cov` option is already named: in the argv, or, when `repo` is given, in the `addopts` pytest
    reads -- the pytest base's config files and the command's own `-c`/`-o` sources."""
    if any(item == "--cov" or item.startswith("--cov=") for item in argv):
        return True
    if repo is None:
        return False
    args = argv[_pytest_position(argv) + 1 :]
    if "--" in args:
        args = args[: args.index("--")]
    try:
        groups = _addopts_groups(_pytest_base(repo, argv)) + _named_addopts_groups(_command_directory(repo, argv), args)
    except ValueError:
        # A malformed addopts is reported by the floor read, which turns it into a gate failure.
        return False
    return any(item == "--cov" or item.startswith("--cov=") for tokens, _ in groups for item in tokens)


def tests_argv(argv: list[str], scratch: Path, repo: "Path | None" = None) -> list[str]:
    """The approved pytest argv plus the options the run needs: branch coverage to a JSON report and a junit file.

    `--cov=.` is added only when neither the argv nor, when `repo` is given, its pytest `addopts` names a `--cov`
    option (without one pytest-cov writes no report): an approved or configured `--cov=<dir>` keeps its scope, so
    the repository floor is judged over the same scope pytest measures. The options go before a `--` separator
    that follows the pytest token. `--cov-fail-under=0` comes after the approved args, so pytest-cov never fails
    on its branch-inclusive total; the repository floor is judged afterwards on lines (`repo_fail_under`,
    `line_floor_failures`).
    """
    extra = [] if _cov_named(argv, repo) else ["--cov=."]
    extra += [
        "--cov-branch",
        "--cov-fail-under=0",
        f"--cov-report=json:{scratch}/coverage.json",
        f"--junitxml={scratch}/junit.xml",
    ]
    separator = _separator(argv)
    return [*argv[:separator], *extra, *argv[separator:]]


def _setup_problems(
    state: dict[str, Any], gates: dict[str, Any], task: dict[str, Any]
) -> "tuple[list[str], Path | None]":
    """Why the recorded approval cannot be run or trusted, and the worktree to run in when nothing stops it.

    The approval checks come first because `task_worktree` needs the approved base commit. The source hashes were
    recorded in the target repository, so they are checked there when one is recorded.
    """
    if not gates.get("base_commit"):
        return [
            "gates-not-approved: no approved gate commands; record them with `workflow <project-dir> gates` "
            "(operation approve, or waive) and the user's words"
        ], None
    try:
        repo = task_worktree(state, task, gates["base_commit"])
    except WorkspaceError as error:
        return [str(error)], None
    if repo is None:
        return ["gates-no-repository: this project records no target repository to run the gates in"], None
    _, _, sources, hashed_in, problem = _worktree_gate_context(state, gates, repo)
    if problem:
        return [problem], None
    subdirectory = _toplevel_problem(repo)
    if subdirectory:
        return [subdirectory], None
    for source in sources:
        try:
            current = _file_sha256(hashed_in / source["path"])
        except OSError:
            current = "missing"
        if current != source["sha256"]:
            return [
                f"gates-source-changed: {source['path']} changed since the commands were approved; "
                "discover the commands again and re-approve them"
            ], None
    return [], repo


def _next_run_number(project: Path, task_id: str) -> int:
    lower = re.escape(task_id.lower())
    numbers = [0]
    for path in (project / ".operations").glob(f"gates-{task_id.lower()}-*.json"):
        found = re.fullmatch(rf"gates-{lower}-(\d+)\.json", path.name)
        numbers.extend(int(found.group(1)) for _ in [0] if found)
    notes = project / "tasks" / f"{task_id}.md"
    if notes.is_file():
        numbers.extend(
            int(item)
            for item in re.findall(rf"research-entry: gates-{lower}-(\d+) -->", notes.read_text(encoding="utf-8"))
        )
    return max(numbers) + 1


def _junit_count(suite: ElementTree.Element, name: str) -> "int | None":
    """One count attribute of a testsuite: absent is 0, anything that is not decimal digits is None (unreadable)."""
    value = suite.get(name, "0")
    return int(value) if value.isdecimal() else None


def _junit_root(path: Path) -> "ElementTree.Element | None":
    """The root of a junit report, or None when the file is missing or is not XML."""
    try:
        return ElementTree.parse(path).getroot()
    except (OSError, ElementTree.ParseError):
        return None


def _junit(path: Path) -> "tuple[int, int, int] | None":
    """(test cases run, test files, cases skipped) of a junit report, or None when it is missing or unreadable.

    A skipped case (an xfail included) is not a case that ran: pytest counts it in `tests`.
    """
    root = _junit_root(path)
    if root is None:
        return None
    suites = list(root.iter("testsuite"))
    counts = [(_junit_count(suite, "tests"), _junit_count(suite, "skipped")) for suite in suites]
    if any(total is None or skipped is None for total, skipped in counts):
        return None
    total = sum(item[0] or 0 for item in counts)
    skipped = sum(item[1] or 0 for item in counts)
    files = {case.get("file") or str(case.get("classname", "")).rsplit(".", 1)[0] for case in root.iter("testcase")}
    return max(total - skipped, 0), len(files), skipped


def _gate_outcome(command: dict[str, Any], attempt: "dict[str, Any] | None") -> "tuple[bool, str]":
    if attempt is None:
        return (
            False,
            f"gate-not-run: {command['id']} ({command['kind']}) did not run; an earlier gate stopped the batch",
        )
    if attempt.get("status") != "recorded":
        return (
            False,
            f"gate-failed: {command['id']} ({command['kind']}) {attempt.get('status')}: {attempt.get('error', '')}",
        )
    code = attempt["result"]["exit_code"]
    if code != 0:
        return False, f"gate-failed: {command['id']} ({command['kind']}) exited with exit {code}"
    return True, ""


def _record_failures(scan: list[dict[str, Any]]) -> list[str]:
    return [
        f"{item['code']}: {item['file']}:{item['line']} {item['detail']}"
        if item["line"]
        else f"{item['code']}: {item['file']} {item['detail']}"
        for item in scan
    ]


COVERAGE_OWN_FILES = (".coveragerc", ".coveragerc.toml")
COVERAGE_PROBE_FILES = ("setup.cfg", "tox.ini", "pyproject.toml")
DEFAULT_COV_CONFIG = ".coveragerc"
PYTEST_CONFIG_FILES = (
    "pyproject.toml",
    "pytest.toml",
    ".pytest.toml",
    "pytest.ini",
    ".pytest.ini",
    "tox.ini",
    "setup.cfg",
)
PYTEST_TABLE_TOML = ("pytest.toml", ".pytest.toml")
FLOOR_OPTION = "--cov-fail-under"


def _config_text(path: Path, required: bool = False) -> "str | None":
    """The text of a config file; None when it is missing and not `required`. A file that cannot be read raises
    ValueError."""
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        if required:
            raise ValueError(f"{path} does not exist") from None
        return None
    except (OSError, ValueError) as exc:
        raise ValueError(f"{path} cannot be read: {exc}") from exc


def _config_table(path: Path, section: str, required: bool = False) -> dict[str, Any]:
    """One table of a config file read with the standard library: TOML by suffix (dotted section), else INI.

    A missing file is an empty table unless `required`; a file that cannot be read or parsed raises ValueError.
    """
    text = _config_text(path, required)
    if text is None:
        return {}
    try:
        if path.suffix == ".toml":
            table: Any = tomllib.loads(text)
            for key in section.split("."):
                table = table.get(key, {}) if isinstance(table, dict) else {}
            return table if isinstance(table, dict) else {}
        parser = configparser.ConfigParser(interpolation=None)
        parser.read_string(text)
        return dict(parser[section]) if parser.has_section(section) else {}
    except (ValueError, configparser.Error) as exc:
        raise ValueError(f"{path} cannot be parsed: {exc}") from exc


def _floor_number(value: object, where: str) -> float:
    """A coverage floor as a number from 0 to 100; a bool, a non-number or a value out of range is refused."""
    number: "float | None" = None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        number = float(value)
    elif isinstance(value, str):
        try:
            number = float(value)
        except ValueError:
            number = None
    if number is None or not 0 <= number <= 100:
        raise ValueError(f"{where}: {value!r} is not a number from 0 to 100")
    return number


def _option_values(args: list[str], short: str, long: str) -> list[str]:
    """Every value given to one pytest option, in `-o v`, `-ov`, `--opt v` and `--opt=v` spellings."""
    values: list[str] = []
    for position, item in enumerate(args):
        if item == long or (short and item == short):
            if position + 1 >= len(args):
                raise ValueError(f"{item} has no value")
            values.append(args[position + 1])
        elif item.startswith(f"{long}="):
            values.append(item[len(long) + 1 :])
        elif short and item.startswith(short) and not item.startswith("--"):
            values.append(item[len(short) :])
    return values


def _token_floors(tokens: list[str], where: str) -> list[float]:
    """The values of `--cov-fail-under=N` and `--cov-fail-under N` among argument tokens."""
    return [_floor_number(value, f"{where} {FLOOR_OPTION}") for value in _option_values(tokens, "", FLOOR_OPTION)]


def _addopts_tokens(raw: object, where: str) -> list[str]:
    """The arguments of an `addopts` value: a string, or a list of strings each split like a string."""
    if isinstance(raw, str):
        return shlex.split(raw)
    if isinstance(raw, list) and all(isinstance(item, str) for item in raw):
        return [token for item in raw for token in shlex.split(item)]
    raise ValueError(f"{where}: addopts must be a string or a list of strings")


def _coverage_sections(name: str, own: bool) -> tuple[str, ...]:
    """The tables coverage reads `fail_under` from. A file it is told to use is its own and takes the bare table
    too; a file it only probes (`pyproject.toml`, `setup.cfg`, `tox.ini`) takes the prefixed one alone."""
    prefixed = "tool.coverage.report" if name.endswith(".toml") else "coverage:report"
    return ("report", prefixed) if own else (prefixed,)


def _pytest_sections(name: str) -> tuple[str, ...]:
    """The tables pytest reads `addopts` from: `[pytest]` for pytest.toml and .pytest.toml, the pyproject tables
    for any other TOML file, `[tool:pytest]` for any `.cfg` file."""
    if name.endswith(".toml") and name not in PYTEST_TABLE_TOML:
        return ("tool.pytest", "tool.pytest.ini_options")
    return ("tool:pytest",) if name.endswith(".cfg") else ("pytest",)


def _pytest_file_declares(path: Path) -> bool:
    """Whether one config file declares pytest configuration by presence, parsing it first so a file that
    cannot be read or parsed fails closed with ValueError. `pytest.ini` and `.pytest.ini` declare by file
    presence, even empty; every other file declares when its pytest section or table is present, even empty;
    a missing file declares nothing."""
    text = _config_text(path)
    if text is None:
        return False
    try:
        if path.suffix == ".toml":
            parsed: Any = tomllib.loads(text)
            for section in _pytest_sections(path.name):
                table = parsed
                for key in section.split("."):
                    table = table.get(key) if isinstance(table, dict) else None
                if isinstance(table, dict):
                    return True
            return False
        parser = configparser.ConfigParser(interpolation=None)
        parser.read_string(text)
    except (ValueError, configparser.Error) as exc:
        raise ValueError(f"{path} cannot be parsed: {exc}") from exc
    if path.name in ("pytest.ini", ".pytest.ini"):
        return True
    return any(parser.has_section(section) for section in _pytest_sections(path.name))


def _declares_pytest(directory: Path) -> bool:
    """Whether a directory declares pytest configuration of its own, by presence per file
    (`_pytest_file_declares`): a present `pytest.ini` or `.pytest.ini` even when empty, or a present pytest
    section or table in any other default file, even empty. A bare `pyproject.toml` declares nothing."""
    for name in PYTEST_CONFIG_FILES:
        if _pytest_file_declares(directory / name):
            return True
    return False


def _cov_config_files(names: list[str]) -> list[str]:
    """The `--cov-config` names that name a file at all: pytest-cov's own default `.coveragerc` is no name."""
    return [name for name in names if name != DEFAULT_COV_CONFIG]


def _coverage_files(named: list[str]) -> list[tuple[str, bool, bool]]:
    """Every coverage file to read as (name, own, required), at one base.

    `COVERAGE_RCFILE` is not read: a recorded command runs with the allowlist of
    `workspace_lib.EVIDENCE_ENVIRONMENT_VARIABLES`, which does not carry it, so coverage in that command never
    sees the file and a floor from it would judge an option the command does not use.
    """
    return [
        *((name, True, False) for name in COVERAGE_OWN_FILES),
        *((name, False, False) for name in COVERAGE_PROBE_FILES),
        *((name, True, True) for name in _cov_config_files(named)),
    ]


def _coverage_floors(base: Path, named: list[str]) -> list[float]:
    """`fail_under` of the coverage config files of one base, and of every file named by `--cov-config` there."""
    floors: list[float] = []
    for name, own, required in _coverage_files(named):
        path = base / name
        for section in _coverage_sections(path.name, own):
            value = _config_table(path, section, required).get(FLOOR_KEYS[0])
            if value is not None:
                floors.append(_floor_number(value, f"{name} fail_under"))
    return floors


def _file_addopts(base: Path, named: list[str], defaults: bool = True) -> list[tuple[object, str]]:
    """The `addopts` values of one base's pytest config files: the default names, when `defaults`, and `named`."""
    names = [*((name, False) for name in PYTEST_CONFIG_FILES)] if defaults else []
    sources: list[tuple[object, str]] = []
    for name, required in [*names, *((name, True) for name in named)]:
        path = base / name
        for section in _pytest_sections(path.name):
            raw = _config_table(path, section, required).get(OPTION_KEYS[0])
            if raw is not None:
                sources.append((raw, name))
    return sources


def _addopts_sources(base: Path) -> list[tuple[object, str]]:
    """Every `addopts` value pytest could read at one base's default config files, with where it came from.

    `PYTEST_ADDOPTS` is not read: a recorded command runs with the allowlist of
    `workspace_lib.EVIDENCE_ENVIRONMENT_VARIABLES`, which does not carry it, so pytest in that command never
    sees the variable and the gate must not add a `--cov` scope or a floor from it.
    """
    return _file_addopts(base, [])


def _named_addopts_sources(base: Path, args: list[str]) -> list[tuple[object, str]]:
    """The `addopts` of the files the command itself names with `-c`, and of its `-o` overrides, at its directory."""
    sources: list[tuple[object, str]] = list(
        _file_addopts(base, _option_values(args, "-c", "--config-file"), defaults=False)
    )
    for item in _option_values(args, "-o", "--override-ini"):
        key, _, value = item.partition("=")
        if key == OPTION_KEYS[0]:
            sources.append((value, f"-o {item}"))
    return sources


def _addopts_groups(base: Path) -> list[tuple[list[str], str]]:
    """The arguments of every default `addopts` source of one base, with where each came from."""
    return [(_addopts_tokens(raw, where), where) for raw, where in _addopts_sources(base)]


def _named_addopts_groups(base: Path, args: list[str]) -> list[tuple[list[str], str]]:
    """The arguments of the command's own `-c`/`-o` addopts sources, at its own directory."""
    return [(_addopts_tokens(raw, where), where) for raw, where in _named_addopts_sources(base, args)]


def _pytest_floors(groups: list[tuple[list[str], str]]) -> list[float]:
    return [floor for tokens, where in groups for floor in _token_floors(tokens, where)]


def _cov_config_names(args: list[str], groups: list[tuple[list[str], str]]) -> list[str]:
    """The `--cov-config` values of every `addopts` source and of the command line."""
    sets = [args, *(tokens for tokens, _ in groups)]
    return [name for tokens in sets for name in _option_values(tokens, "", "--cov-config")]


def _command_directory(repo: Path, argv: list[str]) -> Path:
    """The directory the command's own argv-named files resolve at: its `--directory` inside the repository,
    else the root.

    `coverage_prefix` cleans the name, so an absolute or escaping directory names none of its own and resolves
    at the root. A name it keeps can still leave the repository once resolved, through an interior `..`: that
    directory is not this repository's either.
    """
    prefix = coverage_prefix(argv)
    if not prefix:
        return repo
    root = repo.resolve()
    member = (repo / prefix).resolve()
    return member if member.is_relative_to(root) else repo


def _pytest_base(repo: Path, argv: list[str]) -> Path:
    """The nearest directory from the command's own up to the root that declares pytest configuration.

    pytest searches upward from where it runs for its config file, so a member with none inherits the root's
    `addopts`. A present but empty config is the member's own and stops the walk, contributing no `addopts`;
    a bare `pyproject.toml` declares nothing, so the walk goes past it; when no directory declares anything
    the root is the base.
    """
    root = repo.resolve()
    directory = _command_directory(repo, argv).resolve()
    while True:
        if _declares_pytest(directory):
            return directory
        if directory == root:
            return root
        directory = directory.parent


def repo_fail_under(repo: Path, argv: list[str]) -> "float | None":
    """The repository's own line-coverage floor: the maximum of every `fail_under` and `--cov-fail-under` found
    for the command, plus the approved argv's own.

    Two bases are read. pytest searches upward for its config, so the `addopts` (and the `--cov` and
    `--cov-config` names in them) come from `_pytest_base`: the nearest directory from the command's own up to
    the root that declares pytest configuration by presence (see the `_pytest_file_declares` picker).
    coverage reads its config at the command's working directory
    only, so `fail_under` and the default coverage files come from `_command_directory`: a member with no
    coverage config has no floor, while the root command still reads the root floor. The command's own `-c`,
    `-o` and `--cov-config` files stay at its directory. It does not read `PYTEST_ADDOPTS` or
    `COVERAGE_RCFILE`: a recorded command runs with the allowlist of
    `workspace_lib.EVIDENCE_ENVIRONMENT_VARIABLES`, which carries neither, so a value in the caller's shell
    never reaches the command and must not raise or lower the floor judged here.
    None means no floor anywhere. Fail closed: ValueError when a file does not parse, a named file is missing or a
    value is not a number from 0 to 100.
    """
    args = argv[_pytest_position(argv) + 1 :]
    if "--" in args:
        args = args[: args.index("--")]
    command = _command_directory(repo, argv)
    groups = [*_addopts_groups(_pytest_base(repo, argv)), *_named_addopts_groups(command, args)]
    floors = [
        *_coverage_floors(command, _cov_config_names(args, groups)),
        *_pytest_floors(groups),
    ]
    floors += _token_floors(args, "argv")
    return max(floors, default=None)


def _line_totals(report: object) -> "tuple[int, int] | None":
    """Covered lines and statements of a coverage JSON when both are integers."""
    totals = report.get("totals") if isinstance(report, dict) else None
    if not isinstance(totals, dict):
        return None
    covered, statements = totals.get(LINE_TOTAL_KEYS[0]), totals.get(LINE_TOTAL_KEYS[1])
    if isinstance(covered, bool) or isinstance(statements, bool):
        return None
    return (covered, statements) if isinstance(covered, int) and isinstance(statements, int) else None


def line_floor_failures(report: object, floor: float, label: str, floor_label: "str | None" = None) -> list[str]:
    """Failures when the line percent of a coverage JSON is below `floor`; branches are not counted.

    `label` names the command, and `floor_label` adds where the floor was read, for the failure sentence alone.
    """
    found = _line_totals(report)
    if found is None:
        return [f"coverage-format: {label} report totals lack integer {' and '.join(LINE_TOTAL_KEYS)}"]
    covered, statements = found
    if covered * 100 >= floor * statements:
        return []
    percent = int(1000 * covered / statements) / 10
    return [
        f"gate-failed: line coverage {percent:.1f}% ({covered} of {statements} statements) is below the "
        f"repository floor {floor:g} ({floor_label or label})"
    ]


def _floor_read_label(repo: Path, argv: list[str]) -> str:
    """Where the floor was read, for the failure sentence: the command's directory and the pytest base, named."""
    root = repo.resolve()
    command = _command_directory(repo, argv).resolve()
    bases: list[Path] = []
    for base in (command, _pytest_base(repo, argv)):
        if base not in bases:
            bases.append(base)
    names: list[str] = []
    for base in bases:
        if base == root:
            names.append("the repository root")
        elif base == command:
            names.append("the command's directory")
        else:
            names.append(base.relative_to(root).as_posix())
    return "floor read at " + " and ".join(names)


def _command_floor_failures(repo: Path, command: dict[str, Any], scratch: Path, first: bool) -> list[str]:
    label = f"tests {command['id']}"
    try:
        read_label = _floor_read_label(repo, command["argv"])
    except ValueError:
        read_label = ""
    floor_label = f"{label}, {read_label}" if read_label else label
    try:
        floor = repo_fail_under(repo, command["argv"])
    except ValueError as exc:
        return [f"gate-failed: cannot read the coverage floor for {floor_label}: {exc}"]
    if floor is None:
        return []
    try:
        report = json.loads((scratch / command["id"] / "coverage.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return [] if first else [f"coverage-format: {label} wrote no readable coverage report"]
    return line_floor_failures(report, floor, label, floor_label)


def _floor_failures(
    repo: Path,
    commands: list[dict[str, Any]],
    outcomes: list[bool],
    scratch: Path,
    scopes: "dict[str, str] | None" = None,
) -> list[str]:
    """The line-floor failures of every tests command that passed and ran `full` (a command with no entry in
    `scopes` did). The first command's unreadable report is already reported by `_measure_tests`."""
    ran = scopes or {}
    tests = [index for index, command in enumerate(commands) if command["kind"] == "tests"]
    return [
        failure
        for index in tests
        if outcomes[index] and ran.get(commands[index]["id"], "full") == "full"
        for failure in _command_floor_failures(repo, commands[index], scratch, index == tests[0])
    ]


def _junit_outcome(command: dict[str, Any], scratch: Path) -> "tuple[int, int, list[str]]":
    """The test cases and files one tests command's junit report counts, and the failures it implies."""
    path = scratch / command["id"] / "junit.xml"
    counts = _junit(path)
    if counts is None:
        cause = (
            "left a junit report that is missing or not XML"
            if _junit_root(path) is None
            else "wrote a junit report whose tests or skipped attribute is not a whole number"
        )
        return 0, 0, [f"gate-failed: tests {command['id']} {cause}, so no test case was counted"]
    failures = []
    if counts[0] == 0:
        skipped = f" ({counts[2]} skipped)" if counts[2] else ""
        failures.append(f"gate-failed: tests {command['id']} ran 0 test cases{skipped}")
    return counts[0], counts[1], failures


def _coverage_union(
    repo: Path,
    commands: list[dict[str, Any]],
    outcomes: list[bool],
    scratch: Path,
    changes: list[FileChange],
    scopes: "dict[str, str] | None" = None,
) -> "_CoverageUnion":
    """Diff coverage over every passed `full` tests command's report, each with its own prefix.

    `report_read` is True when at least one coverage report was read.
    """
    ran = scopes or {}
    reports: list[tuple[object, str]] = []
    failures: list[str] = []
    for index, command in enumerate(commands):
        if command["kind"] != "tests" or not outcomes[index] or ran.get(command["id"], "full") != "full":
            continue
        try:
            report: object = json.loads((scratch / command["id"] / "coverage.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            failures.append(f"coverage-format: tests {command['id']} wrote no readable coverage report")
            continue
        reports.append((report, coverage_prefix(command["argv"])))
    if not reports:
        return _CoverageUnion(0, 0, failures, False)
    measured = diff_coverage_reports(repo, changes, reports)
    covered, total = measured["covered"], measured["total"]
    failures += measured["failures"]
    if not failures and total and 100.0 * covered / total < DIFF_COVERAGE_FLOOR:
        failures.append(
            f"gate-failed: diff coverage {100.0 * covered / total:.1f}% ({covered} of {total}) is below "
            f"{DIFF_COVERAGE_FLOOR:g}%"
        )
    return _CoverageUnion(covered, total, failures, True)


def _measure_tests(
    repo: Path,
    commands: list[dict[str, Any]],
    outcomes: list[bool],
    scratch: Path,
    changes: list[FileChange],
    scopes: "dict[str, str] | None" = None,
) -> "tuple[dict[str, int], int, int, str | None, list[str]]":
    """Test counts and diff coverage from the reports the tests commands wrote; the failures they imply.

    `scopes` maps a command id to the scope it ran at (no entry means `full`). Coverage and the line floor are
    measured only for a command that ran `full`; the note says so only when a tests command ran `changed` and no
    coverage report was read.
    """
    failures: list[str] = []
    cases = files = 0
    ran = scopes or {}
    indexes = [index for index, command in enumerate(commands) if command["kind"] == "tests"]
    if not indexes:
        return {"files": 0, "cases": 0}, 0, 0, "waived", failures
    for index in indexes:
        command = commands[index]
        if not outcomes[index]:
            continue
        counted, counted_files, problems = _junit_outcome(command, scratch)
        cases += counted
        files += counted_files
        failures += problems
    covered, total, problems, report_read = _coverage_union(repo, commands, outcomes, scratch, changes, scopes)
    failures += problems
    changed_ran = any(ran.get(commands[index]["id"], "full") == "changed" for index in indexes)
    note = CHANGED_NOT_MEASURED if changed_ran and not report_read else None
    return (
        {"files": files, "cases": cases},
        covered,
        total,
        note,
        [*failures, *_floor_failures(repo, commands, outcomes, scratch, scopes)],
    )


class _CoverageUnion(NamedTuple):
    """Diff coverage over the tests commands' reports, and whether at least one report was read."""

    covered: int
    total: int
    problems: list[str]
    report_read: bool


class _ScopePlan(NamedTuple):
    """Where each approved command runs: its scope by id, the tests chosen for each marked tests command, and
    the changed Python files a marked lint, types or format command receives."""

    scopes: dict[str, str]
    selected: dict[str, list[str]]
    changed_py: list[str]


def _path_argument(path: str) -> str:
    """A path as an argument: one that starts with `-` would read as an option, so it goes as `./<path>`."""
    return f"./{path}" if path.startswith("-") else path


def _directory_paths(command: dict[str, Any], paths: list[str]) -> list[str]:
    """`paths` as the command sees them: under its `--directory`/`-C`, relative to it; a path outside it is dropped.

    `coverage_prefix` is the one resolver for the directory, so every form and spelling it accepts (including
    `-C`, quotes, a leading `./` and a trailing slash) means the same here as it does for the coverage keys. Only
    the argv before the `--` separator is read: an option after it belongs to the tool, not to the command.

    A directory option that is present but names no directory this resolver keeps appends nothing, and the
    command runs full: those paths would be handed to a command whose working directory they do not belong to.
    `.` is the repository root itself; `..` and an absolute path are spellings `_clean_prefix` cannot express
    as a coverage key. With no directory option at all the paths are the command's own and pass unchanged.
    """
    if _directory_option(command["argv"]) is None:
        return paths
    prefix = coverage_prefix(command["argv"])
    if not prefix:
        return []
    under = f"{prefix}/"
    return [path[len(under) :] for path in paths if path.startswith(under)]


def _command_scope(command: dict[str, Any], scope: str, selected: list[str], changed_py: list[str]) -> str:
    """The scope `command` runs at, given the requested `scope`: `full` unless it accepts paths, the request is
    not `full`, and it has something to receive (the selected tests, or the changed Python files)."""
    if scope == "full" or command.get("accepts_paths") is not True:
        return "full"
    return "changed" if _directory_paths(command, selected if command["kind"] == "tests" else changed_py) else "full"


def _command_argv(
    command: dict[str, Any],
    scope: str,
    selected: list[str],
    changed_py: list[str],
    where: Path,
    repo: "Path | None" = None,
) -> list[str]:
    """The argv of one run. `full` is the approved argv, a tests command with the coverage options.
    `changed` adds the tool's coverage-off option and the junit file before any `--` after the pytest token, then the
    selected tests; a marked lint, types or format command gets the changed Python files. `repo` lets a tests command
    read the repository's `addopts` before it adds a coverage scope."""
    argv = command["argv"]
    if _command_scope(command, scope, selected, changed_py) == "full":
        return tests_argv(argv, where, repo) if command["kind"] == "tests" else argv
    if command["kind"] == "tests":
        cut = _separator(argv)
        options = [WEAKENING_FLAGS[0], f"--junitxml={where}/junit.xml"]
        return [*argv[:cut], *options, *argv[cut:], *map(_path_argument, _directory_paths(command, selected))]
    return [*argv, *map(_path_argument, _directory_paths(command, changed_py))]


def _start_commit(repo: Path, started: object) -> str:
    """The newest commit on HEAD at or before `started` (a task's `started_at`); empty when it cannot be found."""
    if not isinstance(started, str):
        return ""
    try:
        moment = datetime.fromisoformat(started.replace("Z", "+00:00"))
        return _git(repo, "rev-list", "-1", f"--before={moment.isoformat()}", "HEAD")
    except (ValueError, WorkspaceError):
        return ""


def _existing_python(repo: Path, changes: list[FileChange]) -> list[str]:
    return sorted(item.path for item in changes if item.path.endswith(".py") and (repo / item.path).is_file())


def _selections(
    repo: Path, commands: list[dict[str, Any]], wanted: dict[str, str], changes: list[FileChange]
) -> dict[str, list[str]]:
    """The tests chosen for each marked tests command that is to run `changed`, by command id."""
    classified = [Change(item.path, classify_file(item.path), item.status == "deleted") for item in changes]
    return {
        command["id"]: select(repo, classified, command.get("tests_dir", "tests/"))
        for command in commands
        if command["kind"] == "tests" and command.get("accepts_paths") is True and wanted[command["id"]] == "changed"
    }


def _plan_scopes(
    state: dict[str, Any],
    gates: dict[str, Any],
    task_id: str,
    repo: Path,
    commands: list[dict[str, Any]],
    requested: "str | None",
) -> _ScopePlan:
    """The scope of every command: the request's, else the command's, else `changed`, then the rules of
    `_command_scope`. The changes are read, from the task's start commit, only when a command could run `changed`."""
    wanted = {command["id"]: requested or command.get("scope", "changed") for command in commands}
    selected: dict[str, list[str]] = {}
    changed_py: list[str] = []
    if any(command.get("accepts_paths") is True and wanted[command["id"]] == "changed" for command in commands):
        task = next(item for item in state["tasks"] if item.get("id") == task_id)
        changes = changed_files(repo, _start_commit(repo, task.get("started_at")) or gates["base_commit"])
        changed_py = _existing_python(repo, [item for item in changes if item.status != "deleted"])
        selected = _selections(repo, commands, wanted, changes)
    scopes = {
        command["id"]: _command_scope(command, wanted[command["id"]], selected.get(command["id"], []), changed_py)
        for command in commands
    }
    return _ScopePlan(scopes, selected, changed_py)


def _gate_checks(
    commands: list[dict[str, Any]], plan: _ScopePlan, scratch: Path, task_id: str, repo: Path
) -> list[dict[str, Any]]:
    """The `verify` checks of a run, one per command, each with its own scratch directory."""
    checks = []
    for command in commands:
        where = scratch / command["id"]
        where.mkdir()
        checks.append(
            {
                "task": task_id,
                "cwd": str(repo),
                "timeout": TESTS_TIMEOUT if command["kind"] == "tests" else GATE_TIMEOUT,
                "argv": _command_argv(
                    command,
                    plan.scopes[command["id"]],
                    plan.selected.get(command["id"], []),
                    plan.changed_py,
                    where,
                    repo,
                ),
            }
        )
    return checks


def _attempt_code(attempt: dict[str, Any]) -> "int | None":
    """The exit code of a recorded attempt, else None."""
    result = attempt.get("result")
    return result.get("exit_code") if attempt.get("status") == "recorded" and isinstance(result, dict) else None


def _first_failure(attempts: list[dict[str, Any]]) -> int:
    """The exit status of the run: the first non-zero in command order, or 0. A command that never
    launched has no exit code, so it counts as 1."""
    for attempt in attempts:
        code = _attempt_code(attempt)
        if code:
            return code
        if code is None:
            return 1
    return 0


def _ordered_output(
    commands: list[dict[str, Any]], attempts: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Each command's captured output, in command order however the commands finished."""
    return [
        {"id": command["id"], "exit_code": _attempt_code(attempt), "lines": attempt.get("lines", [])}
        for command, attempt in zip(commands, attempts, strict=True)
    ]


def _parallel_attempt(
    project: Path,
    path: Path,
    journal: dict[str, Any],
    write_lock: threading.Lock,
    attempt: dict[str, Any],
    check: dict[str, Any],
    coverage_lock: "Path | None",
) -> dict[str, Any]:
    """Run one command in this thread, journaling it as `verify` would; return its attempt.

    A tests command takes `coverage_lock` first: pytest-cov writes one `.coverage` data file in the
    repository, so two at once corrupt it. Its JSON report is still its own file in its scratch directory.
    """

    def save(observation: "dict[str, Any] | None" = None, **fields: Any) -> None:
        with write_lock:
            if observation is not None:
                attempt.update(observation)
            attempt.update(fields)
            atomic_write_json(path, journal)

    lock = DirectoryLock(coverage_lock, timeout=TESTS_TIMEOUT + 60) if coverage_lock else nullcontext()
    try:
        with lock:
            record_evidence_result(
                project,
                check.get("task"),
                check["argv"],
                timeout=check.get("timeout", 300),
                cwd=Path(check["cwd"]) if "cwd" in check else None,
                observe=save,
            )
    except WorkspaceError as error:
        save(error=str(error), status="rejected" if attempt["status"] == "not_started" else attempt["status"])
    else:
        save(status="recorded")
    return attempt


def _parallel_checks(
    project: Path, run: str, commands: list[dict[str, Any]], checks: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Run every command at once, each in its own thread and process, and journal them in command order.

    Each command has its own scratch directory, so its coverage report is its own file, merged by
    `_measure_tests` only after all of them finish; the tests commands alone take turns, since
    pytest-cov writes one `.coverage` data file in the repository. The returned attempts are in command
    order, not completion order, so the verdict never depends on timing.
    """
    path = project / ".operations" / f"{run}.json"
    journal: dict[str, Any] = {
        "kind": "checks",
        "id": run,
        "signature": commands_sha256(commands),
        "complete": False,
        "attempts": [{"index": index, "status": "not_started"} for index in range(len(checks))],
    }
    atomic_write_json(path, journal)
    write_lock = threading.Lock()
    coverage_lock = project / ".operations" / "gates-coverage.lock"
    with ThreadPoolExecutor(max_workers=max(len(checks), 1)) as pool:
        futures = [
            pool.submit(
                _parallel_attempt,
                project,
                path,
                journal,
                write_lock,
                journal["attempts"][index],
                check,
                coverage_lock if command["kind"] == "tests" else None,
            )
            for index, (command, check) in enumerate(zip(commands, checks, strict=True))
        ]
        attempts = [future.result() for future in futures]
    journal["attempts"] = attempts
    journal["complete"] = True
    atomic_write_json(path, journal)
    return attempts


def _record_scope(commands: list[dict[str, Any]], plan: _ScopePlan) -> "tuple[str, list[str]]":
    """The scope of the whole run (`changed` when any command ran `changed`) and the tests the argv carried.

    A `changed` command records only the paths its argv appended: its selection resolved against its
    `--directory`/`-C`, as `_command_argv` resolves it, then spelled repository-relative again with the
    command's `coverage_prefix`. Without a directory option the paths stay as they are, and an inexpressible
    directory contributes nothing, so the record reads `full`.
    """
    ran = "full"
    chosen: set[str] = set()
    for command in commands:
        if plan.scopes[command["id"]] != "changed":
            continue
        ran = "changed"
        prefix = coverage_prefix(command["argv"])
        for path in _directory_paths(command, plan.selected.get(command["id"], [])):
            chosen.add(f"{prefix}/{path}" if prefix else path)
    return ran, sorted(chosen)


def record_scope(record: dict[str, Any]) -> str:
    """The scope a gate record was made at; a record from before this field reads `full`."""
    return str(record.get("scope", "full"))


def _with_selection(result: dict[str, Any], selected: list[str]) -> dict[str, Any]:
    """`result` with the selected tests when the run chose some."""
    if selected:
        result["selected"] = selected
    return result


def _run_locked(
    project: Path, state: dict[str, Any], gates: dict[str, Any], task_id: str, repo: Path, scope: "str | None" = None
) -> dict[str, Any]:
    number = _next_run_number(project, task_id)
    run = f"gates-{task_id.lower()}-{number}"
    scratch = project / SCRATCH / run
    scratch.mkdir(parents=True)
    commands: list[dict[str, Any]] = gates["commands"]
    task = next(item for item in state["tasks"] if item.get("id") == task_id)
    try:
        attempts: list[dict[str, Any]] = []
        plan = _plan_scopes(state, gates, task_id, repo, commands, scope)
        cached = _cached_run(project, gates, task_id, repo, scope, commands, plan)
        if cached is not None:
            return cached
        if commands:
            checks = _gate_checks(commands, plan, scratch, task_id, repo)
            attempts = _parallel_checks(project, run, commands, checks)
        else:
            atomic_write_json(
                project / ".operations" / f"{run}.json", {"kind": "scan", "id": run, "complete": True, "attempts": []}
            )
        outcomes: list[bool] = []
        failures: list[str] = []
        for index, command in enumerate(commands):
            passed, message = _gate_outcome(command, attempts[index] if index < len(attempts) else None)
            outcomes.append(passed)
            if message:
                failures.append(message)
        changes = changed_files(repo, gates["base_commit"])
        tests, covered, total, note, test_failures = _measure_tests(
            repo, commands, outcomes, scratch, changes, plan.scopes
        )
        findings, info = scan_changes(repo, changes)
        findings += scan_config(repo, gates["base_commit"], changes)
        measured = not test_failures and all(
            passed for command, passed in zip(commands, outcomes, strict=True) if command["kind"] == "tests"
        )
        if total == 0 and note is None and measured:
            info.append(
                {
                    "code": "no-executable-lines",
                    "file": "",
                    "line": 0,
                    "detail": "no changed executable Python lines, so diff coverage measured nothing",
                }
            )
        complexity = touched_complexity(repo, changes, _task_paths(state, task, repo) or None)
        failures += test_failures + _record_failures(findings) + complexity.pop("failures")
        failures += [
            f"gate-failed: complexity {item['complexity']} over {COMPLEXITY_LIMIT} in {item['function']} "
            f"({item['file']}:{item['line']})"
            for item in complexity["over_limit"]
        ]
        tree = head_tree(repo, gates["base_commit"])
        ran_scope, selected = _record_scope(commands, plan)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
        try:
            (project / SCRATCH).rmdir()
        except OSError:
            pass
    timed = {
        command["id"]: attempts[index]["ms"]
        for index, command in enumerate(commands)
        if index < len(attempts) and "ms" in attempts[index]
    }
    record = observe.build_record(
        task=task_id,
        base_commit=gates["base_commit"],
        head_tree=tree,
        run=run,
        commands_sha256=commands_sha256(commands),
        files=[
            {
                "path": item.path,
                "added": len(item.added),
                "removed": item.removed,
                "language": language_of(item.path),
                "kind": classify_file(item.path),
            }
            for item in changes
        ],
        tests=tests,
        covered=covered,
        total=total,
        complexity=complexity,
        scan={"findings": findings, "info": info},
        failures=failures,
        note=note,
        durations_ms=timed or None,
        scope=ran_scope,
        selected=selected or None,
    )
    problems = observe.validate_record(record)
    if problems:
        raise WorkspaceError("gate record is malformed: " + "; ".join(problems))
    path = project / OBSERVABILITY / f"{task_id}.json"
    path.parent.mkdir(exist_ok=True)
    atomic_write_json(path, record)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    append_record(
        project,
        "finding",
        f"head_tree={tree} run={run} record_sha256={digest}",
        task_id=task_id,
        entry_id=run,
    )
    _store_cache(project, commands, tree, task_id, run, digest, failures, ran_scope)
    return _with_selection(
        {
            "task": task_id,
            "run": run,
            "scope": ran_scope,
            "passed": not failures,
            "exit_code": _first_failure(attempts),
            "failures": failures,
            "output": _ordered_output(commands, attempts),
            "gates": [
                {"id": command["id"], "kind": command["kind"], "passed": outcomes[index]}
                for index, command in enumerate(commands)
            ],
            "evidence": [item["result"]["record_id"] for item in attempts if item.get("status") == "recorded"],
            "tests": tests,
            "diff_coverage": record["diff_coverage"],
            "complexity": complexity,
            "scan": record["scan"],
            "head_tree": tree,
            "record": f"{OBSERVABILITY}/{task_id}.json",
            "record_sha256": digest,
        },
        selected,
    )


def _scope_input(request: dict[str, Any]) -> "str | None":
    """The `scope` of a `gate-run` request: `changed` or `full`, or None when the request names none."""
    if "scope" not in request:
        return None
    if request["scope"] not in SCOPES:
        raise WorkspaceError("gate-run scope must be changed or full: `full` runs every test with coverage")
    return str(request["scope"])


def _run_status_error(task: dict[str, Any], scope: "str | None") -> "str | None":
    """Why `gate-run` refuses `task` for `scope`; None when it may run.

    A `changed` run needs a RUNNING task because it selects tests from the task's changes. A `full` run is
    tree-wide, so a terminal code task may produce one: after a merge-up every task is terminal, and the merge
    record still needs a passing full run on the merged tree.
    """
    status = task["status"]
    if status == "RUNNING" or (scope == "full" and status in TERMINAL_TASK_STATUSES):
        return None
    return f"task {task['id']} is {status}; start it with `task start` before gate-run"


def gates_run(project_dir: Path, request: dict[str, Any], *, lock_timeout: float = 5.0) -> dict[str, Any]:
    """`gate-run`: run the approved gates for a RUNNING task, or a full run on a terminal one, and record it.

    It runs the approved commands in parallel, each in its own process, and holds only a per-task lock,
    never `.project.lock`, while they run. A passing full run is cached by tree, command set and tool version;
    a later full run on the same key returns the cached result. The record and the finding it leaves are what
    the finish gate reads.
    """
    project = project_dir.resolve()
    schema_input(request, "gate-run")
    scope = _scope_input(request)
    task_id = string_input(request["task"], "task")
    state = _load_state(project)
    task = next((item for item in state["tasks"] if item.get("id") == task_id), None)
    if task is None:
        raise WorkspaceError(f"unknown task: {task_id}")
    gates = state.get("gates")
    if not isinstance(gates, dict) or not gates.get("enabled"):
        raise WorkspaceError(
            "gates-not-approved: this project has no enabled gates; "
            "approve commands with `workflow <project-dir> gates`"
        )
    status_error = _run_status_error(task, scope)
    if status_error:
        raise WorkspaceError(status_error)
    if not is_code_task(task, named_roots=recorded_root_paths(state)):
        raise WorkspaceError(
            f"gates-not-code-task: task {task_id} is not a code task (a local_write task with a non-prose file in a "
            "target or named repository root output), so its outputs are not judged by the gates; if its work has "
            "become code, skip the task and add a new one that declares the code outputs"
        )
    if GATE_NO_REPOSITORY in _waiver_of(gates).get("kinds", []):
        return {
            "task": task_id,
            "passed": True,
            "failures": [],
            "skipped": f"{GATE_NO_REPOSITORY} waiver: nothing to run",
        }
    problems, repo = _setup_problems(state, gates, task)
    if problems:
        raise WorkspaceError("; ".join(problems))
    assert repo is not None  # no problem means a worktree was chosen
    (project / ".operations").mkdir(exist_ok=True)
    with DirectoryLock(project / ".operations" / f"gates-{task_id.lower()}.lock", timeout=lock_timeout):
        return _run_locked(project, state, _effective_gates(state, gates, repo), task_id, repo, scope)


# --- the finish check -------------------------------------------------------------------------------------------

REMEDY = "start the task, run gate-run, then finish"


def _latest_finding(project: Path, task_id: str) -> "tuple[int, re.Match[str] | None]":
    """The newest `gates-<task>-<n>` finding in the task notes and its parsed one-line body; (0, None) when none."""
    path = project / "tasks" / f"{task_id}.md"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return 0, None
    marker = re.compile(rf"<!-- research-entry: gates-{re.escape(task_id.lower())}-(\d+) -->")
    found = list(marker.finditer(text))
    if not found:
        return 0, None
    last = max(found, key=lambda item: int(item.group(1)))
    end = min((item.start() for item in found if item.start() > last.start()), default=len(text))
    return int(last.group(1)), FINDING.search(text[last.end() : end])


def gate_remedy(task_id: str) -> str:
    """The exact command that records a passing full run of `task_id`, and the step after it."""
    return (
        "start the task, run `research-project workflow <project-dir> gate-run -` with "
        f'{{"task": "{task_id}", "scope": "full"}}, then finish'
    )


def _record_problems(
    project: Path, task_id: str, gates: dict[str, Any], run: str, line: "re.Match[str]",
) -> "tuple[list[str], dict[str, Any] | None]":
    """Why the record of `run` cannot be trusted, and the record when it can."""
    remedy = gate_remedy(task_id)
    path = project / OBSERVABILITY / f"{task_id}.json"
    try:
        data = path.read_bytes()
    except OSError:
        return [f"gate-not-run: the record {OBSERVABILITY}/{task_id}.json is missing; {remedy}"], None
    if hashlib.sha256(data).hexdigest() != line.group("record"):
        return [f"gate-failed: the record changed since the run {run}; {remedy}"], None
    try:
        record = json.loads(data)
    except ValueError:
        record = None
    malformed = observe.validate_record(record)
    if malformed or not isinstance(record, dict):
        return [f"gate-failed: the record is malformed ({malformed[0]}); {remedy}"], None
    if record["run"] != run or record["task"] != task_id:
        return [f"gates-stale: the record belongs to run {record['run']}, not {run}; {remedy}"], None
    if record["commands_sha256"] != commands_sha256(gates["commands"]) or record["base_commit"] != gates["base_commit"]:
        return [f"gates-stale: the approved commands or the base changed since run {run}; {remedy}"], None
    return [], record


def _tree_problems(
    project: Path, task_id: str, gates: dict[str, Any], repo: Path, run: str, line: "re.Match[str]",
    record: dict[str, Any],
) -> list[str]:
    """Why the record of `run` no longer describes this tree; empty when it does."""
    remedy = gate_remedy(task_id)
    problems = _journal_problems(project, run, gates["commands"], task_id)
    if problems:
        return problems
    if record["failures"]:
        return list(record["failures"])
    if head_tree(repo, gates["base_commit"]) != line.group("tree") or record["head_tree"] != line.group("tree"):
        return [f"gates-stale: the tree changed since run {run}; {remedy}"]
    return []


def _run_problems(project: Path, task_id: str, gates: dict[str, Any], repo: Path) -> list[str]:
    """Why the newest recorded run of `task_id` does not satisfy the gates; empty when it does."""
    number, line = _latest_finding(project, task_id)
    if number == 0:
        return [f"gate-not-run: no gate run is recorded for {task_id}; {gate_remedy(task_id)}"]
    if line is None:
        return [
            f"gate-not-run: the finding gates-{task_id.lower()}-{number} cannot be read; {gate_remedy(task_id)}"
        ]
    run = line.group("run")
    problems, record = _record_problems(project, task_id, gates, run, line)
    if problems or record is None:
        return problems
    return _tree_problems(project, task_id, gates, repo, run, line, record)


def _journal_problems(project: Path, run: str, commands: list[dict[str, Any]], task_id: str) -> list[str]:
    remedy = gate_remedy(task_id)
    path = project / ".operations" / f"{run}.json"
    if not path.is_file():
        return [f"gate-not-run: the run journal {run} is missing; {remedy}"]
    try:
        journal = load_json(path)
    except (OSError, WorkspaceError, ValueError):
        return [f"gate-failed: the run journal {run} cannot be read; {remedy}"]
    attempts = journal.get("attempts")
    if (
        not isinstance(attempts, list)
        or journal.get("kind") not in ("checks", "scan")
        or len(attempts) != len(commands)
    ):
        count = len(attempts) if isinstance(attempts, list) else 0
        return [
            f"gate-failed: the run journal holds {count} attempt(s) for {len(commands)} approved command(s); {remedy}"
        ]
    messages = []
    for command, attempt in zip(commands, attempts, strict=True):
        passed, message = _gate_outcome(command, attempt if isinstance(attempt, dict) and "status" in attempt else None)
        if not passed:
            messages.append(message)
    return messages


def _no_repository_waived(gates: dict[str, Any]) -> bool:
    """Whether a `no-repository` waiver stands in for every run of this project."""
    return GATE_NO_REPOSITORY in _waiver_of(gates).get("kinds", [])


def _scope_problems(project: Path, state: dict[str, Any], task: dict[str, Any]) -> list[str]:
    """R-GATE1: the last open code task of the candidate cannot finish on a `changed` run."""
    record, _ = _record_of(project, task["id"])
    if record is None or record_scope(record) != "changed":
        return []
    tasks = state.get("tasks", [])
    named_roots = recorded_root_paths(state)
    if any(
        item.get("id") != task["id"]
        and is_code_task(item, named_roots=named_roots)
        and item.get("status") not in ("DONE", "SKIPPED")
        for item in tasks
    ):
        return []
    return [
        f"gate-scope: the newest gate run of {task['id']} is scope changed and no other code task is open, so "
        'this is the last code task; run gate-run with {"task": "' + task["id"] + '", "scope": "full"}, then finish'
    ]


def gate_findings(project_dir: Path, state: dict[str, Any], task: dict[str, Any]) -> list[str]:
    """Why a gated project refuses `task` becoming DONE; empty when it may.

    `state` is the candidate. Only a code task of a project whose `gates.enabled` is true is judged, and a
    `no-repository` waiver stands in for a run. Otherwise the approval must be sound and the newest run must be
    recorded, pass, match the approved commands and describe the tree as it is now.
    """
    gates = state.get("gates")
    if not isinstance(gates, dict) or gates.get("enabled") is not True or not is_code_task(
        task, named_roots=recorded_root_paths(state)
    ):
        return []
    if _no_repository_waived(gates):
        return []
    problems, repo = _setup_problems(state, gates, task)
    if problems:
        return problems
    assert repo is not None  # no problem means a worktree was chosen
    try:
        project = project_dir.resolve()
        effective = _effective_gates(state, gates, repo)
        return _run_problems(project, task["id"], effective, repo) or _scope_problems(project, state, task)
    except WorkspaceError as error:
        return [f"gates-stale: the tree cannot be read ({error}); {REMEDY}"]


# --- the validation warnings ------------------------------------------------------------------------------------


def _finished_before_approval(gates: dict[str, Any], task: dict[str, Any]) -> bool:
    """Whether `task` finished before the commands were approved; unreadable stamps never excuse a task."""
    approval = gates.get("approval")
    if not isinstance(approval, dict):
        return False
    try:
        approved = datetime.fromisoformat(str(approval["approved_at"]).replace("Z", "+00:00"))
        finished = datetime.fromisoformat(str(task["finished_at"]).replace("Z", "+00:00"))
        return finished < approved
    except (KeyError, ValueError):
        return False


def _record_of(project: Path, task_id: str) -> "tuple[dict[str, Any] | None, str]":
    """The sound record of `task_id` and an empty reason, or no record and why it cannot be trusted.

    Only the record's own soundness is judged: its hash against the newest finding, its shape, and whose it is.
    Whether the tree still matches is the finish gate's question, not a later validation's.
    """
    number, line = _latest_finding(project, task_id)
    name = f"{OBSERVABILITY}/{task_id}.json"
    if number == 0:
        return None, "no gate run is recorded"
    if line is None:
        return None, f"the finding gates-{task_id.lower()}-{number} cannot be read"
    try:
        data = (project / name).read_bytes()
    except OSError:
        return None, f"the record {name} is missing"
    if hashlib.sha256(data).hexdigest() != line.group("record"):
        return None, f"the record {name} changed since run {line.group('run')}"
    try:
        record = json.loads(data)
    except ValueError:
        record = None
    malformed = observe.validate_record(record)
    if malformed or not isinstance(record, dict):
        return None, f"the record {name} is malformed ({malformed[0] if malformed else 'not an object'})"
    if record["task"] != task_id or record["run"] != line.group("run"):
        return None, f"the record {name} belongs to run {record['run']} of {record['task']}"
    return record, ""


def _unsupported(record: dict[str, Any]) -> bool:
    """Whether the record names executable-looking files and none of them is Python."""
    files = record["files"]
    return not any(item["language"] == "python" for item in files) and any(
        item["kind"] in ("source", "other") for item in files
    )


def record_warnings(project_dir: Path, state: dict[str, Any]) -> list[str]:
    """Warnings for the DONE code tasks of a gated project that lack a sound observability record.

    A project without an enabled `gates` field, a task that is not a DONE code task, a project with the
    `no-repository` waiver and a task finished before the commands were approved are never judged. One warning
    names every record of a target with no Python file: the language is unsupported, not a fault per file.
    """
    gates = state.get("gates")
    tasks = state.get("tasks")
    if not isinstance(gates, dict) or gates.get("enabled") is not True or not isinstance(tasks, list):
        return []
    if _no_repository_waived(gates):
        return []
    project = project_dir.resolve()
    warnings: list[str] = []
    unsupported: list[str] = []
    named_roots = recorded_root_paths(state)
    for task in tasks:
        if not isinstance(task, dict) or task.get("status") != "DONE":
            continue
        if not is_code_task(task, named_roots=named_roots):
            continue
        if _finished_before_approval(gates, task):
            continue
        record, reason = _record_of(project, task["id"])
        if record is None:
            warnings.append(
                f"task {task['id']}: gated project has a DONE code task with no valid observability record: "
                f"{reason}; to fix: {REMEDY}"
            )
        elif _unsupported(record):
            unsupported.append(task["id"])
    if unsupported:
        warnings.append(
            f"unsupported language: the observability record of {', '.join(unsupported)} lists no Python file; "
            "the gates and the record cover Python only, so coverage and complexity say nothing here"
        )
    return warnings


FULL_RUN_NEEDED = (
    "gate-scope: a project at policy 7 or later needs a passing gate run with scope full on the current tree "
    "before a merge record and before it closes; run gate-run with {\"task\": \"<code task>\", \"scope\": "
    "\"full\"}; a change after the last code task needs a new code task whose run is full"
)


def _recorded_full_run(project: Path, task_id: str, gates: dict[str, Any]) -> bool:
    """Whether the newest record of `task_id` is a passing full run that still matches the approval.

    Read when the worktree is removed: no checkout is left to hash, so the record's own `head_tree`, which
    the run finding also carries, stands for the tree.
    """
    record, _ = _record_of(project, task_id)
    if record is None or record_scope(record) != "full" or record["failures"]:
        return False
    if record["commands_sha256"] != commands_sha256(gates["commands"]) or record["base_commit"] != gates["base_commit"]:
        return False
    number, line = _latest_finding(project, task_id)
    if number == 0 or line is None or record["head_tree"] != line.group("tree"):
        return False
    return not _journal_problems(project, record["run"], gates["commands"], task_id)


def _has_full_run(project: Path, state: dict[str, Any], gates: dict[str, Any], task: dict[str, Any]) -> bool:
    """Whether the newest run of `task` passes on the current tree, matches the approval and ran `full`."""
    problems, repo = _setup_problems(state, gates, task)
    if repo is None:
        only_missing_repository = len(problems) == 1 and problems[0].startswith("gates-no-repository:")
        return only_missing_repository and _recorded_full_run(project, task["id"], gates)
    if problems:
        return False
    effective = _effective_gates(state, gates, repo)
    if _run_problems(project, task["id"], effective, repo):
        return False
    record, _ = _record_of(project, task["id"])
    return record is not None and record_scope(record) == "full"


def full_run_errors(project: Path, state: dict[str, Any]) -> list[str]:
    """The full-run rule of a project at policy 7 or later (R-GATE3 before a merge record, R-GATE4 as it becomes DONE).

    With gates enabled and a code task present, some code task's newest record must be `scope: full`, passing, and
    describe the target's tree as it is now. `transition_gate_errors` and the `worktree` pre-rule read it.
    """
    gates = state.get("gates")
    tasks = [task for task in state.get("tasks", []) if is_code_task(task, named_roots=recorded_root_paths(state))]
    if delivery_rules(state).policy < FULL_RUN_POLICY or not tasks:
        return []
    if not isinstance(gates, dict) or gates.get("enabled") is not True or _no_repository_waived(gates):
        return []
    try:
        if any(_has_full_run(project.resolve(), state, gates, task) for task in tasks):
            return []
    except WorkspaceError as error:
        return [f"gates-stale: the tree cannot be read ({error}); {REMEDY}"]
    return [FULL_RUN_NEEDED]

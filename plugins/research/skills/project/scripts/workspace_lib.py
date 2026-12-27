#!/usr/bin/env python3
"""Shared state, validation, locking, migration, and index helpers."""

from __future__ import annotations

import copy
import hashlib
import itertools
import json
import os
import re
import shlex
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import AbstractContextManager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from hosts import CLAUDE
from workspace_fields import (
    DECISION_OUTCOMES,
    DECISION_RECORD_FIELDS,
    GATE_KINDS,
    GATE_WAIVER_KINDS,
    GATES_FIELDS,
    GATES_REQUIRED,
    MAX_EVIDENCE_ROUNDS,
    NESTED_INPUTS,
    WORKTREE_OPTIONAL_FIELDS,
    field_errors,
)
from workspace_style import (
    LIMIT_STEP,
    LIMIT_TEXT,
    document_findings,
    format_warning,
    section_only,
    task_field_findings,
)

if TYPE_CHECKING:  # TypeGuard is 3.10+; the scripts must still import on system python 3.9.
    from collections.abc import Sequence
    from typing import Callable, TypeGuard

PROJECT_STATUSES = {"ALIGNING", "PLANNING", "EXECUTING", "REVIEW", "BLOCKED", "DONE", "CANCELLED"}
TASK_STATUSES = {"TODO", "RUNNING", "DONE", "BLOCKED", "SKIPPED"}
TERMINAL_TASK_STATUSES = {"DONE", "SKIPPED"}
EFFECT_KINDS = {"none", "local_write", "destructive", "external"}
AUTHORIZATION_STATUSES = {"not_required", "pending", "explicit", "denied", "deferred"}
REVIEW_STATUSES = {"not_required", "pending", "accepted", "recorded"}
# "workspace" is the project directory and "workspace_root" is the directory holding every project.
# The second exists because shared records — the cross-project reflection, INDEX.md — belong to no
# single project, and declaring one of them as an output previously meant either lying about its root
# or leaving it undeclared.
REFERENCE_ROOTS = {"workspace", "workspace_root", "target", "external"}
# The set is closed on purpose: an invented or mistyped prefix must be caught rather than
# accepted, so widening it is a deliberate edit here and nowhere else.
# "commit" is here because landing a change is a delivery whose durable identifier is the commit
# SHA, and a plan that makes integration a task of its own had nowhere to record that.
EXTERNAL_IDENTIFIER_PREFIXES = ("receipt", "deployment", "message", "purchase", "publish", "commit")
# Appended to an external output or evidence refusal, so the caller learns what is accepted.
EXTERNAL_REFERENCE_RULE = (
    "use an http(s) URL with a host, such as https://host/path, or an identifier prefixed with "
    "one of " + ", ".join(f"{prefix}:" for prefix in EXTERNAL_IDENTIFIER_PREFIXES) + ", such as receipt:<id>"
)

# Project directories are allocated as YYYY-MM-DD-NNN. A directory that does not match was made by
# hand or by an older tool: `project` must equal the directory name, so a malformed name becomes a
# malformed canonical ID that no amount of committing can rename.
PROJECT_ID_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}-\d{3}$")

WORKSPACE_ROOT_ENV_VAR = "RESEARCH_WORKSPACE"

PROJECT_TRANSITIONS = {
    "ALIGNING": {"ALIGNING", "PLANNING", "BLOCKED", "CANCELLED"},
    "PLANNING": {"PLANNING", "EXECUTING", "BLOCKED", "CANCELLED"},
    "EXECUTING": {"EXECUTING", "REVIEW", "DONE", "BLOCKED", "CANCELLED"},
    "REVIEW": {"REVIEW", "EXECUTING", "DONE", "BLOCKED", "CANCELLED"},
    "BLOCKED": {"BLOCKED", "ALIGNING", "PLANNING", "EXECUTING", "CANCELLED"},
    "DONE": {"DONE", "PLANNING"},
    "CANCELLED": {"CANCELLED"},
}

TASK_TRANSITIONS = {
    # `TODO -> DONE` is legal only while no task is RUNNING; `check_state_transition` enforces that.
    "TODO": {"TODO", "RUNNING", "DONE", "BLOCKED", "SKIPPED"},
    "RUNNING": {"RUNNING", "TODO", "DONE", "BLOCKED", "SKIPPED"},
    "BLOCKED": {"BLOCKED", "TODO", "RUNNING", "SKIPPED"},
    "DONE": {"DONE"},
    "SKIPPED": {"SKIPPED"},
}

PROJECT_FIELDS = {
    "schema_version",
    "project",
    "title",
    "status",
    "created",
    "updated",
    "working_directory",
    "revision",
    "current_tasks",
    "review",
    "cancellation_reason",
    "tasks",
    "predecessor",
    "worktrees",
}
# The policy-3 settings, written only by `workflow settings`: how hard a review looks, what stands in for a
# review on a host with no fresh agents, and the optional policies.
SETTINGS_FIELDS = ("review_risk", "review_fallback", "options")
# `tags`, `policy_version` and `delivery_target` are v4 only: schema v3 shares PROJECT_FIELDS and stays closed to them.
# Policy 6: the records of `workflow decide` and the two counters `settings` and `maintenance` write.
MODE_PROJECT_FIELDS = ("automated_decisions", "mode_counters")
# Policy 7 or later: the lightweight opt-in record (written by `settings`) and the dangerous-action ledger.
LIGHTWEIGHT_PROJECT_FIELDS = ("opt_in", "dangerous_actions")
PROJECT_V4_FIELDS = PROJECT_FIELDS | {
    "execution", "tags", "policy_version", "delivery_target", "gates", *SETTINGS_FIELDS, *MODE_PROJECT_FIELDS,
    *LIGHTWEIGHT_PROJECT_FIELDS,
}
# Fields a valid project may omit: `predecessor` names the project this one continues (a maintenance
# ancestor, or the finished source of a follow-up, whose briefing starts `Follow-up of: <id>`) and `worktrees` is
# only present once a repository worktree, or its absence, has been recorded. `tags` is absent from
# every project created before tags existed, so validation never requires it.
OPTIONAL_PROJECT_FIELDS = {
    "predecessor", "worktrees", "tags", "policy_version", "delivery_target", "gates", *SETTINGS_FIELDS,
    *MODE_PROJECT_FIELDS, *LIGHTWEIGHT_PROJECT_FIELDS,
}

# A project carries 1 to 5 tags. Creation and the `tag` command enforce the minimum; validation checks
# the form and the maximum only, so the projects that predate tags stay valid.
MAX_TAGS = 5
MAX_TAG_LENGTH = 24
TAG_PATTERN = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")


def normalize_tag(text: str) -> str:
    """One tag in its stored form: trimmed, lowercase, runs of spaces and underscores as one hyphen.

    A result that is empty, longer than 24 characters or not lowercase ASCII words joined by single hyphens
    is refused, never truncated or repaired further.
    """
    if not isinstance(text, str):
        raise WorkspaceError(f"a tag must be text, not {type(text).__name__}")
    cleaned = re.sub(r"[\s_]+", "-", text.strip().lower())
    cleaned = re.sub(r"-{2,}", "-", cleaned).strip("-")
    if not cleaned:
        raise WorkspaceError(f"tag {text!r} is empty after cleaning")
    if not TAG_PATTERN.fullmatch(cleaned):
        raise WorkspaceError(f"tag {text!r} must use only letters a-z, digits and single hyphens (got {cleaned!r})")
    if len(cleaned) > MAX_TAG_LENGTH:
        raise WorkspaceError(f"tag {cleaned!r} is longer than {MAX_TAG_LENGTH} characters")
    return cleaned


def normalize_tags(values: "list[str]", *, minimum: int = 0) -> "list[str]":
    """The normalized tags in input order. Refuses a duplicate, more than 5 tags or fewer than `minimum`."""
    tags = [normalize_tag(value) for value in values]
    for position, tag in enumerate(tags):
        if tag in tags[:position]:
            raise WorkspaceError(f"duplicate tag {tag!r}")
    if len(tags) > MAX_TAGS:
        raise WorkspaceError(f"a project has at most {MAX_TAGS} tags, got {len(tags)}")
    if len(tags) < minimum:
        raise WorkspaceError(f"a new project needs at least {minimum} tag, got {len(tags)}")
    return tags


def _valid_tag_list(value: object) -> bool:
    """Whether a stored `tags` value is a list of distinct, well-formed tags within the maximum."""
    return (
        isinstance(value, list)
        and len(value) <= MAX_TAGS
        and all(isinstance(tag, str) and len(tag) <= MAX_TAG_LENGTH and TAG_PATTERN.fullmatch(tag) for tag in value)
        and len(set(value)) == len(value)
    )


def tags_of(state: "dict[str, Any]") -> "list[str]":
    """The project's tags, read leniently: a missing or malformed value gives `[]` and never raises."""
    value = state.get("tags") if isinstance(state, dict) else None
    if isinstance(value, list) and _valid_tag_list(value):
        return list(value)
    return []
# A recorded worktree name is also a reference root, so it is a literal: lowercase letters, digits and
# hyphens, at most 64 characters. `workspace_evidence` embeds the source to parse a fingerprint line.
WORKTREE_NAME_SOURCE = r"[a-z0-9][a-z0-9-]{0,63}"
WORKTREE_NAME_PATTERN = re.compile(rf"^{WORKTREE_NAME_SOURCE}$")
WORKTREE_FIELDS = {
    "repository",
    "path",
    "branch",
    "base_commit",
    "kind",
    "role",
    "status",
    "recorded_at",
    "confirmation",
    "closure",
}
WORKTREE_KINDS = {"created", "existing", "none"}
WORKTREE_ROLES = {"target", "additional"}
WORKTREE_STATUSES = {"active", "kept", "removed"}
WORKTREE_CLOSURE_FIELDS = {"decision", "dirty", "observed_at", "source", "response"}
WORKTREE_DECISIONS = {"keep": "kept", "accept_dirty": "kept", "remove": "removed"}
TASK_FIELDS = {
    "id",
    "name",
    "status",
    "depends_on",
    "outputs",
    "success_criteria",
    "verification",
    "evidence",
    "effect",
    "authorization",
    "receipts",
    "skip_reason",
    "block_reason",
}
# `started_at` and `finished_at` are optional and written only for v4 projects created on or after
# `GATES_ENFORCED_FROM`: an older launcher rejects a task that carries them, so projects already in
# flight must never gain one. The task graph prefers them to evidence stamps when present.
TASK_STAMP_FIELDS = ("started_at", "finished_at")
# Policy 4 only: `block_generation` counts the times a task entered BLOCKED and `assignment_counter` the
# times it entered RUNNING or had an assignment field edited. Both are written by the tool, never the caller.
TASK_DURABLE_FIELDS = ("block_generation", "assignment_counter")
# Policy 5 only: the spec headings and decision entries a worker packet is built from. The caller writes them,
# so they are assignment fields: editing one supersedes every live attempt.
TASK_PACKET_FIELDS = ("spec_refs", "decision_refs")
# The fields that define what a worker was asked to do; editing one supersedes every live attempt.
# `authorization`, `receipts`, `evidence`, the stamps and the durable keys are deliberately not here.
ASSIGNMENT_FIELDS = (
    "name", "depends_on", "outputs", "success_criteria", "verification", "effect", "reads", *TASK_PACKET_FIELDS,
)
# An absent list reads as empty, so writing `reads: []` on a task with no `reads` is not an assignment edit.
ASSIGNMENT_DEFAULTS: "dict[str, Any]" = {
    "depends_on": [], "outputs": [], "reads": [], **{name: [] for name in TASK_PACKET_FIELDS},
}
# Policy 6 only: the replan statement `task finish` writes in coordinator mode, `{statement, reason}`.
TASK_MODE_FIELDS = ("replan",)
# The assignment's base, written at `task start`: `start_bases` is the record (one entry per worktree),
# and `assignment_started_at` is the legacy timestamp kept as a fallback. Its readers ignore a
# malformed value.
TASK_BASE_FIELDS = ("start_bases", "assignment_started_at")
TASK_V4_FIELDS = TASK_FIELDS | {
    "reads", *TASK_STAMP_FIELDS, *TASK_DURABLE_FIELDS, *TASK_PACKET_FIELDS, *TASK_MODE_FIELDS, *TASK_BASE_FIELDS,
}
REPLAN_STATEMENTS = ("none", "changed")
REPLAN_REASON_LIMIT = 200


def replan_valid(value: object) -> bool:
    """A replan statement: exactly `statement` (none or changed) and `reason`, one non-blank line of at most 200."""
    if not isinstance(value, dict) or set(value) != {"statement", "reason"}:
        return False
    reason = value["reason"]
    return (
        value["statement"] in REPLAN_STATEMENTS
        and isinstance(reason, str)
        and bool(reason.strip())
        and len(reason) <= REPLAN_REASON_LIMIT
        and "\n" not in reason
        and "\r" not in reason
    )


@dataclass
class ValidationReport:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def valid(self) -> bool:
        return not self.errors

    def extend(self, other: "ValidationReport") -> None:
        self.errors.extend(other.errors)
        self.warnings.extend(other.warnings)


def is_canonical_project_id(name: str) -> bool:
    """Report whether a project directory name is a canonical YYYY-MM-DD-NNN identifier."""
    return bool(PROJECT_ID_PATTERN.match(name))


ROOT_SEARCH_MAX_DEPTH = 4
# Directories that never hold a workspace root and are expensive to walk. Pruning them is what
# keeps a $HOME search a second rather than a minute.
ROOT_SEARCH_PRUNED_NAMES = frozenset(
    {
        "Applications",
        "Library",
        "Movies",
        "Music",
        "Pictures",
        "__pycache__",
        "node_modules",
        "site-packages",
        "target",
        "venv",
    }
)


WORKSPACE_MARKER = ".workspace-root"


def _is_workspace_root(candidate: Path) -> bool:
    """A root holds the marker or INDEX.md and at least one canonically named project directory.

    Both conditions matter. `INDEX.md` alone matches any documentation directory, and a
    date-named directory alone matches dated notes that were never a workspace. The marker
    `.workspace-root` is the committed alternative to the untracked `INDEX.md`; only its existence counts.
    """
    try:
        if not ((candidate / WORKSPACE_MARKER).is_file() or (candidate / "INDEX.md").is_file()):
            return False
        return any(child.is_dir() and is_canonical_project_id(child.name) for child in candidate.iterdir())
    except OSError:
        # A $HOME search crosses directories it cannot read; one of them must not end the search.
        # `is_file` itself raises here on Python 3.12, not only `iterdir`.
        return False


def find_workspace_roots(
    search_paths: "Sequence[Path] | None" = None,
    *,
    max_depth: int = ROOT_SEARCH_MAX_DEPTH,
) -> "list[Path]":
    """Search for established workspace roots, deepest-bounded and breadth-first.

    `resolve_workspace_root` deliberately refuses to guess, which leaves the caller asking the user
    for a path they have already used. This finds the established root instead. Offering a menu of
    plausible roots is itself a form of guessing, so the search reports what exists — including the
    fact that two roots exist, which is a defect to resolve and not a choice to make silently.
    """
    if search_paths is None:
        search_paths = [Path.home()]
    found: list[Path] = []
    seen: set[Path] = set()
    for search_path in search_paths:
        # `resolve` is non-strict, so a search path that does not exist needs no guard here: it
        # matches nothing and its `iterdir` is skipped below like any unreadable directory.
        frontier = [(search_path.expanduser().resolve(), 0)]
        while frontier:
            directory, depth = frontier.pop(0)
            if directory in seen:
                continue
            seen.add(directory)
            if _is_workspace_root(directory):
                found.append(directory)
                # A root's own project directories cannot contain another root.
                continue
            if depth >= max_depth:
                continue
            try:
                children = sorted(directory.iterdir())
            except OSError:
                # An unreadable directory is skipped, not fatal: a $HOME search crosses plenty.
                continue
            for child in children:
                if child.name.startswith(".") or child.name in ROOT_SEARCH_PRUNED_NAMES:
                    continue
                if child.is_symlink() or not child.is_dir():
                    continue
                frontier.append((child, depth + 1))
    return found


def resolve_workspace_root(explicit: "Path | None") -> Path:
    """Resolve the workspace root from an explicit path, else the environment.

    Deliberately has no third fallback: inferring a root from the current working directory is what
    produced two workspaces holding divergent copies of the same project. When neither source is
    present the caller must ask.
    """
    if explicit is not None:
        return explicit.expanduser()
    configured = os.environ.get(WORKSPACE_ROOT_ENV_VAR, "").strip()
    if configured:
        return Path(configured).expanduser()
    raise WorkspaceError(
        "no workspace root: pass it as an argument or set "
        f"{WORKSPACE_ROOT_ENV_VAR}; the current working directory is never assumed"
    )


class WorkspaceError(RuntimeError):
    """Base class for actionable workspace errors."""


class WorkspaceConflict(WorkspaceError):
    """Raised when a lock, a revision or a document token prevents a safe write.

    `retry` is the ready payload for the next request when a guarded document refused the write:
    the current token of each document and the request to send it in. It is None for every other
    conflict (a lock, a revision, an entry ID).
    """

    retry: dict[str, Any] | None

    def __init__(self, message: str, retry: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        carried = getattr(message, "retry", None)
        self.retry = retry if retry is not None else carried


class IndexNotRebuilt(WorkspaceError):
    """The write landed but the index rebuild failed: nothing is lost and nothing needs redoing."""


class MemoryIndexBudgetError(WorkspaceError):
    """A memory write was refused because the index it would produce is over budget."""


class _ConflictMessage(str):
    """A conflict message carrying the retry payload it ends with, so every raiser keeps it."""

    retry: dict[str, Any]

    def __new__(cls, text: str, retry: dict[str, Any]) -> "_ConflictMessage":
        message = super().__new__(cls, text)
        message.retry = retry
        return message


def _document_retry_payload(document: str, found: str, use: str | None = None) -> dict[str, Any]:
    """The ready retry for a guarded-document conflict: the current tokens and the request to send."""
    supply = use or f"tokens.{document}"
    request = (
        {"tokens": {supply.split(".", 1)[1]: found}} if supply.startswith("tokens.") else {supply: found}
    )
    return {"tokens": {document: found}, "request": request}


def document_conflict_message(
    document: str,
    expected: str,
    found: str,
    project: Path,
    *,
    use: str | None = None,
    prefix: str = "document conflict",
) -> str:
    """One shape for every guarded-document refusal, so a retry needs no guesswork.

    The message names the document, the token the request sent, the token the file holds and the
    command that returns the current one. `use` is the field or flag that takes the token, and
    `prefix` replaces `document conflict` where a refusal is already known by another name.
    The document and both tokens come first: the invocation log keeps only the first 200 characters
    of a refusal, and a retro groups conflicts by that head. The message ends with the retry payload
    as compact JSON, and carries the same payload for `WorkspaceConflict.retry`.
    """
    supply = use or f"tokens.{document}"
    payload = _document_retry_payload(document, found, use)
    return _ConflictMessage(
        f"{prefix}: {document}; expected token {expected}, found {found}; "
        f"run 'research-project context {project}' and supply {supply} as the current token; "
        f"retry with {json.dumps({'retry': payload}, separators=(',', ':'))}",
        payload,
    )


def blocked_replay_message(document: str, current: str, project: Path) -> str:
    """The conflict for a replayed write whose document still needs it, with the ready retry."""
    payload = _document_retry_payload(document, current)
    return _ConflictMessage(
        f"document conflict: {document} still needs its write; it holds {current}; "
        f"run 'research-project context {project}' and resend with the current token; "
        f"retry with {json.dumps({'retry': payload}, separators=(',', ':'))}",
        payload,
    )


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _non_empty_string(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and bool(value.strip())


def validate_title(title: object) -> str | None:
    """The first problem with a project title, or None. Callers that store a stripped title strip first.

    A title is written as a heading line of spec.md and briefing.md, so it must be one line by
    `str.splitlines()`: a second line, even one started by a trailing newline or a U+2028 separator, could
    plant a record marker or a heading outside any fence. The record markers of spec.md are matched anywhere
    in the text, so `<!--` on the one line is enough to forge one.
    """
    if not _non_empty_string(title):
        return "title must be a non-empty string"
    if title.splitlines() != [title]:
        return "title must be one line"
    if "<!--" in title:
        return "title must not contain '<!--', which could forge a record marker"
    return None


def _enum_string(value: object, choices: set[str]) -> TypeGuard[str]:
    return isinstance(value, str) and value in choices


def _is_timestamp(value: object) -> bool:
    if not _non_empty_string(value):
        return False
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return False
    return parsed.tzinfo is not None


# Projects created on or after this instant are "new": the alignment gates that older projects only
# get warned about are enforced for them, and their tasks carry start and finish stamps. It is a
# date and not a schema field so that no existing project changes shape and no older launcher is
# locked out by the gate itself. Set once, to the release instant of 0.21.0, which shipped the gate;
# every project in the workspace at that moment had been created earlier. Read at call time so
# tests can move it.
GATES_ENFORCED_FROM = "2026-10-02T12:27:00+00:00"


def at_or_after(value: object, cutoff_text: str) -> bool:
    """Whether `value` is a timezone-aware ISO time at or after the cutoff; anything unjudgeable is no."""
    if not _non_empty_string(value):
        return False
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        cutoff = datetime.fromisoformat(cutoff_text.replace("Z", "+00:00"))
    except ValueError:
        return False
    if moment.tzinfo is None or cutoff.tzinfo is None:
        return False
    return moment >= cutoff


def _created_on_or_after(state: dict[str, Any], cutoff_text: str) -> bool:
    """Whether `state` was created on or after the cutoff instant; anything unjudgeable is no."""
    return at_or_after(state.get("created"), cutoff_text)


def is_new_project(state: dict[str, Any]) -> bool:
    """Whether `state` was created on or after `GATES_ENFORCED_FROM`.

    Anything that cannot be judged is legacy: a missing, unparseable or naive `created` (migrated
    projects carry approximate ones) must never turn enforcement on by accident.
    """
    return _created_on_or_after(state, GATES_ENFORCED_FROM)


# Projects created on or after this instant get the advisory style findings on their living records.
# It is separate from GATES_ENFORCED_FROM: style is a warning, not a gate, and a project that began
# before the writing rules existed was not written to them. Set to the release instant of the
# version that ships the rules (0.23.0). Read at call time so tests can move it.
STYLE_CHECKED_FROM = "2026-10-05T10:40:00+00:00"


# Projects with no `policy_version` created on or after this instant are policy 1 (`delivery_rules`):
# a merge request before work in a repository, and a merge decision and release version before closure. Set to the
# release instant of the version that ships the gates (0.24.0); the placeholder in the future kept
# them off until then. Read at call time so tests can move it.
DELIVERY_GATES_PLACEHOLDER = "2099-01-01T00:00:00+00:00"
DELIVERY_GATES_FROM = "2026-10-05T14:56:34+00:00"


def is_delivery_gated(state: dict[str, Any]) -> bool:
    """Whether `state` was created on or after `DELIVERY_GATES_FROM`; unjudgeable means no."""
    return _created_on_or_after(state, DELIVERY_GATES_FROM)


def needs_merge(entry: object) -> bool:
    """Whether a worktree entry has a merge basis: a pull request, or a `local_only` exemption.

    Not policy-sensitive: what a project must record is `merge_demanded` and `removal_merge`.
    The gates that read it run before the state validator, so it never raises on malformed JSON.
    """
    if not isinstance(entry, dict):
        return False
    exemption = entry.get("pr_exemption")
    return "pull_request" in entry or (isinstance(exemption, dict) and exemption.get("reason") == "local_only")


# The policy a new project starts at: target-based delivery. `allocate_project` reads it at call time and
# writes it to `policy_version`; None starts a project with no policy (derived from `created`). Production
# starts at 8: policy 3 (policy 2's target rules, the Goldfish gates always on, the optional policies) plus
# the durable task fields (policy 4), the packet reference fields (policy 5), the mode options `coordinator`
# and `automated` (policy 6), and `mode` in place of `automated` (policy 7 and later). The test suite moves it to None
# because it also moves the date cutoffs, so its projects would otherwise need a delivery target to leave ALIGNING.
NEW_PROJECT_POLICY: "int | None" = 8
# Whether a new project starts with the gate profile on: `allocate_project` writes `gates` as enabled, with no
# approved commands, so a code task cannot finish until commands are approved or waived. Read from the environment
# at import (any value but `0` is true) so a suite that creates projects through a subprocess can opt out as well
# as one that monkeypatches the constant in process.
NEW_PROJECT_GATES = os.environ.get("RESEARCH_NEW_PROJECT_GATES") != "0"
DELIVERY_TARGETS = ("research", "local", "pr", "merged", "release")
POLICY_VERSIONS = (0, 1, 2, 3, 4, 5, 6, 7, 8)
# The values of `options.mode`, the one string option (policy 7 or later).
MODES = ("normal", "lightweight")
DEFAULT_OPTIONS: "dict[str, bool | str]" = {
    "style_advice": True, "memory_staging": True, "reports": False, "delegating": False,
    "coordinator": True, "automated": False, "mode": "normal",
}
# The first and the last policy that has each option; None means no last policy. A key that is
# not listed is always returned by option_keys.
OPTION_POLICIES: "dict[str, tuple[int, int | None]]" = {
    "delegating": (5, 5), "coordinator": (6, None), "automated": (6, 6), "mode": (7, None),
}
AUTOMATED_NEEDS_COORDINATOR = (
    "options.automated needs options.coordinator: automated is on and coordinator is off; "
    "turn automated off too (one settings call may turn both off)"
)
REVIEW_RISKS = ("low", "standard", "high")
FALLBACK_MODES = ("ask", "waive-recorded")


def has_target_rules(policy: int) -> bool:
    """Whether `policy` records a delivery target and takes its obligations from it: policy 2 and later."""
    return policy >= 2


def has_review_rules(policy: int) -> bool:
    """Whether `policy` carries policy 3's review rules (Goldfish gates, settings, options): 3 and later."""
    return policy >= 3


def review_risk(state: dict[str, Any]) -> str:
    """The recorded review risk of `state`; unset or unrecognised reads as `standard`."""
    value = state.get("review_risk") if isinstance(state, dict) else None
    return value if isinstance(value, str) and value in REVIEW_RISKS else "standard"


def review_fallback(state: dict[str, Any]) -> "dict[str, str]":
    """The standing review fallback of `state`: `{"mode": "ask"}` unless a valid one is stored."""
    value = state.get("review_fallback") if isinstance(state, dict) else None
    if isinstance(value, dict) and value.get("mode") == "waive-recorded" and isinstance(value.get("reason"), str):
        return {"mode": "waive-recorded", "reason": value["reason"]}
    return {"mode": "ask"}


def _option_in_range(key: str, policy: int, valid: bool) -> bool:
    """Whether `policy` has the option `key`: an unlisted key always; a listed one inside its range."""
    if key not in OPTION_POLICIES:
        return True
    first, last = OPTION_POLICIES[key]
    return valid and first <= policy and (last is None or policy <= last)


def option_keys(state: dict[str, Any]) -> "tuple[str, ...]":
    """The option names valid at the policy of `state`.

    `delegating` only at policy 5; `coordinator` from policy 6; `automated` at policy 6 only; `mode` from policy 7;
    the others at every policy.
    """
    policy, valid = _policy_value(state) if isinstance(state, dict) else (0, False)
    return tuple(key for key in DEFAULT_OPTIONS if _option_in_range(key, policy, valid))


def project_options(state: dict[str, Any]) -> "dict[str, bool | str]":
    """The optional policies of `state`: the stored values over the defaults; anything else is ignored.

    A stored value is kept only when its type is the default's (a boolean, or the string of `mode`). A stored
    option that its policy does not have (`delegating` below policy 5) is ignored too.
    """
    stored = state.get("options") if isinstance(state, dict) else None
    keys = option_keys(state)
    merged = {key: value for key, value in DEFAULT_OPTIONS.items() if key in keys}
    if isinstance(stored, dict):
        merged.update({
            key: value for key, value in stored.items() if key in merged and type(value) is type(merged[key])
        })
    return merged


def modes_enabled(state: dict[str, Any]) -> bool:
    """Whether the project has the mode options `coordinator` and `automated`: policy 6 and later."""
    return "coordinator" in option_keys(state)


def coordinator_enabled(state: dict[str, Any]) -> bool:
    """Whether coordinator mode is on: the project has the mode options and `coordinator` is on."""
    return modes_enabled(state) and project_options(state)["coordinator"] is True


def automated_enabled(state: dict[str, Any]) -> bool:
    """Whether automated mode is on: policy 6 with `automated` on. Policy 7 has no `automated` option."""
    return modes_enabled(state) and project_options(state).get("automated") is True


def project_mode(state: dict[str, Any]) -> str:
    """The project's mode: `lightweight` at policy 7 or later with that value stored, else `normal`."""
    return "lightweight" if project_options(state).get("mode") == "lightweight" else "normal"


def decision_mode_enabled(state: dict[str, Any]) -> bool:
    """Whether the agent records its own decisions: automated mode at policy 6, or lightweight mode at
    policy 7 or later."""
    return automated_enabled(state) or project_mode(state) == "lightweight"


def packet_warnings_enabled(state: dict[str, Any]) -> bool:
    """Whether a worker packet adds the two warnings: `coordinator` from policy 6, the stored `delegating` at 5."""
    return coordinator_enabled(state) or project_options(state).get("delegating") is True
_ALL_DIFF_EVENTS: frozenset = frozenset({"closure_exempt", "merge", "release"})


@dataclass(frozen=True)
class DeliveryRules:
    """What a project owes for delivery; the one value every delivery check reads.

    `policy` is the stored or derived value (raw: policy 2 with no valid target stays 2). `target` is
    the delivery target, None when unset or invalid. Policy 2 without a valid target takes policy 1
    values, so no obligation silently disappears.
    """

    policy: int
    target: "str | None"
    warn_unrecorded_worktree: bool
    mr_required: bool
    release_demanded: bool
    warn_unrecorded_merge: bool
    diff_events: frozenset
    merge_required: bool  # closure needs a merge record or decision for an entry with a merge basis
    removal_merge_required: bool  # removing a worktree needs its merge record (true at every policy 0-1)

    @property
    def forbids_target_writes(self) -> bool:
        return self.target == "research"

    @property
    def accepts_new_local_only(self) -> bool:
        return self.policy < 2


def _rules(policy: int, target: "str | None", **fields: Any) -> DeliveryRules:
    return DeliveryRules(policy=policy, target=target, **fields)


# What each policy before 2 owed, reproducing the date-gated behaviour of 0.37: policy 0 demanded no MR,
# release or merge record at closure but still required a merged record to remove a worktree that has an MR;
# policy 1 (and policy 2 with no valid target, so no obligation disappears) demands all of them.
_POLICY_ZERO = {
    "warn_unrecorded_worktree": True, "mr_required": False, "release_demanded": False, "warn_unrecorded_merge": True,
    "diff_events": _ALL_DIFF_EVENTS, "merge_required": False, "removal_merge_required": True,
}
_POLICY_ONE = {
    "warn_unrecorded_worktree": True, "mr_required": True, "release_demanded": True, "warn_unrecorded_merge": True,
    "diff_events": _ALL_DIFF_EVENTS, "merge_required": True, "removal_merge_required": True,
}
# One row per target. `removal_merge_required` follows `merge_required`.
_TARGET_RULES: "dict[str, dict[str, Any]]" = {
    "research": {
        "warn_unrecorded_worktree": False, "mr_required": False, "release_demanded": False, "warn_unrecorded_merge": False,
        "diff_events": frozenset(), "merge_required": False, "removal_merge_required": False,
    },
    "local": {
        "warn_unrecorded_worktree": True, "mr_required": False, "release_demanded": False, "warn_unrecorded_merge": False,
        "diff_events": frozenset(), "merge_required": False, "removal_merge_required": False,
    },
    "pr": {
        "warn_unrecorded_worktree": True, "mr_required": True, "release_demanded": False, "warn_unrecorded_merge": False,
        "diff_events": frozenset({"closure"}), "merge_required": False, "removal_merge_required": False,
    },
    "merged": {
        "warn_unrecorded_worktree": True, "mr_required": True, "release_demanded": False, "warn_unrecorded_merge": True,
        "diff_events": frozenset({"merge", "closure_exempt"}), "merge_required": True, "removal_merge_required": True,
    },
    "release": {
        "warn_unrecorded_worktree": True, "mr_required": True, "release_demanded": True, "warn_unrecorded_merge": True,
        "diff_events": frozenset({"merge", "release", "closure_exempt"}), "merge_required": True,
        "removal_merge_required": True,
    },
}


def _policy_value(state: dict[str, Any]) -> "tuple[int, bool]":
    """(policy, valid): an explicit valid value wins; invalid means 1; absent derives from `created`."""
    if "policy_version" not in state:
        return (1 if is_delivery_gated(state) else 0), True
    value = state["policy_version"]
    if type(value) is int and value in POLICY_VERSIONS:
        return value, True
    return 1, False


def delivery_rules(state: dict[str, Any]) -> DeliveryRules:
    """The delivery obligations of `state`; never raises on malformed JSON."""
    state = state if isinstance(state, dict) else {}
    policy, _ = _policy_value(state)
    if has_target_rules(policy):
        target = state.get("delivery_target")
        if isinstance(target, str) and target in _TARGET_RULES:
            return _rules(policy, target, **_TARGET_RULES[target])
        return _rules(policy, None, **_POLICY_ONE)
    return _rules(policy, None, **(_POLICY_ZERO if policy == 0 else _POLICY_ONE))


def merge_demanded(entry: object, rules: DeliveryRules) -> bool:
    """Whether the closure must see a merge record or decision for this entry under `rules`."""
    return rules.merge_required and needs_merge(entry)


def merge_warned(entry: object, rules: DeliveryRules) -> bool:
    """Whether a closed worktree with no merge record is worth a warning under `rules`."""
    return rules.warn_unrecorded_merge and needs_merge(entry)


def removal_merge(entry: object, rules: DeliveryRules) -> str:
    """What removing a worktree needs for `entry`: "merged", "decision" or "none"."""
    if not rules.removal_merge_required or not isinstance(entry, dict):
        return "none"
    if "pull_request" in entry:
        return "merged"
    return "decision" if needs_merge(entry) else "none"


# Projects created on or after this instant close only with a `## Retro` section in the reflection:
# what the skill or the tool got in the way of, references loaded and not needed, one concrete change
# to the plugin or `none`. Shape only, as the 200-character rule is. The release task sets the instant
# of the version that ships the gate (0.27.0); the placeholder keeps it off until then. Older projects
# get a warning. Read at call time so tests can move it.
RETRO_SECTION_PLACEHOLDER = "2099-01-01T00:00:00+00:00"
RETRO_SECTION_FROM = "2026-10-15T17:25:51+00:00"
RETRO_SECTION_HEADING = "Retro"
RETRO_SECTION_MIN_CHARS = 120


# The Goldfish review gates (0.31.0) apply to a gate event at or after this instant: a confirmation, the
# first code task, a release, a merge, the closure of a worktree that has no remote. Earlier events count
# as passed and nothing re-checks them. The instant was chosen at the start of the 0.31.0 version bump, shortly
# before its commit, and is the same for every host that reads this file. The far-future placeholder is
# what the test suite sets to switch the gates off. Read at call time so tests can move it.
GOLDFISH_PLACEHOLDER = "2099-01-01T00:00:00+00:00"
GOLDFISH_FROM = "2026-10-27T12:13:54+01:00"


def is_goldfish_gated(state: dict[str, Any]) -> bool:
    """Whether the Goldfish gates apply: always at policy 3 or later, else the clock is at or after `GOLDFISH_FROM`."""
    if has_review_rules(_policy_value(state if isinstance(state, dict) else {})[0]):
        return True
    return at_or_after(now_iso(), GOLDFISH_FROM)


def is_retro_gated(state: dict[str, Any]) -> bool:
    """Whether `state` was created on or after `RETRO_SECTION_FROM`; unjudgeable means no."""
    return _created_on_or_after(state, RETRO_SECTION_FROM)


def retro_section_findings(reflection: str) -> "list[str]":
    """The shape findings on a reflection's retro section: none, or one line saying what is missing."""
    content = _section_content(reflection, RETRO_SECTION_HEADING)
    if content is None:
        return [
            f"reflection has no '## {RETRO_SECTION_HEADING}' section (retro gate): what got in the way, references "
            "loaded and not needed, one concrete change to the plugin or none"
        ]
    if len(content) < RETRO_SECTION_MIN_CHARS:
        return [
            f"reflection section '## {RETRO_SECTION_HEADING}' holds {len(content)} characters; the retro gate needs "
            f"at least {RETRO_SECTION_MIN_CHARS}"
        ]
    return []


def _add_retro_section_findings(state: dict[str, Any], reflection: str, report: "ValidationReport") -> None:
    """Close-time findings on the retro section: errors after the cutoff, warnings before it."""
    findings = retro_section_findings(reflection)
    (report.errors if is_retro_gated(state) else report.warnings).extend(findings)


def is_style_checked(state: dict[str, Any]) -> bool:
    """Whether style advice applies: the option at policy 3 or later, else `state` was created on or after the cutoff."""
    if has_review_rules(_policy_value(state)[0]):
        return project_options(state)["style_advice"] is True
    return _created_on_or_after(state, STYLE_CHECKED_FROM)


def style_warnings(project_dir: Path, state: dict[str, Any]) -> list[str]:
    """Advisory style findings for the living records: form only, never an error.

    Reads the current specification (not the append-only decision history), the planning document,
    handoff.md and the task fields. A missing or unreadable file is skipped: the checks that own
    those files already report them.
    """
    warnings: list[str] = []
    for name in ("spec.md", PLANNING_FILENAME, "handoff.md"):
        path = planning_path(project_dir) if name == PLANNING_FILENAME else project_dir / name
        if not path.is_file():
            continue
        try:
            text = read_text(path)
        except WorkspaceError:
            continue
        if name == "spec.md":
            text = section_only(text, "Current specification")
        # Numbered items are steps only in the handoff; elsewhere they list requirements or findings.
        step_limit = LIMIT_STEP if name == "handoff.md" else LIMIT_TEXT
        warning = format_warning(path.name, document_findings(text, step_limit=step_limit))
        if warning:
            warnings.append(warning)
    task_warning = format_warning("task fields", task_field_findings(state.get("tasks")))
    if task_warning:
        warnings.append(task_warning)
    return warnings


# What `workflow confirm` leaves behind so a later check can tell that the tool's confirmation path
# ran for a given proposal, rather than that someone typed "kind: planning" into a decision.
# It proves the code path, not consent: the response text is still the agent's. Markers written
# before the planning document was split from the design read `kind=architecture`; they still
# parse, and count as `planning`.
CONFIRMATION_MARKER = re.compile(
    r"<!-- research-confirmation: kind=(?P<kind>requirements|planning|architecture) "
    r"review_id=(?P<review_id>\S+) proposal_sha256=(?P<sha>[0-9a-f]{64}) -->"
)


def confirmation_marker(kind: str, review_id: str, proposal_sha256: str) -> str:
    return f"<!-- research-confirmation: kind={kind} review_id={review_id} proposal_sha256={proposal_sha256} -->"


def _marker_kind(kind: str) -> str:
    return "planning" if kind == "architecture" else kind


def recorded_confirmations(spec_markdown: str) -> "dict[str, list[tuple[str, str]]]":
    """Confirmations the tool recorded in `spec.md`, by kind, as (review_id, proposal_sha256) pairs."""
    found: "dict[str, list[tuple[str, str]]]" = {"requirements": [], "planning": []}
    for match in CONFIRMATION_MARKER.finditer(spec_markdown):
        found[_marker_kind(match.group("kind"))].append((match.group("review_id"), match.group("sha")))
    return found


# Second line of a confirmation: the digest of the proposal's content as the user agreed to it, so the
# gate can tell that the text it now reads is that text. The whole-document token cannot do this: it
# changes with every write, including the ones `workflow confirm` itself makes, which is why the
# gate used to look only for a review identifier somewhere in the document.
PROPOSAL_MARKER = re.compile(
    r"<!-- research-proposal: kind=(?P<kind>requirements|planning|architecture) "
    r"review_id=(?P<review_id>\S+) content_sha256=(?P<sha>[0-9a-f]{64}) -->"
)
# `Agreed planning` is the current line; `Agreed architecture` and its link are the form older projects hold.
AGREED_PLANNING_LINE = re.compile(
    r"^Agreed (?:planning|architecture): \[revision [^\]]*\]\((?:planning|architecture)\.md\)\.[ \t]*$", re.MULTILINE
)
CONFIRMATION_BLOCK = re.compile(r"^Confirmation \([^)\n]*\):[ \t]*$", re.MULTILINE)


def proposal_marker(kind: str, review_id: str, content_sha256: str) -> str:
    return f"<!-- research-proposal: kind={kind} review_id={review_id} content_sha256={content_sha256} -->"


def recorded_proposals(spec_markdown: str) -> "dict[str, list[tuple[str, str]]]":
    """Content digests the tool recorded in `spec.md`, by kind, as (review_id, content_sha256), oldest first."""
    found: "dict[str, list[tuple[str, str]]]" = {"requirements": [], "planning": []}
    for match in PROPOSAL_MARKER.finditer(spec_markdown):
        found[_marker_kind(match.group("kind"))].append((match.group("review_id"), match.group("sha")))
    return found


def proposal_digest(kind: str, text: str) -> str:
    """SHA-256 of the substantive content of a proposal, ignoring what the tool itself writes around it.

    Requirements are `## Current specification` alone: the decision history is append-only and must
    not unconfirm anything, and the `Agreed planning` link is added by the planning
    confirmation. A planning document is the document with its status word read as `draft` and without
    the `Confirmation (...)` block appended on agreement. Blank lines and trailing whitespace carry
    no content, so a reflow is not a change; any other edit is.
    """
    if kind == "requirements":
        body = AGREED_PLANNING_LINE.sub("", _section_content(text, "Current specification") or "")
    else:
        match = PLANNING_STATUS_PATTERN.search(text)
        body = text if match is None else text[: match.start("status")] + "draft" + text[match.end("status") :]
        block = CONFIRMATION_BLOCK.search(body)
        if block is not None:
            body = body[: block.start()]
    lines = [line.rstrip() for line in body.splitlines() if line.strip()]
    return hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()


def stale_confirmations(spec_markdown: str, planning_markdown: str) -> "list[str]":
    """Confirmed proposals whose current content is no longer what the latest confirmation covered."""
    stale: "list[str]" = []
    proposals = recorded_proposals(spec_markdown)
    for kind, text, name in (
        ("requirements", spec_markdown, "specification"),
        ("planning", planning_markdown, "planning document"),
    ):
        if proposals[kind] and proposals[kind][-1][1] != proposal_digest(kind, text):
            stale.append(
                f"the {kind} confirmation {proposals[kind][-1][0]} no longer covers the current {name}; "
                f"after the user agrees to the new text, record it with workflow confirm (kind {kind})"
            )
    return stale


def is_external_reference(value: str) -> bool:
    if any(character.isspace() for character in value):
        return False
    try:
        parsed = urlparse(value)
    except ValueError:
        # urllib rejects malformed bracketed hosts (for example ``http://[``) by raising rather
        # than returning a parse result. References are untrusted workspace data, so malformed
        # URLs are validation failures, not exceptions that may escape the CLI.
        return False
    if parsed.scheme in {"http", "https"}:
        return bool(parsed.netloc)
    prefixes = "|".join(EXTERNAL_IDENTIFIER_PREFIXES)
    return bool(re.fullmatch(rf"(?:{prefixes}):\S+", value))


def read_text(path: Path, *, preserve_newlines: bool = False) -> str:
    """Read UTF-8 text, turning both I/O and decode failures into WorkspaceError.

    `UnicodeDecodeError` is a `ValueError`, not an `OSError`, so a file holding invalid UTF-8
    bytes slips straight through an `except OSError` guard. Every text read in this module goes
    through here so a corrupt file is reported, not raised as a traceback at the caller.
    """
    try:
        if preserve_newlines:
            return path.read_bytes().decode("utf-8")
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise WorkspaceError(f"cannot read {path}: {error}") from error


def document_sha256(text: str) -> str:
    """Hash exact document content without normalizing line endings."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def load_json(path: Path) -> dict[str, Any]:
    try:
        raw = json.loads(read_text(path))
    except json.JSONDecodeError as error:
        raise WorkspaceError(f"cannot read {path}: {error}") from error
    if not isinstance(raw, dict):
        raise WorkspaceError(f"{path} must contain a JSON object")
    return raw


def _fsync_directory(path: Path) -> None:
    try:
        descriptor = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, path)
        _fsync_directory(path.parent)
    except UnicodeEncodeError as error:
        temporary_path.unlink(missing_ok=True)
        raise WorkspaceError(f"cannot write {path} as UTF-8: {error}") from error
    except BaseException:
        temporary_path.unlink(missing_ok=True)
        raise


def atomic_write_json(path: Path, value: dict[str, Any]) -> None:
    atomic_write_text(path, json.dumps(value, indent=2, ensure_ascii=False) + "\n")


# P3 lock liveness. `owner.json` names the pid, the host and an opaque start token of the process
# that took the lock; tokens are compared by equality only, never parsed.
PROC_ROOT = Path("/proc")
LOCK_OWNER_FILENAME = "owner.json"
LOCK_IDENTITY_KEYS = ("pid", "host", "started", "created")
# The calling process's own token, read once per process id: every lock it takes records the same
# value, and a forked child, which has its own start time, reads its own.
_OWN_START_TOKEN: "dict[int, str]" = {}


def process_start_token(pid: int) -> str:
    """An opaque start-time token for `pid`, or "" when it cannot be read.

    Linux: field 22 of /proc/<pid>/stat, counted after the last `)` so a command name holding spaces
    or parentheses cannot shift it. macOS: `ps -o lstart=` with LC_ALL=C and TZ=UTC pinned, so the
    same process gives the same token whatever the calling shell's locale or time zone.
    """
    try:
        if sys.platform.startswith("linux"):
            text = (PROC_ROOT / str(pid) / "stat").read_text(encoding="utf-8")
            # After ")" the fields start at field 3 (state), so field 22 sits at index 19.
            return f"linux:{text[text.rindex(')') + 1 :].split()[19]}"
        if sys.platform == "darwin":
            completed = subprocess.run(
                ["ps", "-o", "lstart=", "-p", str(pid)],
                capture_output=True,
                text=True,
                check=False,
                timeout=5,
                env={**os.environ, "LC_ALL": "C", "TZ": "UTC"},
            )
            value = completed.stdout.strip()
            return f"darwin:{value}" if completed.returncode == 0 and value else ""
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return ""
    return ""


def own_start_token() -> str:
    """This process's start token, read once per process id and cached."""
    pid = os.getpid()
    if pid not in _OWN_START_TOKEN:
        _OWN_START_TOKEN[pid] = process_start_token(pid)
    return _OWN_START_TOKEN[pid]


def _read_lock_owner(path: Path) -> "dict[str, Any] | None":
    """The lock's owner.json as an object, None when missing; an unreadable file is an empty dict."""
    owner_path = path / LOCK_OWNER_FILENAME
    try:
        value = json.loads(owner_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _owner_status(owner: "dict[str, Any] | None") -> "tuple[str, str]":
    """Judge one owner record: (live | stale | unknown, reason). See lock_status."""
    if owner is None:
        return "unknown", "no owner"
    pid = owner.get("pid")
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return "unknown", "unreadable owner"
    if "host" not in owner:
        return "unknown", "legacy owner"
    started = owner.get("started")
    if not isinstance(started, str) or not started:
        return "unknown", "no start token"
    if owner["host"] != socket.gethostname():
        return "unknown", f"foreign host {owner['host']}"
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return "stale", "dead pid"
    except PermissionError:
        pass  # the pid exists under another user: alive
    except (OSError, OverflowError):
        return "unknown", "pid check failed"
    current = process_start_token(pid)
    if not current:
        return "unknown", "start token unreadable"
    if current != started:
        return "stale", "pid reused"
    return "live", "owner alive"


def lock_status(path: Path) -> "tuple[str, str]":
    """Whether a lock directory's owner is live, stale or unknown, with the reason.

    1. no owner.json: unknown. 2. no host, or no start token: unknown. 3. a foreign host: unknown.
    4. a dead pid: stale (a PermissionError counts as alive). 5. an unreadable current token:
    unknown. 6. a different token: stale (pid reused). 7. otherwise live. Only `stale` may be
    removed, and only by `research-project unlock`.
    """
    return _owner_status(_read_lock_owner(path))


def _lock_workspace_root(path: Path) -> "Path | None":
    """The workspace root above a lock path, else $RESEARCH_WORKSPACE, else None."""
    for ancestor in path.absolute().parents:
        if _is_workspace_root(ancestor):
            return ancestor
    configured = os.environ.get(WORKSPACE_ROOT_ENV_VAR, "").strip()
    return Path(configured).expanduser() if configured else None


def busy_lock_message(path: Path) -> str:
    """The busy-lock refusal: the owner's status, its reason, and the unlock command."""
    status, reason = lock_status(path)
    command = f"research-project unlock {shlex.quote(str(path))}"
    root = _lock_workspace_root(path)
    if root is not None:
        command += f" --workspace-root {shlex.quote(str(root))}"
    return (
        f"workspace lock is busy: {path}; owner status: {status} ({reason}); "
        f"unlock removes only a stale lock: {command}"
    )


def _unlock_scope(path: Path, workspace_root: Path) -> Path:
    """The resolved lock directory `unlock` may act on, or a refusal."""
    root = workspace_root.expanduser().resolve()
    target = path.expanduser().resolve()
    if target == root or not target.is_relative_to(root):
        raise WorkspaceError(f"refusing to unlock {path}: it resolves to {target}, outside the workspace root {root}")
    if not target.name.endswith(".lock"):
        raise WorkspaceError(f"refusing to unlock {target}: its name does not end in .lock")
    if not target.is_dir():
        raise WorkspaceError(f"refusing to unlock {target}: not a lock directory")
    extras = sorted(child.name for child in target.iterdir() if child.name != LOCK_OWNER_FILENAME)
    if extras:
        raise WorkspaceError(
            f"refusing to unlock {target}: it holds more than owner.json ({', '.join(extras)}); inspect it by hand"
        )
    return target


def unlock_lock(path: Path, workspace_root: Path) -> "tuple[dict[str, Any], int]":
    """Remove one stale lock directory with an identity re-check; (JSON result, exit code).

    The lock is renamed to a tombstone first, so no one can acquire the old path while it is judged
    again. Only an owner identical to the first read (pid, host, started, created) and still stale is
    removed. Anything else is restored without replacing: `mkdir` fails if a new holder took the
    path. A failed restore keeps the tombstone and names both paths. Takes no lock itself.
    """
    target = _unlock_scope(path, workspace_root)
    first = _read_lock_owner(target)
    status, reason = _owner_status(first)
    if status != "stale":
        return {"status": status, "reason": reason, "removed": False}, 1
    tombstone = target.with_name(f"{target.name}.tombstone-{os.getpid()}-{uuid.uuid4().hex[:8]}")
    try:
        os.rename(target, tombstone)
    except OSError as error:
        raise WorkspaceError(f"cannot move {target} aside for unlock: {error}") from error
    second = _read_lock_owner(tombstone)
    # A missing or unreadable second read is never identical.
    identical = bool(first and second and all(second.get(key) == first.get(key) for key in LOCK_IDENTITY_KEYS))
    if identical:
        status, reason = _owner_status(second)
    if identical and status == "stale":
        try:
            (tombstone / LOCK_OWNER_FILENAME).unlink()
            tombstone.rmdir()
        except OSError as error:
            return {
                "status": status,
                "reason": reason,
                "removed": False,
                "tombstone": str(tombstone),
                "lock": str(target),
                "error": f"cannot remove tombstone {tombstone} of {target}: {error}",
            }, 1
        return {"status": status, "reason": reason, "removed": True}, 0
    try:
        os.mkdir(target)
        os.replace(tombstone / LOCK_OWNER_FILENAME, target / LOCK_OWNER_FILENAME)
        tombstone.rmdir()
    except OSError as error:
        return {
            "status": status,
            "reason": "owner changed during unlock",
            "removed": False,
            "tombstone": str(tombstone),
            "lock": str(target),
            "error": f"cannot restore tombstone {tombstone} to {target}: {error}",
        }, 1
    status, reason = lock_status(target)
    return {"status": status, "reason": reason, "removed": False}, 1


class DirectoryLock(AbstractContextManager["DirectoryLock"]):
    """A cross-process lock based on atomic directory creation."""

    def __init__(self, path: Path, timeout: float = 5.0) -> None:
        self.path = path
        self.timeout = timeout
        self.acquired = False

    def __enter__(self) -> "DirectoryLock":
        deadline = time.monotonic() + self.timeout
        host, started = socket.gethostname(), own_start_token()
        while True:
            try:
                self.path.mkdir()
                self.acquired = True
                owner = {
                    "pid": os.getpid(),
                    "created": now_iso(),
                    "host": host,
                    "started": started,
                }
                try:
                    atomic_write_json(self.path / LOCK_OWNER_FILENAME, owner)
                except BaseException:
                    self.acquired = False
                    self.path.rmdir()
                    raise
                return self
            except FileExistsError as error:
                if time.monotonic() >= deadline:
                    raise WorkspaceConflict(busy_lock_message(self.path)) from error
                time.sleep(0.05)

    def __exit__(self, exc_type: object, exc_value: object, traceback: object) -> None:
        if self.acquired:
            (self.path / "owner.json").unlink(missing_ok=True)
            try:
                self.path.rmdir()
            except OSError as error:
                # Never mask an exception raised inside the `with` body: that error is what
                # the caller needs to see, and it is often the reason the lock directory is
                # not empty in the first place.
                if exc_type is None:
                    raise WorkspaceError(f"cannot release workspace lock {self.path}: {error}") from error
                return
            self.acquired = False


def _unexpected_fields(value: dict[str, Any], allowed: set[str] | frozenset[str], label: str, report: ValidationReport) -> None:
    extras = field_errors(value, allowed).unknown
    if extras:
        report.errors.append(
            f"{label}: unexpected fields: {', '.join(extras)}; allowed: {', '.join(sorted(allowed))} "
            f"({NEWER_PLUGIN_HINT})"
        )


def _missing_fields(value: dict[str, Any], required: set[str] | frozenset[str], label: str, report: ValidationReport) -> None:
    missing = field_errors(value, frozenset(), required).missing
    if missing:
        report.errors.append(f"{label}: missing fields: {', '.join(missing)}")


def recorded_root_paths(state: object) -> "dict[str, str]":
    """The path of every recorded worktree name, read leniently from a state of any shape.

    A reference's root may be one of the four built-in words or the name recorded on a worktree entry,
    and that entry's path is the root. Only a well-formed name over an absolute path is a root: a hand
    edit must reach `_validate_worktrees` as an error rather than widening the vocabulary quietly.
    """
    worktrees = state.get("worktrees") if isinstance(state, dict) else None
    if not isinstance(worktrees, list):
        return {}
    roots: dict[str, str] = {}
    for entry in worktrees:
        if not isinstance(entry, dict):
            continue
        name, path = entry.get("name"), entry.get("path")
        if (
            _non_empty_string(name) and name not in REFERENCE_ROOTS and WORKTREE_NAME_PATTERN.fullmatch(name)
            and _non_empty_string(path) and Path(path).is_absolute()
            and entry.get("kind") != "none"
        ):
            roots.setdefault(name, path)
    return roots


def _is_local_root(root: object, named_roots: "dict[str, str]") -> TypeGuard[str]:
    """A root is a built-in word or a recorded worktree name; both are looked up, never assumed."""
    return isinstance(root, str) and (root in REFERENCE_ROOTS or root in named_roots)


def _allowed_roots(named_roots: "dict[str, str]") -> str:
    """What a refusal lists as allowed: the four built-ins, then the recorded names when there are any."""
    words = ", ".join(sorted(REFERENCE_ROOTS))
    names = ", ".join(sorted(named_roots))
    return f"{words} or a recorded name ({names})" if names else f"{words} and no worktree name is recorded"


def _resolve_local_reference(
    project_dir: Path,
    working_directory: Path,
    root: str,
    path: str,
    *,
    named_roots: "dict[str, str] | None" = None,
) -> tuple[Path | None, str | None]:
    relative = Path(path)
    if relative.is_absolute() or ".." in relative.parts:
        return None, "local reference paths must be relative and cannot contain '..'"
    # Enumerated rather than defaulted: the previous form resolved anything that was not
    # "workspace" against working_directory, so a new root would have silently pointed at the
    # target repository and a mistyped one would have resolved instead of being refused.
    named = named_roots or {}
    if root == "workspace":
        base = project_dir
    elif root == "workspace_root":
        base = project_dir.parent
    elif root == "target":
        base = working_directory
    elif root in named:
        base = Path(named[root])
    else:
        names = ", ".join(sorted(named))
        hint = f"recorded names: {names}" if names else "no worktree name is recorded"
        return None, f"unknown local reference root {root!r}; {hint}"
    try:
        resolved_base = base.resolve()
        resolved = (base / relative).resolve()
        resolved.relative_to(resolved_base)
    except (OSError, ValueError):
        return None, f"reference escapes its {root} root"
    return resolved, None


# One sentence for every kind of finished work whose files have since moved, so a deliverable, an
# evidence file and a working directory are described the same way. 35 of 87 historical projects
# failed standalone validation only through these three, while the commit path already treated
# them as history; the two paths now agree.
MOVED_HISTORY_NOTE = (
    "the task was already terminal, so this is history that has moved rather than an unfinished task. "
    "Record where it went in a dated correction."
)


def _missing_working_directory(state: dict[str, Any], working_directory: Path, report: ValidationReport) -> None:
    """A finished project's target may be gone (a removed worktree, a deleted checkout); an active one may not."""
    message = f"project: working_directory does not exist: {working_directory}"
    if state.get("status") in ("DONE", "CANCELLED"):
        report.warnings.append(
            f"{message}; the project is finished, so this is history that has moved (for example a "
            "removed worktree), not missing work."
        )
    else:
        report.errors.append(message)


def _validate_output_reference(
    value: object,
    label: str,
    project_dir: Path,
    working_directory: Path,
    require_exists: bool,
    report: ValidationReport,
    *,
    named_roots: "dict[str, str] | None" = None,
    missing_is_error: bool = True,
) -> None:
    if not isinstance(value, dict):
        report.errors.append(f"{label}: output must be an object")
        return
    _missing_fields(value, {"root", "path", "required"}, label, report)
    _unexpected_fields(value, {"root", "path", "required"}, label, report)
    root = value.get("root")
    path = value.get("path")
    required = value.get("required")
    named = named_roots or {}
    if not _is_local_root(root, named):
        report.errors.append(f"{label}: invalid root {root!r}; allowed: {_allowed_roots(named)}")
        return
    if not _non_empty_string(path):
        report.errors.append(f"{label}: path must be a non-empty string")
        return
    if not isinstance(required, bool):
        report.errors.append(f"{label}: required must be a boolean")
        return
    if root == "external":
        if not is_external_reference(path):
            report.errors.append(f"{label}: invalid external reference {path!r}; {EXTERNAL_REFERENCE_RULE}")
        return
    resolved, error = _resolve_local_reference(project_dir, working_directory, root, path, named_roots=named)
    if error:
        report.errors.append(f"{label}: {error}: {path}")
    elif require_exists and required and resolved is not None and not resolved.exists():
        missing = f"required output does not exist: {root}:{path}"
        if missing_is_error:
            report.errors.append(f"{label}: {missing}")
        else:
            # The task was already terminal before this commit, so the record is not claiming
            # something untrue — the deliverable has moved or gone since. Erroring here would make
            # the project uncommittable, and the dated correction the skill prescribes for exactly
            # this situation is itself a commit.
            report.warnings.append(f"{label}: {missing}; {MOVED_HISTORY_NOTE}")


def _validate_evidence_reference(
    value: object,
    label: str,
    project_dir: Path,
    working_directory: Path,
    require_exists: bool,
    report: ValidationReport,
    *,
    named_roots: "dict[str, str] | None" = None,
    missing_is_error: bool = True,
) -> None:
    if not isinstance(value, dict):
        report.errors.append(f"{label}: evidence must be an object")
        return
    _missing_fields(value, {"root", "path", "anchor"}, label, report)
    _unexpected_fields(value, {"root", "path", "anchor"}, label, report)
    root = value.get("root")
    path = value.get("path")
    anchor = value.get("anchor")
    named = named_roots or {}
    if not _is_local_root(root, named):
        report.errors.append(f"{label}: invalid root {root!r}; allowed: {_allowed_roots(named)}")
        return
    if not _non_empty_string(path):
        report.errors.append(f"{label}: path must be a non-empty string")
        return
    if anchor is not None and not _non_empty_string(anchor):
        report.errors.append(f"{label}: anchor must be null or a non-empty string")
    if root == "external":
        if not is_external_reference(path):
            report.errors.append(f"{label}: invalid external evidence reference {path!r}; {EXTERNAL_REFERENCE_RULE}")
        return
    resolved, error = _resolve_local_reference(project_dir, working_directory, root, path, named_roots=named)
    if error:
        report.errors.append(f"{label}: {error}: {path}")
    elif require_exists and resolved is not None and not resolved.is_file():
        missing = f"evidence file does not exist: {root}:{path}"
        if missing_is_error:
            report.errors.append(f"{label}: {missing}")
        else:
            report.warnings.append(f"{label}: {missing}; {MOVED_HISTORY_NOTE}")


def _validate_effect(value: object, label: str, report: ValidationReport) -> str | None:
    if not isinstance(value, dict):
        report.errors.append(f"{label}: effect must be an object")
        return None
    _missing_fields(value, {"kind", "description"}, label, report)
    _unexpected_fields(value, {"kind", "description"}, label, report)
    kind = value.get("kind")
    description = value.get("description")
    if not _enum_string(kind, EFFECT_KINDS):
        report.errors.append(f"{label}: invalid effect kind {kind!r}; allowed: {', '.join(sorted(EFFECT_KINDS))}")
        return None
    if kind != "none" and not _non_empty_string(description):
        report.errors.append(f"{label}: non-none effects require a description")
    if kind == "none" and description is not None:
        report.errors.append(f"{label}: a none effect must have a null description")
    return kind


def authorization_findings(task: dict[str, Any], task_status: str | None) -> list[str]:
    """The one rule for a task that needs authorization it does not hold: RUNNING and DONE need `explicit`."""
    authorization = task.get("authorization")
    if not isinstance(authorization, dict) or authorization.get("required") is not True:
        return []
    if isinstance(task_status, str) and task_status in {"RUNNING", "DONE"} and authorization.get("status") != "explicit":
        return [f"{task_status} task requires explicit authorization"]
    return []


def receipt_findings(task: dict[str, Any]) -> list[str]:
    """The one rule for a finished external effect: it needs a durable receipt."""
    effect = task.get("effect")
    kind = effect.get("kind") if isinstance(effect, dict) else None
    receipts = task.get("receipts")
    if kind == "external" and not (isinstance(receipts, list) and receipts):
        return ["completed external effect requires a durable receipt"]
    return []


def _validate_authorization(
    value: object,
    label: str,
    effect_kind: str | None,
    task_status: str | None,
    report: ValidationReport,
) -> None:
    if not isinstance(value, dict):
        report.errors.append(f"{label}: authorization must be an object")
        return
    fields = NESTED_INPUTS["authorization"][0]
    _missing_fields(value, fields, label, report)
    _unexpected_fields(value, fields, label, report)
    required = value.get("required")
    status = value.get("status")
    if not isinstance(required, bool):
        report.errors.append(f"{label}: required must be a boolean")
        return
    if not _enum_string(status, AUTHORIZATION_STATUSES):
        report.errors.append(
            f"{label}: invalid authorization status {status!r}; allowed: {', '.join(sorted(AUTHORIZATION_STATUSES))}"
        )
        return
    if effect_kind in {"destructive", "external"} and not required:
        report.errors.append(f"{label}: {effect_kind} effects must require authorization")
    if not required and status != "not_required":
        report.errors.append(f"{label}: non-required authorization must use status 'not_required'")
    if required and status == "not_required":
        report.errors.append(f"{label}: required authorization cannot use status 'not_required'")
    if status == "explicit":
        for field_name in ("scope", "source"):
            if not _non_empty_string(value.get(field_name)):
                report.errors.append(f"{label}: explicit authorization requires {field_name}")
        if not _is_timestamp(value.get("authorized_at")):
            report.errors.append(f"{label}: explicit authorization requires a timezone-aware authorized_at")
    elif any(value.get(field_name) is not None for field_name in ("source", "authorized_at")):
        report.errors.append(f"{label}: source and authorized_at must be null unless status is explicit")
    for finding in authorization_findings({"authorization": value}, task_status):
        report.errors.append(f"{label}: {finding}")


def _validate_receipt(value: object, label: str, report: ValidationReport) -> None:
    if not isinstance(value, dict):
        report.errors.append(f"{label}: receipt must be an object")
        return
    fields = NESTED_INPUTS["receipt"][0]
    _missing_fields(value, fields, label, report)
    _unexpected_fields(value, fields, label, report)
    for field_name in ("kind", "value", "destination"):
        if not _non_empty_string(value.get(field_name)):
            report.errors.append(f"{label}: {field_name} must be a non-empty string")
    receipt_value = value.get("value")
    if _non_empty_string(receipt_value) and not is_external_reference(receipt_value):
        report.errors.append(
            f"{label}: value must be an http(s) URL with a host, or a durable identifier "
            f"prefixed with one of: " + ", ".join(f"{prefix}:" for prefix in EXTERNAL_IDENTIFIER_PREFIXES)
        )
    if not _is_timestamp(value.get("timestamp")):
        report.errors.append(f"{label}: timestamp must be timezone-aware ISO-8601")


def _check_dependencies(tasks_by_id: dict[str, dict[str, Any]], report: ValidationReport) -> None:
    graph: dict[str, list[str]] = {}
    for task_id, task in tasks_by_id.items():
        dependencies = task.get("depends_on")
        if not isinstance(dependencies, list) or not all(_non_empty_string(item) for item in dependencies):
            report.errors.append(f"task {task_id}: depends_on must be a list of non-empty task IDs")
            dependencies = []
        elif len(set(dependencies)) != len(dependencies):
            report.errors.append(f"task {task_id}: depends_on contains duplicates")
        graph[task_id] = dependencies
        for dependency in dependencies:
            if dependency not in tasks_by_id:
                report.errors.append(f"task {task_id}: unknown dependency {dependency}")

    visiting: set[str] = set()
    visited: set[str] = set()

    def visit(task_id: str, path: list[str]) -> None:
        if task_id in visiting:
            cycle_start = path.index(task_id)
            report.errors.append(f"dependency cycle: {' -> '.join(path[cycle_start:])}")
            return
        if task_id in visited:
            return
        visiting.add(task_id)
        for dependency in graph.get(task_id, []):
            if dependency in graph:
                visit(dependency, [*path, dependency])
        visiting.remove(task_id)
        visited.add(task_id)

    for task_id in graph:
        visit(task_id, [task_id])

    for task_id, task in tasks_by_id.items():
        if not _enum_string(task.get("status"), {"RUNNING", "DONE"}):
            continue
        for dependency in graph.get(task_id, []):
            dependency_status = tasks_by_id.get(dependency, {}).get("status")
            if dependency_status != "DONE":
                report.errors.append(
                    f"task {task_id}: {task.get('status')} task has unsatisfied dependency "
                    f"{dependency} ({dependency_status})"
                )


def _read_nonempty(path: Path, label: str, report: ValidationReport) -> str:
    try:
        content = read_text(path)
    except WorkspaceError as error:
        report.errors.append(f"cannot read {label}: {error}")
        return ""
    if not content.strip():
        report.errors.append(f"{label} must not be empty")
    return content


# The specification sections the skill asks for, each with the wordings already in use across
# existing projects. Three closed projects spell these three different ways, so a strict heading
# check would fail history that was correct when it was written: the check warns, and the canonical
# name in the first element is what it names. A recogniser matches, so "Scope" satisfies both scope
# sections and "Deliverables and authorization" satisfies deliverables and authorization alike.
SPEC_CANONICAL_SECTIONS: "tuple[tuple[str, str], ...]" = (
    ("Objective and audience", r"objective"),
    ("In scope", r"in scope|^scope\b"),
    ("Out of scope", r"out of scope|^scope\b"),
    ("Constraints and important assumptions", r"constraint|assumption"),
    ("Success and verification criteria", r"success|verification"),
    ("Deliverables and roots", r"deliverable"),
    ("Destructive and external actions", r"destructive|external|authoriz"),
)


# The briefing sections the skill asks for, in the order `init` writes them. Unlike the
# specification table below, no historical project predates this contract, so the recognisers exist
# to tolerate a reworded heading rather than to excuse one already in use.
BRIEFING_CANONICAL_SECTIONS: "tuple[tuple[str, str], ...]" = (
    ("Stated requirements", r"stated requirement|requirement"),
    ("Verified facts", r"verified|fact"),
    ("Corrected assumptions", r"corrected|assumption"),
    ("Background", r"background|context"),
    ("Open questions for grill", r"open question|question"),
)

# Each skeleton body is one line beginning with this marker, so an untouched briefing is
# distinguishable from a written one. A section whose every line still starts here has no content,
# which is the whole failure the briefing step exists to prevent: a file that looks structured and
# says nothing.
BRIEFING_PLACEHOLDER_PREFIX = "_Not yet written"

# What each skeleton section prompts for. Keyed by canonical name so a heading and its prompt cannot
# drift apart, and rendered by `_briefing_skeleton` in the order the contract declares.
BRIEFING_SECTION_PROMPTS = {
    "Stated requirements": "the user's requirements in their own words, recorded before anything is checked",
    "Verified facts": "each claim that was checked, with the source that establishes it",
    "Corrected assumptions": "what was assumed, what is actually true, and the source that settles it",
    "Background": "how the affected system works today, for context the user may not have",
    "Open questions for grill": "what the briefing could not settle, which becomes grill's first frontier",
}


def _briefing_skeleton(title: str) -> str:
    """The briefing every new project starts from: the contract's headings, none of them written.

    Writing the headings rather than an empty file makes the step's shape discoverable from the
    file itself, and the placeholder prefix is what lets validation tell this apart from a briefing
    somebody actually wrote.
    """
    sections = "".join(
        f"## {canonical}\n\n{BRIEFING_PLACEHOLDER_PREFIX}: {BRIEFING_SECTION_PROMPTS[canonical]}._\n\n"
        for canonical, _ in BRIEFING_CANONICAL_SECTIONS
    )
    return f"# {title} \u2014 briefing\n\n{sections}"


def _level_two_sections(markdown: str) -> "list[tuple[str, str]]":
    r"""Every `##` heading in document order, paired with the body that follows it.

    `###` and deeper do not match, because `\s` cannot consume the third `#`.
    """
    headings = list(re.finditer(r"^##\s+(.+?)\s*$", markdown, re.MULTILINE))
    sections = []
    for index, heading in enumerate(headings):
        end = headings[index + 1].start() if index + 1 < len(headings) else len(markdown)
        sections.append((heading.group(1).strip(), markdown[heading.end() : end].strip()))
    return sections


def _is_unwritten(body: str) -> bool:
    """Whether a section body is still nothing but skeleton placeholder lines."""
    lines = [line.strip() for line in body.splitlines() if line.strip()]
    return not lines or all(line.startswith(BRIEFING_PLACEHOLDER_PREFIX) for line in lines)


def briefing_section_warnings(briefing_markdown: str) -> "list[str]":
    """Name each canonical briefing section the file does not cover, or leaves unwritten.

    Warnings only, and never errors: `briefing.md` postdates every project already in a workspace,
    so a missing one must not retroactively invalidate history or block a reopened project. An
    empty body warns as well as a missing heading, because the skeleton `init` writes already has
    every heading.
    """
    sections = _level_two_sections(briefing_markdown)
    if not sections:
        return ["briefing.md has no '##' sections to check"]
    warnings = []
    for canonical, recogniser in BRIEFING_CANONICAL_SECTIONS:
        matched = [body for heading, body in sections if re.search(recogniser, heading, re.IGNORECASE)]
        if not matched:
            warnings.append(f"briefing.md appears to have no '## {canonical}' section")
        elif all(_is_unwritten(body) for body in matched):
            warnings.append(f"briefing.md section '## {canonical}' is still unwritten")
    return warnings


# The planning review gate. `planning.md` is the skill-level record of what the user agreed to before
# task planning: what, why, how much, in what order. Like `briefing.md` it postdates existing
# projects, so the check warns and never errors. Unlike the briefing, absence matters: a project in
# `PLANNING`, `EXECUTING` or `REVIEW` has by definition passed the gate, and a gate whose record can
# be silently missing is not a gate. `BLOCKED` is reachable straight from `ALIGNING`, where a draft is
# the expected state, so it is not checked; `DONE` and `CANCELLED` stay quiet so history remains valid
# and reopenable. Projects begun before the split keep this document as a root `architecture.md`; it
# is read as the planning document until a `planning.md` exists. The living design is a different
# document, `artifacts/architecture.md`; its review by a Goldfish round is a gate, its content is not.
PLANNING_FILENAME = "planning.md"
LEGACY_PLANNING_FILENAME = "architecture.md"
DESIGN_DOCUMENT = "artifacts/architecture.md"
PLANNING_GATE_STATUSES = frozenset({"PLANNING", "EXECUTING", "REVIEW"})
# A project created on or after this instant that keeps its agreement in a root `architecture.md`
# is told to rename it. Set to the release instant of the version that ships the split (0.30.0).
PLANNING_SPLIT_FROM = "2026-10-20T20:49:02+00:00"
# The one line the document must carry: `Status: draft` or `Status: agreed`, in any Markdown dress
# (`**Status:** agreed`, `- status — draft`). The separator excludes line breaks, so the word and its
# value must share a line. The first occurrence wins, so keep it near the top.
PLANNING_STATUS_PATTERN = re.compile(r"\bstatus\b[^\w\r\n]*(?P<status>draft|agreed)\b", re.IGNORECASE)


def planning_path(project_dir: Path) -> Path:
    """The planning document: `planning.md`, else a legacy root `architecture.md`, else `planning.md`."""
    current = project_dir / PLANNING_FILENAME
    if current.is_file():
        return current
    legacy = project_dir / LEGACY_PLANNING_FILENAME
    return legacy if legacy.is_file() else current


def is_legacy_planning_layout(project_dir: Path) -> bool:
    """Whether the agreement still lives in a root `architecture.md` with no `planning.md`."""
    return not (project_dir / PLANNING_FILENAME).is_file() and (project_dir / LEGACY_PLANNING_FILENAME).is_file()


def planning_status(planning_markdown: str) -> "str | None":
    """The review status the document declares, `draft` or `agreed`, or None when it declares none."""
    match = PLANNING_STATUS_PATTERN.search(planning_markdown)
    return match.group("status").lower() if match else None


# The transition the alignment gate guards: leaving the alignment phases for the working ones.
GATE_FROM = frozenset({"ALIGNING", "BLOCKED"})
GATE_TO = frozenset({"PLANNING", "EXECUTING"})


def task_durable_enabled(state: dict[str, Any]) -> bool:
    """Whether tasks carry `block_generation` and `assignment_counter`: a valid policy 4 or later."""
    if not isinstance(state, dict):
        return False
    policy, valid = _policy_value(state)
    return valid and policy >= 4


def task_packets_enabled(state: dict[str, Any]) -> bool:
    """Whether tasks may carry `spec_refs` and `decision_refs`: a valid policy 5 or later."""
    if not isinstance(state, dict):
        return False
    policy, valid = _policy_value(state)
    return valid and policy >= 5


def stamp_transitions(before: "dict[str, Any] | None", after: dict[str, Any]) -> dict[str, Any]:
    """The `block_generation` and `assignment_counter` values `after` must carry, from the task it replaces.

    `before` is None for a new task. A re-block (`task block` on a BLOCKED task) is not visible in a diff, so
    `task block` bumps the generation itself; this function covers entering BLOCKED and RUNNING and assignment edits.
    A task entering RUNNING keeps `assignment_started_at` current, but only when it already carries `started_at`
    (before or after the transition): a project that never gained that stamp never gains this one either, which
    is the compatibility rule for projects older than both fields.
    """
    old = before or {}
    for name in TASK_DURABLE_FIELDS:
        if name in old and type(old[name]) is not int:
            raise WorkspaceError(f"cannot stamp a task whose {name} is {old[name]!r}; repair it first")
    generation = old.get("block_generation", 0)
    counter = old.get("assignment_counter", 0)
    status = after.get("status")
    if status == "BLOCKED" and old.get("status") != "BLOCKED":
        generation += 1
    if status == "RUNNING" and old.get("status") != "RUNNING":
        counter += 1
    elif before is not None and any(
        before.get(name, ASSIGNMENT_DEFAULTS.get(name)) != after.get(name, ASSIGNMENT_DEFAULTS.get(name))
        for name in ASSIGNMENT_FIELDS
    ):
        counter += 1
    stamped: dict[str, Any] = {"block_generation": generation, "assignment_counter": counter}
    if status == "RUNNING" and old.get("status") != "RUNNING" and (old.get("started_at") or after.get("started_at")):
        stamped["assignment_started_at"] = now_iso()
    return stamped


def task_stamps_enabled(state: dict[str, Any]) -> bool:
    """Whether task start and finish may write `started_at` and `finished_at` into this project."""
    return state.get("schema_version") == 4 and is_new_project(state)


def task_start_bases(state: dict[str, Any], task: dict[str, Any]) -> list[dict[str, Any]]:
    """The assignment base: per worktree the task writes in, its HEAD and the paths changed there now."""
    import workspace_gates as gates

    bases: list[dict[str, Any]] = []
    for entry in gates._worktree_candidates(state):
        repo = Path(entry["path"])
        if not gates._task_paths(state, task, repo):
            continue
        commit = gates._head_of_root(repo)
        if not commit:
            continue
        changed = sorted({change.path for change in gates.changed_files(repo, commit)})
        bases.append({"path": str(repo), "commit": commit, "changed": changed})
    return sorted(bases, key=lambda item: item["path"])


def _stale_confirmation_message(document: str, kind: str, bound: bool) -> str:
    if bound:
        return (
            f"{document} changed after its {kind} confirmation, so that confirmation no longer covers it; "
            f"once the user agrees to the current text, record it again with 'workflow confirm' (kind {kind})"
        )
    return (
        f"the {kind} confirmation predates content binding and cannot show it covers the current {document}; "
        f"record the user's answer again with 'workflow confirm' (kind {kind})"
    )


def alignment_gate_errors(project_dir: Path, previous: dict[str, Any], candidate: dict[str, Any]) -> "list[str]":
    """Why a new project may not leave ALIGNING yet; empty for a legacy project or any other move.

    85 projects could leave ALIGNING on a legal transition alone: the specification, the agreed
    architecture and the confirmations were warnings at most, and projects did. For a project created
    on or after `GATES_ENFORCED_FROM` this refuses the one transition that matters and names what is
    missing and the command that records it. Only that transition: a reopened project, a design
    revision reopened as a draft mid-execution, and every other move stay ungated, because a check on
    the whole state would wedge exactly the design revision the skill requires.

    What it can prove is that the tool's confirmation path ran for the proposal the documents now
    hold. It cannot prove the user agreed; the response text is the agent's. That is why several
    independent facts are required rather than one.
    """
    if previous.get("status") not in GATE_FROM or candidate.get("status") not in GATE_TO:
        return []
    # Keyed on the raw policy, and before the legacy return: a policy-2 project never leaves ALIGNING
    # without a delivery target, whatever its creation date.
    rules = delivery_rules(candidate)
    target_problem = (
        f"a policy-{rules.policy} project may not leave {previous.get('status')} without a delivery_target "
        f"({', '.join(DELIVERY_TARGETS)}); record it with 'workflow confirm' (kind alignment, delivery_target) "
        "or 'workflow retarget'"
        if has_target_rules(rules.policy) and rules.target is None
        else None
    )
    if not is_new_project(candidate):
        return [target_problem] if target_problem else []
    missing: list[str] = []
    if target_problem:
        missing.append(target_problem)
    spec_path = project_dir / "spec.md"
    spec_text = read_text(spec_path) if spec_path.is_file() else ""
    sections = spec_section_warnings(spec_text) if spec_text else ["spec.md is missing"]
    if sections:
        missing.append(
            "the specification is incomplete (" + "; ".join(sections) + "); fill the seven sections with "
            "'workflow round' or 'edit spec --sections-json'"
        )
    planning_file = planning_path(project_dir)
    planning_text = read_text(planning_file) if planning_file.is_file() else ""
    status = planning_status(planning_text) if planning_text else None
    if status != "agreed":
        state_word = "missing" if not planning_text else ("has no status line" if status is None else "is a draft")
        missing.append(f"{planning_file.name} {state_word}; it must be agreed through 'workflow confirm' (kind planning)")
    recorded = recorded_confirmations(spec_text)
    proposals = recorded_proposals(spec_text)
    requirements_digest = proposal_digest("requirements", spec_text)
    planning_digest = proposal_digest("planning", planning_text)
    if not recorded["requirements"]:
        missing.append("no requirements confirmation was recorded; record the user's answer with 'workflow confirm' (kind requirements)")
    elif not any(sha == requirements_digest for _, sha in proposals["requirements"]):
        missing.append(
            _stale_confirmation_message("the specification", "requirements", bool(proposals["requirements"]))
        )
    reviewed = [review_id for review_id, _ in recorded["planning"] if review_id in planning_text]
    if not reviewed:
        missing.append(
            f"no planning confirmation naming a review identifier present in {planning_file.name} was recorded; "
            "record the user's answer with 'workflow confirm' (kind planning)"
        )
    elif not any(sha == planning_digest and review_id in planning_text for review_id, sha in proposals["planning"]):
        missing.append(_stale_confirmation_message(planning_file.name, "planning", bool(proposals["planning"])))
    if not missing:
        return []
    return [
        f"a project created on or after {GATES_ENFORCED_FROM} may not leave {previous.get('status')} for "
        f"{candidate.get('status')} until it is aligned: " + " | ".join(missing)
    ]


def _output_paths(task: dict[str, Any]) -> "set[str]":
    outputs = task.get("outputs")
    if not isinstance(outputs, list):
        return set()
    return {item["path"] for item in outputs if isinstance(item, dict) and isinstance(item.get("path"), str)}


def verification_order_warnings(tasks: object) -> "list[str]":
    """Warn when a task's check names an output that only a later task produces.

    A task cannot be verified by a file that a task depending on it creates: the check is planned
    to run before it can pass. It was found one task at a time, three times in a row, in a plan that
    had been accepted whole. Matching is by text, so it is a warning and never an error, and an
    output the task itself also produces is ignored: later tasks extending a file is ordinary.
    `tasks` is arbitrary JSON here, so every field is checked before it is read.
    """
    if not isinstance(tasks, list):
        return []
    by_id = {task["id"]: task for task in tasks if isinstance(task, dict) and isinstance(task.get("id"), str)}
    children: "dict[str, list[str]]" = {}
    for task_id, task in by_id.items():
        depends_on = task.get("depends_on")
        for dependency in depends_on if isinstance(depends_on, list) else []:
            if isinstance(dependency, str):
                children.setdefault(dependency, []).append(task_id)
    found: "list[str]" = []
    for task_id, task in by_id.items():
        verification = task.get("verification")
        if task.get("status") in ("DONE", "SKIPPED") or not isinstance(verification, str):
            continue
        later: "set[str]" = set()
        pending = list(children.get(task_id, []))
        while pending:
            current = pending.pop()
            if current not in later:
                later.add(current)
                pending.extend(children.get(current, []))
        own = _output_paths(task)
        for later_id in sorted(later):
            for path in sorted(_output_paths(by_id[later_id]) - own):
                if any(len(name) >= 6 and name in verification for name in (path, Path(path).name)):
                    found.append(
                        f"task {task_id}: its verification names {path}, an output of {later_id}, which runs "
                        f"after {task_id}; that check cannot pass before {later_id} is done"
                    )
    return found


DESIGN_PATH_SPAN = re.compile(r"`([^`]+)`")
DESIGN_PATH = re.compile(r"[\w.-]+(/[\w.-]+)*\.[A-Za-z0-9]{1,5}")
DESIGN_VERSION = re.compile(r"[\d.]+")


def design_file_hints(project_dir: Path, task: "dict[str, Any]") -> "list[str]":
    """Warn when the design names a file for `task` that the task does not list among its outputs.

    Only the `Module and files` cell of the `Implementation status` row whose first cell is the task
    id is read, so a bare name or a version in the deviation cell never warns. Matching is by text and
    exact path equality, so it is a warning and never an error; a missing file, section, row or path
    gives no hint. The wording does not assume a lock: a project without gates does not lock outputs.
    """
    task_id = task.get("id")
    try:
        text = (project_dir / DESIGN_DOCUMENT).read_text(encoding="utf-8")
    except (OSError, ValueError):
        return []
    section = _design_section_text(text, DESIGN_STATUS_SECTION)
    if section is None or not isinstance(task_id, str):
        return []
    rows = [line.strip().strip("|").split("|") for line in section.splitlines() if line.strip().startswith("|")]
    spans = [span for row in rows if len(row) > 1 and row[0].strip().strip("`") == task_id
             for span in DESIGN_PATH_SPAN.findall(row[1])]
    named = [span for span in dict.fromkeys(spans)
             if DESIGN_PATH.fullmatch(span) and not DESIGN_VERSION.fullmatch(span) and span != DESIGN_DOCUMENT]
    return [
        f"task {task_id}: {DESIGN_DOCUMENT} names {path} for {task_id}, which is not among its outputs; if this "
        "project locks outputs at the first start (a gated project does), skip the task and add a new one that "
        "lists the file; otherwise add the file to the task's outputs"
        for path in named
        if path not in _output_paths(task)
    ]


PROJECT_REFERENCE = re.compile(r"\b\d{4}-\d{2}-\d{2}-\d{3}\b")


def reason_reference_warnings(before: object, after: object, workspace_root: Path) -> "list[str]":
    """Warn when a newly set skip or block reason names a project that does not exist.

    An id written before `init` returns it can resolve to a different project: a concurrent session
    took the number. Only a reason that changed is checked, so terminal history is never re-judged.
    """
    if not isinstance(before, list) or not isinstance(after, list):
        return []
    previous = {task["id"]: task for task in before if isinstance(task, dict) and isinstance(task.get("id"), str)}
    found: "list[str]" = []
    for task in after:
        if not isinstance(task, dict) or not isinstance(task.get("id"), str):
            continue
        for key in ("skip_reason", "block_reason"):
            reason = task.get(key)
            if not isinstance(reason, str) or reason == previous.get(task["id"], {}).get(key):
                continue
            for reference in sorted(set(PROJECT_REFERENCE.findall(reason))):
                if not (workspace_root / reference).is_dir():
                    found.append(
                        f"task {task['id']} {key} names project {reference}, which does not exist under "
                        f"{workspace_root}; name a project only after init has returned its id"
                    )
    return found


def planning_warnings(project_dir: Path, status: object, state: "dict[str, Any] | None" = None) -> "list[str]":
    """Warn when a project past the alignment gate has no agreed planning document to show for it.

    Two layout findings come with it, both for projects that carry the split's two files: a root
    `architecture.md` next to `planning.md` is stale, because `planning.md` wins; and a project created
    after `PLANNING_SPLIT_FROM` that keeps only the root file should rename it.
    """
    # `status` is arbitrary JSON here; an unhashable value must produce no finding, not a crash.
    if not isinstance(status, str) or status not in PLANNING_GATE_STATUSES:
        return []
    path = planning_path(project_dir)
    # `is_file`, not `exists`: a directory of that name must read as missing, not as a decode failure.
    if not path.is_file():
        return [f"{PLANNING_FILENAME} is missing; a {status} project needs an agreed planning document"]
    found: "list[str]" = []
    if path.name == PLANNING_FILENAME and (project_dir / LEGACY_PLANNING_FILENAME).is_file():
        found.append(
            f"{PLANNING_FILENAME} and a root {LEGACY_PLANNING_FILENAME} both exist; {PLANNING_FILENAME} is used. "
            f"Remove the stale root file, or move a design document to {DESIGN_DOCUMENT}"
        )
    if path.name == LEGACY_PLANNING_FILENAME and state is not None and _created_on_or_after(state, PLANNING_SPLIT_FROM):
        found.append(f"rename the root {LEGACY_PLANNING_FILENAME} to {PLANNING_FILENAME}; the design document is {DESIGN_DOCUMENT}")
    review = planning_status(read_text(path))
    if review is None:
        found.append(f"{path.name} has no recognisable 'Status: draft' or 'Status: agreed' line")
    elif review == "draft":
        found.append(f"{path.name} is still a draft; task planning requires an agreed revision")
    return found


# The design document, `artifacts/architecture.md`, is written by the first task of a project that
# writes code and kept current by every code task after it. A Goldfish round gates the first code task;
# the checks on its shape are warnings for a project created on or after `PLANNING_SPLIT_FROM` and nothing else: a docs-only plan, a
# closed project and an older project are quiet. A code task is a `local_write` task with a `target` or
# recorded-name output that is not prose; the test is a heuristic that only drives warnings.
# `writes_target_code` is that test widened for the design and diff gates: an `external` or `destructive` task
# counts with a required one.
PROSE_SUFFIXES = (".md", ".rst", ".txt")
# Sections every design carries; a profile named on its `Profiles:` line adds the others.
DESIGN_CORE_SECTIONS = (
    "Purpose and quality attributes", "Context and containers", "Modules and code layout", "Key flows",
    "Failure modes and recovery", "Evaluation plan", "Decisions", "Implementation status",
)
DESIGN_PROFILE_SECTIONS = {
    "algorithmic": ("Algorithms",),
    "concurrent-distributed": ("Concurrency and distribution",),
    "service": ("Security, privacy and limits", "Operations and rollout"),
}
DESIGN_STATUS_SECTION = "Implementation status"
DESIGN_PROFILES_LINE = re.compile(r"^\W*profiles?\W*:(?P<names>.*)$", re.IGNORECASE | re.MULTILINE)
DESIGN_HEADING = re.compile(r"^(?P<marks>#{1,6})[ \t]+(?P<title>.*?)[ \t]*#*[ \t]*$", re.MULTILINE)


def _target_code_output(item: object, *, named_roots: "dict[str, str] | None" = None) -> bool:
    """Whether an output is a file that is not prose in `target` or in a recorded worktree root.

    Only `target` and a recorded name count: the workspace holds plans and reports, and an `external`
    path is a reference, so neither is code however it is spelled.
    """
    if not (isinstance(item, dict) and isinstance(item.get("path"), str)):
        return False
    root = item.get("root")
    if root != "target" and not (isinstance(root, str) and root in (named_roots or {})):
        return False
    return not item["path"].lower().endswith(PROSE_SUFFIXES)


def is_code_task(task: object, *, named_roots: "dict[str, str] | None" = None) -> bool:
    """Whether `task` writes files that are not prose into the target or a named root (JSON is never one)."""
    if not isinstance(task, dict):
        return False
    effect = task.get("effect")
    outputs = task.get("outputs")
    if not isinstance(effect, dict) or effect.get("kind") != "local_write" or not isinstance(outputs, list):
        return False
    return any(_target_code_output(item, named_roots=named_roots) for item in outputs)


def writes_target_code(task: object, *, named_roots: "dict[str, str] | None" = None) -> bool:
    """`is_code_task`, or an `external` or `destructive` task with a required non-prose code output.

    The design and diff gates use this one, so a task that writes target or named-root code and also pushes owes
    them. An optional output (a log, a data file) never counts. The gates, personas and checks keep `is_code_task`.
    """
    if is_code_task(task, named_roots=named_roots):
        return True
    if not isinstance(task, dict):
        return False
    effect = task.get("effect")
    outputs = task.get("outputs")
    if not isinstance(effect, dict) or effect.get("kind") not in ("external", "destructive"):
        return False
    return isinstance(outputs, list) and any(
        _target_code_output(item, named_roots=named_roots) and item.get("required") is True for item in outputs
    )


SPANNING_WORKTREE_REMEDY = "split the task into one task per worktree"


def _eligible_worktree_entries(state: object) -> "list[dict[str, Any]]":
    """Recorded worktree entries a task may be gated in, read leniently from a state of any shape.

    An entry is eligible when it records a repository over a path, is not a `none` entry and is not
    removed. No on-disk check: validation is disk-independent, so the same set serves the validators
    and the gate's spanning refusal.
    """
    entries = state.get("worktrees") if isinstance(state, dict) else None
    return [
        entry
        for entry in (entries if isinstance(entries, list) else [])
        if isinstance(entry, dict)
        and _non_empty_string(entry.get("repository"))
        and _non_empty_string(entry.get("path"))
        and entry.get("kind") != "none"
        and entry.get("status") != "removed"
    ]


def _entry_containing(eligible: "list[dict[str, Any]]", working_directory: object) -> "dict[str, Any] | None":
    """The first eligible entry whose path contains `working_directory`, if any."""
    if not _non_empty_string(working_directory):
        return None
    target = Path(working_directory)
    for entry in eligible:
        try:
            target.relative_to(entry["path"])
        except ValueError:
            continue
        return entry
    return None


def _worktree_entry_for_root(
    root: object,
    eligible: "list[dict[str, Any]]",
    named_roots: "dict[str, str]",
    working_directory: object,
) -> "dict[str, Any] | None":
    """The one eligible entry a `target` or named-root output resolves to, if any."""
    if root == "target":
        containing = _entry_containing(eligible, working_directory)
        if containing is not None:
            return containing
        return next((entry for entry in eligible if entry.get("role") == "target"), None)
    if not isinstance(root, str):
        return None
    path = named_roots.get(root)
    return next((entry for entry in eligible if entry.get("path") == path), None)


def task_worktree_span(state: object, task: object) -> "list[dict[str, Any]]":
    """The distinct eligible worktree entries `task`'s required code outputs resolve to, in order.

    Only a required output that is code by `_target_code_output` semantics counts, whatever the
    task's effect kind: a `target` output resolves to the eligible entry containing the working
    directory, else to the eligible role-`target` entry, and a named-root output to the eligible
    entry recorded under that name. More than one entry is a span across worktrees.
    """
    if not isinstance(task, dict):
        return []
    eligible = _eligible_worktree_entries(state)
    named_roots = recorded_root_paths(state)
    working_directory = state.get("working_directory") if isinstance(state, dict) else None
    outputs = task.get("outputs")
    distinct: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in outputs if isinstance(outputs, list) else []:
        if not isinstance(item, dict) or item.get("required") is not True:
            continue
        if not _target_code_output(item, named_roots=named_roots):
            continue
        entry = _worktree_entry_for_root(item.get("root"), eligible, named_roots, working_directory)
        if entry is None:
            continue
        path = entry.get("path")
        if _non_empty_string(path) and path not in seen:
            seen.add(path)
            distinct.append(entry)
    return distinct


def _validate_task_worktree_span(
    state: dict[str, Any], task: dict[str, Any], label: str, report: ValidationReport
) -> None:
    """Refuse a live task whose required code outputs span worktrees; DONE and SKIPPED tasks are exempt."""
    if task.get("status") in ("DONE", "SKIPPED"):
        return
    span = task_worktree_span(state, task)
    if len(span) > 1:
        paths = ", ".join(str(entry["path"]) for entry in span)
        report.errors.append(f"{label}: required code outputs span worktrees {paths}; {SPANNING_WORKTREE_REMEDY}")


def _append_task_span_errors(state: object, report: ValidationReport) -> None:
    """Append a spanning refusal for every task in `state`, read leniently from a state of any shape."""
    if not isinstance(state, dict):
        return
    tasks = state.get("tasks")
    if not isinstance(tasks, list):
        return
    for index, task in enumerate(tasks, start=1):
        if not isinstance(task, dict):
            continue
        task_id = task.get("id")
        label = f"task {task_id}" if _non_empty_string(task_id) else f"task #{index}"
        _validate_task_worktree_span(state, task, label, report)


def _design_section_text(text: str, title: str) -> "str | None":
    """The body under the first heading that names `title`, up to the next heading of its level or above."""
    headings = list(DESIGN_HEADING.finditer(text))
    for index, heading in enumerate(headings):
        if title.lower() in heading.group("title").lower():
            level = len(heading.group("marks"))
            end = next((later.start() for later in headings[index + 1 :] if len(later.group("marks")) <= level), len(text))
            return text[heading.end() : end]
    return None


def _goldfish_warnings(project_dir: Path, state: "dict[str, Any]") -> "list[str]":
    from workspace_goldfish import goldfish_warnings

    return goldfish_warnings(project_dir, state)


def design_document_warnings(project_dir: Path, status: object, state: "dict[str, Any]") -> "list[str]":
    """Warn when a code project has no current design document: missing, short of a section, or a row behind."""
    if not isinstance(status, str) or status not in PLANNING_GATE_STATUSES:
        return []
    if not _created_on_or_after(state, PLANNING_SPLIT_FROM):
        return []
    tasks = state.get("tasks")
    named_roots = recorded_root_paths(state)
    code_tasks = (
        [
            task
            for task in tasks
            if writes_target_code(task, named_roots=named_roots) and task.get("status") != "SKIPPED"
        ]
        if isinstance(tasks, list)
        else []
    )
    if not code_tasks:
        return []
    path = project_dir / DESIGN_DOCUMENT
    if not path.is_file():
        return [
            f"{DESIGN_DOCUMENT} is missing; a project with code tasks starts with a design task that writes it "
            "(references/design-document.md)"
        ]
    text = read_text(path)
    found: "list[str]" = []
    profiles = {
        name.strip().lower()
        for line in DESIGN_PROFILES_LINE.finditer(text)
        for name in re.split(r"[,\s]+", line.group("names"))
        if name.strip()
    }
    required = list(DESIGN_CORE_SECTIONS)
    for profile in sorted(profiles & DESIGN_PROFILE_SECTIONS.keys()):
        required.extend(DESIGN_PROFILE_SECTIONS[profile])
    absent = [title for title in required if _design_section_text(text, title) is None]
    if absent:
        found.append(f"{DESIGN_DOCUMENT} lacks section(s): " + "; ".join(absent) + " (write 'Not applicable: <reason>' under one that does not apply)")
    rows = _design_section_text(text, DESIGN_STATUS_SECTION)
    if rows is not None:
        table = [line for line in rows.splitlines() if line.lstrip().startswith("|")]
        behind = [
            task["id"]
            for task in code_tasks
            if task.get("status") == "DONE"
            and isinstance(task.get("id"), str)
            and not any(re.search(rf"\b{re.escape(task['id'])}\b", line) for line in table)
        ]
        if behind:
            found.append(f"{DESIGN_DOCUMENT} has no '{DESIGN_STATUS_SECTION}' row for DONE code task(s): " + ", ".join(behind))
    return found


# Where the closing report lives, and the sections it carries. Two authored files rather than one
# generated from the other: the Markdown is the record a terminal, `grep` and `diff` can read, and the
# HTML is the same findings presented, with charts. Deriving either from the other would mean shipping
# a Markdown-to-HTML converter in a stdlib-only package and would cost the charts outright.
# The closure steps evidence may be recorded against. A closure step runs after the last task is
# terminal, so it has no task id to record under, and `record_evidence` refuses an id absent from
# `project.json` — correctly, since a typo'd task id must not silently open a new heading. A fixed
# vocabulary gives the step a heading without loosening that guard: the set is closed, so a typo here
# is refused too.
CLOSURE_STEPS = ("report",)

REPORT_DIRECTORY = "artifacts"
REPORT_MARKDOWN_FILENAME = "report.md"
REPORT_HTML_FILENAME = "report.html"

# The five sections both report files carry, with the same recogniser mechanism the briefing uses.
# `## Limitations and what was not proven` is the section a report is most tempted to omit and the
# one that makes the rest trustworthy, so it is named in the contract rather than left to judgement.
REPORT_CANONICAL_SECTIONS: "tuple[tuple[str, str], ...]" = (
    ("Summary", r"summary|abstract"),
    ("What was done", r"what was done|method|approach"),
    ("Findings and evidence", r"finding|evidence|result"),
    ("Limitations and what was not proven", r"limitation|not proven|caveat"),
    ("Open work", r"open work|follow.?up|next step|remaining"),
)

# The one `###` subsection the contract names, and the section it hangs beneath. It is a subsection
# rather than a sixth `##` because the spine above is closed, and because a graph is subordinate to a
# method narrative rather than a replacement for one. Recognised by heading, with the same reworded
# tolerance the five sections get: a structural check can find a subsection by its heading or not at
# all, since it cannot read the report's meaning.
REPORT_GRAPH_PARENT = "What was done"
REPORT_GRAPH_SUBSECTION = ("Task graph", r"task graph|dependency graph|plan and execution graph")


def _report_paths(project_dir: Path) -> "tuple[Path, Path]":
    """The Markdown and HTML report paths for a project, in that order."""
    directory = project_dir / REPORT_DIRECTORY
    return directory / REPORT_MARKDOWN_FILENAME, directory / REPORT_HTML_FILENAME


_HTML_STRIPPED_ELEMENTS = re.compile(r"<(script|style)\b[^>]*>.*?</\1\s*>", re.DOTALL | re.IGNORECASE)
_HTML_H2 = re.compile(r"<h2\b[^>]*>(.*?)</h2\s*>", re.DOTALL | re.IGNORECASE)
_HTML_H3 = re.compile(r"<h([3-6])\b[^>]*>(.*?)</h\1\s*>", re.DOTALL | re.IGNORECASE)
_HTML_TAG = re.compile(r"<[^>]+>")


def _html_headings_as_markdown(html: str) -> str:
    """Reduce an HTML report to the heading structure `_level_two_sections` reads.

    The section contract is one contract over two files, so the HTML is translated into the shape the
    Markdown reader already understands rather than the reader growing a second parser. `<h2>` becomes
    `##`, and `<h3>` through `<h6>` all become `###` because the Markdown reader they feed accepts
    `###`-or-deeper; translating only `<h3>` would let one report pass as Markdown and fail as HTML
    over a heading depth neither contract cares about. Every other tag is dropped, which leaves `<h1>`
    as prose and keeps it from passing as a section. `<style>` and `<script>` bodies are removed
    whole, so a stylesheet cannot contribute text to a section body and make an unwritten section look
    written.

    `###` cannot be mistaken for a `##` section, because `_level_two_sections` requires whitespace
    after the second `#` and finds a third there instead.

    Entities are left as they are: this text is only ever matched against heading recognisers and
    tested for emptiness, and `&amp;` is as non-empty as `&`.
    """
    text = _HTML_STRIPPED_ELEMENTS.sub(" ", html)
    text = _HTML_H2.sub(lambda match: f"\n\n## {_HTML_TAG.sub('', match.group(1)).strip()}\n\n", text)
    text = _HTML_H3.sub(lambda match: f"\n\n### {_HTML_TAG.sub('', match.group(2)).strip()}\n\n", text)
    return _HTML_TAG.sub(" ", text)


def _report_section_findings(markdown: str, label: str) -> "list[str]":
    """Name each canonical report section a file does not cover, or leaves unwritten.

    Shared by the close-time warning and the mechanical `--report` check, so the two can never
    disagree about what the contract is. HTML goes through the same reader: `_level_two_sections`
    matches Markdown `##` headings, and the HTML report's headings are `<h2>`, so the caller
    translates before calling rather than this growing a second parser.
    """
    sections = _level_two_sections(markdown)
    if not sections:
        return [f"{label} has no '##' sections to check"]
    findings = []
    for canonical, recogniser in REPORT_CANONICAL_SECTIONS:
        matched = [body for heading, body in sections if re.search(recogniser, heading, re.IGNORECASE)]
        if not matched:
            findings.append(f"{label} appears to have no '## {canonical}' section")
        elif all(_is_unwritten(body) for body in matched):
            findings.append(f"{label} section '## {canonical}' is still unwritten")
    return findings


def _report_graph_findings(markdown: str, label: str) -> "list[str]":
    """Whether the report carries a written task-graph subsection under its method section.

    Silent when the parent section is itself absent: `_report_section_findings` already reports that,
    and two findings for one missing heading would read as two problems. The subsection is looked for
    only inside the parent's body, so a `### Task graph` filed under `## Open work` does not satisfy
    the contract — where it sits is part of what was agreed.
    """
    canonical, recogniser = REPORT_GRAPH_SUBSECTION
    parent = next(pattern for name, pattern in REPORT_CANONICAL_SECTIONS if name == REPORT_GRAPH_PARENT)
    bodies = [body for heading, body in _level_two_sections(markdown) if re.search(parent, heading, re.IGNORECASE)]
    if not bodies:
        return []
    for body in bodies:
        for heading, subsection in _level_three_sections(body):
            if re.search(recogniser, heading, re.IGNORECASE) and not _is_unwritten(subsection):
                return []
    return [f"{label} has no written '### {canonical}' subsection under '## {REPORT_GRAPH_PARENT}'"]


def report_warnings(project_dir: Path, *, require_graph: bool = True) -> "list[str]":
    """Warn about incomplete existing closing reports, at close and never before.

    Warnings only, on the same reasoning as `briefing.md`: the report postdates every project already
    in a workspace, and a closed project must stay valid and stay reopenable. The trigger differs
    though. The briefing is checked from the moment a project leaves `ALIGNING`, because it is written
    in that phase; a report cannot exist before the work it reports on, so checking it any earlier
    than close would warn every project through its entire working life about a file it is correct not
    to have yet.
    """
    markdown_path, html_path = _report_paths(project_dir)
    warnings = []
    for path, label in ((markdown_path, REPORT_MARKDOWN_FILENAME), (html_path, REPORT_HTML_FILENAME)):
        if not path.exists():
            continue  # Each report format is independently optional.
        relative = f"{REPORT_DIRECTORY}/{label}"
        if not path.is_file():
            warnings.append(f"no closing report at {relative}")
            continue
        try:
            content = read_text(path)
        except WorkspaceError as error:
            warnings.append(f"{relative} is unreadable: {error}")
            continue
        if path is html_path:
            content = _html_headings_as_markdown(content)
        warnings.extend(_report_section_findings(content, relative))
        if require_graph:
            warnings.extend(_report_graph_findings(content, relative))
    return warnings


# Elements with no closing tag, so the balance check below does not wait for one. HTML's rules are
# larger than this — `<p>` may be closed implicitly too — but a report is authored, not scraped, and
# an unclosed `<p>` in an authored document is a mistake worth naming rather than a shape to tolerate.
_VOID_ELEMENTS = frozenset(
    ("area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr")
)

_HTML_ELEMENT = re.compile(r"<(/?)([A-Za-z][A-Za-z0-9-]*)\b[^>]*?(/?)>", re.DOTALL)
_HTML_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
_STYLE_BLOCK = re.compile(r"<style\b[^>]*>(.*?)</style\s*>", re.DOTALL | re.IGNORECASE)
_EXTERNAL_SCRIPT = re.compile(r"<script\b[^>]*\bsrc\s*=\s*(\"[^\"]*\"|'[^']*')", re.IGNORECASE)
_STYLESHEET_LINK = re.compile(r"<link\b[^>]*>", re.IGNORECASE)
_HREF = re.compile(r"\bhref\s*=\s*(\"([^\"]*)\"|'([^']*)')", re.IGNORECASE)
_CSS_IMPORT = re.compile(r"@import\b", re.IGNORECASE)
_SVG_OPEN = re.compile(r"<svg\b[^>]*>", re.IGNORECASE)
_ATTRIBUTE = re.compile(r"\b([A-Za-z-]+)\s*=\s*(\"([^\"]*)\"|'([^']*)')")
_FIGURE_BLOCK = re.compile(r"<figure\b[^>]*>(.*?)</figure\s*>", re.DOTALL | re.IGNORECASE)
_FIGCAPTION_BLOCK = re.compile(r"<figcaption\b[^>]*>(.*?)</figcaption\s*>", re.DOTALL | re.IGNORECASE)
_CSS_DECLARATION = re.compile(r"([-A-Za-z]+)\s*:\s*([^;{}]+)")

# The one network dependency the reference report allows, and the only one this check allows: a web
# font stylesheet. Everything else must be inline, because a report is read after the work is
# finished and a dead CDN link is a report that renders wrong for reasons nobody will diagnose.
ALLOWED_STYLESHEET_HOSTS = ("https://fonts.googleapis.com/",)

# Colour literals outside a token definition. Deliberately a lint and not a CSS parser: it catches
# the shapes an author actually writes, and a value it cannot classify is left alone rather than
# guessed at. The named set is the common ones, not all 148 — a report using `lightgoldenrodyellow`
# is not the failure this guards against.
_COLOUR_LITERAL = re.compile(
    r"(#[0-9A-Fa-f]{3,8}\b|\b(?:rgba?|hsla?|color-mix|lab|lch|oklab|oklch)\s*\(|"
    r"\b(?:white|black|red|blue|green|gray|grey|orange|yellow|purple|pink|brown|cyan|magenta|"
    r"silver|gold|navy|teal|olive|maroon|lime|aqua|fuchsia|beige|ivory|coral|salmon|khaki|indigo|"
    r"violet|crimson|turquoise|tan|plum|orchid|tomato|wheat)\b)"
)

# Properties whose values carry colour. Checking these rather than every declaration keeps the lint
# off `font-family: Georgia` and `grid-template-areas`, where a colour word is not a colour.
_COLOUR_PROPERTIES = (
    "color",
    "background",
    "border",
    "outline",
    "fill",
    "stroke",
    "box-shadow",
    "text-shadow",
    "text-decoration",
    "caret-color",
    "accent-color",
    "column-rule",
    "stop-color",
    "flood-color",
    "lighting-color",
)

# The three blocks a theme-aware report needs, each with the selector that makes it work. A palette
# defined only inside a media query borrows the host's theme in every other state, and one that
# omits the `[data-theme]` blocks ignores an explicit choice the reader has made.
REPORT_THEME_BLOCKS: "tuple[tuple[str, str], ...]" = (
    ("the light palette on bare ':root'", r":root\s*(?:,[^{]*)?\{"),
    (
        "a 'prefers-color-scheme: dark' block guarded as ':root:not([data-theme=\"light\"])'",
        r"prefers-color-scheme\s*:\s*dark",
    ),
    ("an explicit ':root[data-theme=\"dark\"]' block", r":root\[data-theme\s*=\s*[\"']?dark[\"']?\]"),
)


def _attributes(tag: str) -> "dict[str, str]":
    """The attributes of one start tag, lowercased by name, unquoted by value."""
    found = {}
    for match in _ATTRIBUTE.finditer(tag):
        found[match.group(1).lower()] = match.group(3) if match.group(3) is not None else match.group(4) or ""
    return found


def _tag_balance_errors(html: str, label: str) -> "list[str]":
    """Name the first unbalanced tag, if any. One finding, because the rest cascade from it."""
    stripped = _HTML_COMMENT.sub(" ", html)
    stack: "list[str]" = []
    for match in _HTML_ELEMENT.finditer(stripped):
        closing, name, self_closing = match.group(1), match.group(2).lower(), match.group(3)
        if name in _VOID_ELEMENTS or self_closing:
            continue
        if not closing:
            stack.append(name)
            continue
        if not stack:
            return [f"{label}: </{name}> closes a tag that was never opened"]
        if stack[-1] != name:
            return [f"{label}: </{name}> closes while <{stack[-1]}> is still open"]
        stack.pop()
    if stack:
        return [f"{label}: <{stack[-1]}> is never closed"]
    return []


def _external_resource_errors(html: str, label: str) -> "list[str]":
    """Name every external script and every stylesheet that is not the allowed font link."""
    errors = []
    for match in _EXTERNAL_SCRIPT.finditer(html):
        errors.append(f"{label}: loads an external script ({match.group(1).strip(chr(34) + chr(39))})")
    for match in _STYLESHEET_LINK.finditer(html):
        attributes = _attributes(match.group(0))
        if "stylesheet" not in attributes.get("rel", "").lower():
            continue
        href = attributes.get("href", "")
        if not href.startswith(ALLOWED_STYLESHEET_HOSTS):
            allowed = ", ".join(ALLOWED_STYLESHEET_HOSTS)
            errors.append(f"{label}: loads an external stylesheet ({href or 'no href'}); only {allowed} is allowed")
    for style in _STYLE_BLOCK.findall(html):
        if _CSS_IMPORT.search(style):
            errors.append(f"{label}: an inline stylesheet uses @import, which fetches at render time")
            break
    return errors


def _colour_token_errors(html: str, label: str) -> "list[str]":
    """Name colour literals used outside a custom-property definition.

    The palette lives in tokens so the three theme blocks can redefine it; a literal anywhere else is
    a colour that cannot follow the theme. Definitions of `--*` are where literals belong, so they
    are skipped, and only properties that actually carry colour are examined.
    """
    errors = []
    for style in _STYLE_BLOCK.findall(html):
        for match in _CSS_DECLARATION.finditer(_HTML_COMMENT.sub(" ", style)):
            prop, value = match.group(1).lower(), match.group(2).strip()
            if prop.startswith("--") or not prop.endswith(_COLOUR_PROPERTIES):
                continue
            literal = _COLOUR_LITERAL.search(value)
            if literal:
                errors.append(f"{label}: '{prop}: {value}' uses the colour literal '{literal.group(0)}'; use var(--…)")
    return errors


def _theme_block_errors(html: str, label: str) -> "list[str]":
    """Name each of the three theme blocks the document does not define."""
    styles = "\n".join(_STYLE_BLOCK.findall(html))
    return [
        f"{label}: no {description}"
        for description, recogniser in REPORT_THEME_BLOCKS
        if not re.search(recogniser, styles, re.IGNORECASE)
    ]


def _chart_errors(html: str, label: str) -> "list[str]":
    """Name every chart that cannot be read without seeing it, or read without its interpretation.

    A chart carries the same finding twice — once as geometry and once as text — so a reader using a
    screen reader, a terminal, or a printout is not reading a hole. `role` and `aria-label` carry the
    first; the `<figcaption>` carries the second, which is why a bare `<svg>` outside a `<figure>` is
    a finding even when its labels are perfect.
    """
    errors = []
    for index, match in enumerate(_SVG_OPEN.finditer(html), start=1):
        attributes = _attributes(match.group(0))
        if attributes.get("role", "").strip() != "img":
            errors.append(f'{label}: <svg> #{index} has no role="img"')
        if not attributes.get("aria-label", "").strip():
            errors.append(f"{label}: <svg> #{index} has no non-empty aria-label")
    figures = _FIGURE_BLOCK.findall(html)
    charted = sum(1 for figure in figures if _SVG_OPEN.search(figure))
    total = len(_SVG_OPEN.findall(html))
    if total > charted:
        errors.append(f"{label}: {total - charted} <svg> of {total} is outside a <figure>, so it can carry no caption")
    for index, figure in enumerate(figures, start=1):
        if not _SVG_OPEN.search(figure):
            continue
        # The caption's *text* has to be non-empty, not just its element. Matching for any
        # non-whitespace after the start tag would accept `<figcaption> </figcaption>`, because the
        # `<` of the closing tag is itself non-whitespace — which is how a blank caption first got
        # past this check.
        captions = [_HTML_TAG.sub("", body).strip() for body in _FIGCAPTION_BLOCK.findall(figure)]
        if not any(captions):
            errors.append(f"{label}: <figure> #{index} holds a chart with no non-empty <figcaption>")
    return errors


def report_findings(project_dir: Path, report_format: str = "both", *, require_graph: bool = True) -> ValidationReport:
    """Check the requested report format(s) mechanically, as errors rather than warnings.

    This is what `--report` runs, and it is deliberately harsher than the close-time warning: the
    warning checks only existing reports, while this also requires the requested files. The step runs
    through `record-evidence` so its exit code becomes a record instead of a claim. What it can
    check is structure — sections, tags, tokens, themes, labels, captions. What it cannot check is
    whether the report is true, or whether a chart's bars are the length its numbers imply; the
    first is the reader's job and the second is arithmetic the author verifies against the `viewBox`.
    """
    report = ValidationReport()
    if report_format not in {"markdown", "html", "both"}:
        report.errors.append(f"unknown report format: {report_format}")
        return report
    markdown_path, html_path = _report_paths(project_dir)
    for format_name, path, label in (
        ("markdown", markdown_path, REPORT_MARKDOWN_FILENAME),
        ("html", html_path, REPORT_HTML_FILENAME),
    ):
        if report_format not in {format_name, "both"}:
            continue
        relative = f"{REPORT_DIRECTORY}/{label}"
        if not path.is_file():
            report.errors.append(f"no report at {relative}")
            continue
        try:
            content = read_text(path)
        except WorkspaceError as error:
            report.errors.append(f"{relative} is unreadable: {error}")
            continue
        if path is html_path:
            headings = _html_headings_as_markdown(content)
            report.errors.extend(_report_section_findings(headings, relative))
            if require_graph:
                report.errors.extend(_report_graph_findings(headings, relative))
            report.errors.extend(_tag_balance_errors(content, relative))
            report.errors.extend(_external_resource_errors(content, relative))
            report.errors.extend(_colour_token_errors(content, relative))
            report.errors.extend(_theme_block_errors(content, relative))
            report.errors.extend(_chart_errors(content, relative))
        else:
            report.errors.extend(_report_section_findings(content, relative))
            if require_graph:
                report.errors.extend(_report_graph_findings(content, relative))
    return report


def _level_three_sections(markdown: str) -> "list[tuple[str, str]]":
    """Every `###`-or-deeper heading in document order, paired with the body that follows it.

    Deeper levels count because a spec that nests its sections under an extra heading is still
    covering them, and that shape is already in use.
    """
    headings = list(re.finditer(r"^#{3,}\s+(.+?)\s*$", markdown, re.MULTILINE))
    sections = []
    for index, heading in enumerate(headings):
        end = headings[index + 1].start() if index + 1 < len(headings) else len(markdown)
        sections.append((heading.group(1).strip(), markdown[heading.end() : end].strip()))
    return sections


def spec_section_warnings(spec_markdown: str) -> "list[str]":
    """Name each canonical specification section the spec does not cover, or leaves unwritten.

    Warnings only. The skill states what `## Current specification` must contain and nothing
    checked, so a project could leave `ALIGNING` with no recorded constraints or authorization
    states at all. Wording is not the subject here — a missing section is.

    An empty section body warns too, on the same mechanism as `briefing.md`: a heading with nothing
    under it satisfied the original check while saying exactly as little as a missing one, and the
    skill's instruction to write down that a branch is ungrilled rather than delete its heading made
    that the likely shape of the failure rather than an unlikely one.
    """
    specification = _section_content(spec_markdown, "Current specification")
    if specification is None:
        return ["spec.md has no '## Current specification' section"]
    sections = _level_three_sections(specification)
    if not sections:
        return ["spec.md '## Current specification' has no '###' sections to check"]
    warnings = []
    for canonical, recogniser in SPEC_CANONICAL_SECTIONS:
        matched = [body for heading, body in sections if re.search(recogniser, heading, re.IGNORECASE)]
        if not matched:
            warnings.append(f"spec.md '## Current specification' appears to have no '### {canonical}' section")
        elif all(_is_unwritten(body) for body in matched):
            warnings.append(f"spec.md section '### {canonical}' is still unwritten")
    return warnings


def _section_content(markdown: str, heading: str) -> str | None:
    pattern = re.compile(rf"^##\s+{re.escape(heading)}\s*$", re.MULTILINE | re.IGNORECASE)
    match = pattern.search(markdown)
    if not match:
        return None
    remainder = markdown[match.end() :]
    next_heading = re.search(r"^##\s+", remainder, re.MULTILINE)
    return remainder[: next_heading.start() if next_heading else None].strip()


def _validate_worktree_closure(value: object, label: str, status: object, report: ValidationReport) -> None:
    if status == "active":
        if value is not None:
            report.errors.append(f"{label}: closure must be null while the worktree is active")
        return
    if not isinstance(value, dict):
        report.errors.append(f"{label}: closure must be an object once the worktree is kept or removed")
        return
    _missing_fields(value, WORKTREE_CLOSURE_FIELDS, f"{label}.closure", report)
    _unexpected_fields(value, WORKTREE_CLOSURE_FIELDS, f"{label}.closure", report)
    decision = value.get("decision")
    if not _enum_string(decision, set(WORKTREE_DECISIONS)):
        report.errors.append(f"{label}.closure: decision must be one of {', '.join(sorted(WORKTREE_DECISIONS))}")
    elif WORKTREE_DECISIONS[decision] != status:
        report.errors.append(f"{label}.closure: decision {decision!r} does not match status {status!r}")
    dirty = value.get("dirty")
    if not isinstance(dirty, list) or not all(isinstance(item, str) for item in dirty):
        report.errors.append(f"{label}.closure: dirty must be a list of status lines")
    elif decision == "keep" and dirty:
        report.errors.append(f"{label}.closure: a keep decision requires an empty dirty snapshot; use accept_dirty")
    if not _is_timestamp(value.get("observed_at")):
        report.errors.append(f"{label}.closure: observed_at must be timezone-aware ISO-8601")
    for field_name in ("source", "response"):
        if not _non_empty_string(value.get(field_name)):
            report.errors.append(f"{label}.closure: {field_name} must be a non-empty string")


def _validate_worktrees(
    value: object, working_directory: Path, report: ValidationReport, *, check_files: bool
) -> None:
    """Validate recorded worktrees: one per repository path, consistent with the target root.

    The record is what lets closure prove that repository work was committed and what lets a
    successor session find the tree the outputs live in. A `target` entry must therefore agree with
    `working_directory`: the worktree path while it stands, the main repository once it is removed.
    A missing directory is a warning, not an error, because a worktree deleted by hand must remain
    recordable as removed rather than making the project unloadable.
    """
    if not isinstance(value, list):
        report.errors.append("project: worktrees must be a list")
        return
    seen_paths: set[str] = set()
    seen_names: dict[str, str] = {}
    target_entries: list[tuple[str, object, str, str]] = []
    for index, entry in enumerate(value, start=1):
        label = f"worktree #{index}"
        if not isinstance(entry, dict):
            report.errors.append(f"{label}: must be an object")
            continue
        target = _validate_worktree_entry(entry, label, seen_paths, seen_names, report, check_files=check_files)
        if target is not None:
            target_entries.append(target)
    _check_target_entries(target_entries, working_directory, report)


def _validate_worktree_entry(
    entry: dict[str, Any],
    label: str,
    seen_paths: set[str],
    seen_names: dict[str, str],
    report: ValidationReport,
    *,
    check_files: bool,
) -> "tuple[str, object, str, str] | None":
    """Validate one worktree record; a `target` record that is well enough formed is returned for the root check."""
    _missing_fields(entry, WORKTREE_FIELDS, label, report)
    _unexpected_fields(entry, WORKTREE_FIELDS | WORKTREE_OPTIONAL_FIELDS, label, report)
    from workspace_delivery import delivery_errors

    report.errors.extend(delivery_errors(entry, label))
    kind, role, status = entry.get("kind"), entry.get("role"), entry.get("status")
    for name, value, allowed in (
        ("kind", kind, WORKTREE_KINDS),
        ("role", role, WORKTREE_ROLES),
        ("status", status, WORKTREE_STATUSES),
    ):
        if not _enum_string(value, allowed):
            report.errors.append(f"{label}: {name} must be one of {', '.join(sorted(allowed))}")
    path_value = _worktree_path(entry, label, seen_paths, report)
    _worktree_name(entry, label, seen_names, report)
    target = None
    if kind == "none":
        _validate_non_repository_worktree(entry, label, status, report)
    elif _enum_string(kind, WORKTREE_KINDS):
        target = _validate_repository_worktree(entry, label, role, status, path_value, report, check_files=check_files)
    if not _is_timestamp(entry.get("recorded_at")):
        report.errors.append(f"{label}: recorded_at must be timezone-aware ISO-8601")
    _validate_worktree_confirmation(entry.get("confirmation"), label, report)
    return target


def _worktree_path(entry: dict[str, Any], label: str, seen_paths: set[str], report: ValidationReport) -> "str | None":
    path_value = entry.get("path")
    if not _non_empty_string(path_value) or not Path(path_value).is_absolute():
        report.errors.append(f"{label}: path must be an absolute path")
        return None
    if path_value in seen_paths:
        report.errors.append(f"{label}: duplicate worktree path {path_value}")
    else:
        seen_paths.add(path_value)
    return str(path_value)


def _worktree_name(entry: dict[str, Any], label: str, seen_names: dict[str, str], report: ValidationReport) -> None:
    """A recorded name is a reference root, so it is a role, a shape, a reserved word and a uniqueness check."""
    name = entry.get("name")
    if name is None:
        return
    # A name is how a task declares work in a repository the project does not target. On the target entry
    # it would turn the delivery target into a non-`target` root, and a write declared under it would owe
    # no merge request; the built-in `target` word already names that repository.
    if entry.get("role") == "target":
        report.errors.append(f"{label}: name must be null when role is target")
        return
    # The reserved words are refused before the shape, because `workspace_root` carries an underscore and
    # the caller's answer to it is the vocabulary, not the pattern.
    if isinstance(name, str) and name in REFERENCE_ROOTS:
        report.errors.append(f"{label}: name must not be a reference root: {', '.join(sorted(REFERENCE_ROOTS))}")
        return
    if not _non_empty_string(name) or not WORKTREE_NAME_PATTERN.fullmatch(name):
        report.errors.append(f"{label}: name must be lowercase letters, digits and hyphens, at most 64 characters")
        return
    if name in seen_names:
        report.errors.append(f"{label}: duplicate worktree name {name}; {seen_names[name]} already holds it")
        return
    seen_names[name] = label


def _validate_non_repository_worktree(
    entry: dict[str, Any], label: str, status: object, report: ValidationReport
) -> None:
    for field_name in ("repository", "branch", "base_commit", "name"):
        if entry.get(field_name) is not None:
            report.errors.append(f"{label}: {field_name} must be null when kind is none")
    if status != "active" or entry.get("closure") is not None:
        report.errors.append(f"{label}: a non-repository record stays active with no closure")


def _validate_repository_worktree(
    entry: dict[str, Any],
    label: str,
    role: object,
    status: object,
    path_value: "str | None",
    report: ValidationReport,
    *,
    check_files: bool,
) -> "tuple[str, object, str, str] | None":
    repository = entry.get("repository")
    if not _non_empty_string(repository) or not Path(repository).is_absolute():
        report.errors.append(f"{label}: repository must be an absolute path")
    for field_name in ("branch", "base_commit"):
        if not _non_empty_string(entry.get(field_name)):
            report.errors.append(f"{label}: {field_name} must be a non-empty string")
    _validate_worktree_closure(entry.get("closure"), label, status, report)
    target = None
    if role == "target" and path_value is not None and _non_empty_string(repository):
        target = (label, status, path_value, repository)
    if check_files and status != "removed" and path_value is not None and not Path(path_value).is_dir():
        report.warnings.append(f"{label}: recorded worktree is missing on disk: {path_value}")
    return target


def _validate_worktree_confirmation(confirmation: object, label: str, report: ValidationReport) -> None:
    if not isinstance(confirmation, dict):
        report.errors.append(f"{label}: confirmation must be an object with source and response")
        return
    _missing_fields(confirmation, NESTED_INPUTS["confirmation"][1], f"{label}.confirmation", report)
    _unexpected_fields(confirmation, NESTED_INPUTS["confirmation"][0], f"{label}.confirmation", report)
    for field_name in ("source", "response"):
        if not _non_empty_string(confirmation.get(field_name)):
            report.errors.append(f"{label}.confirmation: {field_name} must be a non-empty string")


def _check_target_entries(
    target_entries: list[tuple[str, object, str, str]], working_directory: Path, report: ValidationReport
) -> None:
    """Only the latest target constrains the target root; an earlier one is history once it is removed.

    That is what lets a reopened project record a new worktree: the first maintenance reopen after a worktree was
    removed otherwise had no legal way to record the next one.
    """
    if not target_entries:
        return
    *earlier, (label, status, path_value, repository) = target_entries
    for earlier_label, earlier_status, _, _ in earlier:
        if earlier_status != "removed":
            report.errors.append(
                f"project: at most one worktree may have role target; {earlier_label} must be removed "
                "before another target is recorded"
            )
    expected = repository if status == "removed" else path_value
    if not Path(working_directory).is_relative_to(expected):
        report.errors.append(
            f"{label}: target worktree {status} requires working_directory {expected}, found {working_directory}"
        )


def _add_worktree_closure_findings(state: dict[str, Any], report: ValidationReport) -> None:
    """Add what stops a project closing: every repository worktree needs the user's decision.

    One rule for every way of closing. `workflow finalize` refused an active recorded worktree while
    `close` and an `update` to DONE committed it and reported valid, so the same project was open or
    closed depending on the command. Validation owns the rule now, which also makes `--close` and
    `workflow readiness` report exactly what a commit would refuse. Called only for well-formed
    worktree records: the findings read their fields without guards.
    """
    from workspace_context import worktree_closure_findings

    errors, warnings = worktree_closure_findings(state)
    report.errors.extend(errors)
    report.warnings.extend(warnings)


def validate_v3_state(
    state: dict[str, Any],
    project_dir: Path,
    *,
    close: bool = False,
    check_files: bool = True,
    already_done: set[str] | None = None,
    worktree_closure: bool = True,
) -> ValidationReport:
    """Validate a v3 candidate. `already_done` names tasks that were DONE before this candidate.

    A missing required output means two different things depending on when the task finished. For a
    task going DONE now it means the work is not done, and that must fail. For a task that finished
    long ago it usually means the deliverable was renamed — and failing there makes the project
    permanently uncommittable, including the dated correction that would explain the rename. So
    callers holding the previous state pass it; callers without one (the standalone validator, the
    migration preview) pass nothing and every DONE task is held to the stricter rule, which keeps
    their reports unchanged.
    """
    report = ValidationReport()
    _missing_fields(state, PROJECT_FIELDS - OPTIONAL_PROJECT_FIELDS, "project", report)
    _unexpected_fields(state, PROJECT_FIELDS, "project", report)

    if state.get("schema_version") != 3:
        report.errors.append("schema_version must be 3")
    for field_name in ("project", "working_directory"):
        if not _non_empty_string(state.get(field_name)):
            report.errors.append(f"project: {field_name} must be a non-empty string")
    title_problem = validate_title(state.get("title"))
    if title_problem:
        report.errors.append(f"project: {title_problem}")
    if _non_empty_string(state.get("project")) and state.get("project") != project_dir.name:
        report.errors.append("project field must match the project directory name")
    if not is_canonical_project_id(project_dir.name):
        report.warnings.append(
            f"project directory name is not a canonical YYYY-MM-DD-NNN identifier: {project_dir.name}"
        )
    if "predecessor" in state and not _non_empty_string(state.get("predecessor")):
        report.errors.append("project: predecessor must be a non-empty project ID when present")
    for field_name in ("created", "updated"):
        if not _is_timestamp(state.get(field_name)):
            report.errors.append(f"project: {field_name} must be timezone-aware ISO-8601")
    if (
        not isinstance(state.get("revision"), int)
        or isinstance(state.get("revision"), bool)
        or state.get("revision", -1) < 0
    ):
        report.errors.append("project: revision must be a non-negative integer")

    status = state.get("status")
    if not _enum_string(status, PROJECT_STATUSES):
        report.errors.append(f"project: invalid status {status!r}; allowed: {', '.join(sorted(PROJECT_STATUSES))}")

    working_directory_value = state.get("working_directory")
    working_directory = Path(working_directory_value) if _non_empty_string(working_directory_value) else project_dir
    if not working_directory.is_absolute():
        report.errors.append("project: working_directory must be absolute")
    elif check_files and not working_directory.is_dir():
        _missing_working_directory(state, working_directory, report)
    elif check_files:
        report.warnings.extend(self_location_warnings(working_directory))
    worktrees_valid = False
    if "worktrees" in state:
        errors_before = len(report.errors)
        _validate_worktrees(state["worktrees"], working_directory, report, check_files=check_files)
        worktrees_valid = len(report.errors) == errors_before
    named_roots = recorded_root_paths(state)

    current_tasks = state.get("current_tasks")
    if not isinstance(current_tasks, list) or not all(_non_empty_string(item) for item in current_tasks):
        report.errors.append("project: current_tasks must be a list of non-empty task IDs")
        current_tasks = []
    elif len(set(current_tasks)) != len(current_tasks):
        report.errors.append("project: current_tasks contains duplicates")

    review = state.get("review")
    if not isinstance(review, dict):
        report.errors.append("project: review must be an object")
        review = {}
    review_fields = {"cycle", "required", "status", "evidence"}
    _missing_fields(review, review_fields, "review", report)
    _unexpected_fields(review, review_fields, "review", report)
    review_cycle = review.get("cycle")
    if not isinstance(review_cycle, int) or isinstance(review_cycle, bool) or review_cycle < 0:
        report.errors.append("review: cycle must be a non-negative integer")
        review_cycle = 0
    review_required = review.get("required")
    if not isinstance(review_required, bool):
        report.errors.append("review: required must be a boolean")
    review_status = review.get("status")
    if not _enum_string(review_status, REVIEW_STATUSES):
        report.errors.append(f"review: invalid status {review_status!r}; allowed: {', '.join(sorted(REVIEW_STATUSES))}")
    if review_required is True and review_status == "not_required":
        report.errors.append("review: required review cannot use status 'not_required'")
    review_evidence = review.get("evidence")
    if not isinstance(review_evidence, list):
        report.errors.append("review: evidence must be a list")
        review_evidence = []
    for index, item in enumerate(review_evidence, start=1):
        _validate_evidence_reference(
            item,
            f"review evidence #{index}",
            project_dir,
            working_directory,
            require_exists=check_files,
            report=report,
            named_roots=named_roots,
        )
    if _enum_string(review_status, {"accepted", "recorded"}) and (review_cycle < 1 or not review_evidence):
        report.errors.append(f"review: status {review_status!r} requires a cycle and evidence")
    if close and review_required is True and review_status != "accepted":
        report.errors.append("project cannot close before the required review is accepted")
    if close and review_status == "pending":
        report.errors.append("project cannot close with a pending review")

    tasks = state.get("tasks")
    if not isinstance(tasks, list):
        report.errors.append("project: tasks must be a list")
        tasks = []
    if close and not tasks:
        report.errors.append("project cannot close without at least one task")

    tasks_by_id: dict[str, dict[str, Any]] = {}
    for index, task in enumerate(tasks, start=1):
        label = f"task #{index}"
        if not isinstance(task, dict):
            report.errors.append(f"{label}: task must be an object")
            continue
        _missing_fields(task, TASK_FIELDS, label, report)
        _unexpected_fields(task, TASK_FIELDS, label, report)
        task_id = task.get("id")
        if not _non_empty_string(task_id):
            report.errors.append(f"{label}: id must be a non-empty string")
            continue
        if task_id in tasks_by_id:
            report.errors.append(f"duplicate task ID: {task_id}")
            continue
        tasks_by_id[task_id] = task

    _check_dependencies(tasks_by_id, report)

    for task_id, task in tasks_by_id.items():
        label = f"task {task_id}"
        task_status = task.get("status")
        if not _enum_string(task_status, TASK_STATUSES):
            report.errors.append(
                f"{label}: invalid task status {task_status!r}; allowed: {', '.join(sorted(TASK_STATUSES))}"
            )
            task_status = None
        for field_name in ("name", "success_criteria", "verification"):
            if not _non_empty_string(task.get(field_name)):
                report.errors.append(f"{label}: {field_name} must be a non-empty string")

        outputs = task.get("outputs")
        if not isinstance(outputs, list):
            report.errors.append(f"{label}: outputs must be a list")
            outputs = []
        for index, output in enumerate(outputs, start=1):
            _validate_output_reference(
                output,
                f"{label} output #{index}",
                project_dir,
                working_directory,
                require_exists=check_files and task_status == "DONE",
                report=report,
                named_roots=named_roots,
                missing_is_error=already_done is None or task_id not in already_done,
            )

        evidence = task.get("evidence")
        if not isinstance(evidence, list):
            report.errors.append(f"{label}: evidence must be a list")
            evidence = []
        for index, item in enumerate(evidence, start=1):
            _validate_evidence_reference(
                item,
                f"{label} evidence #{index}",
                project_dir,
                working_directory,
                require_exists=check_files and task_status == "DONE",
                report=report,
                named_roots=named_roots,
                missing_is_error=already_done is None or task_id not in already_done,
            )
        if task_status == "DONE" and not evidence:
            report.errors.append(f"{label}: DONE task requires evidence")

        effect_kind = _validate_effect(task.get("effect"), label, report)
        _validate_authorization(task.get("authorization"), label, effect_kind, task_status, report)

        receipts = task.get("receipts")
        if not isinstance(receipts, list):
            report.errors.append(f"{label}: receipts must be a list")
            receipts = []
        for index, receipt in enumerate(receipts, start=1):
            _validate_receipt(receipt, f"{label} receipt #{index}", report)
        if task_status == "DONE":
            for finding in receipt_findings({"effect": {"kind": effect_kind}, "receipts": receipts}):
                report.errors.append(f"{label}: {finding}")

        skip_reason = task.get("skip_reason")
        block_reason = task.get("block_reason")
        if task_status == "SKIPPED" and not _non_empty_string(skip_reason):
            report.errors.append(f"{label}: SKIPPED task requires skip_reason")
        elif task_status != "SKIPPED" and skip_reason is not None:
            report.errors.append(f"{label}: skip_reason must be null unless task is SKIPPED")
        if task_status == "BLOCKED" and not _non_empty_string(block_reason):
            report.errors.append(f"{label}: BLOCKED task requires block_reason")
        elif task_status != "BLOCKED" and block_reason is not None:
            report.errors.append(f"{label}: block_reason must be null unless task is BLOCKED")

    running_ids = sorted(task_id for task_id, task in tasks_by_id.items() if task.get("status") == "RUNNING")
    recorded_running = sorted(current_tasks) if all(isinstance(item, str) for item in current_tasks) else []
    if running_ids != recorded_running:
        report.errors.append(f"current_tasks {recorded_running!r} does not match RUNNING tasks {running_ids!r}")
    unknown_current = sorted(set(recorded_running) - set(tasks_by_id))
    if unknown_current:
        report.errors.append(f"current_tasks references unknown tasks: {', '.join(unknown_current)}")

    cancellation_reason = state.get("cancellation_reason")
    if status == "CANCELLED":
        if not _non_empty_string(cancellation_reason):
            report.errors.append("CANCELLED project requires cancellation_reason")
        if running_ids:
            report.errors.append("CANCELLED project cannot have RUNNING tasks")
    elif cancellation_reason is not None:
        report.errors.append("cancellation_reason must be null unless project is CANCELLED")
    if _enum_string(status, {"ALIGNING", "PLANNING", "REVIEW", "BLOCKED", "DONE"}) and running_ids:
        report.errors.append(f"{status} project cannot have RUNNING tasks")
    if status == "BLOCKED" and not any(task.get("status") == "BLOCKED" for task in tasks_by_id.values()):
        report.errors.append("BLOCKED project must contain at least one BLOCKED task")

    # A specification is meant to be complete before the project leaves ALIGNING, where it is still
    # the skeleton `init` wrote, so the section check starts once it has left. The briefing is
    # written in the same phase and is checked on the same trigger, but only ever as warnings, and
    # only when the file exists: every project created before the briefing step lacks one, and a
    # closed project must stay valid and stay reopenable.
    if check_files and status != "ALIGNING":
        spec_path = project_dir / "spec.md"
        if spec_path.exists():
            report.warnings.extend(spec_section_warnings(read_text(spec_path)))
        briefing_path = project_dir / "briefing.md"
        if briefing_path.exists():
            report.warnings.extend(briefing_section_warnings(read_text(briefing_path)))
        report.warnings.extend(planning_warnings(project_dir, status, state))
        report.warnings.extend(design_document_warnings(project_dir, status, state))
        report.warnings.extend(verification_order_warnings(state.get("tasks")))

    # A Goldfish round is open or stale, or a gate event was passed by an older launcher: said in every status,
    # because a spec round is open while the project is still ALIGNING.
    if check_files:
        report.warnings.extend(_goldfish_warnings(project_dir, state))

    # The closing report is checked at close and for a project already past it, and at no other
    # point. `CANCELLED` counts: the step runs on that path too, reporting what was abandoned and
    # why. Unlike the section check above this cannot key off "has left ALIGNING", because a report
    # cannot exist before the work it reports on.
    if check_files and (close or _enum_string(status, {"DONE", "CANCELLED"})):
        report.warnings.extend(report_warnings(project_dir, require_graph=False))

    if close or status == "DONE":
        if close and check_files and worktree_closure and worktrees_valid:
            _add_worktree_closure_findings(state, report)
        incomplete = sorted(
            task_id
            for task_id, task in tasks_by_id.items()
            if not _enum_string(task.get("status"), TERMINAL_TASK_STATUSES)
        )
        if incomplete:
            report.errors.append(f"project cannot close with non-terminal tasks: {', '.join(incomplete)}")
        if check_files:
            spec = _read_nonempty(project_dir / "spec.md", "spec.md", report)
            for section in ("Current specification", "Decision history"):
                content = _section_content(spec, section)
                if content is None:
                    report.errors.append(f"spec.md is missing '## {section}'")
                elif not content:
                    report.errors.append(f"spec.md section '## {section}' must not be empty")
            _read_nonempty(project_dir / "evidence.md", "evidence.md", report)
            _add_retro_section_findings(state, _read_nonempty(project_dir / "reflection.md", "reflection.md", report), report)
            for cycle in range(1, review_cycle + 1):
                _read_nonempty(
                    project_dir / "reviews" / f"review_{cycle:02d}.md", f"reviews/review_{cycle:02d}.md", report
                )

    return report


EXECUTION_FIELDS = {"protocol_version", "coordinator_run", "ownership_generation", "attempts"}


def _validate_delivery_policy(state: dict[str, Any], report: ValidationReport) -> None:
    """`policy_version` and `delivery_target`: form, the policy they need, and a target once aligned."""
    policy, valid = _policy_value(state)
    if not valid:
        report.errors.append(
            f"project: policy_version must be one of {', '.join(str(v) for v in POLICY_VERSIONS)} (an integer), "
            f"found {state['policy_version']!r}"
        )
    if "delivery_target" in state:
        target = state["delivery_target"]
        if not isinstance(target, str) or target not in DELIVERY_TARGETS:
            report.errors.append(
                f"project: delivery_target must be one of {', '.join(DELIVERY_TARGETS)}, found {target!r}"
            )
        if valid and not has_target_rules(policy):
            report.errors.append(
                f"project: delivery_target needs policy_version 2 or later, but the project is at policy {policy}"
            )
    _validate_settings(state, policy if valid else None, report)
    _validate_automated_decisions(state, report)
    # BLOCKED may follow ALIGNING, so it is let through here: leaving it for PLANNING or beyond is refused.
    unaligned = ("ALIGNING", "BLOCKED", "CANCELLED")
    if valid and has_target_rules(policy) and "delivery_target" not in state and state.get("status") not in unaligned:
        report.errors.append(
            f"project: a policy-{policy} project past ALIGNING needs a delivery_target "
            f"({', '.join(DELIVERY_TARGETS)}); record it with 'workflow retarget'"
        )


def _validate_settings(state: dict[str, Any], policy: "int | None", report: ValidationReport) -> None:
    """`review_risk`, `review_fallback` and `options`: policy 3 or later, closed values."""
    for name in SETTINGS_FIELDS:
        if name in state and policy is not None and not has_review_rules(policy):
            report.errors.append(f"project: {name} needs policy_version 3 or later, but the project is at policy {policy}")
    if "review_risk" in state:
        report.errors.extend(f"project: {text}" for text in risk_errors(state["review_risk"]))
    if "review_fallback" in state:
        report.errors.extend(f"project: {text}" for text in fallback_errors(state["review_fallback"]))
    if "options" in state:
        report.errors.extend(f"project: {text}" for text in options_errors(state["options"], state))
    if automated_enabled(state) and not coordinator_enabled(state):
        report.errors.append(f"project: {AUTOMATED_NEEDS_COORDINATOR}")
    _validate_mode_fields(state, report)


def _validate_mode_fields(state: dict[str, Any], report: ValidationReport) -> None:
    """Policy 7 or later: `opt_in` and `dangerous_actions` need it, with their shapes; lightweight needs
    coordinator and an opt-in. Malformed values are findings, never exceptions."""
    from workspace_optin import dangerous_errors, opt_in_errors

    policy, valid = _policy_value(state)
    for name in LIGHTWEIGHT_PROJECT_FIELDS:
        if name in state and not (valid and policy >= 7):
            report.errors.append(f"project: {name} needs policy_version 7 or later")
    if "opt_in" in state:
        report.errors.extend(f"project: {text}" for text in opt_in_errors(state["opt_in"], state))
    if "dangerous_actions" in state:
        report.errors.extend(f"project: {text}" for text in dangerous_errors(state["dangerous_actions"], state))
    if project_mode(state) == "lightweight":
        report.errors.extend(f"project: {text}" for text in lightweight_errors(state))


def lightweight_errors(state: dict[str, Any]) -> "list[str]":
    """What a lightweight project lacks: `coordinator` on and an opt-in record."""
    errors = []
    if not coordinator_enabled(state):
        errors.append("options.mode lightweight needs options.coordinator; turn coordinator on, or turn lightweight off")
    if "opt_in" not in state:
        errors.append(
            "options.mode lightweight needs an opt_in record; turn it on with 'workflow settings' and opt_in_text, "
            "the prompt that opted in"
        )
    return errors


def _text_within(value: object, limit: int) -> bool:
    return isinstance(value, str) and len(value) <= limit


def _counter(value: object) -> bool:
    return type(value) is int and value >= 0


def _decision_record_errors(record: object) -> "list[str]":
    """Shape only: the keys, the outcome, the round, the counter and the string caps of one stored decision."""
    if not isinstance(record, dict) or set(record) != DECISION_RECORD_FIELDS:
        return ["must be an object with exactly the keys " + ", ".join(sorted(DECISION_RECORD_FIELDS))]
    errors = []
    for key in ("id", "kind", "subject", "recorded"):
        if not (isinstance(record[key], str) and record[key].strip() and len(record[key]) <= 200):
            errors.append(f"{key} must be non-empty text")
    if not (_text_within(record["choice"], 80) and record["choice"]):
        errors.append("choice must be non-empty text of at most 80 characters")
    options = record["options"]
    if not isinstance(options, list) or not all(_text_within(item, 80) for item in options):
        errors.append("options must be a list of strings of at most 80 characters")
    evidence = record["evidence"]
    if not isinstance(evidence, list) or not all(_text_within(item, 200) for item in evidence):
        errors.append("evidence must be a list of strings of at most 200 characters")
    for key in ("proposer", "assessor"):
        if record[key] is not None and not _text_within(record[key], 64):
            errors.append(f"{key} must be null or text of at most 64 characters")
    if record["outcome"] not in DECISION_OUTCOMES:
        errors.append("outcome must be one of " + ", ".join(DECISION_OUTCOMES))
    rounds = record["round"]
    if rounds is not None and not (type(rounds) is int and 1 <= rounds <= MAX_EVIDENCE_ROUNDS):
        errors.append(f"round must be 1 to {MAX_EVIDENCE_ROUNDS} or null")
    if not _counter(record["automated_off"]):
        errors.append("automated_off must be a non-negative integer")
    if not isinstance(record["judged"], dict):
        errors.append("judged must be an object")
    confirmation = record["confirmation"]
    if confirmation is not None and not (
        isinstance(confirmation, dict) and set(confirmation) == NESTED_INPUTS["confirmation"][0]
        and _text_within(confirmation["source"], 200) and _text_within(confirmation["response"], 2000)
    ):
        errors.append("confirmation must be null or a source of at most 200 and a response of at most 2000 characters")
    return errors


def _validate_automated_decisions(state: dict[str, Any], report: ValidationReport) -> None:
    """`automated_decisions` and `mode_counters`: policy 6 and their shape; rounds and validity are not re-derived."""
    for name in MODE_PROJECT_FIELDS:
        if name in state and not modes_enabled(state):
            report.errors.append(f"project: {name} needs policy_version 6")
    if "automated_decisions" in state:
        records = state["automated_decisions"]
        if not isinstance(records, list):
            report.errors.append("project: automated_decisions must be a list of decision records")
        else:
            for index, record in enumerate(records):
                report.errors.extend(
                    f"project: automated_decisions[{index}]: {error}" if not error.startswith("must ")
                    else f"project: automated_decisions[{index}] {error}"
                    for error in _decision_record_errors(record)
                )
    if "mode_counters" in state:
        counters = state["mode_counters"]
        if not (
            isinstance(counters, dict) and set(counters) == {"automated_off", "reopens"}
            and all(_counter(value) for value in counters.values())
        ):
            report.errors.append(
                "project: mode_counters must be an object with exactly automated_off and reopens, each a "
                "non-negative integer"
            )


def risk_errors(value: object) -> "list[str]":
    """What is wrong with a `review_risk` value: one of the closed levels."""
    if not isinstance(value, str) or value not in REVIEW_RISKS:
        return [f"review_risk must be one of {', '.join(REVIEW_RISKS)}, found {value!r}"]
    return []


def fallback_errors(value: object) -> "list[str]":
    """What is wrong with a `review_fallback` value: a closed mode and, to waive, a reason."""
    if not isinstance(value, dict) or set(value) - {"mode", "reason"}:
        return ["review_fallback must be an object with only mode and reason"]
    if value.get("mode") not in FALLBACK_MODES:
        return [f"review_fallback mode must be one of {', '.join(FALLBACK_MODES)}"]
    if value["mode"] == "ask" and "reason" in value:
        return ["review_fallback takes a reason only to waive"]
    if value["mode"] == "waive-recorded" and not (isinstance(value.get("reason"), str) and value["reason"].strip()):
        return ["review_fallback needs a reason to waive"]
    return []


def options_errors(value: object, state: dict[str, Any]) -> "list[str]":
    """What is wrong with an `options` value at the policy of `state`: only its keys, each a boolean.

    A key of `OPTION_POLICIES` outside its range is named with its range: below its first policy (or at an
    invalid policy) the finding says which policy has it; past its last policy, that the option ended there.
    """
    keys = option_keys(state)
    policy, valid = _policy_value(state) if isinstance(state, dict) else (0, False)
    if not isinstance(value, dict):
        return ["options must be an object"]
    if not value:
        return ["options is empty; name at least one of " + ", ".join(keys) + ", or use null to unset"]
    errors = []
    for key in sorted(value.keys() - set(keys), key=str):
        if key in OPTION_POLICIES:
            first, last = OPTION_POLICIES[key]
            if valid and last is not None and policy > last:
                errors.append(f"options.{key} ends at policy_version {last}; this project is at policy_version {policy}")
            else:
                errors.append(f"options.{key} needs policy_version {first}")
        else:
            errors.append(f"options has an unknown key: {key}")
    errors += [_option_value_error(key, value[key]) for key in sorted(value) if key in keys]
    return [error for error in errors if error]


def _option_value_error(key: str, value: object) -> str:
    """What is wrong with one option's value, or an empty string: `mode` takes a mode, the others a boolean."""
    if key == "mode":
        return "" if isinstance(value, str) and value in MODES else f"options.mode must be one of {', '.join(MODES)}"
    return "" if type(value) is bool else f"options.{key} must be true or false"


def _validate_tags(value: object, report: ValidationReport) -> None:
    """Findings for a stored `tags` value. The minimum is not checked: projects from before tags are valid."""
    if not isinstance(value, list):
        report.errors.append("project: tags must be a list of strings")
        return
    for tag in value:
        if not isinstance(tag, str):
            report.errors.append(f"project: tags must hold strings, found {type(tag).__name__}")
        elif not TAG_PATTERN.fullmatch(tag):
            try:
                hint = f"; write it as {normalize_tag(tag)!r}"
            except WorkspaceError:
                hint = ""
            report.errors.append(f"project: tag {tag!r} must be lowercase words joined by single hyphens{hint}")
        elif len(tag) > MAX_TAG_LENGTH:
            report.errors.append(f"project: tag {tag!r} is longer than {MAX_TAG_LENGTH} characters")
    if len(set(map(repr, value))) != len(value):
        report.errors.append("project: tags hold a duplicate tag")
    if len(value) > MAX_TAGS:
        report.errors.append(f"project: a project has at most {MAX_TAGS} tags, found {len(value)}")


GATE_COMMAND_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
GATE_BASE_COMMIT = re.compile(r"[0-9a-f]{40}")
GATE_SHA256 = re.compile(r"[0-9a-f]{64}")


GATE_COMMAND_FIELDS = {"id", "kind", "argv", "scope", "accepts_paths", "tests_dir", "worktree"}


def _relative_directory(value: object) -> bool:
    """Whether `value` is a non-empty relative directory name with no `..` part."""
    return (
        isinstance(value, str)
        and bool(value.strip("/"))
        and not value.startswith("/")
        and ".." not in value.split("/")
    )


def _validate_gate_scope_keys(command: dict[str, Any], label: str, report: ValidationReport) -> None:
    """The optional `scope`, `accepts_paths` and `tests_dir` keys of an approved gate command."""
    if "scope" in command and command["scope"] not in ("changed", "full"):
        report.errors.append(f"project: {label}: scope must be changed or full")
    if "accepts_paths" in command and type(command["accepts_paths"]) is not bool:
        report.errors.append(f"project: {label}: accepts_paths must be true or false")
    if "tests_dir" in command and not _relative_directory(command["tests_dir"]):
        report.errors.append(f"project: {label}: tests_dir must be a relative directory with no '..' part")
    if "worktree" in command and not _non_empty_string(command["worktree"]):
        report.errors.append(f"project: {label}: worktree must be a non-empty name")


def _validate_gate_commands(value: object, report: ValidationReport) -> None:
    if not isinstance(value, list):
        report.errors.append("project: gates.commands must be a list")
        return
    seen: set[str] = set()
    for index, command in enumerate(value):
        label = f"gates.commands[{index}]"
        if not isinstance(command, dict):
            report.errors.append(f"project: {label} must be an object")
            continue
        _missing_fields(command, {"id", "kind", "argv"}, f"project: {label}", report)
        _unexpected_fields(command, GATE_COMMAND_FIELDS, f"project: {label}", report)
        _validate_gate_scope_keys(command, label, report)
        identity = command.get("id")
        if not isinstance(identity, str) or not GATE_COMMAND_ID.fullmatch(identity):
            report.errors.append(f"project: {label}: id must be lowercase letters, digits and hyphens, at most 40")
        elif identity in seen:
            report.errors.append(f"project: {label}: duplicate command id {identity!r}")
        else:
            seen.add(identity)
        if command.get("kind") not in GATE_KINDS:
            report.errors.append(f"project: {label}: kind must be one of {', '.join(GATE_KINDS)}")
        argv = command.get("argv")
        if not isinstance(argv, list) or not argv or not all(_non_empty_string(item) for item in argv):
            report.errors.append(f"project: {label}: argv must be a non-empty list of non-empty strings")


def _validate_gate_records(gates: dict[str, Any], report: ValidationReport) -> None:
    """The approval, the waiver, the base commit and the approved sources of a `gates` object."""
    approval = gates.get("approval")
    if approval is not None:
        if not isinstance(approval, dict):
            report.errors.append("project: gates.approval must be null or an object")
        else:
            keys = {"source", "response", "approved_at"}
            _missing_fields(approval, keys, "project: gates.approval", report)
            _unexpected_fields(approval, keys, "project: gates.approval", report)
    waiver = gates.get("waiver")
    if waiver is not None:
        if not isinstance(waiver, dict):
            report.errors.append("project: gates.waiver must be null or an object")
        else:
            keys = {"reason", "source", "response", "granted_at", "kinds"}
            _missing_fields(waiver, keys, "project: gates.waiver", report)
            _unexpected_fields(waiver, keys, "project: gates.waiver", report)
            kinds = waiver.get("kinds")
            if "kinds" in waiver and (not isinstance(kinds, list) or not kinds):
                report.errors.append("project: gates.waiver: kinds must be a non-empty list")
            elif isinstance(kinds, list) and not all(item in GATE_WAIVER_KINDS for item in kinds):
                report.errors.append(f"project: gates.waiver: kinds must hold only {', '.join(GATE_WAIVER_KINDS)}")
    # Once approved, the base the diffs are taken from and the files the commands came from are on record.
    if (approval is not None and isinstance(approval, dict)) or "base_commit" in gates:
        base = gates.get("base_commit")
        if not isinstance(base, str) or not GATE_BASE_COMMIT.fullmatch(base):
            report.errors.append("project: gates.base_commit must be 40 lowercase hex digits")
    if approval is not None and "sources" not in gates:
        report.errors.append("project: gates.sources is required once the commands are approved")
    _validate_gate_sources(gates.get("sources", []), "project: gates.sources", report)
    if "worktrees" in gates:
        worktrees = gates["worktrees"]
        if not isinstance(worktrees, dict):
            report.errors.append("project: gates.worktrees must be an object")
            return
        for name, item in worktrees.items():
            label = f"project: gates.worktrees[{name!r}]"
            if not _non_empty_string(name):
                report.errors.append(f"{label}: name must be a non-empty string")
                continue
            if not isinstance(item, dict):
                report.errors.append(f"{label} must be an object")
                continue
            _missing_fields(item, {"base_commit", "sources"}, label, report)
            _unexpected_fields(item, {"base_commit", "sources"}, label, report)
            if "base_commit" in item and not (
                isinstance(item["base_commit"], str) and GATE_BASE_COMMIT.fullmatch(item["base_commit"])
            ):
                report.errors.append(f"{label}: base_commit must be 40 lowercase hex digits")
            if "sources" in item:
                _validate_gate_sources(item["sources"], f"{label}.sources", report)


def _validate_gate_sources(sources: object, label_prefix: str, report: ValidationReport) -> None:
    if not isinstance(sources, list):
        report.errors.append(f"{label_prefix} must be a list")
        return
    for index, source in enumerate(sources):
        label = f"{label_prefix}[{index}]"
        if not isinstance(source, dict):
            report.errors.append(f"{label} must be an object")
            continue
        _missing_fields(source, {"path", "sha256"}, label, report)
        _unexpected_fields(source, {"path", "sha256"}, label, report)
        if "sha256" in source and not (isinstance(source["sha256"], str) and GATE_SHA256.fullmatch(source["sha256"])):
            report.errors.append(f"{label}: sha256 must be 64 lowercase hex digits")


def _validate_gates(value: object, report: ValidationReport) -> None:
    """The `gates` object: closed keys, well-formed commands, and the records an approval or waiver leaves."""
    if not isinstance(value, dict):
        report.errors.append("project: gates must be an object")
        return
    _missing_fields(value, GATES_REQUIRED, "project: gates", report)
    _unexpected_fields(value, GATES_FIELDS, "project: gates", report)
    if not isinstance(value.get("enabled", True), bool):
        report.errors.append("project: gates.enabled must be a boolean")
    if "commands" in value:
        _validate_gate_commands(value["commands"], report)
    _validate_gate_records(value, report)


def validate_v4_state(
    state: dict[str, Any],
    project_dir: Path,
    *,
    close: bool = False,
    check_files: bool = True,
    already_done: set[str] | None = None,
    worktree_closure: bool = True,
) -> ValidationReport:
    """Validate a v4 candidate. Mirrors v3 validation but accepts the execution block."""
    report = ValidationReport()
    _missing_fields(state, PROJECT_V4_FIELDS - OPTIONAL_PROJECT_FIELDS, "project", report)
    _unexpected_fields(state, PROJECT_V4_FIELDS, "project", report)
    if "tags" in state:
        _validate_tags(state["tags"], report)
    _validate_delivery_policy(state, report)
    if "gates" in state:
        _validate_gates(state["gates"], report)

    if state.get("schema_version") != 4:
        report.errors.append("schema_version must be 4")

    execution = state.get("execution")
    if not isinstance(execution, dict):
        report.errors.append("project: execution must be an object")
    else:
        _missing_fields(execution, EXECUTION_FIELDS, "execution", report)
        _unexpected_fields(execution, EXECUTION_FIELDS, "execution", report)
        protocol_version = execution.get("protocol_version")
        if not isinstance(protocol_version, int) or isinstance(protocol_version, bool) or protocol_version < 1:
            report.errors.append("execution: protocol_version must be a positive integer")
        coordinator_run = execution.get("coordinator_run")
        if coordinator_run is not None and not _non_empty_string(coordinator_run):
            report.errors.append("execution: coordinator_run must be null or a non-empty string")
        ownership_generation = execution.get("ownership_generation")
        if (
            not isinstance(ownership_generation, int)
            or isinstance(ownership_generation, bool)
            or ownership_generation < 0
        ):
            report.errors.append("execution: ownership_generation must be a non-negative integer")
        attempts = execution.get("attempts")
        if not isinstance(attempts, dict):
            report.errors.append("execution: attempts must be an object")

    for field_name in ("project", "working_directory"):
        if not _non_empty_string(state.get(field_name)):
            report.errors.append(f"project: {field_name} must be a non-empty string")
    title_problem = validate_title(state.get("title"))
    if title_problem:
        report.errors.append(f"project: {title_problem}")
    if _non_empty_string(state.get("project")) and state.get("project") != project_dir.name:
        report.errors.append("project field must match the project directory name")
    if not is_canonical_project_id(project_dir.name):
        report.warnings.append(
            f"project directory name is not a canonical YYYY-MM-DD-NNN identifier: {project_dir.name}"
        )
    if "predecessor" in state and not _non_empty_string(state.get("predecessor")):
        report.errors.append("project: predecessor must be a non-empty project ID when present")
    for field_name in ("created", "updated"):
        if not _is_timestamp(state.get(field_name)):
            report.errors.append(f"project: {field_name} must be timezone-aware ISO-8601")
    if (
        not isinstance(state.get("revision"), int)
        or isinstance(state.get("revision"), bool)
        or state.get("revision", -1) < 0
    ):
        report.errors.append("project: revision must be a non-negative integer")

    status = state.get("status")
    if not _enum_string(status, PROJECT_STATUSES):
        report.errors.append(f"project: invalid status {status!r}; allowed: {', '.join(sorted(PROJECT_STATUSES))}")

    working_directory_value = state.get("working_directory")
    working_directory = Path(working_directory_value) if _non_empty_string(working_directory_value) else project_dir
    if not working_directory.is_absolute():
        report.errors.append("project: working_directory must be absolute")
    elif check_files and not working_directory.is_dir():
        _missing_working_directory(state, working_directory, report)
    elif check_files:
        report.warnings.extend(self_location_warnings(working_directory))
    worktrees_valid = False
    if "worktrees" in state:
        errors_before = len(report.errors)
        _validate_worktrees(state["worktrees"], working_directory, report, check_files=check_files)
        worktrees_valid = len(report.errors) == errors_before
    named_roots = recorded_root_paths(state)

    current_tasks = state.get("current_tasks")
    if not isinstance(current_tasks, list) or not all(_non_empty_string(item) for item in current_tasks):
        report.errors.append("project: current_tasks must be a list of non-empty task IDs")
        current_tasks = []
    elif len(set(current_tasks)) != len(current_tasks):
        report.errors.append("project: current_tasks contains duplicates")

    review = state.get("review")
    if not isinstance(review, dict):
        report.errors.append("project: review must be an object")
        review = {}
    review_fields = {"cycle", "required", "status", "evidence"}
    _missing_fields(review, review_fields, "review", report)
    _unexpected_fields(review, review_fields, "review", report)
    review_cycle = review.get("cycle")
    if not isinstance(review_cycle, int) or isinstance(review_cycle, bool) or review_cycle < 0:
        report.errors.append("review: cycle must be a non-negative integer")
        review_cycle = 0
    review_required = review.get("required")
    if not isinstance(review_required, bool):
        report.errors.append("review: required must be a boolean")
    review_status = review.get("status")
    if not _enum_string(review_status, REVIEW_STATUSES):
        report.errors.append(f"review: invalid status {review_status!r}; allowed: {', '.join(sorted(REVIEW_STATUSES))}")
    if review_required is True and review_status == "not_required":
        report.errors.append("review: required review cannot use status 'not_required'")
    review_evidence = review.get("evidence")
    if not isinstance(review_evidence, list):
        report.errors.append("review: evidence must be a list")
        review_evidence = []
    for index, item in enumerate(review_evidence, start=1):
        _validate_evidence_reference(
            item,
            f"review evidence #{index}",
            project_dir,
            working_directory,
            require_exists=check_files,
            report=report,
            named_roots=named_roots,
        )
    if _enum_string(review_status, {"accepted", "recorded"}) and (review_cycle < 1 or not review_evidence):
        report.errors.append(f"review: status {review_status!r} requires a cycle and evidence")
    if close and review_required is True and review_status != "accepted":
        report.errors.append("project cannot close before the required review is accepted")
    if close and review_status == "pending":
        report.errors.append("project cannot close with a pending review")

    tasks = state.get("tasks")
    if not isinstance(tasks, list):
        report.errors.append("project: tasks must be a list")
        tasks = []
    if close and not tasks:
        report.errors.append("project cannot close without at least one task")

    tasks_by_id: dict[str, dict[str, Any]] = {}
    for index, task in enumerate(tasks, start=1):
        label = f"task #{index}"
        if not isinstance(task, dict):
            report.errors.append(f"{label}: task must be an object")
            continue
        _missing_fields(task, TASK_FIELDS, label, report)
        _unexpected_fields(task, TASK_V4_FIELDS, label, report)
        task_id = task.get("id")
        if not _non_empty_string(task_id):
            report.errors.append(f"{label}: id must be a non-empty string")
            continue
        if task_id in tasks_by_id:
            report.errors.append(f"duplicate task ID: {task_id}")
            continue
        tasks_by_id[task_id] = task

    _check_dependencies(tasks_by_id, report)

    for task_id, task in tasks_by_id.items():
        label = f"task {task_id}"
        task_status = task.get("status")
        if not _enum_string(task_status, TASK_STATUSES):
            report.errors.append(
                f"{label}: invalid task status {task_status!r}; allowed: {', '.join(sorted(TASK_STATUSES))}"
            )
            task_status = None
        for field_name in ("name", "success_criteria", "verification"):
            if not _non_empty_string(task.get(field_name)):
                report.errors.append(f"{label}: {field_name} must be a non-empty string")

        for stamp_field in TASK_STAMP_FIELDS:
            if stamp_field in task and not _is_timestamp(task.get(stamp_field)):
                report.errors.append(f"{label}: {stamp_field} must be timezone-aware ISO-8601")
        if "finished_at" in task and task_status != "DONE":
            report.errors.append(f"{label}: finished_at belongs only to a DONE task")
        if _is_timestamp(task.get("started_at")) and _is_timestamp(task.get("finished_at")):
            started = datetime.fromisoformat(str(task["started_at"]).replace("Z", "+00:00"))
            finished = datetime.fromisoformat(str(task["finished_at"]).replace("Z", "+00:00"))
            if finished < started:
                report.errors.append(f"{label}: finished_at is earlier than started_at")

        durable = task_durable_enabled(state)
        for durable_field in TASK_DURABLE_FIELDS:
            if durable_field not in task:
                if durable:
                    report.errors.append(f"{label}: {durable_field} is required at policy 4")
            elif not durable:
                report.errors.append(f"{label}: {durable_field} needs policy_version 4")
            elif type(task[durable_field]) is not int or task[durable_field] < 0:
                report.errors.append(f"{label}: {durable_field} must be a non-negative integer")
        packets = task_packets_enabled(state)
        for packet_field in TASK_PACKET_FIELDS:
            if packet_field not in task:
                continue
            if not packets:
                report.errors.append(f"{label}: {packet_field} needs policy_version 5")
                continue
            value = task[packet_field]
            if not isinstance(value, list) or any(not _non_empty_string(item) for item in value):
                report.errors.append(f"{label}: {packet_field} must be a list of non-empty strings")
        if "replan" in task:
            if not modes_enabled(state):
                report.errors.append(f"{label}: replan needs policy_version 6")
            elif not replan_valid(task["replan"]):
                report.errors.append(
                    f"{label}: replan must be an object with only statement (none or changed) and reason "
                    f"(one line of at most {REPLAN_REASON_LIMIT} characters)"
                )
            elif task_status != "DONE":
                report.errors.append(f"{label}: replan belongs only to a DONE task")
        if durable and task_status == "BLOCKED" and type(task.get("block_generation")) is int:
            if task["block_generation"] < 1:
                report.errors.append(f"{label}: a BLOCKED task needs block_generation of at least 1")
        if durable and task_status == "RUNNING" and type(task.get("assignment_counter")) is int:
            if task["assignment_counter"] < 1:
                report.errors.append(f"{label}: a RUNNING task needs assignment_counter of at least 1")

        if "reads" in task:
            reads = task.get("reads")
            if not isinstance(reads, list) or not all(_non_empty_string(item) for item in reads):
                report.errors.append(f"{label}: reads must be a list of non-empty target-relative paths")
            elif len(reads) != len(set(reads)):
                report.errors.append(f"{label}: reads contains duplicates")
            else:
                for read in reads:
                    _resolved, error = _resolve_local_reference(
                        project_dir,
                        working_directory,
                        "target",
                        read,
                    )
                    if error is not None:
                        report.errors.append(f"{label}: invalid read {read!r}: {error}")

        outputs = task.get("outputs")
        if not isinstance(outputs, list):
            report.errors.append(f"{label}: outputs must be a list")
            outputs = []
        for index, output in enumerate(outputs, start=1):
            _validate_output_reference(
                output,
                f"{label} output #{index}",
                project_dir,
                working_directory,
                require_exists=check_files and task_status == "DONE",
                report=report,
                named_roots=named_roots,
                missing_is_error=already_done is None or task_id not in already_done,
            )

        evidence = task.get("evidence")
        if not isinstance(evidence, list):
            report.errors.append(f"{label}: evidence must be a list")
            evidence = []
        for index, item in enumerate(evidence, start=1):
            _validate_evidence_reference(
                item,
                f"{label} evidence #{index}",
                project_dir,
                working_directory,
                require_exists=check_files and task_status == "DONE",
                report=report,
                named_roots=named_roots,
                missing_is_error=already_done is None or task_id not in already_done,
            )
        if task_status == "DONE" and not evidence:
            report.errors.append(f"{label}: DONE task requires evidence")

        effect_kind = _validate_effect(task.get("effect"), label, report)
        _validate_authorization(task.get("authorization"), label, effect_kind, task_status, report)

        receipts = task.get("receipts")
        if not isinstance(receipts, list):
            report.errors.append(f"{label}: receipts must be a list")
            receipts = []
        for index, receipt in enumerate(receipts, start=1):
            _validate_receipt(receipt, f"{label} receipt #{index}", report)
        if task_status == "DONE":
            for finding in receipt_findings({"effect": {"kind": effect_kind}, "receipts": receipts}):
                report.errors.append(f"{label}: {finding}")

        skip_reason = task.get("skip_reason")
        block_reason = task.get("block_reason")
        if task_status == "SKIPPED" and not _non_empty_string(skip_reason):
            report.errors.append(f"{label}: SKIPPED task requires skip_reason")
        elif task_status != "SKIPPED" and skip_reason is not None:
            report.errors.append(f"{label}: skip_reason must be null unless task is SKIPPED")
        if task_status == "BLOCKED" and not _non_empty_string(block_reason):
            report.errors.append(f"{label}: BLOCKED task requires block_reason")
        elif task_status != "BLOCKED" and block_reason is not None:
            report.errors.append(f"{label}: block_reason must be null unless task is BLOCKED")

    running_ids = sorted(task_id for task_id, task in tasks_by_id.items() if task.get("status") == "RUNNING")
    recorded_running = sorted(current_tasks) if all(isinstance(item, str) for item in current_tasks) else []
    if running_ids != recorded_running:
        report.errors.append(f"current_tasks {recorded_running!r} does not match RUNNING tasks {running_ids!r}")
    unknown_current = sorted(set(recorded_running) - set(tasks_by_id))
    if unknown_current:
        report.errors.append(f"current_tasks references unknown tasks: {', '.join(unknown_current)}")

    cancellation_reason = state.get("cancellation_reason")
    if status == "CANCELLED":
        if not _non_empty_string(cancellation_reason):
            report.errors.append("CANCELLED project requires cancellation_reason")
        if running_ids:
            report.errors.append("CANCELLED project cannot have RUNNING tasks")
    elif cancellation_reason is not None:
        report.errors.append("cancellation_reason must be null unless project is CANCELLED")
    if _enum_string(status, {"ALIGNING", "PLANNING", "REVIEW", "BLOCKED", "DONE"}) and running_ids:
        report.errors.append(f"{status} project cannot have RUNNING tasks")
    if status == "BLOCKED" and not any(task.get("status") == "BLOCKED" for task in tasks_by_id.values()):
        report.errors.append("BLOCKED project must contain at least one BLOCKED task")

    if check_files and status != "ALIGNING":
        spec_path = project_dir / "spec.md"
        if spec_path.exists():
            report.warnings.extend(spec_section_warnings(read_text(spec_path)))
        briefing_path = project_dir / "briefing.md"
        if briefing_path.exists():
            report.warnings.extend(briefing_section_warnings(read_text(briefing_path)))
        report.warnings.extend(planning_warnings(project_dir, status, state))
        report.warnings.extend(design_document_warnings(project_dir, status, state))
        report.warnings.extend(verification_order_warnings(state.get("tasks")))

    if check_files:
        report.warnings.extend(_goldfish_warnings(project_dir, state))

    # Unlike the specification-section warnings, style does not depend on a record being complete,
    # and most records are written while ALIGNING, so this runs in every status.
    if check_files and is_style_checked(state):
        report.warnings.extend(style_warnings(project_dir, state))

    if check_files and (close or _enum_string(status, {"DONE", "CANCELLED"})):
        report.warnings.extend(report_warnings(project_dir, require_graph=False))

    if close or status == "DONE":
        if close and check_files and worktree_closure and worktrees_valid:
            _add_worktree_closure_findings(state, report)
        incomplete = sorted(
            task_id
            for task_id, task in tasks_by_id.items()
            if not _enum_string(task.get("status"), TERMINAL_TASK_STATUSES)
        )
        if incomplete:
            report.errors.append(f"project cannot close with non-terminal tasks: {', '.join(incomplete)}")
        if check_files:
            spec = _read_nonempty(project_dir / "spec.md", "spec.md", report)
            for section in ("Current specification", "Decision history"):
                content = _section_content(spec, section)
                if content is None:
                    report.errors.append(f"spec.md is missing '## {section}'")
                elif not content:
                    report.errors.append(f"spec.md section '## {section}' must not be empty")
            _read_nonempty(project_dir / "evidence.md", "evidence.md", report)
            _add_retro_section_findings(state, _read_nonempty(project_dir / "reflection.md", "reflection.md", report), report)
            for cycle in range(1, review_cycle + 1):
                _read_nonempty(
                    project_dir / "reviews" / f"review_{cycle:02d}.md", f"reviews/review_{cycle:02d}.md", report
                )

    return report


_validate_v3_state = validate_v3_state
_validate_v4_state = validate_v4_state


def validate_v3_state(
    state: dict[str, Any],
    project_dir: Path,
    *,
    close: bool = False,
    check_files: bool = True,
    already_done: set[str] | None = None,
    worktree_closure: bool = True,
) -> ValidationReport:
    """Validate a v3 candidate. `already_done` names tasks that were DONE before this candidate.

    A missing required output means two different things depending on when the task finished. For a
    task going DONE now it means the work is not done, and that must fail. For a task that finished
    long ago it usually means the deliverable was renamed — and failing there makes the project
    permanently uncommittable, including the dated correction that would explain the rename. So
    callers holding the previous state pass it; callers without one (the standalone validator, the
    migration preview) pass nothing and every DONE task is held to the stricter rule, which keeps
    their reports unchanged.

    Span errors are appended after the validator body runs.
    """
    report = _validate_v3_state(
        state,
        project_dir,
        close=close,
        check_files=check_files,
        already_done=already_done,
        worktree_closure=worktree_closure,
    )
    _append_task_span_errors(state, report)
    return report


def validate_v4_state(
    state: dict[str, Any],
    project_dir: Path,
    *,
    close: bool = False,
    check_files: bool = True,
    already_done: set[str] | None = None,
    worktree_closure: bool = True,
) -> ValidationReport:
    """Validate a v4 candidate. Mirrors v3 validation but accepts the execution block.

    `already_done` names tasks that were DONE before this candidate. A missing required output means
    two different things depending on when the task finished. For a task going DONE now it means the
    work is not done, and that must fail. For a task that finished long ago it usually means the
    deliverable was renamed — and failing there makes the project permanently uncommittable, including
    the dated correction that would explain the rename. So callers holding the previous state pass
    it; callers without one (the standalone validator, the migration preview) pass nothing and every
    DONE task is held to the stricter rule, which keeps their reports unchanged.

    Span errors are appended after the validator body runs.
    """
    report = _validate_v4_state(
        state,
        project_dir,
        close=close,
        check_files=check_files,
        already_done=already_done,
        worktree_closure=worktree_closure,
    )
    _append_task_span_errors(state, report)
    return report


def validate_v2_state(
    state: dict[str, Any], project_dir: Path, *, close: bool = False, check_files: bool = True
) -> ValidationReport:
    """Validate the documented v2 shape without claiming v3 guarantees."""
    report = ValidationReport(
        warnings=["schema v2 has limited concurrency and authorization guarantees; migrate to v3"]
    )
    required_project_fields = {
        "schema_version",
        "project",
        "title",
        "status",
        "created",
        "updated",
        "working_directory",
        "current_task",
        "review_cycle",
        "tasks",
    }
    _missing_fields(state, required_project_fields, "project", report)
    if state.get("schema_version") != 2:
        report.errors.append("schema_version must be 2")
    for field_name in ("project", "title", "created", "updated", "working_directory"):
        if not _non_empty_string(state.get(field_name)):
            report.errors.append(f"project: {field_name} must be a non-empty string")
    if not _enum_string(state.get("status"), PROJECT_STATUSES):
        report.errors.append(f"project: invalid status {state.get('status')!r}")
    if (
        not isinstance(state.get("review_cycle"), int)
        or isinstance(state.get("review_cycle"), bool)
        or state.get("review_cycle", -1) < 0
    ):
        report.errors.append("project: review_cycle must be a non-negative integer")

    tasks = state.get("tasks")
    if not isinstance(tasks, list):
        report.errors.append("project: tasks must be a list")
        tasks = []
    tasks_by_id: dict[str, dict[str, Any]] = {}
    required_task_fields = {
        "id",
        "name",
        "status",
        "depends_on",
        "outputs",
        "success_criteria",
        "verification",
        "evidence",
        "external_effect",
        "authorization",
        "skip_reason",
    }
    for index, task in enumerate(tasks, start=1):
        label = f"task #{index}"
        if not isinstance(task, dict):
            report.errors.append(f"{label}: task must be an object")
            continue
        _missing_fields(task, required_task_fields, label, report)
        task_id = task.get("id")
        if not _non_empty_string(task_id):
            report.errors.append(f"{label}: id must be a non-empty string")
            continue
        if task_id in tasks_by_id:
            report.errors.append(f"duplicate task ID: {task_id}")
            continue
        tasks_by_id[task_id] = task
        if not _enum_string(task.get("status"), TASK_STATUSES):
            report.errors.append(f"task {task_id}: invalid status {task.get('status')!r}")
        if not isinstance(task.get("external_effect"), bool):
            report.errors.append(f"task {task_id}: external_effect must be a boolean")
        for field_name in ("name", "success_criteria", "verification"):
            if not _non_empty_string(task.get(field_name)):
                report.errors.append(f"task {task_id}: {field_name} must be a non-empty string")
        for field_name in ("depends_on", "outputs", "evidence"):
            value = task.get(field_name)
            if not isinstance(value, list) or not all(_non_empty_string(item) for item in value):
                report.errors.append(f"task {task_id}: {field_name} must be a list of non-empty strings")
        if task.get("status") == "DONE":
            if not task.get("evidence"):
                report.errors.append(f"task {task_id}: DONE task requires evidence")
            if task.get("external_effect") is True and task.get("authorization") != "explicit":
                report.errors.append(f"task {task_id}: external effect lacks explicit authorization")
        if task.get("status") == "SKIPPED" and not _non_empty_string(task.get("skip_reason")):
            report.errors.append(f"task {task_id}: SKIPPED task requires skip_reason")

    _check_dependencies(tasks_by_id, report)
    current = state.get("current_task")
    if current is None:
        recorded_running: list[str] = []
    elif isinstance(current, str):
        recorded_running = [current]
    elif isinstance(current, list) and all(_non_empty_string(item) for item in current):
        recorded_running = list(current)
    else:
        report.errors.append("project: current_task must be null, a task ID, or a list of task IDs")
        recorded_running = []
    running_ids = sorted(task_id for task_id, task in tasks_by_id.items() if task.get("status") == "RUNNING")
    if sorted(recorded_running) != running_ids:
        report.errors.append(f"current_task {sorted(recorded_running)!r} does not match RUNNING tasks {running_ids!r}")

    if close or state.get("status") == "DONE":
        incomplete = sorted(
            task_id
            for task_id, task in tasks_by_id.items()
            if not _enum_string(task.get("status"), TERMINAL_TASK_STATUSES)
        )
        if incomplete:
            report.errors.append(f"project cannot close with non-terminal tasks: {', '.join(incomplete)}")
        if check_files:
            for filename in ("spec.md", "evidence.md", "reflection.md"):
                _read_nonempty(project_dir / filename, filename, report)
            working_directory_value = state.get("working_directory")
            working_directory = (
                Path(working_directory_value) if isinstance(working_directory_value, str) else project_dir
            )
            for task_id, task in tasks_by_id.items():
                if task.get("status") != "DONE":
                    continue
                outputs = task.get("outputs")
                if not isinstance(outputs, list) or not all(isinstance(output, str) for output in outputs):
                    continue
                for output in outputs:
                    if is_external_reference(output):
                        continue
                    output_path = Path(output).expanduser()
                    if output_path.is_absolute():
                        candidates = [output_path]
                    else:
                        candidates = [project_dir / output_path, working_directory / output_path]
                    if not any(candidate.exists() for candidate in candidates):
                        report.errors.append(f"task {task_id}: output does not exist: {output}")
    return report


def _has_readable_content(path: Path) -> bool:
    if not path.is_file():
        return False
    try:
        return bool(read_text(path).strip())
    except WorkspaceError:
        return False


def validate_legacy_v1(project_dir: Path, *, close: bool, allow_legacy_close: bool) -> ValidationReport:
    report = ValidationReport(
        warnings=["legacy schema v1 has no canonical machine-readable task state; validation is necessarily limited"]
    )
    required = [project_dir / "00_meta.yaml", project_dir / "02_task_plan.md"]
    for path in required:
        if not _has_readable_content(path):
            report.errors.append(f"legacy workspace is missing readable content: {path.name}")
    if close and not allow_legacy_close:
        report.errors.append(
            "legacy v1 closure requires either explicit migration to v3 or --allow-legacy-close "
            "to acknowledge limited validation"
        )
    if close and allow_legacy_close:
        reflection = project_dir / "reflection.md"
        if not _has_readable_content(reflection):
            report.errors.append("legacy closure requires a non-empty, readable reflection.md")
    return report


def detect_schema(project_dir: Path) -> int:
    state_path = project_dir / "project.json"
    if state_path.is_file():
        state = load_json(state_path)
        version = state.get("schema_version")
        if not isinstance(version, int) or isinstance(version, bool):
            raise WorkspaceError("project.json has no integer schema_version")
        return version
    if (project_dir / "00_meta.yaml").is_file() and (project_dir / "02_task_plan.md").is_file():
        return 1
    raise WorkspaceError(f"cannot detect workspace schema in {project_dir}")


# Advisory memory is only useful if it is read, and a file that keeps growing gets skimmed instead.
# Twenty entries is a judgement, not a measurement: it is the scale at which the file stopped fitting
# on a screen, which is when merging and retiring needs to happen rather than one more append.
REFLECTION_MAX_ENTRIES = 20

# Two shapes are in use, and both are entries. The bulleted form carries its provenance in a leading
# bracket; the dated form is a `## YYYY-MM-DD — lesson` section carrying provenance on a `Source:`
# line. Counting only the first is how a 47-entry file sat silently under a threshold of 20.
REFLECTION_BULLET_ENTRY_PATTERN = re.compile(r"^- \[(?P<meta>[^\]]*)\]", re.MULTILINE)
REFLECTION_HEADING_PATTERN = re.compile(r"^(?P<hashes>#{1,6})\s+(?P<title>.*?)\s*$", re.MULTILINE)
REFLECTION_DATED_TITLE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}\b")
REFLECTION_SOURCE_PATTERN = re.compile(r"^Source:(?P<meta>.*)$", re.MULTILINE)


def _dated_section_body(content: str, headings: "list[re.Match[str]]", index: int) -> str:
    """The text under one heading, ending where a heading of the same or shallower level begins.

    Depth matters rather than an exact `##`: a dated lesson that subdivides itself keeps its
    subsections, while the next lesson — or the next top-level section — ends it.
    """
    level = len(headings[index].group("hashes"))
    for later in headings[index + 1 :]:
        if len(later.group("hashes")) <= level:
            return content[headings[index].end() : later.start()]
    return content[headings[index].end() :]


def reflection_entries(content: str) -> "list[str]":
    """Every reflection entry, as its provenance text, in document order.

    The list length is what the scale warning counts, and each element is where that entry says it
    came from: a bullet's bracketed metadata, or the `Source:` lines of a dated section joined
    together. Prose is deliberately not searched for project ids — a lesson that mentions a project
    in passing is not citing it as a source, which is how the bulleted form has always been read.
    """
    found = [(match.start(), match.group("meta")) for match in REFLECTION_BULLET_ENTRY_PATTERN.finditer(content)]
    headings = list(REFLECTION_HEADING_PATTERN.finditer(content))
    for index, heading in enumerate(headings):
        if not REFLECTION_DATED_TITLE_PATTERN.match(heading.group("title")):
            continue
        body = _dated_section_body(content, headings, index)
        sources = " ".join(match.group("meta") for match in REFLECTION_SOURCE_PATTERN.finditer(body))
        found.append((heading.start(), sources))
    return [meta for _, meta in sorted(found)]


# `.git` is a file, not a directory, inside a worktree or submodule, so presence is what is checked.
VCS_MARKERS = (".git", ".hg", ".jj", ".svn")


def vcs_warnings(workspace_root: Path) -> "list[str]":
    """Warn when nothing above the workspace root is under version control.

    The workspace is the record of what was decided and verified, and a mistaken delete or a bad
    hand-edit of `project.json` has no recovery path without history. This only reports: no
    repository is created here, and nothing outside a project's own directory is written.
    """
    root = workspace_root.expanduser()
    try:
        root = root.resolve()
        if not root.is_dir():
            return []
    except OSError:
        return []
    for directory in (root, *root.parents):
        if any((directory / marker).exists() for marker in VCS_MARKERS):
            return []
    return [
        f"{root} is not under version control; a mistaken delete or hand-edit of project.json has "
        "no recovery path. Consider running 'git init' there yourself — these tools will not."
    ]


# The path of this module inside the plugin, used to recognise a working directory that holds the
# very tools being run.
PLUGIN_SELF_PATH = Path("plugins/research/skills/project/scripts/workspace_lib.py")


PLUGIN_KEY_PREFIX = "research@"
NEWER_PLUGIN_HINT = (
    "a newer plugin may have written this: update research@agents (marketplace update, then plugin update) "
    "and restart, or run the working-tree launcher by its path"
)


def launcher_version_warning(
    config_dir: "Path | None" = None, running_root: "Path | None" = None
) -> str:
    """One line when this process runs a cached plugin version other than the one installed, else ''.

    A plugin update takes effect when the next session starts, so a long-lived shell keeps the old
    `bin/` on PATH and two versions write the same shared files, each calling the other's output
    wrong. The failures looked like data problems (a size budget, an unknown field) and cost a
    project each time before anyone compared versions.

    Silent unless it is sure: only when this copy lives under an installed plugin's cache and
    that install's own record names a different path for the plugin. A working tree, a host with
    no such record, an unreadable or unfamiliar file all produce nothing, so the line can be
    trusted.
    """
    try:
        config = config_dir or CLAUDE.config_root()
        root = (running_root or Path(__file__).resolve().parents[3]).resolve()
        cache = (config / "plugins" / "cache").resolve()
        if cache not in root.parents:
            return ""
        record = json.loads((config / "plugins" / "installed_plugins.json").read_text(encoding="utf-8"))
        for key, installs in record["plugins"].items():
            if not key.startswith(PLUGIN_KEY_PREFIX) or not isinstance(installs, list):
                continue
            for install in installs:
                installed = Path(install["installPath"]).resolve()
                if installed.parent == root.parent and installed != root:
                    return (
                        f"this command is running research plugin {root.name} from {root}, but {installed.name} is "
                        f"installed at {installed}. An update applies when the session restarts; until then "
                        "files this command writes may be rendered by the older version."
                    )
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return ""
    return ""


def self_location_warnings(working_directory: Path) -> "list[str]":
    """Warn when the tools running are not the copy of the tools being edited.

    Hosts install this plugin into a version-keyed cache, so `research-project` on PATH is a frozen
    copy. A project whose working directory is the plugin's own repository therefore edits one file
    and verifies another: the edit appears to have no effect, or worse, a test appears to pass
    against code that does not contain the change. The failure is silent, which is why this is a
    warning rather than a note in the documentation — that note already existed and did not help.

    Advisory only, and deliberately narrow: it fires solely when the working directory really does
    contain this module, so ordinary projects never see it.
    """
    try:
        working_directory = working_directory.expanduser().resolve()
        under_test = working_directory / PLUGIN_SELF_PATH
        if not under_test.is_file():
            return []
        running = Path(__file__).resolve()
        try:
            running.relative_to(working_directory)
        except ValueError:
            return [
                f"the running tools are {running}, which is not the copy under {working_directory}. "
                f"Edits to {under_test} will not affect this command, and a passing verification "
                "would be evidence about the installed copy instead. Invoke the working-tree "
                "launchers at plugins/research/skills/project/scripts/ for anything verifying this "
                "plugin."
            ]
    except OSError:
        return []
    return []


def reflection_warnings(workspace_root: Path) -> "list[str]":
    """Warn about a cross-project reflection that has outgrown its readers or cites what is gone.

    Two failure modes, both advisory. A file long enough to skim stops being memory, and an entry
    whose source project is no longer in the workspace cannot be checked against the evidence that
    produced it — its provenance has to be repaired or the entry retired.

    Both checks read `reflection_entries`, so both see the dated `## YYYY-MM-DD` sections as well as
    the bulleted entries. The threshold is unchanged: it was never wrong, it was just being compared
    against a fraction of the file.
    """
    reflection_path = workspace_root / "reflection.md"
    if not reflection_path.is_file():
        return []
    try:
        content = read_text(reflection_path)
    except WorkspaceError:
        # An unreadable reflection is not a reason to fail a project's validation.
        return []

    warnings: list[str] = []
    entries = reflection_entries(content)
    if len(entries) > REFLECTION_MAX_ENTRIES:
        warnings.append(
            f"{reflection_path} holds {len(entries)} entries, above the {REFLECTION_MAX_ENTRIES} "
            "this file stays readable at; merge or retire entries rather than appending"
        )

    try:
        present = {child.name for child in workspace_root.iterdir() if child.is_dir()}
    except OSError:
        return warnings
    cited = {project_id for meta in entries for project_id in re.findall(r"\d{4}-\d{2}-\d{2}-\d{3}", meta)}
    dangling = sorted(cited - present)
    if dangling:
        warnings.append(
            f"{reflection_path} cites source projects absent from the workspace: "
            f"{', '.join(dangling)}; repair the provenance or retire those entries"
        )
    return warnings


# --- Cross-project memory ------------------------------------------------------------------------
#
# Memory is layered by how often each layer is read, and only the always-read layer carries a budget.
# `MEMORY.md` is a generated index of pointers; `memory/<slug>.md` holds the lessons themselves at any
# length, because nobody pays for those bytes until a pointer says to open one. The flat
# `reflection.md` this replaces reached 61 KB while counting as 15 of an allowed 20 "entries": the
# guardrail measured entries and the reader pays in bytes, and the merge discipline that same file
# prescribed drove the two apart, since merging lowers the entry count while raising the byte count.
# So the budget here is bytes and lines, applied to the file that is always read.
#
# The always-read file carries only the layer a person can compress. Post-mortem pointers used to
# sit in it too, one per project, generated from canonical state and never retired — so the only
# remedy the budget error can name, "merge or retire topics", drained a finite pool against a term
# that grows once per project. Measured on a real root at the point it first went over: 25 topic
# pointers held 5480 bytes and 49 post-mortem pointers held 6577, so a merge bought about 200 bytes
# against 134 bytes per future project, and the instruction ran out before the workspace did. The
# same numbers show the two bounds were never calibrated to each other: at a real mean line width
# the byte budget binds around 74 lines, so the 120-line bound could not be reached and the design's
# "40 topics plus 40 post-mortems" capacity was never available. Post-mortems now render into
# `POSTMORTEMS.md`, which is read on demand and therefore unbudgeted, and `MEMORY.md` links to it in
# one line. Growth moves out of the budgeted file; what stays in it is what merging can actually fix.
#
# See references/memory-architecture.md for the design, including what it deliberately leaves out.

MEMORY_INDEX_FILENAME = "MEMORY.md"
POSTMORTEM_INDEX_FILENAME = "POSTMORTEMS.md"
MEMORY_DIRECTORY = "memory"
MEMORY_STAGING_FILENAME = "memory-staging.md"
MEMORY_STAGING_PLACEHOLDER = "_No candidate lessons staged yet._"
MEMORY_STAGING_SKELETON = (
    "# Staged lessons\n"
    "\n"
    "Append a line whenever something surprises you, mid-project, without stopping to decide where it\n"
    "belongs. At close, drain this file: promote each line into `memory/<slug>.md` with\n"
    "`research-project promote-memory`, fold it into this project's `reflection.md`, or drop it.\n"
    "\n"
    f"{MEMORY_STAGING_PLACEHOLDER}\n"
)

# Both bounds bind. A file can be short and wide or narrow and long, and either way it stops being
# something a session can afford to read in full before doing anything else.
MEMORY_INDEX_MAX_LINES = 120
MEMORY_INDEX_MAX_BYTES = 12 * 1024
# Reported at every promotion, so the pressure is visible at the moment a person can act on it
# instead of at the next validation. Same lever Claude Code's own auto memory uses on its index.
MEMORY_INDEX_WARN_RATIO = 0.85
# A pointer description is what a session reads before deciding whether to open the topic, so a new
# one is refused above this. A stored one only warns: the trim still has to reach it, and every
# other field of that topic must stay amendable.
MEMORY_DESCRIPTION_MAX_BYTES = 120

# Closed like every other enum here, so a mistyped kind is refused rather than silently opening a
# fourth group that nothing renders and nobody reads. These three are the sections the flat
# cross-project file had already grown on its own.
MEMORY_KINDS = ("preference", "environment", "method")
MEMORY_KIND_TITLES = {
    "preference": "Confirmed user preferences",
    "environment": "Environment and tooling",
    "method": "Method",
}
MEMORY_FRONTMATTER_FIELDS = ("name", "description", "kind", "scope", "sources", "updated")
# `sources` alone may be empty: a lesson can predate the projects that would cite it. Every other
# field is load-bearing for either retrieval or provenance, so an empty one is malformed.
MEMORY_OPTIONAL_FRONTMATTER_FIELDS = ("sources",)
# Added by the memory review (a historical document, no longer kept in the repository). All three
# are optional so every topic written before them stays valid byte for byte: `keywords` feeds ranked
# search with the incident vocabulary a compacted rule no longer carries, `status: retired` takes a
# topic out of the index while keeping its file and provenance searchable, and `superseded_by` says
# which topic took its place.
MEMORY_EXTRA_FRONTMATTER_FIELDS = ("keywords", "status", "superseded_by")
MEMORY_STATUSES = ("active", "retired")
# A topic body may carry two tiers. `## Rule` is the bounded statement a reader pays for by default
# and is rewritten in place by `compact-memory`; `## Incidents` is the append-only record `promote-memory`
# adds one dated entry to. A body with neither heading is legacy: the whole body is the rule. Bodies
# grew at about 1.2 KB per promotion with no summary tier (per that review), which is
# what these thresholds make visible; all of them warn and none of them block.
MEMORY_RULE_HEADING = "## Rule"
MEMORY_INCIDENTS_HEADING = "## Incidents"
MEMORY_RULE_MAX_BYTES = 2 * 1024
MEMORY_TOPIC_COMPACTION_BYTES = 8 * 1024
MEMORY_TOPIC_COMPACTION_SOURCES = 6
MEMORY_SLUG_PATTERN = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
MEMORY_DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")
MEMORY_FRONTMATTER_DELIMITER = "---"
# A topic no project has cited for this many project ids is due for retirement: `updated` dates
# the last use, and the ids sort by date. The count is advisory; `retire-memory` still decides.
MEMORY_TTL_PROJECTS = 5


@dataclass
class MemoryTopic:
    """One parsed topic file: the pointer `MEMORY.md` renders, plus where the lesson came from."""

    path: Path
    name: str
    description: str
    kind: str
    scope: str
    sources: list[str] = field(default_factory=list)
    updated: str = ""
    keywords: str = ""
    status: str = "active"
    superseded_by: str = ""


def parse_memory_frontmatter(content: str) -> "tuple[dict[str, str], list[str]]":
    """Split a topic file's leading `---` block into fields, reporting whatever is malformed.

    Deliberately not YAML. The shipped scripts are stdlib-only, and the contract is six flat
    `key: value` lines; a topic file that needs more structure than that is doing something this
    design does not ask of it.
    """
    problems: list[str] = []
    lines = content.splitlines()
    if not lines or lines[0].strip() != MEMORY_FRONTMATTER_DELIMITER:
        return {}, [f"must open with a '{MEMORY_FRONTMATTER_DELIMITER}' frontmatter line"]
    fields: dict[str, str] = {}
    closed = False
    for number, line in enumerate(lines[1:], start=2):
        if line.strip() == MEMORY_FRONTMATTER_DELIMITER:
            closed = True
            break
        if not line.strip():
            continue
        key, separator, value = line.partition(":")
        if not separator:
            problems.append(f"line {number} is not a 'key: value' pair: {line.strip()!r}")
            continue
        key = key.strip()
        if key in fields:
            problems.append(f"duplicate frontmatter field: {key!r}")
        fields[key] = value.strip()
    if not closed:
        problems.append(f"frontmatter is never closed by a '{MEMORY_FRONTMATTER_DELIMITER}' line")
    return fields, problems


def parse_memory_topic(path: Path, content: str) -> "tuple[MemoryTopic | None, list[str]]":
    """Parse one topic file, returning no topic when anything is wrong and always saying what.

    Never raises. A half-written topic file reaches this function on the commit path, where an
    exception would refuse to record work that is already finished.
    """
    fields, problems = parse_memory_frontmatter(content)
    slug = path.stem
    if not MEMORY_SLUG_PATTERN.match(slug):
        problems.append(f"filename {path.name!r} is not a lowercase-hyphenated slug")
    for required in MEMORY_FRONTMATTER_FIELDS:
        if required not in fields:
            problems.append(f"missing frontmatter field: {required!r}")
        elif not fields[required] and required not in MEMORY_OPTIONAL_FRONTMATTER_FIELDS:
            problems.append(f"empty frontmatter field: {required!r}")
    unknown = sorted(set(fields) - set(MEMORY_FRONTMATTER_FIELDS) - set(MEMORY_EXTRA_FRONTMATTER_FIELDS))
    if unknown:
        problems.append(f"unknown frontmatter field(s): {', '.join(repr(name) for name in unknown)}")
    status = fields.get("status", "").strip() or "active"
    if status not in MEMORY_STATUSES:
        problems.append(f"status {status!r} is not one of: {', '.join(MEMORY_STATUSES)}")
    superseded_by = fields.get("superseded_by", "").strip()
    if superseded_by and not MEMORY_SLUG_PATTERN.match(superseded_by):
        problems.append(f"superseded_by {superseded_by!r} is not a lowercase-hyphenated slug")
    name = fields.get("name", "")
    if name and name != slug:
        problems.append(f"frontmatter name {name!r} does not match the filename slug {slug!r}")
    kind = fields.get("kind", "")
    if kind and kind not in MEMORY_KINDS:
        problems.append(f"kind {kind!r} is not one of: {', '.join(MEMORY_KINDS)}")
    updated = fields.get("updated", "")
    if updated and not MEMORY_DATE_PATTERN.match(updated):
        problems.append(f"updated {updated!r} is not a YYYY-MM-DD date")
    sources = [item.strip() for item in fields.get("sources", "").split(",") if item.strip()]
    for source in sources:
        if not PROJECT_ID_PATTERN.match(source):
            problems.append(f"source {source!r} is not a YYYY-MM-DD-NNN project id")
    if problems:
        return None, problems
    return (
        MemoryTopic(
            path=path,
            name=name,
            description=fields["description"],
            kind=kind,
            scope=fields["scope"],
            sources=sources,
            updated=updated,
            keywords=fields.get("keywords", "").strip(),
            status=status,
            superseded_by=superseded_by,
        ),
        [],
    )


def _memory_topic_paths(workspace_root: Path) -> "list[Path]":
    directory = workspace_root / MEMORY_DIRECTORY
    if not directory.is_dir():
        return []
    return sorted(path for path in directory.iterdir() if path.is_file() and path.suffix == ".md")


def load_memory_topics(workspace_root: Path) -> "tuple[list[MemoryTopic], list[str]]":
    """Every parseable topic file, plus one problem string per file that is not parseable.

    The split return is what lets generation and validation disagree about severity for the same
    file: generation skips a malformed topic and warns, validation calls it an error.
    """
    topics: list[MemoryTopic] = []
    problems: list[str] = []
    for path in _memory_topic_paths(workspace_root):
        try:
            content = read_text(path)
        except WorkspaceError as error:
            problems.append(str(error))
            continue
        topic, found = parse_memory_topic(path, content)
        problems.extend(f"{path}: {problem}" for problem in found)
        if topic is not None:
            topics.append(topic)
    return topics, problems


def _memory_postmortem_rows(workspace_root: Path) -> "list[str]":
    """One pointer per project that actually has a post-mortem, titled from canonical state.

    Titles come from `project.json`, never from the post-mortem's own heading. Across this
    workspace those headings carry four different prefixes and two of them name no project at all,
    so an index built from them would be wrong in a way nothing downstream could detect.
    """
    rows: list[str] = []
    if not workspace_root.is_dir():
        return rows
    for child in sorted(workspace_root.iterdir(), key=lambda item: item.name):
        if not child.is_dir() or child.name.startswith("."):
            continue
        if not _has_readable_content(child / "reflection.md"):
            continue
        state_path = child / "project.json"
        if not state_path.is_file():
            continue
        try:
            state = load_json(state_path)
        except WorkspaceError:
            continue
        title = _escape_table(state.get("title", "Untitled"))
        status = _escape_table(state.get("status", "INVALID"))
        rows.append(f"- [{child.name}]({child.name}/reflection.md) — {title} ({status})")
    return rows


def render_memory_index(workspace_root: Path, topics: "list[MemoryTopic] | None" = None) -> str:
    """Render `MEMORY.md`: the topic pointers, plus one pointer to `POSTMORTEMS.md`.

    A full render rather than a delta, which is what makes concurrent rebuilds safe: whichever of
    two racing rebuilds writes last writes from a filesystem that already holds the other's work.
    A supplied `topics` list replaces the disk read, so a writer can render the index a pending
    write would produce before writing it.
    """
    if topics is None:
        topics, _ = load_memory_topics(workspace_root)
    parts = [
        "# Cross-project memory\n",
        "\n",
        "<!-- Generated by manage_workspace.py; do not edit manually. -->\n",
        "\n",
        "Pointers only. Open a topic with `research-project read-memory <name>` when its description\n",
        "matches the work in hand, and rank topics for a query with `research-project search-memory`.\n",
    ]
    for kind in MEMORY_KINDS:
        # Scope stays in the frontmatter, where ranked search reads it. Measured on a real root it was
        # 32% of every pointer's bytes, and the budget binds on bytes.
        chosen = sorted(
            (topic for topic in topics if topic.kind == kind and topic.status == "active"), key=lambda topic: topic.name
        )
        if not chosen:
            continue
        parts.append(f"\n## {MEMORY_KIND_TITLES[kind]}\n\n")
        for topic in chosen:
            parts.append(
                f"- [{topic.name}]({MEMORY_DIRECTORY}/{topic.name}.md) — {_escape_table(topic.description)}\n"
            )
    rows = _memory_postmortem_rows(workspace_root)
    if rows:
        # One line, not one per project. The count is what makes the pointer worth following, and it
        # is the only part of this section that grows.
        parts.append("\n## Project post-mortems\n\n")
        parts.append(
            f"- [{POSTMORTEM_INDEX_FILENAME}]({POSTMORTEM_INDEX_FILENAME}) — {len(rows)} project "
            "post-mortem(s), each titled from canonical state _(scope: looking for how a named "
            "project went, or what it decided)_\n"
        )
    return "".join(parts)


def render_postmortem_index(workspace_root: Path) -> str:
    """Render `POSTMORTEMS.md`: one pointer per project that has a post-mortem.

    Read on demand rather than at discovery, so it carries no budget — which is the whole reason
    these rows are not in `MEMORY.md`. A full render, for the same reason `render_memory_index` is
    one: whichever of two racing rebuilds writes last writes from a filesystem that already holds
    the other's work.
    """
    parts = [
        "# Project post-mortems\n",
        "\n",
        "<!-- Generated by manage_workspace.py; do not edit manually. -->\n",
        "\n",
        "One line per project that wrote a post-mortem, titled from canonical state. Open one when\n",
        "its title matches the work in hand, and run `research-project search-memory` when none\n",
        "does — it searches these bodies as well as the topic files.\n",
        "\n",
    ]
    parts.extend(f"{row}\n" for row in _memory_postmortem_rows(workspace_root))
    return "".join(parts)


def memory_index_path(workspace_root: Path) -> Path:
    return workspace_root / MEMORY_INDEX_FILENAME


def postmortem_index_path(workspace_root: Path) -> Path:
    return workspace_root / POSTMORTEM_INDEX_FILENAME


def memory_lock(workspace_root: Path, *, timeout: float = 5.0) -> DirectoryLock:
    """The lock guarding read-modify-write of `memory/<slug>.md`.

    Its own lock rather than `.index.lock`, because the commit path already takes that one to
    regenerate the index: amending a topic and then rebuilding under one lock would deadlock on a
    non-reentrant `mkdir` lock. Nothing here is ever held across a rebuild.
    """
    return DirectoryLock(workspace_root / ".memory.lock", timeout=timeout)


def render_memory_topic(topic: MemoryTopic, body: str) -> str:
    lines = [
        MEMORY_FRONTMATTER_DELIMITER,
        f"name: {topic.name}",
        f"description: {topic.description}",
        f"kind: {topic.kind}",
        f"scope: {topic.scope}",
        f"sources: {', '.join(topic.sources)}",
        f"updated: {topic.updated}",
    ]
    # Written only when set, so a topic that never used them round-trips byte for byte.
    if topic.keywords:
        lines.append(f"keywords: {topic.keywords}")
    if topic.status != "active":
        lines.append(f"status: {topic.status}")
    if topic.superseded_by:
        lines.append(f"superseded_by: {topic.superseded_by}")
    lines.append(MEMORY_FRONTMATTER_DELIMITER)
    return "\n".join(lines) + "\n\n" + body.strip("\n") + "\n"


def memory_topic_body(content: str) -> str:
    """Everything below the closing frontmatter delimiter."""
    lines = content.splitlines()
    if not lines or lines[0].strip() != MEMORY_FRONTMATTER_DELIMITER:
        return content.strip("\n")
    for index, line in enumerate(lines[1:], start=1):
        if line.strip() == MEMORY_FRONTMATTER_DELIMITER:
            return "\n".join(lines[index + 1 :]).strip("\n")
    return ""


MEMORY_ENTRY_MARKER = re.compile(r"<!-- memory-entry: (?P<id>\S+) (?P<digest>[0-9a-f]{64}) -->")


def memory_entry_digests(text: str) -> dict[str, str]:
    """Body digest to entry id for every marker in a topic file; unmarked entries are invisible."""
    return {match["digest"]: match["id"] for match in MEMORY_ENTRY_MARKER.finditer(text)}


def memory_entry_marker(entry_id: str, body: str) -> str:
    """The comment that makes an amendment idempotent: same id and same body is the same entry."""
    return f"<!-- memory-entry: {entry_id} {document_sha256(body)} -->"


def promotion_entry_id(body: str) -> str:
    """The id a promotion uses when the caller names none: one lesson body, one entry.

    Derived from the body alone because the marker lives in the topic file, so uniqueness only has
    to hold within a topic. A retry after a failure that came after the write (the index rebuild)
    then adds nothing, where it used to append a second copy of the incident.
    """
    return f"promote-{document_sha256(body)[:16]}"


def _refuse_over_cap_description(description: str) -> None:
    """Refuse a supplied pointer description over the cap, naming the limit and the actual bytes."""
    bytes_used = len(description.encode("utf-8"))
    if bytes_used > MEMORY_DESCRIPTION_MAX_BYTES:
        raise WorkspaceError(
            f"the description is {bytes_used} bytes, above the {MEMORY_DESCRIPTION_MAX_BYTES}-byte cap; "
            "shorten it, because MEMORY.md is read in full every session"
        )


def _refuse_over_budget_index(workspace_root: Path, topic: MemoryTopic, topic_text: str) -> None:
    """Refuse a topic write whose rendered index would cross a budget, before anything is written.

    Called under `.memory.lock`, so the topic list it reads cannot change under it. The index is
    rendered from the amended topic parsed back from its own text, which is exactly what a rebuild
    would write once the file lands.
    """
    parsed, problems = parse_memory_topic(topic.path, topic_text)
    if parsed is None:
        raise WorkspaceError(f"cannot render the amended topic {topic.path}: " + "; ".join(problems))
    topics, _ = load_memory_topics(workspace_root)
    topics = [parsed if item.name == parsed.name else item for item in topics]
    if not any(item.name == parsed.name for item in topics):
        topics.append(parsed)
    candidate = render_memory_index(workspace_root, topics=topics)
    lines = len(candidate.splitlines())
    size = len(candidate.encode("utf-8"))
    if lines <= MEMORY_INDEX_MAX_LINES and size <= MEMORY_INDEX_MAX_BYTES:
        return
    index_path = memory_index_path(workspace_root)
    current = read_text(index_path) if index_path.is_file() else ""
    raise MemoryIndexBudgetError(
        f"{index_path} would be {lines} lines and {size} bytes after promoting {topic.name}, above the "
        f"{MEMORY_INDEX_MAX_LINES}-line and {MEMORY_INDEX_MAX_BYTES}-byte budget "
        f"(currently {len(current.encode('utf-8'))} bytes in {len(current.splitlines())} lines); "
        "merge or retire topics before adding a pointer"
    )


def _memory_amendment_target(
    workspace_root: Path,
    slug: str,
    body: str,
    description: str,
    kind: str,
    sources: "Sequence[str]",
    updated: str,
    entry_id: str | None,
) -> tuple[Path, str, str]:
    """Validate an amendment request and return its path, date stamp and entry marker."""
    if not MEMORY_SLUG_PATTERN.match(slug):
        raise WorkspaceError(f"topic slug must be lowercase-hyphenated: {slug!r}")
    _refuse_over_cap_description(description)
    if kind and kind not in MEMORY_KINDS:
        raise WorkspaceError(f"kind {kind!r} is not one of: {', '.join(MEMORY_KINDS)}")
    for source in sources:
        if not PROJECT_ID_PATTERN.match(source):
            raise WorkspaceError(f"source {source!r} is not a YYYY-MM-DD-NNN project id")
    stamp = updated or datetime.now().astimezone().date().isoformat()
    if not MEMORY_DATE_PATTERN.match(stamp):
        raise WorkspaceError(f"updated {stamp!r} is not a YYYY-MM-DD date")
    if not body.strip():
        raise WorkspaceError("a topic amendment needs a non-empty body")
    path = workspace_root / MEMORY_DIRECTORY / f"{slug}.md"
    marker = ""
    if entry_id is not None:
        if not re.fullmatch(r"[a-z0-9-]{1,100}", entry_id):
            raise WorkspaceError("invalid memory entry ID")
        marker = memory_entry_marker(entry_id, body)
    return path, stamp, marker


def _merged_memory_topic(
    path: Path,
    slug: str,
    *,
    description: str,
    kind: str,
    scope: str,
    sources: "Sequence[str]",
    stamp: str,
    keywords: str,
) -> tuple[MemoryTopic, str]:
    """The topic a write would store, merged over the file's current metadata, and its old body."""
    if path.is_file():
        content = read_text(path)
        topic, problems = parse_memory_topic(path, content)
        if topic is None:
            raise WorkspaceError(f"refusing to amend an unparseable topic file {path}: " + "; ".join(problems))
        existing_body = memory_topic_body(content)
        for source in sources:
            if source not in topic.sources:
                topic.sources.append(source)
        topic.description = description or topic.description
        topic.kind = kind or topic.kind
        topic.scope = scope or topic.scope
        topic.keywords = keywords or topic.keywords
        topic.updated = stamp
        return topic, existing_body
    missing = [
        label for label, value in (("description", description), ("kind", kind), ("scope", scope)) if not value
    ]
    if missing:
        raise WorkspaceError(f"a new topic file needs {', '.join(missing)}: {path} does not exist yet")
    topic = MemoryTopic(
        path=path,
        name=slug,
        description=description,
        kind=kind,
        scope=scope,
        sources=list(sources),
        updated=stamp,
        keywords=keywords,
    )
    return topic, ""


def _combined_topic_body(existing_body: str, body: str, *, stamp: str, label: str, marker: str) -> str:
    """The topic body with this amendment appended in the shape the file already uses."""
    if not existing_body:
        # A new topic is born tiered: the lesson is its rule, and the record starts with who
        # promoted it.
        combined = render_topic_body(body, incident_entry(stamp, label, "Promoted as a new topic."))
    else:
        tiers = split_topic_body(existing_body)
        if tiers.tiered:
            incidents = _append_incident(tiers.incidents, incident_entry(stamp, label, body))
            combined = render_topic_body(tiers.rule, incidents)
        else:
            # Legacy files keep the append-only shape they were written in until compaction.
            combined = f"{existing_body}\n\n{body.strip()}"
    if marker:
        combined += "\n\n" + marker + "\n"
    return combined


def _amend_memory_topic_locked(
    workspace_root: Path,
    path: Path,
    slug: str,
    *,
    body: str,
    description: str,
    kind: str,
    scope: str,
    sources: "Sequence[str]",
    stamp: str,
    keywords: str,
    marker: str,
    entry_id: str | None,
    expected_sha256: str | None,
) -> bool:
    """Amend under the lock; True when this entry's marker is already in the file."""
    original = read_text(path, preserve_newlines=True) if path.exists() else ""
    if marker and marker in original:
        return True
    if entry_id and f"<!-- memory-entry: {entry_id} " in original:
        raise WorkspaceConflict("memory entry ID already has different content")
    actual = document_sha256(original) if path.exists() else "missing"
    if expected_sha256 is not None and actual != expected_sha256:
        raise WorkspaceConflict("memory topic changed; reload its token")
    topic, existing_body = _merged_memory_topic(
        path, slug, description=description, kind=kind, scope=scope, sources=sources, stamp=stamp, keywords=keywords
    )
    label = ", ".join(sources) or "unattributed"
    combined = _combined_topic_body(existing_body, body, stamp=stamp, label=label, marker=marker)
    topic_text = render_memory_topic(topic, combined)
    _refuse_over_budget_index(workspace_root, topic, topic_text)
    atomic_write_text(path, topic_text)
    return False


def amend_memory_topic(
    workspace_root: Path,
    slug: str,
    *,
    body: str,
    description: str = "",
    kind: str = "",
    scope: str = "",
    sources: "Sequence[str]" = (),
    updated: str = "",
    keywords: str = "",
    lock_timeout: float = 5.0,
    expected_sha256: str | None = None,
    entry_id: str | None = None,
) -> Path:
    """Create or amend one topic file under `.memory.lock`, never rewriting its body from scratch.

    Amending rather than replacing is the point. A rewrite loses the incident that made the lesson
    credible, and provenance is the only thing separating a recorded lesson from an opinion, so
    `sources` accumulates and new text lands below what is already there.

    The lock is what makes this safe when two projects close at the same moment and reach for the
    same topic. Without it the later write carries none of the earlier one's new source id, and
    nothing reports that it happened. The index this topic would produce is checked under the same
    lock, so an over-budget write is refused before either file changes.
    """
    path, stamp, marker = _memory_amendment_target(
        workspace_root, slug, body, description, kind, sources, updated, entry_id
    )
    try:
        with memory_lock(workspace_root, timeout=lock_timeout):
            if _amend_memory_topic_locked(
                workspace_root,
                path,
                slug,
                body=body,
                description=description,
                kind=kind,
                scope=scope,
                sources=sources,
                stamp=stamp,
                keywords=keywords,
                marker=marker,
                entry_id=entry_id,
                expected_sha256=expected_sha256,
            ):
                return path
    except OSError as error:
        raise WorkspaceError(f"cannot amend {path}: {error}") from error
    return path

@dataclass
class TopicTiers:
    """A topic body split into its rule and its incident record."""

    rule: str
    incidents: str
    tiered: bool


def _h2_sections(body: str) -> "list[tuple[str, str]]":
    """(heading, text) for each `## ` section, with a leading unheaded section under the empty heading."""
    sections: list[tuple[str, list[str]]] = [("", [])]
    fence = ""
    for line in body.splitlines():
        marker = re.match(r"^ {0,3}(`{3,}|~{3,})", line)
        if fence:
            if marker and marker[1][0] == fence[0] and len(marker[1]) >= len(fence):
                fence = ""
        elif marker:
            fence = marker[1]
        elif line.startswith("## "):
            sections.append((line.strip(), []))
            continue
        sections[-1][1].append(line)
    return [(heading, "\n".join(lines).strip("\n")) for heading, lines in sections]


def split_topic_body(body: str) -> TopicTiers:
    """Rule and incidents, or the whole body as the rule when the file predates the tiers."""
    sections = _h2_sections(body)
    headings = [heading for heading, _ in sections]
    incidents = next((text for heading, text in sections if heading == MEMORY_INCIDENTS_HEADING), "")
    if MEMORY_RULE_HEADING in headings:
        rule = next(text for heading, text in sections if heading == MEMORY_RULE_HEADING)
        return TopicTiers(rule=rule, incidents=incidents, tiered=True)
    rule = "\n\n".join(
        (f"{heading}\n\n{text}" if heading else text)
        for heading, text in sections
        if heading != MEMORY_INCIDENTS_HEADING and (heading or text)
    )
    return TopicTiers(rule=rule.strip("\n"), incidents=incidents, tiered=False)


def render_topic_body(rule: str, incidents: str) -> str:
    parts = [MEMORY_RULE_HEADING, "", rule.strip("\n"), "", MEMORY_INCIDENTS_HEADING]
    if incidents.strip():
        parts.extend(["", incidents.strip("\n")])
    return "\n".join(parts)


def incident_entry(stamp: str, label: str, text: str) -> str:
    return f"### {stamp} — {label}\n\n{text.strip()}"


def _append_incident(incidents: str, entry: str) -> str:
    return f"{incidents.strip()}\n\n{entry}" if incidents.strip() else entry


def incident_count(incidents: str) -> int:
    return sum(1 for line in incidents.splitlines() if line.startswith("### "))


def _content_sha256(content: str) -> str:
    return document_sha256(content)


def memory_topic_warnings(topic: MemoryTopic, body: str) -> "list[str]":
    """Advisory size findings for one topic: a pointer, a rule or an untiered body over budget.

    The description warning is limited to an active topic on purpose: a retired one leaves the
    index, and `memory_findings` warns about every topic it loads, so an ungated warning would
    never clear for the retired topics the trim does not touch.
    """
    warnings: list[str] = []
    description_bytes = len(topic.description.encode("utf-8"))
    if topic.status == "active" and description_bytes > MEMORY_DESCRIPTION_MAX_BYTES:
        warnings.append(
            f"{topic.path} description is {description_bytes} bytes, above the {MEMORY_DESCRIPTION_MAX_BYTES}-byte "
            "cap; shorten it with promote-memory"
        )
    tiers = split_topic_body(body)
    rule_bytes = len(tiers.rule.encode("utf-8"))
    if tiers.tiered and rule_bytes > MEMORY_RULE_MAX_BYTES:
        warnings.append(
            f"{topic.path} rule is {rule_bytes} bytes, above the {MEMORY_RULE_MAX_BYTES} a reader pays for by "
            "default; shorten it with compact-memory"
        )
    body_bytes = len(body.encode("utf-8"))
    if not tiers.tiered and (body_bytes > MEMORY_TOPIC_COMPACTION_BYTES or len(topic.sources) > MEMORY_TOPIC_COMPACTION_SOURCES):
        warnings.append(
            f"{topic.path} has no '{MEMORY_RULE_HEADING}' section and is {body_bytes} bytes from {len(topic.sources)} "
            f"source(s); compaction is due: write a rule with compact-memory and keep the incidents below it"
        )
    return warnings


def _load_topic_or_raise(workspace_root: Path, slug: str) -> "tuple[Path, str, MemoryTopic]":
    if not MEMORY_SLUG_PATTERN.match(slug):
        raise WorkspaceError(f"topic slug must be lowercase-hyphenated: {slug!r}")
    path = workspace_root / MEMORY_DIRECTORY / f"{slug}.md"
    if not path.is_file():
        raise WorkspaceError(f"no such memory topic: {path}")
    content = read_text(path)
    topic, problems = parse_memory_topic(path, content)
    if topic is None:
        raise WorkspaceError(f"topic file {path} is malformed: " + "; ".join(problems))
    return path, content, topic


def read_memory_topic(workspace_root: Path, slug: str, *, full: bool = False) -> "dict[str, Any]":
    """The rule tier by default, the incidents on request, and the token `compact-memory` needs."""
    path, content, topic = _load_topic_or_raise(workspace_root, slug)
    body = memory_topic_body(content)
    tiers = split_topic_body(body)
    result: dict[str, Any] = {
        "path": str(path),
        "name": topic.name,
        "description": topic.description,
        "kind": topic.kind,
        "scope": topic.scope,
        "sources": list(topic.sources),
        "updated": topic.updated,
        "keywords": topic.keywords,
        "status": topic.status,
        "superseded_by": topic.superseded_by,
        "tiered": tiers.tiered,
        "rule": tiers.rule,
        "rule_bytes": len(tiers.rule.encode("utf-8")),
        "incident_count": incident_count(tiers.incidents),
        "body_bytes": len(body.encode("utf-8")),
        "sha256": _content_sha256(content),
        "warnings": memory_topic_warnings(topic, body),
    }
    if full:
        result["incidents"] = tiers.incidents
    return result


def compact_memory_topic(
    workspace_root: Path,
    slug: str,
    *,
    rule: str,
    expected_sha256: str,
    keywords: str = "",
    updated: str = "",
    lock_timeout: float = 5.0,
) -> "dict[str, Any]":
    """Replace the rule tier under `.memory.lock`, keeping the previous rule as the newest incident.

    A rewrite is the one operation this layer refused until now, because a rewrite loses the incident
    that made a lesson credible. It is allowed here on two conditions: the caller proves it read the
    current file (the token), and nothing is discarded: the old rule, or a legacy file's whole body,
    moves below the new rule as a dated incident entry.
    """
    if not rule.strip():
        raise WorkspaceError("compact-memory needs a non-empty rule")
    stamp = updated or datetime.now().astimezone().date().isoformat()
    if not MEMORY_DATE_PATTERN.match(stamp):
        raise WorkspaceError(f"updated {stamp!r} is not a YYYY-MM-DD date")
    try:
        with memory_lock(workspace_root, timeout=lock_timeout):
            path, content, topic = _load_topic_or_raise(workspace_root, slug)
            current = _content_sha256(content)
            if current != expected_sha256:
                raise WorkspaceError(
                    f"{path} changed since it was read (current sha256 {current}); read it again before compacting"
                )
            tiers = split_topic_body(memory_topic_body(content))
            previous = tiers.rule
            label = "compaction (previous rule)" if tiers.tiered else "compaction (legacy body)"
            incidents = _append_incident(tiers.incidents, incident_entry(stamp, label, previous))
            topic.keywords = keywords or topic.keywords
            topic.updated = stamp
            rendered = render_memory_topic(topic, render_topic_body(rule, incidents))
            atomic_write_text(path, rendered)
    except OSError as error:
        raise WorkspaceError(f"cannot compact {slug}: {error}") from error
    body = memory_topic_body(rendered)
    return {
        "path": str(path),
        "previous_rule_bytes": len(previous.encode("utf-8")),
        "rule_bytes": len(rule.strip().encode("utf-8")),
        "incident_count": incident_count(incidents),
        "sha256": _content_sha256(rendered),
        "warnings": memory_topic_warnings(topic, body),
    }


def index_headroom(workspace_root: Path) -> "dict[str, Any]":
    """How much of the discovery budget `MEMORY.md` uses, with a warning from 85% of either bound."""
    path = memory_index_path(workspace_root)
    content = ""
    if path.is_file():
        try:
            content = read_text(path)
        except WorkspaceError:
            content = ""
    size = len(content.encode("utf-8"))
    lines = len(content.splitlines())
    warnings: list[str] = []
    if size >= MEMORY_INDEX_MAX_BYTES * MEMORY_INDEX_WARN_RATIO:
        warnings.append(
            f"{path} is at {size} of {MEMORY_INDEX_MAX_BYTES} bytes; merge or retire topics before the budget binds"
        )
    if lines >= MEMORY_INDEX_MAX_LINES * MEMORY_INDEX_WARN_RATIO:
        warnings.append(
            f"{path} is at {lines} of {MEMORY_INDEX_MAX_LINES} lines; merge or retire topics before the budget binds"
        )
    return {
        "index_bytes": size,
        "index_lines": lines,
        "budget_bytes": MEMORY_INDEX_MAX_BYTES,
        "budget_lines": MEMORY_INDEX_MAX_LINES,
        "headroom_bytes": MEMORY_INDEX_MAX_BYTES - size,
        "headroom_lines": MEMORY_INDEX_MAX_LINES - lines,
        "warnings": warnings,
    }


def memory_project_ids(workspace_root: Path) -> "list[str]":
    """The canonical project ids under a workspace root, oldest first: ids sort by date."""
    try:
        children = list(workspace_root.iterdir())
    except OSError:
        return []
    return sorted(child.name for child in children if child.is_dir() and is_canonical_project_id(child.name))


def memory_ttl_projects(topic: MemoryTopic, project_ids: "Sequence[str]") -> int:
    """How many projects have passed with no new source: the ids dated after the topic's `updated`.

    `updated` is the observable. A project id carries its date first, so a same-day id is not newer
    than an update on that day, and a topic with no `updated` date never counts as untouched.
    """
    if not topic.updated:
        return 0
    return sum(1 for project_id in project_ids if project_id[:10] > topic.updated)


def _retirement_plan(
    workspace_root: Path, topic: MemoryTopic, *, superseded_by: str, reactivate: bool
) -> "dict[str, Any]":
    """What a retirement would change, and how long the topic has gone untouched."""
    ttl = memory_ttl_projects(topic, memory_project_ids(workspace_root))
    return {
        "path": str(topic.path),
        "status": "active" if reactivate else "retired",
        "superseded_by": "" if reactivate else superseded_by or topic.superseded_by,
        "dry_run": True,
        "updated": topic.updated,
        "ttl_projects": ttl,
        "ttl_due": ttl >= MEMORY_TTL_PROJECTS,
    }


def retire_memory_topic(
    workspace_root: Path,
    slug: str,
    *,
    superseded_by: str = "",
    reactivate: bool = False,
    updated: str = "",
    dry_run: bool = False,
    lock_timeout: float = 5.0,
) -> "dict[str, Any]":
    """Mark a topic retired (or active again) under `.memory.lock`, never deleting it.

    A retired topic leaves `MEMORY.md` and the default ranking but keeps its file, its incidents and
    its sources, so the lesson stays recoverable and the provenance stays true. Deletion is the one
    remedy this layer never offers. `dry_run` prints the same plan with the TTL age and writes
    nothing, so a retirement can be inspected before it is applied.
    """
    if superseded_by and not MEMORY_SLUG_PATTERN.match(superseded_by):
        raise WorkspaceError(f"superseded_by must be a lowercase-hyphenated slug: {superseded_by!r}")
    if reactivate and superseded_by:
        raise WorkspaceError("choose --reactivate or --superseded-by")
    stamp = updated or datetime.now().astimezone().date().isoformat()
    if not MEMORY_DATE_PATTERN.match(stamp):
        raise WorkspaceError(f"updated {stamp!r} is not a YYYY-MM-DD date")
    if dry_run:
        _, _, topic = _load_topic_or_raise(workspace_root, slug)
        return _retirement_plan(workspace_root, topic, superseded_by=superseded_by, reactivate=reactivate)
    try:
        with memory_lock(workspace_root, timeout=lock_timeout):
            path, content, topic = _load_topic_or_raise(workspace_root, slug)
            if reactivate:
                topic.status = "active"
                topic.superseded_by = ""
            else:
                topic.status = "retired"
                topic.superseded_by = superseded_by or topic.superseded_by
            topic.updated = stamp
            atomic_write_text(path, render_memory_topic(topic, memory_topic_body(content)))
    except OSError as error:
        raise WorkspaceError(f"cannot retire {slug}: {error}") from error
    return {"path": str(path), "status": topic.status, "superseded_by": topic.superseded_by}


def _stored_state(project_dir: Path) -> "dict[str, Any]":
    """The saved project state, or an empty one when it cannot be read: a caller asking only about an option."""
    try:
        state = load_json(project_dir / "project.json")
    except (OSError, WorkspaceError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def staging_enabled(state: "dict[str, Any]") -> bool:
    """Whether closing stages lessons and warns about them: always below policy 3, else (policy 3 or later) `options.memory_staging`."""
    return not has_review_rules(delivery_rules(state).policy) or project_options(state)["memory_staging"] is True


def memory_staging_warnings(
    project_dir: Path, *, content: "str | None" = None, state: "dict[str, Any] | None" = None
) -> "list[str]":
    """Warn when a project closes with candidate lessons still staged and untriaged.

    A warning and never an error. "Triaged" is not mechanically checkable, and refusing to close a
    project whose actual deliverables are all done because a note is still sitting in a scratch file
    would punish exactly the discipline this file exists to encourage.

    `content` is text a caller plans to write rather than text already on disk, so a close can name
    the lessons it staged in the same result. Unset, this reads the file as it stands. `state` is the project
    state the caller holds; without it the saved one is read, and an unreadable one reads as staging on.
    """
    path = project_dir / MEMORY_STAGING_FILENAME
    if not staging_enabled(state if state is not None else _stored_state(project_dir)) or not staged_lesson_lines(project_dir, content=content):
        return []
    return [
        f"{path} still holds staged lessons at close; promote each one into "
        f"{MEMORY_DIRECTORY}/<slug>.md, fold it into this project's reflection.md, or drop it"
    ]


# `triage` leaves this record where the drained items were. It names the operation that resolved
# them and is not a lesson, so a file holding only this is empty.
TRIAGE_RECORD_PREFIX = "<!-- Resolved lesson records:"


def staged_lesson_lines(project_dir: Path, *, content: "str | None" = None) -> "list[str]":
    """The lines of `memory-staging.md` that are lessons: not scaffolding, headings or triage records.

    `content` overrides the read for a caller holding text it plans to write. A missing or
    unreadable file holds no lessons either way.
    """
    if content is None:
        path = project_dir / MEMORY_STAGING_FILENAME
        if not path.is_file():
            return []
        try:
            content = read_text(path)
        except WorkspaceError:
            return []
    # Only a line the skeleton did not put there is a staged lesson. The skeleton explains in prose
    # how to drain the file, so subtracting just the placeholder would make every freshly initialized
    # project warn at close about the very instructions telling it there is nothing to drain.
    scaffolding = set(MEMORY_STAGING_SKELETON.splitlines())
    return [
        line
        for line in content.splitlines()
        if line.strip()
        and line not in scaffolding
        and not line.lstrip().startswith("#")
        and not line.lstrip().startswith(TRIAGE_RECORD_PREFIX)
    ]


def memory_findings(workspace_root: Path, *, check_index: bool = False) -> ValidationReport:
    """Validate a workspace root's memory layer.

    Absence is never a finding. A root with no `MEMORY.md` and no `memory/` is valid, and so is
    every project in it: every project created before this layer existed has to stay valid and stay
    reopenable, which is the same reason `briefing.md` is not required at close.
    """
    report = ValidationReport()
    if (workspace_root / "reflection.md").is_file():
        report.warnings.append(
            f"{workspace_root / 'reflection.md'} is the legacy flat cross-project reflection; migrate its "
            f"entries into {MEMORY_DIRECTORY}/<slug>.md topic files and delete it"
        )
    index_path = memory_index_path(workspace_root)
    directory = workspace_root / MEMORY_DIRECTORY
    if not index_path.is_file() and not directory.is_dir():
        return report

    topics, problems = load_memory_topics(workspace_root)
    report.errors.extend(problems)

    if index_path.is_file():
        try:
            content = read_text(index_path)
        except WorkspaceError as error:
            report.errors.append(f"cross-project memory index is unreadable: {error}")
        else:
            lines = len(content.splitlines())
            size = len(content.encode("utf-8"))
            # Named separately so the error says which bound was crossed. Reporting both budgets
            # against one breach reads as though the file were over on both counts, which sends the
            # reader looking for bytes to cut when the file is merely long, or the reverse.
            exceeded = []
            if lines > MEMORY_INDEX_MAX_LINES:
                exceeded.append(f"{lines} lines, above the {MEMORY_INDEX_MAX_LINES} allowed")
            if size > MEMORY_INDEX_MAX_BYTES:
                exceeded.append(f"{size} bytes, above the {MEMORY_INDEX_MAX_BYTES} allowed")
            if exceeded:
                skew = launcher_version_warning()
                report.errors.append(
                    f"{index_path} is {' and '.join(exceeded)}; this file is read in full every "
                    "session, so merge or retire topics rather than appending pointers"
                    + (f". Check this first, it may be version skew and not a real overflow: {skew}" if skew else "")
                )

    for topic in topics:
        try:
            report.warnings.extend(memory_topic_warnings(topic, memory_topic_body(read_text(topic.path))))
        except WorkspaceError:
            continue

    names = {topic.name for topic in topics}
    for topic in topics:
        if topic.superseded_by and topic.superseded_by not in names:
            report.warnings.append(
                f"{topic.path} says it is superseded by {topic.superseded_by!r}, which is not a topic in {directory}"
            )

    cited = {source for topic in topics for source in topic.sources}
    if cited:
        present = {child.name for child in workspace_root.iterdir() if child.is_dir()}
        dangling = sorted(cited - present)
        if dangling:
            report.warnings.append(
                f"{directory} cites source projects absent from the workspace: "
                f"{', '.join(dangling)}; repair the provenance or retire those topics"
            )

    if check_index:
        # Both memory files are checked the same way and for the same reason: a stale one is a
        # reader following a pointer to something that is no longer true.
        for path, expected in (
            (index_path, render_memory_index(workspace_root)),
            (postmortem_index_path(workspace_root), render_postmortem_index(workspace_root)),
        ):
            actual = ""
            if path.is_file():
                try:
                    actual = read_text(path)
                except WorkspaceError:
                    actual = ""
            if actual != expected and not (workspace_root / WORKSPACE_MARKER).is_file():
                # With the marker the views are untracked and self-repair through `ensure_views`.
                report.errors.append(f"derived cross-project memory index is stale: {path}")
    return report


def validate_project(
    project_dir: Path,
    *,
    close: bool = False,
    check_index: bool = False,
    check_report: bool = False,
    allow_legacy_close: bool = False,
    report_format: str | None = None,
    report_profile: str | None = None,
) -> ValidationReport:
    if report_profile not in (None, "concise", "execution"):
        return ValidationReport(errors=[f"unknown report profile: {report_profile}"])
    if report_profile is not None and not (check_report or report_format is not None):
        return ValidationReport(errors=["report profile requires --report-format or --report"])
    project_dir = project_dir.resolve()
    try:
        version = detect_schema(project_dir)
    except WorkspaceError as error:
        return ValidationReport(errors=[str(error)])
    try:
        if version == 1:
            report = validate_legacy_v1(project_dir, close=close, allow_legacy_close=allow_legacy_close)
        elif version == 2:
            report = validate_v2_state(load_json(project_dir / "project.json"), project_dir, close=close)
        elif version == 3:
            state = load_json(project_dir / "project.json")
            report = validate_v3_state(state, project_dir, close=close, already_done=_done_task_ids(state))
        elif version == 4:
            state = load_json(project_dir / "project.json")
            report = validate_v4_state(state, project_dir, close=close, already_done=_done_task_ids(state))
            if not report.errors:
                from workspace_packets import reference_errors  # function-local: that module imports this one

                report.errors.extend(reference_errors(project_dir, state))
            if not report.errors:  # a state with findings may hold a gates object the warning cannot read
                from workspace_gates import record_warnings

                report.warnings.extend(record_warnings(project_dir, state))
        else:
            report = ValidationReport(errors=[f"unsupported schema_version: {version} ({NEWER_PLUGIN_HINT})"])
    except WorkspaceError as error:
        return ValidationReport(errors=[str(error)])
    report.warnings.extend(reflection_warnings(project_dir.parent))
    report.warnings.extend(vcs_warnings(project_dir.parent))
    # The memory layer is validated from any project in the root, because it is the root's state and
    # a project is the only thing anyone validates. Its errors are reachable here and nowhere on the
    # commit path: `commit_candidate` validates the candidate state with `validate_v3_state`, so a
    # malformed topic file can never refuse to record work that is already finished.
    report.extend(memory_findings(project_dir.parent, check_index=check_index))
    if close:
        report.warnings.extend(memory_staging_warnings(project_dir))
    # Opt-in, and additive: it adds the mechanical report check to whatever mode was asked for rather
    # than replacing it, so `--close --report` is one run and `--report` alone still validates the
    # project around the report. Errors, not warnings, because this is the check the closure step runs
    # through `record-evidence` for an exit code.
    # Explicit format selection enables the check itself; legacy check_report requests both.
    if check_report or report_format is not None:
        report.extend(report_findings(
            project_dir, report_format if report_format is not None else "both",
            require_graph=report_profile != "concise",
        ))
    if check_index and version in {2, 3, 4}:
        expected = render_index(project_dir.parent)
        index_path = project_dir.parent / "INDEX.md"
        try:
            actual = read_text(index_path) if index_path.is_file() else ""
        except WorkspaceError as error:
            report.errors.append(f"derived index is unreadable: {error}")
        else:
            if actual != expected and not (project_dir.parent / WORKSPACE_MARKER).is_file():
                report.errors.append(f"derived index is stale: {index_path}")
    return report


def _escape_table(value: object) -> str:
    return str(value).replace("|", "\\|").replace("\n", " ").strip()


def _legacy_title(project_dir: Path) -> str:
    plan_path = project_dir / "02_task_plan.md"
    try:
        first_heading = next(
            line.lstrip("# ").strip() for line in read_text(plan_path).splitlines() if line.startswith("#")
        )
    except (WorkspaceError, StopIteration):
        return project_dir.name
    return first_heading.removeprefix("Task Plan — ").removeprefix("Task Plan - ")


def render_index(workspace_root: Path) -> str:
    rows: list[tuple[str, str, str, str, str]] = []
    if workspace_root.is_dir():
        for child in sorted(workspace_root.iterdir(), key=lambda item: item.name):
            if not child.is_dir() or child.name.startswith("."):
                continue
            state_path = child / "project.json"
            if state_path.is_file():
                try:
                    state = load_json(state_path)
                    rows.append(
                        (
                            state.get("project", child.name),
                            state.get("title", "Untitled"),
                            state.get("status", "INVALID"),
                            state.get("updated", ""),
                            state.get("working_directory", ""),
                        )
                    )
                except WorkspaceError:
                    rows.append((child.name, "Unreadable project.json", "INVALID", "", ""))
            elif (child / "00_meta.yaml").is_file() and (child / "02_task_plan.md").is_file():
                rows.append((child.name, _legacy_title(child), "LEGACY", "", str(child)))
    header = (
        "# Agentic workspace projects\n\n"
        "<!-- Generated by manage_workspace.py; do not edit manually. -->\n\n"
        "| Project | Title | Status | Updated | Working directory |\n"
        "|---|---|---|---|---|\n"
    )
    body = "".join(
        f"| {_escape_table(project)} | {_escape_table(title)} | {_escape_table(status)} | "
        f"{_escape_table(updated)} | {_escape_table(working_directory)} |\n"
        for project, title, status, updated, working_directory in rows
    )
    return header + body


INDEX_NOT_REBUILT = ", but INDEX.md was not rebuilt"


def _rebuild_index_after_commit(workspace_root: Path, committed: str, lock_timeout: float) -> None:
    """Rebuild the index, making clear that a failure here did not undo the committed write.

    The index rebuild happens after the state file lands and takes a *workspace*-wide lock, so a
    concurrent rebuild is enough to fail it. Reporting that as a bare lock conflict made a
    committed migration look like a failed one, and the obvious retry then refused because the
    project was already v3. Say what actually happened and name the command that finishes it.

    Filesystem failures arrive as WorkspaceError because rebuild_index normalises them at the
    source; that matters most here, after a commit, where a bare OSError traceback out of the CLI
    would invite a retry of work that already landed.
    """
    try:
        rebuild_index(workspace_root, lock_timeout=lock_timeout)
    except WorkspaceError as error:
        raise IndexNotRebuilt(
            f"{committed}{INDEX_NOT_REBUILT}: {error}\n"
            f"nothing is lost and nothing needs redoing: finish with "
            f"'manage_workspace.py rebuild-index {workspace_root}'"
        ) from error


EVIDENCE_TAIL_LINES = 20
EVIDENCE_PLACEHOLDER = "No task evidence recorded yet.\n"
EVIDENCE_HEADING_MAX_CHARS = 100


@dataclass(frozen=True)
class EvidenceResult:
    """A command result that was durably appended to `evidence.md`."""

    record_id: str
    owner_kind: str
    owner_id: str
    exit_code: int
    working_directory: str
    reference: dict[str, Any]
    # Additive: nothing here changes what was recorded, so a consumer that predates these keys, and a
    # journal entry written before them, both keep working. A list, not a tuple: the `workflow
    # verify` journal stores `asdict(result)` as JSON, and a replayed batch must return a value equal
    # to the first run's, which a tuple would not be after the round trip.
    warnings: list[str] = field(default_factory=list)
    hint: str = ""
    # A dry run validates and reports what would run; nothing runs and nothing is recorded, so it has
    # no exit code to be mistaken for a pass.
    dry_run: bool = False
    command: list[str] = field(default_factory=list)
    # c3: a deliberately failing check recorded with `--control`. The entry carries the marker and a
    # finish may cite it; it never turns the exit code into a pass.
    control: bool = False
    # c9: `rewrite` when a pre-commit run changed files and failed on that account. Set only then, so
    # every other journal entry and JSON result keeps its shape.
    outcome: str | None = None

    def as_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "operation": "record-evidence",
            "recorded": True,
            "record_id": self.record_id,
            "owner": {"kind": self.owner_kind, "id": self.owner_id},
            "exit_code": self.exit_code,
            "passed": self.exit_code == 0,
            "control": self.control,
            "working_directory": self.working_directory,
            "reference": self.reference,
            "warnings": list(self.warnings),
        }
        if self.hint:
            payload["hint"] = self.hint
        if self.outcome:
            payload["outcome"] = self.outcome
        if self.dry_run:
            payload.update(recorded=False, dry_run=True, exit_code=None, passed=None, record_id=None,
                           reference=None, command=list(self.command))
        return payload


# What an observation entry says about itself. A reader that requires an exit code never finds one,
# so an older launcher treats the entry as not selectable and refuses to finish on it.
OBSERVATION_RESULTS = ("passed", "FAILED")
OBSERVATION_LABEL = "agent-attested, no process ran"


@dataclass(frozen=True)
class ObservationResult:
    """An observation durably appended to `evidence.md`: the agent's own account, not a process result."""

    record_id: str
    owner_kind: str
    owner_id: str
    passed: bool
    source: str
    reference: dict[str, Any]

    def as_dict(self) -> dict[str, Any]:
        return {
            "operation": "record-observation",
            "recorded": True,
            "record_id": self.record_id,
            "owner": {"kind": self.owner_kind, "id": self.owner_id},
            "kind": "observation",
            "attested": True,
            "passed": self.passed,
            "source": self.source,
            "reference": self.reference,
        }


def _fence_for(text: str) -> str:
    """Return a backtick fence long enough to contain `text`.

    A command or an output excerpt may itself contain a fence. CommonMark closes a fenced block on the
    first line whose fence is at least as long as the opening one, so a three-backtick fence around
    text containing three backticks ends the block early and lets the rest of the entry render as
    prose. The fence has to be longer than anything inside it.
    """
    longest = 0
    run = 0
    for character in text:
        run = run + 1 if character == "`" else 0
        longest = max(longest, run)
    return "`" * max(3, longest + 1)


def _evidence_heading_command(joined: str) -> str:
    """Reduce a command to one short line for a Markdown heading.

    A heading is a single line by construction, so a command containing newlines — a `python3 -c`
    script, a shell one-liner with a `for` loop — silently spills its remainder into the document as
    prose. Long commands are no better: a 400-character heading is unreadable in a rendered file and
    in a table of contents. Collapse whitespace, then truncate. The full command is written into the
    entry body whenever this changes it, so nothing is lost.
    """
    collapsed = " ".join(joined.split())
    if len(collapsed) <= EVIDENCE_HEADING_MAX_CHARS:
        return collapsed
    return collapsed[: EVIDENCE_HEADING_MAX_CHARS - 1].rstrip() + "\u2026"


def _format_output_excerpt(stream: str, label: str, tail_lines: int) -> list[str]:
    """Render one recorded stream as a labelled, fenced head-and-tail excerpt.

    The first line of an error is often the most useful one, so the block keeps both ends: the
    first `tail_lines` lines and the last `tail_lines`. When anything is elided, one marker line
    between them carries the elided count and the kept/total count. A stream of `2 * tail_lines`
    lines or fewer is printed whole, with no marker.
    """
    text = stream.strip("\n")
    if not text:
        return []
    lines = text.split("\n")
    total = len(lines)
    keep = max(tail_lines, 0)
    # Sized for the same reason the command block is: a command that prints a fence would
    # otherwise close this block early, and everything below it in the entry — the exit code of the
    # next entry included — would render as prose.
    fence = _fence_for(text)
    body = [f"{label}:", "", fence]
    if total <= 2 * keep:
        body.extend(lines)
    else:
        # `total > 2 * keep`, so the kept head and tail never overlap.
        body.extend(lines[:keep])
        body.append(f"[{total - 2 * keep} line(s) elided, {2 * keep} of {total} shown]")
        body.extend(lines[total - keep:])
    body.extend([fence, ""])
    return body


# Operators that only mean anything to a shell. Recognised as whole argv elements rather than as
# substrings: a quoted argument containing one — a `-c` program, a regex, a commit message — is
# ordinary data and must keep working, while a standalone one can only have come from a caller who
# expected a shell to be there.
SHELL_OPERATORS = ("|", "||", "&&", ";", ">", ">>")


def _shell_operator_arguments(command: Sequence[str]) -> "list[tuple[int, str]]":
    """Argv elements that are bare shell operators, with their 1-based positions."""
    return [(position, argument) for position, argument in enumerate(command, start=1) if argument in SHELL_OPERATORS]


def _refuse_shell_operators(command: Sequence[str]) -> None:
    """Refuse an argv that was written as if a shell would interpret it.

    `record-evidence` runs the command with `shell=False`, so a `|` in argv is handed to the program
    as a literal argument. The result is not an error message about the pipeline: it is whatever that
    program makes of an unexpected argument, which has read as the verification itself failing. The
    refusal names the wrapper that does work, because the fix is not obvious from the symptom.
    """
    operators = _shell_operator_arguments(command)
    if not operators:
        return
    found = "\n".join(f"  argv element #{position}: {argument!r}" for position, argument in operators)
    pipeline = " ".join(command)
    raise WorkspaceError(
        "record-evidence runs the command directly, with no shell, so these arguments are passed "
        f"through as literal text instead of composing a pipeline:\n{found}\n"
        "Ask for a shell explicitly instead:\n"
        f"  -- bash -lc {shlex.quote(pipeline)}"
    )


def _misrooted_command_arguments(
    command: Sequence[str], project_dir: Path, working_directory: Path
) -> list[tuple[str, str, Path, Path, bool, bool]]:
    """Sites that resolve on the workspace side and not under the target.

    A site is every argv element and every token of every inline shell script: the mistake has been
    written both ways, and a script token is invisible to a rule that only walks argv. For a
    candidate `p` the three resolutions are the project directory (`W`), its parent — the workspace
    root (`R`) — and the effective working directory (`T`). The refusal fires only when a workspace
    side exists and `T` does not: one that resolves under the target is what the caller asked for,
    and one that resolves under neither is the command's own problem to report.

    Each hit carries both concrete resolutions — the workspace side that fired and the target side
    that did not — plus whether each exists, so the shared message can print them truthfully for
    either rule. Probing raises for arguments that are not paths — prose, very long strings — so a
    failed probe means "not a path I can reason about" and the site is left to the command.
    """
    sites: list[tuple[str, str]] = [(argument, "argv") for argument in command]
    for script in _inline_shell_scripts(command):
        sites.extend((token, "inline shell script") for token in _shell_tokens(script))
    misrooted: list[tuple[str, str, Path, Path, bool, bool]] = []
    for argument, origin in sites:
        if not argument or argument.startswith("-") or Path(argument).is_absolute():
            continue
        if ".." in Path(argument).parts:
            continue
        try:
            in_target = working_directory / argument
            if in_target.exists():
                continue
            in_project = project_dir / argument
            if in_project.exists():
                misrooted.append((argument, origin, in_project, in_target, True, False))
                continue
            in_root = project_dir.parent / argument
            if in_root.exists():
                misrooted.append((argument, origin, in_root, in_target, True, False))
        except (OSError, ValueError):
            continue
    return misrooted


# The tools that take a project directory or workspace root as an argument. A relative path handed
# to one of them resolves in the target repository, which holds neither, so the failure reads as the
# tool rejecting the project rather than as a path mistake. `ruff check .` and `pytest .` are the
# same spelling and are correct, so the refusal is tied to these names and not to the argument.
WORKSPACE_AWARE_TOOLS = frozenset({"research-project", "research-validate"})


def _relative_workspace_arguments(
    command: Sequence[str], project_dir: Path, working_directory: Path
) -> "tuple[str, list[tuple[str, str, Path, Path, bool, bool]]]":
    """Relative directory arguments given to a workspace-aware tool, from argv and from scripts.

    The tool is named by argv[0]'s basename or by a token of an inline shell script — the recorded
    incident is `$(research-validate .)` inside `bash -c` — and every non-flag argument of the tool
    is refused when it is a bare or parent-relative directory, or resolves under the project
    directory or the workspace root, even when it also resolves in the target: a relative directory
    handed to these tools always means the workspace, not the repository. `--option=value` is
    checked by value. Returns the tool's name for the message header and each hit with both
    resolutions.
    """
    sites: "list[tuple[str, list[str], str]]" = []
    if Path(command[0]).name in WORKSPACE_AWARE_TOOLS:
        sites.append((Path(command[0]).name, list(command[1:]), "argv"))
    for script in _inline_shell_scripts(command):
        tokens = _shell_tokens(script)
        for index, token in enumerate(tokens):
            if Path(token).name in WORKSPACE_AWARE_TOOLS:
                sites.append((Path(token).name, tokens[index + 1 :], "inline shell script"))
    if not sites:
        return "", []
    found: "list[tuple[str, str, Path, Path, bool, bool]]" = []
    for _tool, arguments, origin in sites:
        for argument in arguments:
            value = argument.split("=", 1)[1] if argument.startswith("--") and "=" in argument else argument
            if not value or value.startswith("-") or Path(value).is_absolute():
                continue
            try:
                in_project = project_dir / value
                in_root = project_dir.parent / value
                in_target = working_directory / value
                project_ok = in_project.exists()
                root_ok = in_root.exists()
                target_ok = in_target.exists()
            except (OSError, ValueError):
                continue
            directory = value in (".", "..") or value.startswith(("./", "../"))
            if not directory and not (project_ok or root_ok):
                continue
            workspace_side = in_project if project_ok or not root_ok else in_root
            found.append((argument, origin, workspace_side, in_target, project_ok or root_ok, target_ok))
    return sites[0][0], found


SHELL_INTERPRETERS = frozenset({"bash", "sh", "zsh", "dash"})
_UNGUARDED_PIPE = re.compile(r"(?<!\|)\|(?!\|)")
# Shell punctuation that glues a command to its shell: a naive shlex.split never sees the recorded
# incident, because `out=$(research-validate . 2>&1)` tokenizes to `['out=$(research-validate', '.',
# '2>&1);']` — the tool name stays stuck to `$(` and the argument's separator stays stuck to the
# digits. Cutting at these characters first surfaces both, and quoting still groups what a caller
# quoted.
_SHELL_SEPARATORS = re.compile(r"[$`()|&;<> \t\r\n]+")


def _shell_tokens(script: str) -> "list[str]":
    """Path and command sites of an inline script, with separators cut before tokenizing."""
    cut = _SHELL_SEPARATORS.sub(" ", script)
    try:
        return [token for token in shlex.split(cut) if token]
    except ValueError:
        # An unbalanced quote is common in the shape that needs scanning most; the whitespace
        # fallback still surfaces the tool and its argument, which is all the rules need.
        return [token for token in cut.split() if token]


def _inline_shell_scripts(command: Sequence[str]) -> "list[str]":
    """Every `shell -c '<script>'` site in argv, at any position rather than only argv[0]."""
    scripts: "list[str]" = []
    for index, argument in enumerate(command[:-1]):
        if Path(argument).name not in SHELL_INTERPRETERS:
            continue
        for position in range(index + 1, len(command) - 1):
            flag = command[position]
            if flag.startswith("-") and not flag.startswith("--") and "c" in flag[1:]:
                scripts.append(command[position + 1])
                break
    return scripts


def _inline_shell_script(command: Sequence[str]) -> "str | None":
    """The first script of `bash -c '<script>'` (also -lc, -ec), or None when argv has no such shape."""
    scripts = _inline_shell_scripts(command)
    return scripts[0] if scripts else None


def _refusal_message(
    header: str,
    entries: "list[tuple[str, str, Path, Path, bool, bool]]",
    working_directory: str,
    footer: str,
) -> str:
    """One message shape for both rules: the argument, both resolutions as concrete paths, the cwd.

    Neither rule may drift into describing a path in prose where the other prints it, so the lines
    are built once here. The workspace and target lines state what is true for this entry — a
    resolution that exists says so, one that does not says that instead — because the tool rule
    fires on shape even when both sides resolve, while the misrooted rule fires only when the
    target side is missing.
    """
    lines = [header, f"  cwd the command would use: {working_directory}"]
    for argument, origin, workspace_side, target_side, workspace_ok, target_ok in entries:
        lines.append(f"  argument {argument!r} ({origin}):")
        lines.append(
            f"    resolves in the project workspace: {workspace_side}"
            if workspace_ok
            else f"    does not resolve in the project workspace: {workspace_side}"
        )
        lines.append(
            f"    does not resolve in the target:    {target_side}"
            if not target_ok
            else f"    resolves in the target:            {target_side}"
        )
    lines.append(footer)
    return "\n".join(lines)


# Quoted text, escapes and comments, which a pipe or a pipefail inside them does not count. An escape
# is matched first so an escaped quote does not open a string; a comment starts at a word boundary.
_SCRIPT_SEGMENT = re.compile(r"\\.|'[^']*'|\"(?:\\.|[^\"\\])*\"|(?<![^\s;&|()])#[^\n]*", re.DOTALL)
_PIPEFAIL = re.compile(r"\bset\s+(?:-[A-Za-z]+(?:\s+(?!-)\w+)?\s+)*-\w*o\s+pipefail\b")


def _script_code(script: str) -> str:
    """The script with quoted text, escapes and comments blanked. An unbalanced quote leaves the plain text."""
    code = _SCRIPT_SEGMENT.sub(lambda match: " " * len(match.group(0)), script)
    return script if "'" in code or '"' in code else code


def _refuse_unguarded_pipe(command: Sequence[str]) -> None:
    """Refuse an inline script that pipes without pipefail, before anything runs.

    The recorded exit code of a pipeline is its last stage's, so an earlier failure would be recorded as
    a pass. A pipefail given to the interpreter (`bash -o pipefail -c`) counts as well. A script file is
    not scanned: that is the way out the refusal names.
    """
    interpreter = any(first == "-o" and second == "pipefail" for first, second in itertools.pairwise(command))
    for script in _inline_shell_scripts(command):
        code = _script_code(script)
        if _UNGUARDED_PIPE.search(code) and not _PIPEFAIL.search(code) and not interpreter:
            break
    else:
        return
    raise WorkspaceError(
        "record-evidence refuses an inline script that pipes without pipefail: the recorded exit code is the "
        "last stage's, so an earlier failure would be recorded as a pass. Nothing was run.\n"
        "Either add 'set -o pipefail' before the pipe, or write the check to a script file and run that file "
        "by absolute path, which is not scanned."
    )


PRECOMMIT_REWRITE_PHRASE = "files were modified by this hook"
_PRECOMMIT_WORD = re.compile(r"(?<![\w./-])pre-commit(?![\w-])")


def command_runs_precommit(command: Sequence[str]) -> bool:
    """True when argv runs pre-commit, directly or behind `uv run`, `uvx` or `pipx run`, or a script has it as a word.

    Options are skipped, so `uv run --frozen pre-commit` counts and `cat pre-commit` does not. Not detected, by
    design: `python -m pre_commit`, `make lint`, and a `git commit` that runs the hook.
    """
    words = [word for word in command if not word.startswith("-")]
    if words and Path(words[0]).name in ("uv", "uvx", "pipx"):
        words = [word for word in words[1:] if word not in ("run", "tool")]
    if words and Path(words[0]).name == "pre-commit":
        return True
    return any(_PRECOMMIT_WORD.search(_script_code(script)) for script in _inline_shell_scripts(command))


def _command_warnings(command: Sequence[str]) -> "list[str]":
    """Shapes of an inline shell script that have recorded a result unrelated to what was meant.

    Warnings, not refusals: each of these is sometimes intended, and the recorder cannot tell. What it
    can do is say so before the record becomes permanent.
    """
    script = _inline_shell_script(command)
    if script is None:
        return []
    found: "list[str]" = []
    if "<<" in script:
        found.append(
            "the inline script contains '<<': a heredoc inside bash -c is quoted twice and has exited 0 "
            "without running. Write the check to a file and run it by absolute path "
            "($RESEARCH_PROJECT_DIR is set for the child)."
        )
    if "$(" in script:
        found.append(
            "the inline script contains '$(': the inner shell evaluates it, not the caller. Confirm the "
            "quoting gives the value you expect, or write the check to a file."
        )
    return found


# c4: commands whose stdout is the secret itself. Matched by tool and subcommand so a command that
# only mentions the name is left alone; `security` needs `-w`, which is the flag that prints the value.
SECRET_READERS = (("security", "find-generic-password"), ("bw", "get"), ("op", "read"))
SECRET_MARKERS = ("BW_SESSION",)
# A `>` that redirects stdout: `2>` and `2>&1` redirect stderr and do not count, while `>`, `1>` and
# `&>` do. The negative lookbehind keeps the file-descriptor prefix out of the match.
STDOUT_REDIRECT = re.compile(r"(?<!2)>")


def _secret_readers(tokens: "Sequence[str]") -> "str | None":
    """The secret reader in one command's tokens, or None. Names are matched by basename."""
    names = [Path(token).name for token in tokens]
    for index, name in enumerate(names):
        rest = list(tokens[index + 1 :])
        for tool, subcommand in SECRET_READERS:
            if name == tool and subcommand in rest:
                if tool == "security" and "-w" not in rest:
                    continue
                return f"{tool} {subcommand}" + (" -w" if tool == "security" else "")
    for token in tokens:
        if any(token == marker or token.startswith(marker + "=") for marker in SECRET_MARKERS):
            return token
    return None


def _secret_read_sites(command: "Sequence[str]") -> "list[str]":
    """Secret reads whose stdout is not redirected, in argv and in every inline shell script.

    Argv runs without a shell, so a redirect cannot exist there and any secret read is a site. An
    inline script is split at the shell's command separators; a segment whose raw text carries a
    stdout redirect (`>` not the `2>` of stderr) is left alone, because the value goes to the file
    rather than into the captured output.
    """
    sites: list[str] = []
    if _secret_readers(command) is not None:
        sites.append(shlex.join(command))
    for script in _inline_shell_scripts(command):
        for segment in re.split(r"(?:\|\||&&|[;|\n])", script):
            tokens = _shell_tokens(segment)
            if _secret_readers(tokens) is not None and STDOUT_REDIRECT.search(segment) is None:
                sites.append(segment.strip())
    return sites


def _secret_read_refusal(command: "Sequence[str]", sites: "list[str]") -> str:
    """The refusal for a secret read, with the runnable redirect form the caller should use."""
    scripts = _inline_shell_scripts(command)
    inner = scripts[0].rstrip() if scripts else shlex.join(command)
    redirect = f"bash -lc {shlex.quote(inner + ' > /dev/null')}"
    found = "\n".join(f"  {site}" for site in sites)
    return (
        "record-evidence refuses to run a command that reads a secret into stdout, because the value "
        f"would be written to evidence.md:\n{found}\n"
        "Redirect the value and record only a status or a length, for example:\n"
        f"  {redirect}"
    )


def _launch_hint(returncode: int, output: str, working_directory: str, project_dir: Path) -> str:
    """Say where a 'not found' result most likely came from; empty when there is nothing to add."""
    if returncode not in (126, 127) and "No such file or directory" not in output:
        return ""
    return (
        f"the command ran in {working_directory}, not in the project directory; a relative path to "
        f"something inside the project resolves there. Pass absolute paths (project directory: "
        f"{project_dir}) or read $RESEARCH_PROJECT_DIR inside a bash -c script."
    )


def record_evidence(
    project_dir: Path,
    task_id: "str | None",
    command: Sequence[str],
    *,
    step: "str | None" = None,
    tail_lines: int = EVIDENCE_TAIL_LINES,
    timeout: float | None = None,
    lock_timeout: float = 5.0,
    control: bool = False,
) -> int:
    """Run `command`, append what it actually did to `evidence.md`, and return its exit code.

    The point of this function is that the recorded result cannot disagree with the run. Evidence
    written from recollection is how a project came to claim that `git log --follow` had reached
    pre-rename history when the command had in fact returned nothing. So the entry is composed from
    the completed process: its real exit code, and an excerpt of its real output.

    The command is executed exactly as given, with no shell, so nothing here can expand, quote, or
    compose it. A non-zero exit is still recorded — a failure is evidence too — but it is recorded
    as a failure and returned as one, so a caller cannot mark a task done on the strength of it.
    Canonical state is never touched: transitions stay with `commit_candidate` and its revision check.

    Evidence belongs to a task or to a closure step, never both and never neither. A task id must
    exist in `project.json`; a step name must come from `CLOSURE_STEPS`. Both are closed sets, so
    neither route can open a heading for something that does not exist.
    """
    return record_evidence_result(
        project_dir,
        task_id,
        command,
        step=step,
        tail_lines=tail_lines,
        timeout=timeout,
        lock_timeout=lock_timeout,
        control=control,
    ).exit_code


def _check_owner(task_id: "str | None", step: "str | None", tool: str) -> None:
    """Evidence belongs to a task or to a closure step, never both and never neither."""
    if task_id is not None and step is not None:
        raise WorkspaceError(f"{tool} takes --task or --step, not both")
    if task_id is None and step is None:
        raise WorkspaceError(f"{tool} needs --task <id> or --step <name>")
    if step is not None and step not in CLOSURE_STEPS:
        allowed = ", ".join(CLOSURE_STEPS)
        raise WorkspaceError(f"unknown closure step {step!r}; the closure steps are: {allowed}")


def _owner_state(project_dir: Path, task_id: "str | None") -> "tuple[dict[str, Any], list[Any]]":
    """The project's state and task list, refusing a task id the project does not have."""
    state = load_json(project_dir / "project.json")
    tasks = state.get("tasks")
    if not isinstance(tasks, list):
        raise WorkspaceError(f"{project_dir / 'project.json'} has no task list to record against")
    if task_id is not None and not any(isinstance(task, dict) and task.get("id") == task_id for task in tasks):
        known = ", ".join(str(task.get("id")) for task in tasks if isinstance(task, dict) and task.get("id"))
        raise WorkspaceError(f"unknown task {task_id!r}; this project has: {known or '(none)'}")
    return state, tasks


def _refuse_unsafe_command(command: Sequence[str]) -> None:
    """Refuse a malformed argv or one that would leak a secret, before the project is even read.

    An argv holding a bare operator is malformed whatever the project says, and reporting that beats
    reporting whatever the command made of it. The secret guard runs here too, so a leaked value is
    refused before the command runs, not after.
    """
    _refuse_shell_operators(command)
    secret_sites = _secret_read_sites(command)
    if secret_sites:
        raise WorkspaceError(_secret_read_refusal(command, secret_sites))


def _evidence_working_directory(state: dict[str, Any], cwd: "Path | None") -> str:
    """The directory the command runs in: the project's own, or `cwd` when one is given."""
    working_directory = state.get("working_directory")
    if (
        not _non_empty_string(working_directory)
        or not Path(working_directory).is_absolute()
        or not Path(working_directory).is_dir()
    ):
        raise WorkspaceError(f"working_directory is not an existing directory: {working_directory!r}")
    if cwd is not None:
        if not cwd.is_absolute() or not cwd.is_dir():
            raise WorkspaceError(f"--cwd must be an absolute path to an existing directory: {str(cwd)!r}")
        return str(cwd)
    return working_directory


def _evidence_owner_warnings(
    task_id: "str | None", tasks: "list[Any]", command: Sequence[str]
) -> "tuple[list[str], dict[str, Any] | None]":
    """The command's warnings, plus the owning task, which warns first when it is not RUNNING."""
    warnings = _command_warnings(command)
    if task_id is None:
        return warnings, None
    task = next(task for task in tasks if isinstance(task, dict) and task.get("id") == task_id)
    if task.get("status") != "RUNNING":
        warnings.insert(
            0,
            f"task {task_id} is {task.get('status')}, not RUNNING: start it with 'task start' before the "
            f"work this evidence covers. Its verification: {task.get('verification')}",
        )
    return warnings, task


def _refuse_misrooted_arguments(command: Sequence[str], project_dir: Path, working_directory: str) -> None:
    """Refuse a command whose path arguments would not resolve from the working directory."""
    misrooted = _misrooted_command_arguments(command, project_dir, Path(working_directory))
    if misrooted:
        raise WorkspaceError(
            _refusal_message(
                "record-evidence runs the command in the project's working directory, not in the "
                "project workspace:",
                misrooted,
                working_directory,
                "Pass an absolute path for anything inside the project directory or the workspace root.",
            )
        )

    tool, relative = _relative_workspace_arguments(command, project_dir, Path(working_directory))
    if relative:
        shown = ", ".join(repr(entry[0]) for entry in relative)
        raise WorkspaceError(
            _refusal_message(
                f"{tool} runs in the project's working directory ({working_directory}), "
                f"so the relative argument {shown} would not name the project or workspace.",
                relative,
                working_directory,
                f"Pass the absolute project directory instead: {project_dir}",
            )
        )


# The environment a recorded command runs in: an allowlist, never the caller's whole environment. PATH finds
# the command and the tools it calls; HOME lets `uv`, `git` and `pip` find their caches and configuration;
# TMPDIR/TEMP/TMP give temporary files a place; the locale variables keep a child's output stable. Anything
# else - a virtualenv, PYTHONPATH, GIT_*, UV_* - is caller state that would make a gate result depend on the
# shell that launched it.
EVIDENCE_ENVIRONMENT_VARIABLES = ("PATH", "HOME", "TMPDIR", "TEMP", "TMP", "LANG", "LC_ALL", "LC_CTYPE")


def _evidence_environment(project_dir: Path) -> dict[str, str]:
    """The controlled environment of a recorded command, with the project's own paths added."""
    environment = {name: os.environ[name] for name in EVIDENCE_ENVIRONMENT_VARIABLES if name in os.environ}
    environment["RESEARCH_PROJECT_DIR"] = str(project_dir)
    environment["RESEARCH_WORKSPACE_ROOT"] = str(project_dir.parent)
    return environment


def _run_evidence_command(
    command: Sequence[str],
    working_directory: str,
    project_dir: Path,
    timeout: "float | None",
    observe: "Callable[[dict[str, Any]], None] | None",
) -> "tuple[subprocess.CompletedProcess[str], int]":
    """Run the argv once, journaling its launch, failure or timeout; return the process and its milliseconds."""
    if observe is not None:
        observe({"status": "running", "working_directory": working_directory})
    started = time.monotonic()
    try:
        try:
            completed = subprocess.run(
                list(command),
                cwd=working_directory,
                env=_evidence_environment(project_dir),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="backslashreplace",
                timeout=timeout,
                shell=False,
            )
        finally:
            elapsed_ms = int((time.monotonic() - started) * 1000)
    except FileNotFoundError as error:
        if observe is not None:
            observe({"status": "launch_error", "error": str(error)})
        raise WorkspaceError(f"cannot run {command[0]!r}: {error}") from error
    except OSError as error:
        if observe is not None:
            observe({"status": "launch_error", "error": str(error)})
        raise WorkspaceError(f"cannot run {shlex.join(command)}: {error}") from error
    except subprocess.TimeoutExpired as error:
        if observe is not None:
            observe({"status": "timeout", "error": str(error), "ms": elapsed_ms,
                     "stdout": str(error.stdout or "")[-8000:], "stderr": str(error.stderr or "")[-8000:]})
        raise WorkspaceError(f"command timed out after {timeout}s: {shlex.join(command)}") from error
    return completed, elapsed_ms


def _evidence_fingerprint_lines(
    project_dir: Path, state: dict[str, Any], task: "dict[str, Any] | None"
) -> "list[str]":
    """The task's input fingerprint lines, or none for a step or a project without task packets."""
    if task is None or not task_packets_enabled(state):
        return []
    from workspace_context import capture_fingerprint  # function-local: that module imports this one

    # `state` and `task` were read before the command ran, so an assignment edited meanwhile reads as old.
    return capture_fingerprint(project_dir, state, task)


def _evidence_entry_lines(
    *,
    owner: str,
    command: Sequence[str],
    completed: "subprocess.CompletedProcess[str]",
    record_id: str,
    anchor: str,
    working_directory: str,
    control: bool,
    rewrite: bool,
    fingerprint_lines: "list[str]",
    tail_lines: int,
) -> "list[str]":
    """The `evidence.md` entry for one recorded command run."""
    outcome = "passed" if completed.returncode == 0 else "FAILED"
    joined = shlex.join(command)
    heading = _evidence_heading_command(joined)
    lines = [
        "",
        f"## {owner} — {heading}",
        "",
        f'<a id="{anchor}"></a>',
        f"- Record ID: {record_id}",
        f"- Recorded: {now_iso()}",
        f"- Working directory: {working_directory}",
        f"- Exit code: {completed.returncode} ({outcome})",
        *(["- Control: true"] if control else []),
        *(["- Outcome: rewrite"] if rewrite else []),
        "- Output decoding: UTF-8; undecodable bytes escaped as \\xNN",
        *fingerprint_lines,
        "",
    ]
    if heading != joined:
        # The heading is now a summary rather than the command, so the command itself has to appear
        # somewhere a reader can copy it from.
        fence = _fence_for(joined)
        lines.extend(["Command:", "", fence, joined, fence, ""])
    lines.extend(_format_output_excerpt(completed.stdout, "stdout", tail_lines))
    lines.extend(_format_output_excerpt(completed.stderr, "stderr", tail_lines))
    if not completed.stdout.strip() and not completed.stderr.strip():
        lines.extend(["No output.", ""])
    return lines


def record_evidence_result(
    project_dir: Path,
    task_id: "str | None",
    command: Sequence[str],
    *,
    step: "str | None" = None,
    tail_lines: int = EVIDENCE_TAIL_LINES,
    timeout: float | None = None,
    lock_timeout: float = 5.0,
    observe: Callable[[dict[str, Any]], None] | None = None,
    cwd: "Path | None" = None,
    dry_run: bool = False,
    control: bool = False,
) -> EvidenceResult:
    """Run and durably record a command, returning its selectable evidence identity.

    `cwd` replaces the project's working directory for this one command and must be an absolute
    existing directory; it is recorded on the `Working directory:` line like any other. `dry_run`
    runs every check and returns what would run, recording nothing.
    """
    project_dir = project_dir.resolve()
    _check_owner(task_id, step, "record-evidence")
    if not command:
        raise WorkspaceError("record-evidence requires a command to run after '--'")
    _refuse_unsafe_command(command)

    state, tasks = _owner_state(project_dir, task_id)

    working_directory = _evidence_working_directory(state, cwd)
    warnings, task = _evidence_owner_warnings(task_id, tasks, command)

    _refuse_unguarded_pipe(command)
    _refuse_misrooted_arguments(command, project_dir, working_directory)

    if dry_run:
        return EvidenceResult(
            record_id="",
            owner_kind="task" if task_id is not None else "step",
            owner_id=task_id or step or "",
            exit_code=0,
            working_directory=working_directory,
            reference={},
            warnings=warnings,
            dry_run=True,
            command=list(command),
            control=control,
        )

    completed, elapsed_ms = _run_evidence_command(command, working_directory, project_dir, timeout, observe)

    if control and completed.returncode == 0:
        raise WorkspaceError(
            "record-evidence --control needs the command to be observed failing; "
            f"{shlex.join(command)} exited 0. Record the passing run without --control, or make the check "
            "fail on the input the control describes."
        )
    # c9: the full output is scanned here, before the excerpt is cut. A rewrite keeps the exit code and
    # `passed`, so a finish cannot cite it; the warning is the summary a reader sees first.
    rewrite = (
        completed.returncode != 0
        and command_runs_precommit(command)
        and PRECOMMIT_REWRITE_PHRASE in completed.stdout + completed.stderr
    )
    if rewrite:
        warnings.append(
            "pre-commit rewrote files in this run: the recorded outcome is rewrite and the result stays FAILED, "
            "because a rewrite can hide another hook's failure; run the check again until it passes without "
            "rewriting."
        )
    fingerprint_lines = _evidence_fingerprint_lines(project_dir, state, task)
    record_id = f"ev-{uuid.uuid4().hex}"
    anchor = f"evidence-{record_id[3:]}"
    lines = _evidence_entry_lines(
        owner=str(task_id or step),
        command=command,
        completed=completed,
        record_id=record_id,
        anchor=anchor,
        working_directory=working_directory,
        control=control,
        rewrite=rewrite,
        fingerprint_lines=fingerprint_lines,
        tail_lines=tail_lines,
    )

    result = EvidenceResult(
        record_id=record_id,
        owner_kind="task" if task_id is not None else "step",
        owner_id=task_id or step or "",
        exit_code=completed.returncode,
        working_directory=working_directory,
        reference={"root": "workspace", "path": "evidence.md", "anchor": anchor},
        warnings=warnings,
        control=control,
        outcome="rewrite" if rewrite else None,
        hint=_launch_hint(
            completed.returncode, completed.stdout + completed.stderr, working_directory, project_dir
        ),
    )
    if observe is not None:
        observe({"status": "persistable", "result": asdict(result), "lines": lines, "ms": elapsed_ms})
    _append_evidence_entry(project_dir, lines, lock_timeout=lock_timeout)
    return result


def record_observation(
    project_dir: Path,
    task_id: "str | None",
    body: str,
    *,
    step: "str | None" = None,
    source: str,
    result: str,
    tail_lines: int = EVIDENCE_TAIL_LINES,
    lock_timeout: float = 5.0,
) -> ObservationResult:
    """Record what was observed without a process: a read through a tool, a query, a page.

    Some checks cannot be wrapped in `record-evidence`: an MCP read or a query has no command and no
    exit code. The entry is labelled as the agent's own account and carries its verdict as text, so it
    is selectable only by an explicit `task finish --observation`, never mistaken for command evidence.
    """
    project_dir = project_dir.resolve()
    _check_owner(task_id, step, "record-observation")
    if result not in OBSERVATION_RESULTS:
        raise WorkspaceError("--result must be passed or FAILED")
    source = " ".join(source.split())
    if not source or len(source) > 200:
        raise WorkspaceError("--source must be a short one-line label of what was observed and where")
    if not body.strip():
        raise WorkspaceError("an observation needs the observed text; an empty one records nothing")
    _owner_state(project_dir, task_id)
    record_id = f"ev-{uuid.uuid4().hex}"
    anchor = f"evidence-{record_id[3:]}"
    lines = [
        "",
        f"## {task_id or step} — {_evidence_heading_command('observation: ' + source)}",
        "",
        f'<a id="{anchor}"></a>',
        f"- Record ID: {record_id}",
        f"- Recorded: {now_iso()}",
        f"- Source: {source}",
        f"- Observation: {result} ({OBSERVATION_LABEL})",
        "",
        *_format_output_excerpt(body, "observed", tail_lines),
    ]
    _append_evidence_entry(project_dir, lines, lock_timeout=lock_timeout)
    return ObservationResult(
        record_id=record_id,
        owner_kind="task" if task_id is not None else "step",
        owner_id=task_id or step or "",
        passed=result == "passed",
        source=source,
        reference={"root": "workspace", "path": "evidence.md", "anchor": anchor},
    )


def _append_evidence_entry(project_dir: Path, lines: "list[str]", *, lock_timeout: float) -> None:
    """Add one entry to `evidence.md` under the project lock, replacing the file in one step.

    Read-modify-write, which is what appending an entry is, needs both halves of this. The lock is
    the project lock rather than a lock of its own, because a commit validates the evidence files it
    is about to accept and must not see a half-written one. And the write is atomic because the
    previous form truncated `evidence.md` before writing it: an interruption there — a full disk, a
    killed process — left the record of every earlier task destroyed by the recording of this one.
    """
    evidence_path = project_dir / "evidence.md"
    try:
        with DirectoryLock(project_dir / ".project.lock", timeout=lock_timeout):
            existing = read_text(evidence_path) if evidence_path.exists() else "# Evidence\n"
            identity = next((line for line in lines if line.startswith("- Record ID: ")), None)
            if identity is not None and identity in existing.splitlines():
                return
            # The skeleton's placeholder would otherwise sit above real entries, saying the opposite
            # of what the file now holds.
            existing = existing.replace(EVIDENCE_PLACEHOLDER, "")
            atomic_write_text(evidence_path, existing.rstrip("\n") + "\n" + "\n".join(lines))
    except OSError as error:
        raise WorkspaceError(f"cannot write {evidence_path}: {error}") from error


# The task graph as something presentable, and the console rendering the lifecycle shows before
# execution starts. Both the pre-execution summary and the closing report's graph subsection are
# built from `build_task_graph` rather than from two independent readings of `project.json`: this
# plugin has twice shipped one rule implemented twice — a section list duplicated between a document
# and a tuple, and a slug rule that diverged across 27 headings — and both times the copies drifted
# before anyone noticed.
#
# The span half reads `evidence.md`, immediately above, because that file is the only per-task
# temporal record the schema has. `TASK_FIELDS` holds no start, no end, and no duration, so a task's
# span is derived from the stamps `record_evidence` wrote and is a lower bound on the work: it
# measures verification, and only for tasks whose verification was recorded at all.

# The level given to a task the layering could not place, which happens only when it is inside a
# dependency cycle or behind one. `_check_dependencies` rejects a cycle at commit time, so canonical
# state never holds one — but `show-graph` reads a file that may have been edited by hand, and a
# renderer that raises on the state a user most needs to look at is a renderer that quits when asked
# to do its job.
TASK_GRAPH_UNLEVELLED = -1

# Wide enough for a descriptive task name, narrow enough that the table still fits an 80-column
# terminal alongside every other column.
TASK_NAME_DISPLAY_WIDTH = 52
DEPENDENCY_DISPLAY_WIDTH = 13


@dataclass
class EvidenceSpan:
    """What `evidence.md` records about one task, reduced to what a summary can show."""

    entries: int = 0
    failed: int = 0
    first: "datetime | None" = None
    last: "datetime | None" = None
    # Entries whose `- Recorded:` stamp could not be placed on a timeline. Counted rather than
    # ignored, so a task with three unreadable stamps renders as unmeasured-with-entries instead of
    # looking like a task nobody ever ran.
    unplaceable: int = 0
    # Entries that are an agent's own observation rather than a process result; counted apart so
    # a summary can say "checks" instead of "commands" and never present them as exit codes.
    observations: int = 0
    # True when `first` or `last` came from the task's own started_at/finished_at rather than from
    # evidence stamps; the summary then describes task spans, not verification spans.
    stamped: bool = False

    @property
    def measured(self) -> bool:
        return self.first is not None and self.last is not None

    @property
    def seconds(self) -> "float | None":
        """The span in seconds, or None when nothing placeable was recorded."""
        if self.first is None or self.last is None:
            return None
        return (self.last - self.first).total_seconds()


@dataclass
class TaskGraphNode:
    """One task, as the two presentations need it: structure, plan facts, and outcome."""

    id: str
    name: str
    status: str
    level: int
    depends_on: "list[str]"
    unknown_depends_on: "list[str]"
    effect_kind: str
    authorization_status: str
    span: EvidenceSpan
    receipts: int

    @property
    def needs_authorization(self) -> bool:
        """Whether this task cannot proceed on the authorization it currently holds."""
        return self.authorization_status in {"pending", "denied", "deferred"}


@dataclass
class TaskGraph:
    """A project's tasks in topological order, each carrying its dependency level."""

    project: str
    status: str
    nodes: "list[TaskGraphNode]"
    # Tasks the layering could not place. Empty for any state that passed `commit`.
    cycle_members: "list[str]"

    @property
    def levels(self) -> int:
        return len({node.level for node in self.nodes if node.level != TASK_GRAPH_UNLEVELLED})

    @property
    def executed(self) -> bool:
        """Whether there is anything to show about execution, rather than only about the plan.

        This is what lets one command serve both moments instead of taking a mode flag. A plan whose
        tasks are all still `TODO` has no outcome to report, and a project part-way through has one
        for the tasks that have moved.
        """
        return any(node.status != "TODO" for node in self.nodes)

    def effect_counts(self) -> "dict[str, int]":
        counts: "dict[str, int]" = {}
        for node in self.nodes:
            counts[node.effect_kind] = counts.get(node.effect_kind, 0) + 1
        return counts

    def measured_bounds(self) -> "tuple[datetime | None, datetime | None]":
        """The first and last placeable instant across every task, or a pair of Nones."""
        instants = [node.span.first for node in self.nodes if node.span.first is not None]
        instants += [node.span.last for node in self.nodes if node.span.last is not None]
        return (min(instants), max(instants)) if instants else (None, None)


# The heading `record_evidence` writes, read back. Both halves live in this module so the format has
# one owner: an entry is `## <task id or closure step> — <command>`, and the em dash is what
# separates an owner from a command that may itself contain spaces.
_EVIDENCE_ENTRY_HEADING = re.compile(r"^##[ \t]+(?P<owner>\S+)[ \t]+—", re.MULTILINE)
_EVIDENCE_RECORDED_STAMP = re.compile(r"^-[ \t]+Recorded:[ \t]*(?P<stamp>.+?)[ \t]*$", re.MULTILINE)
_EVIDENCE_EXIT_CODE = re.compile(r"^-[ \t]+Exit code:[ \t]*(?P<code>-?\d+)\b", re.MULTILINE)
_EVIDENCE_OBSERVATION = re.compile(r"^-[ \t]+Observation:[ \t]*(?P<label>passed|FAILED)\b", re.MULTILINE)
_EVIDENCE_FENCE = re.compile(r"^ {0,3}(?:`{3,}|~{3,})", re.MULTILINE)


def _placeable_instant(value: str) -> "datetime | None":
    """One recorded stamp as an instant, or None when it cannot be placed on a timeline.

    `record_evidence` writes a timezone-aware ISO-8601 stamp and nothing else, but the workspace this
    ships for contains two entries carrying a date alone — hand-authored, which the skill forbids and
    which no parser gets to assume away. A stamp with no offset is refused rather than assumed to be
    local time, for two reasons: subtracting a naive datetime from an aware one is a `TypeError` that
    surfaces far from its cause, and inventing an offset would place a task at a confidently wrong
    hour, which is worse than declining to place it at all.
    """
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def parse_evidence_spans(evidence_markdown: str) -> "dict[str, EvidenceSpan]":
    """Reduce `evidence.md` to one span per owner: first and last instant, entries, failures.

    Keyed by whatever the heading names, which is a task id for a task and a closure step otherwise,
    so a caller that only knows about tasks simply finds no entry for `report`. Nothing here rejects
    an unknown owner: this is a reader of a file that is appended to by hand as well as by tool, and
    its job is to report what is there.
    """
    spans: "dict[str, EvidenceSpan]" = {}
    headings = list(_EVIDENCE_ENTRY_HEADING.finditer(evidence_markdown))
    for index, heading in enumerate(headings):
        end = headings[index + 1].start() if index + 1 < len(headings) else len(evidence_markdown)
        body = evidence_markdown[heading.end() : end]
        span = spans.setdefault(heading.group("owner"), EvidenceSpan())
        span.entries += 1
        # An observation is identified before its first fence only: its body is free text and may
        # itself contain a line that looks like an exit code, which must not be counted as one.
        fence = _EVIDENCE_FENCE.search(body)
        observation = _EVIDENCE_OBSERVATION.search(body[: fence.start()] if fence is not None else body)
        if observation is not None:
            span.observations += 1
            if observation.group("label") == "FAILED":
                span.failed += 1
        else:
            exit_code = _EVIDENCE_EXIT_CODE.search(body)
            if exit_code is not None and int(exit_code.group("code")) != 0:
                span.failed += 1
        stamp = _EVIDENCE_RECORDED_STAMP.search(body)
        instant = _placeable_instant(stamp.group("stamp")) if stamp is not None else None
        if instant is None:
            span.unplaceable += 1
            continue
        if span.first is None or instant < span.first:
            span.first = instant
        if span.last is None or instant > span.last:
            span.last = instant
    return spans


def _with_task_stamps(span: EvidenceSpan, task: dict[str, Any]) -> EvidenceSpan:
    """The span a task's own stamps give, over the one its evidence gives.

    `started_at` and `finished_at` are the moments the task actually began and finished; evidence
    stamps only bound the moments its checks ran, which made a task with one recorded command look
    instantaneous. A stamp that cannot be placed (none can pass the validator, but this reads
    arbitrary JSON) is ignored and the evidence span stands.
    """
    started = _placeable_instant(str(task["started_at"])) if _non_empty_string(task.get("started_at")) else None
    finished = _placeable_instant(str(task["finished_at"])) if _non_empty_string(task.get("finished_at")) else None
    if started is None and finished is None:
        return span
    stamped = EvidenceSpan(
        entries=span.entries, failed=span.failed, first=span.first, last=span.last,
        unplaceable=span.unplaceable, observations=span.observations, stamped=True,
    )
    if started is not None:
        stamped.first = started
    if finished is not None:
        stamped.last = finished
    return stamped


def _dependency_levels(dependencies: "dict[str, list[str]]") -> "dict[str, int]":
    """A dependency level per task: 0 with no prerequisite in the plan, else one past the deepest.

    Kahn's algorithm, so the level of every task is decided only by the edges and never by the order
    the tasks happen to appear in the file. A task missing from the result is in a cycle or behind
    one, which the caller reports rather than this raising: an unknown dependency is treated as
    already satisfied for layering, because a plan naming a task that does not exist is a plan whose
    shape is still worth showing next to that fact.
    """
    levels: "dict[str, int]" = {}
    remaining = {task_id: list(deps) for task_id, deps in dependencies.items()}
    while remaining:
        ready = sorted(task_id for task_id, deps in remaining.items() if all(dep not in remaining for dep in deps))
        if not ready:
            break
        for task_id in ready:
            depths = [levels[dep] for dep in remaining.pop(task_id) if dep in levels]
            levels[task_id] = max(depths) + 1 if depths else 0
    return levels


def build_task_graph(state: dict[str, Any], evidence_markdown: str = "") -> TaskGraph:
    """Turn canonical state and its evidence file into one graph both presentations render.

    Order is `(level, id)`, which is a topological order because a dependency's level is always
    strictly lower than its dependent's, and which depends on nothing but the task ids — so the same
    plan renders identically however its tasks are arranged in the file. Tasks the layering could not
    place sort last, where the renderer marks them.
    """
    spans = parse_evidence_spans(evidence_markdown)
    tasks = [task for task in state.get("tasks", []) if isinstance(task, dict)]
    dependencies = {
        str(task.get("id")): [str(dep) for dep in task.get("depends_on") or [] if _non_empty_string(dep)]
        for task in tasks
        if _non_empty_string(task.get("id"))
    }
    levels = _dependency_levels(dependencies)

    nodes = []
    for task in tasks:
        task_id = task.get("id")
        if not _non_empty_string(task_id):
            continue
        declared = dependencies[task_id]
        span = _with_task_stamps(spans.get(task_id, EvidenceSpan()), task)
        effect = task.get("effect") if isinstance(task.get("effect"), dict) else {}
        authorization = task.get("authorization") if isinstance(task.get("authorization"), dict) else {}
        receipts = task.get("receipts")
        nodes.append(
            TaskGraphNode(
                id=task_id,
                name=str(task.get("name") or ""),
                status=str(task.get("status") or ""),
                level=levels.get(task_id, TASK_GRAPH_UNLEVELLED),
                depends_on=declared,
                unknown_depends_on=[dep for dep in declared if dep not in dependencies],
                effect_kind=str(effect.get("kind") or ""),
                authorization_status=str(authorization.get("status") or ""),
                span=span,
                receipts=len(receipts) if isinstance(receipts, list) else 0,
            )
        )

    nodes.sort(key=lambda node: (node.level == TASK_GRAPH_UNLEVELLED, node.level, node.id))
    return TaskGraph(
        project=str(state.get("project") or ""),
        status=str(state.get("status") or ""),
        nodes=nodes,
        cycle_members=sorted(task_id for task_id in dependencies if task_id not in levels),
    )


def _truncate(value: str, width: int) -> str:
    """`value` in at most `width` characters, marking that something was cut."""
    return value if len(value) <= width else value[: width - 3].rstrip() + "..."


def _wrap_dependencies(dependencies: "list[str]", width: int) -> "list[str]":
    """A dependency list as one or more lines no wider than `width`, splitting between ids.

    Returns a single "-" line for a task with no dependencies, so the column is never blank in a way
    a reader could mistake for a continuation line. A single id longer than `width` is left over-wide
    rather than cut: a truncated task id is a wrong task id.
    """
    if not dependencies:
        return ["-"]
    lines = [""]
    for position, dependency in enumerate(dependencies):
        piece = dependency + ("," if position < len(dependencies) - 1 else "")
        if lines[-1] and len(lines[-1]) + len(piece) > width:
            lines.append(piece)
        else:
            lines[-1] += piece
    return lines


def _format_duration(seconds: float) -> str:
    """A span in the coarsest unit that still says something, since these run minutes to days."""
    if seconds < 60:
        return f"{seconds:.0f}s"
    minutes = round(seconds / 60)
    if minutes < 60:
        return f"{minutes}m"
    return f"{minutes // 60}h {minutes % 60:02d}m"


def _render_table(headers: "list[str]", rows: "list[list[str]]", right_aligned: "set[int]") -> "list[str]":
    """Fixed-width columns, two spaces apart, computed from the content they have to hold."""
    widths = [len(header) for header in headers]
    for row in rows:
        for index, cell in enumerate(row):
            widths[index] = max(widths[index], len(cell))
    lines = []
    for row in [headers, *rows]:
        cells = [
            cell.rjust(widths[index]) if index in right_aligned else cell.ljust(widths[index])
            for index, cell in enumerate(row)
        ]
        lines.append(("  " + "  ".join(cells)).rstrip())
    return lines


def render_task_graph(graph: TaskGraph) -> str:
    """The console form: a summary line, a flat topological table, then a warnings block.

    One rendering serves both moments the skill needs it at. Before execution the table describes a
    plan; once anything has run it grows a `Status` column and the summary grows the measured span,
    which is why this takes no mode flag — the state already says which is meaningful.

    The warnings block exists because a column cannot carry urgency. An authorization still `pending`
    on row 12 of 62 is a fact with consequences, and a reader scanning a wide table will miss it;
    naming those tasks again underneath costs three lines and is the whole reason the pre-execution
    summary is worth printing at all.
    """
    executed = graph.executed
    headers = ["#", "ID", "Task", "Lv", "Deps"]
    if executed:
        headers.append("Status")
    headers.extend(["Effect", "Auth"])
    status_column = headers.index("Status") if executed else None
    dependency_column = headers.index("Deps")

    rows: "list[list[str]]" = []
    for position, node in enumerate(graph.nodes, start=1):
        dependency_lines = _wrap_dependencies(node.depends_on, DEPENDENCY_DISPLAY_WIDTH)
        row = [
            str(position),
            node.id,
            _truncate(node.name, TASK_NAME_DISPLAY_WIDTH) or "-",
            "?" if node.level == TASK_GRAPH_UNLEVELLED else str(node.level),
            dependency_lines[0],
        ]
        if status_column is not None:
            row.append(node.status or "-")
        row.extend(
            [
                node.effect_kind or "-",
                "-" if node.authorization_status == "not_required" else node.authorization_status or "-",
            ]
        )
        rows.append(row)
        for continuation in dependency_lines[1:]:
            wrapped = [""] * len(headers)
            wrapped[dependency_column] = continuation
            rows.append(wrapped)

    effects = ", ".join(f"{kind or 'unset'} {count}" for kind, count in sorted(graph.effect_counts().items()))
    summary = [
        f"{graph.project or 'project'} | {graph.status or 'unknown'} | {len(graph.nodes)} tasks | "
        f"{graph.levels} levels | effects: {effects or 'none declared'}"
    ]
    first, last = graph.measured_bounds()
    if first is not None and last is not None:
        started = [node for node in graph.nodes if node.status in {"RUNNING", "DONE"}]
        unmeasured = [node for node in started if not node.span.measured]
        what = "task spans" if any(node.span.stamped for node in graph.nodes) else "verification spans"
        span = f"{what} {first:%Y-%m-%d %H:%M} -> {last:%H:%M} ({_format_duration((last - first).total_seconds())})"
        if unmeasured:
            span += f" | {len(unmeasured)} of {len(started)} started tasks unmeasured"
        summary.append(span)

    lines = [*summary, ""]
    if rows:
        lines.extend(_render_table(headers, rows, right_aligned={0, headers.index("Lv")}))
    else:
        # A header row over nothing reads as a rendering fault rather than as a fact about the
        # project. A plan that does not exist yet is worth saying in words.
        lines.append("No tasks planned yet.")
    lines.extend(_task_graph_warnings(graph))
    # No trailing newline: the caller prints this, and a renderer that supplies its own would put a
    # blank line under every summary.
    return "\n".join(lines)


def _task_graph_warnings(graph: TaskGraph) -> "list[str]":
    """The block under the table: what a reader must not miss, named task by task.

    Authorization is reported even when nothing is outstanding. The absence of a pending
    authorization is a fact worth stating rather than a silence to interpret, and a reader who has
    learned that this block always speaks about authorization can trust it when it says nothing is
    waiting.
    """
    lines = []
    outstanding = [node for node in graph.nodes if node.needs_authorization]
    if outstanding:
        lines.extend(["", f"Authorization outstanding for {len(outstanding)} of {len(graph.nodes)} tasks:"])
        lines.extend(
            f"  {node.id}  authorization {node.authorization_status}, {node.effect_kind or 'unset'} effect: {node.name}"
            for node in outstanding
        )
    else:
        lines.extend(["", "Authorization: nothing outstanding."])

    failed = [node for node in graph.nodes if node.span.failed]
    if failed:
        mixed = any(node.span.observations for node in failed)
        lines.extend(["", "Non-zero exit codes or failed observations recorded:" if mixed else "Non-zero exit codes recorded:"])
        lines.extend(
            f"  {node.id}  {node.span.failed} of {node.span.entries} recorded "
            f"{'checks' if node.span.observations else 'commands'} failed"
            for node in failed
        )

    unplaceable = [node for node in graph.nodes if node.span.unplaceable]
    if unplaceable:
        lines.extend(["", "Evidence entries that could not be placed on a timeline:"])
        lines.extend(
            f"  {node.id}  {node.span.unplaceable} of {node.span.entries} entries carry no timezone-aware stamp"
            for node in unplaceable
        )

    unknown = [node for node in graph.nodes if node.unknown_depends_on]
    if unknown:
        lines.extend(["", "Dependencies naming tasks that are not in the plan:"])
        lines.extend(f"  {node.id}  depends on {', '.join(node.unknown_depends_on)}" for node in unknown)

    if graph.cycle_members:
        lines.extend(
            [
                "",
                f"Not levelled, so inside a dependency cycle or behind one: {', '.join(graph.cycle_members)}",
            ]
        )
    return lines


def project_task_graph(project_dir: Path) -> TaskGraph:
    """The task graph of a project on disk. Reads two files and writes nothing.

    A missing `evidence.md` is not an error. The pre-execution summary exists precisely for the
    moment before anything has run, and a plan with no evidence renders every task as unmeasured,
    which is the truth about it.

    Refused for anything before schema v3, because the columns a reader would trust — effect kind,
    authorization status, dependency level — were introduced in v3 and remain present in v4. A v2
    project would render a table of `unset` and look like a finding rather than a schema mismatch.
    """
    directory = project_dir.resolve()
    if not directory.is_dir():
        raise WorkspaceError(f"project directory does not exist: {directory}")
    state = load_json(directory / "project.json")
    version = state.get("schema_version")
    if version not in (3, 4):
        raise WorkspaceError(
            f"{directory} is schema v{version!r}, and the task graph needs v3 or v4 fields; "
            "migrate it first with `research-project migrate`"
        )
    evidence_path = directory / "evidence.md"
    evidence = read_text(evidence_path) if evidence_path.exists() else ""
    return build_task_graph(state, evidence)


def rebuild_index(workspace_root: Path, *, lock_timeout: float = 5.0) -> Path:
    # Filesystem failures are normalised here rather than at the call sites, because the CLIs
    # translate WorkspaceError alone and this is both the step every commit ends with and the
    # command the post-commit error tells the operator to run. A read-only workspace root fails in
    # the lock's own mkdir, before any write, so the whole body is covered, not just the write.
    try:
        workspace_root = workspace_root.resolve()
        index_path = workspace_root / "INDEX.md"
        workspace_root.mkdir(parents=True, exist_ok=True)
        with DirectoryLock(workspace_root / ".index.lock", timeout=lock_timeout):
            # Every derived file is regenerated in full under the one lock. Rendering inside the
            # `with` rather than before it is what makes a concurrent rebuild harmless: the loser
            # reads a filesystem that already holds the winner's work and writes a superset of it.
            # `MEMORY.md` and `POSTMORTEMS.md` ride along here because they derive from the same
            # directory scan, and because a commit already ends by rebuilding, so memory stays
            # current for free.
            atomic_write_text(index_path, render_index(workspace_root))
            if (workspace_root / "retro").is_dir():
                # Function-local: workspace_retro imports this module at top level.
                from workspace_retro import RETRO_INDEX_FILENAME, render_retro_index

                atomic_write_text(workspace_root / RETRO_INDEX_FILENAME, render_retro_index(workspace_root))
            if (workspace_root / MEMORY_DIRECTORY).is_dir() or memory_index_path(workspace_root).is_file():
                atomic_write_text(memory_index_path(workspace_root), render_memory_index(workspace_root))
                # Written whenever `MEMORY.md` is, so the pointer in it never names a missing file.
                # An empty render still lands: a root that had post-mortems and lost them should end
                # up with an empty list rather than a stale one.
                atomic_write_text(
                    postmortem_index_path(workspace_root), render_postmortem_index(workspace_root)
                )
        return index_path
    except OSError as error:
        raise WorkspaceError(f"cannot rebuild {workspace_root / 'INDEX.md'}: {error}") from error


def render_views(workspace_root: Path) -> dict[str, str]:
    """The derived views as text, keyed by file name. Reads only; deterministic, no clock."""
    from workspace_retro import RETRO_DIRECTORY, RETRO_INDEX_FILENAME, render_retro_index

    workspace_root = workspace_root.resolve()
    views = {"INDEX.md": render_index(workspace_root)}
    if (workspace_root / MEMORY_DIRECTORY).is_dir() or memory_index_path(workspace_root).is_file():
        views[memory_index_path(workspace_root).name] = render_memory_index(workspace_root)
        views[postmortem_index_path(workspace_root).name] = render_postmortem_index(workspace_root)
    if (workspace_root / RETRO_DIRECTORY).is_dir():
        views[RETRO_INDEX_FILENAME] = render_retro_index(workspace_root)
    return views


@dataclass(frozen=True)
class EnsureResult:
    written: tuple[Path, ...]
    ok: bool


STALE_TEMP_SECONDS = 600


def _sweep_stale_temporaries(workspace_root: Path, names: "Sequence[str]") -> None:
    cutoff = time.time() - STALE_TEMP_SECONDS
    try:
        for name in names:
            for stale in workspace_root.glob(f".{name}.*.tmp"):
                try:
                    if stale.is_file() and stale.stat().st_mtime < cutoff:
                        stale.unlink()
                except OSError:
                    continue
    except OSError:
        return


def _read_bytes_or_none(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except OSError:
        return None


def ensure_views(workspace_root: Path, *, lock_timeout: float = 5.0) -> EnsureResult:
    """Repair missing or stale views under the index lock; never raise for a filesystem failure."""
    workspace_root = workspace_root.resolve()
    try:
        views = render_views(workspace_root)
    except WorkspaceError:
        return EnsureResult((), False)
    paths = {name: workspace_root / name for name in views}
    before = {name: _read_bytes_or_none(path) for name, path in paths.items()}
    expected = {name: text.encode("utf-8") for name, text in views.items()}
    names = tuple(views)
    if before == expected:
        _sweep_stale_temporaries(workspace_root, names)
        return EnsureResult((), True)
    ok = True
    try:
        rebuild_index(workspace_root, lock_timeout=lock_timeout)
    except WorkspaceError:
        ok = False
    written = tuple(
        path for name, path in paths.items() if _read_bytes_or_none(path) != before[name]
    )
    _sweep_stale_temporaries(workspace_root, names)
    return EnsureResult(written, ok)


def ensure_project_views(project_dir: Path) -> EnsureResult | None:
    """Repair the views of the workspace holding `project_dir`, when that is a workspace root.

    Used by the read paths (`context`, `workflow resume`); a project outside any root is left alone
    and a failed repair is not an error there, because the views are derived.
    """
    root = project_dir.resolve().parent
    return ensure_views(root) if _is_workspace_root(root) else None


def _task_index(state: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Index a state's tasks by id, skipping anything that is not a task with a usable id.

    `candidate` reaches check_state_transition *before* validate_v3_state has vetted it, so its
    task ids are arbitrary JSON. Keying a dict on them directly crashed on an unhashable id
    (`"id": []` raised TypeError), and the CLIs only translate WorkspaceError — so the user saw
    a traceback instead of a validation error. A task with no usable id has no counterpart to
    compare against anyway; skip it here and let validation report the real problem.
    """
    tasks = state.get("tasks")
    if not isinstance(tasks, list):
        return {}
    return {task["id"]: task for task in tasks if isinstance(task, dict) and _non_empty_string(task.get("id"))}


def _running_tasks_before(previous: dict[str, Any]) -> tuple[bool, list[str]]:
    """Whether a task was RUNNING before this commit, and the usable ids among those tasks.

    `check_state_transition` runs before validation, so it tolerates arbitrary JSON: a task list
    that is not a list holds no running task, and a running task whose id is unusable still gates
    the direct `TODO -> DONE` move even though the message cannot name it.
    """
    tasks = previous.get("tasks")
    if not isinstance(tasks, list):
        return False, []
    running = [task for task in tasks if isinstance(task, dict) and task.get("status") == "RUNNING"]
    ids = sorted(task["id"] for task in running if _non_empty_string(task.get("id")))
    return bool(running), ids


def check_state_transition(previous: dict[str, Any], candidate: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    previous_status = previous.get("status")
    candidate_status = candidate.get("status")
    if (
        isinstance(previous_status, str)
        and previous_status in PROJECT_TRANSITIONS
        and not _enum_string(candidate_status, PROJECT_TRANSITIONS[previous_status])
    ):
        errors.append(f"invalid project transition: {previous_status} -> {candidate_status}")
    previous_tasks = _task_index(previous)
    candidate_tasks = _task_index(candidate)
    removed = sorted(task_id for task_id in previous_tasks if task_id not in candidate_tasks)
    if removed:
        errors.append(f"tasks cannot be removed: {', '.join(removed)}")
    running_before, running_ids = _running_tasks_before(previous)
    for task_id, old_task in previous_tasks.items():
        new_task = candidate_tasks.get(task_id)
        if new_task is None:
            continue
        old_status = old_task.get("status")
        new_status = new_task.get("status")
        if old_status == "TODO" and new_status == "DONE" and running_before:
            named = f"; running: {', '.join(running_ids)}" if running_ids else ""
            errors.append(f"task {task_id}: direct TODO -> DONE needs no task RUNNING before the commit{named}")
        elif (
            isinstance(old_status, str)
            and old_status in TASK_TRANSITIONS
            and not _enum_string(new_status, TASK_TRANSITIONS[old_status])
        ):
            errors.append(f"task {task_id}: invalid transition {old_status} -> {new_status}")
        if task_durable_enabled(candidate):
            for name in TASK_DURABLE_FIELDS:
                before_value, after_value = old_task.get(name), new_task.get(name)
                if type(before_value) is int and type(after_value) is int and after_value < before_value:
                    errors.append(f"task {task_id}: {name} cannot decrease ({before_value} -> {after_value})")
        if isinstance(old_status, str) and old_status in TERMINAL_TASK_STATUSES and old_task != new_task:
            errors.append(f"task {task_id}: terminal task history is immutable; append a correction task instead")
        else:
            errors.extend(_gated_field_errors(task_id, old_task, new_task, candidate))
    return errors


GATED_TASK_FIELDS = ("outputs", "effect")


def _has_started(old_task: dict[str, Any], candidate: dict[str, Any]) -> bool:
    """Whether `old_task` has ever been RUNNING, as far as the project state can say.

    A task that is not TODO or BLOCKED is or was running. `started_at`, stamped on a first start and kept when the
    task goes back to TODO or BLOCKED, is the durable mark. Where the project stamps nothing, a BLOCKED task may
    have run, so it counts as started; a TODO one has not.
    """
    status = old_task.get("status")
    if "started_at" in old_task:
        return True
    if status == "BLOCKED":
        return not task_stamps_enabled(candidate)
    return status != "TODO"


def _gated_field_errors(
    task_id: str, old_task: dict[str, Any], new_task: dict[str, Any], candidate: dict[str, Any]
) -> list[str]:
    """In a gated project, a task that has ever been RUNNING keeps its outputs and effect."""
    gates = candidate.get("gates")
    if not (isinstance(gates, dict) and gates.get("enabled") is True) or not _has_started(old_task, candidate):
        return []
    return [
        f"task {task_id}: {name} cannot change once the task has started ({old_task.get('status')}); the gates judge "
        "a task by what it writes, so a change of outputs or effect would move it out of their reach. If the plan "
        "changed, skip the task and add a new one"
        for name in GATED_TASK_FIELDS
        if old_task.get(name) != new_task.get(name)
    ]


def _done_task_ids(state: dict[str, Any]) -> set[str]:
    """IDs of tasks already DONE in `state`, tolerating malformed entries."""
    tasks = state.get("tasks")
    if not isinstance(tasks, list):
        return set()
    return {
        task["id"]
        for task in tasks
        if isinstance(task, dict) and task.get("status") == "DONE" and _non_empty_string(task.get("id"))
    }


SCHEMA_V3_REQUIRED = "transactional commits require schema v3; migrate the project first"
SCHEMA_UNSUPPORTED = f"project uses an unsupported schema version ({NEWER_PLUGIN_HINT})"
READER_ONLY_REFUSAL = (
    "this installation can read v4 projects but has no executor; "
    "mutating commands are refused while execution.attempts is non-empty or coordinator_run is set"
)
IMMUTABLE_PROJECT_FIELDS = ("schema_version", "project", "created")
_ABSENT = object()


def _revision_conflicts(current: dict[str, Any], candidate: dict[str, Any], expected_revision: int) -> "list[str]":
    """Every way `expected_revision` disagrees with the project or the candidate."""
    conflicts: list[str] = []
    if current.get("revision") != expected_revision:
        conflicts.append(
            f"revision conflict: expected {expected_revision}, found {current.get('revision')}; reload and reconcile"
        )
    if candidate.get("revision") != expected_revision:
        conflicts.append(
            f"candidate was built from revision {candidate.get('revision')}, expected {expected_revision}; "
            "reload and reconcile"
        )
    return conflicts


# Fields only a named journaled action may change. The exemption comes from the action name stored in
# the journal record, never from request data, so preflight, commit and replay agree.
GUARDED_PROJECT_FIELDS = (
    "policy_version", "delivery_target", "gates", *SETTINGS_FIELDS, *MODE_PROJECT_FIELDS, *LIGHTWEIGHT_PROJECT_FIELDS,
)
GUARDED_WRITERS: "dict[str, set[str]]" = {
    "settings": set(SETTINGS_FIELDS) | {"mode_counters", "opt_in"},
    "decide": {"automated_decisions"},
    "maintenance": {"mode_counters"},
    "confirm": {"delivery_target"},
    "retarget": {"delivery_target"},
    "migrate_policy": {"policy_version", "delivery_target"},
    "migrate_policy_seven": {"policy_version", "options", "mode_counters"},
    "gates": {"gates"},
    "dangerous": {"dangerous_actions"},
}


def _immutable_field_changes(
    current: dict[str, Any], candidate: dict[str, Any], action: "str | None" = None
) -> "list[str]":
    """Identity and guarded fields the candidate would rewrite, in declaration order."""
    allowed = set(GUARDED_WRITERS.get(action or "", set()))
    if action == "confirm" and "delivery_target" in current:
        allowed.discard("delivery_target")  # a confirmation only sets the target from absent
    changes = [
        f"candidate cannot change immutable field: {immutable}"
        for immutable in IMMUTABLE_PROJECT_FIELDS
        if candidate.get(immutable) != current.get(immutable)
    ]
    changes.extend(
        f"candidate cannot change guarded field: {guarded}"
        for guarded in GUARDED_PROJECT_FIELDS
        if guarded not in allowed and candidate.get(guarded, _ABSENT) != current.get(guarded, _ABSENT)
    )
    return changes


def check_candidate(
    project_dir: Path,
    candidate_path: Path,
    *,
    expected_revision: "int | None" = None,
) -> ValidationReport:
    """Report everything a commit of `candidate_path` would object to, without committing it.

    `commit_candidate` raises on the first problem, which is correct for a transaction and
    expensive for a coordinator assembling a candidate by hand: a stale revision hides the
    transition error behind it, which hides the validation errors behind that, so one candidate
    costs three round trips to fix. This runs the same four checks and returns all their findings
    together.

    It deliberately takes no lock and writes nothing, so it is safe to run while another process
    holds the lock, and `revision` is exactly where it was afterwards. The revision it simulates
    is the one a commit would write, so a candidate this reports clean is a candidate that commits.
    """
    project_dir = project_dir.resolve()
    candidate = load_json(candidate_path.resolve())
    return check_state_candidate(project_dir, candidate, expected_revision=expected_revision)


def transition_gate_errors(
    project_dir: Path, previous: dict[str, Any], candidate: dict[str, Any],
    action: "str | None" = None,
) -> tuple[list[str], list[str]]:
    """The design gate, the MR gate and the mode gate, as (errors, warnings).

    The one place the three call sites list them. `action` is the journaled action name, never request data.
    """
    import workspace_durability
    from workspace_delivery import mr_gate_errors
    from workspace_durability import mode_gate_errors
    from workspace_goldfish import design_gate_errors

    errors, warnings = mr_gate_errors(project_dir, previous, candidate)
    errors = design_gate_errors(project_dir, previous, candidate) + errors
    errors += workspace_durability.decision_mode_gate_errors(project_dir, previous, candidate, action)
    return errors + mode_gate_errors(project_dir, previous, candidate, action) + _gate_profile_errors(
        project_dir, previous, candidate
    ) + _done_gate_errors(project_dir, previous, candidate), warnings


def _done_gate_errors(project_dir: Path, previous: dict[str, Any], candidate: dict[str, Any]) -> list[str]:
    """The full-run rule of a project that becomes DONE in `candidate` (policy 7 or later; the rule lives in
    the gates)."""
    import workspace_gates

    if not isinstance(candidate, dict) or candidate.get("status") != "DONE" or previous.get("status") == "DONE":
        return []
    return workspace_gates.full_run_errors(project_dir, candidate)


def _gate_profile_errors(project_dir: Path, previous: dict[str, Any], candidate: dict[str, Any]) -> list[str]:
    """The gate profile's refusal of every code task that becomes DONE in `candidate`, whichever path commits it.

    `task finish`, `update`, `reconcile`, `correct` and a backfill all reach this check, so none can skip the gate
    runner. Only a project whose `gates.enabled` is true is judged, and only a task that was not DONE before. A task
    is judged when it was a code task before or is one in `candidate`.
    """
    gates = candidate.get("gates") if isinstance(candidate, dict) else None
    tasks = candidate.get("tasks") if isinstance(candidate, dict) else None
    if not isinstance(gates, dict) or gates.get("enabled") is not True or not isinstance(tasks, list):
        return []
    shape = ValidationReport()
    _validate_gates(gates, shape)
    if shape.errors:
        return []  # a malformed object is reported by the validator, which runs after this check
    from workspace_gates import gate_findings

    stored = previous.get("tasks") if isinstance(previous, dict) else None
    before = {
        task["id"]: task for task in (stored if isinstance(stored, list) else [])
        if isinstance(task, dict) and isinstance(task.get("id"), str)
    }
    errors: list[str] = []
    named_roots = recorded_root_paths(candidate)
    before_roots = recorded_root_paths(previous)
    for task in tasks:
        if not isinstance(task, dict) or not isinstance(task.get("id"), str) or task.get("status") != "DONE":
            continue
        old = before.get(task["id"], {})
        if old.get("status") != "DONE":
            # A task that was a code task before is judged even when this patch rewrote its outputs or effect.
            # Each state is classified from its own names: the previous one may have recorded fewer.
            judged = (
                task
                if is_code_task(task, named_roots=named_roots) or not is_code_task(old, named_roots=before_roots)
                else {**old, "status": "DONE"}
            )
            errors.extend(f"task {task['id']}: {finding}" for finding in gate_findings(project_dir, candidate, judged))
    return errors


def check_state_candidate(
    project_dir: Path, candidate: dict[str, Any], *, expected_revision: int | None = None,
    check_files: bool = True, action: "str | None" = None,
) -> ValidationReport:
    """Validate an in-memory candidate using the same preview guards."""
    current = load_json(project_dir / "project.json")
    report = ValidationReport()
    schema_version = current.get("schema_version")
    if schema_version not in (3, 4):
        report.errors.append(SCHEMA_UNSUPPORTED)
        return report
    if schema_version == 4:
        curr_exec = current.get("execution")
        if not isinstance(curr_exec, dict):
            curr_exec = {}
        if curr_exec.get("attempts") or curr_exec.get("coordinator_run") is not None:
            report.errors.append(READER_ONLY_REFUSAL)
            return report
    if expected_revision is None:
        # Defaulting is for the dry run only: a real commit must state the revision it read, since
        # that claim is what makes the transaction detect a concurrent write.
        current_revision = current.get("revision")
        if not isinstance(current_revision, int) or isinstance(current_revision, bool) or current_revision < 0:
            report.errors.append(f"project.json holds an unusable revision: {current_revision!r}")
            return report
        expected_revision = current_revision
    report.errors.extend(_revision_conflicts(current, candidate, expected_revision))
    report.errors.extend(_immutable_field_changes(current, candidate, action))
    report.errors.extend(check_state_transition(current, candidate))
    if check_files:
        report.errors.extend(alignment_gate_errors(project_dir, current, candidate))
        from workspace_evidence import newly_terminal_task_errors

        gate_errors, gate_warnings = transition_gate_errors(project_dir, current, candidate, action)
        report.errors.extend(gate_errors)
        report.warnings.extend(gate_warnings)

        accept_errors, accept_warnings = newly_terminal_task_errors(project_dir, current, candidate)
        report.errors.extend(accept_errors)
        report.warnings.extend(accept_warnings)
    simulated = copy.deepcopy(candidate)
    simulated["revision"] = expected_revision + 1
    simulated["updated"] = now_iso()
    validator = validate_v4_state if schema_version == 4 else validate_v3_state
    report.extend(
        validator(
            simulated,
            project_dir,
            close=simulated.get("status") == "DONE",
            check_files=check_files,
            already_done=_done_task_ids(current),
            worktree_closure=current.get("status") != "DONE",
        )
    )
    return report


def commit_candidate(
    project_dir: Path,
    candidate_path: Path,
    *,
    expected_revision: int,
    lock_timeout: float = 5.0,
) -> dict[str, Any]:
    project_dir = project_dir.resolve()
    candidate = load_json(candidate_path.resolve())
    return commit_state(
        project_dir,
        candidate,
        expected_revision=expected_revision,
        lock_timeout=lock_timeout,
    )


def commit_state(
    project_dir: Path,
    candidate_state: dict[str, Any],
    *,
    expected_revision: int,
    lock_timeout: float = 5.0,
    locked_guard: "Callable[[dict[str, Any]], None] | None" = None,
    warnings: list[str] | None = None,
) -> dict[str, Any]:
    """Commit an in-memory candidate through the canonical guarded transaction.

    `warnings`, when given, receives the gate warnings of the commit (Git unavailable while judging).
    """
    project_dir = project_dir.resolve()
    candidate = copy.deepcopy(candidate_state)
    with DirectoryLock(project_dir / ".project.lock", timeout=lock_timeout):
        candidate = _commit_state_locked(project_dir, candidate, expected_revision, locked_guard, warnings)
    # The commit already landed; a failed index rebuild must not read as a failed commit, or the
    # retry reloads and reports a revision conflict against the write that actually succeeded.
    _rebuild_index_after_commit(project_dir.parent, f"revision {candidate['revision']} is committed", lock_timeout)
    return candidate


def tag_project(
    project_dir: Path,
    action: str,
    tags: "list[str]",
    *,
    expected_revision: int,
    lock_timeout: float = 5.0,
) -> "dict[str, Any]":
    """Add or remove tags through the guarded commit path. Every refusal starts with `tag refused:`.

    The candidate carries the whole new list, and `commit_state` takes a whole state: nothing is merged,
    and `tags` is in no update whitelist, so this is the only way to change tags after creation. The
    commit path adds its own refusals (a set `coordinator_run`, a non-empty `attempts`, a stale revision).
    """
    try:
        project_dir = project_dir.resolve()
        if action not in ("add", "remove"):
            raise WorkspaceError(f"unknown tag action {action!r}; use add or remove")
        state = load_json(project_dir / "project.json")
        if state.get("schema_version") != 4:
            raise WorkspaceError(
                f"only schema v4 projects take tags; run `research-project migrate {project_dir}` first"
            )
        if "tags" in state and not _valid_tag_list(state["tags"]):
            raise WorkspaceError("the stored tags field in project.json is malformed; fix it by hand first")
        current = tags_of(state)
        given = normalize_tags(tags)
        if not given:
            raise WorkspaceError("name at least one tag")
        if action == "add":
            repeated = [tag for tag in given if tag in current]
            if repeated:
                raise WorkspaceError(f"already tagged {', '.join(repeated)}")
            updated = normalize_tags(current + given)
        else:
            missing = [tag for tag in given if tag not in current]
            if missing:
                raise WorkspaceError(f"not tagged {', '.join(missing)}")
            updated = [tag for tag in current if tag not in given]
            if not updated:
                raise WorkspaceError("a project keeps at least 1 tag")
        candidate = copy.deepcopy(state)
        candidate["tags"] = updated
        return commit_state(project_dir, candidate, expected_revision=expected_revision, lock_timeout=lock_timeout)
    except WorkspaceConflict as error:
        raise WorkspaceConflict(f"tag refused: {error}") from error
    except WorkspaceError as error:
        message = str(error)
        if message == READER_ONLY_REFUSAL:
            message += "; the project records legacy executor ownership: resolve it first (references/legacy-executor.md)"
        raise WorkspaceError(f"tag refused: {message}") from error
    except OSError as error:
        raise WorkspaceError(f"tag refused: {error}") from error


def _reference_transition_errors(project_dir: Path, current: dict[str, Any], candidate: dict[str, Any]) -> list[str]:
    """Reference errors of the tasks a commit adds, whose references it changes or that it starts (policy 5).

    A stale reference in an untouched task never blocks an unrelated commit; `validate` scans them all.
    """
    if not task_packets_enabled(candidate) or not isinstance(candidate.get("tasks"), list):
        return []
    before = {
        task["id"]: task for task in current.get("tasks", []) if isinstance(task, dict) and "id" in task
    }
    changed = [
        task["id"] for task in candidate["tasks"]
        if isinstance(task, dict) and isinstance(task.get("id"), str) and (
            task["id"] not in before
            or any(before[task["id"]].get(key) != task.get(key) for key in TASK_PACKET_FIELDS)
            or (task.get("status") == "RUNNING" and before[task["id"]].get("status") != "RUNNING")
        )
    ]
    if not changed:
        return []
    from workspace_packets import reference_errors  # function-local: that module imports this one

    return reference_errors(project_dir, candidate, changed)


def _commit_state_locked(
    project_dir: Path, candidate: dict[str, Any], expected_revision: int,
    locked_guard: Callable[[dict[str, Any]], None] | None = None,
    warnings: list[str] | None = None,
    action: "str | None" = None,
) -> dict[str, Any]:
    """Commit under an already-held project lock; the caller rebuilds indexes afterward."""
    current = load_json(project_dir / "project.json")
    schema_version = current.get("schema_version")
    if schema_version not in (3, 4):
        raise WorkspaceError(SCHEMA_UNSUPPORTED)
    if schema_version == 4:
        curr_exec = current.get("execution")
        if not isinstance(curr_exec, dict):
            curr_exec = {}
        if curr_exec.get("attempts") or curr_exec.get("coordinator_run") is not None:
            raise WorkspaceError(READER_ONLY_REFUSAL)
    conflicts = _revision_conflicts(current, candidate, expected_revision)
    if conflicts:
        raise WorkspaceConflict(conflicts[0])
    if locked_guard is not None:
        locked_guard(current)
    immutable_changes = _immutable_field_changes(current, candidate, action)
    if immutable_changes:
        raise WorkspaceError(immutable_changes[0])
    transition_errors = check_state_transition(current, candidate) + alignment_gate_errors(project_dir, current, candidate)
    from workspace_evidence import newly_terminal_task_errors

    gate_errors, gate_warnings = transition_gate_errors(project_dir, current, candidate, action)
    transition_errors += gate_errors
    if warnings is not None:
        warnings.extend(gate_warnings)

    transition_errors += newly_terminal_task_errors(project_dir, current, candidate)[0]
    transition_errors += _reference_transition_errors(project_dir, current, candidate)
    if transition_errors:
        raise WorkspaceError("; ".join(transition_errors))
    candidate["revision"] = expected_revision + 1
    candidate["updated"] = now_iso()
    validator = validate_v4_state if schema_version == 4 else validate_v3_state
    report = validator(
        candidate,
        project_dir,
        close=candidate.get("status") == "DONE",
        check_files=True,
        already_done=_done_task_ids(current),
        worktree_closure=current.get("status") != "DONE",
    )
    if report.errors:
        raise WorkspaceError("candidate validation failed:\n- " + "\n- ".join(report.errors))
    atomic_write_json(project_dir / "project.json", candidate)
    return candidate


def allocate_project(
    workspace_root: Path,
    *,
    title: str,
    working_directory: Path,
    lock_timeout: float = 5.0,
    create_root: bool = False,
    briefing: "bool | str" = False,
    acknowledged_duplicates: "list[str] | None" = None,
    tags: "list[str] | None" = None,
    predecessor: "str | None" = None,
    history_entries: "list[str] | None" = None,
) -> Path:
    """Create a project directory and return it. `project.json` is written last.

    `briefing` is False for none, True for the empty skeleton, or the text to write as `briefing.md`.
    `history_entries` is markdown appended to the new `spec.md` decision history after the usual bullets.
    """
    workspace_root = workspace_root.expanduser()
    # The stored title is stripped (below), so the rule applies to the stripped text: a trailing newline is
    # removed here, while `update` and the validators refuse one in a stored title.
    title_problem = validate_title(title.strip() if isinstance(title, str) else title)
    if title_problem:
        raise WorkspaceError(title_problem)
    # Before any directory exists: a bad tag leaves nothing behind. None records no `tags` field at all.
    stored_tags = None if tags is None else normalize_tags(tags)
    working_directory = working_directory.resolve()
    if not working_directory.is_dir():
        raise WorkspaceError(f"working directory does not exist: {working_directory}")
    # Creating the root on demand is how a typo, or a guess, silently becomes a second workspace
    # holding a divergent copy of a project that already exists elsewhere.
    if workspace_root.exists() and not workspace_root.is_dir():
        raise WorkspaceError(f"workspace root is not a directory: {workspace_root}")
    if not workspace_root.exists():
        if not create_root:
            raise WorkspaceError(
                f"workspace root does not exist: {workspace_root}; pass --create-root to create it, "
                "or point at the existing workspace"
            )
        workspace_root.mkdir(parents=True, exist_ok=True)
    workspace_root = workspace_root.resolve()
    date_prefix = datetime.now().astimezone().date().isoformat()
    sequence = 1
    while True:
        candidate_id = f"{date_prefix}-{sequence:03d}"
        if not is_canonical_project_id(candidate_id):
            raise WorkspaceError(f"refusing to create a non-canonical project ID: {candidate_id}")
        project_dir = workspace_root / candidate_id
        try:
            project_dir.mkdir()
            break
        except FileExistsError:
            sequence += 1
    try:
        timestamp = now_iso()
        state = {
            "schema_version": 4,
            "project": project_dir.name,
            "title": title.strip(),
            "status": "ALIGNING",
            "created": timestamp,
            "updated": timestamp,
            "working_directory": str(working_directory),
            "revision": 0,
            "current_tasks": [],
            "review": {"cycle": 0, "required": False, "status": "not_required", "evidence": []},
            "cancellation_reason": None,
            "tasks": [],
            "execution": {
                "protocol_version": 1,
                "coordinator_run": None,
                "ownership_generation": 0,
                "attempts": {},
            },
        }
        if NEW_PROJECT_POLICY is not None:
            state["policy_version"] = NEW_PROJECT_POLICY
        if NEW_PROJECT_GATES:
            state["gates"] = {"enabled": True, "commands": [], "approval": None, "waiver": None}
        if stored_tags is not None:
            state["tags"] = stored_tags
        if predecessor is not None:
            state["predecessor"] = predecessor
        # project.json is the commit point: write the skeleton first so an interrupted init leaves
        # an inert directory that detect_schema does not recognise and render_index skips, rather
        # than a project that reports schema v4 while missing the files v4 requires.
        history = "- Project initialized; requirements pending alignment.\n"
        if acknowledged_duplicates:
            history += (
                "- The user acknowledged these live projects as possible duplicates at init: "
                + ", ".join(acknowledged_duplicates) + ".\n"
            )
        for entry in history_entries or []:
            history += f"\n{entry.rstrip(chr(10))}\n"
        atomic_write_text(
            project_dir / "spec.md",
            f"# {title.strip()}\n\n## Current specification\n\nAlignment in progress.\n\n## Decision history\n\n{history}",
        )
        if isinstance(briefing, str):
            atomic_write_text(project_dir / "briefing.md", briefing)
        elif briefing:
            atomic_write_text(project_dir / "briefing.md", _briefing_skeleton(title.strip()))
        atomic_write_text(project_dir / "evidence.md", f"# Evidence\n\n{EVIDENCE_PLACEHOLDER}")
        atomic_write_text(project_dir / MEMORY_STAGING_FILENAME, MEMORY_STAGING_SKELETON)
        # The flat cross-project `reflection.md` is no longer scaffolded. It is what the memory layer
        # replaces: one always-read file that grew to 61 KB while its guardrail, which counted
        # entries, still reported it clean. Existing ones stay valid and warn that they are legacy.
        # Only the directory is created here. `MEMORY.md` is derived, and the index rebuild that
        # ends this function generates it as soon as `memory/` exists — so writing it here too would
        # be a second writer of a generated file, which is how INDEX.md drift used to happen.
        (workspace_root / MEMORY_DIRECTORY).mkdir(exist_ok=True)
        report = validate_v4_state(state, project_dir, close=False, check_files=True)
        if report.errors:
            raise WorkspaceError("fresh v4 state validation failed:\n- " + "\n- ".join(report.errors))
        atomic_write_json(project_dir / "project.json", state)
        _rebuild_index_after_commit(workspace_root, f"project {project_dir} is initialized", lock_timeout)
    except BaseException:
        # The newly allocated directory is private to this failed initialization. Leave it intact
        # for inspection instead of performing a potentially broad cleanup.
        raise
    return project_dir


def _reference_from_v2(
    value: str,
    project_dir: Path,
    working_directory: Path,
    *,
    evidence: bool,
) -> dict[str, Any]:
    path_value, _separator, anchor = value.partition("#") if evidence else (value, "", "")
    result: dict[str, Any]
    if is_external_reference(value):
        result = {"root": "external", "path": value}
    else:
        old_path = Path(path_value).expanduser()
        if old_path.is_absolute():
            resolved = old_path.resolve()
            try:
                relative = resolved.relative_to(project_dir.resolve())
                result = {"root": "workspace", "path": str(relative)}
            except ValueError:
                try:
                    relative = resolved.relative_to(working_directory.resolve())
                    result = {"root": "target", "path": str(relative)}
                except ValueError as error:
                    raise WorkspaceError(
                        f"cannot migrate output outside workspace and target roots: {value}"
                    ) from error
        else:
            workspace_candidate = project_dir / old_path
            target_candidate = working_directory / old_path
            if project_dir.resolve() == working_directory.resolve() or (
                workspace_candidate.exists() and not target_candidate.exists()
            ):
                root = "workspace"
            elif target_candidate.exists() and not workspace_candidate.exists():
                root = "target"
            elif workspace_candidate.exists() and target_candidate.exists():
                raise WorkspaceError(f"ambiguous v2 reference exists under both roots: {value}")
            elif path_value.startswith(("artifacts/", "tasks/", "reviews/")) or path_value in {
                "spec.md",
                "evidence.md",
                "reflection.md",
            }:
                root = "workspace"
            else:
                root = "target"
            result = {"root": root, "path": path_value}
    if evidence:
        result["anchor"] = anchor or None
    else:
        result["required"] = True
    return result


def migrate_v2_state(state: dict[str, Any], project_dir: Path) -> dict[str, Any]:
    working_directory = Path(state.get("working_directory", project_dir)).expanduser().resolve()
    migrated_tasks: list[dict[str, Any]] = []
    reconciled_running: list[Any] = []
    for task in state.get("tasks", []):
        if not isinstance(task, dict):
            raise WorkspaceError("cannot migrate non-object task")
        external = task.get("external_effect") is True
        # v2's `authorization: "explicit"` was a single coarse marker; v3 authorization is
        # per-action, carrying a scope, a source and a timestamp. Replaying that marker onto a
        # task whose external effect has NOT run yet would hand it pre-granted, action-shaped
        # consent for something nobody approved in v3 terms — and v3 validation would report no
        # problem at all. SKILL.md commits a task to RUNNING *before* performing its action, so
        # RUNNING says nothing about whether the effect happened; only DONE does, and v2 already
        # refused to call a task DONE without the marker. A RUNNING external task therefore parks
        # as BLOCKED for reconciliation: that avoids both fabricating consent and — because v3
        # requires explicit authorization on RUNNING tasks — making a valid v2 project
        # unmigratable, which is what leaving it RUNNING with `pending` would do.
        legacy_marker = task.get("authorization") == "explicit"
        completed = task.get("status") == "DONE"
        if not external:
            authorization_status = "not_required"
        elif legacy_marker and completed:
            authorization_status = "explicit"
        else:
            authorization_status = "pending"
        task_status = task.get("status")
        if external and task_status == "RUNNING":
            task_status = "BLOCKED"
            block_reason = (
                "Migrated from schema v2 while RUNNING: v2 recorded no per-action authorization, so "
                "confirm whether the external effect already ran, then re-authorize before resuming."
            )
            reconciled_running.append(task.get("id"))
        elif task_status == "BLOCKED":
            block_reason = "Migrated blocked task; reconcile the original blocker."
        else:
            block_reason = None
        external_outputs = [output for output in task.get("outputs", []) if is_external_reference(output)]
        has_local_outputs = any(not is_external_reference(output) for output in task.get("outputs", []))
        authorized_at = (
            state.get("updated") if authorization_status == "explicit" and _is_timestamp(state.get("updated")) else None
        )
        receipts = []
        if external and task.get("status") == "DONE":
            for output in external_outputs:
                receipts.append(
                    {
                        "kind": "legacy",
                        "value": output,
                        "destination": output,
                        "timestamp": authorized_at or now_iso(),
                    }
                )
        migrated_tasks.append(
            {
                "id": task.get("id"),
                "name": task.get("name"),
                "status": task_status,
                "depends_on": list(task.get("depends_on", [])),
                "outputs": [
                    _reference_from_v2(output, project_dir, working_directory, evidence=False)
                    for output in task.get("outputs", [])
                ],
                "success_criteria": task.get("success_criteria"),
                "verification": task.get("verification"),
                "evidence": [
                    _reference_from_v2(item, project_dir, working_directory, evidence=True)
                    for item in task.get("evidence", [])
                ],
                "effect": {
                    "kind": "external" if external else "local_write" if has_local_outputs else "none",
                    "description": task.get("name") if external or has_local_outputs else None,
                },
                "authorization": {
                    "required": external,
                    "status": authorization_status,
                    "scope": task.get("name") if authorization_status == "explicit" else None,
                    "source": "migrated v2 authorization record" if authorization_status == "explicit" else None,
                    "authorized_at": authorized_at,
                },
                "receipts": receipts,
                "skip_reason": task.get("skip_reason"),
                "block_reason": block_reason,
            }
        )
    review_cycle = state.get("review_cycle", 0)
    review_evidence = []
    if isinstance(review_cycle, int) and review_cycle > 0:
        review_evidence.append({"root": "workspace", "path": f"reviews/review_{review_cycle:02d}.md", "anchor": None})
    current = state.get("current_task")
    if current is None:
        current_tasks: list[str] = []
    elif isinstance(current, str):
        current_tasks = [current]
    elif isinstance(current, list) and all(isinstance(item, str) for item in current):
        current_tasks = current
    else:
        raise WorkspaceError("cannot migrate malformed current_task")
    # A task parked for authorization reconciliation is no longer RUNNING, and current_tasks must
    # match the RUNNING set exactly or v3 validation rejects the candidate.
    current_tasks = [task_id for task_id in current_tasks if task_id not in reconciled_running]
    created = state.get("created")
    if not _is_timestamp(created):
        try:
            created = datetime.fromisoformat(str(created)).replace(tzinfo=timezone.utc).isoformat()
        except ValueError:
            created = now_iso()
    updated = state.get("updated") if _is_timestamp(state.get("updated")) else now_iso()
    return {
        "schema_version": 3,
        "project": state.get("project", project_dir.name),
        "title": state.get("title", project_dir.name),
        "status": state.get("status", "ALIGNING"),
        "created": created,
        "updated": updated,
        "working_directory": str(working_directory),
        "revision": 0,
        "current_tasks": current_tasks,
        "review": {
            "cycle": review_cycle,
            "required": False,
            "status": "recorded" if review_cycle else "not_required",
            "evidence": review_evidence,
        },
        "cancellation_reason": "Migrated cancelled project; original reason unavailable."
        if state.get("status") == "CANCELLED"
        else None,
        "tasks": migrated_tasks,
    }


def _legacy_value(meta: str, key: str) -> str | None:
    match = re.search(rf"^{re.escape(key)}:\s*(.+?)\s*$", meta, re.MULTILINE)
    return match.group(1).strip(" \"'") if match else None


def migrate_v1_state(project_dir: Path) -> dict[str, Any]:
    meta = read_text(project_dir / "00_meta.yaml")
    plan = read_text(project_dir / "02_task_plan.md")
    title = _legacy_title(project_dir)
    task_matches = list(re.finditer(r"^##\s+Task\s+(\d+)\s+[—-]\s+(.+?)\s*$", plan, re.MULTILINE))
    tasks: list[dict[str, Any]] = []
    for index, match in enumerate(task_matches):
        section_start = match.end()
        section_end = task_matches[index + 1].start() if index + 1 < len(task_matches) else len(plan)
        section = plan[section_start:section_end]
        outputs_match = re.search(r"^-\s+\*\*Outputs:\*\*\s*(.+)$", section, re.MULTILINE)
        success_match = re.search(r"^-\s+\*\*Success criteria:\*\*\s*(.+)$", section, re.MULTILINE)
        output_values = re.findall(r"`([^`]+)`", outputs_match.group(1)) if outputs_match else []
        task_id = f"T{int(match.group(1)):02d}"
        tasks.append(
            {
                "id": task_id,
                "name": match.group(2).strip(),
                "status": "TODO",
                "depends_on": [],
                "outputs": [{"root": "workspace", "path": output, "required": True} for output in output_values],
                "success_criteria": success_match.group(1).strip()
                if success_match
                else "Reconcile legacy success criteria.",
                "verification": "Define verification after reconciling the legacy task state.",
                "evidence": [],
                "effect": {"kind": "none", "description": None},
                "authorization": {
                    "required": False,
                    "status": "not_required",
                    "scope": None,
                    "source": None,
                    "authorized_at": None,
                },
                "receipts": [],
                "skip_reason": None,
                "block_reason": None,
            }
        )
    created_value = _legacy_value(meta, "created")
    try:
        created = datetime.fromisoformat(created_value or "").replace(tzinfo=timezone.utc).isoformat()
    except ValueError:
        created = now_iso()
    return {
        "schema_version": 3,
        "project": _legacy_value(meta, "project") or project_dir.name,
        "title": title,
        "status": "ALIGNING",
        "created": created,
        "updated": now_iso(),
        "working_directory": str(project_dir.resolve()),
        "revision": 0,
        "current_tasks": [],
        "review": {"cycle": 0, "required": False, "status": "not_required", "evidence": []},
        "cancellation_reason": None,
        "tasks": tasks,
    }


def migration_candidate(project_dir: Path) -> dict[str, Any]:
    version = detect_schema(project_dir)
    if version == 1:
        return migrate_v1_state(project_dir)
    if version == 2:
        state = load_json(project_dir / "project.json")
        source_report = validate_v2_state(state, project_dir, close=False, check_files=False)
        if source_report.errors:
            raise WorkspaceError("cannot migrate invalid v2 state:\n- " + "\n- ".join(source_report.errors))
        return migrate_v2_state(state, project_dir)
    if version == 3:
        raise WorkspaceError("project already uses schema v3")
    raise WorkspaceError(f"unsupported migration source schema: {version}")


def apply_migration(project_dir: Path, *, lock_timeout: float = 5.0) -> Path:
    project_dir = project_dir.resolve()
    state_path = project_dir / "project.json"
    with DirectoryLock(project_dir / ".project.lock", timeout=lock_timeout):
        version = detect_schema(project_dir)
        candidate = migration_candidate(project_dir)
        report = validate_v3_state(candidate, project_dir, close=candidate.get("status") == "DONE", check_files=True)
        if report.errors:
            raise WorkspaceError("migration candidate is not valid:\n- " + "\n- ".join(report.errors))
        # Order matters. Everything below is idempotent or existence-guarded, and the v3 state
        # file is written LAST: until that write lands, detect_schema still reports the old
        # version, so a failure part-way through leaves a project a plain re-run can migrate.
        # Writing the state first stranded the project at v3 without its v3 files, and the
        # retry then refused with "project already uses schema v3" — unrecoverable by hand.
        if version == 1 and not (project_dir / "spec.md").exists():
            problem_path = project_dir / "01_problem_statement.md"
            problem = (
                read_text(problem_path).strip() if problem_path.is_file() else "Reconcile the legacy problem statement."
            )
            atomic_write_text(
                project_dir / "spec.md",
                f"# {candidate['title']}\n\n## Current specification\n\n{problem}\n\n"
                "## Decision history\n\n- Migrated from schema v1; historical completion was not inferred.\n",
            )
        if not (project_dir / "evidence.md").exists():
            atomic_write_text(project_dir / "evidence.md", "# Evidence\n\nNo v3 evidence recorded yet.\n")
        if version == 2:
            backup_path = project_dir / "project.v2.json"
            legacy_state = read_text(state_path)
            # A backup already holding this exact still-unmigrated state is our own interrupted
            # run, so a retry may proceed. Any other content is a file we must not clobber.
            if backup_path.exists() and read_text(backup_path) != legacy_state:
                raise WorkspaceError(f"migration backup already exists: {backup_path}")
            atomic_write_text(backup_path, legacy_state)
        atomic_write_json(state_path, candidate)
    _rebuild_index_after_commit(project_dir.parent, "migration is committed", lock_timeout)
    return state_path

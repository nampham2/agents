#!/usr/bin/env python3
"""Initialize, commit, index, and migrate agentic workspace projects safely."""

from __future__ import annotations

import argparse
import json
import shlex
import sys
from pathlib import Path
from typing import Any

from hosts import host_keys, tally_host, transcript_dirs
from memory_search import creation_gate, rank_topics, search_postmortems
from workspace_context import compact_context, start_project
from workspace_doctor import run_doctor
from workspace_documents import (
    FRICTION_KINDS,
    WHOLE_DOCUMENTS,
    _managed_path,
    _replacement,
    document_snapshot,
    edit_document,
    stage_lesson,
)
from workspace_documents import (
    append_record_with_tokens as append_record,
)
from workspace_durability import context_view
from workspace_evidence import evidence_entries
from workspace_invocations import Invocation, note
from workspace_journal import OperationError
from workspace_layout import migrate_layout
from workspace_lib import (
    CLOSURE_STEPS,
    DELIVERY_TARGETS,
    EVIDENCE_TAIL_LINES,
    MEMORY_DESCRIPTION_MAX_BYTES,
    MEMORY_KINDS,
    OBSERVATION_RESULTS,
    ROOT_SEARCH_MAX_DEPTH,
    WORKSPACE_ROOT_ENV_VAR,
    WorkspaceError,
    amend_memory_topic,
    apply_migration,
    check_candidate,
    commit_candidate,
    compact_memory_topic,
    document_sha256,
    ensure_project_views,
    find_workspace_roots,
    index_headroom,
    launcher_version_warning,
    load_json,
    load_memory_topics,
    memory_entry_marker,
    migration_candidate,
    project_task_graph,
    promotion_entry_id,
    read_memory_topic,
    read_text,
    reason_reference_warnings,
    rebuild_index,
    record_evidence_result,
    record_observation,
    render_task_graph,
    resolve_workspace_root,
    retire_memory_topic,
    tag_project,
    unlock_lock,
    validate_v3_state,
    verification_order_warnings,
)
from workspace_operations import (
    CloseOperationError,
    close_project,
    finish_and_checkpoint,
    follow_up_project,
    init_project,
    record_dispatch_event,
    require_new_tags,
    task_operation,
)
from workspace_optin import STANDING_PREFIX, marker_safe_errors, standing_confirmation
from workspace_retro import record_run, record_schema, retro_batch
from workspace_session import (
    _load_state,
    list_projects,
    project_context,
    read_project_text,
    update_project,
    update_project_data,
    validated_project_context,
)
from workspace_similar import find_similar, suggest_tags
from workspace_workflows import (
    FIELDS,
    READ_ACTIONS,
    apply_opt_in,
    input_schema,
    migrate_policy,
    migrate_policy_seven,
    preview,
    workflow,
)


def split_id_list(values: list[str], flag: str) -> list[str]:
    """Flatten id-list arguments: a JSON array of strings, a comma list, or one id each.

    Raises ValueError with the message to show; an argument with whitespace outside a JSON array is
    refused because an unquoted zsh `$var` is not word-split.
    """
    ids: list[str] = []
    for value in values:
        if value.lstrip().startswith("["):
            ids.extend(_json_id_array(value, flag))
        elif any(character.isspace() for character in value):
            raise ValueError(
                f"{flag} got one argument with spaces ({value}); zsh does not word-split $var; "
                'pass a JSON array, a comma list, or "${ids[@]}"'
            )
        else:
            ids.extend(item for item in value.split(",") if item)
    return ids


def _json_id_array(value: str, flag: str) -> list[str]:
    message = f"{flag} expects a JSON array of non-empty strings, got {value}"
    try:
        parsed = json.loads(value)
    except ValueError:
        raise ValueError(message) from None
    if not all(isinstance(item, str) and item for item in parsed):
        raise ValueError(message)
    return parsed


class _IdListAction(argparse.Action):
    """Extend the destination with the ids of each value, refusing a malformed list at parse time."""

    def __call__(
        self, parser: argparse.ArgumentParser, namespace: argparse.Namespace,
        values: Any, option_string: str | None = None,
    ) -> None:
        raw = [values] if isinstance(values, str) else list(values)
        try:
            ids = split_id_list(raw, option_string or self.dest)
        except ValueError as error:
            parser.error(str(error))
        setattr(namespace, self.dest, [*getattr(namespace, self.dest), *ids])


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="research-project", description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    initialize = subparsers.add_parser("init", help="Atomically allocate and initialize a v4 project")
    initialize.add_argument(
        "workspace_root",
        nargs="?",
        type=Path,
        help=f"workspace root; defaults to ${WORKSPACE_ROOT_ENV_VAR}",
    )
    initialize.add_argument("--title", required=True)
    initialize.add_argument("--working-directory", required=True, type=Path)
    initialize.add_argument(
        "--create-root",
        action="store_true",
        help="create the workspace root when it does not exist; without this a missing root is an error",
    )
    initialize.add_argument("--lock-timeout", type=float, default=5.0)
    initialize.add_argument("--briefing", action="store_true", help="also scaffold an optional discovery briefing")
    initialize.add_argument(
        "--tag", action="append", default=[],
        help="project tag, 1 to 5 times (lowercase words joined by hyphens); see suggest-tags",
    )
    initialize.add_argument(
        "--acknowledge-duplicates",
        nargs="+",
        default=[],
        metavar="PROJECT",
        help="live projects that look like this title, after the user chose to start a new project anyway",
    )
    initialize.add_argument(
        "--json", action="store_true", help="return path, revision, roots, document tokens and warnings"
    )

    start = subparsers.add_parser(
        "start", help="Find, create or resume a project and print its compact context in one call"
    )
    start.add_argument("--workspace-root", type=Path, help=f"workspace root; defaults to ${WORKSPACE_ROOT_ENV_VAR}")
    start.add_argument("--project-dir", type=Path, help="resume this project")
    start.add_argument("--title", help="find a project by title (needs --working-directory)")
    start.add_argument("--working-directory", type=Path)
    start.add_argument(
        "--create",
        action="store_true",
        help="run init when no live project looks like this title; a look-alike on the same repository is "
        "resumed instead, and a genuinely new project then needs `init --acknowledge-duplicates <project-id>`",
    )
    start.add_argument("--create-root", action="store_true", help="with --create: create a missing workspace root")
    start.add_argument("--briefing", action="store_true", help="with --create: scaffold an optional briefing")
    start.add_argument(
        "--tag", action="append", default=[],
        help="with --create: project tag, 1 to 5 times; ignored when start resumes a project",
    )
    start.add_argument(
        "--mode", choices=("lightweight",),
        help="with --opt-in-text: turn lightweight mode on for the created or resumed project",
    )
    start.add_argument(
        "--opt-in-text", help="with --mode lightweight: the prompt that opted in, verbatim; it is stored as the opt-in"
    )
    start.add_argument("--lock-timeout", type=float, default=5.0)

    automation = subparsers.add_parser("workflow", help="Named lifecycle automation with closed JSON input schemas")
    automation.add_argument("project_directory", type=Path)
    automation.add_argument("action", choices=sorted(FIELDS.keys() | READ_ACTIONS))
    automation.add_argument("input_json", nargs="?", type=Path, help="JSON input file, or '-' for stdin")
    automation.add_argument(
        "--schema",
        action="store_true",
        help="print the allowed and required keys of the action as JSON and exit; reads no input",
    )

    context = subparsers.add_parser("context", help="Print bounded resume context without completed task history")
    context.add_argument("project_directory", type=Path)
    context.add_argument("--limit", type=int, default=None, help="active tasks to list (default 5)")
    context.add_argument(
        "--compact", action="store_true", help="the project-level summary in one object; no other projection"
    )
    context.add_argument("--task", help="include one complete task definition")
    context.add_argument(
        "--worker", action="store_true", help="return only the selected task and dependency references"
    )
    context.add_argument(
        "--task-only", action="store_true", help="coordinator task view without repeating resume context"
    )
    context.add_argument("--validate", action="store_true", help="include full project validation findings")

    read = subparsers.add_parser("read", help="Read a bounded specification section or evidence excerpt")
    read.add_argument("project_directory", type=Path)
    read.add_argument("document", choices=("spec", "evidence", *WHOLE_DOCUMENTS, "friction", "notes"))
    read.add_argument("--section", help="exact specification heading; default excludes decision history")
    read_owner = read.add_mutually_exclusive_group()
    read_owner.add_argument("--task")
    read_owner.add_argument("--step", choices=CLOSURE_STEPS)
    read.add_argument("--offset", type=int, default=0, help="character offset within selected text")
    read.add_argument("--max-chars", type=int, default=4000)
    read.add_argument("--outline", action="store_true", help="return document headings without their bodies")
    read.add_argument("--entries", action="store_true", help="return structured evidence entry metadata")
    read.add_argument("--entry", help="select one generated evidence record ID")
    read.add_argument("--limit", type=int, default=20, help="maximum structured evidence entries")

    listing = subparsers.add_parser("list-projects", help="Find projects without loading the full workspace index")
    listing.add_argument("workspace_root", nargs="?", type=Path)
    listing.add_argument("--query", default="")
    listing.add_argument("--status")
    listing.add_argument(
        "--older-than-days",
        type=int,
        help="only projects not updated for this many days (with --status, finds parked work)",
    )
    listing.add_argument("--limit", type=int, default=10)
    listing.add_argument("--offset", type=int, default=0)

    similar = subparsers.add_parser(
        "find-similar", help="List live and finished projects whose title looks like a new title"
    )
    similar.add_argument("workspace_root", nargs="?", type=Path)
    similar.add_argument("--title", required=True)
    similar.add_argument("--working-directory", required=True, type=Path)

    suggest = subparsers.add_parser("suggest-tags", help="Suggest tags for a new project from related projects")
    suggest.add_argument("workspace_root", nargs="?", type=Path)
    suggest.add_argument("--title", required=True)
    suggest.add_argument("--working-directory", required=True, type=Path)
    suggest.add_argument("--limit", type=int, default=10, help="1 to 50 suggestions")

    follow = subparsers.add_parser(
        "follow-up", help="Create the follow-up of a finished project, on the user's agreement"
    )
    follow.add_argument("project_directory", type=Path, help="the finished project; the new project lands beside it")
    follow.add_argument("--title", required=True)
    follow.add_argument("--agreement", required=True, help="the user's own words agreeing to the follow-up")
    follow.add_argument("--tag", action="append", default=[], help="tag, 1 to 5 times; default: the source's tags")
    follow.add_argument("--working-directory", type=Path, help="default: the source's repository")
    follow.add_argument("--lock-timeout", type=float, default=5.0)
    follow.add_argument("--json", action="store_true", help="print a compact structured result")

    tagger = subparsers.add_parser("tag", help="Add or remove project tags through the guarded commit path")
    tagger.add_argument("project_directory", type=Path)
    tagger.add_argument("action", choices=("add", "remove"))
    tagger.add_argument("tags", nargs="+")
    tagger.add_argument("--expected-revision", type=int, required=True)
    tagger.add_argument("--lock-timeout", type=float, default=5.0)
    tagger.add_argument("--json", action="store_true", help="print a compact structured result")

    update = subparsers.add_parser("update", help="Merge a small JSON patch through the guarded commit path")
    update.add_argument("project_directory", type=Path)
    update.add_argument("patch_json", type=Path)
    update.add_argument("--expected-revision", type=int, required=True)
    update.add_argument("--lock-timeout", type=float, default=5.0)
    update.add_argument("--json", action="store_true", help="print a compact structured mutation result")
    update.add_argument("--dry-run", action="store_true", help="return a patch diff and validation without writing")

    edit = subparsers.add_parser("edit", help="Guardedly replace project-owned Markdown content")
    edit.add_argument("project_directory", type=Path)
    edit.add_argument("document", choices=("spec", *WHOLE_DOCUMENTS))
    edit.add_argument("--section", help="exact specification heading to replace")
    edit.add_argument("--sections-json", type=Path, help="JSON heading-to-body mapping, or '-' for stdin")
    edit_body = edit.add_mutually_exclusive_group()
    edit_body.add_argument("--body")
    edit_body.add_argument("--body-file", type=Path)
    edit.add_argument("--expected-sha256", required=True)
    edit.add_argument(
        "--force", action="store_true",
        help="write an edit that would shrink the document drastically (to less than half its length)",
    )
    edit.add_argument("--lock-timeout", type=float, default=5.0)

    append = subparsers.add_parser("append", help="Append a decision, task finding or friction entry idempotently")
    append.add_argument("project_directory", type=Path)
    append.add_argument("kind", choices=("decision", "finding", "friction"))
    append.add_argument("--task")
    append.add_argument(
        "--kind", dest="friction_kind", choices=FRICTION_KINDS,
        help="friction only: what got in the way, in the fixed vocabulary",
    )
    append.add_argument("--pointer", help="friction only: the reference, command or record concerned")
    append_body = append.add_mutually_exclusive_group(required=True)
    append_body.add_argument("--body")
    append_body.add_argument("--body-file", type=Path)
    append.add_argument("--entry-id")
    append.add_argument("--lock-timeout", type=float, default=5.0)

    task = subparsers.add_parser("task", help="Apply one guarded task transition")
    task.add_argument("project_directory", type=Path)
    task.add_argument("action", choices=("start", "finish", "block", "skip"))
    task.add_argument("task_id")
    task.add_argument("--expected-revision", type=int, required=True)
    task.add_argument("--reason")
    task.add_argument(
        "--evidence", nargs="+", action=_IdListAction, default=[], dest="evidence_records",
        help="evidence record ids: a JSON array, a comma list, or several ids",
    )
    task.add_argument(
        "--observation",
        action=_IdListAction,
        default=[],
        dest="observation_records",
        help="finish on an agent-attested observation record (never accepted by --evidence)",
    )
    task.add_argument("--start-next")
    task.add_argument(
        "--backfill",
        action="store_true",
        help="finish a task whose work was done before it was started: a start and a finish, two commits",
    )
    task.add_argument("--note", help="with --backfill: why the task was not started first")
    task.add_argument(
        "--replan", choices=("none", "changed"),
        help="finish: the outcome of the review of the tasks that have not started",
    )
    task.add_argument("--replan-reason", help="finish: one line saying why, required with --replan")
    task.add_argument("--lock-timeout", type=float, default=5.0)

    close = subparsers.add_parser("close", help="Write an optional reflection and guardedly close a project")
    close.add_argument("project_directory", type=Path)
    close.add_argument("--expected-revision", type=int, required=True)
    close_body = close.add_mutually_exclusive_group()
    close_body.add_argument("--reflection")
    close_body.add_argument("--reflection-file", type=Path)
    close.add_argument("--expected-reflection-sha256")
    close.add_argument("--lock-timeout", type=float, default=5.0)

    commit = subparsers.add_parser("commit", help="Commit a complete candidate project.json transactionally")
    commit.add_argument("project_directory", type=Path)
    commit.add_argument("candidate_json", type=Path)
    # Required for a real commit, because the revision a caller claims to have read is what lets
    # the transaction detect a concurrent write. A dry run claims nothing and changes nothing, so
    # it may default to whatever the project currently holds.
    commit.add_argument("--expected-revision", type=int)
    commit.add_argument(
        "--dry-run",
        action="store_true",
        help="report every problem the commit would hit and change nothing; takes no lock",
    )
    commit.add_argument("--lock-timeout", type=float, default=5.0)

    index = subparsers.add_parser("rebuild-index", help="Regenerate INDEX.md from canonical state")
    index.add_argument(
        "workspace_root",
        nargs="?",
        type=Path,
        help=f"workspace root; defaults to ${WORKSPACE_ROOT_ENV_VAR}",
    )
    index.add_argument("--lock-timeout", type=float, default=5.0)

    record = subparsers.add_parser(
        "record-evidence",
        help="Run a command and append its real exit code and output excerpt to evidence.md",
        usage="research-project record-evidence <project-directory> (--task <id> | --step <name>) -- <command>",
        epilog=(
            "The command after '--' is executed verbatim with no shell. The separator is required: "
            "without it a command's own flags are indistinguishable from this script's. Evidence "
            "belongs either to a task or to a closure step, which runs once every task is terminal "
            "and so has no task ID to record under."
        ),
    )
    record.add_argument("project_directory", type=Path)
    owner = record.add_mutually_exclusive_group(required=True)
    owner.add_argument("--task", help="task ID the evidence belongs to; must exist in project.json")
    owner.add_argument(
        "--step",
        choices=CLOSURE_STEPS,
        help="closure step the evidence belongs to, for evidence recorded after the last task",
    )
    record.add_argument("--tail-lines", type=int, default=EVIDENCE_TAIL_LINES)
    record.add_argument("--timeout", type=float, default=None, help="seconds before the command is abandoned")
    record.add_argument("--json", action="store_true", help="print the selectable evidence record as JSON")
    record.add_argument(
        "--cwd",
        type=Path,
        default=None,
        help="absolute directory to run the command in, instead of the project's working directory",
    )
    record.add_argument(
        "--dry-run",
        action="store_true",
        help="run every check and report the directory, command and warnings, without running or recording",
    )
    record.add_argument(
        "--control",
        action="store_true",
        help="record a command that is expected to fail as a deliberate control; task finish may cite it",
    )

    observe = subparsers.add_parser(
        "record-observation",
        help="Record what was observed without a process (a tool read, a query) in evidence.md",
        epilog=(
            "The entry is labelled as the agent's own account: it carries a verdict you supply and no exit "
            "code, so it can only be finished on with `task finish --observation`, never with --evidence."
        ),
    )
    observe.add_argument("project_directory", type=Path)
    observe_owner = observe.add_mutually_exclusive_group(required=True)
    observe_owner.add_argument("--task", help="task ID the observation belongs to; must exist in project.json")
    observe_owner.add_argument("--step", choices=CLOSURE_STEPS, help="closure step the observation belongs to")
    observe.add_argument("--source", required=True, help="one-line label of what was observed and where")
    observe.add_argument("--result", required=True, choices=OBSERVATION_RESULTS, help="the verdict you reached")
    observed_text = observe.add_mutually_exclusive_group(required=True)
    observed_text.add_argument("--body", help="the observed text")
    observed_text.add_argument("--body-file", type=Path, help="read the observed text from a file, or '-' for stdin")
    observe.add_argument("--tail-lines", type=int, default=EVIDENCE_TAIL_LINES)
    observe.add_argument("--json", action="store_true", help="print the selectable record as JSON")

    graph = subparsers.add_parser(
        "show-graph",
        help="Print a project's task graph, and what execution has done to it so far",
        epilog=(
            "Read-only: it opens project.json and evidence.md and writes nothing. One form serves "
            "both moments it is wanted at, because the state already says which is meaningful — "
            "before execution it describes a plan, and once anything has run it also carries each "
            "task's status and the span its recorded evidence covers."
        ),
    )
    graph.add_argument("project_directory", type=Path)

    doctor = subparsers.add_parser(
        "doctor",
        help="Read-only check of the workspace records layout (size, LFS, ignore rules)",
        epilog="Exits 0 without errors, 1 with any error finding, 2 when git or the directory is unreadable.",
    )
    doctor.add_argument("workspace_root", nargs="?", type=Path, default=None)

    roots = subparsers.add_parser(
        "find-roots",
        help="Search for established workspace roots instead of guessing one",
        epilog=(
            "Exits 0 only when exactly one root is found. Zero and several both mean the caller "
            "must ask the user, which is what the resolution order already requires."
        ),
    )
    roots.add_argument(
        "search_paths",
        nargs="*",
        type=Path,
        help="directories to search; defaults to $HOME",
    )
    roots.add_argument(
        "--max-depth",
        type=int,
        default=ROOT_SEARCH_MAX_DEPTH,
        help=f"how deep to descend below each search path (default {ROOT_SEARCH_MAX_DEPTH})",
    )

    # `search-memory` takes its root as an option rather than a leading positional, unlike every
    # other command here. With an optional positional root, `search-memory uv` is ambiguous —
    # argparse cannot tell a root from a query — and a query silently read as a root would search
    # nothing and report no hits, which reads exactly like a topic that does not exist.
    search = subparsers.add_parser(
        "search-memory",
        help="Rank memory topics for a query and print bounded JSON with the best excerpt per hit",
        epilog=(
            "Ranks whole topics (name, description, scope, keywords and body) with BM25 and excerpts "
            "the best paragraph, so a hit says where to read. Post-mortem bodies are searched by "
            "substring only with --include-postmortems: on a real root they outnumber topic hits a "
            "hundred to one. Retired topics are skipped unless --include-retired."
        ),
    )
    search.add_argument("query", help="free text; a title, an objective, or a few distinctive terms")
    search.add_argument("--limit", type=int, default=5, help="hits per page, 1 to 20 (default 5)")
    search.add_argument("--offset", type=int, default=0)
    search.add_argument(
        "--include-postmortems", action="store_true", help="also list substring hits in reflection.md files"
    )
    search.add_argument("--include-retired", action="store_true", help="rank retired topics too")
    search.add_argument("--verbose", action="store_true", help="add scope, kind and status to each hit")
    search.add_argument(
        "--workspace-root",
        type=Path,
        help=f"workspace root; defaults to ${WORKSPACE_ROOT_ENV_VAR}",
    )

    promote = subparsers.add_parser(
        "promote-memory",
        help="Amend or create memory/<slug>.md under the memory lock, then regenerate MEMORY.md",
        epilog=(
            "Amends rather than replaces: sources accumulate and the new body lands below what is "
            "already there, because a rewrite loses the incident that made the lesson credible. "
            "A new topic needs --description, --kind, and --scope; amending an existing one does not."
        ),
    )
    promote.add_argument("slug", help="topic filename stem, lowercase and hyphenated")
    body_source = promote.add_mutually_exclusive_group(required=True)
    body_source.add_argument("--body", help="the lesson text")
    body_source.add_argument("--body-file", type=Path, help="read the lesson text from a file, or '-' for stdin")
    promote.add_argument(
        "--description",
        default="",
        help=f"one line, at most {MEMORY_DESCRIPTION_MAX_BYTES} bytes; rendered as the pointer in MEMORY.md",
    )
    promote.add_argument("--kind", default="", choices=("", *MEMORY_KINDS), help="which MEMORY.md group it joins")
    promote.add_argument("--scope", default="", help="where the lesson applies, so a reader can rule it out")
    promote.add_argument(
        "--source",
        action="append",
        default=[],
        dest="sources",
        metavar="PROJECT_ID",
        help="YYYY-MM-DD-NNN project this lesson came from; repeat for several",
    )
    promote.add_argument("--updated", default="", help="YYYY-MM-DD; defaults to today")
    promote.add_argument("--keywords", default="", help="comma-separated retrieval terms; sets the keywords field")
    promote.add_argument(
        "--entry-id",
        help="lowercase-hyphenated id making a retry a no-op; defaults to one derived from the body",
    )
    promote.add_argument(
        "--create",
        action="store_true",
        help="allow a new topic file; without it a new slug is refused with the nearest existing topics listed",
    )
    promote.add_argument(
        "--workspace-root",
        type=Path,
        help=f"workspace root; defaults to ${WORKSPACE_ROOT_ENV_VAR}",
    )
    promote.add_argument("--lock-timeout", type=float, default=5.0)

    stage = subparsers.add_parser(
        "stage",
        help="Stage a candidate lesson in the project's memory-staging.md as a triage-ready section",
        epilog=(
            "Writes a '## <title>' section that `workflow triage` can later promote, fold into the "
            "reflection or discard. The same title with the same text is a no-op; the same title with "
            "different text conflicts, so a retry is safe. The text may not contain headings."
        ),
    )
    stage.add_argument("project_directory", type=Path)
    stage.add_argument("--title", required=True, help="unique one-line title of the lesson")
    stage_body = stage.add_mutually_exclusive_group(required=True)
    stage_body.add_argument("--body", help="the lesson: conditions, the lesson itself, and an evidence pointer")
    stage_body.add_argument("--body-file", type=Path, help="read the lesson from a file, or '-' for stdin")
    stage.add_argument("--lock-timeout", type=float, default=5.0)

    read_topic = subparsers.add_parser(
        "read-memory",
        help="Print one topic's rule tier, counts and the token compact-memory needs",
        epilog=(
            "The rule is what a reader pays for by default. A file without a '## Rule' heading is legacy: "
            "its whole body is returned as the rule and tiered is false. --full adds the incident record."
        ),
    )
    read_topic.add_argument("slug")
    read_topic.add_argument("--full", action="store_true", help="include the incidents text")
    read_topic.add_argument(
        "--workspace-root",
        type=Path,
        help=f"workspace root; defaults to ${WORKSPACE_ROOT_ENV_VAR}",
    )

    compact = subparsers.add_parser(
        "compact-memory",
        help="Replace a topic's rule under the memory lock; the previous rule becomes the newest incident",
        epilog=(
            "Guarded by the sha256 that read-memory printed, so a rewrite cannot land on a file someone "
            "else amended in between. Nothing is discarded: the old rule, or a legacy file's whole body, "
            "moves below the new rule as a dated incident entry."
        ),
    )
    compact.add_argument("slug")
    rule_source = compact.add_mutually_exclusive_group(required=True)
    rule_source.add_argument("--rule", help="the new rule text")
    rule_source.add_argument("--rule-file", type=Path, help="read the rule from a file, or '-' for stdin")
    compact.add_argument("--expected-sha256", required=True, help="token from read-memory")
    compact.add_argument("--keywords", default="", help="comma-separated retrieval terms; sets the keywords field")
    compact.add_argument("--updated", default="", help="YYYY-MM-DD; defaults to today")
    compact.add_argument(
        "--workspace-root",
        type=Path,
        help=f"workspace root; defaults to ${WORKSPACE_ROOT_ENV_VAR}",
    )
    compact.add_argument("--lock-timeout", type=float, default=5.0)

    retire = subparsers.add_parser(
        "retire-memory",
        help="Mark a topic retired (out of MEMORY.md and default search) or active again; never deletes",
    )
    retire.add_argument("slug")
    retire.add_argument("--superseded-by", default="", dest="superseded_by", help="slug of the topic that replaces it")
    retire.add_argument("--reactivate", action="store_true", help="set the topic active again")
    retire.add_argument(
        "--dry-run", action="store_true", dest="dry_run",
        help="print the planned retirement and the TTL age (projects untouched); writes nothing",
    )
    retire.add_argument("--updated", default="", help="YYYY-MM-DD; defaults to today")
    retire.add_argument(
        "--workspace-root",
        type=Path,
        help=f"workspace root; defaults to ${WORKSPACE_ROOT_ENV_VAR}",
    )
    retire.add_argument("--lock-timeout", type=float, default=5.0)

    retro = subparsers.add_parser("retro", help="Select the closed projects since the last retro; keep the ledger")
    retro_actions = retro.add_subparsers(dest="retro_action", required=True)
    batch = retro_actions.add_parser("batch", help="the projects of the next run, their records folded into signals")
    batch.add_argument(
        "workspace_root", nargs="?", type=Path, help=f"workspace root; defaults to ${WORKSPACE_ROOT_ENV_VAR}"
    )
    batch.add_argument("--since", help="ISO date or instant; replaces the cursor of the last run")
    batch.add_argument("--project", action="append", dest="projects", help="an explicit project id; repeatable")
    batch.add_argument(
        "--no-transcripts", action="store_true", help="skip the transcript tallies of the host that records tool calls"
    )
    batch.add_argument(
        "--transcript-dir",
        action="append",
        dest="transcript_dirs",
        default=[],
        metavar="HOST=PATH",
        help="transcript root for one host; repeatable, but only the tally host is read",
    )
    batch.add_argument(
        "--claude-dir",
        dest="legacy_claude",
        type=Path,
        default=None,
        help="legacy alias for --transcript-dir claude=PATH; wins for that host",
    )
    batch.add_argument("--limit", type=int, default=20)
    batch.add_argument("--offset", type=int, default=0)
    record_run_parser = retro_actions.add_parser("record", help="write one run to retro/<id>.md and refresh RETRO.md")
    record_run_parser.add_argument(
        "workspace_root", nargs="?", type=Path, help=f"workspace root; defaults to ${WORKSPACE_ROOT_ENV_VAR}"
    )
    record_run_parser.add_argument("input_json", nargs="?", type=Path, help="JSON input file, or '-' for stdin")
    record_run_parser.add_argument("--schema", action="store_true", help="print the allowed keys and exit")
    record_run_parser.add_argument("--lock-timeout", type=float, default=5.0)

    unlock = subparsers.add_parser(
        "unlock",
        help="Remove one stale lock directory after re-checking its owner",
        epilog=(
            "Removes the lock only when its owner is stale (dead pid, or the pid's start time changed) on "
            "this host; a live, foreign-host or unknown owner is refused. Exits 0 only when the lock was removed."
        ),
    )
    # Not `project_directory`: unlock is not project-scoped and writes no invocation line.
    unlock.add_argument("lock_path", type=Path, help="the lock directory, named *.lock, inside the workspace root")
    unlock.add_argument("--workspace-root", type=Path, help=f"defaults to ${WORKSPACE_ROOT_ENV_VAR}")

    migrate = subparsers.add_parser("migrate", help="Preview or explicitly apply a v1/v2-to-v3 migration")
    migrate.add_argument(
        "project_directory", type=Path, help="project directory; with --layout, the workspace directory"
    )
    migrate.add_argument(
        "--layout",
        action="store_true",
        help="migrate a workspace directory to the records layout (marker, ignore rules, LFS) instead",
    )
    migrate.add_argument("--apply", action="store_true", help="Apply the migration; default is a read-only preview")
    migrate.add_argument("--lock-timeout", type=float, default=5.0)

    migrate_policy_parser = subparsers.add_parser(
        "migrate-policy",
        help="Preview or apply the move of a project to delivery policy 2 with a delivery target, or to policy 7",
        description=(
            "Preview (the default, writes nothing) or apply moving a project to policy 2. The preview lists the "
            "obligations gained and dropped, records the target would not require, and obligations that existing "
            "worktrees do not yet satisfy. Apply writes policy_version and delivery_target together and records "
            "the user's words; there is no revert command. `--to 7` moves a policy-6 project to policy 7 in normal "
            "mode, with no consent carried. Distinct from `migrate`, which upgrades the schema."
        ),
    )
    migrate_policy_parser.add_argument("project_directory", type=Path)
    migrate_policy_parser.add_argument("--to", type=int, choices=[2, 7], required=True, help="the policy to move to")
    migrate_policy_parser.add_argument(
        "--target", choices=DELIVERY_TARGETS, help="with --to 2: the delivery target to record"
    )
    migrate_policy_parser.add_argument("--apply", action="store_true", help="write it; default is a preview")
    migrate_policy_parser.add_argument("--expected-revision", type=int, help="the revision the preview was read at")
    migrate_policy_parser.add_argument("--confirm", help="the user's words approving the migration (apply only)")

    return parser


def _read_body(path: Path) -> str:
    """Read a lesson body from a file, or from stdin when the path is `-`."""
    if str(path) == "-":
        return sys.stdin.read()
    return read_text(path)


def _read_json_object(path: Path) -> dict[str, object]:
    """Read a JSON object from a file or stdin, normalizing parse/type failures."""
    try:
        value = json.loads(_read_body(path))
    except json.JSONDecodeError as error:
        raise WorkspaceError(f"cannot decode JSON input: {error}") from error
    if not isinstance(value, dict):
        raise WorkspaceError("JSON input must be an object")
    return value


def _split_at_separator(raw: list[str]) -> tuple[list[str], list[str]]:
    """Cut the argument list at the first bare `--`, returning (options, command).

    argparse cannot be trusted with this. `nargs=REMAINDER` swallows `--task` along with the
    command, and `nargs="*"` rejects a command that itself contains a bare `--` on Python 3.9,
    which is the floor the shipped scripts run on. Splitting first keeps the command verbatim.
    """
    if "--" not in raw:
        return raw, []
    separator = raw.index("--")
    return raw[:separator], raw[separator + 1 :]


def _run(parser: argparse.ArgumentParser, args: argparse.Namespace, command_argv: list[str]) -> int:
    """Run one parsed command and return its exit code; workspace errors propagate to `main`."""
    if args.command == "record-evidence":
        return _record_evidence_command(args, command_argv)
    if args.command == "retro":
        return _retro_command(args, parser)
    handler = _COMMANDS.get(args.command)
    if handler is None:
        parser.error(f"unknown command: {args.command}")
    return handler(args)


def _record_evidence_command(args: argparse.Namespace, command_argv: list[str]) -> int:
    if not command_argv:
        print(
            "ERROR: record-evidence needs the command after '--', for example: "
            "record-evidence <project-directory> --task T01 -- uv run pytest",
            file=sys.stderr,
        )
        return 1
    owner = args.task or args.step
    result = record_evidence_result(
        args.project_directory,
        args.task,
        command_argv,
        step=args.step,
        tail_lines=args.tail_lines,
        timeout=args.timeout,
        cwd=args.cwd,
        dry_run=args.dry_run,
        control=args.control,
    )
    exit_code = result.exit_code
    # A control that fired is the outcome `--control` asked for, so it exits 0 like a pass; the
    # JSON still reports passed=false and control=true, so the record is never mistaken for one.
    control_fired = args.control and exit_code != 0
    if args.json:
        print(json.dumps(result.as_dict(), indent=2))
        return 0 if exit_code == 0 or control_fired else 1
    for warning in result.warnings:
        print(f"WARNING: {warning}", file=sys.stderr)
    if result.dry_run:
        print(
            f"Dry run: would run {shlex.join(command_argv)} in {result.working_directory}; "
            "nothing was run or recorded"
        )
        return 0
    evidence_path = args.project_directory.resolve() / "evidence.md"
    if result.hint:
        print(f"HINT: {result.hint}", file=sys.stderr)
    if control_fired:
        print(f"Recorded a deliberate control failure for {owner} in {evidence_path}")
        return 0
    if exit_code == 0:
        print(f"Recorded a passing result for {owner} in {evidence_path}")
        return 0
    # The failure is written down, but it is never written down as a pass: a caller that
    # marks the task done from here has to do so against a non-zero exit it can see.
    print(
        f"Recorded exit code {exit_code} for {owner} in {evidence_path}; not recording it as a pass",
        file=sys.stderr,
    )
    return 1


def _retro_command(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    if args.retro_action == "record" and args.schema:
        print(json.dumps(record_schema(), indent=2))
        return 0
    root = resolve_workspace_root(args.workspace_root)
    if args.retro_action == "batch":
        owner = tally_host()
        try:
            roots = transcript_dirs(args.transcript_dirs)
        except ValueError as error:
            parser.error(str(error))
        for key in roots:
            if key != owner.key:
                parser.error(
                    f"--transcript-dir names {key!r}, but the retro tallies only {owner.key!r}; "
                    f"valid hosts: {', '.join(host_keys())}"
                )
        tally_dir = roots.get(owner.key, owner.transcript_root)
        if args.legacy_claude is not None:
            tally_dir = args.legacy_claude
        print(json.dumps(retro_batch(
            root, since=args.since, projects=args.projects, limit=args.limit, offset=args.offset,
            transcripts=not args.no_transcripts, claude_dir=tally_dir.expanduser(),
        ), indent=2))
        return 0
    if args.input_json is None:
        raise WorkspaceError("retro record needs an input file, or '-' for stdin; or --schema to print its keys")
    print(json.dumps(record_run(
        root, _read_json_object(args.input_json), lock_timeout=args.lock_timeout
    ), indent=2))
    return 0


def _command_init(args: argparse.Namespace) -> int:
    workspace_root = resolve_workspace_root(args.workspace_root)
    # Before anything is written: a new project needs 1 to 5 valid tags, and a refusal creates nothing.
    new_tags = require_new_tags(args.tag)
    project_dir, warnings = init_project(
        workspace_root, args.title, args.working_directory, acknowledged=args.acknowledge_duplicates,
        lock_timeout=args.lock_timeout, create_root=args.create_root, briefing=args.briefing, tags=new_tags,
    )
    for warning in warnings:
        print(f"WARNING: {warning}", file=sys.stderr)
    if args.json:
        initial = validated_project_context(project_dir)
        print(json.dumps({"project_directory": str(project_dir), "revision": initial["revision"],
            "roots": initial["roots"], "documents": initial["documents"], "tags": new_tags,
            "warnings": warnings}, indent=2))
    else:
        print(project_dir)
    return 0


def _command_find_similar(args: argparse.Namespace) -> int:
    print(json.dumps(find_similar(
        resolve_workspace_root(args.workspace_root), args.title, args.working_directory,
    ), indent=2))
    return 0


def _command_suggest_tags(args: argparse.Namespace) -> int:
    print(json.dumps({"suggestions": suggest_tags(
        resolve_workspace_root(args.workspace_root), args.title, args.working_directory, args.limit,
    )}, indent=2))
    return 0


def _command_list_projects(args: argparse.Namespace) -> int:
    print(json.dumps(list_projects(
        resolve_workspace_root(args.workspace_root), query=args.query, status=args.status,
        limit=args.limit, offset=args.offset, older_than_days=args.older_than_days,
    ), indent=2))
    return 0


def _command_rebuild_index(args: argparse.Namespace) -> int:
    workspace_root = resolve_workspace_root(args.workspace_root)
    # An index for a workspace that does not exist is never what the caller wanted, and
    # building one would leave a stray root behind exactly as a mistyped init does.
    if not workspace_root.is_dir():
        raise WorkspaceError(f"workspace root does not exist: {workspace_root}")
    print(rebuild_index(workspace_root, lock_timeout=args.lock_timeout))
    # A malformed topic file is skipped by generation rather than raised, so that a bad
    # memory file can never block the commit this command ends. Skipping silently would
    # leave a lesson invisible with nothing said, so the skip is reported here.
    for problem in load_memory_topics(workspace_root)[1]:
        print(f"WARNING: memory topic skipped: {problem}", file=sys.stderr)
    return 0


def _command_show_graph(args: argparse.Namespace) -> int:
    print(render_task_graph(project_task_graph(args.project_directory)))
    return 0


def _command_stage(args: argparse.Namespace) -> int:
    body = args.body if args.body is not None else _read_body(args.body_file)
    print(json.dumps(
        stage_lesson(args.project_directory, args.title, body, lock_timeout=args.lock_timeout), indent=2
    ))
    return 0


def _command_retire_memory(args: argparse.Namespace) -> int:
    workspace_root = resolve_workspace_root(args.workspace_root)
    outcome = retire_memory_topic(
        workspace_root,
        args.slug,
        superseded_by=args.superseded_by,
        reactivate=args.reactivate,
        updated=args.updated,
        dry_run=args.dry_run,
        lock_timeout=args.lock_timeout,
    )
    if not args.dry_run:
        rebuild_index(workspace_root, lock_timeout=args.lock_timeout)
    print(json.dumps(outcome, indent=2))
    return 0


def _command_read_memory(args: argparse.Namespace) -> int:
    workspace_root = resolve_workspace_root(args.workspace_root)
    print(json.dumps(read_memory_topic(workspace_root, args.slug, full=args.full), indent=2))
    return 0


def _command_unlock(args: argparse.Namespace) -> int:
    result, code = unlock_lock(args.lock_path, resolve_workspace_root(args.workspace_root))
    error = result.pop("error", None)
    print(json.dumps(result, indent=2))
    if error:
        print(f"ERROR: {error}", file=sys.stderr)
    return code


def _command_start(args: argparse.Namespace) -> int:
    result, code = start_project(
        args.workspace_root, project_dir=args.project_dir, title=args.title,
        working_directory=args.working_directory, create=args.create, create_root=args.create_root,
        briefing=args.briefing, lock_timeout=args.lock_timeout, tags=args.tag or None,
    )
    for warning in result.get("warnings", []):
        print(f"WARNING: {warning}", file=sys.stderr)
    print(json.dumps(result, indent=2))
    return code


def _command_workflow(args: argparse.Namespace) -> int:
    if args.schema:
        print(json.dumps(input_schema(args.action), indent=2))
        return 0
    if args.input_json is None:
        raise WorkspaceError("workflow needs an input file, or '-' for stdin; or --schema to print its keys")
    if args.action == "resume":
        ensure_project_views(args.project_directory)
    result = workflow(args.project_directory, args.action, _read_json_object(args.input_json))
    print(json.dumps(result, indent=2))
    return 1 if result.get("valid") is False or result.get("passed") is False else 0


def _command_context(args: argparse.Namespace) -> int:
    ensure_project_views(args.project_directory)
    limit = 5 if args.limit is None else args.limit
    if args.compact:
        if args.validate or args.task is not None or args.worker or args.task_only or args.limit is not None:
            raise WorkspaceError(
                "context --compact cannot be combined with --validate, --task, --worker, --task-only or --limit"
            )
        print(json.dumps(compact_context(
            validated_project_context(args.project_directory, limit=limit), _load_state(args.project_directory),
            args.project_directory,
        ), indent=2))
        return 0
    if args.validate:
        if args.task is not None or args.worker or args.task_only:
            raise WorkspaceError("context --validate cannot be combined with task projections")
        result = validated_project_context(args.project_directory, limit=limit)
        result.update(context_view(args.project_directory, _load_state(args.project_directory)))
        print(json.dumps(result, indent=2))
        return 0 if result["validation"]["valid"] else 1
    result = project_context(
        args.project_directory, limit=limit, task_id=args.task,
        worker=args.worker, task_only=args.task_only,
    )
    if not (args.worker or args.task_only):
        result.update(context_view(args.project_directory, _load_state(args.project_directory)))
    print(json.dumps(result, indent=2))
    return 0


def _command_read(args: argparse.Namespace) -> int:
    if args.document == "evidence" and (args.entries or args.entry is not None):
        print(json.dumps(evidence_entries(
            args.project_directory, task_id=args.task, step=args.step, record_id=args.entry,
            offset=args.offset, limit=args.limit, include_text=args.entry is not None,
        ), indent=2))
        return 0
    if args.document == "friction" and (args.task is not None or args.step is not None):
        raise WorkspaceError("friction is one document for the project; it takes no --task or --step")
    if args.document in (*WHOLE_DOCUMENTS, "friction", "notes") or args.outline:
        if args.section is not None or args.step is not None:
            raise WorkspaceError("whole-document and outline reads do not accept --section or --step")
        print(json.dumps(document_snapshot(
            args.project_directory, args.document, task_id=args.task, outline=args.outline,
            offset=args.offset, max_chars=args.max_chars,
        ), indent=2))
        return 0
    print(json.dumps(read_project_text(
        args.project_directory, args.document, section=args.section, task_id=args.task, step=args.step,
        offset=args.offset, max_chars=args.max_chars,
    ), indent=2))
    return 0


def _command_follow_up(args: argparse.Namespace) -> int:
    new_dir, warnings = follow_up_project(
        args.project_directory, title=args.title, agreement=args.agreement, tags=args.tag or None,
        working_directory=args.working_directory, lock_timeout=args.lock_timeout,
    )
    for warning in warnings:
        print(f"WARNING: {warning}", file=sys.stderr)
    created = load_json(new_dir / "project.json")
    if args.json:
        print(json.dumps({
            "operation": "follow-up", "project_directory": str(new_dir), "revision": created["revision"],
            "predecessor": created["predecessor"], "tags": created["tags"], "warnings": warnings,
        }, indent=2))
    else:
        print(new_dir)
    return 0


def _command_tag(args: argparse.Namespace) -> int:
    state = tag_project(
        args.project_directory, args.action, args.tags,
        expected_revision=args.expected_revision, lock_timeout=args.lock_timeout,
    )
    if args.json:
        print(json.dumps({
            "operation": "tag", "project_directory": str(args.project_directory),
            "revision": state["revision"], "tags": state["tags"],
        }, indent=2))
    else:
        print(f"Committed revision {state['revision']}: tags {', '.join(state['tags'])}")
    return 0


def _command_update(args: argparse.Namespace) -> int:
    if args.dry_run:
        result = preview(args.project_directory, _read_json_object(args.patch_json), args.expected_revision)
        print(json.dumps(result, indent=2))
        return 0 if result["valid"] else 1
    before_tasks = _load_state(args.project_directory)["tasks"]
    gate_warnings: list[str] = []
    if str(args.patch_json) == "-":
        patch = _read_json_object(args.patch_json)
        state = update_project_data(
            args.project_directory, patch,
            expected_revision=args.expected_revision, lock_timeout=args.lock_timeout,
            warnings=gate_warnings,
        )
    else:
        state = update_project(
            args.project_directory, args.patch_json,
            expected_revision=args.expected_revision, lock_timeout=args.lock_timeout,
            warnings=gate_warnings,
        )
    warnings = gate_warnings + verification_order_warnings(state["tasks"]) + reason_reference_warnings(
        before_tasks, state["tasks"], args.project_directory.resolve().parent
    )
    if state.get("worker_event_error"):
        warnings.append(f"worker event not recorded: {state['worker_event_error']}")
    if args.json:
        print(json.dumps({
            "operation": "project.update", "project_directory": str(args.project_directory.resolve()),
            "committed": True, "revision": state["revision"], "status": state["status"],
            "current_tasks": state["current_tasks"], "warnings": warnings,
        }, indent=2))
        return 0
    for warning in warnings:
        print(f"WARNING: {warning}", file=sys.stderr)
    print(f"Committed revision {state['revision']}: {args.project_directory.resolve()}")
    return 0


def _command_append(args: argparse.Namespace) -> int:
    if args.kind == "finding" and args.task is None:
        raise WorkspaceError("finding append requires --task")
    if args.kind == "decision" and args.task is not None:
        raise WorkspaceError("decision append does not accept --task")
    body = args.body if args.body is not None else _read_body(args.body_file)
    print(json.dumps(append_record(
        args.project_directory, args.kind, body, task_id=args.task, entry_id=args.entry_id,
        lock_timeout=args.lock_timeout, friction_kind=args.friction_kind, pointer=args.pointer,
    ), indent=2))
    return 0


def _command_task(args: argparse.Namespace) -> int:
    note(task=args.task_id, **({"start_next": args.start_next} if args.start_next else {}))
    if args.action == "finish":
        result = finish_and_checkpoint(
            args.project_directory, args.task_id, expected_revision=args.expected_revision,
            evidence_record_ids=args.evidence_records, start_next=args.start_next,
            lock_timeout=args.lock_timeout, backfill=args.backfill, note=args.note,
            observation_record_ids=args.observation_records,
            replan=args.replan, replan_reason=args.replan_reason,
        )
    else:
        result = task_operation(
            args.project_directory, args.action, args.task_id, expected_revision=args.expected_revision,
            reason=args.reason, evidence_record_ids=args.evidence_records, start_next=args.start_next,
            lock_timeout=args.lock_timeout, backfill=args.backfill, note=args.note,
            observation_record_ids=args.observation_records,
            replan=args.replan, replan_reason=args.replan_reason,
        )
        if args.action == "start":
            record_dispatch_event(args.project_directory, args.task_id, result)
    print(json.dumps(result, indent=2))
    return 0


def _command_close(args: argparse.Namespace) -> int:
    reflection = args.reflection
    if args.reflection_file is not None:
        reflection = _read_body(args.reflection_file)
    result = close_project(
        args.project_directory, expected_revision=args.expected_revision, reflection=reflection,
        expected_reflection_sha256=args.expected_reflection_sha256, lock_timeout=args.lock_timeout,
    )
    print(json.dumps(result, indent=2))
    return 0 if result["validation"]["valid"] else 1


def _command_commit(args: argparse.Namespace) -> int:
    if args.dry_run:
        report = check_candidate(
            args.project_directory,
            args.candidate_json,
            expected_revision=args.expected_revision,
        )
        for warning in report.warnings:
            print(f"WARNING: {warning}", file=sys.stderr)
        if report.errors:
            print("Dry run: the commit would fail:", file=sys.stderr)
            for error in report.errors:
                print(f"- {error}", file=sys.stderr)
            return 1
        print(f"Dry run: the candidate would commit cleanly; {args.project_directory.resolve()} is unchanged")
        return 0
    if args.expected_revision is None:
        raise WorkspaceError("commit requires --expected-revision; pass --dry-run to check without committing")
    state = commit_candidate(
        args.project_directory,
        args.candidate_json,
        expected_revision=args.expected_revision,
        lock_timeout=args.lock_timeout,
    )
    print(f"Committed revision {state['revision']}: {args.project_directory.resolve()}")
    return 0


def _command_record_observation(args: argparse.Namespace) -> int:
    observed = args.body if args.body is not None else _read_body(args.body_file)
    outcome = record_observation(
        args.project_directory, args.task, observed, step=args.step, source=args.source,
        result=args.result, tail_lines=args.tail_lines,
    )
    if args.json:
        print(json.dumps(outcome.as_dict(), indent=2))
        return 0 if outcome.passed else 1
    where = args.project_directory.resolve() / "evidence.md"
    if outcome.passed:
        print(f"Recorded a passing agent-attested observation for {outcome.owner_id} in {where}")
        return 0
    print(
        f"Recorded a FAILED observation for {outcome.owner_id} in {where}; not recording it as a pass",
        file=sys.stderr,
    )
    return 1


def _command_doctor(args: argparse.Namespace) -> int:
    try:
        findings = run_doctor(resolve_workspace_root(args.workspace_root))
    except WorkspaceError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2
    for finding in findings:
        print(finding.line())
    return 1 if any(finding.severity == "error" for finding in findings) else 0


def _command_find_roots(args: argparse.Namespace) -> int:
    found = find_workspace_roots(args.search_paths or None, max_depth=args.max_depth)
    for root in found:
        print(root)
    if not found:
        where = ", ".join(str(path) for path in args.search_paths) or "$HOME"
        print(
            f"ERROR: no workspace root found under {where}; ask the user for the path "
            "rather than creating or assuming one",
            file=sys.stderr,
        )
        return 1
    if len(found) > 1:
        print(
            f"ERROR: {len(found)} workspace roots found; that is a defect to resolve, "
            "not a choice to make silently. Ask the user which one is current.",
            file=sys.stderr,
        )
        return 1
    return 0


def _command_search_memory(args: argparse.Namespace) -> int:
    if args.offset < 0 or not 1 <= args.limit <= 20:
        raise WorkspaceError("limit must be between 1 and 20; offset must be nonnegative")
    workspace_root = resolve_workspace_root(args.workspace_root)
    hits = rank_topics(workspace_root, args.query, include_retired=args.include_retired)
    end = args.offset + args.limit
    # The query is not echoed: a title-plus-objective query can be longer than the hits.
    result: dict[str, Any] = {
        "matches": [hit.as_json(workspace_root, verbose=args.verbose) for hit in hits[args.offset:end]],
        "total": len(hits),
        "offset": args.offset,
        "next_offset": end if end < len(hits) else None,
    }
    if args.include_postmortems:
        postmortems = search_postmortems(workspace_root, args.query)
        result["postmortems"] = [
            {"path": str(path.relative_to(workspace_root)), "line": number,
             "excerpt": line[:160], "truncated": len(line) > 160}
            for path, number, line in postmortems[args.offset:end]
        ]
        result["postmortem_total"] = len(postmortems)
    print(json.dumps(result, indent=1))
    if not hits and not result.get("postmortems"):
        # Not an error. A query with no hits is the answer to "is there a lesson about this",
        # and exiting non-zero would make an honest "nothing recorded" look like a failure.
        print(f"No memory matches {args.query!r} under {workspace_root}", file=sys.stderr)
    return 0


def _command_promote_memory(args: argparse.Namespace) -> int:
    workspace_root = resolve_workspace_root(args.workspace_root)
    body = args.body if args.body is not None else _read_body(args.body_file)
    topic_path = workspace_root / "memory" / f"{args.slug}.md"
    existed = topic_path.is_file()
    entry_id = args.entry_id or promotion_entry_id(body)
    duplicate = existed and memory_entry_marker(entry_id, body) in topic_path.read_text(encoding="utf-8")
    creation_gate(workspace_root, args.slug, f"{args.description}\n{args.scope}\n{body}", create=args.create)
    path = amend_memory_topic(
        workspace_root,
        args.slug,
        body=body,
        description=args.description,
        kind=args.kind,
        scope=args.scope,
        sources=args.sources,
        updated=args.updated,
        keywords=args.keywords,
        lock_timeout=args.lock_timeout,
        entry_id=entry_id,
    )
    if duplicate:
        print(
            f"NOTE: entry {entry_id} is already recorded in {args.slug}; nothing was appended and its "
            "sources are unchanged",
            file=sys.stderr,
        )
    # Regenerated after the memory lock is released, never inside it: the rebuild takes the
    # index lock, and these mkdir-based locks are not reentrant across each other's holders.
    rebuild_index(workspace_root, lock_timeout=args.lock_timeout)
    headroom = index_headroom(workspace_root)
    topic_warnings = read_memory_topic(workspace_root, args.slug)["warnings"]
    for warning in [*headroom.pop("warnings"), *topic_warnings]:
        print(f"WARNING: {warning}", file=sys.stderr)
    print(json.dumps({
        "path": str(path), "created": not existed, "duplicate": duplicate, "entry_id": entry_id, **headroom
    }, indent=2))
    return 0


def _command_compact_memory(args: argparse.Namespace) -> int:
    workspace_root = resolve_workspace_root(args.workspace_root)
    rule = args.rule if args.rule is not None else _read_body(args.rule_file)
    outcome = compact_memory_topic(
        workspace_root,
        args.slug,
        rule=rule,
        expected_sha256=args.expected_sha256,
        keywords=args.keywords,
        updated=args.updated,
        lock_timeout=args.lock_timeout,
    )
    rebuild_index(workspace_root, lock_timeout=args.lock_timeout)
    for warning in outcome["warnings"]:
        print(f"WARNING: {warning}", file=sys.stderr)
    print(json.dumps(outcome, indent=2))
    return 0


def _command_migrate_policy(args: argparse.Namespace) -> int:
    outcome = migrate_policy(
        args.project_directory,
        target=args.target,
        apply=args.apply,
        expected_revision=args.expected_revision,
        confirm=args.confirm,
    )
    print(json.dumps(outcome, indent=2, ensure_ascii=False))
    return 0


def _command_edit(args: argparse.Namespace) -> int:
    if args.sections_json is not None:
        if args.section is not None or args.body is not None or args.body_file is not None:
            raise WorkspaceError("--sections-json cannot be combined with --section or body options")
        raw_sections = _read_json_object(args.sections_json)
        if not all(isinstance(key, str) and isinstance(value, str) for key, value in raw_sections.items()):
            raise WorkspaceError("sections JSON must map heading strings to body strings")
        sections = {str(key): str(value) for key, value in raw_sections.items()}
        body = None
    else:
        if args.document == "spec" and args.section is None:
            raise WorkspaceError("spec edit requires --section or --sections-json")
        if args.document in WHOLE_DOCUMENTS and args.section is not None:
            raise WorkspaceError(f"{args.document} edit does not accept --section")
        if args.body is None and args.body_file is None:
            raise WorkspaceError("edit requires --body or --body-file")
        body = args.body if args.body is not None else _read_body(args.body_file)
        sections = {args.section: body} if args.section is not None else None
    _refuse_shrinking_edit(args, body, sections)
    print(json.dumps(edit_document(
        args.project_directory, args.document, expected_sha256=args.expected_sha256,
        body=body if args.document in WHOLE_DOCUMENTS else None, sections=sections,
        lock_timeout=args.lock_timeout,
    ), indent=2))
    return 0


# Below this many characters a document has nothing destructive to lose: a short handoff may
# shrink to a line without the guard standing in the way.
SHRINK_GUARD_MIN_CHARS = 200


def _shrink_refusal(document: str, current: str, replacement: str) -> str | None:
    """The refusal for an edit that cuts a document to less than half, or None when it may proceed."""
    if len(current) < SHRINK_GUARD_MIN_CHARS or 2 * len(replacement) >= len(current):
        return None
    return (
        f"refusing to edit {document}: it would shrink from {len(current)} to {len(replacement)} characters, "
        "less than half; pass --force to write it anyway"
    )


def _refuse_shrinking_edit(
    args: argparse.Namespace, body: str | None, sections: dict[str, str] | None
) -> None:
    """Refuse a drastic shrink before it is written, unless --force; a stale token keeps its own error."""
    if args.force:
        return
    path = _managed_path(args.project_directory, args.document)
    if not path.is_file():
        return
    current = read_text(path, preserve_newlines=True)
    if document_sha256(current) != args.expected_sha256:
        return
    replacement = _replacement(
        args.document, current, body if args.document in WHOLE_DOCUMENTS else None, sections
    )
    refusal = _shrink_refusal(args.document, current, replacement)
    if refusal is not None:
        raise WorkspaceError(refusal)


def _command_migrate(args: argparse.Namespace) -> int:
    if args.layout:
        lines, findings = migrate_layout(args.project_directory, apply=args.apply)
        for line in lines:
            print(line)
        for finding in findings:
            print(finding.line())
        return 1 if any(finding.severity == "error" for finding in findings) else 0
    if args.apply:
        print(apply_migration(args.project_directory, lock_timeout=args.lock_timeout))
        return 0
    candidate = migration_candidate(args.project_directory.resolve())
    report = validate_v3_state(
        candidate,
        args.project_directory.resolve(),
        close=candidate.get("status") == "DONE",
        check_files=True,
    )
    print(json.dumps(candidate, indent=2, ensure_ascii=False))
    if report.errors:
        print("\nMigration preview requires reconciliation:", file=sys.stderr)
        for error in report.errors:
            print(f"ERROR: {error}", file=sys.stderr)
        return 1
    return 0


_COMMANDS = {
    "append": _command_append,
    "close": _command_close,
    "commit": _command_commit,
    "compact-memory": _command_compact_memory,
    "context": _command_context,
    "doctor": _command_doctor,
    "edit": _command_edit,
    "find-roots": _command_find_roots,
    "find-similar": _command_find_similar,
    "follow-up": _command_follow_up,
    "init": _command_init,
    "list-projects": _command_list_projects,
    "migrate": _command_migrate,
    "migrate-policy": _command_migrate_policy,
    "promote-memory": _command_promote_memory,
    "read": _command_read,
    "read-memory": _command_read_memory,
    "rebuild-index": _command_rebuild_index,
    "record-observation": _command_record_observation,
    "retire-memory": _command_retire_memory,
    "search-memory": _command_search_memory,
    "show-graph": _command_show_graph,
    "stage": _command_stage,
    "start": _command_start,
    "suggest-tags": _command_suggest_tags,
    "tag": _command_tag,
    "task": _command_task,
    "unlock": _command_unlock,
    "update": _command_update,
    "workflow": _command_workflow,
}

def _start_with_mode(args: argparse.Namespace) -> "int | None":
    """`start --mode lightweight --opt-in-text`: find, create or resume the project, then opt it in.

    A look-alike on the same repository is resumed; several, or one elsewhere, mean a new project that names them
    as acknowledged. Without the two flags, `start` runs as before.
    """
    if args.mode is None and args.opt_in_text is None:
        return None
    if args.mode is None or args.opt_in_text is None:
        raise WorkspaceError("start --mode lightweight and --opt-in-text go together; give both or neither")
    problems = marker_safe_errors(args.opt_in_text)
    if problems:
        raise WorkspaceError(problems[0])
    found, extras = _lightweight_project(args)
    if found is None:
        print(json.dumps(extras, indent=2))
        return 1 if extras["candidates"] else 0
    state = load_json(found / "project.json")
    request = {
        "expected_revision": state["revision"], "options": {"mode": "lightweight"}, "opt_in_text": args.opt_in_text,
    }
    opted = apply_opt_in(found, request)
    result, code = start_project(None, project_dir=found, lock_timeout=args.lock_timeout)
    result.update(extras)
    result["opt_in"] = {"opt_in": opted["opt_in"], "replayed": opted["replayed"]}
    for warning in result.get("warnings", []):
        print(f"WARNING: {warning}", file=sys.stderr)
    print(json.dumps(result, indent=2))
    return code


def _lightweight_project(args: argparse.Namespace) -> "tuple[Path | None, dict[str, Any]]":
    """The project a lightweight start opts in, with what the result adds; None with the candidates when none."""
    if args.project_dir is not None:
        return args.project_dir.resolve(), {}
    found, _ = start_project(
        args.workspace_root, title=args.title, working_directory=args.working_directory, create=args.create,
        create_root=args.create_root, briefing=args.briefing, lock_timeout=args.lock_timeout, tags=args.tag or None,
    )
    if "project_dir" in found:
        return Path(found["project_dir"]), {key: found[key] for key in ("matched", "warnings") if key in found}
    if not (found["candidates"] and args.create):
        return None, found
    acknowledged = [candidate["project"] for candidate in found["candidates"]]
    created, warnings = init_project(
        resolve_workspace_root(args.workspace_root), args.title, args.working_directory, acknowledged=acknowledged,
        lock_timeout=args.lock_timeout, briefing=args.briefing, tags=require_new_tags(args.tag),
    )
    return created, {"acknowledged": acknowledged, **({"warnings": warnings} if warnings else {})}


def _migrate_policy_command(args: argparse.Namespace) -> "int | None":
    """`migrate-policy --to 7`; `--to 2` needs its target and falls through to the policy-2 path."""
    if args.to == 2:
        if args.target is None:
            raise WorkspaceError("migrate-policy --to 2 needs --target, the delivery target to record")
        return None
    if args.target is not None:
        raise WorkspaceError("--target is read only with --to 2; policy 7 keeps the delivery target")
    outcome = migrate_policy_seven(
        args.project_directory, apply=args.apply, expected_revision=args.expected_revision, confirm=args.confirm
    )
    print(json.dumps(outcome, indent=2, ensure_ascii=False))
    return 0


FOLLOW_UP_NO_SOURCE = (
    "follow-up --agreement standing:<id> needs the source project's project.json to check the opt-in, but {path} "
    "holds none; send the user's words as the agreement"
)


def _follow_up_command(args: argparse.Namespace) -> "int | None":
    """`follow-up --agreement standing:<id>`: check the standing consent on the source, then run as usual (R-FU1).

    The agreement the follow-up records becomes the citation of the opt-in, in place of the user's words. A standing
    form whose source has no project file is refused: there is no opt-in to check. Any other agreement falls through.
    """
    agreement = args.agreement
    if not (isinstance(agreement, str) and agreement.startswith(STANDING_PREFIX)):
        return None
    source = args.project_directory / "project.json"
    if not source.is_file():
        raise WorkspaceError(FOLLOW_UP_NO_SOURCE.format(path=args.project_directory))
    confirmation = standing_confirmation(load_json(source), agreement[len(STANDING_PREFIX):].strip())
    args.agreement = f"{confirmation['source']}: {confirmation['response']}"
    return None


# Commands with a handler of their own, tried before `_run`; a handler returns None to fall through to it.
REGISTERED = {
    "start": _start_with_mode, "migrate-policy": _migrate_policy_command, "follow-up": _follow_up_command,
}


def _run_registered(args: argparse.Namespace) -> "int | None":
    handler = REGISTERED.get(args.command)
    return handler(args) if handler is not None else None


def main() -> int:
    parser = _build_parser()
    options, command_argv = _split_at_separator(list(sys.argv[1:]))
    args = parser.parse_args(options)
    # c7: a relative project argument such as `.` keeps an empty basename, which state validation
    # compares against the `project` field. Resolve once here, before dispatch and before the
    # invocation line, so every project-scoped command sees the absolute directory.
    if isinstance(getattr(args, "project_directory", None), Path):
        args.project_directory = args.project_directory.expanduser().resolve()
    skew = launcher_version_warning()
    if skew:
        print(f"WARNING: {skew}", file=sys.stderr)
    # The line is written last, after the command printed its result: a retro reads refusals from it,
    # and a log that could fail a command would be read by nobody.
    invocation = Invocation("research-project", args)
    try:
        code = _run_registered(args)
        code = _run(parser, args, command_argv) if code is None else code
    except (CloseOperationError, OperationError) as error:
        print(json.dumps(error.result, indent=2))
        print(f"ERROR: {error}", file=sys.stderr)
        invocation.record(1, error)
        return 1
    except WorkspaceError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        invocation.record(1, error)
        return 1
    except Exception as error:
        invocation.record(1, error)
        raise
    invocation.record(code)
    return code


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())

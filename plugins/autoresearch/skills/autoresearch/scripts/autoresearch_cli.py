#!/usr/bin/env python3
"""Run autoresearch campaigns: score code changes with a pinned evaluator and record every decision."""

import argparse
import json
import os
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, NamedTuple

from autoresearch_authority import check_worker, require_operator
from autoresearch_errors import AutoresearchError, RefusedError, error_payload
from autoresearch_workspace import WORKSPACE_VARIABLE
from autoresearch_workspace import resolve_workspace as workspace_path

Role = Literal["operator", "worker", "both", "free"]

PROG = "autoresearch"
MANIFEST = Path(__file__).resolve().parents[3] / ".claude-plugin/plugin.json"
# Exit code of section 4.10 for an internal error; the other classes live in autoresearch_errors.
EXIT_INTERNAL = 1
# A pointer is written for a target repository's instruction file; its kind is that file's stem.
POINTER_KINDS = tuple(name.removesuffix(".md").lower() for name in ("CLAUDE.md", "AGENTS.md"))


@dataclass(frozen=True)
class Context:
    """What a handler may read besides its arguments: injected so tests never touch the real clock."""

    workspace: Path | None
    env: Mapping[str, str]
    now: Callable[[], datetime] = field(default=lambda: datetime.now(UTC))
    cwd: Path = field(default_factory=Path.cwd)


Handler = Callable[[argparse.Namespace, Context], dict[str, Any]]


class CommandSpec(NamedTuple):
    role: Role
    handler: Handler


class CommandNotImplementedError(AutoresearchError):
    exit_code = EXIT_INTERNAL

    def __init__(self, command: str) -> None:
        super().__init__("not_implemented", f"{command} is not implemented yet", {"command": command})


def not_implemented(arguments: argparse.Namespace, context: Context) -> dict[str, Any]:
    """The handler of every command its owning task has not registered yet."""
    raise CommandNotImplementedError(arguments.command)


# Argument tables: a plain argument is (flags, options); a Group is a mutually exclusive set of them.
Argument = tuple[tuple[str, ...], dict[str, Any]]


class Group(NamedTuple):
    required: bool
    arguments: tuple[Argument, ...]


CAMPAIGN: Argument = (("--campaign",), {"required": True, "metavar": "C"})
OPTIONAL_CAMPAIGN: Argument = (("--campaign",), {"metavar": "C"})
BRANCH: Argument = (("--branch",), {"metavar": "B"})
REASON: Argument = (("--reason",), {"metavar": "TEXT"})


class CommandDefinition(NamedTuple):
    role: Role
    help: str
    arguments: tuple[Argument | Group, ...] = ()


DEFINITIONS: dict[str, CommandDefinition] = {
    "init": CommandDefinition(
        "operator",
        "freeze a contract and establish the baseline",
        (
            (("--contract",), {"required": True, "type": Path, "metavar": "PATH"}),
            (("--repo",), {"required": True, "type": Path, "metavar": "PATH"}),
            (("--campaign-id",), {"metavar": "ID"}),
            (("--no-baseline",), {"action": "store_true"}),
        ),
    ),
    "run": CommandDefinition(
        "operator",
        "run the campaign's workers until a stop condition",
        (CAMPAIGN, (("--max-attempts",), {"type": int, "metavar": "N"})),
    ),
    "attempt": CommandDefinition(
        "operator",
        "open an interactive attempt, or close one",
        (CAMPAIGN, BRANCH, (("--close",), {"metavar": "ATTEMPT"}), REASON),
    ),
    "evaluate": CommandDefinition(
        "operator",
        "evaluate a submission, the baseline, the final inputs or a repeat",
        (
            CAMPAIGN,
            Group(
                True,
                (
                    (("--submission",), {"metavar": "S"}),
                    (("--baseline",), {"action": "store_true"}),
                    (("--final",), {"action": "store_true"}),
                    (("--repeat",), {"metavar": "EVAL"}),
                ),
            ),
        ),
    ),
    "poll": CommandDefinition("operator", "advance asynchronous evaluations", (OPTIONAL_CAMPAIGN,)),
    "status": CommandDefinition("both", "show campaign status, or the attempt's view", (OPTIONAL_CAMPAIGN,)),
    "pause": CommandDefinition("operator", "pause a campaign or one branch", (CAMPAIGN, BRANCH, REASON)),
    "resume": CommandDefinition(
        "operator",
        "resume a paused campaign or branch, or open a new comparison segment",
        (CAMPAIGN, BRANCH, (("--new-segment",), {"action": "store_true"}), (("--base",), {"metavar": "REV"})),
    ),
    "cancel": CommandDefinition("operator", "cancel a campaign", (CAMPAIGN, REASON)),
    "answer": CommandDefinition(
        "operator",
        "answer a blocked branch's question",
        (
            CAMPAIGN,
            (("--branch",), {"required": True, "metavar": "B"}),
            Group(True, ((("--text",), {"metavar": "TEXT"}), (("--file",), {"type": Path, "metavar": "PATH"}))),
        ),
    ),
    "recover": CommandDefinition("operator", "repair the ledger tail and reconcile live work", (CAMPAIGN,)),
    "report": CommandDefinition(
        "operator",
        "print or write the completion report",
        (
            CAMPAIGN,
            (("--format",), {"choices": ("json", "markdown"), "default": "json", "metavar": "FMT"}),
            (("--write",), {"action": "store_true"}),
        ),
    ),
    "compare": CommandDefinition(
        "operator",
        "compare finished campaigns by policy, host and model",
        ((("--task",), {"metavar": "T"}), (("--campaign",), {"action": "append", "metavar": "C"})),
    ),
    "retro": CommandDefinition(
        "operator",
        "run one retrospective pass for a profile",
        ((("--profile",), {"required": True, "metavar": "NAME"}), (("--dry-run",), {"action": "store_true"})),
    ),
    "pointer": CommandDefinition(
        "free",
        "print the pointer section for a repository instruction file",
        ((("--for",), {"dest": "kind", "choices": POINTER_KINDS, "default": POINTER_KINDS[0], "metavar": "KIND"}),),
    ),
    "optimizer-random": CommandDefinition("free", "reference random-search optimizer (one request on stdin)"),
    "submit": CommandDefinition(
        "worker",
        "submit the attempt's commit for evaluation",
        (
            (("--commit",), {"metavar": "REV"}),
            (("--hypothesis",), {"metavar": "TEXT"}),
            (("--artifact",), {"action": "append", "type": Path, "metavar": "PATH"}),
        ),
    ),
    "dev-score": CommandDefinition(
        "worker", "score the working tree on development inputs", ((("--workload",), {"metavar": "NAME"}),)
    ),
    "ask": CommandDefinition(
        "worker", "block the branch on a question for the operator", ((("--question",), {"required": True}),)
    ),
}


def recover_command(arguments: argparse.Namespace, context: Context) -> dict[str, Any]:
    from autoresearch_recover import recover

    return recover(context, arguments.campaign)


def init_command(arguments: argparse.Namespace, context: Context) -> dict[str, Any]:
    from autoresearch_contract import init_command as handler

    return handler(arguments, context)


def status_command(arguments: argparse.Namespace, context: Context) -> dict[str, Any]:
    from autoresearch_report import status_command as handler

    return handler(arguments, context)


def attempt_command(arguments: argparse.Namespace, context: Context) -> dict[str, Any]:
    from autoresearch_runner import attempt_command as handler

    return handler(arguments, context)


def evaluate_command(arguments: argparse.Namespace, context: Context) -> dict[str, Any]:
    from autoresearch_evaluate import evaluate_command as handler

    return handler(arguments, context)


def submit_command(arguments: argparse.Namespace, context: Context) -> dict[str, Any]:
    from autoresearch_submit import submit_command as handler

    return handler(arguments, context)


def dev_score_command(arguments: argparse.Namespace, context: Context) -> dict[str, Any]:
    from autoresearch_submit import dev_score_command as handler

    return handler(arguments, context)


def ask_command(arguments: argparse.Namespace, context: Context) -> dict[str, Any]:
    from autoresearch_submit import ask_command as handler

    return handler(arguments, context)


def _runner(name: str) -> Handler:
    """A handler that imports `autoresearch_runner` on call (keeps `--help` fast)."""

    def handler(arguments: argparse.Namespace, context: Context) -> dict[str, Any]:
        import autoresearch_runner

        return getattr(autoresearch_runner, name)(arguments, context)

    return handler


def poll_command(arguments: argparse.Namespace, context: Context) -> dict[str, Any]:
    from autoresearch_backend import poll_command as handler

    return handler(arguments, context)


def report_command(arguments: argparse.Namespace, context: Context) -> dict[str, Any]:
    from autoresearch_report import report_command as handler

    return handler(arguments, context)


def compare_command(arguments: argparse.Namespace, context: Context) -> dict[str, Any]:
    from autoresearch_report import compare_command as handler

    return handler(arguments, context)


def pointer_command(arguments: argparse.Namespace, context: Context) -> dict[str, Any]:
    from autoresearch_report import pointer_command as handler

    return handler(arguments, context)


def retro_command(arguments: argparse.Namespace, context: Context) -> dict[str, Any]:
    from autoresearch_retro import retro

    return retro(context, arguments.profile, dry_run=arguments.dry_run)


HANDLERS: dict[str, Handler] = {
    "retro": retro_command,
    "run": _runner("run_command"),
    "pause": _runner("pause_command"),
    "resume": _runner("resume_command"),
    "cancel": _runner("cancel_command"),
    "answer": _runner("answer_command"),
    "report": report_command,
    "compare": compare_command,
    "poll": poll_command,
    "pointer": pointer_command,
    "recover": recover_command,
    "init": init_command,
    "status": status_command,
    "attempt": attempt_command,
    "evaluate": evaluate_command,
    "submit": submit_command,
    "dev-score": dev_score_command,
    "ask": ask_command,
}

COMMANDS: dict[str, CommandSpec] = {
    name: CommandSpec(definition.role, HANDLERS.get(name, not_implemented)) for name, definition in DEFINITIONS.items()
}


def plugin_version(manifest: Path = MANIFEST) -> str:
    """The version in the plugin manifest, or "unknown" when the manifest cannot be read."""
    try:
        return str(json.loads(manifest.read_text(encoding="utf-8"))["version"])
    except (OSError, ValueError, KeyError, TypeError):
        return "unknown"


def _add_arguments(parser: argparse.ArgumentParser, arguments: Sequence[Argument | Group]) -> None:
    for argument in arguments:
        if isinstance(argument, Group):
            group = parser.add_mutually_exclusive_group(required=argument.required)
            for flags, options in argument.arguments:
                group.add_argument(*flags, **options)
        else:
            flags, options = argument
            parser.add_argument(*flags, **options)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=PROG, description=__doc__)
    parser.add_argument("--version", action="version", version=f"{PROG} {plugin_version()}")
    parser.add_argument(
        "--workspace",
        type=Path,
        metavar="PATH",
        help=f"campaign workspace (default: ${WORKSPACE_VARIABLE}); never inside the target checkout",
    )
    commands = parser.add_subparsers(dest="command", required=True, metavar="<command>")
    for name, definition in DEFINITIONS.items():
        subparser = commands.add_parser(name, help=f"{definition.help} ({definition.role})")
        _add_arguments(subparser, definition.arguments)
    return parser


def resolve_workspace(flag: Path | None, env: Mapping[str, str], role: Role) -> Path | None:
    """The workspace a command runs against: `--workspace`, else the environment, else a refusal.

    A free command needs none. A worker command runs inside an attempt, whose environment names the
    workspace, and refuses a flag that names another one.
    """
    if role == "free":
        return None
    variable = env.get(WORKSPACE_VARIABLE) or None
    if role == "worker" and flag is not None and variable is not None and Path(variable) != flag:
        raise RefusedError(
            "workspace_mismatch",
            f"--workspace {flag} differs from {WORKSPACE_VARIABLE}={variable}",
            {"flag": str(flag), "environment": variable},
        )
    return workspace_path(flag, env)


def _emit(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, sort_keys=True) + "\n")


def main(argv: list[str] | None = None, env: Mapping[str, str] | None = None) -> int:
    arguments = build_parser().parse_args(argv)
    environment = os.environ if env is None else env
    if arguments.command == "optimizer-random":  # the protocol's one JSON answer, not the CLI envelope
        from autoresearch_optimizer import serve_stdio

        return serve_stdio(sys.stdin, sys.stdout)
    spec = COMMANDS[arguments.command]
    try:
        if spec.role == "operator":
            require_operator(environment)
        workspace = resolve_workspace(arguments.workspace, environment, spec.role)
        if spec.role == "worker" and workspace is not None:
            check_worker(workspace, environment, late_ok=arguments.command == "submit")
        result = spec.handler(arguments, Context(workspace=workspace, env=environment))
    except AutoresearchError as error:
        print(f"{PROG} {arguments.command}: {error}", file=sys.stderr)
        _emit({"ok": False, "command": arguments.command, "error": error_payload(error)})
        return error.exit_code
    _emit({"ok": True, "command": arguments.command, **result})
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())

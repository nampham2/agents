"""Host adapters (catalogue entry T08): the only module that names a host.

T05 lands the per-host contract defaults and capabilities that contract validation needs, and the
`--version` probe recorded at freeze; T08 adds the argv templates of section 4.9, the worker
environment, usage parsing and the transcript location. The usage field names are an assumption
(D-USAGE-FIELDS): parsing is tolerant, and anything it cannot read gives None, which keeps the
attempt's whole reservation as its charge. A successful exit never implies a valid submission.
"""

import json
import math
import os
import re
import shutil
import subprocess
import uuid
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, NamedTuple

from autoresearch_errors import ConfigError

NO_HOST = "none"
DEFAULT_HOST = "claude"
VERSION_TIMEOUT_SECONDS = 10.0


class HostDefaults(NamedTuple):
    tools: tuple[str, ...]
    allows_bypass: bool


HOSTS: dict[str, HostDefaults] = {
    "claude": HostDefaults(("Bash", "Read", "Edit", "Write", "Glob", "Grep"), True),
    "pi": HostDefaults(("read", "bash", "edit", "write"), False),
}
HOST_NAMES = (*HOSTS, NO_HOST)


# Flags of either host that set permissions or the tool set. The adapter writes them from
# `host.permission` and `host.tools`; in `host.extra_args` they would override that choice, so
# contract validation refuses them, in the `--flag value` and the `--flag=value` spelling alike.
PERMISSION_AND_TOOL_FLAGS = frozenset(
    {
        "--dangerously-skip-permissions",
        "--permission-mode",
        "--permission-prompts",
        "--allowedTools",
        "--allowed-tools",
        "--disallowedTools",
        "--disallowed-tools",
        "--settings",
        "--tools",
        "-t",
        "--no-tools",
        "--no-builtin-tools",
        "--exclude-tools",
    }
)


def reserved_flag(arguments: list[str]) -> str | None:
    """The first of `arguments` that sets permissions or tools (its flag name), or None."""
    for argument in arguments:
        name = argument.split("=", 1)[0]
        if name in PERMISSION_AND_TOOL_FLAGS:
            return name
    return None


def default_tools(name: str) -> list[str]:
    """The tool allowlist a contract gets when it names none; empty for `none`."""
    return list(HOSTS[name].tools) if name in HOSTS else []


def allows_bypass(name: str) -> bool:
    return name in HOSTS and HOSTS[name].allows_bypass


def host_version(name: str) -> str | None:
    """`<exe> --version` output, or None for `none`, a missing executable or a failing probe."""
    executable = shutil.which(name, path=os.environ.get("PATH")) if name in HOSTS else None
    if executable is None:
        return None
    try:
        completed = subprocess.run(
            [executable, "--version"],
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=VERSION_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    text = completed.stdout.decode("utf-8", "replace").strip()
    return text if completed.returncode == 0 and text else None


class Usage(NamedTuple):
    """What one host session reports it used; charged tokens are input + output + cache write."""

    input_tokens: int
    output_tokens: int
    cache_write_tokens: int
    cache_read_tokens: int
    cost_usd: float | None
    turns: int | None
    session_id: str | None


WORKER_PREFIX = "AUTORESEARCH_"


def worker_env(
    base: Mapping[str, str],
    *,
    workspace: Path,
    campaign: str,
    token: str,
    bin_path: Path,
    identity: Mapping[str, str],
) -> dict[str, str]:
    """The operator environment minus every `AUTORESEARCH_*` variable, plus the worker's (section 4.9)."""
    env = {key: value for key, value in base.items() if not key.startswith(WORKER_PREFIX)}
    env.update(
        AUTORESEARCH_WORKSPACE=str(workspace),
        AUTORESEARCH_CAMPAIGN=campaign,
        AUTORESEARCH_ATTEMPT=token,
        AUTORESEARCH_BIN=str(bin_path),
        GIT_AUTHOR_NAME=identity["name"],
        GIT_COMMITTER_NAME=identity["name"],
        GIT_AUTHOR_EMAIL=identity["email"],
        GIT_COMMITTER_EMAIL=identity["email"],
    )
    return env


def _count(value: Any) -> int:
    finite = isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
    return int(value) if finite else 0


def _money(value: Any) -> float | None:
    finite = isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
    return float(value) if finite else None


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _options(pairs: list[tuple[str, Any]]) -> list[str]:
    """`[flag, value]` for every pair whose value is set."""
    return [item for flag, value in pairs if value for item in (flag, str(value))]


def _slug(cwd: Path) -> str:
    return re.sub(r"[^A-Za-z0-9]", "-", str(cwd))


def _claude_argv(attempt: dict[str, Any], host: dict[str, Any], prompt: str, resume: str | None) -> list[str]:
    session = ["--resume", resume] if resume else ["--session-id", str(attempt["session_id"])]
    argv = ["claude", "-p", prompt, "--output-format", "json", "--max-turns", str(host["max_turns"])]
    argv += [*session, "--permission-prompts", "none", "--allowedTools", ",".join(host["tools"])]
    if host["permission"] == "bypass":
        argv += ["--permission-mode", "bypassPermissions"]
    argv += _options([("--model", host["model"]), ("--effort", host["thinking"]), ("--plugin-dir", host["plugin_dir"])])
    return [*argv, *host["extra_args"]]


def _claude_usage(stdout: bytes) -> Usage | None:
    try:
        document = json.loads(stdout)
    except ValueError:
        return None
    usage = document.get("usage") if isinstance(document, dict) else None
    if not isinstance(usage, dict):
        return None
    return Usage(
        _count(usage.get("input_tokens")),
        _count(usage.get("output_tokens")),
        _count(usage.get("cache_creation_input_tokens")),
        _count(usage.get("cache_read_input_tokens")),
        _money(document.get("total_cost_usd")),
        document.get("num_turns") if isinstance(document.get("num_turns"), int) else None,
        _text(document.get("session_id")),
    )


def _claude_transcript(cwd: Path, session: str | None) -> str | None:
    return None if session is None else f"~/.claude/projects/{_slug(cwd)}/{session}.jsonl"


def _refuse_bypass(host: dict[str, Any]) -> None:
    if host["permission"] == "bypass":
        raise ConfigError("contract_invalid", "host.permission bypass is not available for pi", {"field": "host"})


def _pi_argv(attempt: dict[str, Any], host: dict[str, Any], prompt: str, resume: str | None) -> list[str]:
    _refuse_bypass(host)
    session = resume or attempt["session_id"]
    argv = ["pi", "-p", "--mode", "json", *(["--session-id", session] if session else ["--no-session"])]
    argv += ["--tools", ",".join(host["tools"])]
    argv += _options([("--model", host["model"]), ("--thinking", host["thinking"]), ("--skill", host["skill_path"])])
    return [*argv, *host["extra_args"], "--", prompt]


def _json_lines(stdout: bytes) -> list[dict[str, Any]]:
    items = []
    for line in stdout.splitlines():
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict):
            items.append(item)
    return items


def _assistant_usage(item: dict[str, Any]) -> dict[str, Any] | None:
    message = item.get("message")
    if item.get("type") != "message_end" or not isinstance(message, dict) or message.get("role") != "assistant":
        return None
    usage = message.get("usage")
    return usage if isinstance(usage, dict) else None


def _pi_usage(stdout: bytes) -> Usage | None:
    items = _json_lines(stdout)
    session = next((_text(item.get("id")) for item in items if item.get("type") == "session"), None)
    usages = [usage for usage in map(_assistant_usage, items) if usage is not None]
    if not usages:
        return None
    costs = [_money((usage.get("cost") or {}).get("total")) for usage in usages if isinstance(usage.get("cost"), dict)]
    known = [cost for cost in costs if cost is not None]
    return Usage(
        sum(_count(usage.get("input")) for usage in usages),
        sum(_count(usage.get("output")) for usage in usages),
        sum(_count(usage.get("cacheWrite")) for usage in usages),
        sum(_count(usage.get("cacheRead")) for usage in usages),
        round(sum(known), 6) if known else None,
        len(usages),
        session,
    )


def _pi_transcript(cwd: Path, session: str | None) -> str | None:
    # Assumed layout (confirmed by the real-host smoke): sessions are kept per working directory.
    return None if session is None else f"~/.pi/agent/sessions/--{_slug(cwd).strip('-')}--/*_{session}.jsonl"


class HostAdapter(NamedTuple):
    """One host: argv for an attempt, usage from its stdout, where its transcript lives."""

    name: str
    build_argv: Callable[[dict[str, Any], dict[str, Any], str, str | None], list[str]]
    parse: Callable[[bytes], Usage | None]
    locate: Callable[[Path, str | None], str | None]
    always_session: bool

    def argv(self, attempt: dict[str, Any], contract_host: dict[str, Any], prompt: str, resume_session: str | None):
        """The argv of section 4.9; `resume_session` continues that session instead of a fresh one."""
        return self.build_argv(attempt, contract_host, prompt, resume_session)

    def parse_usage(self, stdout: bytes) -> Usage | None:
        return self.parse(stdout)

    def session_id(self, contract_host: dict[str, Any]) -> str | None:
        """A fresh session id, or None when the session is not persisted."""
        return str(uuid.uuid4()) if self.always_session or contract_host["persist_session"] else None

    def transcript(self, cwd: Path, session: str | None) -> str | None:
        return self.locate(cwd, session)


ADAPTERS: dict[str, HostAdapter] = {
    "claude": HostAdapter("claude", _claude_argv, _claude_usage, _claude_transcript, True),
    "pi": HostAdapter("pi", _pi_argv, _pi_usage, _pi_transcript, False),
}

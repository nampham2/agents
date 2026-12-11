"""The host adapter: one record per agent host, and the only module that spells a host's layout.

Every other module asks this table for a host's session variables, transcript root, session
readers, resume command, config root and whether its transcripts carry a tool-call tally. A host
key is a persisted identifier: checkpoints store it, so the keys keep their historical spelling.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any, Callable

PROMPT_CHARS = 140
CWD_SCAN_BYTES = 200_000
MENTION = re.compile(rb"workspace/(\d{4}-\d{2}-\d{2}-\d{3})")
CWD = re.compile(rb'"cwd":"([^"]+)"')
# Only a write command proves work on the project. A read (context, read, list-projects) does not.
WRITE_COMMAND = re.compile(
    rb"research-project\s+(?:init|workflow|update|edit|append|task|close|commit|record-evidence"
    rb"|record-observation|stage)\s+(?:\S*/)?workspace/(\d{4}-\d{2}-\d{2}-\d{3})"
)

SessionEntry = dict[str, Any]
SessionFiles = Callable[[Path], list[Path]]
ReadSession = Callable[[Path], "SessionEntry | None"]
SessionLabels = Callable[[Path], dict[str, str]]
ConfigRoot = Callable[[], Path]


@dataclass(frozen=True)
class Host:
    """One agent host's layout. The layout readers are callables because the layouts differ."""

    key: str
    session_variables: tuple[str, ...]
    transcript_root: Path
    session_files: SessionFiles
    read_session: ReadSession
    running: SessionLabels
    prompts: SessionLabels
    resume_command: str
    config_root: ConfigRoot
    tool_call_tally: bool


def _mentions(data: bytes) -> dict[str, int]:
    counts: dict[str, int] = {}
    for found in MENTION.findall(data):
        name = found.decode()
        counts[name] = counts.get(name, 0) + 1
    return counts


def _commanded(data: bytes) -> set[str]:
    return {found.decode() for found in WRITE_COMMAND.findall(data)}


def _running(root: Path) -> dict[str, str]:
    running: dict[str, str] = {}
    for path in (root / "sessions").glob("*.json"):
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(value, dict) and isinstance(value.get("sessionId"), str):
            status = value.get("status")
            running[value["sessionId"]] = status if isinstance(status, str) and status else "running"
    return running


def _prompts(root: Path) -> dict[str, str]:
    """Last prompt of each session, to label it. A line that cannot be read is skipped."""
    latest: dict[str, tuple[int, str]] = {}
    try:
        text = (root / "history.jsonl").read_text(encoding="utf-8")
    except (OSError, ValueError):
        return {}
    for line in text.splitlines():
        try:
            value = json.loads(line)
            session, stamp = value["sessionId"], int(value.get("timestamp") or 0)
        except (ValueError, KeyError, TypeError):
            continue
        if stamp >= latest.get(session, (0, ""))[0]:
            display = value.get("display")
            latest[session] = (stamp, display[:PROMPT_CHARS] if isinstance(display, str) else "")
    return {session: label for session, (_, label) in latest.items()}


def _no_labels(root: Path) -> dict[str, str]:
    return {}


def _claude_session_files(root: Path) -> list[Path]:
    return sorted((root / "projects").glob("*/*.jsonl"))


def _read_claude_session(path: Path) -> "SessionEntry | None":
    try:
        info = path.stat()
        data = path.read_bytes()
    except OSError:
        return None
    cwd = CWD.search(data[:CWD_SCAN_BYTES])
    return {
        "id": path.stem,
        "cwd": cwd.group(1).decode("utf-8", "replace") if cwd else "",
        "mentions": _mentions(data),
        "commanded": _commanded(data),
        "last": info.st_mtime,
    }


def _pi_header(data: bytes) -> "dict[str, Any] | None":
    """Read the session header from the first JSONL line, or None when it is unusable."""
    try:
        header = json.loads(data.splitlines()[0])
    except (IndexError, ValueError):
        return None
    if not isinstance(header, dict) or header.get("type") != "session":
        return None
    identity = header.get("id")
    if not isinstance(identity, str) or not identity:
        return None
    if not isinstance(header.get("cwd"), str):
        header["cwd"] = ""
    return header


def _user_text(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = [
            block.get("text")
            for block in content
            if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
        ]
        return " ".join(parts).strip()
    return ""


def _pi_prompt(data: bytes) -> str:
    """The last user message in a session transcript, trimmed for a row label."""
    prompt = ""
    for line in data.splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict) or entry.get("type") != "message":
            continue
        message = entry.get("message")
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        text = _user_text(message.get("content"))
        if text:
            prompt = text[:PROMPT_CHARS]
    return prompt


def _pi_session_files(root: Path) -> list[Path]:
    return sorted((root / "sessions").glob("*/*.jsonl"))


def _read_pi_session(path: Path) -> "SessionEntry | None":
    try:
        info = path.stat()
        data = path.read_bytes()
    except OSError:
        return None
    header = _pi_header(data)
    if header is None:
        return None
    return {
        "id": header["id"],
        "cwd": header["cwd"],
        "prompt": _pi_prompt(data),
        "running": "",
        "mentions": _mentions(data),
        "commanded": _commanded(data),
        "last": info.st_mtime,
    }


def _config_root(variable: str, default_name: str) -> Path:
    return Path(os.environ.get(variable) or Path.home() / default_name)


CLAUDE = Host(
    key="claude",
    session_variables=("CLAUDE_CODE_SESSION_ID",),
    transcript_root=Path("~/.claude"),
    session_files=_claude_session_files,
    read_session=_read_claude_session,
    running=_running,
    prompts=_prompts,
    resume_command="claude --resume {id}",
    config_root=partial(_config_root, "CLAUDE_CONFIG_DIR", ".claude"),
    tool_call_tally=True,
)

PI = Host(
    key="pi",
    session_variables=("PI_SESSION_ID",),
    transcript_root=Path("~/.pi/agent"),
    session_files=_pi_session_files,
    read_session=_read_pi_session,
    running=_no_labels,
    prompts=_no_labels,
    resume_command="pi --session {id}",
    config_root=partial(_config_root, "PI_CONFIG_DIR", ".pi"),
    tool_call_tally=False,
)

# Session-variable precedence: Pi first, because a Pi session can inherit a Claude variable from
# its parent shell. The tuple also fixes the order the lookup helpers list the valid keys in.
HOSTS = (PI, CLAUDE)


def host(key: str) -> "Host | None":
    """The host with this persisted key, or None when the key names no supported host."""
    for candidate in HOSTS:
        if candidate.key == key:
            return candidate
    return None


def host_keys() -> tuple[str, ...]:
    """Every supported host key, in table order."""
    return tuple(candidate.key for candidate in HOSTS)


def tally_host() -> Host:
    """The one host whose transcripts carry a tool-call tally."""
    return next(candidate for candidate in HOSTS if candidate.tool_call_tally)


def parse_transcript_dir(value: str) -> tuple[str, Path]:
    """Split one `HOST=PATH` value, validating the host against the table."""
    key, separator, path = value.partition("=")
    if not separator or not key or not path:
        raise ValueError(f"expected HOST=PATH, got {value!r}")
    if host(key) is None:
        raise ValueError(f"unknown host {key!r}; valid hosts: {', '.join(host_keys())}")
    return key, Path(path)


def transcript_dirs(values: "list[str] | tuple[str, ...]") -> dict[str, Path]:
    """Collect repeated `HOST=PATH` values, refusing a second value for one host."""
    found: dict[str, Path] = {}
    for value in values:
        key, path = parse_transcript_dir(value)
        if key in found:
            raise ValueError(f"host {key!r} given more than once; valid hosts: {', '.join(host_keys())}")
        found[key] = path
    return found

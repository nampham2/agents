"""Read-only model behind the research dashboard.

`build_model` turns one workspace root into the JSON the page shows. `fingerprint` says whether
anything the page shows has changed. `SessionIndex` finds the sessions one host recorded, reading
the layout from the host adapter. Nothing here writes to the workspace or to a host's transcripts.
"""

from __future__ import annotations

import argparse
import errno
import hashlib
import json
import re
import shlex
import signal
import sys
import threading
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from hosts import CLAUDE, PI, Host, host, transcript_dirs
from hosts import PROMPT_CHARS as PROMPT_CHARS
from workspace_context import checkpoint_data
from workspace_durability import active_wait, invocation_lines, utcnow
from workspace_goldfish import parse_round, round_name, round_numbers
from workspace_lib import (
    WorkspaceError,
    find_workspace_roots,
    is_canonical_project_id,
    load_json,
    needs_merge,
    now_iso,
    planning_path,
    planning_status,
    read_text,
    resolve_workspace_root,
    tags_of,
    task_durable_enabled,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

TERMINAL = frozenset({"DONE", "CANCELLED"})
# Waits are read at serve time (`attach_waits`), so the task notes and `invocations.jsonl` are not
# watched: a logged call must not rebuild every project, and a wait turning due changes no file.
WATCHED_FILES = ("project.json", "spec.md", "handoff.md")
DECISION_LIMIT = 6
SESSION_LIMIT = 3
# A transcript counts as having worked on a project when a write command named the project
# directory, or when the project is a real share of the transcript's project mentions. A listing or
# a dump mentions many projects once or twice.
MIN_MENTIONS = 3
MENTION_SHARE = 0.25
HOST = "127.0.0.1"
DEFAULT_PORT = 8765
PAGE = Path(__file__).with_name("dashboard.html")
COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
FENCE = re.compile(r"(`{3,}|~{3,})")


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _section(markdown: str, heading: str) -> str:
    match = re.search(rf"^### {re.escape(heading)}[ \t]*\n(.*?)(?=^### |^## |\Z)", markdown, re.DOTALL | re.MULTILINE)
    return match.group(1).strip() if match else ""


def _decisions(markdown: str) -> list[str]:
    match = re.search(r"^## Decision history[ \t]*\n(.*)\Z", markdown, re.DOTALL | re.MULTILINE)
    if not match:
        return []
    entries: list[str] = []
    fence = ""  # the opening run of a fenced block while one is open: its lines are text, not decisions
    for line in match.group(1).splitlines():
        stripped = line.lstrip()
        run = FENCE.match(stripped)
        if fence:
            # A closing fence repeats the character, is at least as long as the opening one, and has no text after it.
            closes = bool(run) and run.group(1)[0] == fence[0] and len(run.group(1)) >= len(fence)
            if closes and not stripped[len(run.group(1)):].strip():
                fence = ""
            continue
        if run:
            fence = run.group(1)
        elif line.startswith("- "):
            entries.append(COMMENT.sub("", line[2:]).strip())
    return [entry for entry in entries if entry][-DECISION_LIMIT:][::-1]


def _repository(working_directory: str) -> str:
    """Name the repository a project works in, seeing through `<repo>.worktrees/<id>` checkouts."""
    path = Path(working_directory)
    if path.parent.name.endswith(".worktrees"):
        return path.parent.name[: -len(".worktrees")]
    return path.name or working_directory


def _read_optional(path: Path) -> str:
    try:
        return read_text(path)
    except WorkspaceError:
        return ""


def _wait(project_dir: Path, task: dict[str, Any], lines: list[dict[str, Any]], now: datetime) -> Any:
    """The task's active wait as the page shows it, or None.

    `_task_rows` puts `block_generation` on a row at policy 4 only (None when the task lacks it), so the key's
    presence on the row is the project's policy, decided once there.
    """
    found = active_wait(project_dir, task, lines, now=now, durable="block_generation" in task)
    return {key: found[key] for key in ("on", "until", "due")} if found else None


def _task_rows(tasks: list[Any], durable: bool = False) -> list[dict[str, Any]]:
    rows = []
    for task in tasks:
        if not isinstance(task, dict):
            continue
        effect = task.get("effect")
        evidence = task.get("evidence")
        receipts = task.get("receipts")
        row = {
            "id": _text(task.get("id")),
            "name": _text(task.get("name")),
            "status": _text(task.get("status")),
            "effect": _text(effect.get("kind")) if isinstance(effect, dict) else "",
            "evidence": len(evidence) if isinstance(evidence, list) else 0,
            "receipts": len(receipts) if isinstance(receipts, list) else 0,
            "block_reason": _text(task.get("block_reason")),
            "authorization": task.get("authorization") if isinstance(task.get("authorization"), dict) else {},
        }
        if durable:
            # Policy 4 only. A missing or malformed value stays on the row (as None or as found): no wait.
            row["block_generation"] = task.get("block_generation")
        rows.append(row)
    return rows


def _local_label(tree: dict[str, Any]) -> str:
    """`local only` for a worktree that delivers by a local merge; anything else shows nothing."""
    return "local only" if "pull_request" not in tree and needs_merge(tree) else ""


def _worktrees(state: dict[str, Any]) -> list[dict[str, Any]]:
    rows = []
    for tree in state.get("worktrees") or []:
        if not isinstance(tree, dict):
            continue
        request = tree.get("pull_request")
        rows.append(
            {
                "branch": _text(tree.get("branch")),
                "path": _text(tree.get("path")),
                "status": _text(tree.get("status")),
                "mr": _text(request.get("url")) if isinstance(request, dict) else _local_label(tree),
            }
        )
    return rows


def _handoff(project_dir: Path) -> dict[str, Any]:
    """Read the checkpoint block of `handoff.md`; a missing or unreadable note is no handoff."""
    try:
        data = checkpoint_data(project_dir)
    except WorkspaceError:
        data = None
    if data is None:
        return {"has_handoff": False, "session": "", "next": "", "questions": "", "do_not": "", "recorded": None}
    note = data["continuation"]
    recorded = data.get("session")
    return {
        "has_handoff": True,
        "session": note.get("session", ""),
        "next": note.get("next", ""),
        "questions": note.get("questions", ""),
        "do_not": note.get("do_not", ""),
        "recorded": recorded if isinstance(recorded, dict) else None,
    }


def _defaults() -> dict[str, Any]:
    """The keys the page reads beyond the project's own fields, as an unreadable project has them."""
    return {
        "tags": [],
        "needs_you_reason": "",
        "agreement": "none",
        "goldfish": {"rounds": 0, "last_outcome": ""},
        "receipt_count": 0,
        "evidence_count": 0,
    }


def _needs_you_reason(status: str, pending_authorization: bool, review_status: str, session: str) -> str:
    """Why a project waits on the user, or an empty string. The first branch that holds wins.

    A finished project waits on nobody. An unreadable project never reaches this function.
    """
    if status in TERMINAL:
        return ""
    if status == "BLOCKED":
        return "blocked"
    if pending_authorization:
        return "authorization"
    if review_status == "pending":
        return "review"
    if session == "waiting":
        return "waiting"
    if session == "blocked":
        return "blocked"
    return ""


def _agreement(project_dir: Path) -> str:
    """`agreed`, `draft` or `none`, from the planning file or the legacy root `architecture.md`."""
    return planning_status(_read_optional(planning_path(project_dir))) or "none"


def _round_files(project_dir: Path) -> list[tuple[int, Path]]:
    """The Goldfish round files, oldest first, ordered by number: round 99 comes before round 100.

    Files are counted, not well-formed rounds: a file whose marker does not parse is still a round the user
    sees in `reviews/`, and its outcome shows as empty. A directory that cannot be listed has no rounds.
    The guard lives here and not in `round_numbers`, because `iterdir()` raises there.
    """
    try:
        numbers = round_numbers(project_dir)
    except OSError:
        return []
    # The file name comes from `round_name`, which owns the format `ROUND_FILE` matches.
    return [(number, project_dir / f"{round_name(number)}.md") for number in numbers]


def _goldfish_summary(project_dir: Path) -> dict[str, Any]:
    """How many rounds the project has had, and the outcome of the newest one.

    A newest round that is a directory, cannot be read or does not parse gives an empty outcome.
    """
    files = _round_files(project_dir)
    if not files:
        return {"rounds": 0, "last_outcome": ""}
    number, path = files[-1]
    parsed = parse_round(number, _read_optional(path))
    return {"rounds": len(files), "last_outcome": parsed.outcome if parsed else ""}


def build_project(project_dir: Path) -> dict[str, Any]:
    """Describe one project directory. A project that cannot be read is a row, not an error."""
    row: dict[str, Any] = {"id": project_dir.name, "path": str(project_dir), "unreadable": False}
    try:
        state = load_json(project_dir / "project.json")
    except WorkspaceError:
        state = {}
    status = state.get("status")
    if not isinstance(status, str) or not status:
        row.update(_defaults())
        row.update(
            unreadable=True,
            title=project_dir.name,
            status="UNREADABLE",
            needs_you=True,
            needs_you_reason="unreadable",
            sessions=[],
        )
        return row
    tasks = _task_rows(state["tasks"] if isinstance(state.get("tasks"), list) else [], task_durable_enabled(state))
    counts: dict[str, int] = {}
    for task in tasks:
        counts[task["status"]] = counts.get(task["status"], 0) + 1
    # Only a task that is running or blocked on its authorization waits on the user now.
    pending_authorization = any(
        task["authorization"].get("required")
        and task["authorization"].get("status") != "explicit"
        and task["status"] in {"RUNNING", "BLOCKED"}
        for task in tasks
    )
    raw_review = state.get("review")
    review: dict[str, Any] = raw_review if isinstance(raw_review, dict) else {}
    handoff = _handoff(project_dir)
    spec = _read_optional(project_dir / "spec.md")
    working_directory = _text(state.get("working_directory"))
    reason = _needs_you_reason(status, pending_authorization, _text(review.get("status")), handoff["session"])
    row.update(
        {
            "title": _text(state.get("title")) or project_dir.name,
            "status": status,
            "created": _text(state.get("created")),
            "updated": _text(state.get("updated")),
            "schema": state.get("schema_version"),
            "working_directory": working_directory,
            "repo": _repository(working_directory),
            "tags": tags_of(state),
            "task_total": len(tasks),
            "task_done": counts.get("DONE", 0),
            "task_counts": counts,
            "running": [f"{task['id']} {task['name']}" for task in tasks if task["status"] == "RUNNING"],
            "tasks": [{key: value for key, value in task.items() if key != "authorization"} for task in tasks],
            "review": _text(review.get("status")) or "not_required",
            "review_required": bool(review.get("required")),
            "has_handoff": handoff["has_handoff"],
            "session": handoff["session"],
            "next": handoff["next"],
            "questions": handoff["questions"],
            "do_not": handoff["do_not"],
            "recorded_session": handoff["recorded"],
            "objective": _section(spec, "Objective and audience"),
            "in_scope": _section(spec, "In scope"),
            "decisions": _decisions(spec),
            "worktrees": _worktrees(state),
            "planning_file": planning_path(project_dir).name,
            "cancellation_reason": _text(state.get("cancellation_reason")),
            "block_reasons": [task["block_reason"] for task in tasks if task["block_reason"]],
            "pending_authorization": pending_authorization,
            # These five keys repeat `_defaults()`: keep the two lists in step.
            "needs_you": reason != "",
            "needs_you_reason": reason,
            "agreement": _agreement(project_dir),
            "goldfish": _goldfish_summary(project_dir),
            "receipt_count": sum(task["receipts"] for task in tasks),
            "evidence_count": sum(task["evidence"] for task in tasks),
            "sessions": [],
        }
    )
    return row


def project_directories(root: Path) -> list[Path]:
    """List the canonical project directories under a root, newest id first."""
    try:
        children = list(root.iterdir())
    except OSError as error:
        raise WorkspaceError(f"cannot list {root}: {error}") from error
    return sorted(
        (child for child in children if child.is_dir() and is_canonical_project_id(child.name)),
        key=lambda child: child.name,
        reverse=True,
    )


def fingerprint(root: Path) -> str:
    """Hash the name, modification time and size of every file the page reads.

    A change to any of them changes the fingerprint, and nothing else does: the page polls this
    cheap value and fetches the model only when it moves.
    """
    digest = hashlib.sha256()
    for directory in project_directories(root):
        for name in WATCHED_FILES:
            try:
                info = (directory / name).stat()
            except OSError:
                continue
            digest.update(f"{directory.name}/{name}\0{info.st_mtime_ns}\0{info.st_size}\n".encode())
        digest.update(_goldfish_and_planning_marks(directory).encode())
    return digest.hexdigest()


def _goldfish_and_planning_marks(directory: Path) -> str:
    """What else the page reads from a project: the planning file, every round name, the newest round.

    The round names move the fingerprint when any round appears, disappears or is renamed; the newest
    round's stat moves it when that file is edited in place, which changes the outcome shown. The
    planning resolution and each stat can fail on a directory the user cannot read, so they sit in
    their own guards, and `_round_files` guards its listing; no failure may fail the poll.
    """
    marks = []
    try:
        planning = planning_path(directory)
        info = planning.stat()
        marks.append(f"{directory.name}/{planning.name}\0{info.st_mtime_ns}\0{info.st_size}\n")
    except OSError:
        pass
    files = _round_files(directory)
    if files:
        marks.append(f"{directory.name}/rounds\0{','.join(str(number) for number, _ in files)}\n")
        try:
            info = files[-1][1].stat()
            marks.append(f"{directory.name}/newest\0{info.st_mtime_ns}\0{info.st_size}\n")
        except OSError:
            pass
    return "".join(marks)


def build_model(root: Path) -> dict[str, Any]:
    """Describe every project under a root. Sessions and waits are filled in at serve time."""
    return {"root": str(root), "projects": [build_project(directory) for directory in project_directories(root)]}


def attach_waits(projects: list[dict[str, Any]], now: datetime) -> list[dict[str, Any]]:
    """Copy the projects with each task's active wait, read from the files now and judged against `now`.

    Only a project with a BLOCKED task reads its notes and invocation log.
    """
    result = []
    for project in projects:
        tasks = project.get("tasks")
        if not isinstance(tasks, list):
            result.append(project)
            continue
        directory = Path(project["path"])
        blocked = any(task["status"] == "BLOCKED" for task in tasks)
        lines = invocation_lines(directory) if blocked else []
        rows = [{**task, "wait": _wait(directory, task, lines, now) if blocked else None} for task in tasks]
        result.append({**project, "tasks": rows})
    return result


def _with_waits(files: str, projects: list[dict[str, Any]]) -> str:
    """The page's version: the file fingerprint plus every wait, so a new or newly due wait reloads it."""
    waits = [[project["id"], task["id"], task["wait"]] for project in projects for task in project.get("tasks", [])]
    return hashlib.sha256(f"{files}\0{json.dumps(waits, sort_keys=True)}".encode()).hexdigest()


class SessionIndex:
    """Find the sessions of one host that worked on a project, from their transcripts.

    Each host files its sessions differently; `hosts.SessionIndex` readers own that difference.
    Whatever session works on a research project writes the project directory into its
    transcript, so the transcripts are the only record that links a project to a session. The
    layout is not a documented interface: every failure to read it yields fewer sessions, never
    an error.

    A transcript is read once and kept until its modification time or size changes. Running
    state and prompts are read on every call: those files change without the transcript.
    """

    def __init__(self, host_dir: Path, host_record: Host = CLAUDE) -> None:
        self.host_dir = host_dir
        self.host = host_record
        self._seen: dict[Path, tuple[int, int, dict[str, Any] | None]] = {}

    @property
    def claude_dir(self) -> Path:
        """The host directory under its historical name; the adapter owns the real name."""
        return self.host_dir

    def _scan(self, transcript: Path) -> dict[str, Any] | None:
        try:
            info = transcript.stat()
        except OSError:
            return None
        cached = self._seen.get(transcript)
        if cached and cached[:2] == (info.st_mtime_ns, info.st_size):
            return cached[2]
        entry = self.host.read_session(transcript)
        self._seen[transcript] = (info.st_mtime_ns, info.st_size, entry)
        return entry

    def find(self) -> dict[str, list[dict[str, Any]]]:
        """Map project id to its sessions, the one that moved last first."""
        running = self.host.running(self.host_dir)
        prompts = self.host.prompts(self.host_dir)
        found: dict[str, list[dict[str, Any]]] = {}
        for transcript in self.host.session_files(self.host_dir):
            entry = self._scan(transcript)
            if not entry or not entry["mentions"]:
                continue
            busiest = max(entry["mentions"].values())
            for name, count in entry["mentions"].items():
                if count < MIN_MENTIONS or (name not in entry["commanded"] and count < MENTION_SHARE * busiest):
                    continue
                found.setdefault(name, []).append(
                    {
                        "id": entry["id"],
                        "cwd": entry["cwd"],
                        "last": datetime.fromtimestamp(entry["last"]).astimezone().isoformat(timespec="seconds"),
                        "mentions": count,
                        "commanded": name in entry["commanded"],
                        "exact": False,
                        "running": running.get(entry["id"], ""),
                        "prompt": prompts.get(entry["id"], entry.get("prompt", "")),
                        "host": self.host.key,
                    }
                )
        for sessions in found.values():
            # The last session that worked on the project matters most.
            sessions.sort(key=lambda session: session["last"], reverse=True)
            del sessions[SESSION_LIMIT:]
        return found

    def labels(self, session: str) -> dict[str, str]:
        """Running state and last prompt of one session, for a session a checkpoint recorded."""
        running = self.host.running(self.host_dir)
        prompts = self.host.prompts(self.host_dir)
        for transcript in self.host.session_files(self.host_dir):
            entry = self._scan(transcript)
            if entry and entry["id"] == session:
                return {
                    "running": running.get(session, entry.get("running", "")),
                    "prompt": prompts.get(session, entry.get("prompt", "")),
                }
        return {"running": running.get(session, ""), "prompt": prompts.get(session, "")}


class PiSessionIndex(SessionIndex):
    """The session index for the Pi host, kept under its historical name."""

    def __init__(self, pi_dir: Path) -> None:
        super().__init__(pi_dir, PI)

    @property
    def pi_dir(self) -> Path:
        """The host directory under its historical name; the adapter owns the real name."""
        return self.host_dir


def _resume(session: dict[str, Any]) -> str:
    """The command that resumes one session in its own working directory."""
    cwd = _text(session.get("cwd"))
    prefix = f"cd {shlex.quote(cwd)} && " if cwd else ""
    owner = host(_text(session.get("host"))) or CLAUDE
    return f"{prefix}{owner.resume_command.format(id=shlex.quote(_text(session.get('id'))))}"


def attach_sessions(
    projects: list[dict[str, Any]], index: SessionIndex, pi_index: PiSessionIndex | None = None
) -> list[dict[str, Any]]:
    """Copy the projects with their sessions: the recorded one first and exact, then the search."""
    found = index.find()
    pi_found = pi_index.find() if pi_index is not None else {}
    result = []
    for project in projects:
        sessions = [dict(session) for session in found.get(project["id"], [])]
        sessions += [dict(session) for session in pi_found.get(project["id"], [])]
        recorded = project.get("recorded_session")
        if recorded and recorded.get("id"):
            owner = host(_text(recorded.get("host"))) or CLAUDE
            sessions = [
                session
                for session in sessions
                if not (session.get("host") == owner.key and session["id"] == recorded["id"])
            ]
            # Only the tally host's index supplies row labels; other hosts' recorded sessions stay unlabeled.
            labels = index.labels(recorded["id"]) if owner.tool_call_tally else {"running": "", "prompt": ""}
            sessions.insert(
                0,
                {
                    "id": recorded["id"],
                    "cwd": _text(recorded.get("cwd")),
                    "last": "",
                    "mentions": 0,
                    "commanded": True,
                    "exact": True,
                    "host": owner.key,
                    **labels,
                },
            )
        sessions.sort(key=lambda session: (bool(session.get("exact")), session.get("last") or ""), reverse=True)
        for session in sessions:
            session["host_label"] = (host(_text(session.get("host"))) or CLAUDE).key.title()
            session["resume"] = _resume(session)
        result.append({**project, "sessions": sessions[:SESSION_LIMIT]})
    return result


class Dashboard:
    """Serve one workspace root: the model is rebuilt only when the fingerprint moves.

    The session index is refreshed on every call: a transcript changes whenever any session runs,
    so it must not decide whether the page reloads.
    """

    def __init__(self, root: Path, claude_dir: Path, page: Path = PAGE, *, pi_dir: Path | None = None) -> None:
        self.root = root
        self.page = page
        self._index = SessionIndex(claude_dir)
        self._pi_index = PiSessionIndex(pi_dir) if pi_dir is not None else None
        self._lock = threading.Lock()
        self._seen = ""
        self._projects: list[dict[str, Any]] = []

    def _current(self) -> tuple[str, list[dict[str, Any]]]:
        """Rebuild when a watched file moved, then add the waits as of now. Call under the lock."""
        files = fingerprint(self.root)
        if files != self._seen:
            self._projects = build_model(self.root)["projects"]
            self._seen = files
        projects = attach_waits(self._projects, utcnow())
        return _with_waits(files, projects), projects

    def version(self) -> dict[str, str]:
        with self._lock:
            return {"fingerprint": self._current()[0]}

    def payload(self) -> dict[str, Any]:
        with self._lock:
            current, projects = self._current()
            projects = attach_sessions(projects, self._index, self._pi_index)
        return {"root": str(self.root), "generated": now_iso(), "fingerprint": current, "projects": projects}


class DashboardServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, dashboard: Dashboard, port: int) -> None:
        super().__init__((HOST, port), _Handler)
        self.dashboard = dashboard

    def allowed_hosts(self) -> set[str]:
        return {f"{HOST}:{self.server_port}", f"localhost:{self.server_port}"}


class _Handler(BaseHTTPRequestHandler):
    """Three read-only routes. Anything else is refused."""

    server: DashboardServer

    def log_message(self, format: str, *args: Any) -> None:
        """Keep the terminal for the URL and for errors."""

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _text(self, status: int, message: str) -> None:
        self._send(status, message.encode("utf-8"), "text/plain; charset=utf-8")

    def _json(self, value: dict[str, Any]) -> None:
        self._send(200, json.dumps(value, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def do_GET(self) -> None:
        # A web page on another origin can reach 127.0.0.1 through a rebound host name. It cannot
        # choose the Host header the browser sends, so only our own address is answered.
        if self.headers.get("Host") not in self.server.allowed_hosts():
            return self._text(403, "Forbidden host.")
        dashboard = self.server.dashboard
        path = urlsplit(self.path).path
        if path == "/":
            try:
                body = dashboard.page.read_bytes()
            except OSError:
                return self._text(500, f"{dashboard.page.name} is missing from the plugin.")
            return self._send(200, body, "text/html; charset=utf-8")
        if path in ("/api/version", "/api/projects"):
            try:
                return self._json(dashboard.version() if path == "/api/version" else dashboard.payload())
            except WorkspaceError as error:
                return self._text(500, str(error))
        return self._text(404, "Not found.")


def make_server(dashboard: Dashboard, port: int) -> DashboardServer:
    """Bind the loopback address. Port 0 takes any free port."""
    return DashboardServer(dashboard, port)


def resolve_root(argument: str | None) -> Path:
    """Take the root from the argument, else `$RESEARCH_WORKSPACE`, else the one established root."""
    if argument:
        path = Path(argument).expanduser()
    else:
        try:
            path = resolve_workspace_root(None)
        except WorkspaceError:
            roots = find_workspace_roots()
            if not roots:
                raise WorkspaceError("No workspace root. Pass ROOT or set RESEARCH_WORKSPACE.") from None
            if len(roots) > 1:
                listed = ", ".join(str(root) for root in roots)
                raise WorkspaceError(f"Several workspace roots: {listed}. Pass ROOT to choose one.") from None
            path = roots[0]
    if not path.is_dir():
        raise WorkspaceError(f"{path} is not a directory.")
    return path.resolve()


def _port(text: str) -> int:
    try:
        port = int(text)
    except ValueError:
        port = -1
    if not 0 <= port <= 65535:
        raise argparse.ArgumentTypeError("must be a number from 0 to 65535")
    return port


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="research-dashboard", description="Browse the research workspace in a local web page."
    )
    parser.add_argument("root", nargs="?", help="workspace root; default $RESEARCH_WORKSPACE, else the one root found")
    parser.add_argument("--port", type=_port, default=DEFAULT_PORT, help="default 8765; 0 takes any free port")
    parser.add_argument("--no-browser", action="store_true", help="print the URL and do not open it")
    parser.add_argument(
        "--transcript-dir",
        action="append",
        dest="transcript_dirs",
        default=[],
        metavar="HOST=PATH",
        help="transcript root for one host; repeatable across hosts",
    )
    parser.add_argument(
        "--claude-dir",
        dest="legacy_claude",
        type=Path,
        default=None,
        help=f"legacy alias for --transcript-dir {CLAUDE.key}=PATH; wins for that host",
    )
    parser.add_argument(
        "--pi-dir",
        dest="legacy_pi",
        type=Path,
        default=None,
        help=f"legacy alias for --transcript-dir {PI.key}=PATH; wins for that host",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    roots = {candidate.key: candidate.transcript_root for candidate in (PI, CLAUDE)}
    try:
        roots.update(transcript_dirs(args.transcript_dirs))
    except ValueError as error:
        parser.error(str(error))
    if args.legacy_claude is not None:
        roots[CLAUDE.key] = args.legacy_claude
    if args.legacy_pi is not None:
        roots[PI.key] = args.legacy_pi
    try:
        root = resolve_root(args.root)
    except WorkspaceError as error:
        print(error, file=sys.stderr)
        return 2
    try:
        server = make_server(
            Dashboard(
                root,
                roots[CLAUDE.key].expanduser(),
                pi_dir=roots[PI.key].expanduser(),
            ),
            args.port,
        )
    except OSError as error:
        if error.errno == errno.EADDRINUSE:
            print(f"Port {args.port} in use. Use --port 0 for a free port.", file=sys.stderr)
        else:
            print(f"Cannot listen on port {args.port}: {error}", file=sys.stderr)
        return 2
    url = f"http://{HOST}:{server.server_port}"
    print(f"Dashboard: {url}", flush=True)
    if not args.no_browser:
        webbrowser.open(url)
    # A parent that ignores SIGINT passes that disposition across exec; reinstall the
    # default handler so Ctrl-C raises KeyboardInterrupt however we were spawned.
    signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())

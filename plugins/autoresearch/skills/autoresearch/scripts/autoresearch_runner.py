"""The attempt lifecycle and the serial runner (catalogue entry T08; sections 5.2, 5.7, 6.7, 7.3, 8).

`run` dispatches one headless worker at a time on the serial trunk: it reserves through budget
admission, prepares the branch worktree, renders the packet, launches the host in its own process
group, waits (killing the group at the timeout), ends the attempt with its usage, evaluates and
decides what was submitted, and moves the branch pointers. It stops on budget exhaustion,
cancellation, a pause, a blocked branch or a refused admission. `pause`, `resume`, `cancel` and
`answer` persist the operator's intent first; a live runner acts on it at its next checkpoint.

T06 landed the interactive `attempt` command (D-T06-ATTEMPT): `attempt --campaign C` reserves an
attempt, creates the branch's linked worktree detached at the assigned commit and prints the `cd`
and environment an interactive worker needs; `attempt --close ATT` ends it and cleans up.
"""

import fcntl
import os
import shlex
import signal
import subprocess
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

import autoresearch_ledger
from autoresearch_errors import BudgetError, RefusedError, StoppedBySignalError, UsageError
from autoresearch_state import register

if TYPE_CHECKING:
    import argparse
    from datetime import datetime

    from autoresearch_cli import Context
    from autoresearch_hosts import Usage
    from autoresearch_ledger import Ledger, Transaction

TRUNK = "b01"
OPEN_STATUSES = ("active", "baselining")
REFUSALS = {"closed": "campaign_closed", "closing": "campaign_closed", "cancelling": "campaign_cancelled"}
LAUNCHER = Path(__file__).resolve().parent / "autoresearch"
PENDING = ("requested", "submitted", "queued", "running", "unknown", "cancel_requested")
RESUMABLE = ("operator", "check_infrastructure", "profile_paused")


def _refuse_status(state: dict[str, Any], branch: str) -> None:
    status = state["status"]
    if status not in OPEN_STATUSES:
        code = REFUSALS.get(status, "campaign_cancelled" if status == "cancelled" else "campaign_paused")
        raise RefusedError(code, f"campaign {state['campaign']} is {status}", {"status": status})
    if state["branches"].get(branch, {}).get("status") == "blocked":
        raise RefusedError("branch_blocked", f"branch {branch} waits for an answer", {"branch": branch})


def worker_env(ctx: "Context", campaign: str, token: str, identity: dict[str, str]) -> dict[str, str]:
    """The worker environment of section 4.9 (the operator's own variables are left to the shell)."""
    from autoresearch_hosts import worker_env as host_env

    assert ctx.workspace is not None
    return host_env({}, workspace=ctx.workspace, campaign=campaign, token=token, bin_path=LAUNCHER, identity=identity)


def _reserve(ctx: "Context", ledger: "Ledger", branch: str, worktree: Path, digest: str) -> tuple[str, str, dict]:
    """Admit and reserve one interactive attempt under the lock; returns (attempt, parent, resolved)."""
    from autoresearch_budget import admit_attempt
    from autoresearch_contract import load_resolved
    from autoresearch_ledger import lock_timeout
    from autoresearch_workspace import Layout

    assert ctx.workspace is not None
    with ledger.transaction("operator", timeout=lock_timeout(ctx.env)) as transaction:
        state = transaction.state
        _refuse_status(state, branch)
        resolved = load_resolved(Layout(ctx.workspace), ledger.campaign, state)
        assert resolved is not None
        reservation = admit_attempt(state, resolved, ctx.now())
        attempt = f"att-{state['counters']['attempt'] + 1:04d}"
        job = f"job-{state['counters']['job'] + 1:04d}"
        leader = state["leader"]
        parent = leader["commit"] if leader else resolved["resolution"]["base_commit"]
        round_id = open_round_of(state, branch)
        if round_id is not None:  # an interactive worker on a round's branch works inside the round
            parent = plan_round_attempt(state, round_id, branch).parent
        data = {
            "branch": branch,
            "dispatch_key": f"{ledger.campaign}:{round_id or 'trunk'}:{branch}:{job}:1",
            "host": resolved["host"]["name"],
            "mode": "interactive",
            "packet": "fresh",
            "parent_commit": parent,
            "worktree": str(worktree),
            "token_sha256": digest,
            "session_id": None,
            "reservation": reservation.data(),
        }
        transaction.append("attempt_reserved", data, key=data["dispatch_key"], job=job, attempt=attempt, round=round_id)
    return attempt, parent, resolved


def open_round_of(state: dict[str, Any], branch: str) -> str | None:
    """The open round the branch belongs to, or None."""
    round_id = state["branches"].get(branch, {}).get("round")
    record = state["rounds"].get(round_id or "")
    return round_id if record is not None and record["status"] == "open" else None


def open_attempt(ctx: "Context", campaign: str, branch: str | None) -> dict[str, Any]:
    """Reserve an interactive attempt, create its worktree and print how to enter it."""
    from autoresearch_authority import format_token, mint_token
    from autoresearch_git import worktree_add
    from autoresearch_ledger import campaign_ledger, lock_timeout
    from autoresearch_state import fold
    from autoresearch_workspace import Layout

    assert ctx.workspace is not None
    ledger = campaign_ledger(ctx.workspace, campaign, now=ctx.now)
    name = branch or TRUNK
    worktree = Layout(ctx.workspace).worker_worktree(campaign, name)
    nonce, digest = mint_token()
    attempt, parent, resolved = _reserve(ctx, ledger, name, worktree, digest)
    created = not worktree.exists()
    if created:
        worktree_add(Path(fold(ledger.read(), campaign)["repo"]), worktree, parent)
    with ledger.transaction("operator", timeout=lock_timeout(ctx.env)) as transaction:
        if created:
            data = {"path": str(worktree), "commit": parent, "purpose": "worker", "branch": name}
            transaction.append("worktree_created", data, key=f"wt:{worktree}:{attempt}")
        started = {"pid": None, "pgid": None, "argv_sha256": None, "prompt_path": None}
        transaction.append("attempt_started", started, key=f"start:{attempt}", attempt=attempt)
    token = format_token(attempt, nonce)
    env = worker_env(ctx, campaign, token, resolved["host"]["git_identity"])
    exports = " ".join(f"{key}={shlex.quote(value)}" for key, value in env.items())
    return {
        "attempt": attempt,
        "branch": name,
        "worktree": str(worktree),
        "parent_commit": parent,
        "token": token,
        "env": env,
        "shell": f"cd {shlex.quote(str(worktree))} && export {exports}",
    }


def _seconds(record: dict[str, Any], now: "datetime") -> float:
    from datetime import datetime

    started = record.get("started_at")
    if started is None:
        return 0.0
    return round(max(0.0, (now - datetime.fromisoformat(started)).total_seconds()), 3)


def cleanup_worktree(ctx: "Context", ledger: "Ledger", repo: Path, worktree: Path) -> str:
    """Remove a clean worker worktree; preserve and record a dirty one. Returns what was done."""
    from autoresearch_git import is_dirty, worktree_remove
    from autoresearch_ledger import lock_timeout

    if not worktree.exists():
        return "absent"
    removed = not is_dirty(worktree) and worktree_remove(repo, worktree, force=False)
    with ledger.transaction("operator", timeout=lock_timeout(ctx.env)) as transaction:
        if removed:
            transaction.append("worktree_removed", {"path": str(worktree)}, key=f"wt-rm:{worktree}")
        else:
            data = {"path": str(worktree), "reason": "dirty"}
            transaction.append("worktree_preserved", data, key=f"wt-keep:{worktree}")
    return "removed" if removed else "preserved"


def close_attempt(ctx: "Context", campaign: str, attempt: str) -> dict[str, Any]:
    """End an interactive attempt (`closed`), charge its reservation and clean its worktree up."""
    from autoresearch_budget import charge_for
    from autoresearch_ledger import campaign_ledger, lock_timeout

    assert ctx.workspace is not None
    ledger = campaign_ledger(ctx.workspace, campaign, now=ctx.now)
    with ledger.transaction("operator", timeout=lock_timeout(ctx.env)) as transaction:
        record = transaction.state["attempts"].get(attempt)
        if record is None:
            raise UsageError("usage", f"no attempt {attempt} in campaign {campaign}", {"attempt": attempt})
        repo = Path(transaction.state["repo"])
        if record["status"] != "ended":
            seconds = _seconds(record, ctx.now())
            ended = dict.fromkeys(("exit_code", "signal", "stdout_path", "stderr_path"))
            ended.update(outcome="closed", seconds=seconds)
            transaction.append("attempt_ended", ended, key=f"end:{attempt}", attempt=attempt)
            charged = {**charge_for(record["reservation"], None), "worker_seconds": seconds}
            usage = {
                "target_kind": "attempt",
                "target": attempt,
                "known": False,
                "charged": charged,
                "reservation": record["reservation"],
                "overshoot_tokens": 0,
                "pool": "search",
            }
            transaction.append("usage_reconciled", usage, key=f"usage:{attempt}")
        outcome = transaction.state["attempts"][attempt]["outcome"]
    action = cleanup_worktree(ctx, ledger, repo, Path(record["worktree"]))
    return {"attempt": attempt, "outcome": outcome, "worktree": {"path": record["worktree"], "action": action}}


def attempt_command(arguments: "argparse.Namespace", ctx: "Context") -> dict[str, Any]:
    if arguments.close is not None:
        return close_attempt(ctx, arguments.campaign, arguments.close)
    return open_attempt(ctx, arguments.campaign, arguments.branch)


# The run lock (section 7.2): held by the one live `run` of a campaign, and taken briefly by `pause`,
# `cancel` and `recover` to learn that no runner is live before they act in its place.


@contextmanager
def run_lock(ws: Path, campaign: str) -> Iterator[bool]:
    """Try the campaign's `run.lock` without waiting; yields whether it is held."""
    from autoresearch_files import FILE_MODE

    fd = os.open(ws / "campaigns" / campaign / "run.lock", os.O_RDWR | os.O_CREAT, FILE_MODE)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True
    finally:
        os.close(fd)


def _ledger(ctx: "Context", campaign: str) -> "Ledger":
    from autoresearch_ledger import campaign_ledger

    assert ctx.workspace is not None
    return campaign_ledger(ctx.workspace, campaign, now=ctx.now)


def _read(ledger: "Ledger") -> dict[str, Any]:
    from autoresearch_state import fold

    return fold(ledger.read(), ledger.campaign)


def resolved_contract(ctx: "Context", campaign: str, state: dict[str, Any]) -> dict[str, Any]:
    from autoresearch_contract import load_resolved
    from autoresearch_workspace import Layout

    assert ctx.workspace is not None
    resolved = load_resolved(Layout(ctx.workspace), campaign, state)
    assert resolved is not None  # every campaign with a ledger was frozen by init
    return resolved


def _timeout(ctx: "Context") -> float:
    from autoresearch_ledger import lock_timeout

    return lock_timeout(ctx.env)


# Ending an attempt: one `attempt_ended` and one `usage_reconciled` (actual usage, or the whole
# reservation when the host reported none), both keyed so a second report changes nothing.


class Ending(NamedTuple):
    outcome: str
    exit_code: int | None = None
    signal: int | None = None
    seconds: float = 0.0
    error: str | None = None


def _attempt_files(ws: Path, campaign: str, attempt: str) -> Path:
    return ws / "campaigns" / campaign / "attempts" / attempt


def parse_attempt_usage(state: dict[str, Any], record: dict[str, Any], directory: Path) -> "Usage | None":
    """The usage the attempt's host printed to `stdout.log`, or None (unknown host, no file, no usage)."""
    from autoresearch_hosts import ADAPTERS

    adapter = ADAPTERS.get(record.get("host") or "")
    stdout = directory / "stdout.log"
    if adapter is None or not stdout.is_file():
        return None
    return adapter.parse_usage(stdout.read_bytes())


def record_end(transaction: "Transaction", attempt: str, ending: Ending, usage: "Usage | None", directory: Path):
    """Append the attempt's end and its usage charge (no-ops when already recorded)."""
    from autoresearch_budget import charge_for
    from autoresearch_hosts import ADAPTERS

    record = transaction.state["attempts"][attempt]
    adapter = ADAPTERS.get(record.get("host") or "")
    session = (usage.session_id if usage else None) or record["session_id"]
    ended = {
        "outcome": ending.outcome,
        "exit_code": ending.exit_code,
        "signal": ending.signal,
        "seconds": round(ending.seconds, 3),
        "stdout_path": str(directory / "stdout.log"),
        "stderr_path": str(directory / "stderr.log"),
        "session_id": session,
        "transcript": adapter.transcript(Path(record["worktree"]), session) if adapter else None,
        "error": ending.error,
    }
    transaction.append("attempt_ended", ended, key=f"end:{attempt}", attempt=attempt)
    charged = charge_for(record["reservation"], None if usage is None else usage._asdict())
    data = {
        "target_kind": "attempt",
        "target": attempt,
        "known": charged["known"],
        "charged": {**charged, "worker_seconds": round(ending.seconds, 3)},
        "reservation": record["reservation"],
        "overshoot_tokens": charged["overshoot_tokens"],
        "pool": "search",
    }
    transaction.append("usage_reconciled", data, key=f"usage:{attempt}")


# The serial trial (section 5.2).


class Planned(NamedTuple):
    packet: str
    parent: str
    resume_session: str | None
    job: str
    ordinal: int
    reset: bool
    answer: str | None = None


def consecutive_rejections(state: dict[str, Any], branch: str) -> int:
    """Decisions against the branch's submissions since its last promotion or reset."""
    count = 0
    for decision in state["decisions"][state["branches"][branch].get("since", 0) :]:
        submission = state["submissions"].get(decision["submission"] or "")
        if submission is not None and submission["branch"] == branch:
            count = 0 if decision["kind"] == "promote" else count + 1
    return count


def _job(state: dict[str, Any], branch: str) -> tuple[str, int]:
    """A failed last attempt is retried under its job; otherwise a new job starts."""
    from autoresearch_budget import FAILURES

    attempts = [record for record in state["attempts"].values() if record["branch"] == branch]
    if attempts and attempts[-1]["outcome"] in FAILURES:
        job = attempts[-1]["job"]
        return job, sum(1 for record in attempts if record["job"] == job) + 1
    return f"job-{state['counters']['job'] + 1:04d}", 1


def plan_attempt(state: dict[str, Any], resolved: dict[str, Any], branch: str) -> Planned:
    """Recovery after an answer; else a fresh packet from the working tip, or from the leader once the
    branch has used its bounded sequence of rejected changes (`reset_after_rejections`)."""
    record = state["branches"][branch]
    blocked = state["attempts"].get(record.get("blocked_attempt") or "")
    if record.get("answer") is not None and blocked is not None:
        job = blocked["job"]
        ordinal = sum(1 for item in state["attempts"].values() if item["job"] == job) + 1
        resume = blocked["session_id"]
        return Planned("recovery", blocked["parent_commit"], resume, job, ordinal, False, record["answer"])
    leader = state["leader"]["commit"] if state["leader"] else resolved["resolution"]["base_commit"]
    tip = record["tip"]
    job, ordinal = _job(state, branch)
    if tip is not None and consecutive_rejections(state, branch) < resolved["search"]["reset_after_rejections"]:
        return Planned("fresh", tip, None, job, ordinal, False)
    return Planned("fresh", leader, None, job, ordinal, tip is not None and tip != leader)


class Launch(NamedTuple):
    attempt: str
    record: dict[str, Any]
    planned: Planned
    resolved: dict[str, Any]
    nonce: str
    extra: str = ""


def _open_branch(transaction: "Transaction", branch: str, worktree: Path, resolved: dict[str, Any]) -> None:
    state = transaction.state
    if branch in state["branches"] and state["branches"][branch].get("worktree"):
        return
    parent = state["leader"]["commit"] if state["leader"] else resolved["resolution"]["base_commit"]
    data = {"branch": branch, "parent_commit": parent, "origin": "serial", "worktree": str(worktree)}
    transaction.append("branch_opened", data, key=f"branch:{branch}")


def reserve_headless(
    ctx: "Context", ledger: "Ledger", branch: str, worktree: Path, round_id: str | None = None
) -> Launch:
    """Admit, plan and reserve one headless attempt under the lock (BudgetError when refused); in a
    round the branch was opened with the round and plans from its own last submission or the round's
    frozen parent."""
    from autoresearch_authority import mint_token
    from autoresearch_budget import admit_attempt

    nonce, digest = mint_token()
    with ledger.transaction("supervisor", timeout=_timeout(ctx)) as transaction:
        _refuse_status(transaction.state, branch)
        resolved = resolved_contract(ctx, ledger.campaign, transaction.state)
        reservation = admit_attempt(transaction.state, resolved, ctx.now())
        if round_id is None:
            _open_branch(transaction, branch, worktree, resolved)
            planned = plan_attempt(transaction.state, resolved, branch)
        else:
            planned = plan_round_attempt(transaction.state, round_id, branch)
        if planned.reset:
            transaction.append("branch_tip_moved", {"branch": branch, "tip": planned.parent, "reason": "reset"})
        host = resolved["host"]
        attempt = f"att-{transaction.state['counters']['attempt'] + 1:04d}"
        data = {
            "branch": branch,
            "dispatch_key": f"{ledger.campaign}:{round_id or 'trunk'}:{branch}:{planned.job}:{planned.ordinal}",
            "host": host["name"],
            "mode": "headless",
            "packet": planned.packet,
            "parent_commit": planned.parent,
            "worktree": str(worktree),
            "token_sha256": digest,
            "session_id": _session(host, planned.resume_session),
            "reservation": reservation.data(),
            "resume_session": planned.resume_session,
        }
        ids = {"job": planned.job, "attempt": attempt, "round": round_id}
        transaction.append("attempt_reserved", data, key=data["dispatch_key"], **ids)
        record = transaction.state["attempts"][attempt]
    return Launch(attempt, record, planned, resolved, nonce)


def _session(host: dict[str, Any], resume: str | None) -> str | None:
    """The session id of a headless attempt; host `none` (optimizer direct mode) has none."""
    from autoresearch_hosts import ADAPTERS

    adapter = ADAPTERS.get(host["name"])
    return resume or (adapter.session_id(host) if adapter else None)


def plan_round_attempt(state: dict[str, Any], round_id: str, branch: str) -> Planned:
    """A fresh packet from the branch's last pinned submission, else the round's frozen parent; a
    failed attempt is retried under its job."""
    pinned = [
        record["commit"]
        for _, record in sorted(state["submissions"].items())
        if record["branch"] == branch and record["status"] != "rejected" and record["ref"] is not None
    ]
    job, ordinal = _job(state, branch)
    parent = pinned[-1] if pinned else state["rounds"][round_id]["parent_commit"]
    return Planned("fresh", parent, None, job, ordinal, False)


def prepare_worktree(ctx: "Context", ledger: "Ledger", launch: Launch) -> Path:
    """Create the branch worktree at the parent, or move a kept one to it for a fresh packet."""
    from autoresearch_git import checkout_detached, git, worktree_add

    worktree = Path(launch.record["worktree"])
    parent = launch.planned.parent
    if worktree.exists():
        if launch.planned.packet == "fresh" and git(worktree, "rev-parse", "HEAD") != parent:
            checkout_detached(worktree, parent)
        return worktree
    worktree_add(Path(_read(ledger)["repo"]), worktree, parent)
    with ledger.transaction("supervisor", timeout=_timeout(ctx)) as transaction:
        data = {"path": str(worktree), "commit": parent, "purpose": "worker", "branch": launch.record["branch"]}
        transaction.append("worktree_created", data, key=f"wt:{worktree}:{launch.attempt}")
    return worktree


def render_packet(ledger: "Ledger", launch: Launch) -> str:
    """The recovery packet after an answer; in a round the round's branch packet, the same text for
    every branch's first attempt; else the fresh packet. The launch's extra text is appended."""
    from autoresearch_packets import fresh_packet, recovery_packet, round_packet

    state = _read(ledger)
    attempt = {**launch.record, "attempt": launch.attempt}
    overlay = launch.resolved["resolution"]["overlay"]["document"]
    if launch.planned.packet == "recovery":
        text = recovery_packet(state, launch.resolved, attempt, overlay, answer=launch.planned.answer)
    elif launch.record["round"] is not None:
        text = round_packet(state, launch.resolved, attempt, overlay, state["rounds"][launch.record["round"]])
    else:
        text = fresh_packet(state, launch.resolved, attempt, overlay)
    return text + launch.extra


def _write_launch_files(directory: Path, argv: list[str], prompt: str) -> str:
    """`prompt.md` and `argv.json` (the prompt replaced by its digest); returns the argv digest."""
    from autoresearch_files import atomic_write, canonical_json, sha256_bytes

    directory.mkdir(parents=True, exist_ok=True)
    digest = sha256_bytes(prompt.encode())
    atomic_write(directory / "prompt.md", prompt.encode())
    recorded = canonical_json([f"<prompt sha256:{digest}>" if item == prompt else item for item in argv]).encode()
    atomic_write(directory / "argv.json", recorded)
    return sha256_bytes(recorded)


def _wait(process: "subprocess.Popen[bytes]", timeout: float, grace: float) -> tuple[bool, int | None, int | None]:
    """Wait for the host; at the timeout its whole process group is killed. (timed_out, exit, signal)"""
    from autoresearch_procs import kill_group

    timed_out = False
    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        kill_group(process.pid, grace)
        process.wait()
    else:
        kill_group(process.pid, 0)  # a background grandchild left in the group goes with its parent
    code = process.returncode
    return timed_out, (None if code < 0 else code), (-code if code < 0 else None)


def _outcome(record: dict[str, Any], state: dict[str, Any], waited: tuple[bool, int | None, int | None]) -> str:
    timed_out, exit_code, signal = waited
    if timed_out:
        return "timeout"
    if record["fenced"] or state["intents"]["cancel"]:
        return "cancelled"
    if record["submissions"]:
        return "submitted"
    if signal is not None:
        return "killed"
    return "exited" if exit_code == 0 else "crashed"


def _end_after_exit(ctx: "Context", ledger: "Ledger", launch: Launch, ending: Ending, directory: Path) -> str:
    """Record the end and its usage; pause the branch at its failure limit. Returns the outcome."""
    with ledger.transaction("supervisor", timeout=_timeout(ctx)) as transaction:
        state = transaction.state
        usage = parse_attempt_usage(state, launch.record, directory)
        record_end(transaction, launch.attempt, ending, usage, directory)
        branch = launch.record["branch"]
        failures = transaction.state["branches"][branch]["failures"]
        limit = launch.resolved["search"]["max_consecutive_branch_failures"]
        if failures >= limit and transaction.state["branches"][branch]["status"] != "paused":
            transaction.append("branch_paused", {"branch": branch, "reason": "failure_limit"})
        return transaction.state["attempts"][launch.attempt]["outcome"]


class Prepared(NamedTuple):
    worktree: Path
    argv: list[str]
    directory: Path
    argv_digest: str
    env: dict[str, str]


def prepare_launch(ctx: "Context", ledger: "Ledger", launch: Launch) -> Prepared:
    """The worktree, packet, argv record and worker environment of one reserved headless attempt."""
    from autoresearch_authority import format_token
    from autoresearch_hosts import ADAPTERS

    assert ctx.workspace is not None
    worktree = prepare_worktree(ctx, ledger, launch)
    host = launch.resolved["host"]
    prompt = render_packet(ledger, launch)
    argv = ADAPTERS[host["name"]].argv(launch.record, host, prompt, launch.planned.resume_session)
    directory = _attempt_files(ctx.workspace, ledger.campaign, launch.attempt)
    argv_digest = _write_launch_files(directory, argv, prompt)
    env = _host_env(ctx, ledger.campaign, format_token(launch.attempt, launch.nonce), host)
    return Prepared(worktree, argv, directory, argv_digest, env)


def record_start(ctx: "Context", ledger: "Ledger", launch: Launch, prepared: Prepared, pid: int) -> None:
    """The pid file first (it resolves an ambiguous launch), then `attempt_started`. Both carry the
    leader's start time, which a later `recover`, `run` or `cancel` checks before it signals the group."""
    from autoresearch_procs import identity

    started = identity(pid)
    (prepared.directory / "pid").write_text(f"{pid}\n{started or ''}\n", encoding="utf-8")
    with ledger.transaction("supervisor", timeout=_timeout(ctx)) as transaction:
        data = {
            "pid": pid,
            "pgid": pid,
            "leader_started": started,
            "argv_sha256": prepared.argv_digest,
            "prompt_path": str(prepared.directory / "prompt.md"),
        }
        transaction.append("attempt_started", data, key=f"start:{launch.attempt}", attempt=launch.attempt)


def finish_attempt(
    ctx: "Context", ledger: "Ledger", launch: Launch, waited: tuple[bool, int | None, int | None], seconds: float
) -> str:
    """End an attempt whose host exited or was killed; a timed-out attempt is fenced first, so its
    retry supersedes it and nothing it left behind can still submit."""
    assert ctx.workspace is not None
    if waited[0]:
        with ledger.transaction("supervisor", timeout=_timeout(ctx)) as transaction:
            data = {"reason": "superseded"}
            transaction.append("attempt_fenced", data, key=f"fence:{launch.attempt}", attempt=launch.attempt)
    state = _read(ledger)
    outcome = "timeout" if waited[0] else _outcome(state["attempts"][launch.attempt], state, waited)
    directory = _attempt_files(ctx.workspace, ledger.campaign, launch.attempt)
    return _end_after_exit(ctx, ledger, launch, Ending(outcome, waited[1], waited[2], seconds), directory)


def host_missing(ctx: "Context", ledger: "Ledger", launch: Launch, directory: Path) -> dict[str, Any]:
    ending = Ending("crashed", error="host_missing")
    outcome = _end_after_exit(ctx, ledger, launch, ending, directory)
    return {"attempt": launch.attempt, "outcome": outcome, "error": "host_missing"}


def execute_attempt(ctx: "Context", ledger: "Ledger", launch: Launch) -> dict[str, Any]:
    """Prepare, launch, wait and end one reserved headless attempt (section 5.2)."""
    from autoresearch_procs import spawn

    prepared = prepare_launch(ctx, ledger, launch)
    start = time.monotonic()
    try:
        process = spawn(
            prepared.argv,
            cwd=prepared.worktree,
            env=prepared.env,
            stdout=prepared.directory / "stdout.log",
            stderr=prepared.directory / "stderr.log",
            stdin=subprocess.DEVNULL,
        )
    except OSError:
        return host_missing(ctx, ledger, launch, prepared.directory)
    record_start(ctx, ledger, launch, prepared, process.pid)
    autoresearch_ledger.fault("after_launch")
    waited = _wait(process, launch.record["reservation"]["seconds"], launch.resolved["host"]["kill_grace_seconds"])
    outcome = finish_attempt(ctx, ledger, launch, waited, time.monotonic() - start)
    return {"attempt": launch.attempt, "outcome": outcome}


def pool_launch(ctx: "Context", ledger: "Ledger", launch: Launch, progress: "Progress") -> dict[str, Any]:
    """The pool's launch of a reserved headless attempt (section 7.3): its callbacks record the start
    and, once, the end with its usage."""
    prepared = prepare_launch(ctx, ledger, launch)

    def on_end(result: dict[str, Any]) -> None:
        if result["error"] == "host_missing":
            progress.attempts.append(host_missing(ctx, ledger, launch, prepared.directory))
            return
        waited = (result["timed_out"], result["exit_code"], result["signal"])
        outcome = finish_attempt(ctx, ledger, launch, waited, result["seconds"])
        progress.attempts.append({"attempt": launch.attempt, "outcome": outcome})

    return {
        "key": launch.record["dispatch_key"],
        "argv": prepared.argv,
        "cwd": prepared.worktree,
        "env": prepared.env,
        "stdout": prepared.directory / "stdout.log",
        "stderr": prepared.directory / "stderr.log",
        "timeout": launch.record["reservation"]["seconds"],
        "grace": launch.resolved["host"]["kill_grace_seconds"],
        "timing": False,
        "on_start": lambda pid: record_start(ctx, ledger, launch, prepared, pid),
        "on_end": on_end,
    }


def _host_env(ctx: "Context", campaign: str, token: str, host: dict[str, Any]) -> dict[str, str]:
    from autoresearch_hosts import worker_env as host_env

    assert ctx.workspace is not None
    return host_env(
        dict(ctx.env),
        workspace=ctx.workspace,
        campaign=campaign,
        token=token,
        bin_path=LAUNCHER,
        identity=host["git_identity"],
    )


# The queue: pinned submissions not yet evaluated are evaluated and decided, then the branch's
# working tip and best verified submission move (the global leader moves only by decision).


def _better(direction: str, score: float, best: dict[str, Any] | None) -> bool:
    if best is None:
        return True
    return score < best["score"] if direction == "lower" else score > best["score"]


def advance_branch(ctx: "Context", ledger: "Ledger", submission: str, direction: str) -> None:
    with ledger.transaction("supervisor", timeout=_timeout(ctx)) as transaction:
        state = transaction.state
        record = state["submissions"][submission]
        branch = state["branches"][record["branch"]]  # every attempt's start opened its branch record
        if branch["tip"] != record["commit"]:
            data = {"branch": record["branch"], "tip": record["commit"], "reason": "submission"}
            transaction.append("branch_tip_moved", data)
        evaluation = state["evaluations"][record["evaluations"][0]]
        if evaluation["status"] != "completed" or evaluation["score"] is None or not evaluation["checks_passed"]:
            return
        leader = state["leader"] or {}
        confirmed = leader.get("submission") == submission and leader["stage"] == "confirmation"
        stage = "confirmation" if confirmed else "development"
        score = leader["score"] if stage == "confirmation" else evaluation["score"]
        if _better(direction, score, branch["best"]):
            data = {"branch": record["branch"], "submission": submission, "stage": stage, "score": score}
            transaction.append("branch_best_updated", data)


def process_queue(ctx: "Context", campaign: str) -> list[dict[str, Any]]:
    """Decide what completed undecided, then evaluate and decide every pinned, unevaluated submission,
    in submission order."""
    from autoresearch_decide import decide_undecided
    from autoresearch_evaluate import evaluate_and_decide, request_candidate

    done = decide_undecided(ctx, campaign)
    ledger = _ledger(ctx, campaign)
    state = _read(ledger)
    direction = resolved_contract(ctx, campaign, state)["evaluation"]["direction"]
    for name, record in sorted(state["submissions"].items()):
        if record["status"] != "pinned" or record["evaluations"] or _in_round(state, record):
            continue
        try:
            evaluation = request_candidate(ctx, campaign, name)
        except BudgetError as error:
            done.append({"submission": name, "refused": error.code})
            break
        result = evaluate_and_decide(ctx, campaign, evaluation)
        advance_branch(ctx, ledger, name, direction)
        done.append({"submission": name, **result})
    return done


def _in_round(state: dict[str, Any], submission: dict[str, Any]) -> bool:
    """A round's submissions are evaluated at its cutoff and decided together when it closes."""
    return state["attempts"][submission["attempt"]]["round"] is not None


# Ending a campaign.


def _leader_summary(state: dict[str, Any]) -> dict[str, Any] | None:
    leader = state["leader"]
    if leader is None:
        return None
    return {name: leader.get(name) for name in ("submission", "commit", "score", "stage")}


def _final_evaluation(state: dict[str, Any]) -> str | None:
    finals = [name for name, record in sorted(state["evaluations"].items()) if record["role"] == "final"]
    return finals[-1] if finals else None


def close_campaign(ctx: "Context", ledger: "Ledger", reason: str) -> None:
    """Close every branch and the campaign, then clean the worker worktrees up (dirty ones are kept)."""
    with ledger.transaction("supervisor", timeout=_timeout(ctx)) as transaction:
        state = transaction.state
        for branch, record in sorted(state["branches"].items()):
            if record["status"] != "closed":
                transaction.append("branch_closed", {"branch": branch, "reason": reason}, key=f"branch-close:{branch}")
        data = {"reason": reason, "leader": _leader_summary(state), "final_evaluation": _final_evaluation(state)}
        transaction.append("campaign_closed", data, key="closed")
        worktrees = [record["worktree"] for record in state["branches"].values() if record.get("worktree")]
        repo = Path(state["repo"])
    for worktree in worktrees:
        cleanup_worktree(ctx, ledger, repo, Path(worktree))


def _live(state: dict[str, Any]) -> list[str]:
    return sorted(name for name, record in state["attempts"].items() if record["status"] != "ended")


def finish_cancel(ctx: "Context", ledger: "Ledger") -> None:
    """With no runner live: end what is left (`cancelled`, usage reconciled) and record the cancellation,
    once no command-backend evaluation is still waiting for the backend to confirm it stopped."""
    from autoresearch_backend import outstanding

    assert ctx.workspace is not None
    with ledger.transaction("supervisor", timeout=_timeout(ctx)) as transaction:
        state = transaction.state
        for attempt in _live(state):
            directory = _attempt_files(ctx.workspace, ledger.campaign, attempt)
            usage = parse_attempt_usage(state, state["attempts"][attempt], directory)
            record_end(transaction, attempt, Ending("cancelled"), usage, directory)
        if outstanding(state):
            return  # `poll` records the cancellation once the backend has confirmed every stop
        pending = sorted(name for name, record in state["evaluations"].items() if record["status"] in PENDING)
        transaction.append("campaign_cancelled", {"outstanding_evaluations": pending}, key="cancelled")


# The serial loop.


class Progress:
    """What one `run` did, for its JSON answer."""

    def __init__(self) -> None:
        self.attempts: list[dict[str, Any]] = []
        self.submissions: list[dict[str, Any]] = []
        self.refused: dict[str, Any] | None = None
        self.rounds: list[dict[str, Any]] = []
        self.trials: list[dict[str, Any]] = []

    def add_queue(self, items: list[dict[str, Any]]) -> None:
        self.submissions += items


def _checkpoint(ctx: "Context", ledger: "Ledger", state: dict[str, Any], branch: str) -> str | None:
    """Act on intents before any new work: cancel, campaign pause, branch pause."""
    if state["intents"]["cancel"]:
        finish_cancel(ctx, ledger)
        return "cancelled"
    if state["status"] == "paused":
        return "paused"
    if state["intents"]["pause"]:
        with ledger.transaction("supervisor", timeout=_timeout(ctx)) as transaction:
            transaction.append("campaign_paused", {"reason": "operator"})
        return "paused"
    record = state["branches"].get(branch, {})
    if branch in state["intents"]["branch_pauses"] and record.get("status") != "paused":
        with ledger.transaction("supervisor", timeout=_timeout(ctx)) as transaction:
            transaction.append("branch_paused", {"branch": branch, "reason": "operator"})
        return "paused"
    return None


def _branch_stop(state: dict[str, Any], branch: str) -> str | None:
    status = state["branches"].get(branch, {}).get("status")
    return status if status in ("blocked", "paused") else None


def _exhausted(ctx: "Context", ledger: "Ledger", state: dict[str, Any]) -> str | None:
    from autoresearch_budget import exhausted

    resolved = resolved_contract(ctx, ledger.campaign, state)
    reason = exhausted(state, resolved, ctx.now(), resolved["resolution"]["profile"]["document"])
    if reason is not None:
        close_campaign(ctx, ledger, reason)
        return "budget_exhausted"
    return None


def _step(ctx: "Context", ledger: "Ledger", progress: Progress, max_attempts: int | None) -> str | None:
    """One pass of the serial loop; a stop reason ends the run."""
    from autoresearch_backend import poll_campaign

    assert ctx.workspace is not None
    branch = TRUNK
    stop = _checkpoint(ctx, ledger, _read(ledger), branch)
    if stop is not None:
        return stop
    poll_campaign(ctx, ledger.campaign)  # results of the command backend arrive without a model turn
    progress.add_queue(process_queue(ctx, ledger.campaign))
    state = _read(ledger)
    stop = _branch_stop(state, branch) or _checkpoint(ctx, ledger, state, branch) or _exhausted(ctx, ledger, state)
    if stop is not None:
        return stop
    if max_attempts is not None and len(progress.attempts) >= max_attempts:
        return "max_attempts"
    try:
        launch = reserve_headless(ctx, ledger, branch, ctx.workspace / "worktrees" / ledger.campaign / branch)
    except BudgetError as error:
        progress.refused = {"code": error.code, **error.details}
        return "idle"
    progress.attempts.append(execute_attempt(ctx, ledger, launch))
    return None


def _decisions(state: dict[str, Any], submissions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [item["decision"] for item in submissions if item.get("decision") and item["decision"].get("decision")]


# Stopping `run` early (section 7.3): SIGINT, SIGTERM and SIGHUP raise `RunInterrupted` in the
# runner; a signal, an error or an exit kills every group the run started that is still live and
# ends their attempts before the run lock is released. Any other BaseException stands for the
# process dying on the spot, which no cleanup can follow: `recover` and the next `run` handle that.

STOP_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)


class RunInterrupted(BaseException):
    """Raised inside `run` by the handler of one of `STOP_SIGNALS`."""

    def __init__(self, number: int) -> None:
        super().__init__(number)
        self.number = number


STOPPING = (Exception, KeyboardInterrupt, SystemExit, RunInterrupted)


def _interrupt(number: int, frame: Any) -> None:
    raise RunInterrupted(number)


@contextmanager
def interruptible() -> Iterator[None]:
    """Turn the stop signals into `RunInterrupted` for the block; the previous handlers come back after."""
    previous = {number: signal.signal(number, _interrupt) for number in STOP_SIGNALS}
    try:
        yield
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


def stop_workers(ctx: "Context", ledger: "Ledger", groups: set[int], grace: float, error: BaseException) -> None:
    """Kill every group the run started that is still live, then end every attempt left open:
    `cancelled` after a signal, `lost` after an error, each with its usage or its reservation."""
    from autoresearch_procs import kill_tracked

    for number in STOP_SIGNALS:
        signal.signal(number, signal.SIG_IGN)  # a second Ctrl-C does not cut the cleanup short
    kill_tracked(groups, grace)
    reconcile_launches(ctx, ledger, "cancelled" if isinstance(error, (RunInterrupted, KeyboardInterrupt)) else "lost")


def _drive(ctx: "Context", ledger: "Ledger", resolved: dict[str, Any], progress: "Progress", max_attempts) -> str:
    """Reconcile, then run the policy; whatever stops it early leaves no worker behind."""
    from autoresearch_evaluate import marker_scope
    from autoresearch_procs import tracked

    policy = _policy(resolved)
    with marker_scope(), tracked() as groups, interruptible():
        try:
            reconcile_launches(ctx, ledger)
            return policy(ctx, ledger, progress, max_attempts)
        except STOPPING as error:
            stop_workers(ctx, ledger, groups, resolved["host"]["kill_grace_seconds"], error)
            if isinstance(error, RunInterrupted):
                raise StoppedBySignalError(error.number) from None
            raise


def run(ctx: "Context", campaign: str, *, max_attempts: int | None) -> dict[str, Any]:
    """`run`: the serial policy until a stop reason (section 5.2)."""
    assert ctx.workspace is not None
    ledger = _ledger(ctx, campaign)
    with run_lock(ctx.workspace, campaign) as held:
        if not held:
            raise RefusedError("runner_active", f"another run of {campaign} holds its run lock", {"campaign": campaign})
        state = _read(ledger)
        if state["status"] in ("closed", "closing", "cancelled"):
            _refuse_status(state, TRUNK)
        progress = Progress()
        stop = _drive(ctx, ledger, resolved_contract(ctx, campaign, state), progress, max_attempts)
    state = _read(ledger)
    answer = {
        "campaign": campaign,
        "status": state["status"],
        "attempts": progress.attempts,
        "submissions": progress.submissions,
        "decisions": _decisions(state, progress.submissions),
        "stop_reason": stop,
    }
    if progress.refused is not None:
        answer["refused"] = progress.refused
    if progress.rounds:
        answer["rounds"] = progress.rounds
    if progress.trials:
        answer["trials"] = progress.trials
    return answer


def _headless_hosts() -> tuple[str, ...]:
    from autoresearch_hosts import ADAPTERS

    return tuple(ADAPTERS)


def run_serial(ctx: "Context", ledger: "Ledger", progress: Progress, max_attempts: int | None) -> str:
    stop = None
    while stop is None:
        stop = _step(ctx, ledger, progress, max_attempts)
    return stop


def _policy(resolved: dict[str, Any]) -> Any:
    """The loop of the contract's search policy; host `none` runs only the optimizer's direct mode."""
    from autoresearch_optimizer import require_direct, run_optimizer
    from autoresearch_rounds import run_rounds

    policy = resolved["search"]["policy"]
    if policy == "optimizer":
        require_direct(resolved)
        return run_optimizer
    if resolved["host"]["name"] not in _headless_hosts():
        raise UsageError("usage", "host none runs no headless worker; use `attempt`", {"host": "none"})
    return run_serial if policy == "serial" else run_rounds


def reconcile_launches(ctx: "Context", ledger: "Ledger", outcome: str = "lost") -> list[str]:
    """Before any dispatch: a headless attempt a dead runner left reserved or started is resolved
    (its group killed when alive and still ours, ended `outcome` with its usage), so its retry is a
    new attempt. A fenced attempt, or any under a cancel, ends `cancelled`."""
    from autoresearch_recover import stray_attempts

    assert ctx.workspace is not None
    stray = stray_attempts(ctx, ledger, _read(ledger))
    if stray:
        with ledger.transaction("supervisor", timeout=_timeout(ctx)) as transaction:
            for name in stray:
                directory = _attempt_files(ctx.workspace, ledger.campaign, name)
                record = transaction.state["attempts"][name]
                usage = parse_attempt_usage(transaction.state, record, directory)
                cancelled = record["fenced"] or transaction.state["intents"]["cancel"]
                record_end(transaction, name, Ending("cancelled" if cancelled else outcome), usage, directory)
    return stray


# Operator lifecycle commands: the intent is appended first; with no live runner the command also
# reaches the checkpoint itself.


def _refuse_finished(state: dict[str, Any]) -> None:
    status = state["status"]
    if status in ("closed", "closing", "cancelled", "cancelling"):
        code = REFUSALS.get(status, "campaign_cancelled")
        raise RefusedError(code, f"campaign {state['campaign']} is {status}", {"status": status})


def pause(ctx: "Context", campaign: str, branch: str | None, reason: str | None) -> dict[str, Any]:
    assert ctx.workspace is not None
    ledger = _ledger(ctx, campaign)
    intent = {"scope": "branch" if branch else "campaign", "branch": branch, "reason": reason or "operator"}
    with ledger.transaction("operator", timeout=_timeout(ctx)) as transaction:
        _refuse_finished(transaction.state)
        data = {key: value for key, value in intent.items() if value is not None}
        transaction.append("pause_requested", data)
    with run_lock(ctx.workspace, campaign) as held:
        if held:
            _checkpoint(ctx, ledger, _read(ledger), branch or TRUNK)
    return {"campaign": campaign, "intent": intent}


def resume(
    ctx: "Context", campaign: str, branch: str | None, *, new_segment: bool = False, base: str | None = None
) -> dict[str, Any]:
    if base is not None and not new_segment:
        raise UsageError("usage", "--base names the base of a new segment; add --new-segment", {"base": base})
    if new_segment:
        return resume_new_segment(ctx, campaign, base)
    ledger = _ledger(ctx, campaign)
    with ledger.transaction("operator", timeout=_timeout(ctx)) as transaction:
        state = transaction.state
        _refuse_finished(state)
        if branch is not None:
            transaction.append("resume_requested", {"scope": "branch", "branch": branch})
            if state["branches"].get(branch, {}).get("status") == "paused":
                transaction.append("branch_resumed", {"branch": branch})
        else:
            reason = state.get("paused_reason")
            if state["status"] == "paused" and reason not in RESUMABLE:
                message = f"paused for {reason}: re-establish the profile and baseline with `resume --new-segment`"
                raise RefusedError("campaign_paused", message, {"reason": reason})
            transaction.append("resume_requested", {"scope": "campaign"})
            if state["status"] == "paused":
                transaction.append("campaign_resumed", {})
        status = transaction.state["status"]
    return {"campaign": campaign, "status": status, "decisions": _decide_left(ctx, campaign)}


def _decide_left(ctx: "Context", campaign: str) -> list[dict[str, Any]]:
    """With no runner live, decide what completed while the campaign was paused (a live runner does
    it at its next queue pass)."""
    from autoresearch_decide import decide_undecided

    assert ctx.workspace is not None
    with run_lock(ctx.workspace, campaign) as held:
        return [item["decision"] for item in decide_undecided(ctx, campaign)] if held else []


def resume_new_segment(ctx: "Context", campaign: str, base: str | None) -> dict[str, Any]:
    """`resume --new-segment [--base REV]`: re-resolve the profile at a named base commit (default the
    leader's), open the next comparison segment and establish its baseline before any comparison."""
    from autoresearch_contract import open_segment
    from autoresearch_evaluate import establish_baseline

    assert ctx.workspace is not None
    ledger = _ledger(ctx, campaign)
    with run_lock(ctx.workspace, campaign) as held:
        if not held:
            raise RefusedError("runner_active", f"a run of {campaign} holds its run lock", {"campaign": campaign})
        _refuse_finished(_read(ledger))
        segment = open_segment(ctx, campaign, base)
        baseline = establish_baseline(ctx, campaign)
    return {"campaign": campaign, "status": _read(ledger)["status"], "segment": segment, "baseline": baseline}


def kill_owned(pgid: int, leader_started: str | None, grace: float) -> bool:
    """Kill a recorded group no `Popen` of this process holds, only while it is still the one recorded
    at launch (its leader's start time matches); otherwise it is gone and is left alone."""
    from autoresearch_procs import group_alive, kill_group, owned_group

    if not (group_alive(pgid) and owned_group(pgid, leader_started)):
        return False
    kill_group(pgid, grace, reap=True)
    return True


def cancel(ctx: "Context", campaign: str, reason: str | None) -> dict[str, Any]:
    """Persist the cancellation, fence and kill live attempts, ask the backend to cancel its jobs;
    without a runner, finish it here (a backend job holds the end back until it is confirmed)."""
    from autoresearch_backend import cancel_evaluation, outstanding

    assert ctx.workspace is not None
    ledger = _ledger(ctx, campaign)
    with ledger.transaction("operator", timeout=_timeout(ctx)) as transaction:
        state = transaction.state
        if state["status"] in ("closed", "closing"):
            _refuse_finished(state)
        transaction.append("cancel_requested", {"reason": reason or "operator"}, key="cancel")
        live = _live(state)
        for attempt in live:
            transaction.append("attempt_fenced", {"reason": "cancelled"}, key=f"fence:{attempt}", attempt=attempt)
        groups = [state["attempts"][attempt] for attempt in live if state["attempts"][attempt]["pgid"]]
        grace = resolved_contract(ctx, campaign, state)["host"]["kill_grace_seconds"]
        remote = [name for name in outstanding(state) if state["evaluations"][name]["status"] != "cancel_requested"]
    for record in groups:
        kill_owned(record["pgid"], record.get("leader_started"), grace)
    for evaluation in remote:
        cancel_evaluation(ctx, campaign, evaluation)
    with run_lock(ctx.workspace, campaign) as held:
        if held and _read(ledger)["status"] != "cancelled":
            finish_cancel(ctx, ledger)
    return {
        "campaign": campaign,
        "killed_attempts": live,
        "cancel_requested_evaluations": remote,
        "status": _read(ledger)["status"],
    }


def answer(ctx: "Context", campaign: str, branch: str, text: str) -> dict[str, Any]:
    """Record the operator's reply to a blocked branch; the next `run` resumes it with a recovery packet."""
    ledger = _ledger(ctx, campaign)
    with ledger.transaction("operator", timeout=_timeout(ctx)) as transaction:
        record = transaction.state["branches"].get(branch)
        if record is None or record["status"] != "blocked":
            raise UsageError("usage", f"branch {branch} is not waiting for an answer", {"branch": branch})
        key = f"answer:{branch}:{record['answers'] + 1}"
        transaction.append("branch_answered", {"branch": branch, "answer": text}, key=key)
        status = transaction.state["branches"][branch]["status"]
    return {"campaign": campaign, "branch": branch, "status": status}


def run_command(arguments: "argparse.Namespace", ctx: "Context") -> dict[str, Any]:
    return run(ctx, arguments.campaign, max_attempts=arguments.max_attempts)


def pause_command(arguments: "argparse.Namespace", ctx: "Context") -> dict[str, Any]:
    return pause(ctx, arguments.campaign, arguments.branch, arguments.reason)


def resume_command(arguments: "argparse.Namespace", ctx: "Context") -> dict[str, Any]:
    return resume(ctx, arguments.campaign, arguments.branch, new_segment=arguments.new_segment, base=arguments.base)


def cancel_command(arguments: "argparse.Namespace", ctx: "Context") -> dict[str, Any]:
    return cancel(ctx, arguments.campaign, arguments.reason)


def answer_command(arguments: "argparse.Namespace", ctx: "Context") -> dict[str, Any]:
    text = arguments.text if arguments.text is not None else arguments.file.read_text(encoding="utf-8")
    return answer(ctx, arguments.campaign, arguments.branch, text)


# Fold handlers of the branch, intent and campaign-end events (section 4.3).


def _branch_record(state: dict[str, Any], name: str) -> dict[str, Any]:
    from autoresearch_submit import new_branch

    return state["branches"].setdefault(name, new_branch())


@register("branch_opened")
def _on_branch_opened(state: dict[str, Any], event: dict[str, Any]) -> None:
    data = event["data"]
    record = _branch_record(state, data["branch"])
    record.update(worktree=data["worktree"], parent=data["parent_commit"], origin=data["origin"])
    record["round"] = event["round"]
    state["counters"]["branch"] += 1


@register("branch_tip_moved")
def _on_tip_moved(state: dict[str, Any], event: dict[str, Any]) -> None:
    record = _branch_record(state, event["data"]["branch"])
    record["tip"] = event["data"]["tip"]
    if event["data"].get("reason") == "reset":
        record["since"] = len(state["decisions"])


@register("branch_best_updated")
def _on_best_updated(state: dict[str, Any], event: dict[str, Any]) -> None:
    data = event["data"]
    best = {"submission": data["submission"], "stage": data["stage"], "score": data["score"]}
    _branch_record(state, data["branch"])["best"] = best


@register("branch_answered")
def _on_answered(state: dict[str, Any], event: dict[str, Any]) -> None:
    record = _branch_record(state, event["data"]["branch"])
    record.update(status="idle", answer=event["data"]["answer"], answers=record["answers"] + 1)


@register("branch_paused")
def _on_branch_paused(state: dict[str, Any], event: dict[str, Any]) -> None:
    _branch_record(state, event["data"]["branch"])["status"] = "paused"


@register("branch_resumed")
def _on_branch_resumed(state: dict[str, Any], event: dict[str, Any]) -> None:
    _branch_record(state, event["data"]["branch"]).update(status="idle", failures=0)
    state["intents"]["branch_pauses"].discard(event["data"]["branch"])


@register("branch_closed")
def _on_branch_closed(state: dict[str, Any], event: dict[str, Any]) -> None:
    _branch_record(state, event["data"]["branch"])["status"] = "closed"


@register("pause_requested")
def _on_pause_requested(state: dict[str, Any], event: dict[str, Any]) -> None:
    if event["data"]["scope"] == "branch":
        state["intents"]["branch_pauses"].add(event["data"]["branch"])
    else:
        state["intents"]["pause"] = True


@register("resume_requested")
def _on_resume_requested(state: dict[str, Any], event: dict[str, Any]) -> None:
    if event["data"]["scope"] == "branch":
        state["intents"]["branch_pauses"].discard(event["data"]["branch"])
    else:
        state["intents"]["pause"] = False


@register("campaign_resumed")
def _on_campaign_resumed(state: dict[str, Any], event: dict[str, Any]) -> None:
    state["status"] = "active" if state["leader"] is not None else "baselining"
    state["paused_reason"] = None


@register("cancel_requested")
def _on_cancel_requested(state: dict[str, Any], event: dict[str, Any]) -> None:
    state["intents"]["cancel"] = True
    state["status"] = "cancelling"


@register("campaign_cancelled")
def _on_campaign_cancelled(state: dict[str, Any], event: dict[str, Any]) -> None:
    state.update(status="cancelled", closed_reason="cancelled", closed_at=event["timestamp"])


@register("campaign_closed")
def _on_campaign_closed(state: dict[str, Any], event: dict[str, Any]) -> None:
    state.update(status="closed", closed_reason=event["data"]["reason"], closed_at=event["timestamp"])

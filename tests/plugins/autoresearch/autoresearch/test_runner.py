"""The serial runner (section 5.2) with fake host executables, and the lifecycle commands: pause,
resume, cancel, answer, the failure limit, the timeout kill and recovery after a killed runner."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import signal
import time
from pathlib import Path
from typing import Any

import autoresearch_procs
import autoresearch_runner
import pytest
from autoresearch_ledger import Ledger
from autoresearch_procs import group_alive
from autoresearch_state import fold

from .conftest import FakeHosts, commit, git, init_contract, open_attempt, run_cli, submit, worker_env

CONTRACT = """\
task_id: bundle-size
objective: Reduce packaged bytes while preserving behavior.
mutable_paths: [src/]
evaluation: {{profile: bundle-bytes-v1}}
budget: {{max_trials: {trials}, per_attempt_tokens: 100, model_token_cap: 1000{budget_extra}}}
search: {{max_consecutive_branch_failures: {failures}, reset_after_rejections: 1}}
host: {{name: {host}, timeout_minutes: {timeout}, kill_grace_seconds: 0.1{host_extra}}}
"""


def _contract(
    trials: int = 2, failures: int = 3, host: str = "claude", timeout: float = 1, host_extra: str = "", budget_extra=""
) -> str:
    values = {"trials": trials, "failures": failures, "host": host, "timeout": timeout}
    return CONTRACT.format(**values, host_extra=host_extra, budget_extra=budget_extra)


def _events(ws: Path) -> list[dict[str, Any]]:
    return Ledger(ws / "campaigns/c-1/events.jsonl", "c-1").read()


def _state(ws: Path) -> dict[str, Any]:
    return fold(_events(ws), "c-1")


def _of(ws: Path, kind: str) -> list[dict[str, Any]]:
    return [event for event in _events(ws) if event["type"] == kind]


def _cli(capsys: pytest.CaptureFixture[str], ws: Path, *argv: str, env: dict[str, str] | None = None) -> tuple:
    return run_cli(capsys, ["--workspace", str(ws), *argv], env)


def _run(capsys: pytest.CaptureFixture[str], ws: Path, hosts: FakeHosts, *extra: str) -> tuple[int, dict[str, Any]]:
    return _cli(capsys, ws, "run", "--campaign", "c-1", *extra, env=hosts.env())


SMALLER = [{"write": {"src/value.txt": "1\n"}}, {"commit": "shrink"}, {"submit": "a shorter value"}]
LARGER = [{"write": {"src/value.txt": "123456789\n"}}, {"commit": "grow"}, {"usage": False}, {"exit": 3}]


def test_serial_campaign_promotes_charges_usage_and_reports(
    capsys: pytest.CaptureFixture[str],
    toy_repo: Path,
    ws: Path,
    tmp_path: Path,
    host_probe: None,
    fake_hosts: FakeHosts,
) -> None:
    init_contract(capsys, ws, toy_repo, tmp_path, _contract())
    fake_hosts.plan(SMALLER, LARGER)
    code, payload = _run(capsys, ws, fake_hosts)
    assert code == 0, payload
    assert payload["stop_reason"] == "budget_exhausted"
    assert payload["status"] == "closed"
    assert [item["outcome"] for item in payload["attempts"]] == ["submitted", "crashed"]
    assert [item["kind"] for item in payload["decisions"]] == ["promote"]
    state = _state(ws)
    assert state["leader"]["submission"] == "sub-0001"
    assert state["closed_reason"] == "max_trials"
    # Usage: the first attempt is charged what it reported, the second keeps its whole reservation.
    usage = {event["data"]["target"]: event["data"] for event in _of(ws, "usage_reconciled")}
    assert usage["att-0001"]["known"] is True
    assert usage["att-0001"]["charged"]["tokens"] == 160
    assert usage["att-0001"]["charged"]["cost_usd"] == 0.25
    assert usage["att-0001"]["overshoot_tokens"] == 60
    assert (usage["att-0002"]["known"], usage["att-0002"]["charged"]["tokens"]) == (False, 100)
    # The pointers: working tip, best verified submission, global leader.
    branch = state["branches"]["b01"]
    first = state["submissions"]["sub-0001"]["commit"]
    assert branch["tip"] == first and branch["failures"] == 1
    assert branch["best"] == {"submission": "sub-0001", "stage": "development", "score": 12}
    # The host ran in the worktree, in the parent's lineage, with the worker environment.
    calls = fake_hosts.calls()
    worktree = str(ws / "worktrees/c-1/b01")
    assert [call["cwd"] for call in calls] == [worktree, worktree]
    env = calls[0]["env"]
    assert env["AUTORESEARCH_BIN"] == str(autoresearch_runner.LAUNCHER)
    assert env["AUTORESEARCH_ATTEMPT"].startswith("att-0001.")
    assert env["GIT_AUTHOR_NAME"] == env["GIT_COMMITTER_NAME"] == "autoresearch-worker"
    reserved = _of(ws, "attempt_reserved")
    assert reserved[1]["data"]["parent_commit"] == first  # the second trial continues from the tip
    assert calls[0]["argv"][calls[0]["argv"].index("--session-id") + 1] == reserved[0]["data"]["session_id"]
    prompt = (ws / "campaigns/c-1/attempts/att-0001/prompt.md").read_text()
    assert "Reduce packaged bytes" in prompt
    argv_record = json.loads((ws / "campaigns/c-1/attempts/att-0001/argv.json").read_text())
    assert prompt not in json.dumps(argv_record)
    # The completion report.
    code, report = _cli(capsys, ws, "report", "--campaign", "c-1", "--format", "markdown", "--write")
    assert code == 0, report
    body = report["report"]
    assert body["baseline"]["score"] == 16 and body["final"]["score"] == 12
    assert body["final"]["stage"] == "development"
    assert body["commits"]["leader"] == first
    assert body["spend"]["tokens"] == 260 and body["spend"]["overshoot_tokens"] == 60
    assert body["attempts"]["by_outcome"] == {"crashed": 1, "submitted": 1}
    assert body["attempts"]["failed"] == [{"attempt": "att-0002", "outcome": "crashed"}]
    assert [item["kind"] for item in body["decisions"]] == ["promote"]
    assert body["decisions"][0]["rule"] == "deterministic-v1"
    assert body["best_development"]["score"] == 12
    assert [trial["hypothesis"] for trial in body["trials"]] == ["a shorter value", None]
    assert body["trials"][0]["change"] == first and body["trials"][0]["decision"] == "promote"
    assert body["versions"]["profile"]["name"] == "bundle-bytes-v1"
    evaluation = body["evaluations"][-1]
    assert evaluation["result_sha256"] and Path(evaluation["result_path"]).is_file()
    summary = Path(report["path"]).read_text()
    assert summary.startswith("# Campaign c-1")
    assert "reproducible" in summary
    code, refused = _cli(capsys, ws, "cancel", "--campaign", "c-1")
    assert (code, refused["error"]["code"]) == (3, "campaign_closed")


def test_pi_host_argv_environment_and_usage(
    capsys: pytest.CaptureFixture[str],
    toy_repo: Path,
    ws: Path,
    tmp_path: Path,
    host_probe: None,
    fake_hosts: FakeHosts,
) -> None:
    init_contract(capsys, ws, toy_repo, tmp_path, _contract(trials=1, host="pi"), "--no-baseline")
    fake_hosts.plan([{"write": {"src/value.txt": "1\n"}}, {"commit": "shrink"}])
    code, payload = _run(capsys, ws, fake_hosts)
    assert (code, payload["stop_reason"], payload["attempts"][0]["outcome"]) == (0, "budget_exhausted", "exited")
    call = fake_hosts.calls()[0]
    session = _of(ws, "attempt_reserved")[0]["data"]["session_id"]
    assert call["name"] == "pi"
    assert call["argv"][:5] == ["-p", "--mode", "json", "--session-id", session]
    assert call["argv"][5:7] == ["--tools", "read,bash,edit,write"]
    assert call["argv"][-2] == "--"
    assert set(call["env"]) >= {"AUTORESEARCH_WORKSPACE", "AUTORESEARCH_CAMPAIGN", "AUTORESEARCH_ATTEMPT"}
    usage = _of(ws, "usage_reconciled")[0]["data"]
    assert (usage["known"], usage["charged"]["tokens"], usage["charged"]["cache_read_tokens"]) == (True, 160, 5)


def test_timeout_kills_process_group(
    capsys: pytest.CaptureFixture[str],
    toy_repo: Path,
    ws: Path,
    tmp_path: Path,
    host_probe: None,
    fake_hosts: FakeHosts,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    init_contract(capsys, ws, toy_repo, tmp_path, _contract(trials=3, failures=1, timeout=0.005), "--no-baseline")
    fake_hosts.plan([{"sleep": 30}])
    child_pid = fake_hosts.state / "child.pid"
    wait = autoresearch_runner._wait

    def started_then_wait(process: Any, timeout: float, grace: float) -> tuple:
        # The 0.3 s timeout runs from the moment the fake host has started its sleeping child, so a
        # slow interpreter start under parallel load cannot fire it before child.pid exists.
        for _ in range(1000):
            if child_pid.exists() or process.poll() is not None:
                break
            time.sleep(0.01)
        return wait(process, timeout, grace)

    monkeypatch.setattr(autoresearch_runner, "_wait", started_then_wait)
    code, payload = _run(capsys, ws, fake_hosts)
    assert (code, payload["stop_reason"]) == (0, "paused")
    ended = _of(ws, "attempt_ended")
    assert [event["data"]["outcome"] for event in ended] == ["timeout"]
    assert _of(ws, "attempt_fenced")[0]["data"] == {"reason": "superseded"}  # its retry supersedes it
    child = int((fake_hosts.state / "child.pid").read_text())
    assert not group_alive(child)
    with pytest.raises(ProcessLookupError):
        os.kill(child, 0)
    usage = _of(ws, "usage_reconciled")[0]["data"]
    assert (usage["known"], usage["charged"]["tokens"]) == (False, 100)  # missing usage keeps the reservation
    assert _of(ws, "branch_paused")[0]["data"] == {"branch": "b01", "reason": "failure_limit"}


def test_missing_host_executable_and_failure_limit_pauses_branch(
    capsys: pytest.CaptureFixture[str],
    toy_repo: Path,
    ws: Path,
    tmp_path: Path,
    host_probe: None,
    fake_hosts: FakeHosts,
) -> None:
    init_contract(capsys, ws, toy_repo, tmp_path, _contract(trials=3, failures=2), "--no-baseline")
    env = {"PATH": str(tmp_path / "empty"), "FAKE_HOST_DIR": str(fake_hosts.state)}
    code, payload = _cli(capsys, ws, "run", "--campaign", "c-1", env=env)
    assert (code, payload["stop_reason"]) == (0, "paused")
    assert [item["outcome"] for item in payload["attempts"]] == ["crashed", "crashed"]
    assert payload["attempts"][0]["error"] == "host_missing"
    state = _state(ws)
    assert state["branches"]["b01"]["status"] == "paused"
    assert state["branches"]["b01"]["failures"] == 2
    # Resuming the branch clears the failure count; the next run dispatches again.
    code, resumed = _cli(capsys, ws, "resume", "--campaign", "c-1", "--branch", "b01")
    assert (code, _state(ws)["branches"]["b01"]["status"]) == (0, "idle")
    assert resumed["campaign"] == "c-1"


def test_cancel_prevents_new_dispatch(
    capsys: pytest.CaptureFixture[str],
    toy_repo: Path,
    ws: Path,
    tmp_path: Path,
    host_probe: None,
    fake_hosts: FakeHosts,
) -> None:
    init_contract(capsys, ws, toy_repo, tmp_path, _contract(), "--no-baseline")
    opened = open_attempt(capsys, ws)
    code, cancelled = _cli(capsys, ws, "cancel", "--campaign", "c-1", "--reason", "enough")
    assert code == 0, cancelled
    assert cancelled["status"] == "cancelled"
    assert cancelled["killed_attempts"] == [opened["attempt"]]
    assert _of(ws, "attempt_fenced")[0]["data"] == {"reason": "cancelled"}
    code, payload = _run(capsys, ws, fake_hosts)
    assert (code, payload["error"]["code"]) == (3, "campaign_cancelled")
    assert fake_hosts.calls() == []
    assert len(_of(ws, "attempt_reserved")) == 1
    code, again = _cli(capsys, ws, "cancel", "--campaign", "c-1")
    assert (code, again["status"]) == (0, "cancelled")
    code, refused = _cli(capsys, ws, "pause", "--campaign", "c-1")
    assert (code, refused["error"]["code"]) == (3, "campaign_cancelled")


def test_a_cancel_seen_by_the_runner_and_a_cancel_that_kills_a_live_host(
    capsys: pytest.CaptureFixture[str],
    toy_repo: Path,
    ws: Path,
    tmp_path: Path,
    host_probe: None,
    fake_hosts: FakeHosts,
    crash_at: Any,
) -> None:
    from .conftest import SimulatedCrash

    init_contract(capsys, ws, toy_repo, tmp_path, _contract(), "--no-baseline")
    fake_hosts.plan([{"sleep": 30}])
    crash_at("after_launch")
    with pytest.raises(SimulatedCrash):
        _run(capsys, ws, fake_hosts)
    capsys.readouterr()
    crash_at("none")
    pgid = _state(ws)["attempts"]["att-0001"]["pgid"]
    lock = (ws / "campaigns/c-1/run.lock").open("w")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)  # a runner is live: the cancel only kills and fences
    try:
        code, cancelled = _cli(capsys, ws, "cancel", "--campaign", "c-1")
    finally:
        lock.close()
    assert (code, cancelled["status"], cancelled["killed_attempts"]) == (0, "cancelling", ["att-0001"])
    assert not group_alive(pgid)
    code, payload = _run(capsys, ws, fake_hosts)
    assert (code, payload["stop_reason"], payload["status"]) == (0, "cancelled", "cancelled")
    assert _state(ws)["attempts"]["att-0001"]["outcome"] == "cancelled"


def test_pause_stops_at_checkpoint_then_resume(
    capsys: pytest.CaptureFixture[str],
    toy_repo: Path,
    ws: Path,
    tmp_path: Path,
    host_probe: None,
    fake_hosts: FakeHosts,
) -> None:
    init_contract(capsys, ws, toy_repo, tmp_path, _contract(trials=1), "--no-baseline")
    code, paused = _cli(capsys, ws, "pause", "--campaign", "c-1", "--reason", "lunch")
    assert (code, paused["intent"]) == (0, {"scope": "campaign", "branch": None, "reason": "lunch"})
    code, payload = _run(capsys, ws, fake_hosts)
    assert (code, payload["stop_reason"], payload["attempts"]) == (0, "paused", [])
    assert _state(ws)["status"] == "paused"
    code, resumed = _cli(capsys, ws, "resume", "--campaign", "c-1")
    assert (code, resumed["status"]) == (0, "baselining")
    code, payload = _run(capsys, ws, fake_hosts)
    assert (code, payload["stop_reason"], len(payload["attempts"])) == (0, "budget_exhausted", 1)


def test_pause_of_a_branch_and_of_a_running_campaign(
    capsys: pytest.CaptureFixture[str],
    toy_repo: Path,
    ws: Path,
    tmp_path: Path,
    host_probe: None,
    fake_hosts: FakeHosts,
) -> None:
    init_contract(capsys, ws, toy_repo, tmp_path, _contract(), "--no-baseline")
    code, paused = _cli(capsys, ws, "pause", "--campaign", "c-1", "--branch", "b01")
    assert (code, paused["intent"]["scope"]) == (0, "branch")
    assert _state(ws)["branches"]["b01"]["status"] == "paused"
    code, payload = _run(capsys, ws, fake_hosts)
    assert (code, payload["stop_reason"]) == (0, "paused")
    code, _ = _cli(capsys, ws, "resume", "--campaign", "c-1", "--branch", "b01")
    assert _state(ws)["intents"]["branch_pauses"] == set()
    # A pause requested while a runner holds the lock is only an intent until the runner's checkpoint.
    lock = (ws / "campaigns/c-1/run.lock").open("w")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        _cli(capsys, ws, "pause", "--campaign", "c-1")
        assert (_state(ws)["status"], _state(ws)["intents"]["pause"]) == ("baselining", True)
        code, busy = _run(capsys, ws, fake_hosts)
        assert (code, busy["error"]["code"]) == (3, "runner_active")
        code, recovered = _cli(capsys, ws, "recover", "--campaign", "c-1")
        assert (code, recovered["reconciled_attempts"], recovered["reconciled_evaluations"]) == (0, [], [])
    finally:
        lock.close()
    code, payload = _run(capsys, ws, fake_hosts)
    assert (code, payload["stop_reason"], _state(ws)["status"]) == (0, "paused", "paused")


def test_ask_then_answer_resumes_branch(
    capsys: pytest.CaptureFixture[str],
    toy_repo: Path,
    ws: Path,
    tmp_path: Path,
    host_probe: None,
    fake_hosts: FakeHosts,
) -> None:
    init_contract(capsys, ws, toy_repo, tmp_path, _contract(), "--no-baseline")
    fake_hosts.plan([{"ask": "may I delete util.py?"}], [{"exit": 0}])
    code, payload = _run(capsys, ws, fake_hosts)
    assert (code, payload["stop_reason"]) == (0, "blocked")
    assert _state(ws)["branches"]["b01"]["question"] == "may I delete util.py?"
    assert _state(ws)["budget"]["reserved"]["tokens"] == 0  # compute released
    code, status = _cli(capsys, ws, "status", "--campaign", "c-1")
    assert status["branches"]["b01"]["status"] == "blocked"
    answer = tmp_path / "answer.txt"
    answer.write_text("yes, delete it", encoding="utf-8")
    code, answered = _cli(capsys, ws, "answer", "--campaign", "c-1", "--branch", "b01", "--file", str(answer))
    assert (code, answered["status"]) == (0, "idle")
    code, again = _cli(capsys, ws, "answer", "--campaign", "c-1", "--branch", "b01", "--text", "twice")
    assert (code, again["error"]["code"]) == (2, "usage")
    code, payload = _run(capsys, ws, fake_hosts)
    assert (code, payload["stop_reason"]) == (0, "budget_exhausted")
    reserved = _of(ws, "attempt_reserved")
    first, second = reserved[0]["data"], reserved[1]["data"]
    assert (second["packet"], second["resume_session"]) == ("recovery", first["session_id"])
    argv = fake_hosts.calls()[1]["argv"]
    assert argv[argv.index("--resume") + 1] == first["session_id"]
    prompt = (ws / "campaigns/c-1/attempts/att-0002/prompt.md").read_text()
    assert "yes, delete it" in prompt and "may I delete util.py?" in prompt


def test_admission_refused_while_reservations_hold_the_cap(
    capsys: pytest.CaptureFixture[str],
    toy_repo: Path,
    ws: Path,
    tmp_path: Path,
    host_probe: None,
    fake_hosts: FakeHosts,
) -> None:
    init_contract(capsys, ws, toy_repo, tmp_path, _contract(), "--no-baseline")
    open_attempt(capsys, ws)  # an interactive attempt holds the only worker slot and its tokens
    code, payload = _run(capsys, ws, fake_hosts, "--max-attempts", "1")
    assert (code, payload["stop_reason"]) == (0, "idle")
    assert payload["refused"]["limit"] == "workers"
    assert fake_hosts.calls() == []


def test_rejected_tip_resets_to_the_leader_and_a_better_submission_moves_best(
    capsys: pytest.CaptureFixture[str],
    toy_repo: Path,
    ws: Path,
    tmp_path: Path,
    host_probe: None,
    fake_hosts: FakeHosts,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from .conftest import Opened

    init_contract(capsys, ws, toy_repo, tmp_path, _contract(trials=3))
    base = git(toy_repo, "rev-parse", "HEAD")
    attempt = open_attempt(capsys, ws)
    opened = Opened(ws, toy_repo, attempt, worker_env(attempt))
    crashing = commit(opened.worktree, {"src/mode.txt": "crash\n"})
    assert submit(capsys, opened, monkeypatch)[0] == 0
    (opened.worktree / "src/notes.txt").write_text("", encoding="utf-8")  # the worktree is kept, dirty
    monkeypatch.chdir(tmp_path)
    assert _cli(capsys, ws, "attempt", "--campaign", "c-1", "--close", "att-0001")[0] == 0
    fake_hosts.plan(SMALLER)
    code, payload = _run(capsys, ws, fake_hosts, "--max-attempts", "1")
    assert (code, payload["stop_reason"]) == (0, "max_attempts")
    assert [item["kind"] for item in payload["decisions"]] == ["reject", "promote"], payload
    assert len(payload["attempts"]) == 1
    moves = [event["data"] for event in _of(ws, "branch_tip_moved")]
    assert moves[:2] == [
        {"branch": "b01", "tip": crashing, "reason": "submission"},
        {"branch": "b01", "tip": base, "reason": "reset"},  # one rejection used the bounded sequence
    ]
    assert _of(ws, "attempt_reserved")[1]["data"]["parent_commit"] == base
    state = _state(ws)
    assert state["branches"]["b01"]["best"]["submission"] == "sub-0002"
    assert state["leader"]["submission"] == "sub-0002"


def test_queued_evaluation_refused_by_the_evaluator_budget_closes_the_campaign(
    capsys: pytest.CaptureFixture[str],
    toy_repo: Path,
    ws: Path,
    tmp_path: Path,
    host_probe: None,
    fake_hosts: FakeHosts,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from .conftest import Opened

    contract = _contract(budget_extra=", evaluator_compute_minutes: 1.4")
    init_contract(capsys, ws, toy_repo, tmp_path, contract, "--no-baseline")
    attempt = open_attempt(capsys, ws)
    opened = Opened(ws, toy_repo, attempt, worker_env(attempt))
    commit(opened.worktree, {"src/value.txt": "1\n"})
    assert submit(capsys, opened, monkeypatch)[0] == 0
    monkeypatch.chdir(tmp_path)
    assert _cli(capsys, ws, "attempt", "--campaign", "c-1", "--close", "att-0001")[0] == 0
    code, payload = _run(capsys, ws, fake_hosts)
    assert (code, payload["stop_reason"]) == (0, "budget_exhausted")
    assert payload["submissions"] == [{"submission": "sub-0001", "refused": "admission_refused"}]
    assert _state(ws)["closed_reason"] == "evaluator_budget"


def test_run_refuses_host_none_and_resume_refuses_a_drifted_profile(
    capsys: pytest.CaptureFixture[str],
    toy_repo: Path,
    ws: Path,
    tmp_path: Path,
    host_probe: None,
    fake_hosts: FakeHosts,
) -> None:
    init_contract(capsys, ws, toy_repo, tmp_path, _contract(host="none"), "--no-baseline")
    code, payload = _run(capsys, ws, fake_hosts)
    assert (code, payload["error"]["code"]) == (2, "usage")
    with Ledger(ws / "campaigns/c-1/events.jsonl", "c-1").transaction("operator", timeout=1) as transaction:
        transaction.append("campaign_paused", {"reason": "evaluator_drift"})
    code, payload = _cli(capsys, ws, "resume", "--campaign", "c-1")
    assert (code, payload["error"]["code"]) == (3, "campaign_paused")
    assert payload["error"]["details"] == {"reason": "evaluator_drift"}


def test_recover_after_a_killed_runner_reconciles(
    capsys: pytest.CaptureFixture[str],
    toy_repo: Path,
    ws: Path,
    tmp_path: Path,
    host_probe: None,
    fake_hosts: FakeHosts,
    crash_at: Any,
) -> None:
    from .conftest import SimulatedCrash

    init_contract(capsys, ws, toy_repo, tmp_path, _contract(), "--no-baseline")
    fake_hosts.plan([{"sleep": 30}])
    crash_at("after_launch")
    with pytest.raises(SimulatedCrash):
        _run(capsys, ws, fake_hosts)
    capsys.readouterr()
    crash_at("none")
    record = _state(ws)["attempts"]["att-0001"]
    assert record["status"] == "running" and group_alive(record["pgid"])
    code, recovered = _cli(capsys, ws, "recover", "--campaign", "c-1")
    assert code == 0, recovered
    assert recovered["reconciled_attempts"] == [{"attempt": "att-0001", "outcome": "lost"}]
    assert not group_alive(record["pgid"])
    assert _state(ws)["attempts"]["att-0001"]["status"] == "ended"
    usage = _of(ws, "usage_reconciled")[-1]["data"]
    assert (usage["target"], usage["known"]) == ("att-0001", False)


class UnhandledSignalError(Exception):
    """What a signal raises in these tests when `run` installed no handler of its own."""


def _unhandled(number: int, frame: Any) -> None:
    raise UnhandledSignalError(number)


def _when_started(fake_hosts: FakeHosts, then: Any) -> Any:
    """A `_wait` that acts once the fake host has started its sleeping child, then waits as usual."""
    wait = autoresearch_runner._wait
    child_pid = fake_hosts.state / "child.pid"

    def started(process: Any, timeout: float, grace: float) -> tuple:
        for _ in range(1000):
            if child_pid.exists() or process.poll() is not None:
                break
            time.sleep(0.01)
        then()
        return wait(process, timeout, grace)

    return started


def _kill_leftover(ws: Path) -> None:
    """Stop a host a failing run left behind, so a red test does not leak a sleeping process."""
    pid_file = ws / "campaigns/c-1/attempts/att-0001/pid"
    with contextlib.suppress(OSError, ValueError):
        os.killpg(int(pid_file.read_text().split()[0]), signal.SIGKILL)


def _lock_free(ws: Path) -> bool:
    with (ws / "campaigns/c-1/run.lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True


@pytest.mark.parametrize("number", [signal.SIGTERM, signal.SIGINT])
def test_a_signal_to_run_kills_its_worker_and_ends_the_attempt(
    capsys: pytest.CaptureFixture[str],
    toy_repo: Path,
    ws: Path,
    tmp_path: Path,
    host_probe: None,
    fake_hosts: FakeHosts,
    monkeypatch: pytest.MonkeyPatch,
    number: int,
) -> None:
    init_contract(capsys, ws, toy_repo, tmp_path, _contract(), "--no-baseline")
    fake_hosts.plan([{"sleep": 30}])
    monkeypatch.setattr(autoresearch_runner, "_wait", _when_started(fake_hosts, lambda: os.kill(os.getpid(), number)))
    previous = signal.signal(number, _unhandled)
    try:
        code, payload = _run(capsys, ws, fake_hosts)
    finally:
        restored = signal.signal(number, previous)
        _kill_leftover(ws)
    assert restored is _unhandled  # run put back the handler it found
    assert (code, payload["error"]["code"], payload["error"]["details"]) == (
        128 + number,
        "interrupted",
        {"signal": number},
    )
    record = _state(ws)["attempts"]["att-0001"]
    assert (record["status"], record["outcome"]) == ("ended", "cancelled")
    assert not group_alive(record["pgid"])
    with pytest.raises(ProcessLookupError):
        os.kill(int((fake_hosts.state / "child.pid").read_text()), 0)
    usage = [event["data"] for event in _of(ws, "usage_reconciled") if event["data"]["target"] == "att-0001"]
    assert [item["known"] for item in usage] == [False]  # the killed host reported nothing: reservation kept
    assert _lock_free(ws)


def test_an_error_in_run_kills_its_worker_and_ends_the_attempt_lost(
    capsys: pytest.CaptureFixture[str],
    toy_repo: Path,
    ws: Path,
    tmp_path: Path,
    host_probe: None,
    fake_hosts: FakeHosts,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    init_contract(capsys, ws, toy_repo, tmp_path, _contract(), "--no-baseline")
    fake_hosts.plan([{"sleep": 30}])

    def fail() -> None:
        raise RuntimeError("an internal error while the host runs")

    monkeypatch.setattr(autoresearch_runner, "_wait", _when_started(fake_hosts, fail))
    try:
        with pytest.raises(RuntimeError):
            _run(capsys, ws, fake_hosts)
    finally:
        _kill_leftover(ws)
    record = _state(ws)["attempts"]["att-0001"]
    assert (record["status"], record["outcome"]) == ("ended", "lost")
    assert not group_alive(record["pgid"])
    assert _lock_free(ws)


@pytest.mark.parametrize("command", ["recover", "cancel"])
def test_a_recorded_group_that_is_no_longer_ours_is_not_signalled(
    capsys: pytest.CaptureFixture[str],
    toy_repo: Path,
    ws: Path,
    tmp_path: Path,
    host_probe: None,
    fake_hosts: FakeHosts,
    crash_at: Any,
    monkeypatch: pytest.MonkeyPatch,
    command: str,
) -> None:
    from .conftest import SimulatedCrash

    init_contract(capsys, ws, toy_repo, tmp_path, _contract(), "--no-baseline")
    fake_hosts.plan([{"sleep": 30}])
    crash_at("after_launch")
    with pytest.raises(SimulatedCrash):
        _run(capsys, ws, fake_hosts)
    capsys.readouterr()
    crash_at("none")
    pgid = _state(ws)["attempts"]["att-0001"]["pgid"]
    # After a reboot the recorded id may name another process: its start time differs from the one
    # recorded at launch, so the group is treated as gone and left alone.
    monkeypatch.setattr(autoresearch_procs, "identity", lambda pid: "a later process", raising=False)
    try:
        code, payload = _cli(capsys, ws, command, "--campaign", "c-1")
        assert code == 0, payload
        assert group_alive(pgid)
    finally:
        _kill_leftover(ws)
    record = _state(ws)["attempts"]["att-0001"]
    assert (record["status"], record["outcome"]) == ("ended", "lost" if command == "recover" else "cancelled")


@pytest.mark.parametrize("point", ["before_append:attempt_started", "after_append:attempt_reserved"])
def test_recover_resolves_an_ambiguous_launch_from_its_pid_file(
    capsys: pytest.CaptureFixture[str],
    toy_repo: Path,
    ws: Path,
    tmp_path: Path,
    host_probe: None,
    fake_hosts: FakeHosts,
    crash_at: Any,
    point: str,
) -> None:
    from .conftest import SimulatedCrash

    init_contract(capsys, ws, toy_repo, tmp_path, _contract(), "--no-baseline")
    fake_hosts.plan([{"sleep": 30}])
    crash_at(point)
    with pytest.raises(SimulatedCrash):
        _run(capsys, ws, fake_hosts)
    capsys.readouterr()
    crash_at("none")
    pid_file = ws / "campaigns/c-1/attempts/att-0001/pid"
    launched = point.startswith("before_append")  # the host started; only its pid file says so
    assert pid_file.is_file() == launched and _state(ws)["attempts"]["att-0001"]["pgid"] is None
    pgid = int(pid_file.read_text().split()[0]) if launched else None
    try:
        assert pgid is None or group_alive(pgid)
        code, recovered = _cli(capsys, ws, "recover", "--campaign", "c-1")
        assert pgid is None or not group_alive(pgid)  # killed by recover, its start time matching
    finally:
        _kill_leftover(ws)
    assert (code, recovered["reconciled_attempts"]) == (0, [{"attempt": "att-0001", "outcome": "lost"}])


def test_recover_marks_an_interrupted_evaluation_invalid(
    capsys: pytest.CaptureFixture[str],
    toy_repo: Path,
    ws: Path,
    tmp_path: Path,
    host_probe: None,
    crash_at: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from .conftest import Opened, SimulatedCrash

    init_contract(capsys, ws, toy_repo, tmp_path, _contract())
    attempt = open_attempt(capsys, ws)
    opened = Opened(ws, toy_repo, attempt, worker_env(attempt))
    commit(opened.worktree, {"src/value.txt": "1\n"})
    assert submit(capsys, opened, monkeypatch)[0] == 0
    crash_at("after_evidence")
    with pytest.raises(SimulatedCrash):
        _cli(capsys, ws, "evaluate", "--campaign", "c-1", "--submission", "sub-0001")
    capsys.readouterr()
    crash_at("none")
    code, recovered = _cli(capsys, ws, "recover", "--campaign", "c-1")
    assert (code, recovered["reconciled_evaluations"], recovered["reconciled_attempts"]) == (0, ["ev-0002"], [])
    record = _state(ws)["evaluations"]["ev-0002"]
    assert (record["status"], record["invalid_reason"]) == ("invalid", "interrupted")
    assert git(toy_repo, "status", "--porcelain") == ""


@pytest.mark.parametrize(
    ("record", "intents", "waited", "outcome"),
    [
        ({"fenced": False, "submissions": []}, {"cancel": False}, (True, None, 9), "timeout"),
        ({"fenced": True, "submissions": []}, {"cancel": False}, (False, None, 15), "cancelled"),
        ({"fenced": False, "submissions": []}, {"cancel": True}, (False, 0, None), "cancelled"),
        ({"fenced": False, "submissions": ["sub-0001"]}, {"cancel": False}, (False, 1, None), "submitted"),
        ({"fenced": False, "submissions": []}, {"cancel": False}, (False, None, 9), "killed"),
        ({"fenced": False, "submissions": []}, {"cancel": False}, (False, 2, None), "crashed"),
        ({"fenced": False, "submissions": []}, {"cancel": False}, (False, 0, None), "exited"),
    ],
)
def test_attempt_outcomes(record: dict, intents: dict, waited: tuple, outcome: str) -> None:
    assert autoresearch_runner._outcome(record, {"intents": intents}, waited) == outcome


def test_best_verified_compares_in_the_metric_direction() -> None:
    best = {"score": 10}
    assert autoresearch_runner._better("lower", 9, best) and not autoresearch_runner._better("lower", 10, best)
    assert autoresearch_runner._better("higher", 11, best) and not autoresearch_runner._better("higher", 9, best)
    assert autoresearch_runner._better("lower", 99, None)


def _pinned_and_requested(
    capsys: pytest.CaptureFixture[str], ws: Path, toy_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> str:
    """Campaign c-1 with its baseline, sub-0001 pinned and its evaluation requested (marker held)."""
    import autoresearch_evaluate
    from autoresearch_cli import Context

    from .conftest import Opened

    init_contract(capsys, ws, toy_repo, tmp_path, _contract())
    attempt = open_attempt(capsys, ws)
    opened = Opened(ws, toy_repo, attempt, worker_env(attempt))
    commit(opened.worktree, {"src/value.txt": "1\n"})
    assert submit(capsys, opened, monkeypatch)[0] == 0
    monkeypatch.chdir(tmp_path)
    return autoresearch_evaluate.request_candidate(Context(workspace=ws, env={}), "c-1", "sub-0001")


def test_recover_leaves_a_live_evaluation_alone_and_invalidates_a_dead_one(
    capsys: pytest.CaptureFixture[str],
    toy_repo: Path,
    ws: Path,
    tmp_path: Path,
    host_probe: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import autoresearch_evaluate
    from autoresearch_cli import Context
    from autoresearch_errors import LockTimeoutError

    evaluation = _pinned_and_requested(capsys, ws, toy_repo, tmp_path, monkeypatch)
    marker = autoresearch_evaluate.marker_path(ws, "c-1", evaluation)
    assert marker.is_file()
    code, recovered = _cli(capsys, ws, "recover", "--campaign", "c-1")
    assert (code, recovered["reconciled_evaluations"]) == (0, [])  # its evaluate is alive
    assert _state(ws)["evaluations"][evaluation]["status"] == "requested"
    autoresearch_evaluate.release_markers()  # the evaluating process dies
    fd = os.open(marker, os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX)  # another live evaluate holds it now
    context = Context(workspace=ws, env={"AUTORESEARCH_LOCK_TIMEOUT": "0.02"})
    with pytest.raises(LockTimeoutError):
        autoresearch_evaluate.evaluate_local(context, "c-1", evaluation)
    os.close(fd)
    code, recovered = _cli(capsys, ws, "recover", "--campaign", "c-1")
    assert (code, recovered["reconciled_evaluations"]) == (0, [evaluation])
    record = _state(ws)["evaluations"][evaluation]
    assert (record["status"], record["invalid_reason"]) == ("invalid", "interrupted")


def test_resume_new_segment_rebaselines_after_drift_and_never_compares_across_segments(
    capsys: pytest.CaptureFixture[str],
    toy_repo: Path,
    ws: Path,
    tmp_path: Path,
    host_probe: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import autoresearch_evaluate
    from autoresearch_cli import Context

    evaluation = _pinned_and_requested(capsys, ws, toy_repo, tmp_path, monkeypatch)
    autoresearch_evaluate.release_markers()
    with Ledger(ws / "campaigns/c-1/events.jsonl", "c-1").transaction("operator", timeout=1) as transaction:
        transaction.append("campaign_paused", {"reason": "evaluator_drift"})
    code, payload = _cli(capsys, ws, "resume", "--campaign", "c-1", "--base", "HEAD")
    assert (code, payload["error"]["code"]) == (2, "usage")  # --base needs --new-segment
    code, payload = _cli(capsys, ws, "resume", "--campaign", "c-1", "--new-segment", "--base", "no-such-rev")
    assert (code, payload["error"]["code"]) == (4, "contract_invalid")
    fd = os.open(ws / "campaigns/c-1/run.lock", os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX)  # a live runner
    code, payload = _cli(capsys, ws, "resume", "--campaign", "c-1", "--new-segment")
    assert (code, payload["error"]["code"]) == (3, "runner_active")
    os.close(fd)
    code, payload = _cli(capsys, ws, "resume", "--campaign", "c-1", "--new-segment")
    assert code == 0, payload
    assert (payload["status"], payload["segment"], payload["baseline"]["status"]) == ("active", "seg-2", "established")
    state = _state(ws)
    assert state["segments"]["seg-2"]["reason"] == "rebaseline" and state["paused_reason"] is None
    assert state["leader"]["stage"] == "baseline" and state["segment"] == "seg-2"
    assert git(toy_repo, "rev-parse", "refs/autoresearch/c-1/baseline-seg-2") == state["baseline"]["commit"]
    assert (ws / "campaigns/c-1/resolved-seg-2.json").is_file()
    result = autoresearch_evaluate.evaluate_and_decide(Context(workspace=ws, env={}), "c-1", evaluation)
    assert result["score"] is not None  # evaluated in seg-1, smaller than the baseline ...
    assert result["decision"]["kind"] == "reject"  # ... but never compared with seg-2's baseline
    assert "seg-1" in result["decision"]["reason"]
    code, payload = _cli(capsys, ws, "resume", "--campaign", "c-1", "--new-segment")
    assert code == 0 and payload["segment"] == "seg-3"  # an operator may re-baseline an active campaign

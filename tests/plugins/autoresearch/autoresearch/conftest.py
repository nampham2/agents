"""Shared fixtures of the autoresearch tests: an injected clock, a campaign ledger and crash points."""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, NamedTuple

import autoresearch_ledger
import pytest
from autoresearch_ledger import Ledger

from tests import templates


class SimulatedCrash(BaseException):
    """Raised at a fault point to stand for the process dying there."""


class Clock:
    """A clock that moves only when a test moves it."""

    def __init__(self) -> None:
        self.value = datetime(2026, 12, 31, 12, 0, 0, 123000, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += timedelta(seconds=seconds)


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    root = tmp_path / "ws"
    (root / "campaigns" / "c1").mkdir(parents=True)
    return root


@pytest.fixture
def ledger(workspace: Path, clock: Clock) -> Ledger:
    return autoresearch_ledger.campaign_ledger(workspace, "c1", now=clock)


@pytest.fixture
def crash_at(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], list[str]]:
    """Make `autoresearch_ledger.fault` raise SimulatedCrash at one named point; returns the points seen."""

    def arm(point: str) -> list[str]:
        seen: list[str] = []

        def fault(name: str) -> None:
            seen.append(name)
            if name == point:
                raise SimulatedCrash(name)

        monkeypatch.setattr(autoresearch_ledger, "fault", fault)
        return seen

    return arm


# The toy target repository of section 10.1, built once per worker and copied per test.
GIT_ENV = {
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
    **templates.NO_MAINTENANCE,
}

TOY_PROFILE = """\
schema_version: 1
name: toy-v1
mode: deterministic
entry:
  command: [python3, .autoresearch/score.py]
  timeout_seconds: 60
checks:
  - {name: toy-check, command: [python3, .autoresearch/check.py], timeout_seconds: 30}
metric: {name: bytes, json_path: metrics.bytes, direction: lower}
harness_paths: [.autoresearch/]
artifacts:
  - {path: model.bin, required: false}
workloads:
  search: {name: dev, path: traces/dev.jsonl}
"""

# The toy harness: the metric is the byte count of `src/` plus a declared `model.bin` artifact, as the
# evaluator worktree holds them; `src/mode.txt` containing "crash" makes it exit 3 without a result.
TOY_SCORE = """\
import json, os, pathlib, sys
src = pathlib.Path("src")
mode = src / "mode.txt"
if mode.is_file() and mode.read_text().strip() == "crash":
    sys.exit(3)
files = [path for path in src.rglob("*") if path.is_file()] + [pathlib.Path("model.bin")]
total = sum(path.stat().st_size for path in files if path.is_file())
result = {"schema_version": 1, "metrics": {"bytes": total}}
pathlib.Path(os.environ["AUTORESEARCH_RESULT_FILE"]).write_text(json.dumps(result))
"""

BUNDLE_PROFILE = TOY_PROFILE.replace("toy-v1", "bundle-bytes-v1")

LATENCY_PROFILE = """\
schema_version: 1
name: api-latency-v1
mode: paired-latency            # deterministic | paired-latency
entry:
  command: [python3, .autoresearch/bench.py]    # argv list, or a string run by /bin/sh -c
  timeout_seconds: 900
  env: [LANG]
checks:
  - {name: api-behavior, command: [python3, -m, pytest, -q, tests/api], timeout_seconds: 600}
  - {name: workload-completeness, command: [python3, .autoresearch/complete.py], timeout_seconds: 60}
metric:
  name: p95_ms
  json_path: metrics.p95_ms
  direction: lower
  minimum_gain: 1.0
  unit: ms
tie_policy: {candidate_order: submission_sequence}
harness_paths: [.autoresearch/]
artifacts:
  - {path: model.bin, required: false}
workloads:
  search: {name: dev-trace, path: traces/dev.jsonl}
  confirmation: {name: reserved-trace, path: traces/reserved.jsonl}
  final: {name: sealed-trace, path: traces/sealed.jsonl}
determinism: {baseline_repeats: 1}
measurement:
  pairs: 10
  warmup_requests: 200
  offered_load_rps: 50
  request_count: 2000
  concurrency: 8
  request_timeout_ms: 2000
  error_policy: count
  throughput_floor: {min_success_ratio: 0.99, min_rps: 45}
  quantile: {q: 0.95, method: nearest_rank}
  bootstrap: {resamples: 2000, confidence: 0.95, seed: 1}
  order_seed: 7
  block_size: 1
backend:
  kind: local
"""

TOY_FILES = {
    "src/value.txt": "12345\n",
    "src/util.py": "VALUE = 1\n",
    ".autoresearch/profiles/toy-v1.yaml": TOY_PROFILE,
    ".autoresearch/profiles/bundle-bytes-v1.yaml": BUNDLE_PROFILE,
    ".autoresearch/profiles/api-latency-v1.yaml": LATENCY_PROFILE,
    ".autoresearch/score.py": TOY_SCORE,
    ".autoresearch/check.py": "print('check')\n",
    "traces/dev.jsonl": '{"request": 1}\n',
    "traces/reserved.jsonl": '{"request": 2}\n',
    "traces/sealed.jsonl": '{"request": 3}\n',
}


def git(cwd: Path, *arguments: str) -> str:
    """Run git for a fixture; PATH is read now (the session's macOS git fixture changes it)."""
    completed = subprocess.run(
        ["git", "-C", str(cwd), *arguments],
        check=True,
        capture_output=True,
        text=True,
        env={**os.environ, **GIT_ENV},
    )
    return completed.stdout.strip()


def build_toy(root: Path) -> Path:
    repository = root / "repo"
    repository.mkdir(parents=True)
    git(repository, "init", "-q", "-b", "main")
    for name, text in TOY_FILES.items():
        (repository / name).parent.mkdir(parents=True, exist_ok=True)
        (repository / name).write_text(text, encoding="utf-8")
    git(repository, "add", "-A")
    git(repository, "commit", "-q", "-m", "toy")
    return repository


@pytest.fixture
def toy_repo(tmp_path: Path) -> Path:
    return templates.repository(tmp_path, "autoresearch-toy", build_toy)


@pytest.fixture
def ws(tmp_path: Path) -> Path:
    """An empty workspace path beside, never inside, the toy repository."""
    return tmp_path / "ws"


@pytest.fixture
def host_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    """Freeze without running a real host CLI: the version probe answers a fixed string."""
    import autoresearch_hosts

    monkeypatch.setattr(autoresearch_hosts, "host_version", lambda name: f"{name} 9.9.9")


def write_contract(directory: Path, text: str, name: str = "contract.yaml") -> Path:
    path = directory / name
    path.write_text(text, encoding="utf-8")
    return path


def run_cli(
    capsys: pytest.CaptureFixture[str], argv: list[str], env: dict[str, str] | None = None
) -> tuple[int, dict[str, Any]]:
    """`autoresearch_cli.main` in process; the one JSON object it printed."""
    import autoresearch_cli

    code = autoresearch_cli.main(argv, env=env or {})
    out = capsys.readouterr().out
    assert out.count("\n") == 1, out
    return code, json.loads(out)


CAMPAIGN_CONTRACT = """\
task_id: bundle-size
objective: Reduce packaged bytes while preserving behavior.
mutable_paths: [src/]
evaluation: {profile: bundle-bytes-v1}
budget: {max_trials: 8}
"""


def init_campaign(
    capsys: pytest.CaptureFixture[str], ws: Path, repo: Path, directory: Path, *extra: str
) -> dict[str, Any]:
    """`init` of the toy campaign `c-1` (with its baseline unless `--no-baseline` is passed)."""
    contract = write_contract(directory, CAMPAIGN_CONTRACT, "campaign.yaml")
    argv = ["--workspace", str(ws), "init", "--contract", str(contract), "--repo", str(repo)]
    code, payload = run_cli(capsys, [*argv, "--campaign-id", "c-1", *extra])
    assert code == 0, payload
    return payload


def worker_env(opened: dict[str, Any]) -> dict[str, str]:
    """The environment `attempt` printed, plus PATH so the harness and git can run."""
    return {**opened["env"], "PATH": os.environ["PATH"]}


class Opened(NamedTuple):
    ws: Path
    repo: Path
    attempt: dict[str, Any]
    env: dict[str, str]

    @property
    def worktree(self) -> Path:
        return Path(self.attempt["worktree"])


def open_attempt(capsys: pytest.CaptureFixture[str], ws: Path, *extra: str) -> dict[str, Any]:
    code, payload = run_cli(capsys, ["--workspace", str(ws), "attempt", "--campaign", "c-1", *extra])
    assert code == 0, payload
    return payload


@pytest.fixture
def opened(capsys: pytest.CaptureFixture[str], toy_repo: Path, ws: Path, tmp_path: Path, host_probe: None) -> Opened:
    init_campaign(capsys, ws, toy_repo, tmp_path)
    attempt = open_attempt(capsys, ws)
    return Opened(ws, toy_repo, attempt, worker_env(attempt))


def commit(worktree: Path, files: dict[str, str], message: str = "change") -> str:
    for name, text in files.items():
        (worktree / name).parent.mkdir(parents=True, exist_ok=True)
        (worktree / name).write_text(text, encoding="utf-8")
    git(worktree, "add", "-A")
    git(worktree, "commit", "-q", "-m", message)
    return git(worktree, "rev-parse", "HEAD")


def submit(
    capsys: pytest.CaptureFixture[str], opened: Opened, monkeypatch: pytest.MonkeyPatch, *argv: str
) -> tuple[int, dict[str, Any]]:
    monkeypatch.chdir(opened.worktree)
    return run_cli(capsys, ["submit", "--hypothesis", "smaller", *argv], opened.env)


# Fake host executables (section 10.1): one script installed as both host names on a PATH directory.
# Each invocation records its argv, cwd and worker environment to `calls.jsonl`, then follows the next
# plan of `plan.json` (the last plan repeats): write files, commit, submit or ask through
# `$AUTORESEARCH_BIN`, sleep in a child of its own process group, print usage or omit it, exit.
FAKE_HOST = """\
import json, os, pathlib, subprocess, sys

name = pathlib.Path(sys.argv[0]).name
state = pathlib.Path(os.environ["FAKE_HOST_DIR"])
calls = state / "calls.jsonl"
count = len(calls.read_text().splitlines()) if calls.exists() else 0
names = ("AUTORESEARCH_", "GIT_AUTHOR", "GIT_COMMITTER")
record = {"name": name, "argv": sys.argv[1:], "cwd": os.getcwd(),
          "env": {key: value for key, value in os.environ.items() if key.startswith(names)}}
with calls.open("a") as handle:
    handle.write(json.dumps(record) + "\\n")
plans = json.loads((state / "plan.json").read_text())
plan = plans[min(count, len(plans) - 1)]
git_env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}
argv = sys.argv[1:]
flag = "--resume" if "--resume" in argv else "--session-id"
session = argv[argv.index(flag) + 1] if flag in argv else None
usage, code = True, 0
for step in plan:
    (kind, value), = step.items()
    if kind == "write":
        for path, text in value.items():
            pathlib.Path(path).parent.mkdir(parents=True, exist_ok=True)
            pathlib.Path(path).write_text(text)
    elif kind == "commit":
        subprocess.run(["git", "add", "-A"], check=True, env=git_env)
        subprocess.run(["git", "commit", "-q", "-m", value], check=True, env=git_env)
    elif kind in ("submit", "ask"):
        option = "--hypothesis" if kind == "submit" else "--question"
        bin = os.environ["AUTORESEARCH_BIN"]
        subprocess.run([bin, kind, option, value], stdout=sys.stderr, check=False)
    elif kind == "sleep":
        child = subprocess.Popen(["sleep", str(value)])
        (state / "child.pid").write_text(str(child.pid))
        child.wait()
    elif kind == "usage":
        usage = value
    elif kind == "exit":
        code = value
if name == "pi":
    print(json.dumps({"type": "session", "id": session or "none"}))
    if usage:
        counts = {"input": 100, "output": 50, "cacheWrite": 10, "cacheRead": 5, "cost": {"total": 0.25}}
        message = {"role": "assistant", "usage": counts}
        print(json.dumps({"type": "message_end", "message": message}))
else:
    result = {"type": "result", "subtype": "success", "is_error": False, "num_turns": 3, "session_id": session}
    if usage:
        result["total_cost_usd"] = 0.25
        result["usage"] = {"input_tokens": 100, "output_tokens": 50, "cache_creation_input_tokens": 10,
                           "cache_read_input_tokens": 5}
    print(json.dumps(result))
sys.exit(code)
"""


class FakeHosts(NamedTuple):
    bin: Path
    state: Path

    def plan(self, *plans: list[dict[str, Any]]) -> None:
        (self.state / "plan.json").write_text(json.dumps(list(plans)), encoding="utf-8")

    def calls(self) -> list[dict[str, Any]]:
        path = self.state / "calls.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def env(self, **extra: str) -> dict[str, str]:
        """The operator environment of a `run`: the fake hosts first on PATH."""
        return {"PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}", "FAKE_HOST_DIR": str(self.state), **extra}


@pytest.fixture
def fake_hosts(tmp_path: Path) -> FakeHosts:
    import sys

    directory, state = tmp_path / "fake-bin", tmp_path / "fake-state"
    directory.mkdir()
    state.mkdir()
    for name in ("claude", "pi"):
        path = directory / name
        path.write_text(f"#!{sys.executable}\n{FAKE_HOST}", encoding="utf-8")
        path.chmod(0o755)
    hosts = FakeHosts(directory, state)
    hosts.plan([])
    return hosts


def init_contract(
    capsys: pytest.CaptureFixture[str], ws: Path, repo: Path, directory: Path, text: str, *extra: str
) -> dict[str, Any]:
    """`init` of campaign `c-1` from a contract text."""
    contract = write_contract(directory, text, "campaign.yaml")
    argv = ["--workspace", str(ws), "init", "--contract", str(contract), "--repo", str(repo), "--campaign-id", "c-1"]
    code, payload = run_cli(capsys, [*argv, *extra])
    assert code == 0, payload
    return payload

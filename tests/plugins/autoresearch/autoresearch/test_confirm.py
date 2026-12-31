"""Paired confirmation and the final held-out run (section 6.6) with a fake latency harness: a tiny
script that reports the latency written in `src/latency.txt`, so no real load is generated."""

from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
from typing import Any

import autoresearch_confirm as confirm
import pytest
from autoresearch_cli import main
from autoresearch_errors import LockTimeoutError, RefusedError
from autoresearch_ledger import Ledger
from autoresearch_procs import ProcResult
from autoresearch_workspace import Layout

from .conftest import Opened, SimulatedCrash, commit, git, open_attempt, run_cli, submit, worker_env, write_contract

FAKE_PROFILE = """\
schema_version: 1
name: fake-latency-v1
mode: paired-latency
entry: {command: [python3, .autoresearch/bench.py], timeout_seconds: 30}
checks:
  - {name: smoke, command: [python3, .autoresearch/check.py], timeout_seconds: 30}
metric: {name: p95_ms, json_path: metrics.p95_ms, direction: lower, minimum_gain: 1.0}
harness_paths: [.autoresearch/]
workloads:
  search: {name: dev-trace, path: traces/dev.jsonl}
  confirmation: {name: reserved-trace, path: traces/reserved.jsonl}
  final: {name: sealed-trace, path: traces/sealed.jsonl}
measurement:
  pairs: 2
  warmup_requests: 0
  offered_load_rps: 100
  request_count: 20
  concurrency: 1
  request_timeout_ms: 100
  error_policy: count
  throughput_floor: {min_success_ratio: 0.99, min_rps: 45}
  quantile: {q: 0.95, method: nearest_rank}
  bootstrap: {resamples: 200, confidence: 0.95, seed: 1}
  order_seed: 7
  block_size: 1
"""

# The fake harness: 20 requests in 0.2 s, every latency equal to src/latency.txt plus a small
# per-pair jitter, appended as one measurement line; the result file carries the p95 for dev runs.
FAKE_BENCH = """\
import json, os, pathlib
latency = float(pathlib.Path("src/latency.txt").read_text())
pair = int(os.environ.get("AUTORESEARCH_PAIR") or 0)
samples = [latency + 0.1 * pair] * 20
line = {"requests_sent": 20, "ok": 20, "errors": 0, "timeouts": 0, "duration_s": 0.2, "samples_ms": samples}
with open(os.environ["AUTORESEARCH_MEASUREMENTS_FILE"], "a") as handle:
    handle.write(json.dumps(line) + "\\n")
result = {"metrics": {"p95_ms": latency}}
pathlib.Path(os.environ["AUTORESEARCH_RESULT_FILE"]).write_text(json.dumps(result))
"""

CONTRACT = """\
task_id: fake-latency
objective: Lower p95 latency.
mutable_paths: [src/]
evaluation: {profile: fake-latency-v1}
budget: {max_trials: 4, reserved_confirmation_minutes: 10}
"""


@pytest.fixture
def paired(capsys: pytest.CaptureFixture[str], toy_repo: Path, ws: Path, tmp_path: Path, host_probe: None) -> Opened:
    files = {
        ".autoresearch/profiles/fake-latency-v1.yaml": FAKE_PROFILE,
        ".autoresearch/bench.py": FAKE_BENCH,
        "src/latency.txt": "50\n",
    }
    commit(toy_repo, files, "fake latency harness")
    contract = write_contract(tmp_path, CONTRACT, "paired.yaml")
    argv = ["--workspace", str(ws), "init", "--contract", str(contract), "--repo", str(toy_repo)]
    code, payload = run_cli(capsys, [*argv, "--campaign-id", "c-1"])
    assert (code, payload["baseline"]["score"]) == (0, 50), payload
    attempt = open_attempt(capsys, ws)
    return Opened(ws, toy_repo, attempt, worker_env(attempt))


def _evaluate(capsys: pytest.CaptureFixture[str], ws: Path, *argv: str) -> tuple[int, dict[str, Any]]:
    return run_cli(capsys, ["--workspace", str(ws), "evaluate", "--campaign", "c-1", *argv])


def _events(ws: Path, kind: str) -> list[dict[str, Any]]:
    return [event for event in Ledger(ws / "campaigns/c-1/events.jsonl", "c-1").read() if event["type"] == kind]


def test_a_material_change_is_confirmed_paired_and_the_final_runs_once(
    capsys: pytest.CaptureFixture[str], paired: Opened, monkeypatch: pytest.MonkeyPatch, crash_at: Any
) -> None:
    head = commit(paired.worktree, {"src/latency.txt": "40\n"})
    assert submit(capsys, paired, monkeypatch)[0] == 0
    crash_at("before_decision_append")  # confirmed, not yet decided: the rerun reuses the confirmation
    with pytest.raises(SimulatedCrash):
        main(["--workspace", str(paired.ws), "evaluate", "--campaign", "c-1", "--submission", "sub-0001"], env={})
    capsys.readouterr()
    crash_at("none")
    code, payload = _evaluate(capsys, paired.ws, "--submission", "sub-0001")
    assert (code, payload["evaluation"], payload["score"]) == (0, "ev-0002", 40)
    assert (payload["decision"]["kind"], payload["decision"]["evaluations"]) == ("promote", ["ev-0002", "ev-0003"])
    (requested,) = [event for event in _events(paired.ws, "evaluation_requested") if event["evaluation"] == "ev-0003"]
    assert requested["data"]["role"] == "confirmation" and requested["data"]["commit"] == head
    assert requested["data"]["reservation"]["pool"] == "confirmation"
    completed = _events(paired.ws, "evaluation_completed")[-1]["data"]
    assert completed["paired"]["gains"] == [10.0, 10.0] and completed["paired"]["lcb"] == 10.0
    assert completed["paired"]["order_seed"] == 7 and len(completed["paired"]["order"]) == 2
    status = run_cli(capsys, ["--workspace", str(paired.ws), "status", "--campaign", "c-1"])[1]
    assert (status["leader"]["stage"], status["leader"]["score"]) == ("confirmation", 40.05)
    evidence = paired.ws / "campaigns/c-1/evidence/ev-0003"
    lines = (evidence / "finalist" / "measurements.jsonl").read_bytes().splitlines()
    assert len(lines) == 2 and json.loads((evidence / "result.json").read_bytes())["runs"][0]["error"] is None
    assert _evaluate(capsys, paired.ws, "--repeat", "ev-0002")[1]["error"]["code"] == "usage"
    code, final = _evaluate(capsys, paired.ws, "--final")
    assert (code, final["final"]["leader"]["score"], final["final"]["baseline"]["score"]) == (0, 40.05, 50.05)
    assert _evaluate(capsys, paired.ws, "--final")[1]["error"]["code"] == "final_used"


def test_a_regression_is_not_a_finalist(
    capsys: pytest.CaptureFixture[str], paired: Opened, monkeypatch: pytest.MonkeyPatch
) -> None:
    commit(paired.worktree, {"src/latency.txt": "60\n"})
    assert submit(capsys, paired, monkeypatch)[0] == 0
    decision = _evaluate(capsys, paired.ws, "--submission", "sub-0001")[1]["decision"]
    assert (decision["kind"], decision["evaluations"]) == ("reject", ["ev-0002"])
    assert decision["reason"] == "development gain not positive; not a finalist"


def test_the_timing_slot_serializes_timing_runs(tmp_path: Path) -> None:
    layout = Layout(tmp_path)
    with confirm.timing_slot(layout, 1, timeout=1) as slot:
        assert slot == 0
        with confirm.timing_slot(layout, 2, timeout=1) as other:
            assert other == 1
        ticks = iter([0.0, 0.0, 1.0])
        sleeps: list[float] = []
        with (
            pytest.raises(LockTimeoutError, match="timing slot"),
            confirm.timing_slot(layout, 1, timeout=0.5, monotonic=lambda: next(ticks), sleep=sleeps.append),
        ):
            pass
        assert sleeps == [confirm.SLOT_POLL_SECONDS]
    fd = os.open(layout.timing_lock(0), os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # released on exit
    os.close(fd)


def test_a_final_set_is_used_once_unless_it_is_new(tmp_path: Path) -> None:
    sealed = tmp_path / "sealed.jsonl"
    sealed.write_bytes(b"one\n")
    resolved = {
        "resolution": {
            "workloads": {"s": {"source": "external", "path": str(sealed)}, "b": {"source": "base", "sha256": "f" * 64}}
        }
    }
    first = confirm.final_digest(resolved, "s")
    assert confirm.final_digest(resolved, "b") == "f" * 64
    state = {
        "evaluations": {
            "ev-0001": {"role": "candidate", "status": "completed"},
            "ev-0002": {"role": "final", "status": "requested", "workload_sha256": first},
        }
    }
    assert confirm._final_lookup(first)(state) == "ev-0002"  # an interrupted final run resumes
    state["evaluations"]["ev-0002"]["status"] = "completed"
    with pytest.raises(RefusedError, match="already evaluated"):
        confirm._final_lookup(first)(state)
    sealed.write_bytes(b"two\n")  # a new final set
    assert confirm._final_lookup(confirm.final_digest(resolved, "s"))(state) is None


def _arm(tmp_path: Path, name: str) -> confirm.Arm:
    from autoresearch_evaluate import evidence_paths

    paths = evidence_paths(Layout(tmp_path), "c", f"ev-0001/{name}")
    paths.directory.mkdir(parents=True)
    return confirm.Arm(name, name * 40, tmp_path, paths, {})


def test_a_run_without_its_measurement_line_is_counted(tmp_path: Path) -> None:
    arm = _arm(tmp_path, "finalist")
    ok = ProcResult(0, None, False, 0.1, 1)
    assert confirm._measurement(arm.paths, 0, ProcResult(None, 9, True, 1.0, 1)) == (None, "timeout")
    assert confirm._measurement(arm.paths, 0, ProcResult(3, None, False, 1.0, 1)) == (None, "crash")
    assert confirm._measurement(arm.paths, 0, ok) == (None, "missing_measurement")
    arm.paths.measurements_file.write_text('{"ok": 1}\n{"ok": NaN}\n', encoding="utf-8")
    assert confirm._measurement(arm.paths, 1, ok) == (None, "non_finite")
    assert confirm._measurement(arm.paths, 0, ok) == (None, "missing_measurement")  # two lines for one run


class _Job:
    repo = Path("/nonexistent")
    resolved = None
    evaluation = "ev-0001"


def test_check_failures_and_a_modified_harness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import autoresearch_evaluate

    arms = {name: _arm(tmp_path, name) for name in ("incumbent", "finalist")}
    fake: Any = _Job()
    monkeypatch.setattr(autoresearch_evaluate, "harness_modified", lambda *args: True)
    assert confirm._measure(fake, arms)["invalid_reason"] == "harness_modified"
    monkeypatch.setattr(autoresearch_evaluate, "harness_modified", lambda *args: False)
    failing = {"incumbent": "fail", "finalist": "pass"}

    def checks(resolved: Any, worktree: Path, paths: Any, env: Any) -> dict[str, Any]:
        arm = paths.directory.name
        return {"smoke": {"status": failing[arm], "exit_code": 0, "seconds": 0.1, "log_sha256": None}}

    monkeypatch.setattr(autoresearch_evaluate, "run_checks", checks)
    assert confirm._measure(fake, arms)["invalid_reason"] == "check_infrastructure"
    failing.update(incumbent="pass", finalist="fail")
    outcome = confirm._measure(fake, arms)
    assert (outcome["invalid_reason"], outcome["analysis"]) == (None, None)
    job: Any = type(
        "J",
        (),
        {
            "campaign": "c",
            "evaluation": "ev-0001",
            "record": {"submission": "sub-0001", "role": "confirmation", "stage": "confirmation", "commit": "c" * 40},
            "resolved": {"resolution": {"profile": {"document": {"measurement": {"order_seed": 7, "bootstrap": {}}}}}},
        },
    )
    document = confirm.paired_document(job, outcome, ("t0", "t1"))
    assert (document["valid"], document["checks_passed"], document["score"], document["paired"]) == (
        True,
        False,
        None,
        None,
    )
    assert git  # the module's git helper stays imported for the fixtures

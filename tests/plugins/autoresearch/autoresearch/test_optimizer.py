"""The optimizer policy (section 6.11): the ask/tell protocol, the random-search reference, the
`optimizer-random` command, direct parameter application and a promotion on a numeric toy profile."""

from __future__ import annotations

import io
import json
import math
import sys
from pathlib import Path
from typing import Any

import autoresearch_optimizer as optimizer
import pytest
from autoresearch_errors import RefusedError

from .conftest import git, init_contract, run_cli

SPACE = {
    "lr": {"type": "float", "low": 1e-4, "high": 1e-1, "log": True},
    "depth": {"type": "int", "low": 2, "high": 8},
    "act": {"type": "choice", "choices": ["relu", "gelu"]},
    "x": {"type": "float", "low": 0.0, "high": 10.0},
}
HISTORY = [{"trial": "job-0001", "params": {"lr": 0.01, "depth": 4, "act": "relu", "x": 1.0}, "score": 0.4}]


def _request(**extra: Any) -> dict[str, Any]:
    return {
        "protocol": optimizer.PROTOCOL,
        "op": "ask",
        "seed": 3,
        "n": 1,
        "space": SPACE,
        "direction": "lower",
        "history": HISTORY,
        **extra,
    }


def test_random_search_is_deterministic_and_inside_the_space() -> None:
    first = optimizer.random_search(_request())
    assert first == optimizer.random_search(_request())
    params = first["trials"][0]["params"]
    assert optimizer.params_problem(SPACE, params) is None
    assert 1e-4 <= params["lr"] <= 1e-1 and params["act"] in ("relu", "gelu") and 2 <= params["depth"] <= 8
    later = optimizer.random_search(_request(history=[*HISTORY, HISTORY[0]]))
    assert later != first  # the stream is seeded by seed + len(history)
    assert len(optimizer.random_search(_request(n=3))["trials"]) == 3
    assert optimizer.random_search({**_request(), "op": "tell", "trial": HISTORY[0]}) == {"ok": True}


@pytest.mark.parametrize(
    ("params", "problem"),
    [
        ({"lr": 0.01, "depth": 4, "act": "relu"}, "missing parameter x"),
        ({"lr": 0.01, "depth": 4, "act": "relu", "x": 1.0, "y": 1}, "unknown parameter y"),
        ({"lr": 0.01, "depth": 4.5, "act": "relu", "x": 1.0}, "depth is not an int"),
        ({"lr": 0.01, "depth": 9, "act": "relu", "x": 1.0}, "depth is outside [2, 8]"),
        ({"lr": math.nan, "depth": 4, "act": "relu", "x": 1.0}, "lr is not a finite number"),
        ({"lr": 0.01, "depth": 4, "act": "tanh", "x": 1.0}, "act is not one of the choices"),
        ("nope", "params is not an object"),
    ],
)
def test_params_outside_the_space_are_invalid(params: Any, problem: str) -> None:
    assert optimizer.params_problem(SPACE, params) == problem


def test_serve_stdio_answers_one_request_and_refuses_garbage() -> None:
    out = io.StringIO()
    assert optimizer.serve_stdio(io.StringIO(json.dumps(_request())), out) == 0
    assert json.loads(out.getvalue()) == optimizer.random_search(_request())
    out = io.StringIO()
    assert optimizer.serve_stdio(io.StringIO("not json"), out) == 2
    assert json.loads(out.getvalue())["error"] == "invalid request"
    out = io.StringIO()
    assert optimizer.serve_stdio(io.StringIO(json.dumps({"op": "ask"})), out) == 2


def test_external_command_speaks_the_protocol(tmp_path: Path) -> None:
    from autoresearch_runner import LAUNCHER

    search = {"command": [str(LAUNCHER), "optimizer-random"], "space": SPACE, "seed": 3}
    params = optimizer.ask(search, HISTORY, 3, "lower")
    assert params == optimizer.random_search(_request())["trials"][0]["params"]
    assert optimizer.tell(search, HISTORY[0], "lower") is True
    bad = tmp_path / "bad.py"
    bad.write_text("import json; print(json.dumps({'trials': [{'params': {'x': 99}}]}))\n")
    with pytest.raises(optimizer.OptimizerInvalidError, match="missing parameter"):
        optimizer.ask({**search, "command": [sys.executable, str(bad)]}, [], 0, "lower")
    with pytest.raises(optimizer.OptimizerInvalidError, match="exit 1"):
        optimizer.ask({**search, "command": [sys.executable, "-c", "raise SystemExit(1)"]}, [], 0, "lower")
    with pytest.raises(optimizer.OptimizerInvalidError, match="no trials"):
        optimizer.ask({**search, "command": [sys.executable, "-c", "print('{}')"]}, [], 0, "lower")
    with pytest.raises(optimizer.OptimizerInvalidError, match="not one JSON object"):
        optimizer.ask({**search, "command": [sys.executable, "-c", "print('x')"]}, [], 0, "lower")
    with pytest.raises(optimizer.OptimizerInvalidError, match="cannot start"):
        optimizer.ask({**search, "command": [str(tmp_path / "absent")]}, [], 0, "lower")
    assert optimizer.tell({**search, "command": [sys.executable, "-c", "print('x')"]}, HISTORY[0], "lower") is False
    assert optimizer.tell({**search, "command": "builtin:random"}, HISTORY[0], "lower") is True


def test_the_optimizer_random_command(capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    import autoresearch_cli

    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(_request())))
    assert autoresearch_cli.main(["optimizer-random"], env={}) == 0
    assert json.loads(capsys.readouterr().out) == optimizer.random_search(_request())


# A numeric toy profile: the score is (x - 3)^2 + 1 read from src/params.json, 100 without it.
NUMERIC_PROFILE = """\
schema_version: 1
name: numeric-v1
mode: deterministic
entry:
  command: [python3, .autoresearch/numeric.py]
  timeout_seconds: 60
checks: []
metric: {name: loss, json_path: metrics.loss, direction: lower}
harness_paths: [.autoresearch/]
workloads:
  search: {name: dev, path: traces/dev.jsonl}
"""
NUMERIC_SCORE = """\
import json, os, pathlib
path = pathlib.Path("src/params.json")
loss = (json.loads(path.read_text())["x"] - 3) ** 2 + 1 if path.is_file() else 100
pathlib.Path(os.environ["AUTORESEARCH_RESULT_FILE"]).write_text(json.dumps({"metrics": {"loss": loss}}))
"""
CONTRACT = """\
task_id: numeric
objective: Tune x.
mutable_paths: [src/]
evaluation: {{profile: numeric-v1}}
budget: {{max_trials: 3}}
search:
  policy: optimizer
  optimizer:
    command: {command}
    params_file: src/params.json
    seed: 5
    space: {{x: {{type: float, low: 0, high: 10}}}}
host: {{name: none}}
"""


def _numeric_repo(toy_repo: Path) -> None:
    (toy_repo / ".autoresearch/profiles/numeric-v1.yaml").write_text(NUMERIC_PROFILE)
    (toy_repo / ".autoresearch/numeric.py").write_text(NUMERIC_SCORE)
    git(toy_repo, "add", "-A")
    git(toy_repo, "commit", "-q", "-m", "numeric profile")


def _events(ws: Path, kind: str) -> list[dict[str, Any]]:
    from autoresearch_ledger import Ledger

    return [event for event in Ledger(ws / "campaigns/c-1/events.jsonl", "c-1").read() if event["type"] == kind]


def test_optimizer_policy_drives_the_reference_optimizer_to_a_promotion(
    capsys: pytest.CaptureFixture[str], toy_repo: Path, ws: Path, tmp_path: Path, host_probe: None
) -> None:
    _numeric_repo(toy_repo)
    init_contract(capsys, ws, toy_repo, tmp_path, CONTRACT.format(command="builtin:random"))
    code, payload = run_cli(capsys, ["--workspace", str(ws), "run", "--campaign", "c-1"])
    assert code == 0, payload
    assert payload["stop_reason"] == "budget_exhausted"
    asked = _events(ws, "optimizer_asked")
    told = _events(ws, "optimizer_told")
    assert [event["data"]["trial"] for event in asked] == ["att-0001", "att-0002", "att-0003"]
    assert [event["data"]["status"] for event in told] == ["ok", "ok", "ok"]
    first = asked[0]["data"]["params"]
    assert (
        first
        == optimizer.random_search(
            {"seed": 5, "n": 1, "space": {"x": {"type": "float", "low": 0, "high": 10}}, "history": []}
        )["trials"][0]["params"]
    )
    assert told[0]["data"]["score"] == pytest.approx((first["x"] - 3) ** 2 + 1)
    decisions = _events(ws, "decision_recorded")
    assert decisions[0]["data"]["kind"] == "promote"  # any x beats the baseline loss of 100
    code, status = run_cli(capsys, ["--workspace", str(ws), "status", "--campaign", "c-1"])
    leader = status["leader"]
    best = min(event["data"]["score"] for event in told)
    assert leader["score"] == pytest.approx(best)
    commit = leader["commit"]
    assert json.loads(git(toy_repo, "show", f"{commit}:src/params.json")) == next(
        event["data"]["params"] for event in asked if told[asked.index(event)]["data"]["score"] == best
    )


def test_optimizer_invalid_answer_ends_the_trial_without_a_submission(
    capsys: pytest.CaptureFixture[str], toy_repo: Path, ws: Path, tmp_path: Path, host_probe: None
) -> None:
    _numeric_repo(toy_repo)
    bad = tmp_path / "bad.py"
    bad.write_text("import json; print(json.dumps({'trials': [{'params': {'x': 99}}]}))\n")
    command = json.dumps([sys.executable, str(bad)])
    text = CONTRACT.format(command=command)
    text = text.replace("  policy: optimizer\n", "  policy: optimizer\n  max_consecutive_branch_failures: 2\n")
    init_contract(capsys, ws, toy_repo, tmp_path, text, "--no-baseline")
    argv = ["--workspace", str(ws), "run", "--campaign", "c-1"]
    code, payload = run_cli(capsys, [*argv, "--max-attempts", "1"])
    assert (code, payload["stop_reason"]) == (0, "max_attempts")
    code, payload = run_cli(capsys, argv)
    assert (code, payload["stop_reason"]) == (0, "paused")  # two failures in a row pause the trunk
    assert [event["data"]["status"] for event in _events(ws, "optimizer_told")] == ["optimizer_invalid"] * 2
    assert _events(ws, "submission_received") == []
    assert [event["data"]["outcome"] for event in _events(ws, "attempt_ended")] == ["crashed", "crashed"]
    assert _events(ws, "branch_paused")[0]["data"] == {"branch": "b01", "reason": "failure_limit"}


def test_an_optimizer_run_waits_while_an_interactive_worker_holds_the_slot(
    capsys: pytest.CaptureFixture[str], toy_repo: Path, ws: Path, tmp_path: Path, host_probe: None
) -> None:
    _numeric_repo(toy_repo)
    init_contract(capsys, ws, toy_repo, tmp_path, CONTRACT.format(command="builtin:random"), "--no-baseline")
    assert run_cli(capsys, ["--workspace", str(ws), "attempt", "--campaign", "c-1"])[0] == 0
    code, payload = run_cli(capsys, ["--workspace", str(ws), "run", "--campaign", "c-1"])
    assert (code, payload["stop_reason"], payload["refused"]["limit"]) == (0, "idle", "workers")


def test_hybrid_optimizer_mode_is_refused_without_a_headless_host() -> None:
    with pytest.raises(RefusedError):
        optimizer.require_direct({"host": {"name": "none"}, "search": {"optimizer": {"worker": True}}})


def test_hybrid_mode_hands_the_suggestion_to_a_host_worker(
    capsys: pytest.CaptureFixture[str], toy_repo: Path, ws: Path, tmp_path: Path, host_probe: None, fake_hosts
) -> None:
    _numeric_repo(toy_repo)
    text = CONTRACT.format(command="builtin:random").replace("max_trials: 3", "max_trials: 1")
    text = text.replace("    seed: 5\n", "    seed: 5\n    worker: true\n").replace(
        "host: {name: none}", "host: {name: pi}"
    )
    init_contract(capsys, ws, toy_repo, tmp_path, text)
    plan = [{"write": {"src/params.json": '{"x": 3}'}}, {"commit": "apply"}, {"submit": "suggested x"}]
    fake_hosts.plan(plan)
    code, payload = run_cli(capsys, ["--workspace", str(ws), "run", "--campaign", "c-1"], fake_hosts.env())
    assert code == 0, payload
    prompt = (ws / "campaigns/c-1/attempts/att-0001/prompt.md").read_text()
    params = _events(ws, "optimizer_asked")[0]["data"]["params"]
    assert "## Optimizer suggestion" in prompt and json.dumps(params["x"])[:6] in prompt
    told = _events(ws, "optimizer_told")[0]["data"]
    assert (told["status"], told["score"]) == ("ok", 1)
    assert payload["trials"][0]["status"] == "ok"


def test_hybrid_trial_without_a_submission_and_an_invalid_hybrid_answer(
    capsys: pytest.CaptureFixture[str], toy_repo: Path, ws: Path, tmp_path: Path, host_probe: None, fake_hosts
) -> None:
    _numeric_repo(toy_repo)
    bad = tmp_path / "bad.py"
    bad.write_text(
        "import json, sys\nreq = json.load(sys.stdin)\n"
        "print(json.dumps({'trials': [{'params': {'x': 1.0 if not req['history'] else 99}}]}))\n"
    )
    text = CONTRACT.format(command=json.dumps([sys.executable, str(bad)])).replace("max_trials: 3", "max_trials: 2")
    text = text.replace("    seed: 5\n", "    seed: 5\n    worker: true\n").replace(
        "host: {name: none}", "host: {name: pi}"
    )
    init_contract(capsys, ws, toy_repo, tmp_path, text, "--no-baseline")
    fake_hosts.plan([{"exit": 0}])
    code, payload = run_cli(capsys, ["--workspace", str(ws), "run", "--campaign", "c-1"], fake_hosts.env())
    assert code == 0, payload
    assert [item["status"] for item in payload["trials"]] == ["no_submission", "optimizer_invalid"]

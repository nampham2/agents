"""Attempt tokens and the operator/worker guard: a worker needs a live token of this campaign, and
an operator command refuses to run inside an attempt."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import autoresearch_authority as authority
import autoresearch_cli as cli
import autoresearch_state as state_module
import pytest
from autoresearch_errors import RefusedError
from autoresearch_files import sha256_bytes
from autoresearch_ledger import Ledger

OPERATOR_COMMANDS = sorted(name for name, spec in cli.COMMANDS.items() if spec.role == "operator")
WORKER_ARGV = {"submit": ["submit"], "dev-score": ["dev-score"], "ask": ["ask", "--question", "q"]}
NONCE = "ab" * 16


def _operator_argv(name: str) -> list[str]:
    required = {
        "init": ["--contract", "c.yaml", "--repo", "r"],
        "evaluate": ["--campaign", "c1", "--baseline"],
        "answer": ["--campaign", "c1", "--branch", "b01", "--text", "t"],
        "retro": ["--profile", "p"],
        "poll": [],
        "compare": [],
    }
    return [name, *required.get(name, ["--campaign", "c1"])]


def _cli(capsys: pytest.CaptureFixture[str], argv: list[str], env: dict[str, str]) -> tuple[int, dict[str, Any]]:
    code = cli.main(argv, env=env)
    return code, json.loads(capsys.readouterr().out)


def test_mint_and_format_a_token() -> None:
    nonce, digest = authority.mint_token()
    assert len(nonce) == 32 and int(nonce, 16) >= 0
    assert digest == sha256_bytes(nonce.encode())
    assert authority.mint_token()[0] != nonce
    assert authority.format_token("att-0003", nonce) == f"att-0003.{nonce}"


@pytest.mark.parametrize("name", OPERATOR_COMMANDS)
def test_operator_commands_refuse_inside_attempt(capsys: pytest.CaptureFixture[str], tmp_path: Path, name: str) -> None:
    env = {"AUTORESEARCH_ATTEMPT": f"att-0001.{NONCE}", "AUTORESEARCH_WORKSPACE": str(tmp_path)}
    code, payload = _cli(capsys, _operator_argv(name), env)
    assert (code, payload["error"]["code"]) == (3, "operator_in_attempt")
    assert payload["command"] == name


def test_an_operator_command_runs_outside_an_attempt() -> None:
    authority.require_operator({})
    authority.require_operator({"AUTORESEARCH_ATTEMPT": ""})


def _state(**record: Any) -> dict[str, Any]:
    state = state_module.empty_state("c1")
    state["attempts"]["att-0001"] = {"status": "running", "fenced": False, "token_sha256": sha256_bytes(NONCE.encode())}
    state["attempts"]["att-0001"].update(record)
    return state


def _env(token: str | None = f"att-0001.{NONCE}", campaign: str = "c1") -> dict[str, str]:
    env = {"AUTORESEARCH_CAMPAIGN": campaign}
    if token is not None:
        env["AUTORESEARCH_ATTEMPT"] = token
    return env


def test_a_live_token_returns_its_attempt_record() -> None:
    assert authority.require_worker(_env(), _state())["status"] == "running"


@pytest.mark.parametrize(
    ("env", "state", "code"),
    [
        (_env(None), _state(), "token_missing"),
        (_env("att-0001"), _state(), "token_malformed"),
        (_env(f"att-0001.{NONCE.upper()}"), _state(), "token_malformed"),
        (_env(f"att-0002.{NONCE}"), _state(), "token_foreign"),
        (_env(campaign="c2"), _state(), "token_foreign"),
        (_env(f"att-0001.{'cd' * 16}"), _state(), "token_foreign"),
        (_env(), _state(token_sha256=None), "token_foreign"),
        (_env(), _state(status="ended"), "token_stale"),
        (_env(), _state(status="ended", fenced=True), "token_fenced"),
        (_env(), _state(fenced=True), "token_fenced"),
    ],
)
def test_a_bad_token_is_refused(env: dict[str, str], state: dict[str, Any], code: str) -> None:
    with pytest.raises(RefusedError) as raised:
        authority.require_worker(env, state)
    assert (raised.value.code, raised.value.exit_code) == (code, 3)


@pytest.fixture
def attempt_handlers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stand-ins for T08's attempt handlers, so the CLI guard reads a real ledger."""

    def reserved(state: dict[str, Any], event: dict[str, Any]) -> None:
        state["attempts"][event["attempt"]] = {
            "status": "reserved",
            "fenced": False,
            "token_sha256": event["data"]["token_sha256"],
            **{name: event["data"][name] for name in ("branch", "worktree", "parent_commit")},
        }

    def ended(state: dict[str, Any], event: dict[str, Any]) -> None:
        state["attempts"][event["attempt"]]["status"] = "ended"

    def fenced(state: dict[str, Any], event: dict[str, Any]) -> None:
        state["attempts"][event["attempt"]]["fenced"] = True

    for name, handler in (("attempt_reserved", reserved), ("attempt_ended", ended), ("attempt_fenced", fenced)):
        monkeypatch.setitem(state_module.HANDLERS, name, handler)


def _reserve(ledger: Ledger, end: str | None = None) -> None:
    data = dict.fromkeys(
        ("branch", "host", "mode", "packet", "parent_commit", "worktree", "session_id", "reservation"), "x"
    )
    with ledger.transaction("supervisor", timeout=1) as transaction:
        transaction.append(
            "attempt_reserved",
            {**data, "dispatch_key": "k", "token_sha256": sha256_bytes(NONCE.encode())},
            key="k",
            job="job-0001",
            attempt="att-0001",
            round="trunk",
        )
        if end == "ended":
            outcome = dict.fromkeys(("exit_code", "signal", "seconds", "stdout_path", "stderr_path"))
            transaction.append("attempt_ended", {**outcome, "outcome": "exited"}, key="end", attempt="att-0001")
        if end == "fenced":
            transaction.append("attempt_fenced", {"reason": "cancelled"}, key="fence", attempt="att-0001")


@pytest.mark.usefixtures("attempt_handlers")
@pytest.mark.parametrize("command", sorted(WORKER_ARGV))
@pytest.mark.parametrize(
    ("end", "env", "code"),
    [
        (None, {}, "token_missing"),
        (None, {"AUTORESEARCH_ATTEMPT": "garbage"}, "token_malformed"),
        (None, {"AUTORESEARCH_CAMPAIGN": "other"}, "token_foreign"),
        (None, {"AUTORESEARCH_CAMPAIGN": "../c1"}, "token_foreign"),
        (None, {"AUTORESEARCH_ATTEMPT": f"att-0009.{NONCE}"}, "token_foreign"),
        ("ended", {}, "token_stale"),
        ("fenced", {}, "token_fenced"),
    ],
)
def test_bad_tokens_refused_by_submit_dev_score_ask(
    capsys: pytest.CaptureFixture[str],
    ledger: Ledger,
    workspace: Path,
    command: str,
    end: str | None,
    env: dict[str, str],
    code: str,
) -> None:
    _reserve(ledger, end)
    size = ledger.path.stat().st_size
    base = {"AUTORESEARCH_WORKSPACE": str(workspace), "AUTORESEARCH_CAMPAIGN": "c1"}
    if code != "token_missing":
        base["AUTORESEARCH_ATTEMPT"] = f"att-0001.{NONCE}"
    status, payload = _cli(capsys, WORKER_ARGV[command], {**base, **env})
    assert (status, payload["error"]["code"]) == (3, code)
    assert ledger.path.stat().st_size == size  # nothing appended


@pytest.mark.usefixtures("attempt_handlers")
def test_a_live_token_passes_the_guard_to_the_handler(
    capsys: pytest.CaptureFixture[str], ledger: Ledger, workspace: Path
) -> None:
    _reserve(ledger)
    env = {
        "AUTORESEARCH_WORKSPACE": str(workspace),
        "AUTORESEARCH_CAMPAIGN": "c1",
        "AUTORESEARCH_ATTEMPT": f"att-0001.{NONCE}",
    }
    status, payload = _cli(capsys, ["ask", "--question", "q"], env)
    assert (status, payload["status"], payload["branch"]) == (0, "blocked", "x")
    assert authority.check_worker(workspace, env)["status"] == "reserved"

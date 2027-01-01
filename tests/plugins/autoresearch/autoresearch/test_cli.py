"""The CLI skeleton: the parser exposes every command of the contract with a handler, and the
workspace resolves or is refused."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import autoresearch_cli as cli
import pytest

CONTRACT_COMMANDS = {
    "init": "operator",
    "run": "operator",
    "attempt": "operator",
    "evaluate": "operator",
    "poll": "operator",
    "status": "both",
    "pause": "operator",
    "resume": "operator",
    "cancel": "operator",
    "answer": "operator",
    "recover": "operator",
    "report": "operator",
    "compare": "operator",
    "retro": "operator",
    "pointer": "free",
    "optimizer-random": "free",
    "submit": "worker",
    "dev-score": "worker",
    "ask": "worker",
}


def _choices() -> dict[str, argparse.ArgumentParser]:
    action = next(a for a in cli.build_parser()._actions if isinstance(a, argparse._SubParsersAction))
    return dict(action.choices)


def _run(capsys: pytest.CaptureFixture[str], argv: list[str], env: dict[str, str]) -> tuple[int, dict[str, Any]]:
    code = cli.main(argv, env=env)
    captured = capsys.readouterr()
    assert captured.out.count("\n") == 1, captured.out
    payload = json.loads(captured.out)
    if not payload["ok"]:
        assert captured.err == f"autoresearch {payload['command']}: {payload['error']['message']}\n"
    return code, payload


def test_the_parser_exposes_exactly_the_contract_commands_with_their_roles() -> None:
    assert set(_choices()) == set(CONTRACT_COMMANDS)
    assert {name: definition.role for name, definition in cli.DEFINITIONS.items()} == CONTRACT_COMMANDS
    handled = {name: spec.role for name, spec in cli.COMMANDS.items()}
    assert handled == {name: role for name, role in CONTRACT_COMMANDS.items() if name != "optimizer-random"}


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (
            ["init", "--contract", "c.yaml", "--repo", "r", "--no-baseline"],
            {"contract": Path("c.yaml"), "no_baseline": True},
        ),
        (["run", "--campaign", "c1", "--max-attempts", "3"], {"campaign": "c1", "max_attempts": 3}),
        (["attempt", "--campaign", "c1", "--close", "a1", "--reason", "done"], {"close": "a1", "reason": "done"}),
        (["evaluate", "--campaign", "c1", "--baseline"], {"baseline": True, "submission": None}),
        (["answer", "--campaign", "c1", "--branch", "b", "--file", "f"], {"file": Path("f"), "text": None}),
        (["report", "--campaign", "c1"], {"format": "json", "write": False}),
        (["compare", "--campaign", "a", "--campaign", "b"], {"campaign": ["a", "b"], "task": None}),
        (["retro", "--profile", "p", "--dry-run"], {"profile": "p", "dry_run": True}),
        (["pointer"], {"kind": "claude"}),
        (["pointer", "--for", "agents"], {"kind": "agents"}),
        (["submit", "--artifact", "x", "--artifact", "y"], {"artifact": [Path("x"), Path("y")]}),
        (["ask", "--question", "why?"], {"question": "why?"}),
    ],
)
def test_the_parser_reads_the_contract_arguments(argv: list[str], expected: dict[str, Any]) -> None:
    parsed = vars(cli.build_parser().parse_args(argv))
    assert {key: parsed[key] for key in expected} == expected


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["bogus"],
        ["run"],
        ["evaluate", "--campaign", "c1"],
        ["evaluate", "--campaign", "c1", "--baseline", "--final"],
        ["answer", "--campaign", "c1", "--branch", "b"],
        ["pointer", "--for", "other"],
        ["report", "--campaign", "c1", "--format", "html"],
    ],
)
def test_a_usage_error_exits_2(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as raised:
        cli.build_parser().parse_args(argv)
    assert raised.value.code == 2


def test_help_and_version_exit_0(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as raised:
        cli.main(["--help"], env={})
    assert raised.value.code == 0
    assert capsys.readouterr().out.startswith("usage: autoresearch")
    with pytest.raises(SystemExit) as raised:
        cli.main(["--version"], env={})
    assert raised.value.code == 0
    assert capsys.readouterr().out == f"autoresearch {cli.plugin_version()}\n"


def test_the_version_is_the_manifest_s(tmp_path: Path) -> None:
    manifest = json.loads(cli.MANIFEST.read_text(encoding="utf-8"))
    assert cli.plugin_version() == manifest["version"] != ""
    assert cli.plugin_version(tmp_path / "missing.json") == "unknown"
    broken = tmp_path / "broken.json"
    for text in ("{", "{}", "[]"):
        broken.write_text(text, encoding="utf-8")
        assert cli.plugin_version(broken) == "unknown"


def test_an_operator_command_without_a_workspace_is_refused(capsys: pytest.CaptureFixture[str]) -> None:
    code, payload = _run(capsys, ["status"], {})
    assert code == 4
    assert payload["ok"] is False
    assert payload["command"] == "status"
    assert payload["error"]["code"] == "workspace_missing"
    assert "AUTORESEARCH_WORKSPACE" in payload["error"]["message"]


def test_an_empty_variable_counts_as_missing(capsys: pytest.CaptureFixture[str]) -> None:
    code, payload = _run(capsys, ["status"], {"AUTORESEARCH_WORKSPACE": ""})
    assert (code, payload["error"]["code"]) == (4, "workspace_missing")


def test_a_worker_command_without_a_workspace_is_refused(capsys: pytest.CaptureFixture[str]) -> None:
    code, payload = _run(capsys, ["submit"], {})
    assert (code, payload["error"]["code"]) == (4, "workspace_missing")


@pytest.mark.parametrize("source", ["flag", "environment"])
def test_a_resolved_workspace_reaches_the_handler(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, source: str
) -> None:
    def handler(arguments: argparse.Namespace, context: cli.Context) -> dict[str, Any]:
        return {"workspace": str(context.workspace), "profile": arguments.profile}

    monkeypatch.setitem(cli.COMMANDS, "retro", cli.CommandSpec("operator", handler))
    if source == "flag":
        argv, env = ["--workspace", str(tmp_path), "retro", "--profile", "p"], {}
    else:
        argv, env = ["retro", "--profile", "p"], {"AUTORESEARCH_WORKSPACE": str(tmp_path)}
    code, payload = _run(capsys, argv, env)
    assert (code, payload) == (0, {"ok": True, "command": "retro", "workspace": str(tmp_path), "profile": "p"})


def test_the_flag_wins_over_the_environment_for_an_operator(tmp_path: Path) -> None:
    flag = tmp_path / "flag"
    assert cli.resolve_workspace(flag, {"AUTORESEARCH_WORKSPACE": str(tmp_path / "env")}, "operator") == flag


def test_a_relative_workspace_resolves_to_an_absolute_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    assert cli.resolve_workspace(Path("ws"), {}, "both") == tmp_path / "ws"


def test_a_worker_refuses_a_flag_that_differs_from_its_attempt_s_workspace(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    env = {"AUTORESEARCH_WORKSPACE": str(tmp_path / "attempt")}
    code, payload = _run(capsys, ["--workspace", str(tmp_path / "other"), "ask", "--question", "q"], env)
    assert (code, payload["error"]["code"]) == (3, "workspace_mismatch")
    assert payload["error"]["details"] == {"flag": str(tmp_path / "other"), "environment": str(tmp_path / "attempt")}


def test_a_worker_accepts_a_flag_equal_to_its_attempt_s_workspace(tmp_path: Path) -> None:
    env = {"AUTORESEARCH_WORKSPACE": str(tmp_path)}
    assert cli.resolve_workspace(tmp_path, env, "worker") == tmp_path


def test_a_free_command_needs_no_workspace(capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    import io
    import sys

    monkeypatch.setattr(sys, "stdin", io.StringIO("{}"))
    code = cli.main(["optimizer-random"], env={})
    payload = json.loads(capsys.readouterr().out)
    assert (code, payload) == (2, {"error": "invalid request"})  # the protocol's answer, not the envelope
    assert cli.resolve_workspace(Path("/ignored"), {}, "free") is None


def test_a_registered_handler_s_result_is_printed_as_one_success_object(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    seen: list[cli.Context] = []

    def handler(arguments: argparse.Namespace, context: cli.Context) -> dict[str, Any]:
        seen.append(context)
        return {"campaign": arguments.campaign}

    monkeypatch.setitem(cli.COMMANDS, "recover", cli.CommandSpec("operator", handler))
    code, payload = _run(capsys, ["--workspace", str(tmp_path), "recover", "--campaign", "c1"], {})
    assert code == 0
    assert payload == {"ok": True, "command": "recover", "campaign": "c1"}
    assert seen[0].workspace == tmp_path
    assert seen[0].now().tzinfo is not None
    assert seen[0].cwd == Path.cwd()


def test_main_reads_the_process_environment_by_default(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("AUTORESEARCH_WORKSPACE", str(tmp_path))
    assert cli.main(["retro", "--profile", "p"]) == 4
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "retro_profile_invalid"


def test_each_error_class_carries_its_exit_code_and_payload() -> None:
    import autoresearch_errors as errors

    classes = {
        errors.AutoresearchError: 1,
        errors.UsageError: 2,
        errors.RefusedError: 3,
        errors.ConfigError: 4,
        errors.RejectedError: 5,
        errors.LedgerCorruptError: 6,
        errors.BudgetError: 7,
        errors.ExternalError: 8,
        errors.LockTimeoutError: 9,
    }
    for error_class, exit_code in classes.items():
        error = error_class("some_code", "a message", {"k": 1})
        assert error.exit_code == exit_code
        assert errors.error_payload(error) == {"code": "some_code", "message": "a message", "details": {"k": 1}}
    assert errors.RefusedError("c", "m").details == {}

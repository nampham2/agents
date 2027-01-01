"""Host adapters (T08 grows this module): per-host contract defaults and the version probe."""

from __future__ import annotations

import subprocess
from pathlib import Path

import autoresearch_hosts as hosts
import pytest


def _fake(directory: Path, name: str, body: str) -> None:
    path = directory / name
    path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    path.chmod(0o755)


def test_defaults_and_capabilities() -> None:
    assert hosts.DEFAULT_HOST in hosts.HOSTS
    assert hosts.HOST_NAMES[-1] == "none"
    assert hosts.default_tools("none") == []
    assert hosts.default_tools("pi") == ["read", "bash", "edit", "write"]
    assert hosts.allows_bypass("claude") and not hosts.allows_bypass("pi") and not hosts.allows_bypass("none")


def test_the_version_probe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _fake(tmp_path, "claude", "echo '2.1.358 (Claude Code)'")
    monkeypatch.setenv("PATH", str(tmp_path))
    assert hosts.host_version("claude") == "2.1.358 (Claude Code)"
    assert hosts.host_version("pi") is None  # not on PATH
    assert hosts.host_version("none") is None


@pytest.mark.parametrize(
    "outcome",
    [
        subprocess.CompletedProcess(["claude"], 3, b"2.0", b""),
        subprocess.CompletedProcess(["claude"], 0, b"  ", b""),
        subprocess.TimeoutExpired("claude", 10),
        OSError("exec format error"),
    ],
)
def test_a_failing_empty_hung_or_unrunnable_probe_is_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: object
) -> None:
    executable = tmp_path / "claude"
    executable.write_text("", encoding="utf-8")
    executable.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))

    def run(*args: object, **kwargs: object) -> object:
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(subprocess, "run", run)
    assert hosts.host_version("claude") is None


HOST = {
    "name": "claude",
    "model": None,
    "thinking": None,
    "permission": "allowlist",
    "tools": ["Bash", "Read", "Edit", "Write", "Glob", "Grep"],
    "max_turns": 50,
    "plugin_dir": None,
    "skill_path": None,
    "persist_session": True,
    "extra_args": [],
}
ATTEMPT = {"session_id": "11111111-2222-4333-8444-555555555555"}


def test_claude_argv_for_a_fresh_session() -> None:
    argv = hosts.ADAPTERS["claude"].argv(ATTEMPT, HOST, "PROMPT", None)
    assert argv == [
        "claude", "-p", "PROMPT", "--output-format", "json", "--max-turns", "50",
        "--session-id", ATTEMPT["session_id"], "--permission-prompts", "none",
        "--allowedTools", "Bash,Read,Edit,Write,Glob,Grep",
    ]  # fmt: skip


def test_claude_argv_resume_bypass_and_options() -> None:
    host = {**HOST, "permission": "bypass", "model": "opus", "thinking": "high", "plugin_dir": "/p",
            "extra_args": ["--verbose"], "max_turns": 7}  # fmt: skip
    argv = hosts.ADAPTERS["claude"].argv(ATTEMPT, host, "PROMPT", "old-session")
    assert argv == [
        "claude", "-p", "PROMPT", "--output-format", "json", "--max-turns", "7",
        "--resume", "old-session", "--permission-prompts", "none",
        "--allowedTools", "Bash,Read,Edit,Write,Glob,Grep",
        "--permission-mode", "bypassPermissions", "--model", "opus", "--effort", "high",
        "--plugin-dir", "/p", "--verbose",
    ]  # fmt: skip


def test_pi_argv_with_and_without_a_session() -> None:
    host = {**HOST, "name": "pi", "tools": ["read", "bash"], "skill_path": "/s", "thinking": "low", "model": "m"}
    adapter = hosts.ADAPTERS["pi"]
    assert adapter.argv(ATTEMPT, host, "PROMPT", None) == [
        "pi", "-p", "--mode", "json", "--session-id", ATTEMPT["session_id"], "--tools", "read,bash",
        "--model", "m", "--thinking", "low", "--skill", "/s", "--", "PROMPT",
    ]  # fmt: skip
    assert adapter.argv(ATTEMPT, host, "PROMPT", "kept")[4:6] == ["--session-id", "kept"]
    plain = {**host, "persist_session": False, "skill_path": None, "thinking": None, "model": None}
    assert adapter.argv({"session_id": None}, plain, "P", None) == [
        "pi", "-p", "--mode", "json", "--no-session", "--tools", "read,bash", "--", "P",
    ]  # fmt: skip
    assert adapter.session_id(plain) is None and adapter.session_id(host)


def test_bypass_is_refused_for_pi() -> None:
    from autoresearch_errors import ConfigError

    with pytest.raises(ConfigError, match="bypass") as caught:
        hosts.ADAPTERS["pi"].argv(ATTEMPT, {**HOST, "name": "pi", "permission": "bypass"}, "P", None)
    assert caught.value.code == "contract_invalid"


def test_claude_usage_is_parsed_and_tolerant() -> None:
    adapter = hosts.ADAPTERS["claude"]
    output = {
        "type": "result", "is_error": False, "num_turns": 4, "session_id": "s1", "total_cost_usd": 0.5,
        "usage": {"input_tokens": 10, "output_tokens": 20, "cache_creation_input_tokens": 3,
                  "cache_read_input_tokens": 7},
    }  # fmt: skip
    import json

    usage = adapter.parse_usage(json.dumps(output).encode())
    assert usage == hosts.Usage(10, 20, 3, 7, 0.5, 4, "s1")
    assert adapter.parse_usage(b"not json") is None
    assert adapter.parse_usage(b"[1, 2]") is None
    assert adapter.parse_usage(json.dumps({"session_id": "s"}).encode()) is None
    partial = adapter.parse_usage(json.dumps({"usage": {"input_tokens": "x"}}).encode())
    assert partial == hosts.Usage(0, 0, 0, 0, None, None, None)


def test_pi_usage_sums_assistant_message_ends() -> None:
    import json

    adapter = hosts.ADAPTERS["pi"]
    end = {"type": "message_end", "message": {"role": "assistant", "usage": {
        "input": 5, "output": 6, "cacheWrite": 1, "cacheRead": 2, "cost": {"total": 0.1}}}}  # fmt: skip
    lines = [
        {"type": "session", "id": "pi-session"},
        end,
        {"type": "message_end", "message": {"role": "user", "usage": {"input": 99}}},
        end,
    ]
    data = ("\n".join(json.dumps(line) for line in lines) + "\ngarbage\n[]\n").encode()
    usage = adapter.parse_usage(data)
    assert usage == hosts.Usage(10, 12, 2, 4, 0.2, 2, "pi-session")
    assert adapter.parse_usage(b'{"type": "session", "id": "x"}\n') is None
    no_cost = {"type": "message_end", "message": {"role": "assistant", "usage": {"input": 1}}}
    assert adapter.parse_usage(json.dumps(no_cost).encode()) == hosts.Usage(1, 0, 0, 0, None, 1, None)


def test_worker_env_drops_operator_autoresearch_variables() -> None:
    base = {"PATH": "/bin", "AUTORESEARCH_ATTEMPT": "stale", "AUTORESEARCH_LOCK_TIMEOUT": "1", "HOME": "/h"}
    env = hosts.worker_env(
        base,
        workspace=Path("/ws"),
        campaign="c-1",
        token="att-0001.abc",
        bin_path=Path("/bin/autoresearch"),
        identity={"name": "n", "email": "e@x"},
    )
    assert env == {
        "PATH": "/bin",
        "HOME": "/h",
        "AUTORESEARCH_WORKSPACE": "/ws",
        "AUTORESEARCH_CAMPAIGN": "c-1",
        "AUTORESEARCH_ATTEMPT": "att-0001.abc",
        "AUTORESEARCH_BIN": "/bin/autoresearch",
        "GIT_AUTHOR_NAME": "n",
        "GIT_COMMITTER_NAME": "n",
        "GIT_AUTHOR_EMAIL": "e@x",
        "GIT_COMMITTER_EMAIL": "e@x",
    }


def test_transcript_locations() -> None:
    claude, pi = hosts.ADAPTERS["claude"], hosts.ADAPTERS["pi"]
    path = claude.transcript(Path("/ws/worktrees/c-1/b01"), "s1")
    assert path is not None and path.endswith("/-ws-worktrees-c-1-b01/s1.jsonl")
    assert claude.transcript(Path("/w"), None) is None
    assert pi.transcript(Path("/ws/w"), "s2") is not None
    assert pi.transcript(Path("/ws/w"), None) is None

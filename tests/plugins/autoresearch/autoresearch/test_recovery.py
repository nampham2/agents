"""Crash recovery (section 6.3): every persistence step can die and replay gives one state; a torn
tail is repaired with its bytes kept; corruption in the middle stops with the file preserved."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import autoresearch_cli as cli
import autoresearch_recover as recover_module
import autoresearch_state as state_module
import pytest
from autoresearch_errors import ConfigError, LedgerCorruptError
from autoresearch_files import canonical_json
from autoresearch_ledger import Ledger

from .conftest import Clock, Opened, SimulatedCrash, commit, git, run_cli, submit

Crash = Callable[[str], list[str]]
APPEND_POINTS = ("before_append", "after_write", "after_append")


@pytest.fixture(autouse=True)
def cancel_handler(monkeypatch: pytest.MonkeyPatch) -> None:
    """A handler with a visible effect, so a replayed state can be compared with the incremental one."""

    def cancel(state: dict[str, Any], event: dict[str, Any]) -> None:
        state["intents"]["cancel"] = True
        state["closed_reason"] = event["data"]["reason"]

    monkeypatch.setitem(state_module.HANDLERS, "cancel_requested", cancel)


def _request_cancel(ledger: Ledger) -> dict[str, Any]:
    with ledger.transaction("operator", timeout=1) as transaction:
        transaction.append("campaign_resumed", {})
        transaction.append("cancel_requested", {"reason": "stop"}, key="cancel")
        return transaction.state


def _replayed(ledger: Ledger) -> dict[str, Any]:
    return state_module.fold(ledger.read(), ledger.campaign)


def _comparable(state: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in state.items() if key != "last_digest"}


@pytest.mark.parametrize("point", APPEND_POINTS)
def test_a_crash_at_each_append_step_replays_to_one_state(ledger: Ledger, crash_at: Crash, point: str) -> None:
    seen = crash_at(f"{point}:cancel_requested")
    with pytest.raises(SimulatedCrash):
        _request_cancel(ledger)
    assert f"{point}:cancel_requested" in seen
    after_crash = _replayed(ledger)
    assert after_crash == _replayed(ledger)  # replay is deterministic
    durable = point != "before_append"
    assert after_crash["intents"]["cancel"] is durable
    assert after_crash["last_sequence"] == (2 if durable else 1)
    crash_at("none")
    with ledger.transaction("operator", timeout=1) as transaction:
        retry = transaction.append("cancel_requested", {"reason": "stop"}, key="cancel")
        incremental = transaction.state
    assert retry.duplicate is durable
    assert _replayed(ledger) == incremental
    assert [event["type"] for event in ledger.read()] == ["campaign_resumed", "cancel_requested"]


def test_without_a_crash_replay_equals_the_incremental_state(ledger: Ledger, workspace: Path) -> None:
    incremental = _request_cancel(ledger)
    other = Ledger(ledger.path, "c1")
    assert _replayed(other) == incremental
    assert _comparable(incremental)["closed_reason"] == "stop"


def _torn(ledger: Ledger) -> bytes:
    _request_cancel(ledger)
    partial = b'{"schema_version":1,"id":"abc'
    with ledger.path.open("ab") as handle:
        handle.write(partial)
    return partial


def test_trailing_partial_record_repaired_and_preserved(ledger: Ledger) -> None:
    partial = _torn(ledger)
    clean = ledger.path.read_bytes()[: -len(partial)]
    with ledger.transaction("operator", timeout=1) as transaction:
        report = transaction.repair
        assert transaction.state["last_sequence"] == 2
        transaction.append("campaign_resumed", {})
    assert report.repaired_bytes == len(partial)
    assert report.preserved == ledger.corrupt_dir / "20261231T120000.123Z-tail.bytes"
    assert report.preserved.read_bytes() == partial
    assert ledger.path.read_bytes().startswith(clean)
    assert [event["sequence"] for event in ledger.read()] == [1, 2, 3]


@pytest.mark.parametrize("point", ["before_preserve", "after_preserve", "after_truncate"])
def test_a_crash_during_tail_repair_is_repaired_on_the_next_transaction(
    ledger: Ledger, crash_at: Crash, clock: Clock, point: str
) -> None:
    partial = _torn(ledger)
    crash_at(point)
    with pytest.raises(SimulatedCrash), ledger.transaction("operator", timeout=1):
        pass
    crash_at("none")
    clock.advance(1)
    with ledger.transaction("operator", timeout=1) as transaction:
        assert transaction.state["last_sequence"] == 2
    kept = sorted(ledger.corrupt_dir.glob("*-tail.bytes")) if ledger.corrupt_dir.exists() else []
    assert {path.read_bytes() for path in kept} == {partial}
    assert len(_replayed(ledger)["keys"]) == 1


def _run_recover(capsys: pytest.CaptureFixture[str], workspace: Path, campaign: str = "c1") -> tuple[int, Any]:
    code = cli.main(["--workspace", str(workspace), "recover", "--campaign", campaign], env={})
    return code, json.loads(capsys.readouterr().out)


def test_recover_repairs_the_tail_and_rebuilds_the_state_view(
    ledger: Ledger, workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    partial = _torn(ledger)
    code, payload = _run_recover(capsys, workspace)
    assert code == 0
    preserved = Path(payload.pop("preserved_path"))
    assert preserved.read_bytes() == partial
    assert payload == {
        "ok": True,
        "command": "recover",
        "campaign": "c1",
        "repaired_tail_bytes": len(partial),
        "reconciled_attempts": [],
        "reconciled_evaluations": [],
        "refs_rebuilt": [],
        "unreproducible": [],
        "views_rebuilt": ["derived/state.json", "derived/summary.md"],
    }
    view = json.loads((ledger.path.parent / "derived/state.json").read_text())
    assert view == state_module.to_json(_replayed(ledger))
    assert view["intents"] == {"branch_pauses": [], "cancel": True, "pause": False}


def test_recover_on_a_clean_ledger_reports_nothing_repaired(
    ledger: Ledger, workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _request_cancel(ledger)
    code, payload = _run_recover(capsys, workspace)
    assert (code, payload["repaired_tail_bytes"], payload["preserved_path"]) == (0, 0, None)


@pytest.mark.parametrize("point", ["before_views", "after_views"])
def test_a_crash_while_writing_views_is_fixed_by_the_next_recover(
    ledger: Ledger, workspace: Path, capsys: pytest.CaptureFixture[str], crash_at: Crash, point: str
) -> None:
    _request_cancel(ledger)
    crash_at(point)
    with pytest.raises(SimulatedCrash):
        _run_recover(capsys, workspace)
    capsys.readouterr()
    crash_at("none")
    assert _run_recover(capsys, workspace)[0] == 0
    view = json.loads((ledger.path.parent / "derived/state.json").read_text())
    assert view == state_module.to_json(_replayed(ledger))


def test_mid_file_corruption_stops_and_preserves(
    ledger: Ledger, workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _request_cancel(ledger)
    lines = ledger.path.read_bytes().split(b"\n")
    lines[0] = lines[0].replace(b'"actor":"operator"', b'"actor":"intruder"')
    damaged = b"\n".join(lines)
    ledger.path.write_bytes(damaged)
    code, payload = _run_recover(capsys, workspace)
    assert (code, payload["error"]["code"]) == (6, "ledger_corrupt")
    details = payload["error"]["details"]
    assert (details["line"], details["offset"]) == (1, 0)
    assert Path(details["preserved"]).name.endswith("Z-events.jsonl.bytes")
    assert Path(details["preserved"]).read_bytes() == damaged
    assert ledger.path.read_bytes() == damaged  # nothing written, nothing truncated
    assert not (ledger.path.parent / "derived").exists()
    with pytest.raises(LedgerCorruptError), ledger.transaction("operator", timeout=1) as transaction:
        transaction.append("campaign_resumed", {})
    assert ledger.path.read_bytes() == damaged


def test_a_corrupt_ledger_is_preserved_once_per_content(ledger: Ledger, clock: Clock) -> None:
    _request_cancel(ledger)
    lines = ledger.path.read_bytes().split(b"\n")
    lines[0] = lines[0].replace(b'"actor":"operator"', b'"actor":"intruder"')
    ledger.path.write_bytes(b"\n".join(lines))
    preserved = []
    for _ in range(3):  # every command on a corrupt campaign meets the same bytes
        clock.advance(1)
        with pytest.raises(LedgerCorruptError) as raised, ledger.transaction("operator", timeout=1):
            pass
        preserved.append(raised.value.details["preserved"])
    assert len(set(preserved)) == 1
    assert len(list(ledger.corrupt_dir.iterdir())) == 1
    lines[1] = lines[1].replace(b'"actor":"operator"', b'"actor":"intruder"')
    ledger.path.write_bytes(b"\n".join(lines))  # damaged further: these bytes are kept as well
    clock.advance(1)
    with pytest.raises(LedgerCorruptError) as raised, ledger.transaction("operator", timeout=1):
        pass
    assert raised.value.details["preserved"] != preserved[0]
    assert len(list(ledger.corrupt_dir.iterdir())) == 2


def test_recover_of_an_unknown_campaign_is_a_configuration_error(
    workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, payload = _run_recover(capsys, workspace, "nope")
    assert (code, payload["error"]["code"]) == (4, "campaign_missing")


def test_recover_needs_a_workspace() -> None:
    with pytest.raises(ConfigError, match="needs a workspace"):
        recover_module.recover(cli.Context(workspace=None, env={}), "c1")


def test_preserved_bytes_are_canonical_events_up_to_the_tear(ledger: Ledger) -> None:
    partial = _torn(ledger)
    data = ledger.path.read_bytes()
    events = [json.loads(line) for line in data[: -len(partial)].splitlines()]
    assert data[: -len(partial)] == b"".join(canonical_json(event).encode() + b"\n" for event in events)


def _artifact_submission(capsys: pytest.CaptureFixture[str], opened: Opened, monkeypatch: pytest.MonkeyPatch) -> Path:
    commit(opened.worktree, {"src/value.txt": "1\n"})
    (opened.worktree / "model.bin").write_bytes(b"weights")
    code, payload = submit(capsys, opened, monkeypatch, "--artifact", "model.bin")
    assert code == 0, payload
    stored = list((opened.ws / "campaigns/c-1/artifacts").iterdir())
    assert len(stored) == 1
    return stored[0]


def test_missing_artifact_marks_unreproducible_and_keeps_incumbent(
    capsys: pytest.CaptureFixture[str], opened: Opened, monkeypatch: pytest.MonkeyPatch
) -> None:
    stored = _artifact_submission(capsys, opened, monkeypatch)
    stored.unlink()
    ref = "refs/autoresearch/c-1/sub/sub-0001"
    code, payload = _run_recover(capsys, opened.ws, "c-1")
    assert code == 0, payload
    assert payload["unreproducible"] == [
        {"submission": "sub-0001", "missing": [{"path": "model.bin", "sha256": stored.name}]}
    ]
    assert payload["refs_rebuilt"] == []
    events = Ledger(opened.ws / "campaigns/c-1/events.jsonl", "c-1").read()
    assert events[-1]["type"] == "submission_unreproducible"
    state = json.loads((opened.ws / "campaigns/c-1/derived/state.json").read_bytes())
    assert state["submissions"]["sub-0001"]["status"] == "unreproducible"
    assert state["leader"]["score"] == 16  # the incumbent stays
    assert _run_recover(capsys, opened.ws, "c-1")[1]["unreproducible"] == []  # recorded once
    argv = ["--workspace", str(opened.ws), "evaluate", "--campaign", "c-1", "--submission", "sub-0001"]
    code, payload = run_cli(capsys, argv)
    assert (code, payload["error"]["code"]) == (5, "artifact_missing")
    assert git(opened.repo, "rev-parse", ref)  # the pin is kept for the record


def test_an_artifact_lost_before_evaluation_gives_a_null_score_and_a_lost_ref_is_repinned(
    capsys: pytest.CaptureFixture[str], opened: Opened, monkeypatch: pytest.MonkeyPatch
) -> None:
    import autoresearch_git

    _artifact_submission(capsys, opened, monkeypatch)
    ref = "refs/autoresearch/c-1/sub/sub-0001"
    head = git(opened.repo, "rev-parse", ref)
    git(opened.repo, "update-ref", "-d", ref)
    code, payload = _run_recover(capsys, opened.ws, "c-1")
    assert (payload["refs_rebuilt"], payload["unreproducible"]) == ([ref], [])
    assert git(opened.repo, "rev-parse", ref) == head
    monkeypatch.setattr(autoresearch_git, "object_exists", lambda repo, oid: False)
    argv = ["--workspace", str(opened.ws), "evaluate", "--campaign", "c-1", "--submission", "sub-0001"]
    code, payload = run_cli(capsys, argv)
    assert (code, payload["valid"], payload["score"], payload["invalid_reason"]) == (0, False, None, "unreproducible")
    events = Ledger(opened.ws / "campaigns/c-1/events.jsonl", "c-1").read()
    unrepro = next(event for event in events if event["type"] == "submission_unreproducible")
    assert unrepro["data"] == {"missing_commit": head}


def test_recover_reports_a_missing_commit(
    capsys: pytest.CaptureFixture[str], opened: Opened, monkeypatch: pytest.MonkeyPatch
) -> None:
    import autoresearch_git

    _artifact_submission(capsys, opened, monkeypatch)
    monkeypatch.setattr(autoresearch_git, "object_exists", lambda repo, oid: False)
    payload = _run_recover(capsys, opened.ws, "c-1")[1]
    assert sorted(payload["unreproducible"][0]) == ["missing_commit", "submission"]


def test_an_artifact_lost_before_evaluation_makes_the_submission_unreproducible(
    capsys: pytest.CaptureFixture[str], opened: Opened, monkeypatch: pytest.MonkeyPatch
) -> None:
    stored = _artifact_submission(capsys, opened, monkeypatch)
    stored.unlink()
    argv = ["--workspace", str(opened.ws), "evaluate", "--campaign", "c-1", "--submission", "sub-0001"]
    code, payload = run_cli(capsys, argv)
    assert (code, payload["valid"], payload["invalid_reason"]) == (0, False, "unreproducible")
    events = Ledger(opened.ws / "campaigns/c-1/events.jsonl", "c-1").read()
    unrepro = next(event for event in events if event["type"] == "submission_unreproducible")
    assert unrepro["data"] == {"missing": [{"path": "model.bin", "sha256": stored.name}]}


def test_a_tampered_artifact_is_never_evaluated_and_makes_the_submission_unreproducible(
    capsys: pytest.CaptureFixture[str], opened: Opened, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hashlib

    stored = _artifact_submission(capsys, opened, monkeypatch)
    stored.chmod(0o644)
    stored.write_bytes(b"a larger set of weights")  # rewritten in the store after it was pinned
    argv = ["--workspace", str(opened.ws), "evaluate", "--campaign", "c-1", "--submission", "sub-0001"]
    code, payload = run_cli(capsys, argv)
    assert (code, payload["valid"], payload["score"], payload["invalid_reason"]) == (0, False, None, "unreproducible")
    events = Ledger(opened.ws / "campaigns/c-1/events.jsonl", "c-1").read()
    unrepro = next(event for event in events if event["type"] == "submission_unreproducible")
    actual = hashlib.sha256(b"a larger set of weights").hexdigest()
    assert unrepro["data"] == {"mismatched": [{"path": "model.bin", "sha256": stored.name, "actual_sha256": actual}]}
    assert not (opened.ws / "campaigns/c-1/evidence/ev-0002/result.json").exists()  # the harness never ran
    assert not (opened.ws / "worktrees/c-1/eval-ev-0002").exists()


# Promotion crash points (section 6.10): a crash before the decision keeps the old leader, a crash
# after it replays to the winner, and running the same command again records exactly one decision.


def _main(argv: list[str], env: dict[str, str] | None = None) -> None:
    cli.main(argv, env=env or {})


def _leader(ws: Path) -> str | None:
    return state_module.fold(Ledger(ws / "campaigns/c-1/events.jsonl", "c-1").read())["leader"]["submission"]


def _decision_count(ws: Path) -> int:
    events = Ledger(ws / "campaigns/c-1/events.jsonl", "c-1").read()
    return sum(event["type"] == "decision_recorded" for event in events)


def test_crash_before_decision_keeps_leader(
    capsys: pytest.CaptureFixture[str], opened: Opened, monkeypatch: pytest.MonkeyPatch, crash_at: Crash
) -> None:
    commit(opened.worktree, {"src/value.txt": "1\n"})
    monkeypatch.chdir(opened.worktree)
    evaluate = ["--workspace", str(opened.ws), "evaluate", "--campaign", "c-1", "--submission", "sub-0001"]
    for point in ("after_pin", "after_evidence", "before_decision_append"):
        crash_at(point)
        with pytest.raises(SimulatedCrash):
            if point == "after_pin":
                _main(["submit", "--hypothesis", "smaller"], opened.env)
            else:
                if point == "after_evidence":
                    _main(["submit", "--hypothesis", "smaller"], opened.env)  # the retry completes the pin
                _main(evaluate)
        capsys.readouterr()
        assert _leader(opened.ws) is None and _decision_count(opened.ws) == 0
    crash_at("none")
    code, payload = run_cli(capsys, evaluate)
    assert (code, payload["decision"]["kind"], _leader(opened.ws), _decision_count(opened.ws)) == (
        0,
        "promote",
        "sub-0001",
        1,
    )


def test_crash_after_decision_replays_winner(
    capsys: pytest.CaptureFixture[str], opened: Opened, monkeypatch: pytest.MonkeyPatch, crash_at: Crash
) -> None:
    head = commit(opened.worktree, {"src/value.txt": "1\n"})
    assert submit(capsys, opened, monkeypatch)[0] == 0
    evaluate = ["--workspace", str(opened.ws), "evaluate", "--campaign", "c-1", "--submission", "sub-0001"]
    ref = "refs/autoresearch/c-1/leader"
    crash_at("after_decision_append")
    with pytest.raises(SimulatedCrash):
        _main(evaluate)
    assert (_leader(opened.ws), _decision_count(opened.ws)) == ("sub-0001", 1)
    assert git(opened.repo, "rev-parse", ref) != head  # the derived ref is stale until recovery
    crash_at("none")
    capsys.readouterr()
    code, recovered = run_cli(capsys, ["--workspace", str(opened.ws), "recover", "--campaign", "c-1"])
    assert (code, recovered["refs_rebuilt"], git(opened.repo, "rev-parse", ref)) == (0, [ref], head)
    crash_at("after_leader_ref")
    with pytest.raises(SimulatedCrash):
        _main(evaluate)
    crash_at("none")
    capsys.readouterr()
    code, payload = run_cli(capsys, evaluate)
    assert (code, payload["decision"]["decision"], _decision_count(opened.ws)) == (0, "dec-0001", 1)
    view = json.loads((opened.ws / "campaigns/c-1/derived/state.json").read_bytes())
    assert view["leader"]["submission"] == "sub-0001"

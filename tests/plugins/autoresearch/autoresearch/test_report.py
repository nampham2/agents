"""Status, the completion report's pure parts and the repository pointer."""

from __future__ import annotations

from pathlib import Path

import autoresearch_report as report
import pytest

from .conftest import run_cli


def test_pointer_text_names_the_file_and_no_host(capsys: pytest.CaptureFixture[str]) -> None:
    kinds = ("CLAUDE.md", "AGENTS.md")
    for name in kinds:
        text = report.pointer_text(name.removesuffix(".md").lower())
        assert text.startswith(f"<!-- autoresearch pointer for {name} -->\n## Optimization campaigns\n")
        assert '"$AUTORESEARCH_BIN" status' in text
    first, second = (report.pointer_text(name.removesuffix(".md").lower()) for name in kinds)
    assert first.splitlines()[1:] == second.splitlines()[1:]
    code, payload = run_cli(capsys, ["pointer", "--for", "agents"])
    assert (code, payload["text"]) == (0, report.pointer_text("agents"))


def test_the_summary_of_a_campaign_before_its_freeze(tmp_path: Path) -> None:
    from autoresearch_state import empty_state

    text = report.summary_markdown(report.build_report(empty_state("c1"), None, [], tmp_path, None))
    assert text.startswith("# Campaign c1")
    assert "not frozen" in text


def test_report_of_an_unknown_campaign_is_refused(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    code, payload = run_cli(capsys, ["--workspace", str(tmp_path), "report", "--campaign", "nope"])
    assert (code, payload["error"]["code"]) == (4, "campaign_missing")


COMPARED = """\
task_id: bundle-size
objective: Reduce packaged bytes while preserving behavior.
mutable_paths: [src/]
evaluation: {{profile: bundle-bytes-v1}}
budget: {{max_trials: {trials}}}
search: {{policy: {policy}}}
"""


def _campaign(capsys: pytest.CaptureFixture[str], ws: Path, repo: Path, tmp_path: Path, name: str, **values) -> None:
    """A campaign frozen without its baseline (a gain needs one), except `c-1`."""
    contract = tmp_path / f"{name}.yaml"
    contract.write_text(COMPARED.format(**values), encoding="utf-8")
    argv = ["--workspace", str(ws), "init", "--contract", str(contract), "--repo", str(repo), "--campaign-id", name]
    assert run_cli(capsys, argv if name == "c-1" else [*argv, "--no-baseline"])[0] == 0


def _close(ws: Path, name: str) -> None:
    from autoresearch_ledger import Ledger

    with Ledger(ws / f"campaigns/{name}/events.jsonl", name).transaction("supervisor") as transaction:
        data = {"reason": "max_trials", "leader": None, "final_evaluation": None}
        transaction.append("campaign_closed", data, key="closed")


def test_compare_groups_closed_campaigns_by_policy_under_matched_budgets(
    capsys: pytest.CaptureFixture[str],
    toy_repo: Path,
    ws: Path,
    tmp_path: Path,
    host_probe: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from .conftest import Opened, commit, submit, worker_env

    for name, policy in (("c-1", "serial"), ("c-2", "serial"), ("c-3", "fresh-starts")):
        _campaign(capsys, ws, toy_repo, tmp_path, name, trials=4, policy=policy)
    code, attempt = run_cli(capsys, ["--workspace", str(ws), "attempt", "--campaign", "c-1"])
    opened = Opened(ws, toy_repo, attempt, worker_env(attempt))
    commit(opened.worktree, {"src/value.txt": "1\n"})
    assert submit(capsys, opened, monkeypatch)[0] == 0
    monkeypatch.chdir(tmp_path)
    code, evaluated = run_cli(
        capsys, ["--workspace", str(ws), "evaluate", "--campaign", "c-1", "--submission", "sub-0001"]
    )
    assert evaluated["decision"]["kind"] == "promote"
    run_cli(capsys, ["--workspace", str(ws), "attempt", "--campaign", "c-1", "--close", "att-0001"])
    for name in ("c-1", "c-2", "c-3"):
        _close(ws, name)
    _campaign(capsys, ws, toy_repo, tmp_path, "c-4", trials=4, policy="fork")  # still active: skipped
    code, payload = run_cli(capsys, ["--workspace", str(ws), "compare", "--task", "bundle-size"])
    assert code == 0, payload
    task = payload["tasks"]["bundle-size"]
    assert task["matched_budgets"] is True and task["metric"]["name"] == "bytes"
    groups = {group["policy"]: group for group in task["groups"]}
    assert groups["serial"]["campaigns"] == ["c-1", "c-2"]
    assert groups["serial"]["confirmed_gains"] == [4, 0] and groups["serial"]["improved"] == 1
    assert groups["serial"]["attempts"] == 1 and groups["serial"]["failures"] == 0
    assert groups["serial"]["cost"]["evaluator_seconds"] > 0
    assert groups["fresh-starts"]["campaigns"] == ["c-3"]
    assert payload["skipped"] == [{"campaign": "c-4", "status": "baselining"}]
    _campaign(capsys, ws, toy_repo, tmp_path, "c-5", trials=6, policy="serial")
    _close(ws, "c-5")
    code, payload = run_cli(capsys, ["--workspace", str(ws), "compare", "--campaign", "c-1", "--campaign", "c-5"])
    assert payload["tasks"]["bundle-size"]["matched_budgets"] is False
    code, payload = run_cli(capsys, ["--workspace", str(ws), "compare", "--task", "other"])
    assert payload["tasks"] == {}


def test_retries_count_repeated_jobs() -> None:
    state = {
        "attempts": {"a": {"dispatch_key": "c:trunk:b01:job-0001:1"}, "b": {"dispatch_key": "c:r001:b02:job-0001:2"}}
    }
    assert report._retries(state) == 1

"""Retrospectives (T11, Stage 6): the retro pass, its batch, candidate arms, decision, canary and rollback.

Most passes run with fake proposal and arm launchers (`retro.PROPOSE`, `retro.ARM`) over synthetic
closed campaign ledgers, so no git or host runs; one test drives the proposal campaign through a fake
host and one drives a real arm campaign on the toy repository.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import autoresearch_retro as retro
import pytest
from autoresearch_cli import Context
from autoresearch_files import canonical_json, sha256_bytes
from autoresearch_ledger import Ledger
from autoresearch_retro_decide import canary_verdict, decide_batch

from .conftest import CAMPAIGN_CONTRACT, Clock, FakeHosts, SimulatedCrash, run_cli

PROFILE = """\
schema_version: 1
name: rp
scope: {{task_family: [bundle-], evaluation_profile: bundle-bytes-v1, repo: {repo}}}
host: {{name: claude, max_turns: 5, timeout_minutes: 1}}
task_set:
  discovery:
    - {{contract: {contracts}/bundle-a.yaml, seed: 1}}
  confirmation:
    - {{contract: {contracts}/bundle-b.yaml, seed: 1, incumbent_succeeds: true}}
    - {{contract: {contracts}/bundle-c.yaml, seed: 2}}
primary_outcome: {primary}
tolerances:
  quality_min_gain: 0.02
  quality_max_loss: 0.0
  cost_min_saving: 0.15
  cost_max_increase: 0.5
  time_max_increase: 0.5
allowance: {{review_tokens: 1000, experiment_trials: {trials}, canary_campaigns: 2}}
canary: {{size: 2, expiry_days: 30}}
cadence: {{min_interval_hours: {interval}, min_new_campaigns: 1}}
editable: [prompt, handoff, search_defaults, tools]
"""

GOOD_OVERLAY = {"schema_version": 1, "prompt": {"append": "Prefer one small change per attempt."}}


def write_profile(
    ws: Path, repo: Path, tmp_path: Path, *, primary: str = "quality", trials: int = 6, interval=0
) -> None:
    contracts = tmp_path / "contracts"
    contracts.mkdir(exist_ok=True)
    for name in ("a", "b", "c"):
        text = CAMPAIGN_CONTRACT.replace("bundle-size", f"bundle-{name}").replace("max_trials: 8", "max_trials: 1")
        (contracts / f"bundle-{name}.yaml").write_text(text, encoding="utf-8")
    path = ws / "retro" / "profiles" / "rp.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    text = PROFILE.format(repo=repo, contracts=contracts, primary=primary, trials=trials, interval=interval)
    path.write_text(text, encoding="utf-8")


def closed_campaign(
    ws: Path,
    name: str,
    clock: Clock,
    repo: Path,
    *,
    task_id: str = "bundle-x",
    retro_flag: bool = False,
    arm: str = "incumbent",
    revision: str = "rev-0",
    batch: str | None = None,
    baseline: float = 100.0,
    leader: float | None = None,
    tokens: int = 0,
    close: bool = True,
) -> None:
    """A synthetic campaign ledger: frozen, baselined, optionally charged and closed."""
    directory = ws / "campaigns" / name
    directory.mkdir(parents=True)
    resolved = canonical_json({"evaluation": {"direction": "lower"}}).encode()
    (directory / "resolved.json").write_bytes(resolved)
    tags = {"retro_profile": "rp", **({"retro_batch": batch} if batch else {})}
    initialized = {
        "task_id": task_id,
        "objective": "o",
        "repo": str(repo),
        "base_commit": "0" * 40,
        "workspace": str(ws),
        "contract_path": "c",
        "contract_sha256": "0" * 64,
        "cli_version": "t",
        "overlay_revision": revision,
        "overlay_arm": arm,
        "retro": retro_flag,
        **tags,
    }
    frozen = {
        "resolved_sha256": sha256_bytes(resolved),
        "profile_name": "bundle-bytes-v1",
        **dict.fromkeys(("profile_blob", "profile_sha256", "prompt_version", "framework_version"), "x"),
        **{name: {} for name in ("harness_blobs", "workloads", "environment", "host")},
        "check_names": [],
    }
    with Ledger(directory / "events.jsonl", name, now=clock).transaction("operator") as transaction:
        transaction.append("campaign_initialized", initialized, key="init")
        transaction.append("contract_frozen", frozen, key="freeze", segment="seg-1")
        opened = {"reason": "initial", "environment_sha256": "0" * 64, "baseline_commit": "0" * 40}
        transaction.append("segment_opened", opened, key="segment", segment="seg-1")
        transaction.append(
            "baseline_pinned", {"commit": "0" * 40, "tree": "0" * 40, "ref": "r"}, key="pin", segment="seg-1"
        )
        established = {"evaluation": "ev-0001", "score": baseline, "metrics": {}}
        transaction.append("baseline_established", established, key="base", segment="seg-1", evaluation="ev-0001")
        if tokens:
            usage = {
                "target_kind": "dev_score",
                "target": "d",
                "known": True,
                "charged": {"tokens": tokens, "evaluator_seconds": 0},
                "reservation": {},
                "overshoot_tokens": 0,
                "pool": "development",
            }
            transaction.append("usage_reconciled", usage, key="usage")
        clock.advance(60)
        if close:
            won = (
                None
                if leader is None
                else {"submission": "sub-0001", "commit": "1" * 40, "score": leader, "stage": "d"}
            )
            transaction.append(
                "campaign_closed", {"reason": "max_trials", "leader": won, "final_evaluation": None}, key="closed"
            )


def outcome(gain: float = 0.0, *, cost: float = 100.0, seconds: float = 60.0, attempts: int = 1, **extra) -> dict:
    return {
        "campaign": "c",
        "gain": gain,
        "baseline_score": 100.0,
        "cost": cost,
        "seconds": seconds,
        "succeeded": gain > 0,
        "attempts": attempts,
        "failures": 0,
        "retries": 0,
        **extra,
    }


class Fakes:
    """Stand-ins for the analysis worker and the arm campaigns; each call is recorded."""

    def __init__(self, proposal: dict[str, Any] | None, arms: Any) -> None:
        self.proposal = proposal
        self.arms = arms
        self.proposals: list[Any] = []
        self.arm_calls: list[Any] = []

    def propose(self, ctx: Context, batch: Any) -> dict[str, Any] | None:
        self.proposals.append(batch)
        return self.proposal

    def arm(self, ctx: Context, spec: Any) -> dict[str, Any]:
        self.arm_calls.append(spec)
        return self.arms(spec)


def proposal(overlay: dict[str, Any] | None = GOOD_OVERLAY, **extra: Any) -> dict[str, Any]:
    return {
        "campaign": "p",
        "submission": "sub-0001",
        "overlay": overlay,
        "hypothesis": "fewer wasted attempts",
        "rationale": {"mechanism": "m", "cites": {"successes": ["s"], "failures": ["f"]}, "falsifier": "x"},
        "changed": ["overlay.json"],
        "notes": {},
        **extra,
    }


def improved(spec: Any) -> dict[str, Any]:
    incumbent_succeeds = spec.set == "confirmation" and spec.index == 0
    base = 10.0 if incumbent_succeeds else 0.0
    return outcome(base + (5.0 if spec.arm == "candidate" else 0.0))


def flat(spec: Any) -> dict[str, Any]:
    return outcome(10.0)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "target"
    path.mkdir()
    return path


@pytest.fixture
def setup(tmp_path: Path, repo: Path, clock: Clock, monkeypatch: pytest.MonkeyPatch):
    ws = tmp_path / "ws"
    write_profile(ws, repo, tmp_path)

    def install(fakes: Fakes) -> Fakes:
        monkeypatch.setattr(retro, "PROPOSE", fakes.propose)
        monkeypatch.setattr(retro, "ARM", fakes.arm)
        return fakes

    return ws, install


def run_pass(ws: Path, clock: Clock, *, dry_run: bool = False) -> dict[str, Any]:
    return retro.retro(Context(workspace=ws, env={}, now=clock), "rp", dry_run=dry_run)


def retro_events(ws: Path, kind: str | None = None) -> list[dict[str, Any]]:
    events = Ledger(ws / "retro" / "ledgers" / "rp" / "events.jsonl", "retro:rp").read()
    return [event for event in events if kind is None or event["type"] == kind]


def adopt(ws: Path, install, clock: Clock, repo: Path) -> dict[str, Any]:
    closed_campaign(ws, "bundle-x-1", clock, repo, leader=90.0)
    install(Fakes(proposal(), improved))
    answer = run_pass(ws, clock)
    assert answer["outcome"] == "adopted", answer
    return answer


# Skips: nothing to review starts no worker.


def test_an_empty_batch_starts_no_worker(setup, clock: Clock) -> None:
    ws, install = setup
    fakes = install(Fakes(proposal(), flat))
    answer = run_pass(ws, clock)
    assert (answer["outcome"], answer["reason"]) == ("skipped", "no_new_campaigns")
    assert (fakes.proposals, fakes.arm_calls) == ([], [])
    assert [event["type"] for event in retro_events(ws)] == ["retro_pass_started", "retro_skipped"]


def test_retro_campaigns_do_not_trigger_retro(setup, clock: Clock, repo: Path) -> None:
    ws, install = setup
    closed_campaign(ws, "retro-arm-1", clock, repo, retro_flag=True, leader=50.0)
    closed_campaign(ws, "other-1", clock, repo, task_id="other")
    closed_campaign(ws, "bundle-open-1", clock, repo, close=False)
    closed_campaign(ws, "bundle-far-1", clock, repo.parent)
    fakes = install(Fakes(proposal(), flat))
    assert run_pass(ws, clock)["reason"] == "no_new_campaigns"
    assert fakes.proposals == []


def test_cadence_and_dry_run_skip_without_work(setup, clock: Clock, repo: Path, tmp_path: Path) -> None:
    ws, install = setup
    closed_campaign(ws, "bundle-x-1", clock, repo)
    fakes = install(Fakes(None, flat))
    dry = run_pass(ws, clock, dry_run=True)
    assert (dry["outcome"], dry["reason"], dry["campaigns"]) == ("skipped", "dry_run", ["bundle-x-1"])
    assert not (ws / "retro" / "ledgers").exists()
    assert run_pass(ws, clock)["outcome"] == "no_change"
    write_profile(ws, repo, tmp_path, interval=1)
    closed_campaign(ws, "bundle-x-2", clock, repo)
    assert run_pass(ws, clock)["reason"] == "cadence"
    assert run_pass(ws, clock, dry_run=True)["reason"] == "cadence"
    clock.advance(3600)
    assert run_pass(ws, clock)["outcome"] == "no_change"
    assert len(fakes.proposals) == 2


def test_a_duplicate_batch_starts_no_worker_and_records_no_new_work(setup, clock: Clock, repo: Path, crash_at) -> None:
    ws, install = setup
    closed_campaign(ws, "bundle-x-1", clock, repo)
    fakes = install(Fakes(None, flat))
    crash_at("before_append:retro_cursor_advanced")
    with pytest.raises(SimulatedCrash):
        run_pass(ws, clock)
    crash_at("none")
    answer = run_pass(ws, clock)
    assert (answer["outcome"], answer["reason"]) == ("skipped", "duplicate_batch")
    assert len(fakes.proposals) == 1
    assert len(retro_events(ws, "retro_batch_opened")) == 1
    assert len(retro_events(ws, "retro_cursor_advanced")) == 1
    assert run_pass(ws, clock)["reason"] == "no_new_campaigns"


def test_allowance_exhaustion_stops_the_pass(setup, clock: Clock, repo: Path, tmp_path: Path) -> None:
    ws, install = setup
    write_profile(ws, repo, tmp_path, trials=5)
    closed_campaign(ws, "bundle-x-1", clock, repo)
    fakes = install(Fakes(proposal(), flat))
    assert run_pass(ws, clock)["reason"] == "allowance_exhausted"
    assert (fakes.proposals, fakes.arm_calls) == ([], [])
    write_profile(ws, repo, tmp_path, trials=6)
    fakes = install(Fakes(proposal(), lambda spec: outcome(attempts=2)))  # each arm retried once
    answer = run_pass(ws, clock)
    assert (answer["outcome"], answer["reason"]) == ("inconclusive", "allowance_exhausted")
    assert len(fakes.arm_calls) == 3
    assert retro_events(ws, "overlay_activated") == []


# Candidates: tested against the incumbent; only a measured improvement is adopted.


def test_an_ineffective_overlay_keeps_the_incumbent(setup, clock: Clock, repo: Path) -> None:
    ws, install = setup
    closed_campaign(ws, "bundle-x-1", clock, repo)
    fakes = install(Fakes(proposal(), flat))
    answer = run_pass(ws, clock)
    assert (answer["outcome"], answer["revision"]) == ("inconclusive", None)
    assert retro_events(ws, "overlay_activated") == []
    assert len(fakes.arm_calls) == 6
    assert retro_events(ws, "retro_batch_completed")[0]["data"]["outcome"] == "inconclusive"


def test_a_measured_scoped_improvement_reaches_canary_automatically(setup, clock: Clock, repo: Path) -> None:
    ws, install = setup
    closed_campaign(ws, "bundle-x-1", clock, repo, leader=90.0, tokens=500)
    closed_campaign(ws, "bundle-x-2", clock, repo)
    fakes = install(Fakes(proposal(), improved))
    answer = run_pass(ws, clock)
    assert answer["outcome"] == "adopted"
    revision = answer["revision"]
    assert json.loads((ws / "retro" / "revisions" / revision / "overlay.json").read_text()) == GOOD_OVERLAY
    batch = fakes.proposals[0]
    assert [row["campaign"] for row in batch.campaigns] == ["bundle-x-1", "bundle-x-2"]
    assert batch.campaigns[0]["gain"] == 10.0
    assert batch.campaigns[0]["cost"] == 500
    specs = {(spec.arm, spec.set, spec.index) for spec in fakes.arm_calls}
    assert len(specs) == 6
    assert {spec.revision for spec in fakes.arm_calls} == {"rev-0", revision}
    (activated,) = retro_events(ws, "overlay_activated")
    assert activated["data"]["expected_previous"] == {"incumbent": "rev-0", "canary": None}
    assert activated["data"]["canary"]["size"] == 2
    report = answer["report"]
    assert report["rollback_revision"] == "rev-0"
    assert report["changed"] == ["prompt"]
    assert report["cites"] == {"successes": ["s"], "failures": ["f"]}
    assert report["effect"]["median_quality"] > 0
    decision = retro_events(ws, "retro_decision")[0]["data"]
    assert len(decision["rows"]) == 2  # discovery rows are reported elsewhere, never decide
    assert retro_events(ws, "retro_cursor_advanced")[0]["data"]["to"]["campaign"] == "bundle-x-2"


def test_a_proposal_touching_a_protected_scope_is_recorded_and_never_activated(setup, clock: Clock, repo: Path) -> None:
    ws, install = setup
    closed_campaign(ws, "bundle-x-1", clock, repo)
    protected = {"schema_version": 1, "prompt": {"append": "x"}, "evaluator": {"command": "true"}}
    fakes = install(Fakes(proposal(protected, notes={"notes/budget.md": "raise the cap"}), improved))
    answer = run_pass(ws, clock)
    assert (answer["outcome"], answer["reason"]) == ("no_change", "proposal_only")
    (recorded,) = retro_events(ws, "retro_proposal_recorded")
    assert recorded["data"]["areas"] == ["evaluator"]
    assert recorded["data"]["notes"] == ["notes/budget.md"]
    assert fakes.arm_calls == []
    assert retro_events(ws, "overlay_activated") == []


@pytest.mark.parametrize(
    ("candidate", "reason"),
    [
        (None, "no_submission"),
        ({"schema_version": 1, "handoff": {"format": "verbose"}}, "overlay_invalid"),
        ({"schema_version": 1}, "unchanged"),
    ],
)
def test_no_usable_candidate_is_no_change(setup, clock: Clock, repo: Path, candidate, reason: str) -> None:
    ws, install = setup
    closed_campaign(ws, "bundle-x-1", clock, repo)
    fakes = install(Fakes(None if candidate is None else proposal(candidate), improved))
    answer = run_pass(ws, clock)
    assert (answer["outcome"], answer["reason"]) == ("no_change", reason)
    assert fakes.arm_calls == []


def test_restart_during_activation_activates_once(setup, clock: Clock, repo: Path, crash_at) -> None:
    ws, install = setup
    closed_campaign(ws, "bundle-x-1", clock, repo, leader=90.0)
    fakes = install(Fakes(proposal(), improved))
    crash_at("after_append:overlay_activated")
    with pytest.raises(SimulatedCrash):
        run_pass(ws, clock)
    crash_at("none")
    answer = run_pass(ws, clock)
    assert answer["outcome"] == "adopted"
    assert len(retro_events(ws, "overlay_activated")) == 1
    assert (len(fakes.proposals), len(fakes.arm_calls)) == (1, 6)
    assert len(retro_events(ws, "retro_batch_completed")) == 1


def test_a_restart_mid_arms_continues_the_recorded_arms(setup, clock: Clock, repo: Path, crash_at) -> None:
    ws, install = setup
    closed_campaign(ws, "bundle-x-1", clock, repo, leader=90.0)
    fakes = install(Fakes(proposal(), improved))
    crash_at("before_append:retro_decision")
    with pytest.raises(SimulatedCrash):
        run_pass(ws, clock)
    crash_at("none")
    assert run_pass(ws, clock)["outcome"] == "adopted"
    assert len(fakes.proposals) == 1
    assert len(retro_events(ws, "retro_arm_launched")) == 6


def test_a_pointer_moved_during_the_batch_is_no_change(setup, clock: Clock, repo: Path) -> None:
    import autoresearch_overlays as overlays

    ws, install = setup
    closed_campaign(ws, "bundle-x-1", clock, repo, leader=90.0)
    key = overlays.scope_key(retro.load_profile(ws, "rp")["scope"])

    def moving(spec: Any) -> dict[str, Any]:
        if spec.index == 0 and spec.set == "discovery" and spec.arm == "incumbent":
            data = {
                "scope_key": key,
                "revision": "rev-elsewhere",
                "expected_previous": {"incumbent": "rev-0", "canary": None},
                "mode": "canary",
                "canary": {"size": 1, "expires_at": "2027-06-01T00:00:00.000Z"},
            }
            ledger = Ledger(ws / "retro" / "ledgers" / "rp" / "events.jsonl", "retro:rp", now=clock)
            with ledger.transaction("operator") as transaction:
                transaction.append("overlay_activated", data, key="activate:other")
        return improved(spec)

    install(Fakes(proposal(), moving))
    answer = run_pass(ws, clock)
    assert (answer["outcome"], answer["reason"]) == ("no_change", "pointer_moved")
    assert [event["key"] for event in retro_events(ws, "overlay_activated")] == ["activate:other"]
    assert retro_events(ws, "retro_skipped")[-1]["data"]["reason"] == "pointer_moved"


# Canary: observed on future campaigns, then expanded, rolled back or expired.


def canary_campaigns(ws: Path, clock: Clock, repo: Path, batch: str, revision: str, canary: list, incumbent: list):
    for index, leader in enumerate(canary):
        closed_campaign(
            ws, f"bundle-c-{index}", clock, repo, arm="canary", revision=revision, batch=batch, leader=leader
        )
    for index, leader in enumerate(incumbent):
        closed_campaign(ws, f"bundle-i-{index}", clock, repo, batch=batch, leader=leader)


def test_canary_regression_rolls_back(setup, clock: Clock, repo: Path) -> None:
    ws, install = setup
    adopted = adopt(ws, install, clock, repo)
    canary_campaigns(ws, clock, repo, adopted["batch"], adopted["revision"], [99.0], [80.0])
    answer = run_pass(ws, clock)
    assert (answer["outcome"], answer["reason"]) == ("rolled_back", "regression")
    (event,) = retro_events(ws, "overlay_rolled_back")
    assert (event["data"]["restored"], event["data"]["revision"]) == ("rev-0", adopted["revision"])
    assert len(retro_events(ws, "canary_observed")) == 2


def test_a_good_canary_expands(setup, clock: Clock, repo: Path) -> None:
    ws, install = setup
    adopted = adopt(ws, install, clock, repo)
    canary_campaigns(ws, clock, repo, adopted["batch"], adopted["revision"], [80.0], [90.0])
    assert run_pass(ws, clock)["outcome"] == "skipped"  # waiting: one canary row of two
    revision, batch = adopted["revision"], adopted["batch"]
    closed_campaign(ws, "bundle-c-9", clock, repo, arm="canary", revision=revision, batch=batch, leader=85.0)
    answer = run_pass(ws, clock)
    assert answer["outcome"] == "canary_expanded"
    assert answer["revision"] == adopted["revision"]
    assert retro_events(ws, "overlay_expanded")[0]["data"]["expected_previous"]["canary"] == adopted["revision"]


def test_canary_allowance_expiry_returns_to_the_incumbent(setup, clock: Clock, repo: Path) -> None:
    ws, install = setup
    adopt(ws, install, clock, repo)
    assert run_pass(ws, clock)["reason"] == "canary_active"
    clock.advance(31 * 86400)
    answer = run_pass(ws, clock)
    assert (answer["outcome"], answer["reason"]) == ("rolled_back", "expired")


def test_in_flight_campaign_keeps_its_pinned_revision(
    setup, clock: Clock, toy_repo: Path, tmp_path: Path, host_probe: None
) -> None:
    from autoresearch_contract import init_campaign

    ws, install = setup
    write_profile(ws, toy_repo, tmp_path)
    contract = tmp_path / "scoped.yaml"
    contract.write_text(CAMPAIGN_CONTRACT + "retro_profile: rp\n", encoding="utf-8")
    ctx = Context(workspace=ws, env={}, now=clock)

    def init(name: str) -> dict[str, Any]:
        namespace = argparse.Namespace(contract=contract, repo=toy_repo, campaign_id=name, no_baseline=True)
        return init_campaign(ctx, namespace)

    assert init("bundle-size-a")["overlay_revision"] == "rev-0"
    adopted = adopt(ws, install, clock, toy_repo)
    arms = [init(f"bundle-size-{name}") for name in ("b", "c", "d", "e", "f")]
    assert [arm["overlay_revision"] for arm in arms] == [adopted["revision"], "rev-0"] * 2 + ["rev-0"]
    resolved = json.loads((ws / "campaigns" / "bundle-size-a" / "resolved.json").read_text())
    assert resolved["resolution"]["overlay"]["revision"] == "rev-0"
    first = Ledger(ws / "campaigns" / "bundle-size-b" / "events.jsonl", "bundle-size-b").read()[0]["data"]
    assert (first["overlay_arm"], first["retro_batch"], first["retro"]) == ("canary", adopted["batch"], False)
    contract.write_text(contract.read_text().replace("task_id: bundle-size", "task_id: other-size"), encoding="utf-8")
    assert init("other-size-a")["overlay_revision"] == "rev-0"  # outside the scope's task family
    first = Ledger(ws / "campaigns" / "other-size-a" / "events.jsonl", "other-size-a").read()[0]["data"]
    assert (first["retro_profile"], first["overlay_arm"]) == ("rp", "incumbent")


def test_the_retro_command_through_the_cli(capsys: pytest.CaptureFixture[str], setup) -> None:
    ws, _ = setup
    code, payload = run_cli(capsys, ["--workspace", str(ws), "retro", "--profile", "rp", "--dry-run"])
    assert (code, payload["outcome"], payload["reason"]) == (0, "skipped", "no_new_campaigns")
    code, payload = run_cli(capsys, ["--workspace", str(ws), "retro", "--profile", "nope"])
    assert (code, payload["error"]["code"]) == (4, "retro_profile_invalid")


# The real launchers: the proposal campaign through a fake host, an arm campaign on the toy repository.


def test_the_analysis_worker_submits_its_overlay_through_a_proposal_campaign(
    setup, clock: Clock, fake_hosts: FakeHosts, host_probe: None, repo: Path
) -> None:
    ws, _ = setup
    closed_campaign(ws, "bundle-x-1", clock, repo, leader=90.0)
    fake_hosts.plan(
        [
            {"write": {"overlay.json": json.dumps(GOOD_OVERLAY), "notes/budget.md": "raise the trial cap"}},
            {"commit": "overlay"},
            {"submit": "one change per attempt"},
        ]
    )
    fakes = Fakes(None, improved)
    ctx = Context(workspace=ws, env=fake_hosts.env(), now=clock)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(retro, "ARM", fakes.arm)
        answer = retro.retro(ctx, "rp", dry_run=False)
    assert answer["outcome"] == "adopted", answer
    (proposed,) = retro_events(ws, "retro_candidate_proposed")
    assert proposed["data"]["hypothesis"] == "one change per attempt"
    assert proposed["data"]["cites"] == {"successes": [], "failures": []}  # no notes/rationale.json
    campaign = proposed["data"]["proposal_campaign"]
    assert campaign.endswith("-proposal")
    (recorded,) = retro_events(ws, "retro_proposal_recorded")
    assert recorded["data"]["notes"] == ["notes/budget.md"]
    (call,) = fake_hosts.calls()
    assert Path(call["cwd"]).parts[-3:-1] == ("worktrees", campaign)
    outcomes = json.loads((ws / "retro" / "repos" / "rp" / "outcomes.json").read_text())
    assert outcomes["campaigns"][0]["campaign"] == "bundle-x-1"
    usage = retro_events(ws, "usage_reconciled")
    assert usage[0]["data"]["target_kind"] == "retro_review"
    batch = retro.Batch("rp", retro.load_profile(ws, "rp"), answer["batch"], [], "rev-0", {"schema_version": 1})
    again = retro.run_proposal(ctx, batch)  # a restart finds the campaign and runs nothing
    assert (again["submission"], again["overlay"]) == (proposed["data"]["submission"], GOOD_OVERLAY)
    assert len(fake_hosts.calls()) == 1


def test_a_proposal_campaign_without_a_pinned_submission(setup, clock: Clock, repo: Path) -> None:
    from autoresearch_workspace import Layout

    ws, _ = setup
    closed_campaign(ws, "batch-1-proposal", clock, repo, retro_flag=True)
    result = retro._submitted(Layout(ws), "batch-1-proposal", repo, "0" * 40)
    assert (result["submission"], result["charged"]["tokens"]) == (None, 0)


def test_an_arm_runs_as_an_ordinary_retro_tagged_campaign(
    setup, clock: Clock, fake_hosts: FakeHosts, host_probe: None, toy_repo: Path, tmp_path: Path
) -> None:
    ws, _ = setup
    write_profile(ws, toy_repo, tmp_path)
    fake_hosts.plan([{"ask": "which file?"}])  # the branch blocks; the arm is closed after its run
    profile = retro.load_profile(ws, "rp")
    task = profile["task_set"]["confirmation"][0]
    spec = retro.ArmSpec("rp", "batch-0", "candidate", "confirmation", 0, task["contract"], 1, "rev-0", "batch-0-cc0")
    ctx = Context(workspace=ws, env=fake_hosts.env(), now=clock)
    result = retro.run_arm(ctx, spec)
    assert (result["campaign"], result["gain"], result["attempts"], result["succeeded"]) == ("batch-0-cc0", 0, 1, False)
    assert retro.run_arm(ctx, spec)["attempts"] == 1  # a restart reads the closed campaign, runs nothing
    first = Ledger(ws / "campaigns" / "batch-0-cc0" / "events.jsonl", "batch-0-cc0").read()[0]["data"]
    assert (first["retro"], first["retro_arm"], first["retro_set"], first["retro_batch"]) == (
        True,
        "candidate",
        "confirmation",
        "batch-0",
    )
    assert len(fake_hosts.calls()) == 1


def test_pinned_submission_picks_the_latest_pinned() -> None:
    state = {
        "submissions": {"sub-0001": {"status": "decided", "ref": "r"}, "sub-0002": {"status": "rejected", "ref": None}}
    }
    assert retro.pinned_submission(state) == "sub-0001"
    assert retro.pinned_submission({"submissions": {}}) is None


# The pure decisions.

TOLERANCES = {
    "quality_min_gain": 0.02,
    "quality_max_loss": 0.0,
    "cost_min_saving": 0.15,
    "cost_max_increase": 0.1,
    "time_max_increase": 0.25,
}


def row(incumbent: dict, candidate: dict, *, succeeds: bool = False) -> dict:
    return {"task": "t", "incumbent_succeeds": succeeds, "incumbent": incumbent, "candidate": candidate}


def profile_of(primary: str) -> dict:
    return {"primary_outcome": primary, "tolerances": TOLERANCES, "canary": {"size": 2}}


def test_decide_batch_rules() -> None:
    good = row(outcome(10), outcome(15), succeeds=True)
    assert decide_batch([good], profile_of("quality")).kind == "adopt_canary"
    assert decide_batch([row(outcome(0), outcome(15), succeeds=True)], profile_of("quality")).kind == "inconclusive"
    assert decide_batch([good, row(outcome(10), outcome(9))], profile_of("quality")).kind == "reject"
    slow = row(outcome(10), outcome(15, seconds=100), succeeds=True)
    assert decide_batch([slow], profile_of("quality")).reason == "time_increase"
    costly = row(outcome(10), outcome(15, cost=200), succeeds=True)
    assert decide_batch([costly], profile_of("quality")).kind == "inconclusive"
    cheap = row(outcome(10), outcome(10, cost=50), succeeds=True)
    assert decide_batch([cheap], profile_of("cost")).kind == "adopt_canary"
    assert decide_batch([good], profile_of("cost")).kind == "inconclusive"
    stats = decide_batch([good], profile_of("quality")).stats
    assert stats["median_quality"] == pytest.approx(0.05)


def test_canary_verdicts() -> None:
    profile = profile_of("quality")
    good, poor = {"quality": 0.2, "cost": 100, "seconds": 1}, {"quality": 0.0, "cost": 100, "seconds": 1}
    assert canary_verdict([good, good], [poor], profile) == "expand"
    assert canary_verdict([good], [poor], profile) == "wait"
    assert canary_verdict([good, good], [], profile) == "wait"
    assert canary_verdict([poor], [good], profile) == "rollback"
    assert canary_verdict([good], [poor], profile, expired=True) == "expired"
    assert canary_verdict([poor, poor], [poor], profile) == "wait"
    cost = profile_of("cost")
    assert canary_verdict([{**poor, "cost": 50}] * 2, [poor], cost) == "expand"
    assert canary_verdict([{**poor, "cost": 200}], [poor], cost) == "rollback"

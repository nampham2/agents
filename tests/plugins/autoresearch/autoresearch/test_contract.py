"""The contract: schema and defaults, resolution against the base profile, and the freeze at init."""

from __future__ import annotations

import copy
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import autoresearch_contract as contract_module
import pytest
from autoresearch_contract import contract_digest, overlay_revision, resolve, validate_contract
from autoresearch_errors import ConfigError
from autoresearch_files import canonical_json, sha256_bytes
from autoresearch_ledger import Ledger
from autoresearch_profiles import validate_profile
from autoresearch_yaml import load

from .conftest import LATENCY_PROFILE, TOY_PROFILE, SimulatedCrash, git, run_cli, write_contract

MINIMAL = """\
task_id: bundle-size
objective: Reduce packaged bytes while preserving behavior.
mutable_paths: [src/]
evaluation: {profile: bundle-bytes-v1}
budget: {max_trials: 8}
"""

EXPANDED = """\
schema_version: 2
task_id: api-latency
objective: Reduce successful-request p95 latency at fixed offered load.
mutable_paths: [src/]
required_checks: [api-behavior, workload-completeness]
evaluation:
  profile: api-latency-v1
  mode: paired-latency
  metric: p95_ms
  direction: lower
  minimum_gain_ms: 1.0
  search_workload: dev-trace
  confirmation_workload: reserved-trace
  final_workload: sealed-trace
budget:
  deadline_minutes: 180
  model_token_cap: 300000
  evaluator_compute_minutes: 120
  reserved_confirmation_minutes: 30
  maximum_active_workers: 3
  maximum_active_timing_runs: 1
search:
  policy: serial
  max_consecutive_branch_failures: 3
"""

pytestmark = pytest.mark.usefixtures("host_probe")


def _init(capsys: pytest.CaptureFixture[str], ws: Path, contract: Path, repo: Path, *extra: str) -> tuple[int, dict]:
    argv = ["--workspace", str(ws), "init", "--contract", str(contract), "--repo", str(repo), *extra]
    return run_cli(capsys, argv)


def _events(ws: Path, campaign: str) -> list[dict[str, Any]]:
    return Ledger(ws / "campaigns" / campaign / "events.jsonl", campaign).read()


def test_the_minimal_contract_validates_with_the_section_12_defaults() -> None:
    contract = validate_contract(load(MINIMAL, source="c"))
    assert contract["schema_version"] == 2
    assert contract["budget"] == {
        "max_trials": 8,
        "per_attempt_tokens": 200000,
        "model_token_cap": 1600000,
        "deadline_minutes": None,
        "evaluator_compute_minutes": None,
        "reserved_confirmation_minutes": None,
        "maximum_active_workers": 1,
        "maximum_active_timing_runs": 1,
        "max_outstanding_evaluations": 4,
    }
    host = contract["host"]
    assert (host["name"], host["max_turns"], host["timeout_minutes"], host["permission"]) == (
        "claude",
        50,
        30,
        "allowlist",
    )
    assert host["tools"] == ["Bash", "Read", "Edit", "Write", "Glob", "Grep"]
    assert host["git_identity"] == {"name": "autoresearch-worker", "email": "autoresearch@localhost"}
    assert contract["search"]["policy"] == "serial"
    assert contract["search"]["fork"]["preset"] == "local-pilot"
    assert contract["search"]["optimizer"]["command"] == "builtin:random"
    assert (contract["allow_symlinks"], contract["allow_mode_changes"]) == (False, True)


def test_minimal_contract_init_freezes_a_resolved_contract(
    capsys: pytest.CaptureFixture[str], toy_repo: Path, ws: Path, tmp_path: Path
) -> None:
    path = write_contract(tmp_path, MINIMAL)
    code, payload = _init(capsys, ws, path, toy_repo)
    assert code == 0, payload
    campaign = payload["campaign"]
    assert campaign.startswith("bundle-size-") and campaign.endswith("-001")
    base = git(toy_repo, "rev-parse", "HEAD")
    assert payload["base_commit"] == base
    assert payload["segment"] == "seg-1"
    assert payload["overlay_revision"] == "rev-0"
    assert payload["operator_checkout_dirty"] is False
    # The baseline is the base commit, evaluated cleanly: 16 bytes of src/ in the toy repository.
    assert payload["baseline"] == {"evaluation": "ev-0001", "valid": True, "score": 16, "status": "established"}

    directory = ws / "campaigns" / campaign
    assert (directory / "contract.yaml").read_bytes() == path.read_bytes()
    resolved_bytes = (directory / "resolved.json").read_bytes()
    assert sha256_bytes(resolved_bytes) == payload["resolved_sha256"]
    resolved = json.loads(resolved_bytes)
    assert canonical_json(resolved).encode() == resolved_bytes
    assert contract_digest(resolved) == payload["resolved_sha256"]
    resolution = resolved["resolution"]
    assert resolution["base_commit"] == base
    assert resolution["allowlist"] == ["src/"]
    assert resolution["profile"]["name"] == "bundle-bytes-v1"
    assert set(resolution["harness_blobs"]) == {
        ".autoresearch/check.py",
        ".autoresearch/score.py",
        ".autoresearch/profiles/api-latency-v1.yaml",
        ".autoresearch/profiles/bundle-bytes-v1.yaml",
        ".autoresearch/profiles/remote-v1.yaml",
        ".autoresearch/profiles/toy-v1.yaml",
    }
    assert resolution["host"] == {
        "name": "claude",
        "version": "claude 9.9.9",
        "model": None,
        "thinking": None,
        "permission": "allowlist",
    }
    assert resolution["prompt_version"] == "packet-v2"
    assert set(resolution["check_sha256"]) == {"toy-check"}
    assert resolved["required_checks"] == ["toy-check"]
    assert resolved["evaluation"] == {
        "profile": "bundle-bytes-v1",
        "mode": "deterministic",
        "metric": "bytes",
        "direction": "lower",
        "minimum_gain": 0,
        "search_workload": "dev",
        "confirmation_workload": None,
        "final_workload": None,
    }
    assert resolved["budget"]["reserved_confirmation_minutes"] == 0
    assert resolved["search"]["round"]["result_grace_minutes"] == 0

    events = _events(ws, campaign)
    assert [event["type"] for event in events] == [
        "campaign_initialized",
        "contract_frozen",
        "segment_opened",
        "baseline_pinned",
        "evaluation_requested",
        "evaluation_completed",
        "usage_reconciled",
        "baseline_established",
    ]
    assert git(toy_repo, "rev-parse", f"refs/autoresearch/{campaign}/baseline") == base
    assert not (ws / "worktrees" / campaign / "eval-ev-0001").exists()
    result = json.loads((directory / "evidence/ev-0001/result.json").read_bytes())
    assert (result["role"], result["score"], result["checks_passed"]) == ("baseline", 16, True)
    initialized, frozen, segment = (event["data"] for event in events[:3])
    assert initialized["contract_sha256"] == sha256_bytes(path.read_bytes())
    assert (initialized["overlay_revision"], initialized["overlay_arm"], initialized["retro"]) == (
        "rev-0",
        "incumbent",
        False,
    )
    assert frozen["resolved_sha256"] == payload["resolved_sha256"]
    assert frozen["profile_blob"] == git(toy_repo, "rev-parse", f"{base}:.autoresearch/profiles/bundle-bytes-v1.yaml")
    assert frozen["workloads"] == {"dev": {"sha256": sha256_bytes(b'{"request": 1}\n'), "source": "base"}}
    assert events[1]["segment"] == "seg-1"
    assert segment == {
        "reason": "initial",
        "environment_sha256": resolution["environment_sha256"],
        "baseline_commit": base,
    }


def test_the_expanded_contract_resolves_against_the_latency_profile(
    capsys: pytest.CaptureFixture[str], toy_repo: Path, ws: Path, tmp_path: Path
) -> None:
    code, payload = _init(capsys, ws, write_contract(tmp_path, EXPANDED), toy_repo, "--no-baseline")
    assert code == 0, payload
    assert payload["baseline"]["status"] == "deferred"
    resolved = json.loads((ws / "campaigns" / payload["campaign"] / "resolved.json").read_bytes())
    assert resolved["evaluation"]["minimum_gain"] == 1.0
    assert "minimum_gain_ms" not in resolved["evaluation"]
    assert resolved["evaluation"]["final_workload"] == "sealed-trace"
    assert resolved["budget"]["max_trials"] is None
    assert resolved["budget"]["model_token_cap"] == 300000
    assert resolved["required_checks"] == ["api-behavior", "workload-completeness"]
    assert set(resolved["resolution"]["workloads"]) == {"dev-trace", "reserved-trace", "sealed-trace"}
    assert resolved["resolution"]["profile"]["document"]["measurement"]["pairs"] == 10


@pytest.mark.parametrize(
    ("old", "new", "field"),
    [
        ("budget: {max_trials: 8}\n", "budget: {per_attempt_tokens: 10}\n", "budget.max_trials"),
        ("objective: Reduce packaged bytes while preserving behavior.\n", "", "objective"),
        ("evaluation: {profile: bundle-bytes-v1}\n", "evaluation: {mode: deterministic}\n", "evaluation.profile"),
        ("mutable_paths: [src/]", "mutable_paths: []", "mutable_paths"),
        ("mutable_paths: [src/]", "mutable_paths: [../src/]", "mutable_paths[0]"),
        ("mutable_paths: [src/]", "mutable_paths: [/src/]", "mutable_paths[0]"),
        ("task_id: bundle-size", "task_id: Bundle", "task_id"),
        ("task_id: bundle-size", "task_id: bundle-size\nschema_version: 3", "schema_version"),
        ("task_id: bundle-size", "task_id: bundle-size\nmutable_path: [x]", "mutable_path"),
        ("budget: {max_trials: 8}", "budget: {max_trials: 0}", "budget.max_trials"),
        (
            "budget: {max_trials: 8}",
            "budget: {max_trials: 8, evaluator_compute_minutes: 10, reserved_confirmation_minutes: 20}",
            "budget.reserved_confirmation_minutes",
        ),
        (
            "{profile: bundle-bytes-v1}",
            "{profile: p, minimum_gain: 1, minimum_gain_ms: 1}",
            "evaluation.minimum_gain_ms",
        ),
        ("{profile: bundle-bytes-v1}", "{profile: p, mode: fast}", "evaluation.mode"),
        ("budget: {max_trials: 8}", "budget: {max_trials: 8}\nhost: {name: robot}", "host.name"),
        ("budget: {max_trials: 8}", "budget: {max_trials: 8}\nhost: {name: pi, permission: bypass}", "host.permission"),
        (
            "budget: {max_trials: 8}",
            "budget: {max_trials: 8}\nsearch: {fork: {fanout_at: [0, 2]}}",
            "search.fork.fanout_at",
        ),
        (
            "budget: {max_trials: 8}",
            "budget: {max_trials: 8}\nsearch: {optimizer: {command: []}}",
            "search.optimizer.command",
        ),
        ("budget: {max_trials: 8}", "budget: {max_trials: 8}\nsearch: {policy: greedy}", "search.policy"),
        ("budget: {max_trials: 8}\n", "budget: 8\n", "budget"),
    ],
)
def test_missing_or_invalid_settings_refuse_validation(old: str, new: str, field: str) -> None:
    assert old in MINIMAL
    with pytest.raises(ConfigError) as raised:
        validate_contract(load(MINIMAL.replace(old, new), source="c"))
    assert raised.value.code == "contract_invalid"
    assert raised.value.details["field"] == field


PERMISSION_AND_TOOL_FLAGS = [
    "--dangerously-skip-permissions",
    "--permission-mode",
    "--permission-prompts",
    "--allowedTools",
    "--allowed-tools",
    "--disallowedTools",
    "--disallowed-tools",
    "--settings",
    "--tools",
    "-t",
    "--no-tools",
    "--no-builtin-tools",
    "--exclude-tools",
]


@pytest.mark.parametrize("flag", [*PERMISSION_AND_TOOL_FLAGS, "--permission-mode=bypassPermissions", "--tools=bash"])
@pytest.mark.parametrize("host", ["claude", "pi"])
def test_extra_args_cannot_set_permissions_or_tools(flag: str, host: str) -> None:
    text = MINIMAL + f'host: {{name: {host}, extra_args: [--verbose, "{flag}", value]}}\n'
    with pytest.raises(ConfigError) as raised:
        validate_contract(load(text, source="c"))
    assert (raised.value.code, raised.value.details["field"]) == ("contract_invalid", "host.extra_args")
    name = flag.split("=")[0]
    assert raised.value.details["problem"] == (
        f"{name!r} sets permissions or tools; use host.permission and host.tools instead"
    )


def test_other_extra_args_are_kept() -> None:
    text = MINIMAL + "host: {extra_args: [--verbose, --toolset-note, -tx, --settingsfile]}\n"
    assert validate_contract(load(text, source="c"))["host"]["extra_args"] == [
        "--verbose",
        "--toolset-note",
        "-tx",
        "--settingsfile",
    ]


def test_explicit_overrides_are_kept() -> None:
    text = MINIMAL.replace(
        "budget: {max_trials: 8}",
        "budget: {max_trials: 2, per_attempt_tokens: 10, model_token_cap: 15}\n"
        "host: {name: pi, tools: [read], model: m, thinking: high}\n"
        "search: {policy: fork, fork: {preset: paper, width: 3}, optimizer: {command: [opt, run]}}",
    )
    contract = validate_contract(load(text, source="c"))
    assert contract["budget"]["model_token_cap"] == 15
    assert contract["host"]["tools"] == ["read"]
    assert contract["search"]["fork"] == {
        "preset": "paper",
        "starts": 4,
        "width": 3,
        "fanout_at": [0.33, 0.66],
        "branch_fraction": 0.06,
        "trunk_until": None,
    }
    assert validate_contract(load(MINIMAL + "host: {name: none}\n", source="c"))["host"]["tools"] == []
    assert validate_contract(load(MINIMAL + "search:\n", source="c"))["search"]["policy"] == "serial"


def test_missing_setting_refuses_init_before_any_ledger_exists(
    capsys: pytest.CaptureFixture[str], toy_repo: Path, ws: Path, tmp_path: Path
) -> None:
    path = write_contract(tmp_path, MINIMAL.replace("budget: {max_trials: 8}\n", "budget: {}\n"))
    code, payload = _init(capsys, ws, path, toy_repo)
    assert (code, payload["error"]["code"]) == (4, "contract_invalid")
    assert payload["error"]["details"] == {
        "field": "budget.max_trials",
        "problem": "required unless budget.model_token_cap is given",
    }
    assert not ws.exists()
    paired = EXPANDED.replace("  reserved_confirmation_minutes: 30\n", "")
    code, payload = _init(capsys, ws, write_contract(tmp_path, paired, "p.yaml"), toy_repo)
    assert (code, payload["error"]["details"]["field"]) == (4, "budget.reserved_confirmation_minutes")
    assert not ws.exists()


def test_a_yaml_error_and_an_unreadable_contract_refuse_init(
    capsys: pytest.CaptureFixture[str], toy_repo: Path, ws: Path, tmp_path: Path
) -> None:
    code, payload = _init(capsys, ws, write_contract(tmp_path, "a: [1\n"), toy_repo)
    assert (code, payload["error"]["code"]) == (4, "yaml_error")
    code, payload = _init(capsys, ws, tmp_path / "absent.yaml", toy_repo)
    assert (code, payload["error"]["code"]) == (4, "contract_invalid")


def test_workspace_inside_the_target_refuses_init(
    capsys: pytest.CaptureFixture[str], toy_repo: Path, tmp_path: Path
) -> None:
    code, payload = _init(capsys, toy_repo / "ws", write_contract(tmp_path, MINIMAL), toy_repo)
    assert (code, payload["error"]["code"]) == (3, "workspace_inside_target")
    assert not (toy_repo / "ws").exists()


def test_init_is_idempotent_on_retry_and_records_one_frozen_contract(
    capsys: pytest.CaptureFixture[str], toy_repo: Path, ws: Path, tmp_path: Path
) -> None:
    path = write_contract(tmp_path, MINIMAL)
    first = _init(capsys, ws, path, toy_repo, "--campaign-id", "bundle-size-x")
    second = _init(capsys, ws, path, toy_repo, "--campaign-id", "bundle-size-x")
    assert first == second
    assert first[0] == 0
    events = _events(ws, "bundle-size-x")
    assert [event["type"] for event in events].count("contract_frozen") == 1
    assert [event["type"] for event in events].count("evaluation_requested") == 1
    assert len(events) == 8


def test_a_retry_after_a_crash_completes_the_freeze(
    capsys: pytest.CaptureFixture[str],
    toy_repo: Path,
    ws: Path,
    tmp_path: Path,
    crash_at: Callable[[str], list[str]],
) -> None:
    path = write_contract(tmp_path, MINIMAL)
    crash_at("after_append:campaign_initialized")
    with pytest.raises(SimulatedCrash):
        _init(capsys, ws, path, toy_repo, "--campaign-id", "c-1", "--no-baseline")
    capsys.readouterr()
    assert [event["type"] for event in _events(ws, "c-1")] == ["campaign_initialized"]
    crash_at("never")
    code, payload = _init(capsys, ws, path, toy_repo, "--campaign-id", "c-1", "--no-baseline")
    assert code == 0, payload
    assert [event["type"] for event in _events(ws, "c-1")] == [
        "campaign_initialized",
        "contract_frozen",
        "segment_opened",
    ]


def test_a_different_contract_under_the_same_campaign_id_is_refused(
    capsys: pytest.CaptureFixture[str], toy_repo: Path, ws: Path, tmp_path: Path
) -> None:
    assert _init(capsys, ws, write_contract(tmp_path, MINIMAL), toy_repo, "--campaign-id", "c-1")[0] == 0
    other = write_contract(tmp_path, MINIMAL.replace("max_trials: 8", "max_trials: 9"), "other.yaml")
    code, payload = _init(capsys, ws, other, toy_repo, "--campaign-id", "c-1")
    assert (code, payload["error"]["code"]) == (4, "immutable_conflict")
    code, payload = _init(capsys, ws, other, toy_repo, "--campaign-id", "Bad Id")
    assert (code, payload["error"]["details"]["field"]) == (4, "--campaign-id")


def test_operator_checkout_untouched(
    capsys: pytest.CaptureFixture[str], toy_repo: Path, ws: Path, tmp_path: Path
) -> None:
    (toy_repo / "src/value.txt").write_text("local edit\n", encoding="utf-8")
    status = git(toy_repo, "status", "--porcelain")
    code, payload = _init(capsys, ws, write_contract(tmp_path, MINIMAL), toy_repo / "src")
    assert code == 0, payload
    assert payload["operator_checkout_dirty"] is True
    assert payload["base_commit"] == git(toy_repo, "rev-parse", "HEAD")
    assert (toy_repo / "src/value.txt").read_text(encoding="utf-8") == "local edit\n"
    assert git(toy_repo, "status", "--porcelain") == status


def test_an_explicit_base_and_a_bad_base(
    capsys: pytest.CaptureFixture[str], toy_repo: Path, ws: Path, tmp_path: Path
) -> None:
    base = git(toy_repo, "rev-parse", "HEAD")
    git(toy_repo, "commit", "-q", "--allow-empty", "-m", "later")
    code, payload = _init(capsys, ws, write_contract(tmp_path, MINIMAL + "base: main~1\n"), toy_repo)
    assert (code, payload["base_commit"]) == (0, base)
    code, payload = _init(capsys, ws, write_contract(tmp_path, MINIMAL + "base: nowhere\n", "b.yaml"), toy_repo)
    assert (code, payload["error"]["details"]["field"]) == (4, "base")


def test_a_missing_profile_refuses_init(
    capsys: pytest.CaptureFixture[str], toy_repo: Path, ws: Path, tmp_path: Path
) -> None:
    path = write_contract(tmp_path, MINIMAL.replace("bundle-bytes-v1", "absent-v1"))
    code, payload = _init(capsys, ws, path, toy_repo)
    assert (code, payload["error"]["code"]) == (4, "profile_missing")


def _profile(text: str = TOY_PROFILE, name: str = "toy-v1") -> dict[str, Any]:
    return {
        "document": validate_profile(load(text, source="p"), mutable_paths=["src/"], name=name),
        "blob": "b",
        "sha256": "s",
    }


def _resolve(toy_repo: Path, contract_text: str, profile: dict[str, Any] | None = None, overlay: Any = None) -> dict:
    contract = validate_contract(load(contract_text, source="c"))
    base = git(toy_repo, "rev-parse", "HEAD")
    overlay = {"schema_version": 1} if overlay is None else overlay
    return resolve(
        contract, toy_repo, base, profile or _profile(), overlay, {"name": contract["host"]["name"], "version": None}
    )


TOY_CONTRACT = MINIMAL.replace("bundle-bytes-v1", "toy-v1")


@pytest.mark.parametrize(
    ("evaluation", "field"),
    [
        ("{profile: toy-v1, mode: paired-latency}", "evaluation.mode"),
        ("{profile: toy-v1, metric: ms}", "evaluation.metric"),
        ("{profile: toy-v1, direction: higher}", "evaluation.direction"),
        ("{profile: toy-v1, minimum_gain: 0}", None),
        ("{profile: toy-v1, search_workload: other}", "evaluation.search_workload"),
        ("{profile: toy-v1, final_workload: other}", "evaluation.final_workload"),
    ],
)
def test_the_contract_must_agree_with_the_profile(toy_repo: Path, evaluation: str, field: str | None) -> None:
    text = TOY_CONTRACT.replace("{profile: toy-v1}", evaluation)
    if field is None:
        assert _resolve(toy_repo, text)["evaluation"]["minimum_gain"] == 0
        return
    with pytest.raises(ConfigError) as raised:
        _resolve(toy_repo, text)
    assert (raised.value.code, raised.value.details["field"]) == ("contract_invalid", field)


def test_the_minimum_gain_may_only_be_raised(toy_repo: Path) -> None:
    profile = _profile(LATENCY_PROFILE, "api-latency-v1")
    text = EXPANDED.replace("minimum_gain_ms: 1.0", "minimum_gain_ms: 0.5")
    with pytest.raises(ConfigError) as raised:
        _resolve(toy_repo, text, profile)
    assert raised.value.details["field"] == "evaluation.minimum_gain"
    assert (
        _resolve(toy_repo, EXPANDED.replace("minimum_gain_ms: 1.0", "minimum_gain_ms: 2"), profile)["evaluation"][
            "minimum_gain"
        ]
        == 2
    )


def test_paired_mode_needs_a_confirmation_workload_and_null_final_means_none(toy_repo: Path) -> None:
    profile = copy.deepcopy(_profile(LATENCY_PROFILE, "api-latency-v1"))
    del profile["document"]["workloads"]["confirmation"]
    text = EXPANDED.replace("  confirmation_workload: reserved-trace\n", "")
    with pytest.raises(ConfigError) as raised:
        _resolve(toy_repo, text, profile)
    assert raised.value.details["field"] == "evaluation.confirmation_workload"
    resolved = _resolve(
        toy_repo,
        EXPANDED.replace("final_workload: sealed-trace", "final_workload: null"),
        _profile(LATENCY_PROFILE, "api-latency-v1"),
    )
    assert resolved["evaluation"]["final_workload"] is None


def test_required_checks_must_exist_in_the_profile(toy_repo: Path) -> None:
    with pytest.raises(ConfigError) as raised:
        _resolve(toy_repo, TOY_CONTRACT + "required_checks: [absent]\n")
    assert raised.value.details["field"] == "required_checks"
    assert _resolve(toy_repo, TOY_CONTRACT + "required_checks: []\n")["required_checks"] == []


@pytest.mark.parametrize(
    ("search", "field"),
    [
        ("{policy: optimizer, optimizer: {params_file: src/p.json}}", "search.optimizer.space"),
        ("{policy: optimizer, optimizer: {space: {x: {type: int}}}}", "search.optimizer.params_file"),
        (
            "{policy: optimizer, optimizer: {space: {x: {type: int}}, params_file: p.json}}",
            "search.optimizer.params_file",
        ),
        ("{policy: optimizer, optimizer: {space: {x: {type: int}}, params_file: src/p.json}}", None),
    ],
)
def test_the_optimizer_policy_needs_a_space_and_a_params_file_in_scope(
    toy_repo: Path, search: str, field: str | None
) -> None:
    text = TOY_CONTRACT + f"search: {search}\n"
    if field is None:
        assert _resolve(toy_repo, text)["search"]["optimizer"]["params_file"] == "src/p.json"
        return
    with pytest.raises(ConfigError) as raised:
        _resolve(toy_repo, text)
    assert raised.value.details["field"] == field


def test_the_command_backend_gets_a_result_grace(toy_repo: Path) -> None:
    profile = _profile(TOY_PROFILE + "backend: {kind: command, submit: [s], status: [t]}\n")
    assert _resolve(toy_repo, TOY_CONTRACT, profile)["search"]["round"]["result_grace_minutes"] == 60


def test_an_overlay_narrows_search_defaults_and_tools(toy_repo: Path) -> None:
    overlay = {
        "schema_version": 1,
        "search_defaults": {"reset_after_rejections": 2},
        "tools": {"claude": ["Read"], "pi": ["read"]},
    }
    resolved = _resolve(toy_repo, TOY_CONTRACT, overlay=overlay)
    assert resolved["search"]["reset_after_rejections"] == 2
    assert resolved["host"]["tools"] == ["Read"]
    assert resolved["resolution"]["overlay"]["revision"] == overlay_revision(overlay) != "rev-0"
    assert overlay_revision({"schema_version": 1}) == "rev-0"


@pytest.mark.parametrize(
    "overlay",
    [
        {"search_defaults": {"reset_after_rejections": 4}},
        {"search_defaults": {"max_submissions_per_attempt": 1}},
        {"search_defaults": {"reset_after_rejections": 0}},
        {"tools": {"claude": ["WebFetch"]}},
    ],
)
def test_an_overlay_cannot_widen(toy_repo: Path, overlay: dict[str, Any]) -> None:
    with pytest.raises(ConfigError) as raised:
        _resolve(toy_repo, TOY_CONTRACT, overlay={"schema_version": 1, **overlay})
    assert raised.value.code == "overlay_invalid"


def test_load_contract_reads_and_validates(tmp_path: Path) -> None:
    assert contract_module.load_contract(write_contract(tmp_path, MINIMAL))["task_id"] == "bundle-size"


def test_status_lists_campaigns_and_reflects_the_frozen_contract(
    capsys: pytest.CaptureFixture[str], toy_repo: Path, ws: Path, tmp_path: Path
) -> None:
    code, payload = run_cli(capsys, ["--workspace", str(ws), "status"])
    assert (code, payload["campaigns"]) == (0, [])
    _init(capsys, ws, write_contract(tmp_path, MINIMAL), toy_repo, "--campaign-id", "c-1", "--no-baseline")
    (ws / "campaigns" / "empty").mkdir()
    code, payload = run_cli(capsys, ["--workspace", str(ws), "status"])
    assert payload["campaigns"] == [{"campaign": "c-1", "status": "baselining"}]
    code, payload = run_cli(capsys, ["--workspace", str(ws), "status", "--campaign", "c-1"])
    assert code == 0, payload
    assert (payload["status"], payload["segment"], payload["leader"]) == ("baselining", "seg-1", None)
    assert payload["contract"]["task_id"] == "bundle-size"
    assert payload["contract"]["profile"] == "bundle-bytes-v1"
    assert payload["contract"]["policy"] == "serial"
    assert payload["contract"]["budget"]["model_token_cap"] == 1600000
    assert payload["budget"]["remaining"]["tokens"] == 1600000
    assert payload["budget"]["remaining"]["trials"] == 8
    assert (payload["attempts_live"], payload["evaluations_pending"]) == ([], [])


def test_status_refuses_a_resolved_file_that_differs_from_the_ledger(
    capsys: pytest.CaptureFixture[str], toy_repo: Path, ws: Path, tmp_path: Path
) -> None:
    _init(capsys, ws, write_contract(tmp_path, MINIMAL), toy_repo, "--campaign-id", "c-1")
    resolved = ws / "campaigns/c-1/resolved.json"
    resolved.chmod(0o600)
    resolved.write_bytes(resolved.read_bytes().replace(b'"max_trials":8', b'"max_trials":80'))
    code, payload = run_cli(capsys, ["--workspace", str(ws), "status", "--campaign", "c-1"])
    assert (code, payload["error"]["code"]) == (4, "immutable_conflict")


def test_status_before_the_freeze_has_no_contract(capsys: pytest.CaptureFixture[str], ws: Path, clock: Any) -> None:
    (ws / "campaigns" / "c-2").mkdir(parents=True)
    ledger = Ledger(ws / "campaigns/c-2/events.jsonl", "c-2", now=clock)
    with ledger.transaction("operator", timeout=1) as transaction:
        transaction.append("campaign_resumed", {})
    code, payload = run_cli(capsys, ["--workspace", str(ws), "status", "--campaign", "c-2"])
    assert code == 0, payload
    assert (payload["contract"], payload["budget"]["remaining"]) == (None, None)


def test_status_inside_an_attempt_shows_the_worker_view(
    capsys: pytest.CaptureFixture[str], toy_repo: Path, ws: Path, tmp_path: Path
) -> None:
    from autoresearch_authority import format_token, mint_token

    _init(capsys, ws, write_contract(tmp_path, MINIMAL), toy_repo, "--campaign-id", "c-1")
    nonce, digest = mint_token()
    data = {
        "branch": "b01",
        "dispatch_key": "d1",
        "host": "h",
        "mode": "headless",
        "packet": "fresh",
        "parent_commit": "p",
        "worktree": "w",
        "token_sha256": digest,
        "session_id": "s",
        "reservation": {"tokens": 200000, "seconds": 1800},
    }
    with Ledger(ws / "campaigns/c-1/events.jsonl", "c-1").transaction("supervisor", timeout=1) as transaction:
        transaction.append("attempt_reserved", data, key="d1", job="job-0001", attempt="att-0001", round="trunk")
    env = {
        "AUTORESEARCH_WORKSPACE": str(ws),
        "AUTORESEARCH_CAMPAIGN": "c-1",
        "AUTORESEARCH_ATTEMPT": format_token("att-0001", nonce),
    }
    code, payload = run_cli(capsys, ["status"], env)
    assert code == 0, payload
    assert payload["attempt"] == "att-0001"
    assert (payload["branch"], payload["parent_commit"], payload["question"]) == ("b01", "p", None)
    assert payload["budget"] == {"attempt_tokens": 200000, "deadline_seconds": None}
    assert payload["submissions"] == []

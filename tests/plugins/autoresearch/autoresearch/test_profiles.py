"""Repository profiles read at the base commit, their schema, workload digests and retro profiles."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest
from autoresearch_errors import ConfigError, ExternalError
from autoresearch_files import sha256_bytes
from autoresearch_profiles import (
    covers,
    load_retro_profile,
    path_allowed,
    read_profile,
    resolve_workloads,
    validate_profile,
)
from autoresearch_workspace import Layout
from autoresearch_yaml import load

from .conftest import LATENCY_PROFILE, TOY_PROFILE, git


def _base(repo: Path) -> str:
    return git(repo, "rev-parse", "HEAD")


def test_the_profile_is_read_from_the_base_commit_not_the_working_tree_or_a_candidate(toy_repo: Path) -> None:
    base = _base(toy_repo)
    path = toy_repo / ".autoresearch/profiles/toy-v1.yaml"
    path.write_text(TOY_PROFILE.replace("direction: lower", "direction: higher"), encoding="utf-8")
    git(toy_repo, "switch", "-q", "-c", "candidate")
    git(toy_repo, "commit", "-q", "-am", "candidate edits the evaluator")
    (toy_repo / ".autoresearch/profiles/new-v1.yaml").write_text(TOY_PROFILE, encoding="utf-8")

    source = read_profile(toy_repo, base, "toy-v1")
    assert source.document["metric"]["direction"] == "lower"
    assert source.sha256 == sha256_bytes(TOY_PROFILE.encode())
    assert source.blob == git(toy_repo, "rev-parse", f"{base}:.autoresearch/profiles/toy-v1.yaml")
    assert read_profile(toy_repo, "HEAD", "toy-v1").document["metric"]["direction"] == "higher"
    with pytest.raises(ConfigError) as raised:
        read_profile(toy_repo, base, "new-v1")
    assert raised.value.code == "profile_missing"


@pytest.mark.parametrize("name", ["../x", "a/b", "", ".hidden"])
def test_a_profile_name_that_is_not_a_file_stem_is_refused(toy_repo: Path, name: str) -> None:
    with pytest.raises(ConfigError) as raised:
        read_profile(toy_repo, _base(toy_repo), name)
    assert raised.value.code == "profile_missing"


def test_a_bad_base_is_a_git_failure(toy_repo: Path) -> None:
    with pytest.raises(ExternalError) as raised:
        read_profile(toy_repo, "0" * 40, "toy-v1")
    assert raised.value.code == "git_failed"


def test_defaults_are_filled() -> None:
    profile = validate_profile(load(TOY_PROFILE, source="p"), mutable_paths=["src/"], name="toy-v1")
    assert profile["checks"][0]["timeout_seconds"] == 30
    assert profile["entry"]["env"] == []
    assert profile["metric"]["minimum_gain"] == 0
    assert profile["tie_policy"] == {"candidate_order": "submission_sequence"}
    assert profile["determinism"] == {"baseline_repeats": 1}
    assert profile["backend"]["kind"] == "local"
    assert profile["measurement"] is None
    bare = {
        "name": "b",
        "mode": "deterministic",
        "entry": {"command": "make score"},
        "metric": {"name": "m", "direction": "higher"},
    }
    filled = validate_profile(bare, mutable_paths=[])
    assert filled["entry"]["timeout_seconds"] == 600
    assert filled["metric"]["json_path"] == "metrics.m"
    assert filled["workloads"] == {}


def test_the_latency_example_validates() -> None:
    profile = validate_profile(load(LATENCY_PROFILE, source="p"), mutable_paths=["src/"], name="api-latency-v1")
    assert profile["measurement"]["bootstrap"] == {"resamples": 2000, "confidence": 0.95, "seed": 1}
    assert profile["workloads"]["final"]["name"] == "sealed-trace"


def _toy() -> dict[str, Any]:
    return load(TOY_PROFILE, source="p")


def _latency() -> dict[str, Any]:
    return load(LATENCY_PROFILE, source="p")


def _set(document: dict[str, Any], dotted: str, value: Any) -> dict[str, Any]:
    document = copy.deepcopy(document)
    *parents, last = dotted.split(".")
    target = document
    for name in parents:
        target = target[name]
    if value is KeyError:
        del target[last]
    else:
        target[last] = value
    return document


@pytest.mark.parametrize(
    ("document", "field", "problem"),
    [
        (_set(_toy(), "name", "other"), "name", "'other' differs from the file name 'toy-v1'"),
        (_set(_toy(), "mode", "fast"), "mode", "must be one of deterministic, paired-latency"),
        (_set(_toy(), "schema_version", 2), "schema_version", "must be one of 1"),
        (_set(_toy(), "extra", 1), "extra", "unknown key"),
        (
            _set(_toy(), "entry.command", []),
            "entry.command",
            "must be an argv list of strings or a non-empty command string",
        ),
        (_set(_toy(), "entry.timeout_seconds", 0), "entry.timeout_seconds", "must be above 0"),
        (_set(_toy(), "metric", KeyError), "metric", "required"),
        (_set(_toy(), "metric.direction", "up"), "metric.direction", "must be one of lower, higher"),
        (_set(_toy(), "metric.minimum_gain", -1), "metric.minimum_gain", "must be at least 0"),
        (
            _set(_toy(), "checks", [{"name": "a", "command": "x"}, {"name": "a", "command": "y"}]),
            "checks",
            "duplicate name 'a'",
        ),
        (
            _set(_toy(), "checks", [{"name": "a", "command": 3}]),
            "checks[0].command",
            "must be an argv list of strings or a non-empty command string",
        ),
        (
            _set(_toy(), "tie_policy", {"candidate_order": "random"}),
            "tie_policy.candidate_order",
            "must be one of submission_sequence",
        ),
        (
            _set(_toy(), "harness_paths", ["../up"]),
            "harness_paths[0]",
            "'../up' must be relative to the repository root, without '..'",
        ),
        (_set(_toy(), "workloads.search", {"name": "x"}), "workloads.search.path", "required"),
        (_set(_toy(), "measurement", {"pairs": 1}), "measurement", "is refused in deterministic mode"),
        (
            _set(_toy(), "backend", {"kind": "command", "status": ["s"]}),
            "backend.submit",
            "required for the command backend",
        ),
        (_set(_toy(), "entry", "x"), "entry", "must be a mapping"),
        (_set(_toy(), "harness_paths", "x"), "harness_paths", "must be a list of non-empty strings"),
        (_set(_latency(), "measurement", KeyError), "measurement", "required in paired-latency mode"),
        (
            _set(_latency(), "measurement.quantile.method", "linear"),
            "measurement.quantile.method",
            "must be one of nearest_rank",
        ),
        (_set(_latency(), "measurement.pairs", True), "measurement.pairs", "must be an integer"),
        (
            _set(_latency(), "measurement.offered_load_rps", "fast"),
            "measurement.offered_load_rps",
            "must be a finite number",
        ),
    ],
)
def test_schema_errors_are_profile_invalid(document: dict[str, Any], field: str, problem: str) -> None:
    with pytest.raises(ConfigError) as raised:
        validate_profile(document, mutable_paths=["src/"], name=document.get("name") if field != "name" else "toy-v1")
    assert (raised.value.code, raised.value.details) == ("profile_invalid", {"field": field, "problem": problem})
    assert str(raised.value) == f"{field}: {problem}"


def test_a_document_that_is_not_a_mapping_is_refused() -> None:
    with pytest.raises(ConfigError) as raised:
        validate_profile([], mutable_paths=[])
    assert raised.value.details == {"field": "document", "problem": "must be a mapping"}


def test_a_command_backend_with_submit_and_status_validates() -> None:
    profile = validate_profile(
        _set(_toy(), "backend", {"kind": "command", "submit": ["s"], "status": ["t"]}), mutable_paths=[]
    )
    assert profile["backend"]["poll_interval_seconds"] == 60


@pytest.mark.parametrize(
    ("pattern", "protected"),
    [
        (".autoresearch/", ".autoresearch/"),
        ("*", ".gitmodules"),
        (".gitmodules", ".gitmodules"),
        (".autoresearch/bench.py", ".autoresearch/"),
        ("bench/", "bench/data/"),
    ],
)
def test_mutable_paths_over_a_protected_path_are_refused(pattern: str, protected: str) -> None:
    document = _set(_toy(), "harness_paths", ["bench/data/"])
    assert covers(pattern, protected)
    with pytest.raises(ConfigError) as raised:
        validate_profile(document, mutable_paths=["src/", pattern])
    assert raised.value.code == "contract_invalid"
    assert raised.value.details["field"] == "mutable_paths"


def test_disjoint_patterns_are_allowed() -> None:
    assert not covers("src/", ".autoresearch/")
    assert not covers("src/*.py", ".gitmodules")
    assert not covers("README.md", ".autoresearch/")


def test_path_allowed_follows_section_6_4() -> None:
    patterns = ["src/", "docs/*.md", "setup.cfg"]
    assert path_allowed("src/a/b.py", patterns)
    assert path_allowed("docs/x/y.md", patterns)
    assert path_allowed("setup.cfg", patterns)
    assert not path_allowed("setup.cfg.bak", patterns)
    assert not path_allowed("docs/x.txt", patterns)


def test_workloads_are_digested_at_base_or_from_outside(toy_repo: Path, tmp_path: Path) -> None:
    external = tmp_path / "sealed.jsonl"
    external.write_bytes(b"sealed\n")
    (toy_repo / "traces/dev.jsonl").write_text("uncommitted\n", encoding="utf-8")
    profile = {
        "workloads": {
            "search": {"name": "dev", "path": "traces/dev.jsonl"},
            "final": {"name": "s", "path": str(external)},
        }
    }
    base = _base(toy_repo)
    assert resolve_workloads(profile, toy_repo, base) == {
        "dev": {
            "sha256": sha256_bytes(b'{"request": 1}\n'),
            "source": "base",
            "path": "traces/dev.jsonl",
            "blob": git(toy_repo, "rev-parse", f"{base}:traces/dev.jsonl"),
        },
        "s": {"sha256": sha256_bytes(b"sealed\n"), "source": "external", "path": str(external), "blob": None},
    }


@pytest.mark.parametrize("path", ["traces/none.jsonl", "/nonexistent/autoresearch/w.jsonl"])
def test_a_missing_workload_is_profile_invalid(toy_repo: Path, path: str) -> None:
    with pytest.raises(ConfigError) as raised:
        resolve_workloads({"workloads": {"search": {"name": "w", "path": path}}}, toy_repo, _base(toy_repo))
    assert raised.value.code == "profile_invalid"


RETRO = """\
schema_version: 1
name: ranking-quality
scope:
  task_family: [ranker-]
  evaluation_profile: ranker-ndcg-v1
  repo: /abs/path/to/target/repo
host: {name: claude, max_turns: 30, timeout_minutes: 20}
task_set:
  discovery:
    - {contract: CONTRACTS/ranker-a.yaml, seed: 1}
  confirmation:
    - {contract: CONTRACTS/ranker-b.yaml, seed: 1, incumbent_succeeds: true}
    - {contract: CONTRACTS/ranker-c.yaml, seed: 2}
primary_outcome: cost
tolerances:
  quality_min_gain: 0.02
  quality_max_loss: 0.0
  cost_min_saving: 0.15
  cost_max_increase: 0.10
  time_max_increase: 0.25
allowance:
  review_tokens: 200000
  experiment_trials: 16
  canary_campaigns: 4
canary: {size: 2, expiry_days: 30}
cadence: {min_interval_hours: 168, min_new_campaigns: 1}
editable: [prompt, handoff, search_defaults, tools]
"""


def _retro_workspace(tmp_path: Path, text: str = RETRO) -> Layout:
    contracts = tmp_path / "contracts"
    contracts.mkdir()
    for name in ("a", "b", "c"):
        body = (
            f"task_id: ranker-{name}\nobjective: o\nmutable_paths: [src/]\n"
            "evaluation: {profile: ranker-ndcg-v1}\nbudget: {max_trials: 2}\n"
        )
        (contracts / f"ranker-{name}.yaml").write_text(body, encoding="utf-8")
    (contracts / "other.yaml").write_text("task_id: other\nevaluation: {profile: ranker-ndcg-v1}\n", encoding="utf-8")
    (contracts / "noeval.yaml").write_text("task_id: ranker-n\n", encoding="utf-8")
    (contracts / "wrong.yaml").write_text("task_id: ranker-w\nevaluation: {profile: x}\n", encoding="utf-8")
    layout = Layout(tmp_path / "ws")
    layout.retro_profile("ranking-quality").parent.mkdir(parents=True)
    layout.retro_profile("ranking-quality").write_text(text.replace("CONTRACTS", str(contracts)), encoding="utf-8")
    return layout


def test_the_design_s_retro_profile_validates(tmp_path: Path) -> None:
    profile = load_retro_profile(_retro_workspace(tmp_path), "ranking-quality")
    assert profile["canary"] == {"size": 2, "expiry_days": 30}
    assert [task["incumbent_succeeds"] for task in profile["task_set"]["confirmation"]] == [True, False]


@pytest.mark.parametrize(
    ("old", "new", "field"),
    [
        ("seed: 1, incumbent_succeeds: true", "seed: 1", "task_set.confirmation"),
        ("ranker-b.yaml, seed: 1", "ranker-a.yaml, seed: 1", "task_set"),
        ("ranker-c.yaml", "wrong.yaml", "task_set.confirmation[1].contract"),
        ("ranker-c.yaml", "other.yaml", "task_set.confirmation[1].contract"),
        ("ranker-c.yaml", "missing.yaml", "task_set.confirmation[1].contract"),
        ("ranker-c.yaml", "noeval.yaml", "task_set.confirmation[1].contract"),
        ("canary: {size: 2", "canary: {size: 5", "canary.size"),
        ("review_tokens: 200000", "review_tokens: 0", "allowance.review_tokens"),
        ("editable: [prompt,", "editable: [thresholds,", "editable"),
        ("name: ranking-quality", "name: other", "name"),
        ("host: {name: claude", "host: {name: robot", "host.name"),
        ("primary_outcome: cost", "primary_outcome: speed", "primary_outcome"),
    ],
)
def test_retro_profile_rules(tmp_path: Path, old: str, new: str, field: str) -> None:
    assert old in RETRO
    with pytest.raises(ConfigError) as raised:
        load_retro_profile(_retro_workspace(tmp_path, RETRO.replace(old, new)), "ranking-quality")
    assert raised.value.code == "retro_profile_invalid"
    assert raised.value.details["field"] == field


def test_a_missing_retro_profile_is_refused(tmp_path: Path) -> None:
    for name in ("absent", "../x"):
        with pytest.raises(ConfigError) as raised:
            load_retro_profile(Layout(tmp_path), name)
        assert raised.value.code == "retro_profile_invalid"


def test_harness_directories_get_their_slash_and_files_stay_exact() -> None:
    document = _set(_toy(), "harness_paths", ["bench", "bench.cfg", "data/*.bin", "tools/"])
    asked: list[str] = []

    def is_directory(path: str) -> bool:
        asked.append(path)
        return path == "bench"

    profile = validate_profile(document, mutable_paths=["src/"], is_directory=is_directory)
    assert profile["harness_paths"] == ["bench/", "bench.cfg", "data/*.bin", "tools/"]
    assert asked == ["bench", "bench.cfg"]  # a glob or an entry with its slash is taken as written
    assert validate_profile(document, mutable_paths=["src/"])["harness_paths"][0] == "bench"

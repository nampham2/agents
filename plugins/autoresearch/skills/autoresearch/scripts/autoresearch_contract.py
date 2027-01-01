"""The experiment contract (section 4.5): schema, defaults, symbolic resolution and the freeze at init.

`validate_contract` checks the operator's document and fills every default that does not depend on
the profile; `resolve` merges the profile read at the base commit, applies the overlay and records
every digest; `init_campaign` writes `contract.yaml` and `resolved.json` once and appends
`campaign_initialized`, `contract_frozen` and `segment_opened` under the ledger lock.
"""

import copy
import os
import platform
import sys
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from autoresearch_errors import ConfigError, ExternalError
from autoresearch_files import DIRECTORY_MODE, canonical_json, sha256_bytes, write_once
from autoresearch_profiles import (
    MODES,
    check_command,
    check_relative,
    path_allowed,
    protected_paths,
    read_profile,
    resolve_workloads,
    validate_profile,
)
from autoresearch_schema import Field, apply, fail
from autoresearch_state import register
from autoresearch_workspace import Layout, allocate_campaign_id, refuse_inside_target
from autoresearch_yaml import load_bytes

if TYPE_CHECKING:
    import argparse

    from autoresearch_cli import Context

CODE = "contract_invalid"
INHERIT = ("profile",)  # final_workload absent: take the profile's (an explicit null means none)
FIRST_SEGMENT = "seg-1"
REV0 = {"schema_version": 1}
POLICIES = ("serial", "fresh-starts", "fork", "optimizer")
FORK_PRESETS: dict[str, dict[str, Any]] = {
    "paper": {"starts": 4, "width": 4, "fanout_at": [0.33, 0.66], "branch_fraction": 0.06, "trunk_until": None},
    "local-pilot": {"starts": 1, "width": 2, "fanout_at": [0.5], "branch_fraction": 0.1, "trunk_until": 0.5},
}
GRACE_MINUTES = {"local": 0, "command": 60}
SEARCH_DEFAULT_KEYS = ("max_consecutive_branch_failures", "reset_after_rejections")
DEFAULT_PER_ATTEMPT_TOKENS = 200000

CONTRACT = {
    "schema_version": Field("int", 2, choices=(2,)),
    "task_id": Field("str"),
    "objective": Field("str"),
    "mutable_paths": Field("strs"),
    "allow_symlinks": Field("bool", False),
    "allow_mode_changes": Field("bool", True),
    "required_checks": Field("strs", None),
    "evaluation": Field("map"),
    "base": Field("str", None),
    "budget": Field("map"),
    "search": Field("map", {}),
    "host": Field("map", {}),
    "retro_profile": Field("str", None, nullable=True),
}
EVALUATION = {
    "profile": Field("str"),
    "mode": Field("str", None, choices=MODES),
    "metric": Field("str", None),
    "direction": Field("str", None, choices=("lower", "higher")),
    "minimum_gain": Field("number", None, minimum=0),
    "minimum_gain_ms": Field("number", None, minimum=0),
    "search_workload": Field("str", None),
    "confirmation_workload": Field("str", None),
    "final_workload": Field("str", INHERIT, nullable=True),
}
POSITIVE_MINUTES = Field("number", None, minimum=0, exclusive=True)
BUDGET = {
    "max_trials": Field("int", None, minimum=1),
    "per_attempt_tokens": Field("int", DEFAULT_PER_ATTEMPT_TOKENS, minimum=1),
    "model_token_cap": Field("int", None, minimum=1),
    "deadline_minutes": POSITIVE_MINUTES,
    "evaluator_compute_minutes": POSITIVE_MINUTES,
    "reserved_confirmation_minutes": Field("number", None, minimum=0),
    "maximum_active_workers": Field("int", 1, minimum=1),
    "maximum_active_timing_runs": Field("int", 1, minimum=1),
    "max_outstanding_evaluations": Field("int", 4, minimum=1),
}
SEARCH = {
    "policy": Field("str", "serial", choices=POLICIES),
    "max_consecutive_branch_failures": Field("int", 3, minimum=1),
    "max_submissions_per_attempt": Field("int", 1, minimum=1),
    "reset_after_rejections": Field("int", 3, minimum=1),
    "fresh_starts": Field("map", {}),
    "fork": Field("map", {}),
    "round": Field("map", {}),
    "optimizer": Field("map", {}),
}
FRESH = {"width": Field("int", 4, minimum=1)}
FORK = {
    "preset": Field("str", "local-pilot", choices=tuple(FORK_PRESETS)),
    "starts": Field("int", None, minimum=1),
    "width": Field("int", None, minimum=1),
    "fanout_at": Field("list", None),
    "branch_fraction": Field("number", None, minimum=0, exclusive=True),
    "trunk_until": Field("number", None, minimum=0),
}
ROUND = {"result_grace_minutes": Field("number", None, minimum=0)}
OPTIMIZER = {
    "command": Field("any", "builtin:random"),
    "space": Field("map", None),
    "params_file": Field("str", None),
    "worker": Field("bool", False),
    "seed": Field("int", 0),
}
HOST = {
    "name": Field("str", None),
    "model": Field("str", None, nullable=True),
    "thinking": Field("str", None, nullable=True),
    "permission": Field("str", "allowlist", choices=("allowlist", "bypass")),
    "tools": Field("strs", None),
    "max_turns": Field("int", 50, minimum=1),
    "timeout_minutes": Field("number", 30, minimum=0, exclusive=True),
    "kill_grace_seconds": Field("number", 5, minimum=0),
    "git_identity": Field("map", {}),
    "plugin_dir": Field("str", None, nullable=True),
    "skill_path": Field("str", None, nullable=True),
    "persist_session": Field("bool", True),
    "extra_args": Field("strs", []),
}
IDENTITY = {"name": Field("str", "autoresearch-worker"), "email": Field("str", "autoresearch@localhost")}


def _evaluation(raw: Any) -> dict[str, Any]:
    evaluation = apply(raw, EVALUATION, code=CODE, path="evaluation.")
    alias = evaluation.pop("minimum_gain_ms")
    if alias is not None and evaluation["minimum_gain"] is not None:
        fail(CODE, "evaluation.minimum_gain_ms", "is an alias of evaluation.minimum_gain; give one")
    if alias is not None:
        evaluation["minimum_gain"] = alias
    return evaluation


def _budget(raw: Any) -> dict[str, Any]:
    budget = apply(raw, BUDGET, code=CODE, path="budget.")
    if budget["max_trials"] is None and budget["model_token_cap"] is None:
        fail(CODE, "budget.max_trials", "required unless budget.model_token_cap is given")
    if budget["model_token_cap"] is None:
        budget["model_token_cap"] = budget["per_attempt_tokens"] * budget["max_trials"]
    compute, reserve = budget["evaluator_compute_minutes"], budget["reserved_confirmation_minutes"]
    if compute is not None and reserve is not None and reserve > compute:
        fail(CODE, "budget.reserved_confirmation_minutes", "must not exceed budget.evaluator_compute_minutes")
    return budget


def _fork(raw: Any) -> dict[str, Any]:
    fork = apply(raw, FORK, code=CODE, path="search.fork.")
    resolved = {"preset": fork["preset"], **FORK_PRESETS[fork["preset"]]}
    resolved.update({key: value for key, value in fork.items() if value is not None})
    fanout = resolved["fanout_at"]
    if not all(type(point) in (int, float) and 0 < point < 1 for point in fanout):
        fail(CODE, "search.fork.fanout_at", "must be a list of fractions between 0 and 1")
    return resolved


def _search(raw: Any) -> dict[str, Any]:
    search = apply(raw, SEARCH, code=CODE, path="search.")
    search["fresh_starts"] = apply(search["fresh_starts"], FRESH, code=CODE, path="search.fresh_starts.")
    search["fork"] = _fork(search["fork"])
    search["round"] = apply(search["round"], ROUND, code=CODE, path="search.round.")
    search["optimizer"] = apply(search["optimizer"], OPTIMIZER, code=CODE, path="search.optimizer.")
    command = search["optimizer"]["command"]
    if command != "builtin:random":
        check_command(command, "search.optimizer.command", CODE)
    return search


def _host(raw: Any) -> dict[str, Any]:
    from autoresearch_hosts import DEFAULT_HOST, HOST_NAMES, allows_bypass, default_tools, reserved_flag

    host = apply(raw, HOST, code=CODE, path="host.")
    host["name"] = host["name"] or DEFAULT_HOST
    if host["name"] not in HOST_NAMES:
        fail(CODE, "host.name", "must be one of " + ", ".join(HOST_NAMES))
    if host["permission"] == "bypass" and not allows_bypass(host["name"]):
        fail(CODE, "host.permission", f"bypass is not available for host {host['name']!r}")
    flag = reserved_flag(host["extra_args"])
    if flag is not None:
        fail(CODE, "host.extra_args", f"{flag!r} sets permissions or tools; use host.permission and host.tools instead")
    if host["tools"] is None:
        host["tools"] = default_tools(host["name"])
    host["git_identity"] = apply(host["git_identity"], IDENTITY, code=CODE, path="host.git_identity.")
    return host


def validate_contract(raw: Any) -> dict[str, Any]:
    """The contract with every profile-independent default filled; `contract_invalid` on any problem."""
    contract = apply(raw, CONTRACT, code=CODE)
    if not contract["mutable_paths"]:
        fail(CODE, "mutable_paths", "must name at least one path")
    for index, path in enumerate(contract["mutable_paths"]):
        check_relative(path, f"mutable_paths[{index}]", CODE)
    from autoresearch_workspace import check_task_id

    check_task_id(contract["task_id"])
    contract["evaluation"] = _evaluation(contract["evaluation"])
    contract["budget"] = _budget(contract["budget"])
    contract["search"] = _search(contract["search"])
    contract["host"] = _host(contract["host"])
    return contract


def load_contract(path: Path) -> dict[str, Any]:
    """Read, parse and validate a contract file."""
    return validate_contract(load_bytes(read_contract_bytes(path), source=str(path)))


def read_contract_bytes(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except OSError as error:
        raise ConfigError(CODE, f"cannot read contract {path}: {error.strerror}", {"path": str(path)}) from None


def _same(evaluation: dict[str, Any], key: str, expected: Any) -> Any:
    given = evaluation[key]
    if given is not None and given != expected:
        fail(CODE, f"evaluation.{key}", f"{given!r} differs from the profile's {expected!r}")
    return expected


def _workload_name(evaluation: dict[str, Any], key: str, names: set[str], default: Any) -> Any:
    value = default if evaluation[key] in (None, INHERIT) else evaluation[key]
    if value is not None and value not in names:
        fail(CODE, f"evaluation.{key}", f"{value!r} is not a workload of the profile")
    return value


def _resolve_evaluation(evaluation: dict[str, Any], profile: dict[str, Any]) -> dict[str, Any]:
    metric = profile["metric"]
    workloads = profile["workloads"]
    names = {entry["name"] for entry in workloads.values()}
    gain = evaluation["minimum_gain"]
    if gain is not None and gain < metric["minimum_gain"]:
        fail(CODE, "evaluation.minimum_gain", f"may only raise the profile's {metric['minimum_gain']:g}")
    final_default = workloads.get("final", {}).get("name")
    resolved = {
        "profile": evaluation["profile"],
        "mode": _same(evaluation, "mode", profile["mode"]),
        "metric": _same(evaluation, "metric", metric["name"]),
        "direction": _same(evaluation, "direction", metric["direction"]),
        "minimum_gain": metric["minimum_gain"] if gain is None else gain,
        "search_workload": _workload_name(
            evaluation, "search_workload", names, workloads.get("search", {}).get("name")
        ),
        "confirmation_workload": _workload_name(
            evaluation, "confirmation_workload", names, workloads.get("confirmation", {}).get("name")
        ),
        "final_workload": None
        if evaluation["final_workload"] is None
        else _workload_name(evaluation, "final_workload", names, final_default),
    }
    if resolved["mode"] == "paired-latency" and resolved["confirmation_workload"] is None:
        fail(CODE, "evaluation.confirmation_workload", "required in paired-latency mode")
    return resolved


def _resolve_checks(required: list[str] | None, profile: dict[str, Any]) -> list[str]:
    names = [check["name"] for check in profile["checks"]]
    if required is None:
        return names
    for name in required:
        if name not in names:
            fail(CODE, "required_checks", f"{name!r} is not a check of the profile")
    return list(required)


def _resolve_budget(budget: dict[str, Any], mode: str) -> dict[str, Any]:
    budget = dict(budget)
    if budget["reserved_confirmation_minutes"] is None:
        if mode == "paired-latency":
            fail(CODE, "budget.reserved_confirmation_minutes", "required in paired-latency mode")
        budget["reserved_confirmation_minutes"] = 0
    return budget


def _resolve_search(search: dict[str, Any], contract: dict[str, Any], profile: dict[str, Any]) -> dict[str, Any]:
    search = copy.deepcopy(search)
    if search["round"]["result_grace_minutes"] is None:
        search["round"]["result_grace_minutes"] = GRACE_MINUTES[profile["backend"]["kind"]]
    optimizer = search["optimizer"]
    if search["policy"] == "optimizer":
        for key in ("space", "params_file"):
            if optimizer[key] is None:
                fail(CODE, f"search.optimizer.{key}", "required for the optimizer policy")
        if not path_allowed(optimizer["params_file"], contract["mutable_paths"]):
            fail(CODE, "search.optimizer.params_file", "must be inside mutable_paths")
    return search


def overlay_revision(overlay: dict[str, Any]) -> str:
    """`rev-0` for the empty overlay, else `rev-<12 hex of its canonical sha256>` (section 4.1)."""
    from autoresearch_overlays import revision_id

    return revision_id(overlay)


def _apply_overlay(contract: dict[str, Any], overlay: dict[str, Any]) -> None:
    """Merge an overlay's search defaults and tool selection; it can only narrow (section 4.7.2)."""
    for key, value in overlay.get("search_defaults", {}).items():
        cap = contract["search"].get(key) if key in SEARCH_DEFAULT_KEYS else None
        if cap is None or type(value) is not int or not 1 <= value <= cap:
            raise ConfigError("overlay_invalid", f"search_defaults.{key}={value!r} is outside 1..{cap}", {"key": key})
        contract["search"][key] = value
    tools = overlay.get("tools", {}).get(contract["host"]["name"])
    if tools is not None:
        if not set(tools) <= set(contract["host"]["tools"]):
            raise ConfigError("overlay_invalid", "overlay tools must be a subset of host.tools", {"tools": tools})
        contract["host"]["tools"] = list(tools)


def environment_fingerprint(repo: Path) -> dict[str, Any]:
    from autoresearch_git import git

    return {
        "python": platform.python_version(),
        "platform": sys.platform,
        "machine": platform.machine(),
        "cpu_count": os.cpu_count(),
        "git_version": git(repo, "--version"),
    }


def _digest(value: Any) -> str:
    return sha256_bytes(canonical_json(value).encode())


def _resolution(
    contract: dict[str, Any], repo: Path, base: str, profile: dict[str, Any], overlay: dict[str, Any], host: dict
) -> dict[str, Any]:
    from autoresearch_cli import plugin_version
    from autoresearch_git import blob_ids
    from autoresearch_packets import PROMPT_VERSION

    document = profile["document"]
    environment = environment_fingerprint(repo)
    harness = [path for path in protected_paths(document) if path != ".gitmodules"]
    return {
        "base_commit": base,
        "profile": {
            "name": document["name"],
            "blob": profile["blob"],
            "sha256": profile["sha256"],
            "document": document,
        },
        "allowlist": list(contract["mutable_paths"]),
        "protected_paths": protected_paths(document),
        "harness_blobs": blob_ids(repo, base, harness),
        "evaluator_sha256": _digest(document["entry"]),
        "check_sha256": {check["name"]: _digest(check) for check in document["checks"]},
        "workloads": resolve_workloads(document, repo, base),
        "environment": environment,
        "environment_sha256": _digest(environment),
        "host": {
            "name": host["name"],
            "version": host.get("version"),
            "model": contract["host"]["model"],
            "thinking": contract["host"]["thinking"],
            "permission": contract["host"]["permission"],
        },
        "prompt_version": PROMPT_VERSION,
        "framework_version": plugin_version(),
        "overlay": {"revision": overlay_revision(overlay), "document": overlay},
    }


def resolve(
    contract: dict[str, Any],
    repo: Path,
    base: str,
    profile: dict[str, Any],
    overlay: dict[str, Any],
    host_info: dict[str, Any],
) -> dict[str, Any]:
    """The resolved document written to `resolved.json`: every field, plus the `resolution` digests.

    `profile` is `{"document": validated profile, "blob": id, "sha256": hex}`; `host_info` carries the
    host `name` and its `version` probe.
    """
    document = profile["document"]
    resolved = copy.deepcopy(contract)
    resolved["base"] = contract["base"] or "HEAD"
    resolved["evaluation"] = _resolve_evaluation(contract["evaluation"], document)
    resolved["required_checks"] = _resolve_checks(contract["required_checks"], document)
    resolved["budget"] = _resolve_budget(contract["budget"], resolved["evaluation"]["mode"])
    resolved["search"] = _resolve_search(contract["search"], contract, document)
    _apply_overlay(resolved, overlay)
    resolved["resolution"] = _resolution(resolved, repo, base, profile, overlay, host_info)
    return resolved


def contract_digest(resolved: dict[str, Any]) -> str:
    """The sha256 of `resolved.json`'s bytes (canonical JSON, no trailing newline)."""
    return _digest(resolved)


def resolved_path(layout: Layout, campaign: str, segment: str) -> Path:
    """`resolved.json` for the first segment; `resolved-<seg>.json` for a segment opened later."""
    if segment == FIRST_SEGMENT:
        return layout.resolved(campaign)
    return layout.campaign_dir(campaign) / f"resolved-{segment}.json"


def load_resolved(layout: Layout, campaign: str, state: dict[str, Any]) -> dict[str, Any] | None:
    """The frozen resolved contract of the current segment, checked against the digest the ledger
    recorded; None before the freeze."""
    if state["resolved_sha256"] is None:
        return None
    path = resolved_path(layout, campaign, state.get("resolved_segment", FIRST_SEGMENT))
    data = path.read_bytes()
    if sha256_bytes(data) != state["resolved_sha256"]:
        raise ConfigError("immutable_conflict", f"{path} differs from the digest in the ledger", {"path": str(path)})
    import json

    return json.loads(data)


def active_overlay(layout: Layout, contract: dict[str, Any], repo: Path, now: Any) -> tuple[dict[str, Any], dict]:
    """The overlay a new campaign pins and the tags of its `campaign_initialized` event.

    A contract naming a `retro_profile` whose scope covers it pins that scope's active revision, or
    one arm of its canary (section 6.12); any other campaign pins `rev-0`.
    """
    from autoresearch_overlays import active_for, in_scope, load_revision
    from autoresearch_profiles import load_retro_profile

    name = contract["retro_profile"]
    if name is None:
        return dict(REV0), {}
    profile = load_retro_profile(layout, name)
    scope = profile["scope"]
    if not in_scope(contract["task_id"], contract["evaluation"]["profile"], repo, scope):
        return dict(REV0), {"retro_profile": name}
    assignment = active_for(layout, {**scope, "profile": name}, now)
    tags = {"retro_profile": name, "overlay_arm": assignment.arm}
    if assignment.batch is not None:
        tags["retro_batch"] = assignment.batch
    return load_revision(layout, assignment.revision), tags


# The baseline step of init (section 5.1): pin the base commit and evaluate it cleanly, unless
# `--no-baseline` defers it. Tests and later tasks may replace the hook.
def _baseline(ctx: "Context", layout: Layout, campaign: str, resolved: dict, deferred: bool) -> dict:
    from autoresearch_evaluate import baseline_hook

    return baseline_hook(ctx, layout, campaign, resolved, deferred)


BASELINE_HOOK: Callable[["Context", Layout, str, dict, bool], dict[str, Any]] = _baseline


class Frozen:
    """Everything init resolved before it touches the workspace."""

    def __init__(
        self, data: bytes, contract: dict[str, Any], repo: Path, resolved: dict[str, Any], tags: dict | None = None
    ) -> None:
        self.data = data
        self.contract = contract
        self.repo = repo
        self.resolved = resolved
        self.digest = contract_digest(resolved)
        self.tags = dict(tags or {})


def _base_commit(repo: Path, base: str) -> str:
    from autoresearch_git import rev_parse_commit

    try:
        return rev_parse_commit(repo, base)
    except ExternalError:
        fail(CODE, "base", f"{base!r} names no commit in {repo}")


def freeze(ctx: "Context", contract_path: Path, repo_flag: Path, pinned: tuple[dict, dict] | None = None) -> Frozen:
    """Parse, validate and resolve; refuses before anything is written.

    `pinned` is an `(overlay, tags)` pair a retro pass gives its own campaigns; other campaigns pin
    the active overlay of their scope.
    """
    from autoresearch_git import toplevel

    path = contract_path if contract_path.is_absolute() else ctx.cwd / contract_path
    data = read_contract_bytes(path)
    contract = validate_contract(load_bytes(data, source=str(path)))
    repo = toplevel(repo_flag if repo_flag.is_absolute() else ctx.cwd / repo_flag)
    assert ctx.workspace is not None
    refuse_inside_target(ctx.workspace, repo)
    base = _base_commit(repo, contract["base"] or "HEAD")
    overlay, tags = pinned or active_overlay(Layout(ctx.workspace), contract, repo, ctx.now())
    return Frozen(data, contract, repo, resolve_at(contract, repo, base, overlay), tags)


def resolve_at(contract: dict[str, Any], repo: Path, base: str, overlay: dict[str, Any]) -> dict[str, Any]:
    """Resolve the contract against the profile, harness and workloads at commit `base`."""
    from autoresearch_git import is_tree
    from autoresearch_hosts import host_version

    name = contract["evaluation"]["profile"]
    source = read_profile(repo, base, name)
    mutable = contract["mutable_paths"]
    document = validate_profile(
        source.document, mutable_paths=mutable, name=name, is_directory=lambda path: is_tree(repo, base, path)
    )
    host = {"name": contract["host"]["name"], "version": host_version(contract["host"]["name"])}
    profile = {"document": document, "blob": source.blob, "sha256": source.sha256}
    return resolve(contract, repo, base, profile, overlay, host)


def _claim(layout: Layout, frozen: Frozen, campaign_id: str | None, now: Any) -> str:
    from autoresearch_ledger import CAMPAIGN_ID

    if campaign_id is None:
        return allocate_campaign_id(layout, frozen.contract["task_id"], now)
    if CAMPAIGN_ID.fullmatch(campaign_id) is None:
        fail(CODE, "--campaign-id", f"{campaign_id!r} must match {CAMPAIGN_ID.pattern}")
    layout.create()
    layout.campaign_dir(campaign_id).mkdir(mode=DIRECTORY_MODE, exist_ok=True)
    return campaign_id


def _initialized(frozen: Frozen, layout: Layout, campaign: str) -> dict[str, Any]:
    from autoresearch_cli import plugin_version

    contract = frozen.contract
    return {
        "task_id": contract["task_id"],
        "objective": contract["objective"],
        "repo": str(frozen.repo),
        "base_commit": frozen.resolved["resolution"]["base_commit"],
        "workspace": str(layout.ws),
        "contract_path": str(layout.contract(campaign)),
        "contract_sha256": sha256_bytes(frozen.data),
        "cli_version": plugin_version(),
        "overlay_revision": frozen.resolved["resolution"]["overlay"]["revision"],
        "overlay_arm": "incumbent",
        "retro": False,
        **frozen.tags,
    }


def _frozen_event(frozen: Frozen) -> dict[str, Any]:
    resolution = frozen.resolved["resolution"]
    return {
        "resolved_sha256": frozen.digest,
        "profile_name": resolution["profile"]["name"],
        "profile_blob": resolution["profile"]["blob"],
        "profile_sha256": resolution["profile"]["sha256"],
        "harness_blobs": resolution["harness_blobs"],
        "check_names": frozen.resolved["required_checks"],
        "workloads": {
            name: {"sha256": w["sha256"], "source": w["source"]} for name, w in resolution["workloads"].items()
        },
        "environment": resolution["environment"],
        "host": resolution["host"],
        "prompt_version": resolution["prompt_version"],
        "framework_version": resolution["framework_version"],
    }


def record(ctx: "Context", layout: Layout, frozen: Frozen, campaign: str) -> None:
    """Write the two immutable files and append the init events; a retry appends nothing twice."""
    from autoresearch_ledger import Ledger, lock_timeout

    write_once(layout.contract(campaign), frozen.data)
    write_once(layout.resolved(campaign), canonical_json(frozen.resolved).encode())
    resolution = frozen.resolved["resolution"]
    ledger = Ledger(layout.ledger(campaign), campaign, now=ctx.now)
    with ledger.transaction("operator", timeout=lock_timeout(ctx.env)) as transaction:
        transaction.append("campaign_initialized", _initialized(frozen, layout, campaign), key="init")
        transaction.append("contract_frozen", _frozen_event(frozen), key="freeze", segment=FIRST_SEGMENT)
        segment = {
            "reason": "initial",
            "environment_sha256": resolution["environment_sha256"],
            "baseline_commit": resolution["base_commit"],
        }
        transaction.append("segment_opened", segment, key=f"segment:{FIRST_SEGMENT}", segment=FIRST_SEGMENT)


# What changed between two resolutions decides a new segment's reason (section 4.2); nothing changed
# is `rebaseline` (a drifted evaluator or an invalid baseline re-established on the same inputs).
SEGMENT_REASONS = (
    ("evaluator_changed", ("profile", "evaluator_sha256", "check_sha256", "harness_blobs")),
    ("workload_changed", ("workloads",)),
    ("environment_changed", ("environment_sha256",)),
)


def segment_reason(before: dict[str, Any], after: dict[str, Any]) -> str:
    for reason, keys in SEGMENT_REASONS:
        if any(before["resolution"][key] != after["resolution"][key] for key in keys):
            return reason
    return "rebaseline"


def open_segment(ctx: "Context", campaign: str, base: str | None) -> str:
    """Re-resolve the frozen contract at `base` (default: the leader's commit) and open the next
    comparison segment, whose baseline the caller establishes; returns the segment id."""
    from autoresearch_ledger import campaign_ledger, lock_timeout
    from autoresearch_state import fold

    assert ctx.workspace is not None
    layout = Layout(ctx.workspace)
    ledger = campaign_ledger(ctx.workspace, campaign, now=ctx.now)
    state = fold(ledger.read(), campaign)
    current = load_resolved(layout, campaign, state)
    assert current is not None  # a campaign with a ledger was frozen by init
    repo = Path(state["repo"])
    commit = _base_commit(repo, base or (state["leader"] or {}).get("commit") or current["resolution"]["base_commit"])
    contract = validate_contract(
        load_bytes(layout.contract(campaign).read_bytes(), source=str(layout.contract(campaign)))
    )
    resolved = resolve_at(contract, repo, commit, current["resolution"]["overlay"]["document"])
    segment = f"seg-{len(state['segments']) + 1}"
    frozen = Frozen(b"", contract, repo, resolved)
    write_once(resolved_path(layout, campaign, segment), canonical_json(resolved).encode())
    data = {
        "reason": segment_reason(current, resolved),
        "environment_sha256": resolved["resolution"]["environment_sha256"],
        "baseline_commit": commit,
    }
    with ledger.transaction("operator", timeout=lock_timeout(ctx.env)) as transaction:
        transaction.append("contract_frozen", _frozen_event(frozen), key=f"freeze:{segment}", segment=segment)
        transaction.append("segment_opened", data, key=f"segment:{segment}", segment=segment)
    return segment


def init_campaign(
    ctx: "Context", arguments: "argparse.Namespace", pinned: tuple[dict, dict] | None = None
) -> dict[str, Any]:
    """The `init` command: freeze the contract into a new (or the named) campaign's ledger."""
    from autoresearch_git import is_dirty

    assert ctx.workspace is not None
    frozen = freeze(ctx, arguments.contract, arguments.repo, pinned)
    layout = Layout(ctx.workspace)
    campaign = _claim(layout, frozen, arguments.campaign_id, ctx.now())
    record(ctx, layout, frozen, campaign)
    baseline = BASELINE_HOOK(ctx, layout, campaign, frozen.resolved, arguments.no_baseline)
    return {
        "campaign": campaign,
        "base_commit": frozen.resolved["resolution"]["base_commit"],
        "resolved_sha256": frozen.digest,
        "segment": FIRST_SEGMENT,
        "baseline": baseline,
        "operator_checkout_dirty": is_dirty(frozen.repo),
        "overlay_revision": frozen.resolved["resolution"]["overlay"]["revision"],
    }


def init_command(arguments: "argparse.Namespace", ctx: "Context") -> dict[str, Any]:
    return init_campaign(ctx, arguments)


@register("campaign_initialized")
def _on_initialized(state: dict[str, Any], event: dict[str, Any]) -> None:
    state["started_at"] = event["timestamp"]
    state["repo"] = event["data"]["repo"]


@register("contract_frozen")
def _on_frozen(state: dict[str, Any], event: dict[str, Any]) -> None:
    state["resolved_sha256"] = event["data"]["resolved_sha256"]
    state["segment"] = event["segment"]
    state["resolved_segment"] = event["segment"]


@register("segment_opened")
def _on_segment(state: dict[str, Any], event: dict[str, Any]) -> None:
    data = event["data"]
    state["segments"][event["segment"]] = {
        "reason": data["reason"],
        "environment_sha256": data["environment_sha256"],
        "baseline_commit": data["baseline_commit"],
        "opened_at": event["timestamp"],
    }
    state["segment"] = event["segment"]
    state["status"] = "baselining"
    state["paused_reason"] = None

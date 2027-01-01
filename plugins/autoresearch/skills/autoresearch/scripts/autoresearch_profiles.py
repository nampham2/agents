"""Repository profiles (section 4.6), read from the trusted base commit, and retro profiles (4.7.1).

A repository profile is `.autoresearch/profiles/<name>.yaml` as committed at the campaign's base:
it is read with `git show <base>:<path>`, never from the working tree or a candidate tree, so an
uncommitted or candidate edit cannot change the evaluator.
"""

import re
from collections.abc import Callable
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any, NamedTuple

from autoresearch_errors import ConfigError, ExternalError
from autoresearch_files import sha256_bytes
from autoresearch_schema import Field, apply, fail, mapping, unique
from autoresearch_workspace import Layout
from autoresearch_yaml import load_bytes

PROFILE_DIR = ".autoresearch/profiles"
PROFILE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
ALWAYS_PROTECTED = (".autoresearch/", ".gitmodules")
MODES = ("deterministic", "paired-latency")
CODE = "profile_invalid"
RETRO_CODE = "retro_profile_invalid"
WORKLOAD_ROLES = ("search", "confirmation", "final")
EDITABLE = ("prompt", "handoff", "search_defaults", "tools")


class ProfileSource(NamedTuple):
    document: dict[str, Any]
    blob: str
    sha256: str


PROFILE = {
    "schema_version": Field("int", 1, choices=(1,)),
    "name": Field("str"),
    "mode": Field("str", choices=MODES),
    "entry": Field("map"),
    "checks": Field("list", []),
    "metric": Field("map"),
    "tie_policy": Field("map", {}),
    "harness_paths": Field("strs", []),
    "artifacts": Field("list", []),
    "workloads": Field("map", {}),
    "determinism": Field("map", {}),
    "measurement": Field("map", None),
    "backend": Field("map", {}),
}
TIMEOUT = Field("number", 600, minimum=0, exclusive=True)
ENTRY = {"command": Field("any"), "timeout_seconds": TIMEOUT, "env": Field("strs", [])}
CHECK = {"name": Field("str"), "command": Field("any"), "timeout_seconds": TIMEOUT}
METRIC = {
    "name": Field("str"),
    "json_path": Field("str", None),
    "direction": Field("str", choices=("lower", "higher")),
    "minimum_gain": Field("number", 0, minimum=0),
    "unit": Field("str", None),
}
TIE = {"candidate_order": Field("str", "submission_sequence", choices=("submission_sequence",))}
ARTIFACT = {"path": Field("str"), "required": Field("bool", False)}
WORKLOAD = {"name": Field("str"), "path": Field("str")}
WORKLOADS = {role: Field("map", None) for role in WORKLOAD_ROLES}
DETERMINISM = {"baseline_repeats": Field("int", 1, minimum=1)}
POSITIVE = Field("number", minimum=0, exclusive=True)
COUNT = Field("int", minimum=1)
MEASUREMENT = {
    "pairs": COUNT,
    "warmup_requests": Field("int", minimum=0),
    "offered_load_rps": POSITIVE,
    "request_count": COUNT,
    "concurrency": COUNT,
    "request_timeout_ms": POSITIVE,
    "error_policy": Field("str", choices=("count",)),
    "throughput_floor": Field("map"),
    "quantile": Field("map"),
    "bootstrap": Field("map"),
    "order_seed": Field("int"),
    "block_size": Field("int", 1, minimum=1),
}
FLOOR = {"min_success_ratio": Field("number", minimum=0), "min_rps": Field("number", minimum=0)}
QUANTILE = {"q": POSITIVE, "method": Field("str", choices=("nearest_rank",))}
BOOTSTRAP = {"resamples": COUNT, "confidence": POSITIVE, "seed": Field("int")}
BACKEND = {
    "kind": Field("str", "local", choices=("local", "command")),
    "submit": Field("strs", None),
    "status": Field("strs", None),
    "cancel": Field("strs", None),
    "poll_interval_seconds": Field("number", 60, minimum=0, exclusive=True),
    "command_timeout_seconds": Field("number", 60, minimum=0, exclusive=True),
}


def profile_path(name: str) -> str:
    return f"{PROFILE_DIR}/{name}.yaml"


def read_profile(repo: Path, base: str, name: str) -> ProfileSource:
    """The parsed profile at `base`, its blob id and the sha256 of its bytes; never the working tree."""
    from autoresearch_git import git, show_blob

    if not isinstance(name, str) or PROFILE_NAME.fullmatch(name) is None:
        raise ConfigError("profile_missing", f"{name!r} is not a profile name", {"profile": name})
    try:
        data, blob = show_blob(repo, base, profile_path(name))
    except ExternalError:
        git(repo, "cat-file", "-e", f"{base}^{{commit}}")  # a bad base is a git failure, not a missing profile
        raise ConfigError(
            "profile_missing",
            f"no {profile_path(name)} at {base}",
            {"profile": name, "base": base},
        ) from None
    return ProfileSource(load_bytes(data, source=f"{base[:12]}:{profile_path(name)}"), blob, sha256_bytes(data))


def check_command(value: Any, field: str, code: str = CODE) -> None:
    """An argv list of strings, or one non-empty string run by /bin/sh -c."""
    if isinstance(value, str) and value.strip():
        return
    if isinstance(value, list) and value and all(isinstance(item, str) and item for item in value):
        return
    fail(code, field, "must be an argv list of strings or a non-empty command string")


def check_relative(path: str, field: str, code: str) -> None:
    """A repository path: no leading `/` or `./`, no `..` segment."""
    if path.startswith(("/", "./")) or ".." in path.split("/"):
        fail(code, field, f"{path!r} must be relative to the repository root, without '..'")


def covers(pattern: str, protected: str) -> bool:
    """Whether a mutable pattern could match the protected path or anything under it."""
    if pattern.endswith("/") and (protected.startswith(pattern) or pattern.startswith(protected)):
        return True
    if any(char in pattern for char in "*?["):
        return fnmatchcase(protected, pattern) or fnmatchcase(protected + "x", pattern)
    return pattern == protected or (protected.endswith("/") and pattern.startswith(protected))


def path_allowed(path: str, patterns: list[str]) -> bool:
    """Section 6.4: a directory prefix (`src/`), a glob (`*` crosses `/`) or an exact file."""
    for pattern in patterns:
        if pattern.endswith("/") and path.startswith(pattern):
            return True
        if any(char in pattern for char in "*?["):
            if fnmatchcase(path, pattern):
                return True
        elif path == pattern:
            return True
    return False


def protected_paths(profile: dict[str, Any]) -> list[str]:
    return [*ALWAYS_PROTECTED, *profile.get("harness_paths", [])]


def _checks(raw: list[Any]) -> list[dict[str, Any]]:
    checks = [apply(item, CHECK, code=CODE, path=f"checks[{index}].") for index, item in enumerate(raw)]
    for index, check in enumerate(checks):
        check_command(check["command"], f"checks[{index}].command")
    unique([check["name"] for check in checks], "checks", CODE)
    return checks


def _workloads(raw: dict[str, Any]) -> dict[str, Any]:
    roles = apply(raw, WORKLOADS, code=CODE, path="workloads.")
    return {
        role: apply(entry, WORKLOAD, code=CODE, path=f"workloads.{role}.")
        for role, entry in roles.items()
        if entry is not None
    }


def _measurement(raw: dict[str, Any] | None, mode: str) -> dict[str, Any] | None:
    if mode == "deterministic":
        if raw is not None:
            fail(CODE, "measurement", "is refused in deterministic mode")
        return None
    if raw is None:
        fail(CODE, "measurement", "required in paired-latency mode")
    result = apply(raw, MEASUREMENT, code=CODE, path="measurement.")
    for name, spec in (("throughput_floor", FLOOR), ("quantile", QUANTILE), ("bootstrap", BOOTSTRAP)):
        result[name] = apply(result[name], spec, code=CODE, path=f"measurement.{name}.")
    return result


def _backend(raw: dict[str, Any]) -> dict[str, Any]:
    backend = apply(raw, BACKEND, code=CODE, path="backend.")
    if backend["kind"] == "command":
        for name in ("submit", "status"):
            if backend[name] is None:
                fail(CODE, f"backend.{name}", "required for the command backend")
    return backend


def _sections(profile: dict[str, Any]) -> None:
    profile["entry"] = apply(profile["entry"], ENTRY, code=CODE, path="entry.")
    check_command(profile["entry"]["command"], "entry.command")
    profile["checks"] = _checks(profile["checks"])
    profile["metric"] = apply(profile["metric"], METRIC, code=CODE, path="metric.")
    if profile["metric"]["json_path"] is None:
        profile["metric"]["json_path"] = f"metrics.{profile['metric']['name']}"
    profile["tie_policy"] = apply(profile["tie_policy"], TIE, code=CODE, path="tie_policy.")
    profile["artifacts"] = [
        apply(item, ARTIFACT, code=CODE, path=f"artifacts[{index}].") for index, item in enumerate(profile["artifacts"])
    ]
    profile["workloads"] = _workloads(profile["workloads"])
    profile["determinism"] = apply(profile["determinism"], DETERMINISM, code=CODE, path="determinism.")
    profile["measurement"] = _measurement(profile["measurement"], profile["mode"])
    profile["backend"] = _backend(profile["backend"])


def directory_form(path: str, is_directory: Callable[[str], bool] | None) -> str:
    """`path` with a trailing `/` when it names a directory (at the base commit), so the scope check,
    which matches a slash-less entry exactly, protects everything under it."""
    if path.endswith("/") or any(char in path for char in "*?[") or is_directory is None:
        return path
    return path + "/" if is_directory(path) else path


def validate_profile(
    raw: Any, *, mutable_paths: list[str], name: str | None = None, is_directory: Callable[[str], bool] | None = None
) -> dict[str, Any]:
    """The profile with every default filled; refuses a schema error and a mutable path over a protected one.

    `is_directory` tells which harness entries name a directory at the base commit; each gets its `/`.
    """
    profile = apply(raw, PROFILE, code=CODE)
    if name is not None and profile["name"] != name:
        fail(CODE, "name", f"{profile['name']!r} differs from the file name {name!r}")
    for index, path in enumerate(profile["harness_paths"]):
        check_relative(path, f"harness_paths[{index}]", CODE)
    profile["harness_paths"] = [directory_form(path, is_directory) for path in profile["harness_paths"]]
    _sections(profile)
    for pattern in mutable_paths:
        for protected in protected_paths(profile):
            if covers(pattern, protected):
                fail("contract_invalid", "mutable_paths", f"{pattern!r} covers protected path {protected!r}")
    return profile


def _workload_digest(repo: Path, base: str, path: str) -> dict[str, Any]:
    from autoresearch_git import show_blob

    if Path(path).is_absolute():
        try:
            data = Path(path).read_bytes()
        except OSError:
            fail(CODE, "workloads", f"workload file {path} cannot be read")
        return {"sha256": sha256_bytes(data), "source": "external", "path": path, "blob": None}
    try:
        data, blob = show_blob(repo, base, path)
    except ExternalError:
        fail(CODE, "workloads", f"workload {path} is not in the base commit")
    return {"sha256": sha256_bytes(data), "source": "base", "path": path, "blob": blob}


def resolve_workloads(profile: dict[str, Any], repo: Path, base: str) -> dict[str, dict[str, Any]]:
    """`{workload name: {sha256, source, path, blob}}`; in-repo paths are read at `base`."""
    return {
        entry["name"]: _workload_digest(repo, base, entry["path"]) for entry in profile.get("workloads", {}).values()
    }


RETRO = {
    "schema_version": Field("int", 1, choices=(1,)),
    "name": Field("str"),
    "scope": Field("map"),
    "host": Field("map", {}),
    "task_set": Field("map"),
    "primary_outcome": Field("str", choices=("quality", "cost")),
    "tolerances": Field("map"),
    "allowance": Field("map"),
    "canary": Field("map"),
    "cadence": Field("map", {}),
    "editable": Field("strs", list(EDITABLE)),
}
SCOPE = {"task_family": Field("strs"), "evaluation_profile": Field("str"), "repo": Field("str")}
TASK = {"contract": Field("str"), "seed": Field("int"), "incumbent_succeeds": Field("bool", False)}
TASK_SET = {"discovery": Field("list", []), "confirmation": Field("list")}
RATIO = Field("number", minimum=0)
TOLERANCE_NAMES = ("quality_min_gain", "quality_max_loss", "cost_min_saving", "cost_max_increase", "time_max_increase")
TOLERANCES = dict.fromkeys(TOLERANCE_NAMES, RATIO)
ALLOWANCE = dict.fromkeys(("review_tokens", "experiment_trials", "canary_campaigns"), COUNT)
CANARY = {"size": COUNT, "expiry_days": POSITIVE}
CADENCE = {"min_interval_hours": Field("number", 168, minimum=0), "min_new_campaigns": Field("int", 1, minimum=0)}


def _retro_task(raw: Any, field: str, scope: dict[str, Any]) -> tuple[dict[str, Any], tuple[str, int]]:
    task = apply(raw, TASK, code=RETRO_CODE, path=f"{field}.")
    try:
        data = Path(task["contract"]).read_bytes()
    except OSError:
        fail(RETRO_CODE, f"{field}.contract", f"{task['contract']} cannot be read")
    contract = mapping(load_bytes(data, source=task["contract"]), f"{field}.contract", RETRO_CODE)
    profile = mapping(contract.get("evaluation"), f"{field}.contract", RETRO_CODE).get("profile")
    if profile != scope["evaluation_profile"]:
        fail(RETRO_CODE, f"{field}.contract", f"evaluation.profile {profile!r} is not the scope's")
    task_id = str(contract.get("task_id"))
    if not any(task_id.startswith(prefix) for prefix in scope["task_family"]):
        fail(RETRO_CODE, f"{field}.contract", f"task_id {task_id!r} is outside the scope's task family")
    return task, (sha256_bytes(data), task["seed"])


def _retro_task_set(raw: dict[str, Any], scope: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    task_set = apply(raw, TASK_SET, code=RETRO_CODE, path="task_set.")
    identities: dict[str, set[tuple[str, int]]] = {}
    result: dict[str, list[dict[str, Any]]] = {}
    for part in ("discovery", "confirmation"):
        pairs = [_retro_task(item, f"task_set.{part}[{i}]", scope) for i, item in enumerate(task_set[part])]
        result[part] = [task for task, _ in pairs]
        identities[part] = {identity for _, identity in pairs}
    if identities["discovery"] & identities["confirmation"]:
        fail(RETRO_CODE, "task_set", "discovery and confirmation share a (contract, seed) pair")
    if not any(task["incumbent_succeeds"] for task in result["confirmation"]):
        fail(RETRO_CODE, "task_set.confirmation", "needs an entry with incumbent_succeeds: true")
    return result


def validate_retro_profile(raw: Any, *, name: str) -> dict[str, Any]:
    """The retro profile of section 4.7.1 with its defaults, or `retro_profile_invalid`."""
    from autoresearch_hosts import HOST_NAMES

    profile = apply(raw, RETRO, code=RETRO_CODE)
    if profile["name"] != name:
        fail(RETRO_CODE, "name", f"{profile['name']!r} differs from the file name {name!r}")
    profile["scope"] = apply(profile["scope"], SCOPE, code=RETRO_CODE, path="scope.")
    if profile["host"].get("name", HOST_NAMES[0]) not in HOST_NAMES:
        fail(RETRO_CODE, "host.name", "must be one of " + ", ".join(HOST_NAMES))
    profile["task_set"] = _retro_task_set(profile["task_set"], profile["scope"])
    for key, spec in (("tolerances", TOLERANCES), ("allowance", ALLOWANCE), ("canary", CANARY), ("cadence", CADENCE)):
        profile[key] = apply(profile[key], spec, code=RETRO_CODE, path=f"{key}.")
    if profile["canary"]["size"] > profile["allowance"]["canary_campaigns"]:
        fail(RETRO_CODE, "canary.size", "must not exceed allowance.canary_campaigns")
    extra = sorted(set(profile["editable"]) - set(EDITABLE))
    if extra:
        fail(RETRO_CODE, "editable", f"{extra[0]!r} is not one of " + ", ".join(EDITABLE))
    return profile


def load_retro_profile(layout: Layout, name: str) -> dict[str, Any]:
    """`WS/retro/profiles/<name>.yaml`, parsed and validated."""
    path = layout.retro_profile(name)
    if PROFILE_NAME.fullmatch(name) is None or not path.is_file():
        raise ConfigError("retro_profile_invalid", f"no retro profile {name!r} at {path}", {"profile": name})
    return validate_retro_profile(load_bytes(path.read_bytes(), source=str(path)), name=name)

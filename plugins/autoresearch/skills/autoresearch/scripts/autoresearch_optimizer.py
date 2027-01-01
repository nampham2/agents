"""The optimizer policy's protocol (catalogue entry T10, section 6.11).

`search.optimizer.command` is run once per message with one JSON request on stdin and one JSON
response on stdout; it is stateless by contract, so the runner sends the whole history every time.
`builtin:random` (and the `optimizer-random` command) is the stdlib random-search reference:
deterministic for a given seed and history length. In direct mode the suggested parameters are the
candidate: `apply_params` writes them as canonical JSON to `params_file`, commits, and the runner
submits that commit through the same verify-and-pin path as a worker.
"""

import json
import math
import random
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Any, TextIO

from autoresearch_errors import BudgetError, RefusedError
from autoresearch_files import canonical_json, sha256_bytes
from autoresearch_state import register

if TYPE_CHECKING:
    from autoresearch_cli import Context
    from autoresearch_ledger import Ledger
    from autoresearch_runner import Launch, Progress

PROTOCOL = "autoresearch-optimizer/1"
BUILTIN = "builtin:random"
COMMAND_TIMEOUT_SECONDS = 60


class OptimizerInvalidError(ValueError):
    """The optimizer answered nothing usable; the trial ends as `optimizer_invalid`."""


def _number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _value_problem(name: str, spec: dict[str, Any], value: Any) -> str | None:
    if spec["type"] == "choice":
        return None if value in spec["choices"] else f"{name} is not one of the choices"
    if not _number(value):
        return f"{name} is not a finite number"
    if spec["type"] == "int" and not isinstance(value, int):
        return f"{name} is not an int"
    if not spec["low"] <= value <= spec["high"]:
        return f"{name} is outside [{spec['low']}, {spec['high']}]"
    return None


def params_problem(space: dict[str, Any], params: Any) -> str | None:
    """Why suggested parameters are unusable (missing, unknown, outside the space), or None."""
    if not isinstance(params, dict):
        return "params is not an object"
    for name in sorted(set(params) - set(space)):
        return f"unknown parameter {name}"
    for name, spec in space.items():
        if name not in params:
            return f"missing parameter {name}"
        problem = _value_problem(name, spec, params[name])
        if problem is not None:
            return problem
    return None


def _sample(rng: random.Random, spec: dict[str, Any]) -> Any:
    if spec["type"] == "choice":
        return rng.choice(spec["choices"])
    if spec["type"] == "int":
        return rng.randint(spec["low"], spec["high"])
    if spec.get("log"):
        return math.exp(rng.uniform(math.log(spec["low"]), math.log(spec["high"])))
    return spec["low"] + rng.random() * (spec["high"] - spec["low"])


def random_search(request: dict[str, Any]) -> dict[str, Any]:
    """The reference optimizer: `Random(seed + len(history))`, one draw per parameter in space order."""
    if request.get("op") == "tell":
        return {"ok": True}
    rng = random.Random(request["seed"] + len(request["history"]))
    space = request["space"]
    trials = [{"params": {name: _sample(rng, spec) for name, spec in space.items()}} for _ in range(request["n"])]
    return {"trials": trials}


def serve_stdio(stdin: TextIO, stdout: TextIO) -> int:
    """`autoresearch optimizer-random`: one request on stdin, one response on stdout."""
    try:
        request = json.loads(stdin.read())
        response = random_search(request)
    except (ValueError, KeyError, TypeError, AttributeError):
        stdout.write(json.dumps({"error": "invalid request"}) + "\n")
        return 2
    stdout.write(json.dumps(response) + "\n")
    return 0


def optimizer_sha256(search: dict[str, Any]) -> str:
    """The digest of the configured optimizer command (recorded on every ask)."""
    return sha256_bytes(canonical_json(search["command"]).encode())


def _call(command: list[str], request: dict[str, Any]) -> dict[str, Any]:
    try:
        completed = subprocess.run(
            command,
            input=json.dumps(request).encode(),
            capture_output=True,
            timeout=COMMAND_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise OptimizerInvalidError(f"cannot start or finish the optimizer: {error}") from None
    if completed.returncode != 0:
        raise OptimizerInvalidError(f"the optimizer ended with exit {completed.returncode}")
    try:
        answer = json.loads(completed.stdout)
    except ValueError:
        answer = None
    if not isinstance(answer, dict):
        raise OptimizerInvalidError("the optimizer printed not one JSON object")
    return answer


def _exchange(search: dict[str, Any], request: dict[str, Any]) -> dict[str, Any]:
    if search["command"] == BUILTIN:
        return random_search(request)
    return _call(list(search["command"]), request)


def _request(search: dict[str, Any], op: str, seed: int, direction: str, history: list[dict]) -> dict[str, Any]:
    return {
        "protocol": PROTOCOL,
        "op": op,
        "seed": seed,
        "n": 1,
        "space": search["space"],
        "direction": direction,
        "history": history,
    }


def ask(search: dict[str, Any], history: list[dict[str, Any]], seed: int, direction: str) -> dict[str, Any]:
    """The next parameters to try; OptimizerInvalidError when the answer is unusable."""
    answer = _exchange(search, _request(search, "ask", seed, direction, history))
    trials = answer.get("trials")
    if not isinstance(trials, list) or not trials or not isinstance(trials[0], dict):
        raise OptimizerInvalidError("the answer has no trials")
    params = trials[0].get("params")
    problem = params_problem(search["space"], params)
    if problem is not None:
        raise OptimizerInvalidError(problem)
    return params


def tell(search: dict[str, Any], trial: dict[str, Any], direction: str) -> bool:
    """Report one finished trial; whether the optimizer acknowledged it (the protocol is stateless,
    so a lost acknowledgement changes nothing: the next ask carries the trial in its history)."""
    request = {**_request(search, "tell", search["seed"], direction, []), "trial": trial}
    try:
        return _exchange(search, request).get("ok") is True
    except OptimizerInvalidError:
        return False


def apply_params(worktree: Path, params_file: str, params: dict[str, Any], env: dict[str, str]) -> str:
    """Write the parameters as canonical JSON to `params_file`, commit them; the new commit."""
    from autoresearch_git import git

    path = worktree / params_file
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(canonical_json(params) + "\n", encoding="utf-8")
    git(worktree, "add", "--", params_file, env=env)
    git(worktree, "commit", "-q", "--allow-empty", "-m", f"optimizer: {canonical_json(params)}", env=env)
    return git(worktree, "rev-parse", "HEAD")


def require_direct(resolved: dict[str, Any]) -> None:
    """Hybrid mode needs a headless host to apply the parameters; host `none` is direct mode only."""
    if resolved["search"]["optimizer"]["worker"] and resolved["host"]["name"] == "none":
        raise RefusedError("usage", "search.optimizer.worker needs a headless host, not none", {"host": "none"})


# The optimizer policy's loop (section 6.11): each trunk trial is one ask; the evaluation's score is
# told back. Direct mode applies and submits the parameters itself; hybrid mode
# (`search.optimizer.worker: true`) hands them and the history to a host worker in its packet.

ZERO_USAGE = {"input_tokens": 0, "output_tokens": 0, "cache_write_tokens": 0, "cache_read_tokens": 0}


def history(state: dict[str, Any]) -> list[dict[str, Any]]:
    """Every told trial that had parameters, in ask order: what the stateless optimizer is sent."""
    trials = state.get("optimizer", {})
    return [
        {"trial": trial, "params": record["params"], "score": record["score"], "status": record["status"]}
        for trial, record in sorted(trials.items())
        if record["params"] is not None and record["status"] is not None
    ]


def _append(ctx: "Context", ledger: "Ledger", type: str, data: dict[str, Any], key: str, job: str) -> None:
    from autoresearch_ledger import lock_timeout

    with ledger.transaction("supervisor", timeout=lock_timeout(ctx.env)) as transaction:
        transaction.append(type, data, key=key, job=job)


def _ask(ctx: "Context", ledger: "Ledger", launch: "Launch") -> dict[str, Any] | None:
    """Ask for the trial's parameters and record them; None (told `optimizer_invalid`) when unusable."""
    from autoresearch_state import fold

    resolved = launch.resolved
    search = resolved["search"]["optimizer"]
    state = fold(ledger.read(), ledger.campaign)
    try:
        params = ask(search, history(state), search["seed"], resolved["evaluation"]["direction"])
    except OptimizerInvalidError as error:
        data = {"trial": launch.attempt, "score": None, "status": "optimizer_invalid", "reason": str(error)}
        _append(ctx, ledger, "optimizer_told", data, f"tell-opt:{launch.attempt}", launch.planned.job)
        return None
    data = {"trial": launch.attempt, "params": params, "optimizer_sha256": optimizer_sha256(search)}
    _append(ctx, ledger, "optimizer_asked", data, f"ask-opt:{launch.attempt}", launch.planned.job)
    return params


def _tell(ctx: "Context", ledger: "Ledger", launch: "Launch", params: dict[str, Any]) -> dict[str, Any]:
    """Tell the trial's outcome: the score of its submission's evaluation, or why there is none."""
    from autoresearch_state import fold

    state = fold(ledger.read(), ledger.campaign)
    submissions = state["attempts"][launch.attempt]["submissions"]
    evaluations = state["submissions"][submissions[0]]["evaluations"] if submissions else []
    record = state["evaluations"][evaluations[0]] if evaluations else None
    if record is None:
        score, status = None, "no_submission"
    else:
        score = record["score"]
        status = "ok" if record["status"] == "completed" and score is not None else "invalid"
    trial = {"trial": launch.attempt, "params": params, "score": score, "status": status}
    data = {"trial": launch.attempt, "score": score, "status": status}
    _append(ctx, ledger, "optimizer_told", data, f"tell-opt:{launch.attempt}", launch.planned.job)
    tell(launch.resolved["search"]["optimizer"], trial, launch.resolved["evaluation"]["direction"])
    return trial


def _end(ctx: "Context", ledger: "Ledger", launch: "Launch", outcome: str, error: str | None = None) -> None:
    """End a direct trial's attempt: no host ran, so no tokens are charged."""
    from autoresearch_hosts import Usage
    from autoresearch_ledger import lock_timeout
    from autoresearch_runner import Ending, record_end

    assert ctx.workspace is not None
    directory = ctx.workspace / "campaigns" / ledger.campaign / "attempts" / launch.attempt
    usage = Usage(**ZERO_USAGE, cost_usd=None, turns=None, session_id=None)
    with ledger.transaction("supervisor", timeout=lock_timeout(ctx.env)) as transaction:
        record_end(transaction, launch.attempt, Ending(outcome, error=error), usage, directory)
        branch = launch.record["branch"]
        failures = transaction.state["branches"][branch]["failures"]
        if failures >= launch.resolved["search"]["max_consecutive_branch_failures"]:
            transaction.append("branch_paused", {"branch": branch, "reason": "failure_limit"})


def _start(ctx: "Context", ledger: "Ledger", launch: "Launch") -> None:
    from autoresearch_ledger import lock_timeout

    data = dict.fromkeys(("pid", "pgid", "argv_sha256", "prompt_path"))
    with ledger.transaction("supervisor", timeout=lock_timeout(ctx.env)) as transaction:
        transaction.append("attempt_started", data, key=f"start:{launch.attempt}", attempt=launch.attempt)


def _submit_params(ctx: "Context", ledger: "Ledger", launch: "Launch", params: dict[str, Any]) -> str | None:
    """Apply the parameters in the trunk worktree, commit and submit them like a worker would."""
    from autoresearch_authority import ATTEMPT_VARIABLE, CAMPAIGN_VARIABLE, format_token
    from autoresearch_cli import Context
    from autoresearch_runner import prepare_worktree
    from autoresearch_submit import current_attempt, verify_and_pin

    identity = launch.resolved["host"]["git_identity"]
    env = {"GIT_AUTHOR_NAME": identity["name"], "GIT_COMMITTER_NAME": identity["name"]}
    env.update(GIT_AUTHOR_EMAIL=identity["email"], GIT_COMMITTER_EMAIL=identity["email"])
    worktree = prepare_worktree(ctx, ledger, launch)
    commit = apply_params(worktree, launch.resolved["search"]["optimizer"]["params_file"], params, env)
    token = {ATTEMPT_VARIABLE: format_token(launch.attempt, launch.nonce), CAMPAIGN_VARIABLE: ledger.campaign}
    worker = Context(workspace=ctx.workspace, env={**ctx.env, **token}, now=ctx.now, cwd=worktree)
    result = verify_and_pin(worker, current_attempt(worker), commit, f"optimizer: {canonical_json(params)}", [])
    return result.code


def direct_trial(ctx: "Context", ledger: "Ledger", launch: "Launch", progress: "Progress") -> dict[str, Any]:
    """One direct-mode trial: ask, apply and submit, evaluate and decide, tell."""
    from autoresearch_runner import process_queue

    _start(ctx, ledger, launch)
    params = _ask(ctx, ledger, launch)
    if params is None:
        _end(ctx, ledger, launch, "crashed", "optimizer_invalid")
        return {"trial": launch.attempt, "status": "optimizer_invalid"}
    code = _submit_params(ctx, ledger, launch, params)
    _end(ctx, ledger, launch, "exited" if code else "submitted")
    progress.add_queue(process_queue(ctx, ledger.campaign))
    return _tell(ctx, ledger, launch, params)


def hybrid_text(params: dict[str, Any], search: dict[str, Any], past: list[dict[str, Any]]) -> str:
    """The packet section of a hybrid trial: the parameters to apply and the history so far."""
    lines = [
        "",
        "## Optimizer suggestion",
        "",
        f"Write these parameters as JSON to `{search['params_file']}`, commit and submit:",
        "",
        f"    {canonical_json(params)}",
        "",
        f"Trials so far: {len(past)}.",
    ]
    lines += [f"- {item['trial']}: {canonical_json(item['params'])} -> {item['score']}" for item in past]
    return "\n".join(lines) + "\n"


def hybrid_trial(ctx: "Context", ledger: "Ledger", launch: "Launch", progress: "Progress") -> dict[str, Any]:
    """One hybrid trial: ask, let the host worker apply and submit, evaluate and decide, tell."""
    from autoresearch_runner import execute_attempt, process_queue
    from autoresearch_state import fold

    params = _ask(ctx, ledger, launch)
    if params is None:
        _start(ctx, ledger, launch)
        _end(ctx, ledger, launch, "crashed", "optimizer_invalid")
        return {"trial": launch.attempt, "status": "optimizer_invalid"}
    search = launch.resolved["search"]["optimizer"]
    past = history(fold(ledger.read(), ledger.campaign))
    progress.attempts.append(execute_attempt(ctx, ledger, launch._replace(extra=hybrid_text(params, search, past))))
    progress.add_queue(process_queue(ctx, ledger.campaign))
    return _tell(ctx, ledger, launch, params)


def _trial_step(ctx: "Context", ledger: "Ledger", progress: "Progress", max_attempts: int | None) -> str | None:
    from autoresearch_runner import TRUNK, _branch_stop, _checkpoint, _exhausted, reserve_headless
    from autoresearch_state import fold

    assert ctx.workspace is not None
    state = fold(ledger.read(), ledger.campaign)
    stop = _checkpoint(ctx, ledger, state, TRUNK) or _branch_stop(state, TRUNK) or _exhausted(ctx, ledger, state)
    if stop is not None:
        return stop
    if max_attempts is not None and len(progress.trials) >= max_attempts:
        return "max_attempts"
    try:
        launch = reserve_headless(ctx, ledger, TRUNK, ctx.workspace / "worktrees" / ledger.campaign / TRUNK)
    except BudgetError as error:
        progress.refused = {"code": error.code, **error.details}
        return "idle"
    trial = hybrid_trial if launch.resolved["search"]["optimizer"]["worker"] else direct_trial
    progress.trials.append(trial(ctx, ledger, launch, progress))
    return None


def run_optimizer(ctx: "Context", ledger: "Ledger", progress: "Progress", max_attempts: int | None) -> str:
    """`run` for the optimizer policy: one trial per trunk attempt until a stop reason."""
    stop = None
    while stop is None:
        stop = _trial_step(ctx, ledger, progress, max_attempts)
    return stop


@register("optimizer_asked")
def _on_asked(state: dict[str, Any], event: dict[str, Any]) -> None:
    data = event["data"]
    state.setdefault("optimizer", {})[data["trial"]] = {"params": data["params"], "score": None, "status": None}


@register("optimizer_told")
def _on_told(state: dict[str, Any], event: dict[str, Any]) -> None:
    data = event["data"]
    record = state.setdefault("optimizer", {}).setdefault(data["trial"], {"params": None})
    record.update(score=data["score"], status=data["status"])

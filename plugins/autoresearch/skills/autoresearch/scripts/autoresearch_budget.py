"""Budget arithmetic over the folded state (section 6.7): caps, reservations, admission, reconciliation.

Reservations and actual charges are kept apart. An attempt or evaluation reserves before it starts;
one `usage_reconciled` per target moves its reservation to `charged`. When the provider reports no
usage the charge is the whole reservation. Admission refuses a launch whose reservation would take
charged plus live reservations past a cap, so concurrent workers never jointly exceed it at launch.

The functions are pure; the fold handlers at the end keep the `budget`, `attempts` and
`evaluations` parts of the state (T06 and T08 extend these handlers in place).
"""

import math
from collections.abc import Mapping
from datetime import datetime
from typing import Any, NamedTuple

from autoresearch_errors import BudgetError, RefusedError
from autoresearch_state import register

CONFIRMATION_ROLES = ("confirmation", "final")
POOLS = ("search", "confirmation", "development")
USAGE_FIELDS = ("input_tokens", "output_tokens", "cache_write_tokens", "cache_read_tokens")
# Attempt outcomes that count one branch failure (section 7.3); a submission resets the count.
FAILURES = ("timeout", "crashed", "lost", "killed")


class Reservation(NamedTuple):
    """An attempt's tokens and seconds, or an evaluation's evaluator seconds and pool."""

    tokens: int = 0
    seconds: float = 0.0
    evaluator_seconds: float = 0.0
    pool: str | None = None

    def data(self) -> dict[str, Any]:
        """The `reservation` member of the event that holds it."""
        if self.pool is None:
            return {"tokens": self.tokens, "seconds": self.seconds}
        return {"evaluator_seconds": self.evaluator_seconds, "pool": self.pool}


def _started(state: dict[str, Any]) -> datetime | None:
    started = state.get("started_at")
    return None if started is None else datetime.fromisoformat(started)


def deadline_remaining(state: dict[str, Any], contract: dict[str, Any], now: datetime) -> float | None:
    """Seconds until the campaign deadline (negative once past), or None without a deadline."""
    minutes = contract["budget"]["deadline_minutes"]
    started = _started(state)
    if minutes is None or started is None:
        return None
    return minutes * 60 - (now - started).total_seconds()


def live_attempts(state: dict[str, Any]) -> int:
    return sum(1 for attempt in state["attempts"].values() if attempt.get("status") != "ended")


def _pool_seconds(budget: dict[str, Any], kind: str, pool: str) -> float:
    return budget[kind].get(f"evaluator_seconds_{pool}", 0)


def _caps(contract: dict[str, Any]) -> tuple[float | None, float]:
    budget = contract["budget"]
    compute = budget["evaluator_compute_minutes"]
    reserve = budget["reserved_confirmation_minutes"] * 60
    return (None if compute is None else compute * 60), reserve


def remaining(state: dict[str, Any], contract: dict[str, Any], now: datetime) -> dict[str, float | None]:
    """What is left of each limit after charges and live reservations; None means unlimited."""
    budget = state["budget"]
    caps = contract["budget"]
    compute, reserve = _caps(contract)
    trials = caps["max_trials"]
    used_search = _pool_seconds(budget, "charged", "search") + _pool_seconds(budget, "reserved", "search")
    used_conf = _pool_seconds(budget, "charged", "confirmation") + _pool_seconds(budget, "reserved", "confirmation")
    return {
        "tokens": caps["model_token_cap"] - budget["charged"]["tokens"] - budget["reserved"]["tokens"],
        "trials": None if trials is None else trials - budget["reserved"]["trials"],
        "evaluator_seconds_search": None if compute is None else compute - reserve - used_search,
        "evaluator_seconds_confirmation": reserve - used_conf,
        "deadline_seconds": deadline_remaining(state, contract, now),
        "workers": caps["maximum_active_workers"] - live_attempts(state),
    }


def _refuse_intents(state: dict[str, Any]) -> None:
    if state["intents"]["cancel"]:
        raise RefusedError("campaign_cancelled", "the campaign is cancelled")
    if state["intents"]["pause"]:
        raise RefusedError("campaign_paused", "the campaign is paused")


def _budget_error(code: str, limit: str, message: str) -> BudgetError:
    return BudgetError(code, message, {"limit": limit})


def admit_attempt(state: dict[str, Any], contract: dict[str, Any], now: datetime) -> Reservation:
    """The reservation of one more attempt, or a refusal naming the limit it would break."""
    _refuse_intents(state)
    caps = contract["budget"]
    budget = state["budget"]
    if caps["max_trials"] is not None and budget["reserved"]["trials"] + 1 > caps["max_trials"]:
        raise _budget_error("budget_exhausted", "max_trials", f"all {caps['max_trials']} trials are used")
    tokens = caps["per_attempt_tokens"]
    if budget["charged"]["tokens"] + budget["reserved"]["tokens"] + tokens > caps["model_token_cap"]:
        raise _budget_error("admission_refused", "token_cap", "charged plus live reservations would pass the cap")
    if live_attempts(state) + 1 > caps["maximum_active_workers"]:
        raise _budget_error("admission_refused", "workers", "every worker slot is taken")
    left = deadline_remaining(state, contract, now)
    if left is not None and left <= 0:
        raise _budget_error("deadline_passed", "deadline", "the campaign deadline has passed")
    timeout = contract["host"]["timeout_minutes"] * 60
    return Reservation(tokens=tokens, seconds=timeout if left is None else min(timeout, left))


def evaluation_cost(profile: dict[str, Any]) -> float:
    """Evaluator seconds one evaluation may take: entry plus checks, twice per pair in paired mode."""
    entry = profile["entry"]["timeout_seconds"]
    checks = sum(check["timeout_seconds"] for check in profile["checks"])
    if profile["mode"] == "paired-latency":
        return 2 * profile["measurement"]["pairs"] * entry + 2 * checks
    return entry + checks


def outstanding_command_evaluations(state: dict[str, Any]) -> int:
    return sum(
        1
        for evaluation in state["evaluations"].values()
        if evaluation.get("backend") == "command" and not evaluation.get("reconciled")
    )


def _fits(state: dict[str, Any], contract: dict[str, Any], pool: str, cost: float) -> bool:
    budget = state["budget"]
    compute, reserve = _caps(contract)
    if compute is None:
        return True
    used = {name: _pool_seconds(budget, "charged", name) + _pool_seconds(budget, "reserved", name) for name in POOLS}
    if pool == "search":
        return used["search"] + used["development"] + cost <= compute - reserve
    return used["confirmation"] + cost <= reserve or sum(used.values()) + cost <= compute


def admit_evaluation(
    state: dict[str, Any], contract: dict[str, Any], profile: dict[str, Any], role: str
) -> Reservation:
    """The reservation of one evaluation in its pool; confirmation may spill into unused search time."""
    pool = "confirmation" if role in CONFIRMATION_ROLES else "search"
    cost = evaluation_cost(profile)
    if not _fits(state, contract, pool, cost):
        raise _budget_error("admission_refused", "evaluator_budget", f"the {pool} evaluator budget cannot hold it")
    if (
        profile["backend"]["kind"] == "command"
        and outstanding_command_evaluations(state) >= contract["budget"]["max_outstanding_evaluations"]
    ):
        raise _budget_error("admission_refused", "outstanding", "too many command-backend evaluations outstanding")
    return Reservation(evaluator_seconds=cost, pool=pool)


def _finite(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
        return value
    return None


def _usage_number(usage: Mapping[str, Any], name: str) -> float:
    return _finite(usage.get(name)) or 0


def charge_for(reservation: Mapping[str, Any], usage: Mapping[str, Any] | None) -> dict[str, Any]:
    """The `charged` record of an attempt: input + output + cache-write tokens, or the whole reservation."""
    reserved = int(reservation.get("tokens", 0))
    if usage is None:
        empty = dict.fromkeys(USAGE_FIELDS, None)
        return {"known": False, "tokens": reserved, **empty, "cost_usd": None, "overshoot_tokens": 0}
    counts = {name: int(_usage_number(usage, name)) for name in USAGE_FIELDS}
    tokens = counts["input_tokens"] + counts["output_tokens"] + counts["cache_write_tokens"]
    cost = usage.get("cost_usd")
    return {
        "known": True,
        "tokens": tokens,
        **counts,
        "cost_usd": _finite(cost),
        "overshoot_tokens": max(0, tokens - reserved),
    }


def _search_open(state: dict[str, Any], contract: dict[str, Any], profile: dict[str, Any] | None) -> bool:
    if profile is None:
        return True
    pending = any(not evaluation.get("reconciled") for evaluation in state["evaluations"].values())
    return pending or _fits(state, contract, "search", evaluation_cost(profile))


def exhausted(
    state: dict[str, Any], contract: dict[str, Any], now: datetime, profile: dict[str, Any] | None = None
) -> str | None:
    """Why the campaign can start no more work, once nothing is live: a limit name, or None."""
    budget = state["budget"]
    caps = contract["budget"]
    if live_attempts(state):
        return None
    if caps["max_trials"] is not None and budget["reserved"]["trials"] >= caps["max_trials"]:
        return "max_trials"
    if budget["charged"]["tokens"] + caps["per_attempt_tokens"] > caps["model_token_cap"]:
        return "token_cap"
    if not _search_open(state, contract, profile):
        return "evaluator_budget"
    left = deadline_remaining(state, contract, now)
    if left is not None and left <= 0:
        return "deadline"
    return None


def worker_seconds(state: dict[str, Any]) -> float:
    """Summed attempt durations: three concurrent 25-minute sessions are 75 worker-minutes."""
    return sum(attempt.get("seconds") or 0 for attempt in state["attempts"].values())


def _number(identifier: str | None) -> int:
    """The counter value of an id such as `job-0003`; 0 for none."""
    return int(identifier.rsplit("-", 1)[1]) if identifier else 0


@register("attempt_reserved")
def _on_attempt_reserved(state: dict[str, Any], event: dict[str, Any]) -> None:
    data = event["data"]
    state["attempts"][event["attempt"]] = {
        "status": "reserved",
        "fenced": False,
        "outcome": None,
        "branch": data["branch"],
        "job": event["job"],
        "round": event["round"],
        "token_sha256": data["token_sha256"],
        "reservation": data["reservation"],
        "pid": None,
        "pgid": None,
        "leader_started": None,
        "session_id": data["session_id"],
        "worktree": data["worktree"],
        "parent_commit": data["parent_commit"],
        "submissions": [],
        "seconds": None,
        "reconciled": False,
        "started_at": None,
        "dev_scores": 0,
        "mode": data["mode"],
        "host": data["host"],
        "packet": data["packet"],
        "dispatch_key": data["dispatch_key"],
        "resume_session": data.get("resume_session"),
    }
    if data["packet"] == "recovery":
        _branch(state, data["branch"])["answer"] = None
    state["counters"]["attempt"] += 1
    state["counters"]["job"] = max(state["counters"]["job"], _number(event["job"]))
    state["budget"]["reserved"]["tokens"] += data["reservation"]["tokens"]
    state["budget"]["reserved"]["trials"] += 1


def _branch(state: dict[str, Any], name: str) -> dict[str, Any]:
    from autoresearch_submit import new_branch

    return state["branches"].setdefault(name, new_branch())


@register("attempt_started")
def _on_attempt_started(state: dict[str, Any], event: dict[str, Any]) -> None:
    attempt = state["attempts"][event["attempt"]]
    data = event["data"]
    attempt.update(status="running", pid=data["pid"], pgid=data["pgid"], started_at=event["timestamp"])
    attempt["leader_started"] = data.get("leader_started")
    branch = _branch(state, attempt["branch"])
    if branch["status"] == "idle":
        branch["status"] = "running"


@register("attempt_ended")
def _on_attempt_ended(state: dict[str, Any], event: dict[str, Any]) -> None:
    attempt = state["attempts"][event["attempt"]]
    outcome = event["data"]["outcome"]
    attempt.update(status="ended", outcome=outcome, seconds=event["data"]["seconds"])
    branch = _branch(state, attempt["branch"])
    if branch["status"] == "running":
        branch["status"] = "idle"
    if outcome in FAILURES:
        branch["failures"] += 1
    elif outcome == "submitted":
        branch["failures"] = 0


@register("attempt_fenced")
def _on_attempt_fenced(state: dict[str, Any], event: dict[str, Any]) -> None:
    state["attempts"][event["attempt"]].update(fenced=True, fence_reason=event["data"]["reason"])


@register("evaluation_requested")
def _on_evaluation_requested(state: dict[str, Any], event: dict[str, Any]) -> None:
    data = event["data"]
    reservation = data["reservation"]
    state["evaluations"][event["evaluation"]] = {
        "status": "requested",
        "role": data["role"],
        "stage": data["stage"],
        "submission": event["submission"],
        "handle": None,
        "score": None,
        "fenced": False,
        "reservation": reservation,
        "backend": data["backend"],
        "reconciled": False,
        "commit": data["commit"],
        "workload": data["workload"],
        "segment": event["segment"],
        "round": event["round"],
        "incumbent_commit": data.get("incumbent_commit"),
        "repeat_of": data.get("repeat_of"),
        "workload_sha256": data.get("workload_sha256"),
    }
    state["counters"]["evaluation"] += 1
    if data["role"] == "baseline":
        state["segments"][event["segment"]]["baseline_evaluation"] = event["evaluation"]
    submission = state["submissions"].get(event["submission"] or "")
    if submission is not None:
        submission["status"] = "evaluating"
        submission["evaluations"].append(event["evaluation"])
    reserved = state["budget"]["reserved"]
    key = f"evaluator_seconds_{reservation['pool']}"
    reserved[key] = reserved.get(key, 0) + reservation["evaluator_seconds"]


REMOTE_SECONDS = ("queue_seconds", "execution_seconds")


def _release(state: dict[str, Any], data: dict[str, Any]) -> None:
    reservation = data["reservation"]
    reserved = state["budget"]["reserved"]
    if data["target_kind"] == "attempt":
        reserved["tokens"] -= reservation.get("tokens", 0)
        record = state["attempts"].get(data["target"])
    elif data["target_kind"] == "evaluation":
        key = f"evaluator_seconds_{reservation.get('pool', data['pool'])}"
        reserved[key] = reserved.get(key, 0) - reservation.get("evaluator_seconds", 0)
        record = state["evaluations"].get(data["target"])
    else:
        record = None
    if record is not None:
        record["reconciled"] = True


@register("usage_reconciled")
def _on_usage_reconciled(state: dict[str, Any], event: dict[str, Any]) -> None:
    data = event["data"]
    _release(state, data)
    charged = state["budget"]["charged"]
    actual = data["charged"]
    charged["tokens"] += actual.get("tokens") or 0
    charged["worker_seconds"] += actual.get("worker_seconds") or 0
    seconds = actual.get("evaluator_seconds") or 0
    charged["evaluator_seconds"] += seconds
    key = f"evaluator_seconds_{data['pool']}"
    charged[key] = charged.get(key, 0) + seconds
    charged["cost_usd"] += actual.get("cost_usd") or 0
    for name in REMOTE_SECONDS:  # a command backend's queue wait and run time, beside the billed charge
        if name in actual:
            charged[name] = charged.get(name, 0) + actual[name]
    state["budget"]["overshoot_tokens"] += data["overshoot_tokens"]

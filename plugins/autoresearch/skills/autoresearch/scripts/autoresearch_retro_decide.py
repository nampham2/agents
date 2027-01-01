"""Pure retro decisions (section 6.12): a batch's candidate against the incumbent, and the canary verdict.

Every comparison is unit-free (D-RETRO-METRICS): quality is the difference of the leaders' gains
over the baseline relative to the baseline score, cost is charged tokens plus evaluator seconds and
time is elapsed seconds, both relative to the incumbent's. An inconclusive result keeps the incumbent.
"""

from statistics import median
from typing import Any, Literal, NamedTuple

EPSILON = 1e-12

Verdict = Literal["expand", "rollback", "wait", "expired"]


class RetroVerdict(NamedTuple):
    kind: Literal["adopt_canary", "reject", "inconclusive"]
    reason: str
    stats: dict[str, Any]


def relative(value: float, reference: float) -> float:
    """`value` relative to `reference`, guarded against a zero or tiny reference."""
    return value / max(abs(reference), 1)


def quality(outcome: dict[str, Any]) -> float:
    """A campaign's leader gain relative to its baseline score."""
    return outcome["gain"] / max(abs(outcome.get("baseline_score") or 0), EPSILON)


def _pair_stats(rows: list[dict[str, Any]]) -> dict[str, Any]:
    q = [quality(row["candidate"]) - quality(row["incumbent"]) for row in rows]
    c = [relative(row["candidate"]["cost"] - row["incumbent"]["cost"], row["incumbent"]["cost"]) for row in rows]
    t = [
        relative(row["candidate"]["seconds"] - row["incumbent"]["seconds"], row["incumbent"]["seconds"]) for row in rows
    ]
    return {
        "quality": q,
        "cost": c,
        "time": t,
        "median_quality": median(q),
        "median_cost": median(c),
        "median_time": median(t),
        "failures": sum(row[arm].get("failures", 0) for row in rows for arm in ("incumbent", "candidate")),
        "retries": sum(row[arm].get("retries", 0) for row in rows for arm in ("incumbent", "candidate")),
    }


def _primary_met(stats: dict[str, Any], primary: str, tolerances: dict[str, float]) -> bool:
    if primary == "quality":
        return stats["median_quality"] >= tolerances["quality_min_gain"] and (
            stats["median_cost"] <= tolerances["cost_max_increase"]
        )
    return -stats["median_cost"] >= tolerances["cost_min_saving"]


def decide_batch(rows: list[dict[str, Any]], profile: dict[str, Any]) -> RetroVerdict:
    """One row per confirmation task (`incumbent_succeeds`, `incumbent`, `candidate` outcomes)."""
    tolerances = profile["tolerances"]
    stats = _pair_stats(rows)
    if any(row["incumbent_succeeds"] and not row["incumbent"]["gain"] > 0 for row in rows):
        return RetroVerdict("inconclusive", "incumbent_failed_control", stats)
    if min(stats["quality"]) < -tolerances["quality_max_loss"]:
        return RetroVerdict("reject", "quality_loss", stats)
    if stats["median_time"] > tolerances["time_max_increase"]:
        return RetroVerdict("reject", "time_increase", stats)
    if _primary_met(stats, profile["primary_outcome"], tolerances):
        return RetroVerdict("adopt_canary", "primary_outcome_met", stats)
    return RetroVerdict("inconclusive", "primary_outcome_not_met", stats)


def _regressed(canary: list[dict[str, Any]], incumbent: list[dict[str, Any]], profile: dict[str, Any]) -> bool:
    tolerances = profile["tolerances"]
    bar = median(row["quality"] for row in incumbent) - tolerances["quality_max_loss"]
    if any(row["quality"] < bar for row in canary):
        return True
    if profile["primary_outcome"] == "cost":
        base = median(row["cost"] for row in incumbent)
        return relative(median(row["cost"] for row in canary) - base, base) > tolerances["cost_max_increase"]
    return False


def _canary_stats(canary: list[dict[str, Any]], incumbent: list[dict[str, Any]]) -> dict[str, float]:
    base = median(row["cost"] for row in incumbent)
    return {
        "median_quality": median(row["quality"] for row in canary) - median(row["quality"] for row in incumbent),
        "median_cost": relative(median(row["cost"] for row in canary) - base, base),
    }


def canary_verdict(
    canary_rows: list[dict[str, Any]],
    incumbent_rows: list[dict[str, Any]],
    profile: dict[str, Any],
    *,
    expired: bool = False,
) -> Verdict:
    """Rows carry `quality` (relative gain), `cost` and `seconds`; `expired` is past the canary's end."""
    if canary_rows and incumbent_rows and _regressed(canary_rows, incumbent_rows, profile):
        return "rollback"
    ready = len(canary_rows) >= profile["canary"]["size"] and incumbent_rows
    if ready and _primary_met(
        _canary_stats(canary_rows, incumbent_rows), profile["primary_outcome"], profile["tolerances"]
    ):
        return "expand"
    return "expired" if expired else "wait"

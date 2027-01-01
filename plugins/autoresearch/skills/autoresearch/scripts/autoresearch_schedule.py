"""Pure phase plans of the search policies (catalogue entry T10, section 6.9).

A plan is an ordered list of phases over the spent fraction of the campaign's budget. A `trunk` phase
runs serial attempts on the trunk branch `b01` until the spent fraction reaches its `until_fraction`;
a `round` phase opens one round of `width` branches, each allocated `branch_fraction` of the budget,
from the baseline (independent fresh starts) or the frozen leader (a fork). Plans are recomputed
from the resolved contract on every step, so they carry no state of their own; which phases are done
is read from the folded state (the `phase` index each `round_opened` records).
"""

import math
from typing import Any, Literal, NamedTuple

ROUND_KINDS = {"fresh-starts": "fresh_starts", "fork": "fork", "optimizer": "optimizer"}
DIGITS = 9  # fractions are rounded so 0.33 + 4 x 0.06 is 0.57, not 0.5700000000000001


class Phase(NamedTuple):
    kind: Literal["trunk", "round"]
    until_fraction: float
    width: int = 1
    branch_fraction: float = 0.0
    parent: Literal["baseline", "leader"] = "leader"


def _trunk(until: float) -> Phase:
    return Phase("trunk", round(until, DIGITS))


def fork_phases(fork: dict[str, Any]) -> list[Phase]:
    """The fork schedule of a preset with its overrides (D-FORK-SCHEDULE).

    The opening segment ends at `trunk_until`, else the first fan-out, else the end: `starts > 1`
    independent starts share it as one round from the baseline, one start runs it on the trunk.
    Each fan-out then opens `width` branches of `branch_fraction` from the leader, after a trunk
    segment up to the fan-out point when the previous phase ended before it; a final trunk segment
    spends what is left.
    """
    fanouts = sorted(fork["fanout_at"])
    opening = fork["trunk_until"] if fork["trunk_until"] is not None else (fanouts[0] if fanouts else 1.0)
    opening = min(1.0, opening)
    starts = fork["starts"]
    if starts > 1:
        phases = [Phase("round", round(opening, DIGITS), starts, round(opening / starts, DIGITS), "baseline")]
    else:
        phases = [_trunk(opening)]
    cursor = opening
    for point in fanouts:
        if cursor >= 1.0:
            break
        if point > cursor:
            phases.append(_trunk(point))
            cursor = point
        until = min(1.0, round(cursor + fork["width"] * fork["branch_fraction"], DIGITS))
        phases.append(Phase("round", until, fork["width"], fork["branch_fraction"], "leader"))
        cursor = until
    if cursor < 1.0:
        phases.append(_trunk(1.0))
    return _merge(phases)


def _merge(phases: list[Phase]) -> list[Phase]:
    """Adjacent trunk segments are one segment ending where the later one ends."""
    merged: list[Phase] = []
    for phase in phases:
        if merged and phase.kind == merged[-1].kind == "trunk":
            merged.pop()
        merged.append(phase)
    return merged


def plan(policy: str, search: dict[str, Any]) -> list[Phase]:
    """The phases of a policy from the resolved `search` block (section 6.9 table)."""
    if policy == "fresh-starts":
        width = search["fresh_starts"]["width"]
        return [Phase("round", 1.0, width, round(1.0 / width, DIGITS), "baseline")]
    if policy == "fork":
        return fork_phases(search["fork"])
    return [_trunk(1.0)]  # serial, and optimizer (each trunk trial is one optimizer ask)


def spent_fraction(state: dict[str, Any], resolved: dict[str, Any]) -> float:
    """The larger of the token fraction (charged plus reserved over the cap) and the trial fraction."""
    budget = resolved["budget"]
    used = state["budget"]["charged"]["tokens"] + state["budget"]["reserved"]["tokens"]
    fraction = used / budget["model_token_cap"]
    if budget["max_trials"] is not None:
        fraction = max(fraction, state["budget"]["reserved"]["trials"] / budget["max_trials"])
    return round(fraction, DIGITS)


def started_phase(state: dict[str, Any]) -> int:
    """The index of the last phase a round was opened for; -1 before any."""
    return max((record.get("phase", -1) for record in state["rounds"].values()), default=-1)


def next_phase(phases: list[Phase], spent: float, state: dict[str, Any]) -> tuple[int, Phase] | None:
    """The phase to work on: the first after the last opened round that is not done. A trunk phase is
    done once the spent fraction reaches its end; a round phase once it was opened. None: all done."""
    for index in range(started_phase(state) + 1, len(phases)):
        phase = phases[index]
        if phase.kind == "trunk" and spent >= phase.until_fraction:
            continue
        return index, phase
    return None


def allocation(phase: Phase, resolved: dict[str, Any]) -> dict[str, Any]:
    """Per branch: `branch_fraction` of the token cap, of the trials (at least one) and the seconds
    its trials may take when the branches share `maximum_active_workers` slots."""
    budget = resolved["budget"]
    fraction = phase.branch_fraction
    tokens = math.floor(round(fraction * budget["model_token_cap"], DIGITS))
    if budget["max_trials"] is not None:
        trials = max(1, math.ceil(round(fraction * budget["max_trials"], DIGITS)))
    else:
        trials = max(1, tokens // budget["per_attempt_tokens"])
    waves = math.ceil(phase.width / budget["maximum_active_workers"])
    seconds = resolved["host"]["timeout_minutes"] * 60 * trials * waves
    return {"tokens": tokens, "trials": trials, "seconds": seconds}

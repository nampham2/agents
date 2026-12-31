"""Pure statistics of the paired noisy decision (section 6.6).

Everything here is deterministic given its seed: the same inputs give the same numbers on every
run and every machine, so a decision can be recomputed from the ledger.
"""

import math
import random
from collections.abc import Sequence
from hashlib import sha256

ARMS = ("incumbent", "finalist")


def nearest_rank_quantile(values: Sequence[float], q: float) -> float:
    """The `ceil(q * m)`-th smallest of `m` values (1-based; at least the first)."""
    if not values:
        raise ValueError("a quantile of no values")
    if not 0 < q <= 1:
        raise ValueError(f"quantile {q} is outside (0, 1]")
    ordered = sorted(values)
    rank = max(1, math.ceil(q * len(ordered)))
    return ordered[rank - 1]


def median(values: Sequence[float]) -> float:
    """The middle value, or the mean of the two middle values of an even count."""
    if not values:
        raise ValueError("a median of no values")
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / 2


def bootstrap_lower_bound(gains: Sequence[float], *, resamples: int, confidence: float, seed: int) -> float:
    """One-sided percentile-bootstrap lower bound of the median gain, resampling whole pairs."""
    if not gains:
        raise ValueError("a bootstrap of no gains")
    if resamples < 1 or not 0 < confidence < 1:
        raise ValueError("resamples must be positive and confidence inside (0, 1)")
    rng = random.Random(seed)
    m = len(gains)
    medians = sorted(median([gains[rng.randrange(m)] for _ in range(m)]) for _ in range(resamples))
    return medians[max(0, math.ceil((1 - confidence) * resamples) - 1)]


def pair_order(seed: int, evaluation: str, pairs: int) -> list[tuple[str, str]]:
    """Which arm runs first in each pair: a coin flip per pair from a seed tied to the evaluation."""
    rng = random.Random(int(sha256(f"{seed}:{evaluation}".encode()).hexdigest()[:16], 16))
    return [ARMS if rng.random() < 0.5 else (ARMS[1], ARMS[0]) for _ in range(pairs)]

"""Pure statistics of the paired decision (section 6.6): nearest-rank quantile, median, bootstrap
lower bound and the seeded pair order."""

from __future__ import annotations

import autoresearch_stats as stats
import pytest


def test_nearest_rank_quantile_is_the_ceil_rank() -> None:
    values = [5.0, 1.0, 4.0, 2.0, 3.0]
    assert stats.nearest_rank_quantile(values, 0.95) == 5.0
    assert stats.nearest_rank_quantile(values, 0.5) == 3.0  # ceil(2.5) = 3rd smallest
    assert stats.nearest_rank_quantile(values, 0.2) == 1.0
    assert stats.nearest_rank_quantile([7.0], 0.95) == 7.0
    assert stats.nearest_rank_quantile(list(range(1, 101)), 0.95) == 95


@pytest.mark.parametrize("q", [0.0, 1.5, -0.1])
def test_a_quantile_outside_the_unit_interval_is_refused(q: float) -> None:
    with pytest.raises(ValueError, match="outside"):
        stats.nearest_rank_quantile([1.0], q)


def test_median_of_odd_and_even_counts_and_empty_input() -> None:
    assert stats.median([3.0, 1.0, 2.0]) == 2.0
    assert stats.median([4.0, 1.0, 3.0, 2.0]) == 2.5
    for function in (stats.median, lambda values: stats.nearest_rank_quantile(values, 0.5)):
        with pytest.raises(ValueError, match="no values"):
            function([])


def test_bootstrap_is_deterministic_for_a_seed() -> None:
    gains = [1.0, -2.0, 3.5, 0.5, 2.0, -1.0, 4.0, 1.5]
    first = stats.bootstrap_lower_bound(gains, resamples=500, confidence=0.95, seed=1)
    assert first == stats.bootstrap_lower_bound(gains, resamples=500, confidence=0.95, seed=1)
    spread = [index * 0.37 % 5.3 - 2 for index in range(1, 30)]
    bounds = [stats.bootstrap_lower_bound(spread, resamples=40, confidence=0.9, seed=seed) for seed in range(4)]
    assert bounds == [stats.bootstrap_lower_bound(spread, resamples=40, confidence=0.9, seed=seed) for seed in range(4)]
    assert len(set(bounds)) > 1  # the seed, and only the seed, decides the resamples
    assert first <= stats.median(gains)


def test_bootstrap_edge_cases_single_pair_and_ties() -> None:
    assert stats.bootstrap_lower_bound([2.5], resamples=100, confidence=0.95, seed=3) == 2.5
    assert stats.bootstrap_lower_bound([1.0] * 6, resamples=100, confidence=0.9, seed=3) == 1.0
    assert stats.bootstrap_lower_bound([0.0] * 6, resamples=100, confidence=0.9, seed=3) == 0.0
    with pytest.raises(ValueError, match="no gains"):
        stats.bootstrap_lower_bound([], resamples=10, confidence=0.9, seed=0)
    with pytest.raises(ValueError, match="resamples"):
        stats.bootstrap_lower_bound([1.0], resamples=0, confidence=0.9, seed=0)
    with pytest.raises(ValueError, match="resamples"):
        stats.bootstrap_lower_bound([1.0], resamples=10, confidence=1.0, seed=0)


def test_bootstrap_takes_the_lower_percentile() -> None:
    gains = [float(value) for value in range(-10, 11)]
    low = stats.bootstrap_lower_bound(gains, resamples=1000, confidence=0.95, seed=5)
    high = stats.bootstrap_lower_bound(gains, resamples=1000, confidence=0.5, seed=5)
    assert low < 0 < high + 1  # a centred distribution: the 95% bound is below zero
    assert low < high


def test_pair_order_is_seeded_per_evaluation_and_balanced() -> None:
    order = stats.pair_order(7, "ev-0003", 40)
    assert order == stats.pair_order(7, "ev-0003", 40)
    assert order != stats.pair_order(7, "ev-0004", 40)
    assert set(order) == {("incumbent", "finalist"), ("finalist", "incumbent")}
    assert 10 < sum(pair[0] == "incumbent" for pair in order) < 30
    assert stats.pair_order(7, "ev-0003", 0) == []

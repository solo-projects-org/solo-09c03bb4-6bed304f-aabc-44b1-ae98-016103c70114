"""Unit tests for the pairwise comparison and ordering logic."""

from decimal import Decimal

import pytest

from analysis import Plot, analyze


def plot(site: str, variety: str, yield_value: str | int) -> Plot:
    return Plot(site=site, variety=variety, yield_value=Decimal(str(yield_value)))


def test_unique_order_from_consistent_wins():
    plots = [
        plot("S1", "A", 100), plot("S1", "B", 90), plot("S1", "C", 80),
        plot("S2", "A", 95), plot("S2", "B", 92), plot("S2", "C", 81),
    ]
    result = analyze(plots)
    # A>B (2:0), B>C (2:0), A>C (2:0)
    assert result.status == "unique"
    assert result.order == ("A", "B", "C")
    assert all(pair.common_count == 2 for pair in result.pairs)


def test_pair_needs_two_common_sites():
    plots = [
        plot("S1", "A", 100), plot("S1", "B", 90),
        plot("S2", "A", 90),
        plot("S2", "C", 80),
    ]
    result = analyze(plots)
    pair = result.pair_for("A", "B")
    assert pair.common_count == 1
    assert pair.outcome == "insufficient"
    assert pair.decided is False


def test_fewer_than_two_common_sites_never_decides():
    plots = [
        plot("S1", "A", 100), plot("S1", "B", 90),
        plot("S2", "A", 90), plot("S2", "C", 80),
        plot("S3", "B", 90), plot("S3", "C", 80),
    ]
    result = analyze(plots)
    assert all(pair.outcome == "insufficient" for pair in result.pairs)
    assert result.status == "multiple"


def test_equal_yield_gives_no_vote_and_tie_is_undecided():
    plots = [
        plot("S1", "A", 100), plot("S1", "B", 100),
        plot("S2", "A", 100), plot("S2", "B", 100),
    ]
    result = analyze(plots)
    pair = result.pair_for("A", "B")
    assert pair.votes_a == pair.votes_b == 0
    assert pair.outcome == "tie"
    assert result.status == "multiple"
    assert len(result.orders) == 2


def test_tie_at_one_site_still_counts_as_common_site():
    plots = [
        plot("S1", "A", 100), plot("S1", "B", 100),
        plot("S2", "A", 101), plot("S2", "B", 99),
    ]
    pair = analyze(plots).pair_for("A", "B")
    assert pair.common_count == 2
    assert (pair.votes_a, pair.votes_b) == (1, 0)
    assert pair.outcome == "a_wins"


def test_multiple_orders_are_two_valid_witnesses():
    plots = [
        plot("S1", "A", 100), plot("S1", "B", 90),
        plot("S2", "A", 100), plot("S2", "B", 90), plot("S2", "C", 80),
        plot("S3", "A", 100), plot("S3", "C", 80),
    ]
    result = analyze(plots)
    # A beats B and C over two sites, while B and C share only one site.
    assert result.status == "multiple"
    assert len(result.orders) == 2
    for order in result.orders:
        assert order[0] == "A"
        assert result.order_satisfies_all(order)
    assert {order[1:] for order in result.orders} == {("B", "C"), ("C", "B")}


def cycle_plots():
    """Three sites whose yield orders rotate: A>B>C, B>C>A, C>A>B."""

    return [
        plot("S1", "C", 100), plot("S1", "A", 90), plot("S1", "B", 80),
        plot("S2", "A", 100), plot("S2", "B", 90), plot("S2", "C", 80),
        plot("S3", "B", 100), plot("S3", "C", 90), plot("S3", "A", 80),
    ]


def test_cycle_reported_with_every_step_site_yields():
    result = analyze(cycle_plots())
    assert result.status == "cycle"
    assert result.order is None
    assert result.cycle[0] == result.cycle[-1]
    assert set(result.cycle[:-1]) == {"A", "B", "C"}
    assert len(result.cycle_steps) == len(result.cycle) - 1
    for step in result.cycle_steps:
        assert step.target == step.pair.loser
        assert step.source == step.pair.winner
        assert step.pair.common_count >= 2
        for comparison in step.pair.common_sites:
            assert comparison.site
            assert comparison.yield_a is not None
            assert comparison.yield_b is not None
            assert comparison.yield_a != comparison.yield_b


def test_invalidated_site_removed_from_all_comparisons():
    plots = [
        plot("S1", "A", 100), plot("S1", "B", 90),
        plot("S2", "A", 100), plot("S2", "B", 90),
        plot("S3", "A", 90), plot("S3", "B", 100),
    ]
    before = analyze(plots)
    assert before.pair_for("A", "B").common_count == 3
    after = analyze(plots, invalidated_sites=["S3"])
    pair = after.pair_for("A", "B")
    assert pair.common_count == 2
    assert pair.votes_a == 2
    assert "S3" in after.invalidated_sites
    assert "S3" not in after.active_sites
    assert after.status == "unique"


def test_cycle_can_disappear_when_site_invalidated():
    plots = cycle_plots()
    assert analyze(plots).status == "cycle"
    result = analyze(plots, invalidated_sites=["S3"])
    assert result.status == "multiple"
    # A>B, A>C and B>C all lose their second common site or change; only S1/S2 remain
    assert all(pair.common_count == 2 for pair in result.pairs)
    assert result.order_satisfies_all(result.orders[0])


def test_order_satisfies_all_decided_pairs():
    plots = [
        plot("S1", "A", 100), plot("S1", "B", 90),
        plot("S2", "A", 100), plot("S2", "B", 90),
    ]
    result = analyze(plots)
    assert result.order_satisfies_all(result.order)
    assert not result.order_satisfies_all(tuple(reversed(result.order)))


def test_duplicate_site_variety_is_rejected():
    with pytest.raises(ValueError, match="duplicate"):
        analyze([
            plot("S1", "A", 100),
            plot("S1", "A", 101),
        ])

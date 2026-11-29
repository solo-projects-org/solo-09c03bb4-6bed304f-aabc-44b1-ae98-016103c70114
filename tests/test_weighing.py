"""Unit tests for weighing completeness and per-mu yield calculation."""

from decimal import Decimal

import pytest

from weighing import (
    PlotRecord,
    block_aggregates,
    compute_yields,
    missing_plots,
    validate_net_weight,
)


def make_plot(plot_id, site, block, variety, area, weight=None):
    return PlotRecord(
        plot_id=plot_id,
        site=site,
        block=block,
        plot_no=plot_id,
        variety=variety,
        area=Decimal(str(area)),
        net_weight=None if weight is None else Decimal(str(weight)),
    )


def two_block_layout(weights):
    """S1 with two blocks of A/B; weights maps (block, variety) -> kg or None."""

    plots = []
    pid = 1
    for block in ("1", "2"):
        for variety in ("A", "B"):
            plots.append(
                make_plot(
                    pid, "S1", block, variety,
                    "1.25" if variety == "A" else "1.0",
                    weights.get((block, variety)),
                )
            )
            pid += 1
    return plots


def test_zero_weight_counts_as_weigh_in_and_block_complete():
    plots = two_block_layout({("1", "A"): 0, ("1", "B"): 50})
    aggs = {a.block: a for a in block_aggregates(plots)}
    assert aggs["1"].complete is True
    assert aggs["1"].weighed_count == 2
    assert aggs["2"].complete is False
    assert missing_plots(plots) == [p for p in plots if p.block == "2"]


def test_yield_uses_only_complete_blocks_and_rounds_half_up_3dp():
    # Block 1 complete: A = 100 / 1.25 = 80; B = 90 / 1.0 = 90
    # Block 2 incomplete (B missing) -> excluded entirely.
    plots = two_block_layout(
        {("1", "A"): 100, ("1", "B"): 90, ("2", "A"): 80}
    )
    results = {(r.site, r.variety): r for r in compute_yields(plots)}
    assert set(results) == {("S1", "A"), ("S1", "B")}
    assert results[("S1", "A")].yield_value == Decimal("80.000")
    assert results[("S1", "B")].yield_value == Decimal("90.000")
    assert results[("S1", "A")].complete_blocks == 1


def test_yield_aggregates_two_complete_blocks():
    plots = two_block_layout(
        {
            ("1", "A"): 100, ("1", "B"): 90,
            ("2", "A"): 110, ("2", "B"): 80,
        }
    )
    results = {(r.variety): r for r in compute_yields(plots)}
    # A: 210 / 2.5 = 84; B: 170 / 2.0 = 85
    assert results["A"].yield_value == Decimal("84.000")
    assert results["B"].yield_value == Decimal("85.000")
    assert results["A"].total_weight == Decimal("210")
    assert results["A"].total_area == Decimal("2.50")


def test_round_half_up_to_three_decimals():
    # 1 / 0.123 = 8.13008... -> 8.130 ; pick a value hitting the 4th-decimal 5:
    # 10.0005 area -> use weight 1 over area 8 = 0.125 exactly.
    plots = [
        make_plot(1, "S1", "1", "A", "8", "1"),
    ]
    result = compute_yields(plots)[0]
    assert result.yield_value == Decimal("0.125")
    # Exact half at the fourth decimal: 1 / 16 = 0.0625 -> half up -> 0.063
    plots = [make_plot(1, "S1", "1", "A", "16", "1")]
    assert compute_yields(plots)[0].yield_value == Decimal("0.063")


def test_site_without_complete_block_disappears_from_yields():
    plots = two_block_layout({("1", "A"): 100})  # nothing complete
    assert compute_yields(plots) == []


def test_withdrawing_last_weight_of_last_complete_block_removes_site():
    plots = two_block_layout(
        {
            ("1", "A"): 100, ("1", "B"): 90,
            ("2", "A"): 110, ("2", "B"): 80,
        }
    )
    # withdraw one weight from block 2 -> block 2 incomplete, block 1 stays
    plots[2] = make_plot(3, "S1", "2", "A", "1.25", None)
    results = compute_yields(plots)
    assert {r.complete_blocks for r in results} == {1}
    # withdraw a weight from block 1 as well -> no complete block -> site gone
    plots[0] = make_plot(1, "S1", "1", "A", "1.25", None)
    assert compute_yields(plots) == []


def test_validate_net_weight_rules():
    assert validate_net_weight(" 12.5 ") == Decimal("12.5")
    assert validate_net_weight("0") == Decimal("0")
    assert validate_net_weight("1,000.25") == Decimal("1000.25")
    for bad in ("", "  ", "-0.1", "abc", "NaN", "Inf"):
        with pytest.raises(ValueError):
            validate_net_weight(bad)

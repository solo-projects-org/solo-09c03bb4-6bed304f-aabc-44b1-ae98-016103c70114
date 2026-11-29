"""Domain logic for plot weighing and per-mu yield summaries.

A block is *complete* when every plot of the block has a submitted net weight;
a weight of zero still counts as submitted.  Per-mu yield of a variety at a
site is computed only from complete blocks shared by all varieties of that
site:

    yield = (sum of the variety's net weights over complete blocks)
            / (sum of the variety's harvested areas over complete blocks)

All arithmetic uses ``Decimal`` and the final yield is rounded half-up to
three decimal places.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

YIELD_QUANT = Decimal("0.001")


@dataclass(frozen=True)
class PlotRecord:
    """One plot of a batch, including its submitted net weight if any."""

    plot_id: int
    site: str
    block: str
    plot_no: int
    variety: str
    area: Decimal
    net_weight: Decimal | None  # None means the plot has not been weighed yet

    @property
    def weighed(self) -> bool:
        return self.net_weight is not None


@dataclass(frozen=True)
class BlockAggregate:
    site: str
    block: str
    complete: bool
    plot_count: int
    weighed_count: int
    missing_count: int


@dataclass(frozen=True)
class VarietyYield:
    site: str
    variety: str
    complete_blocks: int
    total_weight: Decimal
    total_area: Decimal
    yield_value: Decimal


def block_aggregates(plots: list[PlotRecord]) -> list[BlockAggregate]:
    """Aggregate weigh-in completeness per (site, block)."""

    grouped: dict[tuple[str, str], list[PlotRecord]] = {}
    for plot in plots:
        grouped.setdefault((plot.site, plot.block), []).append(plot)

    aggregates: list[BlockAggregate] = []
    for (site, block), block_plots in grouped.items():
        weighed = sum(1 for plot in block_plots if plot.weighed)
        total = len(block_plots)
        aggregates.append(
            BlockAggregate(
                site=site,
                block=block,
                complete=weighed == total,
                plot_count=total,
                weighed_count=weighed,
                missing_count=total - weighed,
            )
        )
    aggregates.sort(key=lambda item: (item.site, item.block))
    return aggregates


def complete_blocks(plots: list[PlotRecord]) -> set[tuple[str, str]]:
    return {
        (agg.site, agg.block)
        for agg in block_aggregates(plots)
        if agg.complete
    }


def missing_plots(plots: list[PlotRecord]) -> list[PlotRecord]:
    """Plots without a submitted weight, ordered for stable page display."""

    return sorted(
        (plot for plot in plots if not plot.weighed),
        key=lambda plot: (plot.site, plot.block, plot.plot_no),
    )


def compute_yields(plots: list[PlotRecord]) -> list[VarietyYield]:
    """Compute per-variety per-mu yields from complete blocks only.

    Sites without any complete block produce no rows at all, so a site whose
    last complete block is lost simply disappears from the result.
    """

    completed = complete_blocks(plots)
    # site -> set of complete blocks
    site_complete: dict[str, set[str]] = {}
    for site, block in completed:
        site_complete.setdefault(site, set()).add(block)

    # site -> variety -> accumulated weight / area across complete blocks
    totals: dict[str, dict[str, list[Decimal]]] = {}
    block_count: dict[tuple[str, str], int] = {}
    for plot in plots:
        if (plot.site, plot.block) not in completed:
            continue
        if plot.net_weight is None:  # cannot happen for a complete block
            continue
        bucket = totals.setdefault(plot.site, {}).setdefault(
            plot.variety, [Decimal(0), Decimal(0)]
        )
        bucket[0] += plot.net_weight
        bucket[1] += plot.area
        block_count[(plot.site, plot.variety)] = (
            block_count.get((plot.site, plot.variety), 0) + 1
        )

    results: list[VarietyYield] = []
    for site in sorted(totals):
        for variety in sorted(totals[site]):
            total_weight, total_area = totals[site][variety]
            if total_area <= 0:  # layout validation already forbids this
                raise ValueError(
                    f"site {site!r} variety {variety!r} has non-positive area"
                )
            yield_value = (total_weight / total_area).quantize(
                YIELD_QUANT, rounding=ROUND_HALF_UP
            )
            results.append(
                VarietyYield(
                    site=site,
                    variety=variety,
                    complete_blocks=block_count[(site, variety)],
                    total_weight=total_weight,
                    total_area=total_area,
                    yield_value=yield_value,
                )
            )
    return results


def validate_net_weight(raw: str) -> Decimal:
    """Parse and validate a submitted net weight in kilograms."""

    cleaned = (raw or "").strip().replace(",", "").replace("，", "")
    if not cleaned:
        raise ValueError("净重不能为空；撤回称重请使用“撤回”操作。")
    try:
        value = Decimal(cleaned)
    except Exception as exc:  # Decimal raises InvalidOperation, a ValueError
        raise ValueError(f"净重“{raw.strip()}”不是有效数字。") from exc
    if not value.is_finite() or value < 0:
        raise ValueError("净重必须是非负有限数字（千克），报 0 也算已称。")
    return value

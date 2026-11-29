"""Order-checking logic for regional variety trials.

The pairwise rule is deliberately small and auditable:

* two varieties are comparable only when they share at least two active sites;
* at every shared active site the higher yield earns one vote, equal yields earn none;
* the variety with more votes is placed before the other one;
* an equal vote count (including 0-0) decides nothing and imposes no order.

The decided pairs form a directed graph.  A unique topological order means the
trial table admits exactly one ranking; several topological orders mean the
evidence is ambiguous; a directed cycle means the evidence contradicts itself.
"""

from __future__ import annotations

import heapq
from dataclasses import dataclass
from decimal import Decimal
from typing import Iterable

MIN_COMMON_SITES = 2


@dataclass(frozen=True)
class Plot:
    """One variety's yield at one site."""

    site: str
    variety: str
    yield_value: Decimal
    row_no: int = 0


@dataclass(frozen=True)
class SiteComparison:
    """Comparison of two varieties at one shared active site."""

    site: str
    yield_a: Decimal
    yield_b: Decimal
    winner: str | None  # "a", "b", or None for an equal yield


@dataclass(frozen=True)
class PairResult:
    """The complete pairwise record for two varieties (``a`` < ``b``)."""

    a: str
    b: str
    common_sites: tuple[SiteComparison, ...]
    votes_a: int
    votes_b: int
    outcome: str  # insufficient | tie | a_wins | b_wins

    @property
    def common_count(self) -> int:
        return len(self.common_sites)

    @property
    def decided(self) -> bool:
        return self.outcome in ("a_wins", "b_wins")

    @property
    def winner(self) -> str | None:
        if self.outcome == "a_wins":
            return self.a
        if self.outcome == "b_wins":
            return self.b
        return None

    @property
    def loser(self) -> str | None:
        if self.outcome == "a_wins":
            return self.b
        if self.outcome == "b_wins":
            return self.a
        return None

    def votes_for(self, variety: str) -> int:
        if variety == self.a:
            return self.votes_a
        if variety == self.b:
            return self.votes_b
        raise ValueError(f"{variety!r} is not part of this pair")


@dataclass(frozen=True)
class CycleStep:
    """One directed edge of a conflicting cycle."""

    source: str
    target: str
    pair: PairResult


@dataclass
class AnalysisResult:
    varieties: tuple[str, ...]
    sites: tuple[str, ...]
    active_sites: tuple[str, ...]
    invalidated_sites: tuple[str, ...]
    pairs: tuple[PairResult, ...]
    outcomes: dict[tuple[str, str], PairResult]
    edges: dict[str, tuple[str, ...]]
    status: str  # unique | multiple | cycle
    order: tuple[str, ...] | None
    orders: tuple[tuple[str, ...], ...]
    cycle: tuple[str, ...] | None
    cycle_steps: tuple[CycleStep, ...]

    @property
    def decided_pairs(self) -> tuple[PairResult, ...]:
        return tuple(pair for pair in self.pairs if pair.decided)

    @property
    def tie_pairs(self) -> tuple[PairResult, ...]:
        return tuple(pair for pair in self.pairs if pair.outcome == "tie")

    @property
    def insufficient_pairs(self) -> tuple[PairResult, ...]:
        return tuple(pair for pair in self.pairs if pair.outcome == "insufficient")

    def pair_for(self, a: str, b: str) -> PairResult:
        key = (a, b) if a < b else (b, a)
        return self.outcomes[key]

    def order_satisfies_all(self, order: tuple[str, ...]) -> bool:
        position = {variety: index for index, variety in enumerate(order)}
        return all(
            position[winner] < position[loser]
            for winner, losers in self.edges.items()
            for loser in losers
        )


def analyze(
    plots: Iterable[Plot], invalidated_sites: Iterable[str] = ()
) -> AnalysisResult:
    """Build pairwise outcomes and derive the ordering conclusion."""

    plot_list = list(plots)
    all_sites = tuple(sorted({plot.site for plot in plot_list}))
    invalidated = set(invalidated_sites)
    invalidated_sites_sorted = tuple(site for site in all_sites if site in invalidated)
    active_sites = tuple(site for site in all_sites if site not in invalidated)
    varieties = tuple(sorted({plot.variety for plot in plot_list}))

    # site -> variety -> yield, restricted to active sites
    yields: dict[str, dict[str, Decimal]] = {}
    for plot in plot_list:
        if plot.site in invalidated:
            continue
        site_yields = yields.setdefault(plot.site, {})
        if plot.variety in site_yields:
            raise ValueError(
                f"site {plot.site!r} has duplicate rows for variety {plot.variety!r}"
            )
        site_yields[plot.variety] = plot.yield_value

    pairs: list[PairResult] = []
    outcomes: dict[tuple[str, str], PairResult] = {}

    for index, a in enumerate(varieties):
        for b in varieties[index + 1 :]:
            comparisons: list[SiteComparison] = []
            votes_a = 0
            votes_b = 0
            for site in active_sites:
                site_yields = yields.get(site, {})
                if a not in site_yields or b not in site_yields:
                    continue
                yield_a = site_yields[a]
                yield_b = site_yields[b]
                if yield_a > yield_b:
                    winner = "a"
                    votes_a += 1
                elif yield_b > yield_a:
                    winner = "b"
                    votes_b += 1
                else:
                    winner = None
                comparisons.append(
                    SiteComparison(
                        site=site,
                        yield_a=yield_a,
                        yield_b=yield_b,
                        winner=winner,
                    )
                )

            if len(comparisons) < MIN_COMMON_SITES:
                outcome = "insufficient"
            elif votes_a > votes_b:
                outcome = "a_wins"
            elif votes_b > votes_a:
                outcome = "b_wins"
            else:
                outcome = "tie"

            pair = PairResult(
                a=a,
                b=b,
                common_sites=tuple(comparisons),
                votes_a=votes_a,
                votes_b=votes_b,
                outcome=outcome,
            )
            pairs.append(pair)
            outcomes[(a, b)] = pair

    edges: dict[str, tuple[str, ...]] = {variety: [] for variety in varieties}
    edge_lists: dict[str, list[str]] = {variety: [] for variety in varieties}
    for pair in pairs:
        winner = pair.winner
        loser = pair.loser
        if winner is not None and loser is not None:
            edge_lists[winner].append(loser)
    for variety in varieties:
        edges[variety] = tuple(sorted(edge_lists[variety]))

    cycle = _find_cycle(varieties, edges)
    if cycle is not None:
        steps = []
        for source, target in zip(cycle, cycle[1:]):
            key = (source, target) if source < target else (target, source)
            steps.append(CycleStep(source=source, target=target, pair=outcomes[key]))
        return AnalysisResult(
            varieties=varieties,
            sites=all_sites,
            active_sites=active_sites,
            invalidated_sites=invalidated_sites_sorted,
            pairs=tuple(pairs),
            outcomes=outcomes,
            edges=edges,
            status="cycle",
            order=None,
            orders=(),
            cycle=cycle,
            cycle_steps=tuple(steps),
        )

    lowest = _topological_order(varieties, edges, largest=False)
    highest = _topological_order(varieties, edges, largest=True)
    if len(lowest) != len(varieties) or len(highest) != len(varieties):
        raise RuntimeError("cycle detection and topological sort disagree")

    if lowest == highest:
        status = "unique"
        order: tuple[str, ...] | None = lowest
        orders: tuple[tuple[str, ...], ...] = (lowest,)
    else:
        status = "multiple"
        order = None
        orders = (lowest, highest)

    return AnalysisResult(
        varieties=varieties,
        sites=all_sites,
        active_sites=active_sites,
        invalidated_sites=invalidated_sites_sorted,
        pairs=tuple(pairs),
        outcomes=outcomes,
        edges=edges,
        status=status,
        order=order,
        orders=orders,
        cycle=None,
        cycle_steps=(),
    )


def _topological_order(
    varieties: tuple[str, ...], edges: dict[str, tuple[str, ...]], *, largest: bool
) -> tuple[str, ...]:
    """Kahn's algorithm, always taking the lexicographically smallest/largest source.

    The two extremes are enough to prove uniqueness: if more than one valid
    total order exists, these two orders must differ.  When the orders differ,
    both are valid witnesses for the reviewer.
    """

    rank = {variety: index for index, variety in enumerate(varieties)}
    indegree = {variety: 0 for variety in varieties}
    for losers in edges.values():
        for loser in losers:
            indegree[loser] += 1

    # heap entries are ranks (or negative ranks) so ordering is by variety name
    heap: list[int] = []
    for variety in varieties:
        if indegree[variety] == 0:
            heap.append(-rank[variety] if largest else rank[variety])
    heapq.heapify(heap)

    result: list[str] = []
    while heap:
        encoded = heapq.heappop(heap)
        index = -encoded if largest else encoded
        variety = varieties[index]
        result.append(variety)
        for loser in edges[variety]:
            indegree[loser] -= 1
            if indegree[loser] == 0:
                heapq.heappush(heap, -rank[loser] if largest else rank[loser])
    return tuple(result)


def _find_cycle(
    varieties: tuple[str, ...], edges: dict[str, tuple[str, ...]]
) -> tuple[str, ...] | None:
    """Return one directed cycle as ``A -> B -> ... -> A``, or None."""

    white, gray, black = 0, 1, 2
    color = {variety: white for variety in varieties}
    parent: dict[str, str] = {}

    for start in varieties:
        if color[start] != white:
            continue
        color[start] = gray
        stack: list[tuple[str, Iterable[str]]] = [(start, iter(edges[start]))]
        while stack:
            node, neighbours = stack[-1]
            advanced = False
            for neighbour in neighbours:
                if color[neighbour] == white:
                    color[neighbour] = gray
                    parent[neighbour] = node
                    stack.append((neighbour, iter(edges[neighbour])))
                    advanced = True
                    break
                if color[neighbour] == gray:
                    path = [neighbour]
                    current = node
                    while current != neighbour:
                        path.append(current)
                        current = parent[current]
                    path.append(neighbour)
                    path.reverse()
                    return tuple(path)
            if not advanced:
                color[node] = black
                stack.pop()
    return None

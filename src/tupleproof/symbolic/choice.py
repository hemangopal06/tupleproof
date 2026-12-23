"""How a query settles what SQL leaves open.

``ORDER BY price LIMIT 1`` has two right answers when two rows share the lowest price, and a real
engine returns whichever it happens to meet first. So a query does not turn a database into *an*
answer but into a set of allowed ones, and "the same answer" needs a more careful definition:

    a rewrite is safe when every answer it can give is one the original could also give.

Compiler writers call this refinement. It accepts a rewrite that adds a tie-breaker, and rejects
one that loses it.

Every construct that can meet a tie (LIMIT, ROW_NUMBER, DISTINCT ON, MySQL's loose GROUP BY) asks
the query's ``Choice`` for an ``Order`` over its rows and consults it only between rows that the
query's own sort keys leave equal. Swapping the ``Choice`` gives every possible behaviour:

* ``StorageOrder``: whatever is stored first. Cheap, and what most engines do on small tables.
* ``Free``: unknown numbers, so the solver decides. Stands for "any way the engine likes".
* ``Follow``: break ties the way the other query did. This is what proves most safe rewrites.
* ``Fixed``: a particular way, learned from a counterexample that turned out not to be one.
* ``Explore``: every way in turn, for one concrete database.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from itertools import combinations, islice
from math import prod

import z3

from ..errors import BudgetExceeded
from .logic import Bool, Num, and_, eq, lt, or_

#: Above this many tied candidates the solver cannot weigh every order in reasonable time.
MAX_FREE_ROWS = 40

#: ``tied(j, k)``: are rows j and k rivals that the query's sort keys do not separate?
Tied = Callable[[int, int], Bool]
#: Splits a group of tied rows into the parts whose order matters, as a list of sizes. ``LIMIT 1``
#: over five tied rows only cares which one comes first: ``[1, 4]``.
Parts = Callable[[list[int]], list[int]]


@dataclass(frozen=True)
class Reason:
    """The part of a query that a tie leaves open, in terms its author would recognise."""

    kind: str  # "limit" | "window" | "distinct" | "group"
    #: The ORDER BY keys that failed to separate the rows, or the ungrouped column.
    keys: str = ""


class Order:
    """A tie-breaker over the rows of one construct. No ranks means storage order."""

    def __init__(self, rank: list[Num] | None = None, reason: Reason | None = None) -> None:
        self.rank = rank
        self.reason = reason
        #: Where a row ends up once sort keys and tie-breaker are combined, set by the construct.
        self.place: Callable[[int], Num] | None = None
        self._first: dict[tuple[int, int], Bool] = {}

    def first(self, j: int, k: int) -> Bool:
        """Does row ``j`` go before row ``k``, given that the sort keys do not decide?"""
        if self.rank is None:
            return j < k
        if (j, k) not in self._first:
            a, b = self.rank[j], self.rank[k]
            self._first[j, k] = or_(lt(a, b), and_(eq(a, b), j < k))
        return self._first[j, k]

    def places(self, n: int) -> list[Num]:
        if self.place is not None:
            return [self.place(k) for k in range(n)]
        return list(range(n)) if self.rank is None else self.rank


class Choice:
    """Decides, for one run of one query, the order of rows that the query leaves tied."""

    def __init__(self) -> None:
        #: Every order handed out, with the number of rows it covers.
        self.made: list[tuple[int, Order]] = []

    def order(self, n: int, reason: Reason, tied: Tied, parts: Parts | None = None) -> Order:
        out = Order(self._ranks(n, tied, parts), reason)
        self.made.append((n, out))
        return out

    def _ranks(self, n: int, tied: Tied, parts: Parts | None) -> list[Num] | None:
        raise NotImplementedError


class StorageOrder(Choice):
    def _ranks(self, n: int, tied: Tied, parts: Parts | None) -> list[Num] | None:
        return None


class Free(Choice):
    def __init__(self, name: str) -> None:
        super().__init__()
        self.name = name

    def _ranks(self, n: int, tied: Tied, parts: Parts | None) -> list[Num] | None:
        if n > MAX_FREE_ROWS:
            raise BudgetExceeded("Too many rows can tie to consider every order.")
        return [z3.Int(f"{self.name}{len(self.made)}[{k}]") for k in range(n)]


class Follow(Choice):
    def __init__(self, other: Choice) -> None:
        super().__init__()
        self.waiting = list(other.made)

    def _ranks(self, n: int, tied: Tied, parts: Parts | None) -> list[Num] | None:
        for k, (size, order) in enumerate(self.waiting):
            if size == n:
                del self.waiting[k]
                return order.places(n)
        return None


class Fixed(Choice):
    def __init__(self, ranks: list[list[int]]) -> None:
        super().__init__()
        self.ranks = ranks

    def _ranks(self, n: int, tied: Tied, parts: Parts | None) -> list[Num] | None:
        at = len(self.made)
        return list(self.ranks[at]) if at < len(self.ranks) else None


class Explore(Choice):
    """Walks through every way of breaking the ties of one concrete database, one run at a time.

    Later ties can depend on how earlier ones were broken, so the ways form a tree. ``advance``
    moves to the next leaf by replaying the same decisions and changing the last one that has an
    alternative left.
    """

    def __init__(self, limit: int) -> None:
        super().__init__()
        self.limit = limit
        self.picks: list[int] = []
        self.options: list[int] = []
        #: Some group of tied rows had more orders than ``limit``, so not all were visited.
        self.cut_short = False
        #: What was open, over all runs so far.
        self.reasons: dict[Reason, None] = {}

    def order(self, n: int, reason: Reason, tied: Tied, parts: Parts | None = None) -> Order:
        at = len(self.made)
        out = super().order(n, reason, tied, parts)
        if self.options[at] > 1:
            self.reasons[reason] = None
        return out

    def advance(self) -> bool:
        self.made.clear()
        while self.picks and self.picks[-1] + 1 >= self.options[-1]:
            self.picks.pop()
            self.options.pop()
        if not self.picks:
            return False
        self.picks[-1] += 1
        return True

    def _ranks(self, n: int, tied: Tied, parts: Parts | None) -> list[Num] | None:
        at = len(self.made)
        groups = _tied_groups(n, tied)
        ways = [self._arrangements(g, parts(g) if parts else [1] * len(g)) for g in groups]
        if at == len(self.picks):
            self.picks.append(0)
            self.options.append(prod(len(w) for w in ways))
        pick = self.picks[at]
        rank: list[Num] = list(range(n))
        for group, way in zip(groups, ways, strict=True):
            pick, which = divmod(pick, len(way))
            for place, row in zip(group, way[which], strict=True):
                rank[row] = place
        return rank

    def _arrangements(self, group: list[int], sizes: list[int]) -> list[list[int]]:
        ways = list(islice(_arrange(group, sizes), self.limit + 1))
        if len(ways) > self.limit:
            self.cut_short = True
            ways.pop()
        return ways


def _tied_groups(n: int, tied: Tied) -> list[list[int]]:
    groups: list[list[int]] = []
    for k in range(n):
        home = next((g for g in groups if tied(g[0], k) is True), None)
        if home is None:
            groups.append([k])
        else:
            home.append(k)
    return [g for g in groups if len(g) > 1]


def _arrange(rows: list[int], sizes: list[int]) -> Iterator[list[int]]:
    """Every way to deal rows into consecutive parts of the given sizes, ignoring order inside a part."""
    if not rows:
        yield []
        return
    for part in combinations(rows, sizes[0]):
        rest = [r for r in rows if r not in part]
        for tail in _arrange(rest, sizes[1:]):
            yield [*part, *tail]


__all__ = ["Choice", "Explore", "Fixed", "Follow", "Free", "Order", "Reason", "StorageOrder"]

"""When do two symbolic results differ?

SQL results are bags: order is irrelevant unless asked for, and duplicates count. Two bags differ
when some row appears a different number of times in each. If both are known to be free of
duplicates it is enough that some row appears in one and not the other, which avoids counting and
is much easier on the solver.
"""

from __future__ import annotations

from collections.abc import Callable

from ..errors import Unsupported
from .interpreter import _tied
from .logic import Bool, and_, any_, count, eq, ite, not_, or_, total
from .relation import Relation, align
from .value import V, fingerprints, tuple_same


def _classes(r: Relation) -> list[tuple[tuple[V, ...], list[Bool]]]:
    """Rows grouped by identical terms: each class is one row value and its possible copies."""
    out: dict[tuple[object, ...], tuple[tuple[V, ...], list[Bool]]] = {}
    for row in r.rows:
        out.setdefault(fingerprints(row.cells), (row.cells, []))[1].append(row.present)
    return list(out.values())


def bags_differ(a: Relation, b: Relation, tick: Callable[[], None]) -> Bool:
    """``tick`` is called often enough to stop the work when time runs out."""
    a, b = align(a, b)
    xs, ys = _classes(a), _classes(b)
    across = []
    for x, _ in xs:
        tick()
        across.append([tuple_same(x, y) for y, _ in ys])
    in_a, in_b = [any_(c) for _, c in xs], [any_(c) for _, c in ys]
    missing = [and_(in_a[i], not_(any_(and_(in_b[j], across[i][j]) for j in range(len(ys))))) for i in range(len(xs))]
    extra = [and_(in_b[j], not_(any_(and_(in_a[i], across[i][j]) for i in range(len(xs))))) for j in range(len(ys))]
    if a.distinct and b.distinct:
        return or_(*missing, *extra)
    # A value on both sides must also appear equally often.
    count_a, count_b = [count(c) for _, c in xs], [count(c) for _, c in ys]
    uneven = []
    for i, (x, _) in enumerate(xs):
        tick()
        here = total(ite(tuple_same(x, o), count_a[k], 0) for k, (o, _) in enumerate(xs))
        there = total(ite(across[i][j], count_b[j], 0) for j in range(len(ys)))
        uneven.append(and_(in_a[i], not_(eq(here, there))))
    return or_(*missing, *extra, *uneven)


def order_differs(a: Relation, b: Relation) -> tuple[Bool, Bool]:
    """For two results that are equal as bags and both sorted: is some position different?

    Returns the difference and, separately, the ties that would make the order a free choice.
    """
    if a.order is None or b.order is None:
        raise Unsupported("comparing the order of an unsorted result")
    pa, pb = _positions(a), _positions(b)
    wrong = any_(
        and_(x.present, y.present, eq(pa[i], pb[j]), not_(tuple_same(x.cells, y.cells)))
        for i, x in enumerate(a.rows)
        for j, y in enumerate(b.rows)
    )
    return wrong, or_(loose(a), loose(b))


def _positions(r: Relation) -> list[object]:
    from .interpreter import _before

    assert r.order is not None
    out = []
    for i in range(len(r.rows)):
        ahead = count(
            and_(o.present, or_(_before(r.order[j], r.order[i]), and_(_tied(r.order[i], r.order[j]), j < i)))
            for j, o in enumerate(r.rows)
            if j != i
        )
        out.append(total([ahead]))
    return out


def loose(r: Relation) -> Bool:
    """Two different rows of a sorted result share their sort keys, so either may come first."""
    assert r.order is not None
    return any_(
        and_(
            x.present,
            y.present,
            _tied(r.order[i], r.order[j]),
            not_(tuple_same(x.cells, y.cells)),
        )
        for i, x in enumerate(r.rows)
        for j, y in enumerate(r.rows[:i])
    )

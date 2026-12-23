"""Aggregate and window functions over possible rows.

An aggregate sees a list of ``(member?, value)`` pairs. ``SUM`` adds "value if member, else 0" for
every pair, which is one linear expression covering every subset of rows at once. A window function
is an aggregate whose membership test also looks at the partition and the ordering.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from fractions import Fraction
from typing import Any

from sqlglot import exp

from ..errors import InvalidInput, Unsupported
from .arithmetic import over
from .choice import Order, Reason
from .interpreter import Interpreter, _before, _by_term, _tied, handles, only
from .logic import Bool, Num, all_, and_, any_, count, eq, ite, le, lt, not_, or_, total
from .relation import Context, GroupInput, SortKey
from .scalar import as_text
from .value import (
    NULL,
    NUMERIC,
    T,
    V,
    any_by_letter,
    as_real,
    boolean,
    choose,
    convert,
    default_of,
    known,
    less,
    note,
    refuse_labels,
    same,
    shared_scale,
    shared_sign,
    tuple_same,
)

Item = tuple[Bool, V]


def _argument(n: exp.Expression) -> tuple[exp.Expression | None, bool]:
    """The aggregated expression and whether DISTINCT was asked for."""
    arg = n.this
    if isinstance(arg, exp.Order):  # STRING_AGG(name, ',' ORDER BY id)
        if not isinstance(n, exp.GroupConcat):
            raise Unsupported(f"{n.sql_name()} with ORDER BY")
        arg = arg.this
    if isinstance(arg, exp.Distinct):
        if len(arg.expressions) != 1:
            if isinstance(n, exp.Count):
                return arg, True
            raise Unsupported("DISTINCT over several columns")
        return arg.expressions[0], True
    return arg, False


def _first_copies(items: list[Item]) -> list[Item]:
    """Keep one row per distinct non-NULL value."""
    items = _by_term(items)
    out = []
    for k, (p, v) in enumerate(items):
        seen = any_(and_(q, not_(w.null), eq(v.val, w.val)) for q, w in items[:k])
        out.append((and_(p, not_(v.null), not_(seen)), v))
    return out


def reduce(i: Interpreter, n: exp.Expression, items: list[Item], distinct: bool) -> V:
    """Combine the member rows' values into the aggregate's result."""
    if isinstance(n, exp.Count):
        if isinstance(n.this, exp.Star):
            return V(T.INT, False, i.note_small(count(p for p, _ in items), len(items)), wide=True)
        if distinct:
            items = _first_copies(items)
        got = [and_(p, not_(v.null)) for p, v in items]
        return V(T.INT, False, i.note_small(count(got), len(items)), wide=True)
    if isinstance(n, exp.CountIf):
        hits = [and_(p, v.truth().t) for p, v in items]
        return V(T.INT, False, i.note_small(count(hits), len(items)), wide=True)

    items = [(and_(p, not_(v.null)), v) for p, v in items]
    # With nothing to combine the result is NULL, but still a NULL of some type.
    items = [(p, v) for p, v in items if p is not False] or [(False, v) for _, v in items if v.type is not T.NULL][:1]
    if not items:
        return V(T.REAL, True, Fraction(0)) if isinstance(n, exp.Avg) else NULL
    types = {v.type for _, v in items}
    if len(types) > 1:
        shared = T.REAL if types <= set(NUMERIC) else T.TS
        items = [(p, convert(v, shared)) for p, v in items]
    kind = items[0][1].type
    wide, floating = any(v.wide for _, v in items), any(v.floating for _, v in items)
    maybe_whole = any(v.maybe_whole for _, v in items)
    scale = shared_scale([v for _, v in items], i.dialect.decimals_widen)
    empty = not_(any_(p for p, _ in items))

    if isinstance(n, (exp.Sum, exp.Avg)):
        if kind is T.BOOL:
            if i.dialect.booleans_are_no_numbers:
                raise InvalidInput(
                    f"{i.dialect.label} has no {n.sql_name()} of booleans. Use COUNT(*) FILTER (WHERE ...)."
                )
            items = [(p, convert(v, T.INT)) for p, v in items]
            kind = T.INT
        if kind not in NUMERIC:
            raise Unsupported(f"{n.sql_name()} of", kind.value)
        if distinct:
            items = _first_copies(items)
        zero: Num = Fraction(0) if kind is T.REAL else 0
        amount = total([zero, *(ite(p, v.val, zero) for p, v in items)])
        if isinstance(n, exp.Sum):
            if kind is T.INT and wide and i.dialect.sums_of_bigint_are_decimals:
                return V(T.REAL, empty, as_real(amount), scale=0)
            return V(
                kind,
                empty,
                amount,
                wide=True,
                floating=floating,
                maybe_whole=maybe_whole,
                scale=scale,
                unsigned=None,  # to MySQL a sum of whole numbers is a decimal
            )
        if kind is T.INT and i.dialect.whole_averages:
            raise Unsupported(f"AVG of integers, which {i.dialect.label} makes an integer")
        size = i.note_small(count(p for p, _ in items), len(items))
        return V(
            T.REAL,
            empty,
            over(i, as_real(amount), size),
            floating=floating or i.dialect.divides_into_floats,
            scale=i.quotient_scale(items[0][1] if kind is T.INT else V(kind, False, 0, scale=scale, floating=floating)),
        )
    if isinstance(n, (exp.Min, exp.Max)):
        bigger = isinstance(n, exp.Max)
        if kind is T.BOOL and i.dialect.booleans_are_no_numbers:
            raise InvalidInput(f"{i.dialect.label} has no {n.sql_name()} of booleans. Use BOOL_OR or BOOL_AND.")
        by_letter = any_by_letter([v for _, v in items])
        best = V(kind, True, default_of(kind))
        for p, v in _by_term(items):
            better = less(best, v).t if bigger else less(v, best).t
            take = and_(p, or_(best.null, better))
            best = V(
                kind,
                and_(best.null, not_(p)),
                ite(take, v.val, best.val),
                wide=wide,
                floating=floating,
                maybe_whole=maybe_whole,
                scale=scale,
                by_letter=by_letter,
                unsigned=shared_sign([v for _, v in items]),
            )
        return best
    if isinstance(n, (exp.LogicalAnd, exp.LogicalOr)):
        ts = [(p, v.truth()) for p, v in items]
        if isinstance(n, exp.LogicalAnd):
            val = all_(or_(not_(p), t.t) for p, t in ts)
        else:
            val = any_(and_(p, t.t) for p, t in ts)
        return V(T.BOOL, empty, val)
    raise Unsupported(n.sql_name())


_BLACK_BOX_AGGREGATES: dict[type[exp.Expression], T] = {
    exp.GroupConcat: T.TEXT,
    exp.Stddev: T.REAL,
    exp.StddevPop: T.REAL,
    exp.StddevSamp: T.REAL,
    exp.Variance: T.REAL,
    exp.VariancePop: T.REAL,
    exp.Median: T.REAL,
}
#: What GROUP_CONCAT is called, where it is not STRING_AGG.
_JOINING_TEXTS = {"mysql": "GROUP_CONCAT", "sqlite": "GROUP_CONCAT", "redshift": "LISTAGG", "snowflake": "LISTAGG"}
#: One value has no spread to estimate, so for a single row these are NULL. The ..._POP versions give 0.
_NEED_TWO = (exp.Stddev, exp.StddevSamp, exp.Variance)


def aggregate(i: Interpreter, n: exp.Expression, ctx: Context, where: exp.Expression | None) -> V:
    g = ctx.group
    if g is None:
        raise Unsupported("an aggregate in this position", n.sql())
    if isinstance(n, (exp.First, exp.AnyValue)):
        return _any_value(i, n, ctx)
    black_box = _BLACK_BOX_AGGREGATES.get(type(n))
    arg, distinct = _argument(n)
    if black_box is not None and not isinstance(arg, exp.Expression):
        raise Unsupported(f"{n.sql_name()} of nothing")
    order = n.this if isinstance(n.this, exp.Order) else None
    if order is not None:
        note("ties in joined texts")
    elif isinstance(n, exp.GroupConcat):
        if _reads_sorted_rows(n):
            raise Unsupported("joining the texts of rows that a subquery has sorted")
        note("order of joined texts")
    values = _per_row(i, arg, g.source)
    members = list(g.members)
    if where is not None:
        tests = _per_row(i, where, g.source)
        members = [and_(m, t.truth().t) for m, t in zip(members, tests, strict=True)]
        i.branch(where, ctx, any_(members))
    items = list(zip(members, values, strict=True))
    if black_box is None:
        return reduce(i, n, items, distinct)
    # Same rows in, same result out: enough to prove rewrites that leave the call alone.
    if isinstance(n, exp.GroupConcat):
        items = [(p, as_text(i, v, arg)) for p, v in items]
    items = [(and_(p, not_(v.null)), v) for p, v in items]
    name = f"{type(n).__name__.lower()}{'/distinct' if distinct else ''}"
    keys: list[list[SortKey]] = [[] for _ in items]
    if order is not None:
        keys = _sort_keys_per_row(i, order, g.source)
        for k in keys[0] if keys else ():
            name += f"/by {k.value.type.name}{' desc' * k.descending}{' nulls first' * k.nulls_first}"
    parts: list[V] = []
    for (p, v), by in zip(items, keys, strict=True):
        for there, x in [(p, v), *((and_(p, not_(k.value.null)), k.value) for k in by)]:
            parts += [V(T.INT, False, ite(there, 1, 0)), V(x.type, False, ite(there, x.val, default_of(x.type)))]
    label = n.sql_name()
    if isinstance(n, exp.GroupConcat):
        label = _JOINING_TEXTS.get(i.dialect.name, "STRING_AGG")
        separator = n.args.get("separator")
        if separator is not None and not isinstance(separator, exp.Literal):
            raise Unsupported(f"{label} with a separator that is not a constant")
        # LISTAGG puts nothing between the texts if it is not told to, and the others a comma.
        name += f":{separator.name if separator is not None else '' if label == 'LISTAGG' else ','}"
    out = i.function(name, parts, black_box, label)
    if isinstance(n, _NEED_TWO):
        enough = le(2, count(p for p, _ in (_first_copies(items) if distinct else items)))
    else:
        enough = any_(p for p, _ in items)
    return V(out.type, not_(enough), out.val)


def _sort_keys_per_row(i: Interpreter, order: exp.Order, source: GroupInput) -> list[list[SortKey]]:
    if any(isinstance(o.this if isinstance(o, exp.Ordered) else o, exp.Literal) for o in order.expressions):
        raise Unsupported("joining texts in the order of a constant")  # to MySQL that is the number of an argument
    if id(order) not in source.sort_keys:
        keys = i._sort_keys(order, source.contexts)
        refuse_labels(*(k.value for row in keys for k in row))
        source.sort_keys[id(order)] = keys
    return source.sort_keys[id(order)]


def _reads_sorted_rows(n: exp.Expression) -> bool:
    """``STRING_AGG(name, ',')`` over ``(SELECT name FROM t ORDER BY id)`` counts on that order, which SQL does
    not promise and most databases keep."""
    for order in n.root().find_all(exp.Order):
        query = order.parent
        if isinstance(query, exp.Query) and not any(parent is query for parent in _above(n)):
            return True
    return False


def _above(n: exp.Expression) -> Iterator[exp.Expression]:
    while n.parent is not None:
        n = n.parent
        yield n


def _per_row(i: Interpreter, arg: Any, source: GroupInput) -> list[V]:
    """Evaluate an argument once on every input row, shared between all groups."""
    if not isinstance(arg, exp.Expression) or isinstance(arg, exp.Star):
        return [V(T.INT, False, 1)] * len(source.contexts)
    key = id(arg)
    if key not in source.cache:
        if isinstance(arg, exp.Distinct):
            source.cache[key] = _tuple_codes(i, arg, source)
        else:
            source.cache[key] = [i.value(arg, c) for c in source.contexts]
    return source.cache[key]


def _tuple_codes(i: Interpreter, arg: exp.Distinct, source: GroupInput) -> list[V]:
    """COUNT(DISTINCT a, b): number each distinct pair by the first row that holds it."""
    rows = [[i.value(e, c) for e in arg.expressions] for c in source.contexts]
    out = []
    for k, r in enumerate(rows):
        code: Num = k
        for j in range(k - 1, -1, -1):
            code = ite(tuple_same(r, rows[j]), j, code)
        out.append(V(T.INT, any_(v.null for v in r), code))
    return out


def _any_value(i: Interpreter, n: exp.Expression, ctx: Context) -> V:
    g = ctx.group
    assert g is not None
    values = _per_row(i, n.this, g.source)
    skips_nulls = not isinstance(n, exp.First) and not i.dialect.any_value_may_be_null
    if i.dialect.any_value_may_be_null is None and any(v.null is not False for v in values):
        raise Unsupported(f"ANY_VALUE in {i.dialect.label}, whose manual does not say what happens to NULLs")
    items = [(and_(m, not_(v.null)) if skips_nulls else m, v) for m, v in zip(g.members, values, strict=True)]
    if not items:
        return NULL
    got = any_(p for p, _ in items)
    out = i.any_of(g.source, items, n.this.name if isinstance(n.this, exp.Column) else n.sql())
    out = replace(out, null=or_(out.null, not_(got)))
    for p, v in _by_term(items):
        i.ties.append(and_(ctx.live, p, not_(same(out, v))))
    return out


@handles(exp.AggFunc, args="separator null_separator_is_empty")
def aggregate_call(i: Interpreter, n: exp.AggFunc, ctx: Context) -> V:
    return aggregate(i, n, ctx, None)


@handles(exp.Filter)
def filtered_aggregate(i: Interpreter, n: exp.Filter, ctx: Context) -> V:
    return aggregate(i, n.this, ctx, n.expression.this)


# ------------------------------------------------------------------- windows


@dataclass
class _Frame:
    """For one window: who shares my partition, who comes before me, who ties with me."""

    present: list[Bool]
    partner: list[list[Bool]]
    ahead: list[list[Bool]]
    tied: list[list[Bool]]
    ordered: bool
    #: Asks for the order of tied rows. Only called by functions whose result depends on it.
    settle: Callable[[], Order]

    def rank(self, k: int) -> Num:
        return total([1, *(ite(and_(self.partner[k][j], self.ahead[j][k]), 1, 0) for j in self._others(k))])

    def number(self, k: int) -> Num:
        """ROW_NUMBER. ``_note_ties`` records when it depended on a choice between tied rows."""
        order = self.settle()
        return total(
            [
                1,
                *(
                    ite(
                        and_(self.partner[k][j], or_(self.ahead[j][k], and_(self.tied[k][j], order.first(j, k)))),
                        1,
                        0,
                    )
                    for j in self._others(k)
                ),
            ]
        )

    def partners(self, k: int) -> Num:
        """How many rows share this row's partition, itself included."""
        return total([1, *(ite(self.partner[k][j], 1, 0) for j in self._others(k))])

    def _others(self, k: int) -> list[int]:
        return [j for j in range(len(self.present)) if j != k]


def _frame(i: Interpreter, n: exp.Window, ctx: Context) -> _Frame:
    assert ctx.peers is not None
    rows = ctx.peers.rows
    partition, order, _ = _window_parts(n)
    groups = [[i.value(e, c) for e in partition] for _, c in rows]
    keys: list[list[SortKey]] = i._sort_keys(order, [c for _, c in rows])
    present = [p for p, _ in rows]
    size = range(len(rows))
    partner = [[and_(present[j], tuple_same(groups[k], groups[j])) for j in size] for k in size]
    ahead = [[_before(keys[j], keys[k]) for k in size] for j in size]
    tied = [[_tied(keys[k], keys[j]) for j in size] for k in size]
    i.check_budget()
    peers = ctx.peers
    name = " ".join(e.sql() for e in [*partition, *([order] if order else [])])

    def settle() -> Order:
        if name not in peers.orders:
            peers.orders[name] = i.choice.order(
                len(rows),
                Reason("window", i._keys_text(order)),
                lambda j, k: and_(present[j], partner[j][k], tied[j][k]),
            )
            peers.orders[name].place = frame.number
        return peers.orders[name]

    frame = _Frame(present, partner, ahead, tied, order is not None, settle)
    return frame


def _window_parts(n: exp.Window) -> tuple[list[exp.Expression], exp.Order | None, exp.Expression | None]:
    """PARTITION BY, ORDER BY and the frame. ``OVER w`` takes them from a WINDOW clause of the same SELECT, and
    ``OVER (w ROWS ...)`` adds to it."""
    mine = n.args.get("partition_by") or [], n.args.get("order"), n.args.get("spec")
    name = n.args.get("alias")
    if name is None:
        return mine
    select = n.find_ancestor(exp.Select)
    for w in (select.args.get("windows") or []) if select else []:
        if w.name == name.name:
            if w.args.get("alias") is not None:
                raise Unsupported("a named window that builds on another one")
            only(w, {"this", "partition_by", "order", "spec", "over"})
            return w.args.get("partition_by") or mine[0], mine[1] or w.args.get("order"), mine[2] or w.args.get("spec")
    raise Unsupported("a window name that is not defined", name.name)


@handles(exp.Window, args="partition_by order spec alias")
def window(i: Interpreter, n: exp.Window, ctx: Context) -> V:
    if ctx.peers is None:
        raise Unsupported("a window function in this position", n.sql())
    if id(n) not in ctx.peers.cache:
        ctx.peers.cache[id(n)] = _window(i, n, ctx)
    return ctx.peers.cache[id(n)][ctx.position]


def _window(i: Interpreter, n: exp.Window, ctx: Context) -> list[V]:
    assert ctx.peers is not None
    fn = n.this
    where: exp.Expression | None = None
    if isinstance(fn, exp.Filter):
        fn, where = fn.this, fn.expression.this
    if isinstance(fn, exp.IgnoreNulls):
        raise Unsupported("IGNORE NULLS")
    if isinstance(fn, exp.RespectNulls):
        fn = fn.this
    only(fn, {"this", "expression", "expressions", "offset", "default", "big_int"})
    only(n, {"this", "partition_by", "order", "spec", "alias", "over"})
    f = _frame(i, n, ctx)
    size = range(len(f.present))
    contexts = [c for _, c in ctx.peers.rows]

    unsigned = i.dialect.name == "mysql"
    if isinstance(fn, exp.Rank):
        return [V(T.INT, False, f.rank(k), wide=True, unsigned=unsigned) for k in size]
    if isinstance(fn, exp.DenseRank):
        return [V(T.INT, False, _dense_rank(f, k), wide=True, unsigned=unsigned) for k in size]
    if isinstance(fn, exp.RowNumber):
        _note_ties(i, f)
        return [V(T.INT, False, f.number(k), wide=True, unsigned=unsigned) for k in size]
    if isinstance(fn, (exp.Lag, exp.Lead)):
        return _neighbour(i, fn, f, contexts)

    membership = _membership(i, _window_parts(n)[2], f)
    if isinstance(fn, (exp.FirstValue, exp.LastValue)):
        _note_ties(i, f)
        values = [i.value(fn.this, c) for c in contexts]
        numbers = [f.number(k) for k in size]
        return [_edge(values, numbers, membership[k], isinstance(fn, exp.LastValue)) for k in size]
    if isinstance(fn, exp.NthValue):
        nth = fn.args.get("offset")
        if not isinstance(nth, exp.Literal) or not nth.name.isdigit() or int(nth.name) < 1:
            raise Unsupported("NTH_VALUE with a varying position")
        _note_ties(i, f)
        values = [i.value(fn.this, c) for c in contexts]
        numbers = [f.number(k) for k in size]
        return [_nth(values, numbers, membership[k], int(nth.name)) for k in size]
    if isinstance(fn, exp.PercentRank):
        return [_share(i, total([f.rank(k), -1]), total([f.partners(k), -1]), len(f.present)) for k in size]
    if isinstance(fn, exp.CumeDist):
        reached = [
            total([1, *(ite(and_(f.partner[k][j], or_(f.ahead[j][k], f.tied[k][j])), 1, 0) for j in size if j != k)])
            for k in size
        ]
        return [_share(i, reached[k], f.partners(k), len(f.present)) for k in size]
    if isinstance(fn, exp.Ntile):
        return _tiles(i, fn, f)
    if not isinstance(fn, exp.AggFunc):
        raise Unsupported("this window function", fn.sql())
    arg, distinct = _argument(fn)
    if isinstance(arg, exp.Distinct):
        raise Unsupported("COUNT(DISTINCT ...) over several columns in a window")
    if isinstance(arg, exp.Expression) and not isinstance(arg, exp.Star):
        values = [i.value(arg, c) for c in contexts]
    else:
        values = [V(T.INT, False, 1)] * len(contexts)
    if where is not None:
        tests = [i.truth(where, c).t for c in contexts]
        membership = [[and_(m, t) for m, t in zip(row, tests, strict=True)] for row in membership]
    out = []
    for k in size:
        i.check_budget()
        out.append(reduce(i, fn, list(zip(membership[k], values, strict=True)), distinct))
    return out


def _note_ties(i: Interpreter, f: _Frame) -> None:
    for k in range(len(f.present)):
        for j in range(k):
            i.ties.append(and_(f.present[k], f.partner[k][j], f.tied[k][j]))


def _dense_rank(f: _Frame, k: int) -> Num:
    """One more than the number of distinct sort keys ahead of this row."""
    ahead = []
    for j in range(len(f.present)):
        if j == k:
            continue
        repeated = any_(and_(f.partner[k][m], f.tied[j][m]) for m in range(j) if m != k)
        ahead.append(and_(f.partner[k][j], f.ahead[j][k], not_(repeated)))
    return total([1, *(ite(a, 1, 0) for a in ahead)])


def _neighbour(i: Interpreter, fn: exp.Expression, f: _Frame, contexts: list[Context]) -> list[V]:
    """LAG and LEAD: the row whose number is exactly ``offset`` away."""
    offset = 1
    if (given := fn.args.get("offset")) is not None:
        if not isinstance(given, exp.Literal) or not given.name.isdigit():
            raise Unsupported("LAG or LEAD by a varying offset")
        offset = int(given.name)
    if not f.ordered:
        raise Unsupported("LAG or LEAD without ORDER BY")
    _note_ties(i, f)
    step = -offset if isinstance(fn, exp.Lag) else offset
    values = [i.value(fn.this, c) for c in contexts]
    numbers = [f.number(k) for k in range(len(contexts))]
    fallback = fn.args.get("default")
    out = []
    for k, c in enumerate(contexts):
        other = i.value(fallback, c) if fallback is not None else NULL
        cases = []
        for j in range(len(contexts)):
            if j == k and offset != 0:
                continue
            there = and_(f.partner[k][j], eq(numbers[j], total([numbers[k], step])))
            cases.append((there, values[j]))
        if other.lit is not None and any(v.type not in (T.TEXT, T.NULL) for v in values):
            raise Unsupported("a quoted value where LAG or LEAD finds no row, next to values of another type")
        out.append(choose(cases, other))
    return out


def _edge(values: list[V], numbers: list[Num], members: list[Bool], last: bool) -> V:
    cases = []
    for j, v in enumerate(values):
        beaten = any_(
            and_(members[m], lt(numbers[j], numbers[m]) if last else lt(numbers[m], numbers[j]))
            for m in range(len(values))
            if m != j
        )
        cases.append((and_(members[j], not_(beaten)), v))
    return choose(cases, NULL)


def _nth(values: list[V], numbers: list[Num], members: list[Bool], nth: int) -> V:
    cases = []
    for j, v in enumerate(values):
        sooner = count(and_(members[m], lt(numbers[m], numbers[j])) for m in range(len(values)) if m != j)
        cases.append((and_(members[j], eq(sooner, nth - 1)), v))
    return choose(cases, NULL)


def _share(i: Interpreter, part: Num, whole: Num, limit: int) -> V:
    """A fraction of the partition; 0 when there is nothing to divide by."""
    size = i.note_small(whole, limit)
    return V(T.REAL, False, ite(eq(size, 0), Fraction(0), over(i, as_real(part), size)), floating=True)


def _tiles(i: Interpreter, fn: exp.Expression, f: _Frame) -> list[V]:
    """NTILE(n): n runs of near-equal length, the longer ones first."""
    if not isinstance(fn.this, exp.Literal) or not fn.this.name.isdigit() or int(fn.this.name) < 1:
        raise Unsupported("NTILE with a varying number of tiles")
    tiles, n = int(fn.this.name), len(f.present)
    if n > 12:
        raise Unsupported("NTILE over this many possible rows")
    _note_ties(i, f)
    out = []
    for k in range(n):
        number, size = f.number(k), f.partners(k)
        tile: Num = 1
        for rows in range(1, n + 1):
            each, longer = divmod(rows, tiles)
            for at in range(1, rows + 1):
                edge = longer * (each + 1)
                value = (at - 1) // (each + 1) + 1 if at <= edge else longer + (at - edge - 1) // each + 1
                tile = ite(and_(eq(size, rows), eq(number, at)), value, tile)
        out.append(V(T.INT, False, tile, unsigned=i.dialect.name == "mysql"))
    return out


def _membership(i: Interpreter, spec: exp.Expression | None, f: _Frame) -> list[list[Bool]]:
    """Which rows each row's frame contains."""
    size = range(len(f.present))
    if spec is None:
        if not f.ordered:
            return f.partner
        # The default frame ends at the current row *and everything tied with it*.
        return [[and_(f.partner[k][j], or_(f.ahead[j][k], f.tied[k][j])) for j in size] for k in size]
    only(spec, {"kind", "start", "start_side", "end", "end_side"})
    kind = str(spec.args.get("kind") or "RANGE").upper()
    low = _bound(spec.args.get("start"), spec.args.get("start_side"), -1)
    high = _bound(spec.args.get("end"), spec.args.get("end_side"), 1)
    if low is None and high is None:
        return f.partner
    if kind == "ROWS":
        _note_ties(i, f)
        numbers = [f.number(k) for k in size]

        def inside(k: int, j: int) -> Bool:
            after = True if low is None else le(total([numbers[k], low]), numbers[j])
            before = True if high is None else le(numbers[j], total([numbers[k], high]))
            return and_(f.partner[k][j], after, before)

        return [[inside(k, j) for j in size] for k in size]
    if kind != "RANGE" or low not in (None, 0) or high not in (None, 0):
        raise Unsupported(f"a {kind} frame with an offset")
    out = []
    for k in size:
        row = []
        for j in size:
            after = True if low is None else or_(f.ahead[k][j], f.tied[k][j])
            before = True if high is None else or_(f.ahead[j][k], f.tied[k][j])
            row.append(and_(f.partner[k][j], after, before))
        out.append(row)
    return out


def _bound(value: Any, side: str | None, _direction: int) -> int | None:
    """A frame edge as an offset from the current row; None means unbounded."""
    if value is None or str(value).upper() == "CURRENT ROW":
        return 0
    if str(value).upper() == "UNBOUNDED":
        return None
    if isinstance(value, exp.Literal) and value.name.isdigit():
        return int(value.name) * (-1 if str(side).upper() == "PRECEDING" else 1)
    raise Unsupported("a window frame with a varying bound")


__all__ = ["boolean", "known", "reduce"]

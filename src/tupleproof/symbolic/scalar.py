"""What each scalar expression means, one small function per SQL construct."""

from __future__ import annotations

import datetime as dt
import re
import struct
from dataclasses import replace
from fractions import Fraction
from functools import partial
from typing import Any

from sqlglot import exp

from ..dialects import READS_TEXT, YEAR_2000
from ..errors import InvalidInput, Unsupported
from ..schema import family_of, fraction_of, tick_of
from .arithmetic import floor, floor_div, int_div, over, round_to, scaled, times
from .blackbox import NotConcrete
from .calendar import day_number
from .interpreter import Interpreter, handles
from .logic import Bool, Num, all_, and_, any_, eq, iff, implies, is_const, ite, le, lt, neg, not_, or_, total
from .quoted import among_texts, is_written_out, read_literal
from .relation import Context
from .strings import successor
from .value import (
    AS_STORED,
    BELOW_ZERO,
    FALSE,
    MICROS_PER_DAY,
    NULL,
    NUMERIC,
    TIMES,
    TRUE,
    UNKNOWN,
    T,
    Truth,
    V,
    any_null,
    as_real,
    choose,
    convert,
    default_of,
    derive,
    equals,
    known,
    less,
    less_eq,
    places,
    same,
)

# ------------------------------------------------------------------ literals


@handles(exp.Literal, args="is_string")
def literal(i: Interpreter, n: exp.Literal, _: Context) -> V:
    if n.is_string:
        return text(i, n.this)
    number = Fraction(n.this)
    if number.denominator == 1 and re.fullmatch(r"\d+", n.this):
        return V(T.INT, False, int(number), wide=number >= 2**31)
    exponent = "e" in n.this.lower()
    scale = None if exponent else len(n.this.partition(".")[2])
    return V(T.REAL, False, number, floating=exponent and not i.dialect.decimal_functions, scale=scale)


def text(i: Interpreter, s: str) -> V:
    return V(T.TEXT, False, i.strings.code(s), lit=s)


@handles(exp.Null)
def null(*_: Any) -> V:
    return NULL


@handles(exp.Boolean)
def boolean_literal(_: Interpreter, n: exp.Boolean, __: Context) -> Truth:
    return TRUE if n.this else FALSE


@handles(exp.Column, args="table db catalog")
def column(i: Interpreter, n: exp.Column, ctx: Context) -> V:
    return i.column(n, ctx)


@handles(exp.Paren, exp.Alias, args="alias")
def wrapper(i: Interpreter, n: exp.Expression, ctx: Context) -> V | Truth:
    return i._evaluate(n.this, ctx)


@handles(exp.CurrentDate)
def current_date(i: Interpreter, _: exp.CurrentDate, __: Context) -> V:
    return V(T.DATE, False, i.now)


@handles(exp.CurrentTimestamp, exp.CurrentDatetime, exp.Localtimestamp)
def current_timestamp(i: Interpreter, n: exp.Expression, _: Context) -> V:
    if n.this is not None:
        raise Unsupported("the current time with a chosen precision or time zone")
    return V(T.TS, False, total([times(i, i.now, MICROS_PER_DAY), i.clock]))


# --------------------------------------------------- quoted text as other types


def _read(i: Interpreter, v: V, to: T) -> V:
    return read_literal(v, to, i.dialect)


def settle(i: Interpreter, vs: list[V], loose: bool = False) -> list[V]:
    """Give quoted values the type of what they are compared with.

    ``loose`` says that MySQL may compare it as text here, even next to a date.
    """
    _keep_booleans_apart(i, vs)
    target = next((v for v in vs if v.lit is None and v.type is not T.NULL), None)
    if target is None or target.type is T.TEXT:
        return vs
    return [v if v.lit is None else _beside(i, v, target, loose) for v in vs]


def _beside(i: Interpreter, v: V, target: V, loose: bool) -> V:
    d, s = i.dialect, v.lit or ""
    if target.type in TIMES:
        if d.name in ("postgres", "duckdb") and v.by_letter:
            raise InvalidInput(f"{d.label} does not compare text with a {target.type.value}. Cast {s!r} to one.")
        if target.by_letter:
            return among_texts(s, target.type, *_second_digits(i, target))
        unsure = loose or v.by_letter or target.by_letter is None
        if unsure and d.name == "mysql" and not is_written_out(s, target.type, target.scale, True):
            raise Unsupported("a quoted value that MySQL compares with some dates as text", repr(s))
        if d.name == "mysql" and target.type is T.DATE and ":" in s:
            return _read(i, v, T.TS)  # beside a moment, a date is its midnight. PostgreSQL drops the time instead
    elif d.keeps_stored_types:
        raise Unsupported(f"a number in quotes, which {d.label} does not always take for one", repr(s))
    return _read(i, v, target.type)


def _second_digits(i: Interpreter, v: V) -> tuple[int | None, bool]:
    """How many digits of a second's fraction a time is written with, and whether zeros count."""
    return (6, False) if i.dialect.keeps_stored_types else (v.scale, True)


def _keep_booleans_apart(i: Interpreter, vs: list[V]) -> None:
    if i.dialect.booleans_are_no_numbers and T.BOOL in (kinds := {v.type for v in vs}) and kinds & {*NUMERIC}:
        raise InvalidInput(f"{i.dialect.label} does not take a boolean for a number. Use TRUE and FALSE, or cast it.")


def _merge(i: Interpreter, nodes: list[exp.Expression], vs: list[V]) -> list[V]:
    """Give one type to the values from which CASE, COALESCE and the like pick one."""
    _keep_booleans_apart(i, vs)
    others = [v for v in vs if v.type not in (T.NULL, T.TEXT)]
    if any(v is _UNTYPED for v in vs) and any(v.lit is not None for v in vs):
        raise Unsupported("a quoted value next to a branch that is never reached")
    if not others or len(others) == sum(v.type is not T.NULL for v in vs):
        return vs
    d, first = i.dialect, others[0]
    texts = [v for v in vs if v.type is T.TEXT]
    as_written = first.type in TIMES and all(
        v.lit is not None and is_written_out(v.lit, first.type, *_second_digits(i, first)) for v in texts
    )
    if d.name == "mysql" and not as_written:  # COALESCE(price, '0') is text, and sorts 10 before 9
        out = []
        for n, v in zip(nodes, vs, strict=True):
            if v.type not in (T.NULL, T.TEXT):
                n.meta["becomes_text"] = True  # the translation to DuckDB has to do it too; see engines/duck.py
                v = as_text(i, v, n, "a value that MySQL turns into text")
            out.append(v)
        return out
    if d.keeps_stored_types and not as_written:
        raise Unsupported("numbers and text in the same place", f"{d.label} keeps the type of each")
    return [replace(_read(i, v, first.type), by_letter=as_written) if v.lit is not None else v for v in vs]


# ------------------------------------------------------------------ conditions


@handles(exp.And)
def conjunction(i: Interpreter, n: exp.And, ctx: Context) -> Truth:
    """``x <> 0 AND 100 / x > 5`` does not divide by zero: engines stop at a left side that is false."""
    a = i.truth(n.left, ctx)
    return FALSE if a.f is True else a & i.guarded(not_(a.f), lambda: i.truth(n.right, ctx), promised=False)


@handles(exp.Or)
def disjunction(i: Interpreter, n: exp.Or, ctx: Context) -> Truth:
    a = i.truth(n.left, ctx)
    if a.t is True:
        return TRUE
    b = i.guarded(not_(a.t), lambda: i.truth(n.right, ctx), promised=False)
    i.branch(n.left, ctx, a.t)
    i.branch(n.right, ctx, b.t)
    return a | b


@handles(exp.Xor)
def exclusive(i: Interpreter, n: exp.Xor, ctx: Context) -> Truth:
    a, b = i.truth(n.this, ctx), i.truth(n.expression, ctx)
    return (a & ~b) | (~a & b)


@handles(exp.Not)
def negation(i: Interpreter, n: exp.Not, ctx: Context) -> Truth:
    return ~i.truth(n.this, ctx)


_COMPARE = {
    exp.EQ: equals,
    exp.NEQ: lambda a, b: ~equals(a, b),
    exp.LT: less,
    exp.LTE: less_eq,
    exp.GT: lambda a, b: less(b, a),
    exp.GTE: lambda a, b: less_eq(b, a),
    exp.NullSafeEQ: lambda a, b: known(same(a, b)),
    exp.NullSafeNEQ: lambda a, b: known(not_(same(a, b))),
}


@handles(*_COMPARE)
def comparison(i: Interpreter, n: exp.Binary, ctx: Context) -> Truth:
    op = _COMPARE[type(n)]
    left, right = n.left, n.right
    if isinstance(left, (exp.Any, exp.All)):
        raise Unsupported("ANY or ALL on the left of a comparison")
    if isinstance(right, (exp.Any, exp.All)):
        return quantified(i, op, left, right, ctx)
    if isinstance(left, exp.Tuple) or isinstance(right, exp.Tuple):
        xs, ys = _items(i, left, ctx), _items(i, right, ctx)
        if not isinstance(n, (exp.EQ, exp.NEQ)):
            if i.dialect.rows_treat_null_as_value or type(left) is not type(right):  # one of them is a subquery
                raise Unsupported("ordering whole rows")
            return _in_order(i, op, less if isinstance(n, (exp.LT, exp.LTE)) else _COMPARE[exp.GT], xs, ys)
        out = _tuple_equals(i, xs, ys, written_out=True)
        return out if isinstance(n, exp.EQ) else ~out
    a, b = _meet(i, [left, right], [i.value(left, ctx), i.value(right, ctx)])
    return op(a, b)


def _items(i: Interpreter, n: exp.Expression, ctx: Context) -> list[V]:
    if isinstance(n, exp.Tuple):
        return [i.value(e, ctx) for e in n.expressions]
    return [i.value(n, ctx)]


def _tuple_equals(i: Interpreter, xs: list[V], ys: list[V], written_out: bool = False, loose: bool = False) -> Truth:
    if len(xs) != len(ys):
        raise InvalidInput("Rows of different widths cannot be compared.")
    whole_rows = written_out and len(xs) > 1 and i.dialect.rows_treat_null_as_value
    if whole_rows and any(
        (x.lit is None) != (y.lit is None) and x.type is not y.type for x, y in zip(xs, ys, strict=True)
    ):
        raise Unsupported(
            "a quoted value in a row that is compared as a whole", f"{i.dialect.label} compares text then"
        )
    pairs = [settle(i, [x, y], loose) for x, y in zip(xs, ys, strict=True)]
    if whole_rows:
        return known(all_(same(x, y) for x, y in pairs))
    out = TRUE
    for x, y in pairs:
        out = out & equals(x, y)
    return out


def _in_order(i: Interpreter, op: Any, strict: Any, xs: list[V], ys: list[V]) -> Truth:
    """``(a, b) > (1, 2)`` is ``a > 1 OR (a = 1 AND b > 2)``, also where something is NULL."""
    if len(xs) != len(ys):
        raise InvalidInput("Rows of different widths cannot be compared.")
    *before, last = (settle(i, [x, y]) for x, y in zip(xs, ys, strict=True))
    out: Truth = op(*last)
    for x, y in reversed(before):
        out = strict(x, y) | (equals(x, y) & out)
    return out


def quantified(i: Interpreter, op: Any, left: exp.Expression, q: exp.Expression, ctx: Context) -> Truth:
    inner = q.this
    if not isinstance(inner, (exp.Select, exp.Subquery, exp.SetOperation)):
        raise Unsupported("ANY or ALL over something other than a subquery")
    x = i.value(left, ctx)
    tests = [(r.present, op(*settle(i, [x, r.cells[0]]))) for r in i.subquery(inner, ctx).rows]
    if isinstance(q, exp.Any):
        return some(tests)
    return ~some([(p, ~t) for p, t in tests])


def some(tests: list[tuple[Bool, Truth]]) -> Truth:
    """True if one present test is true; false only if every present test is false."""
    return Truth(
        any_(and_(p, t.t) for p, t in tests),
        all_(or_(not_(p), t.f) for p, t in tests),
    )


@handles(exp.In, args="query")
def membership(i: Interpreter, n: exp.In, ctx: Context) -> Truth:
    left = _items(i, n.this, ctx)
    if query := n.args.get("query"):
        relation = i.subquery(query, ctx)
        if len(relation.names) != len(left):
            raise InvalidInput("The subquery after IN returns the wrong number of columns.")
        return some([(r.present, _tuple_equals(i, left, list(r.cells))) for r in relation.rows])
    out = FALSE
    if len(n.expressions) > 1 and not all(isinstance(e, (exp.Literal, exp.Neg)) for e in n.expressions):
        _refuse_huge(i, [n.this, *n.expressions])
    for e in n.expressions:
        out = out | _tuple_equals(i, left, _items(i, e, ctx), written_out=True, loose=_is_quoted(n.this, n.expressions))
    return out


def _refuse_huge(i: Interpreter, nodes: list[exp.Expression]) -> None:
    """In a list or a CASE, MySQL takes 18446744073709551615 for -1. It compares the bits and forgets the sign."""
    if i.dialect.name == "mysql":
        ranges = [_range(i, n) for n in nodes]
        if any(high >= 2**63 for _, high in ranges) and any(low < 0 for low, _ in ranges):
            raise Unsupported("a huge number next to a negative one in a list or a CASE", "MySQL mixes them up")


def _range(i: Interpreter, n: exp.Expression) -> tuple[int, int]:
    """Roughly between which numbers the value lies."""
    n = n.unnest()
    if isinstance(n, exp.Literal):
        return (0, int(n.name)) if n.is_int else (-1, 0)
    if isinstance(n, exp.Cast) and n.to.this in _UNSIGNED:
        return 0, 2**64 - 1
    if isinstance(n, exp.Column):
        limits = [t.column(n.name).limits or (-1, 0) for t in i.schema.tables.values() if n.name in t.names]
        return min((low for low, _ in limits), default=-1), max((high or 0 for _, high in limits), default=0)
    return -1, max((high for _, high in map(partial(_range, i), n.iter_expressions())), default=0)


@handles(exp.Exists)
def exists(i: Interpreter, n: exp.Exists, ctx: Context) -> Truth:
    return known(any_(r.present for r in i.subquery(n.this, ctx).rows))


@handles(exp.Between, args="low high symmetric")
def between(i: Interpreter, n: exp.Between, ctx: Context) -> Truth:
    nodes = [n.args[k] for k in ("this", "low", "high")]
    x, low, high = _meet(i, nodes, [i.value(e, ctx) for e in nodes], loose=_is_quoted(nodes[0], nodes[1:]))
    a, b = settle(i, [x, low])
    c, d = settle(i, [x, high])
    out = less_eq(b, a) & less_eq(c, d)
    if n.args.get("symmetric"):
        out = out | (less_eq(d, c) & less_eq(a, b))
    return out


@handles(exp.Is)
def is_(i: Interpreter, n: exp.Is, ctx: Context) -> Truth:
    right = n.expression
    if isinstance(right, exp.Null):
        return known(i.value(n.this, ctx).null)
    if isinstance(right, exp.Boolean):
        t = i.truth(n.this, ctx)
        return known(t.t if right.this else t.f)
    raise Unsupported("this use of IS", n.sql())


@handles(exp.Select, exp.SetOperation, exp.Subquery)
def scalar_subquery(i: Interpreter, n: exp.Expression, ctx: Context) -> V:
    """A subquery used as a value: NULL when empty, an error when it returns two rows."""
    r = i.subquery(n, ctx)
    if len(r.names) != 1:
        raise InvalidInput("A subquery used as a value must return one column.")
    if not r.rows:
        return NULL
    if not i.dialect.values_take_first_row:
        several = any_(and_(a.present, b.present) for k, a in enumerate(r.rows) for b in r.rows[k + 1 :])
        i.fail("a subquery used as a value returned more than one row", ctx, several)
    return choose([(row.present, row.cells[0]) for row in r.rows], NULL)


@handles(exp.Grouping)
def grouping(i: Interpreter, n: exp.Grouping, ctx: Context) -> V:
    """One bit per argument: 1 when this grouping set rolled it up."""
    if ctx.group is None:
        raise Unsupported("GROUPING() outside a grouped query")
    bits = 0
    for e in n.expressions:
        if e not in ctx.group.keys:
            raise InvalidInput("GROUPING() must name grouping expressions.")
        bits = bits * 2 + (e in ctx.group.rolled_up)
    return V(T.INT, False, bits)


# -------------------------------------------------------------------- choices


#: A branch that is never reached, and of which not even the type is known.
_UNTYPED = V(T.NULL, True, 0, by_letter=None)


def _type_of(i: Interpreter, node: exp.Expression, ctx: Context) -> V:
    """A NULL of the type a branch would have. The branch itself is never reached, but it still counts:
    ``CASE WHEN FALSE THEN 1.5 ELSE 3 END / 2`` is 1.5, not 1."""
    if node.find(exp.Select) is not None:
        return _UNTYPED
    try:
        v = i.guarded(False, partial(i.value, node, ctx))
    except (NotConcrete, Unsupported):
        return NULL
    return replace(v, null=True, lit=None)


@handles(exp.Case, args="ifs default")
def case(i: Interpreter, n: exp.Case, ctx: Context) -> V:
    subject = i.value(n.this, ctx) if n.this is not None else None
    if subject is not None:
        _refuse_huge(i, [n.this, *(branch.this for branch in n.args["ifs"])])
    cases: list[tuple[Bool, V]] = []
    nodes: list[exp.Expression] = []
    earlier: Bool = False
    for branch in n.args["ifs"]:
        if subject is None:
            hit = i.truth(branch.this, ctx).t
        else:
            value = i.value(branch.this, ctx)
            _refuse_unclear_case(i, subject, value)
            hit = equals(*settle(i, [subject, value], loose=subject.lit is not None)).t
        reached = and_(not_(earlier), hit)
        i.branch(branch, ctx, reached)
        node = branch.args["true"]
        nodes.append(node)
        cases.append(
            (hit, i.guarded(reached, partial(i.value, node, ctx)) if reached is not False else _type_of(i, node, ctx))
        )
        earlier = or_(earlier, hit)
    default = n.args.get("default")
    other = i.guarded(not_(earlier), lambda: i.value(default, ctx)) if default is not None else NULL
    values = _merge(i, [*nodes, default if default is not None else exp.Null()], [v for _, v in cases] + [other])
    return choose([(c, v) for (c, _), v in zip(cases, values, strict=False)], values[-1], i.dialect.case_widens)


def _refuse_unclear_case(i: Interpreter, subject: V, value: V) -> None:
    """MySQL has rules of its own for ``CASE x WHEN y`` when x is a date or time that it has computed."""
    if i.dialect.name != "mysql" or subject.type not in TIMES or subject.by_letter is False:
        return
    if value.lit is not None:
        same_either_way = is_written_out(value.lit, subject.type, subject.scale, True)
    else:
        same_either_way = subject.by_letter or value.type is subject.type or value.type not in TIMES
    if not same_either_way:
        raise Unsupported("a computed date or time in CASE x WHEN y, next to one that is written differently")


@handles(exp.If, args="true false")
def if_(i: Interpreter, n: exp.If, ctx: Context) -> V:
    hit = i.truth(n.this, ctx).t
    i.branch(n, ctx, hit)
    yes = i.guarded(hit, lambda: i.value(n.args["true"], ctx))
    other = n.args.get("false")
    no = i.guarded(not_(hit), lambda: i.value(other, ctx)) if other is not None else NULL
    yes, no = _merge(i, [n.args["true"], other if other is not None else exp.Null()], [yes, no])
    return choose([(hit, yes)], no, i.dialect.case_widens)


@handles(exp.Coalesce)
def coalesce(i: Interpreter, n: exp.Coalesce, ctx: Context) -> V:
    nodes = [n.this, *n.expressions]
    vs = _merge(i, nodes, [i.value(e, ctx) for e in nodes])
    return choose([(not_(v.null), v) for v in vs[:-1]], vs[-1], i.dialect.decimals_widen)


@handles(exp.Nullif)
def nullif(i: Interpreter, n: exp.Nullif, ctx: Context) -> V:
    a, b = i.value(n.this, ctx), i.value(n.expression, ctx)
    if a.lit is not None and b.type not in (T.TEXT, T.NULL) and i.dialect.name != "postgres":
        raise Unsupported("NULLIF of a quoted value and one of another type", "it gives back the text")
    a, b = settle(i, [a, b])
    if a.type in TIMES and i.dialect.name == "mysql":
        a = replace(a, by_letter=True)  # MySQL turns it into text
    if i.dialect.nullif_takes_common_type and a.type in NUMERIC and b.type in NUMERIC:
        a, b = _numbers(i, a, b)
        a = replace(a, floating=a.floating or b.floating)
    return replace(a, null=or_(a.null, equals(a, b).t), lit=None)


@handles(exp.Greatest, exp.Least, args="ignore_nulls")
def extreme(i: Interpreter, n: exp.Expression, ctx: Context) -> V:
    nodes = [n.this, *n.expressions]
    vs = _merge(i, nodes, [i.value(e, ctx) for e in nodes])
    out = vs[0]
    for v in vs[1:]:
        better = less(out, v).t if isinstance(n, exp.Greatest) else less(v, out).t
        if i.dialect.null_poisons_functions:
            pick = choose([(better, v)], out, i.dialect.decimals_widen)
            out = replace(pick, null=or_(out.null, v.null))
        else:
            out = choose([(or_(better, out.null), v)], out, i.dialect.decimals_widen)
    return out


# ----------------------------------------------------------------- arithmetic


def _numbers(i: Interpreter, a: V, b: V) -> tuple[V, V]:
    if i.dialect.dates_are_numbers:  # '1' + 1 is computed in floating point
        a, b = (v if v.lit is None else replace(convert(_read(i, v, T.REAL), T.REAL), floating=True) for v in (a, b))
    if i.dialect.booleans_are_no_numbers and T.BOOL in (a.type, b.type):
        raise InvalidInput(f"{i.dialect.label} does not compute with booleans. Cast them to INTEGER first.")
    a, b = settle(i, [a, b])
    t = T.REAL if T.REAL in (a.type, b.type) else T.INT
    for v in (a, b):
        if v.type not in (T.INT, T.REAL, T.NULL, T.BOOL):
            raise Unsupported("arithmetic on", v.type.value)
    return convert(a, t), convert(b, t)


def _date_as_number(i: Interpreter, node: exp.Expression, v: V) -> V:
    """MySQL's reading of a date next to a number. The mark tells the translation to DuckDB to do the same."""
    if v.type is not T.DATE:
        return v
    node.meta["date_as_number"] = True
    return V(T.INT, v.null, i.calendar.written(v.val))


def _is_quoted(x: exp.Expression, others: list[exp.Expression]) -> bool:
    """``'09:00' IN (opens, closes)`` compares text in MySQL, while ``'09:00' = opens`` compares times."""
    return len(others) > 1 and isinstance(x, exp.Literal) and bool(x.is_string)


def _meet(i: Interpreter, nodes: list[exp.Expression], vs: list[V], loose: bool = False) -> list[V]:
    """Give values a common footing before they are compared."""
    vs = settle(i, vs, loose)
    if i.dialect.dates_are_numbers and any(v.type in NUMERIC for v in vs) and any(v.type is T.DATE for v in vs):
        return [_date_as_number(i, n, v) for n, v in zip(nodes, vs, strict=True)]
    return vs


def _dates_in_sums(i: Interpreter, n: exp.Binary, a: V, b: V) -> tuple[V, V]:
    if T.DATE in (a.type, b.type):
        if i.dialect.dates_are_numbers:
            return _date_as_number(i, n.left, a), _date_as_number(i, n.right, b)
        if not i.dialect.dates_add_days:
            raise Unsupported(f"date arithmetic without INTERVAL in {i.dialect.label}")
    return a, b


@handles(exp.Add)
def add(i: Interpreter, n: exp.Add, ctx: Context) -> V:
    a, b = i.value(n.left, ctx), i.value(n.right, ctx)
    if T.INTERVAL in (a.type, b.type):
        return shift(i, b, a, 1) if a.type is T.INTERVAL else shift(i, a, b, 1)
    a, b = _dates_in_sums(i, n, a, b)
    if a.type is T.DATE and b.type is T.INT:
        return V(T.DATE, or_(a.null, b.null), total([a.val, b.val]))
    if b.type is T.DATE and a.type is T.INT:
        return V(T.DATE, or_(a.null, b.null), total([a.val, b.val]))
    a, b = _numbers(i, a, b)
    out = derive(a.type, or_(a.null, b.null), total([a.val, b.val]), a, b, scale=max(places(a, b) or [-1]))
    return _without_sign(i, out, a, b, ctx)


@handles(exp.Sub)
def subtract(i: Interpreter, n: exp.Sub, ctx: Context) -> V:
    a, b = i.value(n.left, ctx), i.value(n.right, ctx)
    if b.type is T.INTERVAL:
        return shift(i, a, b, -1)
    if T.DATE in (a.type, b.type) and i.dialect.dates_are_numbers and (a.lit or b.lit):
        raise Unsupported(
            "subtracting a quoted date", f"{i.dialect.label} takes it for the number of its year. Use DATEDIFF"
        )
    a, b = _dates_in_sums(i, n, *(settle(i, [a, b]) if T.DATE in (a.type, b.type) else (a, b)))
    if a.type is T.DATE and b.type is T.DATE:
        return V(T.INT, or_(a.null, b.null), total([a.val, neg(b.val)]))
    if a.type is T.DATE and b.type is T.INT:
        return V(T.DATE, or_(a.null, b.null), total([a.val, neg(b.val)]))
    a, b = _numbers(i, a, b)
    out = derive(a.type, or_(a.null, b.null), total([a.val, neg(b.val)]), a, b, scale=max(places(a, b) or [-1]))
    return _without_sign(i, out, a, b, ctx)


@handles(exp.Mul)
def multiply(i: Interpreter, n: exp.Mul, ctx: Context) -> V:
    a, b = _numbers(i, i.value(n.left, ctx), i.value(n.right, ctx))
    out = derive(a.type, or_(a.null, b.null), times(i, a.val, b.val), a, b, scale=sum(places(a, b) or [-1]))
    return _without_sign(i, out, a, b, ctx)


def _without_sign(i: Interpreter, out: V, a: V, b: V, ctx: Context) -> V:
    """In MySQL ``x - y`` has no sign if one of the two has none. Below zero, the query stops with an error."""
    if out.type is not T.INT or None in (a.unsigned, b.unsigned) or not (a.unsigned or b.unsigned):
        return out
    i.fail(BELOW_ZERO, ctx, and_(not_(out.null), lt(out.val, 0)))
    return replace(out, unsigned=True)


@handles(exp.Neg)
def negate(i: Interpreter, n: exp.Neg, ctx: Context) -> V:
    v = i.value(n.this, ctx)
    if v.type is T.INTERVAL:
        return V(T.INTERVAL, v.null, tuple(neg(x) for x in v.val))
    v, _ = _numbers(i, v, V(T.INT, False, 0))
    return derive(v.type, v.null, neg(v.val), v, scale=max(places(v) or [-1]))


def _zero_divisor(i: Interpreter, a: V, b: V, ctx: Context) -> Bool:
    """NULL condition of a quotient, noting the error most engines raise for a zero divisor."""
    zero = and_(not_(b.null), eq(b.val, 0))
    if i.dialect.zero_division_is_null:
        return or_(a.null, b.null, zero)
    i.fail("a division by zero", ctx, and_(not_(a.null), zero))
    return or_(a.null, b.null)


@handles(exp.Div)
def divide(i: Interpreter, n: exp.Div, ctx: Context) -> V:
    a, b = i.value(n.left, ctx), i.value(n.right, ctx)
    typed = T.NULL not in (a.type, b.type)
    a, b = _numbers(i, a, b)
    null = _zero_divisor(i, a, b, ctx)
    whole = a.type is T.INT and i.dialect.integer_division
    if typed:
        n.meta["integer_division"] = whole  # the translation to DuckDB needs to know; see engines/duck.py
    if whole:
        return V(T.INT, null, int_div(i, a.val, b.val), wide=a.wide or b.wide)
    return _quotient(i, null, a, b)


def _quotient(i: Interpreter, null: Bool, a: V, b: V) -> V:
    if i.dialect.keeps_stored_types and a.maybe_whole and b.maybe_whole:
        raise Unsupported(
            f"dividing a number that {i.dialect.label} may store as an integer",
            "3.00 in a DECIMAL column is stored as 3, and then 3 / 2 is 1. Multiply by 1.0 first",
        )
    floating = a.floating or b.floating or i.dialect.divides_into_floats
    return V(T.REAL, null, over(i, as_real(a.val), b.val), floating=floating, scale=i.quotient_scale(a))


@handles(exp.SafeDivide)
def safe_divide(i: Interpreter, n: exp.SafeDivide, ctx: Context) -> V:
    a, b = _numbers(i, i.value(n.this, ctx), i.value(n.expression, ctx))
    return _quotient(i, or_(a.null, b.null, eq(b.val, 0)), a, b)


@handles(exp.IntDiv)
def integer_divide(i: Interpreter, n: exp.IntDiv, ctx: Context) -> V:
    a, b = _numbers(i, i.value(n.this, ctx), i.value(n.expression, ctx))
    if a.type is not T.INT:
        raise Unsupported("integer division of decimals")
    out = derive(T.INT, _zero_divisor(i, a, b, ctx), int_div(i, a.val, b.val), a, b)
    return _without_sign(i, out, a, b, ctx)


@handles(exp.Mod)
def modulo(i: Interpreter, n: exp.Mod, ctx: Context) -> V:
    a, b = _numbers(i, i.value(n.this, ctx), i.value(n.expression, ctx))
    null = _zero_divisor(i, a, b, ctx)
    if a.type is not T.INT:
        rest = i.function("mod", [a, b], T.REAL)
        return derive(T.REAL, null, rest.val, a, b, scale=max(places(a, b) or [-1]))
    quotient = int_div(i, a.val, b.val)
    rest = replace(derive(T.INT, null, total([a.val, neg(times(i, quotient, b.val))]), a, b), unsigned=a.unsigned)
    # SQLite's MOD(7, 2) is 1.0 and its 7 % 2 is 1. The parser does not say which one this was.
    return convert(rest, T.REAL) if i.dialect.keeps_stored_types else rest


@handles(exp.Abs)
def absolute(i: Interpreter, n: exp.Abs, ctx: Context) -> V:
    v, _ = _numbers(i, i.value(n.this, ctx), V(T.INT, False, 0))
    return derive(v.type, v.null, ite(lt(v.val, 0), neg(v.val), v.val), v, scale=max(places(v) or [-1]))


@handles(exp.Sign)
def sign(i: Interpreter, n: exp.Sign, ctx: Context) -> V:
    v, _ = _numbers(i, i.value(n.this, ctx), V(T.INT, False, 0))
    out = V(T.INT, v.null, ite(lt(v.val, 0), -1, ite(eq(v.val, 0), 0, 1)))
    if "sign" not in i.dialect.floats_from:
        return out
    return replace(convert(out, T.REAL), floating=v.type is T.INT or v.floating)


def _untouched(i: Interpreter, function: str, v: V) -> V:
    """What ROUND, FLOOR and the like make of a whole number: the same number, but not always the same type."""
    if function not in i.dialect.floats_from:
        return v
    return replace(convert(v, T.REAL), floating=True, maybe_whole=False)


def _digits(i: Interpreter, n: exp.Expression | None, ctx: Context) -> int:
    if n is None:
        return 0
    v = i.value(n, ctx)
    if v.type is not T.INT or not is_const(v.val) or not -9 <= v.val <= 9:
        raise Unsupported("rounding to a number of digits that is not a small constant")
    return int(v.val)


@handles(exp.Round, args="decimals negative_decimals_are_zero")
def round_(i: Interpreter, n: exp.Round, ctx: Context) -> V:
    v, _ = _numbers(i, i.value(n.this, ctx), V(T.INT, False, 0))
    digits = _digits(i, n.args.get("decimals"), ctx)
    if n.args.get("negative_decimals_are_zero"):
        digits = max(digits, 0)
    if v.type is T.INT and digits >= 0:
        if n.args.get("decimals") is not None and i.dialect.decimal_functions:
            return replace(convert(v, T.REAL), scale=digits)
        return _untouched(i, "round", v)
    if v.floating and n.args.get("decimals") is not None and i.dialect.decimal_functions:
        raise Unsupported(f"ROUND(double precision, integer), which {i.dialect.label} lacks. Cast to NUMERIC first")
    to_even = v.floating and i.dialect.floats_round_to_even
    n.meta["rounding"] = "even" if to_even else "away"  # the translation to DuckDB does the same; see engines/duck.py
    if _has_no_more_than(i, v, digits):
        return replace(v, scale=_cut_scale(i, v, digits))
    rounded = round_to(i, as_real(v.val), digits, to_even)
    return V(T.REAL, v.null, rounded, floating=v.floating, scale=_cut_scale(i, v, digits))


def _has_no_more_than(i: Interpreter, v: V, digits: int) -> bool:
    """A price kept as DECIMAL(10, 2) does not change when it is rounded to two places."""
    known = places(v)
    return known is not None and known[0] <= digits and not i.dialect.keeps_stored_types


def _cut_scale(i: Interpreter, v: V, digits: int) -> int | None:
    """The places a decimal is written with after rounding. ``ROUND(1.5, 3)`` is 1.500 in PostgreSQL, else 1.5."""
    if i.dialect.decimal_functions:
        return max(digits, 0)
    known = places(v)
    return min(known[0], max(digits, 0)) if known else None


@handles(exp.Floor, exp.Ceil)
def floor_or_ceil(i: Interpreter, n: exp.Expression, ctx: Context) -> V:
    v, _ = _numbers(i, i.value(n.this, ctx), V(T.INT, False, 0))
    if v.type is T.INT:
        return _untouched(i, "floor" if isinstance(n, exp.Floor) else "ceil", v)
    val = floor(v.val) if isinstance(n, exp.Floor) else neg(floor(neg(v.val)))
    return derive(T.REAL, v.null, as_real(val), v, scale=0)


@handles(exp.Trunc, args="decimals")
def truncate(i: Interpreter, n: exp.Trunc, ctx: Context) -> V:
    v, _ = _numbers(i, i.value(n.this, ctx), V(T.INT, False, 0))
    digits = _digits(i, n.args.get("decimals"), ctx)
    p = Fraction(10) ** digits
    if v.type is T.INT and p >= 1:
        if n.args.get("decimals") is not None and i.dialect.decimal_functions:
            return replace(convert(v, T.REAL), scale=digits)
        return convert(v, T.REAL) if n.args.get("decimals") is not None else _untouched(i, "trunc", v)
    x = times(i, as_real(v.val), p)
    cut = ite(lt(x, Fraction(0)), neg(floor(neg(x))), floor(x))
    return derive(T.REAL, v.null, times(i, as_real(cut), 1 / p), v, scale=_cut_scale(i, v, digits))


@handles(exp.Pow)
def power(i: Interpreter, n: exp.Pow, ctx: Context) -> V:
    a, b = _numbers(i, i.value(n.this, ctx), i.value(n.expression, ctx))
    if is_const(b.val) and b.null is False and b.val in (0, 1, 2, 3):
        out: Any = Fraction(1)
        for _ in range(int(b.val)):
            out = times(i, out, as_real(a.val))
        return V(T.REAL, a.null, out, floating=_float_function(i, [a, b]))
    out = i.function("pow", [convert(a, T.REAL), convert(b, T.REAL)], T.REAL)
    whole = is_const(b.val) and Fraction(b.val).denominator == 1
    not_real = False if whole else lt(a.val, 0)
    infinite = and_(eq(a.val, 0), lt(b.val, 0))
    if i.dialect.keeps_stored_types:  # SQLite: 0 to the power of -1 is infinity
        out = replace(out, null=or_(out.null, and_(not_(out.null), not_real)))
    elif not i.dialect.has_infinity:
        i.fail("a power that has no real value", ctx, and_(not_(out.null), or_(not_real, infinite)))
    return replace(out, floating=_float_function(i, [a, b]))


def _float_function(i: Interpreter, args: list[V]) -> bool:
    """Is the result of SQRT, POWER and the like a floating-point number?"""
    return not (i.dialect.decimal_functions and any(a.type is T.REAL and not a.floating for a in args))


def _outside_its_domain(i: Interpreter, out: V, what: str, impossible: Bool, ctx: Context) -> V:
    """The logarithm of zero is NULL in some dialects, an error in others, and minus infinity in DuckDB."""
    impossible = and_(not_(out.null), impossible)
    if i.dialect.bad_input_is_null:
        return replace(out, null=or_(out.null, impossible))
    if not i.dialect.has_infinity:
        i.fail(what, ctx, impossible)
    return out


# --------------------------------------------------------------------- casts


@handles(exp.Cast, exp.TryCast, args="to")
def cast(i: Interpreter, n: exp.Cast, ctx: Context) -> V:
    v = i.value(n.this, ctx)
    kind = n.args["to"]
    try:
        to = family_of(kind, i.dialect.name)
    except InvalidInput:
        raise Unsupported("a cast to", kind.sql(i.dialect.name)) from None
    if v.type is T.NULL:
        return V(to, True, default_of(to))
    if to is T.BOOL and i.dialect.name == "mysql":
        raise InvalidInput("MySQL has no CAST AS BOOLEAN.")
    if i.dialect.keeps_stored_types and to in (*TIMES, T.BOOL):
        raise Unsupported(f"CAST AS {kind.sql()} in {i.dialect.label}", "it has no such type, and makes a number")
    if v.lit is not None and to is T.INT:
        v = _leading_number(i, v.lit)
    elif v.lit is not None and to is not T.TEXT:
        v = _read(i, v, to)
    elif v.type is T.TEXT and to is not T.TEXT:
        return _parsed(i, n, v, kind, to, ctx)
    return cast_value(i, v, kind, to, n, ctx)


def _leading_number(i: Interpreter, s: str) -> V:
    """``CAST('1.5' AS INTEGER)`` is 1 in MySQL, 2 in DuckDB, and an error in PostgreSQL."""
    if i.dialect.casts_read_leading_digits:
        digits = re.match(r"\s*([+-]?[0-9]+)", s)
        return V(T.INT, False, int(digits[1]) if digits else 0)
    if not re.fullmatch(r"\s*[+-]?[0-9]+\s*", s) and not i.dialect.casts_round_text:
        raise Unsupported("text that is not a whole number cast to an integer", repr(s))
    return _read(i, V(T.TEXT, False, 0, lit=s), T.REAL)


def _parsed(i: Interpreter, n: exp.Cast, v: V, kind: exp.DataType, to: T, ctx: Context) -> V:
    """Text read as a number or a date. Some texts cannot be, and what happens then is up to the dialect."""
    label = f"CAST AS {kind.sql()}"
    out = i.function(f"{to.name.lower()}_of_text", [v], to, label)
    if to in NUMERIC and i.dialect.casts_read_leading_digits:
        return out  # 'abc' is 0
    unreadable = i.function(f"not_a_{to.name.lower()}", [v], T.BOOL, label)
    bad = and_(not_(v.null), unreadable.val)
    if isinstance(n, exp.TryCast) or i.dialect.bad_input_is_null:
        return replace(out, null=or_(out.null, bad))
    i.fail(f"text that cannot be read as {kind.sql()}", ctx, bad)
    return out


def _whole(i: Interpreter, v: V, node: exp.Expression) -> Num:
    """A number as an integer. What happens to the fraction depends on the dialect."""
    rule = "even" if v.floating and i.dialect.float_casts_round_to_even else "away"
    inside = node.this.unnest()
    if i.dialect.casts_truncate:
        rule = "truncate"
    elif i.dialect.casts_look_inside and isinstance(inside, exp.Avg):
        rule = "even"
    elif i.dialect.casts_look_inside and isinstance(inside, exp.Cast) and v.floating:
        rule = "truncate"
    node.meta["rounding"] = rule
    if rule == "truncate":
        return ite(lt(v.val, Fraction(0)), neg(floor(neg(v.val))), floor(v.val))
    return floor(round_to(i, v.val, 0, rule == "even"))


_UNSIGNED = {exp.DataType.Type.UINT, exp.DataType.Type.UBIGINT}


def cast_value(i: Interpreter, v: V, kind: exp.DataType, to: T, node: exp.Expression, ctx: Context) -> V:
    if kind.this in _UNSIGNED and v.type in NUMERIC:
        whole = v.val if v.type is T.INT else _whole(i, v, node)
        if i.dialect.unsigned_wraps_around:
            return V(T.INT, v.null, ite(lt(whole, 0), total([whole, 2**64]), whole), wide=True, unsigned=True)
        i.fail("a negative number cast to an unsigned one", ctx, and_(not_(v.null), lt(whole, 0)))
        return V(T.INT, v.null, whole, wide=True)
    if to is T.REAL and v.type in (*NUMERIC, T.BOOL):
        v = convert(v, T.REAL)
        if kind.this in (exp.DataType.Type.DOUBLE, exp.DataType.Type.FLOAT):
            v = replace(v, floating=True, maybe_whole=False)
            return i.function("single_precision", [v], T.REAL, "CAST AS FLOAT") if _is_single(i, v, kind) else v
        scale = _cast_scale(i, kind)
        if scale is None:
            return replace(v, floating=False)
        if _has_no_more_than(i, v, scale):
            return replace(v, scale=scale)
        return V(T.REAL, v.null, round_to(i, v.val, scale), scale=scale)
    if to is T.TEXT:
        out = as_text(i, v, node, f"CAST AS {kind.sql()}")
        size = _text_width(i, kind)
        if size is None:
            return out
        return text(i, out.lit[:size]) if out.lit is not None else i.function(f"first_{size}", [out], T.TEXT)
    if to is T.INT:
        wide = kind.this in (exp.DataType.Type.BIGINT, exp.DataType.Type.INT128)
        if v.type is T.INT:
            if i.dialect.unsigned_wraps_around and _range(i, node)[1] >= 2**63:
                v = replace(v, val=ite(lt(v.val, 2**63), v.val, total([v.val, -(2**64)])))
            return replace(v, wide=wide, unsigned=False)
        if v.type is T.REAL:
            return V(T.INT, v.null, _whole(i, v, node), wide=wide)
    if v.type is to:
        return _cut_time(i, v, kind) if to in (T.TS, T.TIME) else v
    if to is T.INT and v.type is T.BOOL:
        return convert(v, T.INT)
    if to is T.BOOL and v.type in NUMERIC:
        return V(T.BOOL, v.null, not_(eq(v.val, 0)))
    if to is T.TS and v.type is T.DATE:
        return _cut_time(i, replace(convert(v, T.TS), scale=0), kind)
    if to is T.DATE and v.type is T.TS:
        return V(T.DATE, v.null, floor_div(v.val, MICROS_PER_DAY))
    if to is T.TIME and v.type is T.TS:
        return _cut_time(i, V(T.TIME, v.null, v.val % MICROS_PER_DAY, scale=v.scale), kind)
    raise Unsupported("this cast", f"{v.type.value} to {kind.sql()}")


def _is_single(i: Interpreter, v: V, kind: exp.DataType) -> bool:
    """Whether this cast keeps about seven digits, and the value may have more."""
    if kind.this is not exp.DataType.Type.FLOAT or i.dialect.keeps_stored_types:
        return False
    if kind.expressions and int(kind.expressions[0].name) > 24:
        return False
    if not is_const(v.val):
        return True
    few_digits = abs(v.val) < 10**6 and v.val * 1000 % 1 == 0  # MySQL writes six of them
    return not few_digits or Fraction(*struct.unpack("f", struct.pack("f", v.val))) != v.val


def _cut_time(i: Interpreter, v: V, kind: exp.DataType) -> V:
    """``CAST(x AS TIMESTAMP(0))`` rounds to whole seconds, and so does ``CAST(x AS DATETIME)`` in MySQL."""
    tick = tick_of(kind, v.type, i.dialect.name)
    scale = fraction_of(tick)
    if v.val % tick == 0 if is_const(v.val) else (6 if v.scale is None else v.scale) <= scale:
        zoned = kind.this in (exp.DataType.Type.TIMESTAMPTZ, exp.DataType.Type.TIMESTAMPLTZ, exp.DataType.Type.TIMETZ)
        # Written as text it would show the time zone.
        return replace(v, scale=None if zoned and i.dialect.name != "mysql" else scale)
    if v.type is T.TIME or i.dialect.name not in ("postgres", "mysql"):
        raise Unsupported("rounding a time to fewer decimal places")
    half = tick // 2
    if i.dialect.name == "mysql":
        return replace(v, val=times(i, floor_div(total([v.val, half]), tick), tick), scale=scale)
    since = total([v.val, -YEAR_2000])
    after = times(i, floor_div(total([since, half]), tick), tick)
    before = neg(times(i, floor_div(total([neg(since), half]), tick), tick))
    return replace(v, val=total([ite(le(0, since), after, before), YEAR_2000]), scale=scale)


def as_text(i: Interpreter, v: V, node: exp.Expression, label: str = "CAST AS TEXT", form: str = "") -> V:
    """A value written as text. ``form`` tells apart several ways of writing one type."""
    if v.type is T.NULL:
        return V(T.TEXT, True, 0)
    if v.type is T.TEXT:
        return replace(v, enum=False)
    if v.type is T.BOOL and i.dialect.booleans_are_numbers:
        node.meta["written_as_number"] = True  # the translation to DuckDB does the same; see engines/duck.py
        v = convert(v, T.INT)
    return i.function(f"text_of_{_shape(i, v, node)}{form}", [v], T.TEXT, label)


def _shape(i: Interpreter, v: V, node: exp.Expression) -> str:
    """Which "write as text" function applies to a value.

    1.5 is written ``1.5`` or ``1.50`` depending on the decimal places it carries, so equal numbers can
    have different texts. Where that is not certain nothing is claimed, by the prover or by DuckDB, which
    has rules of its own.
    """
    kind = v.type.name.lower()
    if v.type is T.REAL and i.dialect.keeps_stored_types:
        if v.maybe_whole:
            raise Unsupported(f"writing a number that {i.dialect.label} may store as an integer as text")
        node.meta["float_text"] = True
        return "real_float"
    if v.type is T.REAL and v.floating:
        node.meta["float_text"] = True  # PostgreSQL and MySQL write 3 where DuckDB writes 3.0
        return "real_float"
    if v.type in (T.REAL, T.TS) or (v.type is T.TIME and i.dialect.name == "mysql"):
        certain = v.scale is not None and v.scale >= 0 and i.dialect.tested
        if not certain:
            node.meta["unsure_text"] = True
        elif v.type is T.REAL:
            node.meta["places"] = v.scale  # the translation to DuckDB writes as many; see engines/duck.py
        elif i.dialect.name == "mysql":
            node.meta["second_places"] = v.scale
        if v.type is T.REAL and v.scale == AS_STORED and not is_const(v.val):
            return f"real_{_same_term(v)}"  # the places of a stored value are the row's own
        if not certain:
            raise Unsupported("writing this value as text, because the number of decimal places is not certain")
        if v.type is T.TS and i.dialect.name in ("postgres", "duckdb"):
            return kind  # they leave out zeros at the end of a second
        return f"{kind}_with_{v.scale}_places"
    return kind


def _text_width(i: Interpreter, kind: exp.DataType) -> int | None:
    """``CAST(x AS VARCHAR(5))`` keeps five characters, except in DuckDB and SQLite."""
    if i.dialect.name in ("duckdb", "sqlite"):
        return None
    if kind.this in (exp.DataType.Type.CHAR, exp.DataType.Type.NCHAR, exp.DataType.Type.BPCHAR) and i.dialect.pads_char:
        raise Unsupported(f"CAST AS {kind.sql()} in {i.dialect.label}, which pads with spaces")
    return int(kind.expressions[0].name) if kind.expressions else None


def _same_term(v: V) -> str:
    """A name that only the same term shares. Black boxes named after it are never assumed to agree."""
    return f"const_{v.val}" if is_const(v.val) else f"term_{v.val.get_id()}"


def _cast_scale(i: Interpreter, kind: exp.DataType) -> int | None:
    if kind.this not in (exp.DataType.Type.DECIMAL, exp.DataType.Type.BIGDECIMAL) or i.dialect.keeps_stored_types:
        return None  # SQLite reads DECIMAL(9, 2) as "a number" and ignores the 2
    params = [int(p.name) for p in kind.expressions]
    if params:
        return params[1] if len(params) > 1 else 0
    return {"duckdb": 3, "mysql": 0, "snowflake": 0}.get(i.dialect.name)


# ---------------------------------------------------------------------- text


#: Stand for % and _ in a pattern whose escapes have been worked out.
_MANY, _ONE = "\ue001", "\ue002"


def _read_pattern(pattern: str, escape: str) -> str:
    """The pattern with its wildcards replaced by characters no text contains, and its escapes resolved."""
    out, k = [], 0
    while k < len(pattern):
        c = pattern[k]
        if escape and c == escape and k + 1 < len(pattern):
            k += 1
            out.append(pattern[k])
        else:
            out.append(_MANY if c == "%" else _ONE if c == "_" else c)
        k += 1
    return "".join(out)


def _pattern_to_regex(pattern: str, ignore_case: bool) -> re.Pattern[str]:
    parts = [".*" if c == _MANY else "." if c == _ONE else re.escape(c) for c in pattern]
    return re.compile("".join(parts), re.DOTALL | (re.IGNORECASE if ignore_case else 0))


@handles(exp.Escape)
def escape(i: Interpreter, n: exp.Escape, ctx: Context) -> Truth:
    mark = n.expression
    if not isinstance(n.this, (exp.Like, exp.ILike)) or not isinstance(mark, exp.Literal) or len(mark.name) > 1:
        raise Unsupported("this use of ESCAPE", n.sql())
    out = _like(i, n.this, ctx, mark.name)
    return ~out if n.this.args.get("negate") else out


@handles(exp.Like, exp.ILike)
def like(i: Interpreter, n: exp.Expression, ctx: Context) -> Truth:
    return _like(i, n, ctx, i.dialect.like_escape)


def _like(i: Interpreter, n: exp.Expression, ctx: Context, escape: str) -> Truth:
    ignore_case = isinstance(n, exp.ILike) or i.dialect.like_ignores_case
    x, p = i.value(n.this, ctx), i.value(n.expression, ctx)
    if p.type is T.NULL or x.type is T.NULL:
        return UNKNOWN
    if x.type is not T.TEXT or p.type is not T.TEXT:
        raise Unsupported("LIKE on something other than text")
    if p.lit is None:
        return i.function(f"{'ilike' if ignore_case else 'like'}:{escape}", [x, p], T.BOOL).truth()
    if not p.lit.isascii() and (ignore_case or i.strings.ignore_case):
        raise Unsupported("LIKE that ignores the case of letters outside ASCII")
    if i.strings.ignore_case:
        ignore_case = False  # text is already folded, so the exact match below is the right one
    pattern = _read_pattern(i.strings.fold(p.lit), escape)
    regex = _pattern_to_regex(pattern, ignore_case)
    if x.lit is not None:
        if ignore_case and not x.lit.isascii():
            raise Unsupported("LIKE that ignores the case of letters outside ASCII")
        return TRUE if regex.fullmatch(i.strings.fold(x.lit)) else FALSE
    body = pattern.rstrip(_MANY)
    if not ignore_case and _ONE not in body and _MANY not in body:
        if body == pattern:
            holds = eq(x.val, i.strings.code(pattern))
        elif not body:
            holds = True
        else:
            holds = and_(le(i.strings.code(body), x.val), lt(x.val, i.strings.code(successor(body))))
        return Truth(and_(not_(x.null), holds), and_(not_(x.null), not_(holds)))
    v = i.function(f"{'ilike' if ignore_case else 'like'}:{pattern}", [x], T.BOOL)
    for s in i.strings.literals:
        # The pattern's truth is known for every literal in the queries, so say it.
        if s.isascii() or not ignore_case:
            i.know(v, implies(eq(x.val, i.strings.code(s)), iff(v.val, bool(regex.fullmatch(s)))))
    return v.truth()


@handles(exp.RegexpLike)
def regexp_like(i: Interpreter, n: exp.RegexpLike, ctx: Context) -> Truth:
    x, p = (as_text(i, i.value(e, ctx), e) for e in (n.this, n.expression))
    return i.function(":".join(["regexp_like", *_spellings(i, [x, p])]), [x, p], T.BOOL).truth()


@handles(exp.Lower, exp.Upper)
def change_case(i: Interpreter, n: exp.Expression, ctx: Context) -> V:
    v = i.value(n.this, ctx)
    if v.type is T.NULL:
        return v
    if v.type is not T.TEXT:
        raise Unsupported("LOWER or UPPER on something other than text")
    if i.strings.ignore_case:
        return replace(v, enum=False)
    lower = isinstance(n, exp.Lower)
    change = str.lower if lower else str.upper
    if v.lit is not None:
        if not v.lit.isascii():
            raise Unsupported("changing the case of letters outside ASCII, which databases do differently")
        return text(i, change(v.lit))
    out = i.function("lower" if lower else "upper", [v], T.TEXT)
    for s in i.strings.literals:
        if not s.isascii():
            continue
        if change(s) in i.strings.literals:
            i.know(out, implies(eq(v.val, i.strings.code(s)), eq(out.val, i.strings.code(change(s)))))
        if change(s) != s:  # an upper-case word is never the result of LOWER
            i.know(out, not_(eq(out.val, i.strings.code(s))))
    return out


@handles(exp.Concat, exp.DPipe, args="coalesce")
def concat(i: Interpreter, n: exp.Expression, ctx: Context) -> V:
    parts: list[exp.Expression] = []

    def flatten(e: exp.Expression) -> None:
        if isinstance(e, exp.DPipe):
            flatten(e.left)
            flatten(e.right)
        elif isinstance(e, exp.Paren):
            flatten(e.this)
        else:
            parts.append(e)

    operator = isinstance(n, exp.DPipe)
    if operator:
        flatten(n)
    else:
        parts = list(n.expressions)
    vs = _texts(i, parts, ctx, operator)
    d = i.dialect
    poison = operator or d.concat_is_poisoned or (d.null_poisons_functions and not d.concat_skips_null)
    if poison and any(v.type is T.NULL for v in vs):
        return V(T.TEXT, True, 0)
    vs = [v if v.type is T.TEXT else text(i, "") for v in vs]
    if not poison:
        vs = [v if v.null is False else V(T.TEXT, False, ite(v.null, 0, v.val)) for v in vs]
    return _joined(i, vs)


def _texts(i: Interpreter, parts: list[exp.Expression], ctx: Context, operator: bool) -> list[V]:
    # PostgreSQL: CONCAT(TRUE) is 't', and TRUE || '' is 'true'.
    short = "" if operator or i.dialect.name not in ("postgres", "redshift") else "_in_concat"
    vs = [(e, i.value(e, ctx)) for e in parts]
    return [v if v.type is T.NULL else as_text(i, v, e, form=short if v.type is T.BOOL else "") for e, v in vs]


def _joined(i: Interpreter, vs: list[V]) -> V:
    if all(v.lit is not None for v in vs):
        return text(i, "".join(v.lit or "" for v in vs))
    vs = [v for v in vs if v.lit != ""]
    return vs[0] if len(vs) == 1 else i.function("concat", vs, T.TEXT)


@handles(exp.ConcatWs, args="safe coalesce")
def concat_with_separator(i: Interpreter, n: exp.ConcatWs, ctx: Context) -> V:
    """CONCAT_WS leaves out each NULL, and its separator with it. Only a separator that is NULL makes it NULL."""
    if i.dialect.name not in ("postgres", "mysql", "duckdb", "sqlite"):
        raise Unsupported(f"CONCAT_WS in {i.dialect.label}")
    separator, *vs = _texts(i, list(n.expressions), ctx, operator=False)
    if separator.type is T.NULL:
        return V(T.TEXT, True, 0)
    so_far = V(T.TEXT, True, 0)  # NULL as long as there is nothing to put a separator behind
    for v in vs:
        if v.type is T.NULL or v.null is True:
            continue
        if so_far.null is True:
            so_far = v
            continue
        both = _joined(i, [replace(x, null=False) for x in (so_far, separator, v)])
        so_far = (
            both if so_far.null is False and v.null is False else choose([(v.null, so_far), (so_far.null, v)], both)
        )
    if so_far.lit is not None and separator.null is False:
        return so_far
    return V(T.TEXT, separator.null, ite(so_far.null, i.strings.code(""), so_far.val))


_BLACK_BOXES: dict[type[exp.Expression], T] = {
    exp.Length: T.INT,
    exp.StrPosition: T.INT,
    exp.Substring: T.TEXT,
    exp.SubstringIndex: T.TEXT,
    exp.Trim: T.TEXT,
    exp.Replace: T.TEXT,
    exp.Left: T.TEXT,
    exp.Right: T.TEXT,
    exp.Reverse: T.TEXT,
    exp.Initcap: T.TEXT,
    exp.SplitPart: T.TEXT,
    exp.Pad: T.TEXT,
    exp.MD5: T.TEXT,
    exp.RegexpReplace: T.TEXT,
    exp.RegexpSubstr: T.TEXT,
    exp.RegexpExtract: T.TEXT,
    exp.Repeat: T.TEXT,
    exp.Translate: T.TEXT,
    exp.FindInSet: T.INT,
    exp.Unicode: T.INT,
    exp.Sqrt: T.REAL,
    exp.Cbrt: T.REAL,
    exp.Exp: T.REAL,
    exp.Ln: T.REAL,
    exp.Log: T.REAL,
    exp.StartsWith: T.BOOL,
    exp.EndsWith: T.BOOL,
    exp.Contains: T.BOOL,
}


#: These can return NULL although no argument is NULL: MySQL's LPAD(x, 5, ''), SQLite's UNICODE(''), no match.
_SOMETIMES_NULL = (exp.Pad, exp.Unicode, exp.RegexpSubstr, exp.RegexpExtract, exp.Repeat)


@handles(*_BLACK_BOXES, args=" ".join(sorted({a for t in _BLACK_BOXES for a in t.arg_types})))
def black_box(i: Interpreter, n: exp.Expression, ctx: Context) -> V:
    """Functions the prover does not look inside. See ``Interpreter.function`` for why it is safe."""
    name = [type(n).__name__.lower()]
    args: list[V] = []
    floating = _BLACK_BOXES[type(n)] is T.REAL
    for key, arg in n.args.items():
        if isinstance(arg, exp.Expression) and not isinstance(arg, exp.Var):
            v = i.value(arg, ctx)
            if v.type is T.INTERVAL:
                raise Unsupported(n.sql_name(), "on an interval")
            if key in READS_TEXT.get(type(n), ()):
                v = as_text(i, v, arg)
            real = v.type is T.INT and _BLACK_BOXES[type(n)] is T.REAL
            floating = floating and not (v.type is T.REAL and not v.floating and i.dialect.decimal_functions)
            args.append(convert(v, T.REAL) if real else v)
            name.append(key)
        elif arg not in (None, False, []):
            name.append(f"{key}={arg}")
    name += _spellings(i, args)
    out = i.function(":".join(name), args, _BLACK_BOXES[type(n)])
    if isinstance(n, _SOMETIMES_NULL):
        out = replace(out, null=or_(out.null, i.function(":".join([*name, "null"]), args, T.BOOL).val))
    _know_prefixes(i, n, args, out)
    if isinstance(n, exp.Length) and args[0].type is T.TEXT:
        i.know(out, le(0, out.val), iff(eq(out.val, 0), eq(args[0].val, 0)))
    if isinstance(n, exp.Sqrt):
        out = _outside_its_domain(i, out, "the square root of a negative number", lt(args[0].val, 0), ctx)
    elif isinstance(n, (exp.Ln, exp.Log)):
        # LOG(base, x) and LOG(x, base) both exist, and base 1 is out too. NULL-or-not is left open there.
        bad = any_(le(a.val, 0) for a in args)
        if len(args) > 1:
            bad = or_(bad, i.function(":".join([*name, "undefined"]), args, T.BOOL).val)
        out = _outside_its_domain(i, out, "the logarithm of zero or a negative number", bad, ctx)
    return replace(out, floating=floating)


def _spellings(i: Interpreter, args: list[V]) -> list[str]:
    """Texts that count as equal in MySQL, such as 'Café' and 'cafe', can still have different lengths. REPLACE and
    REGEXP tell them apart, too. So equal inputs are no reason to expect equal outputs there, only the same input is.
    """
    return [_same_term(v) for v in args if v.type is T.TEXT and v.lit is None] if i.strings.ignore_case else []


def _know_prefixes(i: Interpreter, n: exp.Expression, args: list[V], out: V) -> None:
    """``LEFT(x, 2) = 'pa'`` asks the same thing as ``x LIKE 'pa%'``, so tell the solver."""
    if isinstance(n, exp.Left):
        size = args[1]
    elif isinstance(n, exp.Substring) and len(args) == 3 and args[1].val == 1:
        size = args[2]
    else:
        return
    if args[0].type is not T.TEXT or args[0].lit is not None or not is_const(size.val) or size.val < 1:
        return
    x = args[0].val
    for s in i.strings.given:
        if not s:
            continue
        if len(s) < size.val:
            i.know(out, iff(eq(out.val, i.strings.code(s)), eq(x, i.strings.code(s))))
        elif len(s) == size.val:
            inside = and_(le(i.strings.code(s), x), lt(x, i.strings.code(successor(s))))
            i.know(out, iff(eq(out.val, i.strings.code(s)), inside))
        else:
            i.know(out, not_(eq(out.val, i.strings.code(s))))


# ------------------------------------------------------------ dates and times

_UNIT_MICROS = {
    "HOUR": 3_600_000_000,
    "MINUTE": 60_000_000,
    "SECOND": 1_000_000,
    "MILLISECOND": 1_000,
    "MICROSECOND": 1,
}
_UNIT_MONTHS = {"MONTH": 1, "QUARTER": 3, "YEAR": 12}


def unit_of(n: exp.Expression | None) -> str:
    name = (n.name if n is not None else "DAY").upper()
    if name.startswith("WEEK("):
        raise Unsupported("a week that does not start on Monday")
    aliases = {"DAYS": "DAY", "D": "DAY", "MON": "MONTH", "Y": "YEAR", "HR": "HOUR", "MIN": "MINUTE", "SEC": "SECOND"}
    if name in aliases:
        return aliases[name]
    return name[:-1] if name.endswith("S") else name


def interval(i: Interpreter, amount: V, unit: str) -> V:
    """An interval as (months, days, microseconds), the way engines store it."""
    if amount.lit is not None:
        amount = _read(i, amount, T.INT)
    if amount.type is not T.INT:
        raise Unsupported("an interval that is not a whole number")
    k = amount.val
    if unit in ("MONTH", "QUARTER", "YEAR"):
        if not is_const(k):
            raise Unsupported("an interval of a varying number of months")
        return V(T.INTERVAL, amount.null, (k * {"MONTH": 1, "QUARTER": 3, "YEAR": 12}[unit], 0, 0))
    if unit in ("DAY", "WEEK"):
        return V(T.INTERVAL, amount.null, (0, k * 7 if unit == "WEEK" else k, 0))
    if unit in _UNIT_MICROS:
        return V(T.INTERVAL, amount.null, (0, 0, k * _UNIT_MICROS[unit]))
    raise Unsupported("an interval in", unit)


@handles(exp.Interval, args="unit")
def interval_literal(i: Interpreter, n: exp.Interval, ctx: Context) -> V:
    if i.dialect.name == "sqlite":
        raise InvalidInput("SQLite has no INTERVAL. Write DATE(day, '+1 day') instead.")
    amount, unit = n.this, n.args.get("unit")
    if unit is None:
        words = re.fullmatch(r"\s*(-?\d+)\s*([A-Za-z]+)\s*", amount.name) if amount else None
        if not words:
            raise Unsupported("an interval written this way", n.sql())
        return interval(i, V(T.INT, False, int(words[1])), unit_of(exp.var(words[2])))
    if amount is None:
        amount = exp.Literal.number(1)
    return interval(i, i.value(amount, ctx), unit_of(unit))


def shift(i: Interpreter, when: V, by: V, direction: int) -> V:
    """A date or timestamp moved by an interval."""
    if when.lit is not None:
        if i.dialect.name == "mysql":  # which gives text back, and reads it as a date again if need be
            when = _read(i, when, T.TS if by.val[2] != 0 else T.DATE)
            return replace(shift(i, when, by, direction), by_letter=None)
        when = _read(i, when, T.TS if by.val[2] != 0 else T.DATE)
    if when.type is T.NULL:
        return V(T.TS, True, 0)
    if when.type not in (T.DATE, T.TS):
        raise Unsupported("adding an interval to", when.type.value)
    months, days, micros = by.val
    if direction < 0:
        months, days, micros = neg(months), neg(days), neg(micros)
    null = or_(when.null, by.null)
    if when.type is T.DATE:
        day, clock = when.val, 0
    else:
        day = floor_div(when.val, MICROS_PER_DAY)
        clock = total([when.val, neg(times(i, day, MICROS_PER_DAY))])
    if months != 0:
        day = i.calendar.add_months(day, months)
    day = total([day, days])
    if i.dialect.dates_stay_dates and when.type is T.DATE and is_const(micros) and micros == 0:
        return V(T.DATE, null, day)
    scale = when.scale if when.type is T.TS else None
    return V(T.TS, null, total([times(i, day, MICROS_PER_DAY), clock, micros]), scale=scale)


@handles(
    exp.DateAdd,
    exp.DateSub,
    exp.TimestampAdd,
    exp.TimestampSub,
    exp.DatetimeAdd,
    exp.DatetimeSub,
    exp.TsOrDsAdd,
    args="unit",
)
def date_add(i: Interpreter, n: exp.Expression, ctx: Context) -> V:
    amount = n.expression
    by = i.value(amount, ctx)
    if by.type is not T.INTERVAL:
        by = interval(i, by, unit_of(n.args.get("unit")))
    back = isinstance(n, (exp.DateSub, exp.TimestampSub, exp.DatetimeSub))
    when = i.value(n.this, ctx)
    return shift(i, when, by, -1 if back else 1)


def as_day(i: Interpreter, v: V) -> V:
    """The calendar day of a date, a timestamp, or a quoted date."""
    if v.lit is not None:
        v = _read(i, v, T.TS)
    if v.type is T.TS:
        return V(T.DATE, v.null, floor_div(v.val, MICROS_PER_DAY))
    if v.type is T.NULL:
        return V(T.DATE, True, 0)
    if v.type is not T.DATE:
        raise Unsupported("a date function on", v.type.value)
    return v


@handles(exp.TsOrDsToDate, exp.Date)
def to_date(i: Interpreter, n: exp.Expression, ctx: Context) -> V:
    return as_day(i, i.value(n.this, ctx))


@handles(exp.Time)
def to_time(i: Interpreter, n: exp.Time, ctx: Context) -> V:
    v = i.value(n.this, ctx)
    if v.type is T.TS and i.dialect.name == "mysql":
        return V(T.TIME, v.null, v.val % MICROS_PER_DAY, scale=v.scale)
    if v.type is T.TIME:
        return v
    raise Unsupported("TIME of", v.type.value)


@handles(exp.TsOrDsToTimestamp, exp.TsOrDsToDatetime, exp.Timestamp, exp.Datetime)
def to_timestamp(i: Interpreter, n: exp.Expression, ctx: Context) -> V:
    if n.expression is not None:
        raise Unsupported("a timestamp with a time zone")
    v = i.value(n.this, ctx)
    v = _read(i, v, T.TS) if v.lit is not None else v
    if v.type is T.NULL:
        return V(T.TS, True, 0)
    return convert(v, T.TS)


def date_part(i: Interpreter, unit: str, v: V) -> V:
    if v.lit is not None:
        if unit in _UNIT_MICROS and ":" not in v.lit:
            raise Unsupported(f"the {unit.lower()} of", repr(v.lit))
        v = _read(i, v, T.TS)
    if v.type is T.NULL:
        return V(T.INT, True, 0)
    if i.dialect.parts_are_decimals:
        if unit == "SECOND" and v.type is not T.DATE:  # PostgreSQL keeps the fraction: 59.5
            within = v.val % 60_000_000
            return V(T.REAL, v.null, scaled(within, Fraction(1, 1_000_000)))
        return convert(_whole_part(i, unit, v), T.REAL)
    return _whole_part(i, unit, v)


def _whole_part(i: Interpreter, unit: str, v: V) -> V:
    if unit in _UNIT_MICROS:
        if v.type is T.DATE and i.dialect.name != "mysql":  # which may take 2024-01-31 for 20 minutes and 24 seconds
            return V(T.INT, v.null, 0)
        if v.type not in (T.TS, T.TIME):
            raise Unsupported(f"the {unit.lower()} of", v.type.value)
        per, size = {"HOUR": (24, 3600), "MINUTE": (60, 60), "SECOND": (60, 1)}.get(unit, (0, 0))
        if not per:
            raise Unsupported("EXTRACT of", unit)
        steps = floor_div(v.val, size * 1_000_000)
        return V(T.INT, v.null, steps % per)
    d = as_day(i, v)
    cal, day = i.calendar, d.val
    if unit == "YEAR":
        out = cal.year(day)
    elif unit == "MONTH":
        out = cal.month(day)
    elif unit == "QUARTER":
        out = floor_div(cal.month(day) - 1, 3) + 1
    elif unit in ("DAY", "DAYOFMONTH"):
        out = cal.day_of_month(day)
    elif unit in ("DOW", "DAYOFWEEK"):
        out = (day + 4) % 7 + (i.dialect.sunday if unit == "DAYOFWEEK" else 0)
    elif unit in ("ISODOW", "DAYOFWEEKISO"):
        out = (day + 3) % 7 + 1
    elif unit in ("DOY", "DAYOFYEAR"):
        out = day - cal.start_of("year", day) + 1
    else:
        raise Unsupported("EXTRACT of", unit)
    return V(T.INT, d.null, out)


@handles(exp.Extract, args="uses_session_timezone zero_based_dow")
def extract(i: Interpreter, n: exp.Extract, ctx: Context) -> V:
    return date_part(i, n.this.name.upper(), i.value(n.expression, ctx))


@handles(
    exp.Year,
    exp.Quarter,
    exp.Month,
    exp.Day,
    exp.DayOfMonth,
    exp.Hour,
    exp.Minute,
    exp.Second,
    exp.DayOfYear,
    exp.DayOfWeekIso,
)
def named_date_part(i: Interpreter, n: exp.Expression, ctx: Context) -> V:
    return date_part(i, type(n).__name__.upper(), i.value(n.this, ctx))


@handles(exp.DayOfWeek, args="zero_based")
def day_of_week(i: Interpreter, n: exp.DayOfWeek, ctx: Context) -> V:
    v = date_part(i, "DOW", i.value(n.this, ctx))
    # MySQL numbers Sunday 1; DuckDB numbers it 0.
    return V(T.INT, v.null, v.val + 1) if i.dialect.name == "mysql" else v


@handles(exp.DateTrunc, exp.TimestampTrunc, exp.DatetimeTrunc, args="unit input_type_preserved")
def date_trunc(i: Interpreter, n: exp.Expression, ctx: Context) -> V:
    unit = unit_of(n.args.get("unit"))
    v = i.value(n.this, ctx)
    if v.lit is not None:
        v = _read(i, v, T.TS)
    if unit in _UNIT_MICROS:
        v = convert(v, T.TS)
        size = _UNIT_MICROS[unit]
        return V(T.TS, v.null, times(i, floor_div(v.val, size), size))
    d = as_day(i, v)
    if unit == "DAY":
        day = d.val
    elif unit in ("WEEK", "MONTH", "QUARTER", "YEAR"):
        day = i.calendar.start_of(unit.lower(), d.val)
    else:
        raise Unsupported("DATE_TRUNC to", unit)
    return convert(V(T.DATE, d.null, day), T.TS)


@handles(exp.LastDay)
def last_day(i: Interpreter, n: exp.LastDay, ctx: Context) -> V:
    d = as_day(i, i.value(n.this, ctx))
    first = i.calendar.start_of_month(d.val)
    return V(T.DATE, d.null, i.calendar.add_months(first, 1) - 1)


@handles(exp.DateDiff, exp.TsOrDsDiff, args="unit date_part_boundary")
def date_diff(i: Interpreter, n: exp.Expression, ctx: Context) -> V:
    """Days, months or years between two dates, counted by the boundaries crossed."""
    unit = unit_of(n.args.get("unit"))
    a, b = as_day(i, i.value(n.this, ctx)), as_day(i, i.value(n.expression, ctx))
    null = or_(a.null, b.null)
    if unit == "DAY":
        return V(T.INT, null, total([a.val, neg(b.val)]))
    if n.args.get("date_part_boundary") is False:
        raise Unsupported("DATEDIFF in whole", unit)
    if unit == "MONTH":
        x, y = i.calendar.month_index(a.val), i.calendar.month_index(b.val)
    elif unit == "YEAR":
        x, y = i.calendar.year(a.val), i.calendar.year(b.val)
    else:
        raise Unsupported("DATEDIFF in", unit)
    return V(T.INT, null, total([x, neg(y)]))


@handles(exp.TimestampDiff, exp.DatetimeDiff, args="unit")
def timestamp_diff(i: Interpreter, n: exp.Expression, ctx: Context) -> V:
    """Whole units elapsed, discarding the remainder."""
    unit = unit_of(n.args.get("unit"))
    vs = [i.value(n.this, ctx), i.value(n.expression, ctx)]
    vs = [_read(i, v, T.TS) if v.lit is not None else v for v in vs]
    if any(v.type is T.NULL for v in vs):
        return V(T.INT, True, 0)
    a, b = (convert(v, T.TS) for v in vs)
    if unit in _UNIT_MONTHS and i.dialect.name == "mysql":
        return V(T.INT, or_(a.null, b.null), int_div(i, _whole_months(i, b, a), _UNIT_MONTHS[unit]))
    size = MICROS_PER_DAY if unit == "DAY" else _UNIT_MICROS.get(unit)
    if size is None:
        raise Unsupported("TIMESTAMPDIFF in", unit)
    return V(T.INT, or_(a.null, b.null), int_div(i, total([a.val, neg(b.val)]), size))


def _whole_months(i: Interpreter, start: V, end: V) -> Num:
    """From 31 January to 29 February no month has passed yet. Backwards, the same with a minus."""
    first, last = (as_day(i, v).val for v in (start, end))
    into, reached = (
        total([v.val, neg(times(i, i.calendar.start_of_month(day), MICROS_PER_DAY))])
        for v, day in ((start, first), (end, last))
    )
    begun = and_(le(start.val, end.val), lt(reached, into))
    begun_backwards = and_(lt(end.val, start.val), lt(into, reached))
    crossed = [i.calendar.month_index(last), neg(i.calendar.month_index(first))]
    return total([*crossed, ite(begun, -1, ite(begun_backwards, 1, 0))])


@handles(exp.TimeToStr, args="format")
def format_date(i: Interpreter, n: exp.TimeToStr, ctx: Context) -> V:
    """DATE_FORMAT and friends.

    The formatted text is a black box. For the common formats made of year, month and day it is one with a known
    inverse: the same text always comes from the same month (or day), and each literal in the queries is matched to
    the month it names. Any other format may show the time of day as well, so there the whole timestamp counts.
    """
    pattern = n.args["format"].name if isinstance(n.args.get("format"), exp.Literal) else None
    inputs = {"%Y-%m": "month", "%Y%m": "month", "%Y-%m-%d": "day", "%Y": "year"}
    v = i.value(n.this, ctx)
    d = as_day(i, v)
    if pattern not in inputs:
        if pattern is None:
            raise Unsupported("a date format that is not a constant")
        when = _read(i, v, T.TS) if v.lit is not None else v if v.type is T.TS else convert(d, T.TS)
        return i.function(f"format:{pattern}", [when], T.TEXT, "date formatting")
    level = inputs[pattern]
    cal = i.calendar
    x = d.val if level == "day" else cal.month_index(d.val) if level == "month" else cal.year(d.val)
    out = i.function(f"format:{pattern}", [V(T.INT, d.null, x)], T.TEXT, "date formatting")
    back = i.function(f"unformat:{pattern}", [out], T.INT, "date formatting")
    i.know(out, eq(back.val, x))
    for s in i.strings.literals:
        named = _read_formatted(s, pattern, cal.first)
        if named is None:
            i.know(out, not_(eq(out.val, i.strings.code(s))))
        else:
            i.know(out, iff(eq(out.val, i.strings.code(s)), eq(x, named)))
    return out


def _read_formatted(s: str, pattern: str, first_year: int) -> int | None:
    try:
        d = dt.datetime.strptime(s, pattern).date()
    except ValueError:
        return None
    if d.strftime(pattern) != s:
        return None
    if pattern == "%Y":
        return d.year
    if pattern == "%Y-%m-%d":
        return day_number(d)
    return (d.year - first_year) * 12 + d.month - 1


__all__ = ["any_null", "settle"]

"""SQL values as symbols, including NULL and three-valued logic.

A value is a pair: "is it NULL?" and "what is it if not?". A condition is also a pair: "is it
definitely true?" and "is it definitely false?". When neither holds it is UNKNOWN. Keeping both
halves makes NOT a swap and AND/OR one line each, and it makes the most common SQL trap
(``x <> 5`` silently dropping NULLs) fall out of the definitions instead of needing a special case.
"""

from __future__ import annotations

import datetime as dt
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from fractions import Fraction
from typing import TYPE_CHECKING, Any

import z3

from ..errors import InvalidInput, Unsupported
from ..schema import fraction_of
from ..types import T
from .logic import Bool, Num, Term, all_, and_, any_, eq, is_const, is_real, ite, le, lt, not_, or_

if TYPE_CHECKING:
    from ..dialects import Dialect
    from ..schema import Column
    from .strings import Strings

NUMERIC = (T.INT, T.REAL)
TIMES = (T.DATE, T.TS, T.TIME)
#: A decimal straight from a column that keeps whatever number of places each value was stored with.
AS_STORED = -2
MICROS_PER_DAY = 86_400_000_000


@dataclass(frozen=True, slots=True)
class Truth:
    """A three-valued condition: ``t`` is "definitely true", ``f`` is "definitely false"."""

    t: Bool
    f: Bool

    def __invert__(self) -> Truth:
        return Truth(self.f, self.t)

    def __and__(self, other: Truth) -> Truth:
        return Truth(and_(self.t, other.t), or_(self.f, other.f))

    def __or__(self, other: Truth) -> Truth:
        return Truth(or_(self.t, other.t), and_(self.f, other.f))

    @property
    def unknown(self) -> Bool:
        return and_(not_(self.t), not_(self.f))


TRUE = Truth(True, False)
FALSE = Truth(False, True)
UNKNOWN = Truth(False, False)


def known(cond: Bool) -> Truth:
    """A condition that is never UNKNOWN, such as ``IS NULL``."""
    return Truth(cond, not_(cond))


@dataclass(frozen=True, slots=True)
class V:
    """One SQL value. ``val`` is meaningless when ``null`` holds."""

    type: T
    null: Bool
    val: Any
    #: Source text of a quoted literal, kept so ``'2024-01-01'`` can still become a date.
    lit: str | None = None
    #: An 8-byte integer. PostgreSQL sums those as decimals, which changes what ``/`` does next.
    wide: bool = False
    #: A floating-point number. Some engines round those differently from decimals.
    floating: bool = False
    #: A decimal that may be stored as an integer, as 3.00 is in SQLite. There ``/ 2`` then drops the fraction.
    maybe_whole: bool = False
    #: Digits after the decimal point that a decimal is written with, as in 1.50, or those of the second in a
    #: timestamp. None when that is not certain, and ``AS_STORED`` when only the row knows.
    scale: int | None = None
    #: A value of an ENUM type, which databases sort by the order of its labels.
    enum: bool = False
    #: A date or time that the database compares with a quoted one letter by letter. In SQLite every one is text, and
    #: MySQL makes text of some that it computes. On a quoted value it means that it has left its query. None: it
    #: depends on how MySQL runs the query.
    by_letter: bool | None = False
    #: A whole number that MySQL keeps without a sign. A query that subtracts too much from it stops with an error.
    #: None: MySQL may have made a decimal of it, and those can always get below zero.
    unsigned: bool | None = False

    def truth(self) -> Truth:
        if self.type is T.NULL:
            return UNKNOWN
        if self.type is T.BOOL:
            return Truth(and_(not_(self.null), self.val), and_(not_(self.null), not_(self.val)))
        if self.type in NUMERIC:
            zero = eq(self.val, 0)
            return Truth(and_(not_(self.null), not_(zero)), and_(not_(self.null), zero))
        raise Unsupported("condition on a non-boolean value", self.type.value)


NULL = V(T.NULL, True, 0)


def stored(v: V, column: Column, dialect: Dialect) -> V:
    """The value as its column stores it."""
    maybe_whole = dialect.keeps_stored_types and not column.floating
    scale = column.scale
    if v.type is T.REAL and scale is None and not column.floating:
        scale = AS_STORED
    elif v.type in (T.TS, T.TIME) and (not column.zoned or dialect.name == "mysql"):
        scale = fraction_of(column.tick)
    return replace(
        v,
        wide=column.wide,
        floating=column.floating,
        maybe_whole=maybe_whole,
        scale=scale,
        enum=bool(column.labels),
        unsigned=column.unsigned and dialect.name == "mysql",
    )


def boolean(c: Truth) -> V:
    return V(T.BOOL, c.unknown, c.t)


def integer(x: Num) -> V:
    return V(T.INT, False, x)


def default_of(t: T) -> Term:
    return False if t is T.BOOL else Fraction(0) if t is T.REAL else 0


def micros(t: dt.time) -> int:
    return (t.hour * 3600 + t.minute * 60 + t.second) * 1_000_000 + t.microsecond


def encode(x: Any, t: T, strings: Strings) -> V:
    """A known value, as it comes out of a database."""
    if x is None:
        return V(t, True, default_of(t))
    if t is T.REAL:
        return V(t, False, Fraction(x))
    if t is T.TEXT:
        return V(t, False, strings.code(x))
    if t is T.DATE:
        return V(t, False, (x - dt.date(1970, 1, 1)).days)
    if t is T.TS:
        return V(t, False, (x.date() - dt.date(1970, 1, 1)).days * MICROS_PER_DAY + micros(x.time()))
    if t is T.TIME:
        return V(t, False, micros(x))
    return V(t, False, x)


def as_real(x: Num) -> Num:
    if is_const(x):
        return Fraction(x)
    return x if is_real(x) else z3.ToReal(x)


def common_type(a: T, b: T) -> T:
    """The type both sides are converted to before they are compared or combined."""
    if a is b:
        return a
    if a is T.NULL:
        return b
    if b is T.NULL:
        return a
    pair = {a, b}
    if pair <= {T.INT, T.REAL}:
        return T.REAL
    if pair == {T.DATE, T.TS}:
        return T.TS
    if pair <= {T.INT, T.BOOL}:
        return T.INT
    if pair <= {T.REAL, T.BOOL}:
        return T.REAL
    raise Unsupported("implicit conversion", f"{a.value} with {b.value}")


def convert(v: V, to: T) -> V:
    """An implicit, lossless conversion between compatible type families."""
    if v.type is to:
        return v
    if v.type is T.NULL:
        return V(to, True, default_of(to))
    if v.type is T.INT and to is T.REAL:
        return V(to, v.null, as_real(v.val), maybe_whole=True, scale=0)
    if v.type is T.DATE and to is T.TS:
        return V(to, v.null, v.val * MICROS_PER_DAY)
    if v.type is T.BOOL and to in NUMERIC:
        one, zero = (1, 0) if to is T.INT else (Fraction(1), Fraction(0))
        return V(to, v.null, ite(v.val, one, zero), maybe_whole=to is T.REAL, scale=0 if to is T.REAL else None)
    raise Unsupported("implicit conversion", f"{v.type.value} to {to.value}")


def unify(a: V, b: V) -> tuple[V, V]:
    t = _shared_type([a, b], compared=True)
    return convert(a, t), convert(b, t)


def _shared_type(vs: list[V], compared: bool = False) -> T:
    """The one type for values that are compared, or that end up in one place."""
    t, dated, by_letter = T.NULL, False, False
    for v in vs:
        t = common_type(t, v.type)
        dated = dated or v.type is T.DATE
        by_letter = by_letter or (v.by_letter is True if compared else v.by_letter is not False)
    if t is T.TS and dated and by_letter:
        raise Unsupported("a date next to a timestamp", "both are text here, so they never match. Use one kind")
    return t


class _Memory(threading.local):
    known: dict[tuple[int, int], tuple[Bool, V, V]] | None = None
    #: What the comparisons made so far depend on. The report has to mention it.
    notes: set[str] | None = None


_memory = _Memory()


@contextmanager
def remembering() -> Iterator[None]:
    """Build each "are these two values the same?" once while a pair of queries is being encoded.

    A join of five 4-row tables has over a thousand possible rows and half a million pairs of them,
    but only a handful of different values to compare.
    """
    before, _memory.known = _memory.known, {}
    try:
        yield
    finally:
        _memory.known = before


@contextmanager
def noting(notes: set[str]) -> Iterator[None]:
    """Collect in ``notes`` what the comparisons made meanwhile depend on: "text order", for example."""
    before, _memory.notes = _memory.notes, notes
    try:
        yield
    finally:
        _memory.notes = before


def note(what: str) -> None:
    if _memory.notes is not None:
        _memory.notes.add(what)


def refuse_labels(*vs: V) -> None:
    """Called for values that are about to be sorted."""
    if any(v.enum for v in vs):
        raise InvalidInput(
            "The answer depends on how an ENUM column is sorted. Databases go by the order of its labels, which is "
            "not supported here. Compare it with = or cast it to text."
        )


def putting_in_order(a: V, b: V) -> None:
    """Called before two values are sorted or compared with ``<``."""
    refuse_labels(a, b)
    if T.TEXT in (a.type, b.type) and not (is_const(a.val) and is_const(b.val)):
        note("text order")


def same(a: V, b: V) -> Bool:
    """``IS NOT DISTINCT FROM``: NULL matches NULL. Used for grouping, DISTINCT, and set operators."""
    known = _memory.known
    if known is None:
        return _same(a, b)
    key = (id(a), id(b))
    if key not in known:
        known[key] = _same(a, b), a, b  # holding on to both keeps their ids from being reused
    return known[key][0]


def _same(a: V, b: V) -> Bool:
    if a.type is T.NULL and b.type is T.NULL:
        return True
    a, b = unify(a, b)
    alike = eq(*_bare(a.val, b.val)) if a.type is T.REAL else eq(a.val, b.val)
    if a.null is False and b.null is False:
        return alike
    return or_(and_(a.null, b.null), and_(not_(a.null), not_(b.null), alike))


def _bare(a: Num, b: Num) -> tuple[Num, Num]:
    """Two whole numbers wrapped as decimals, without the wrapping. The solver is faster on integers."""

    def whole(x: Num) -> Num | None:
        if is_const(x):
            return int(x) if Fraction(x).denominator == 1 else None
        return x.arg(0) if z3.is_app_of(x, z3.Z3_OP_TO_REAL) else None

    if is_const(a) and is_const(b):
        return a, b
    x, y = whole(a), whole(b)
    return (a, b) if x is None or y is None else (x, y)


def _compare(a: V, b: V, op: Any) -> Truth:
    a, b = unify(a, b)
    if a.type is T.NULL:
        return UNKNOWN
    present = and_(not_(a.null), not_(b.null))
    holds = op(*_bare(a.val, b.val)) if a.type is T.REAL else op(a.val, b.val)
    return Truth(and_(present, holds), and_(present, not_(holds)))


def equals(a: V, b: V) -> Truth:
    return _compare(a, b, eq)


def less(a: V, b: V) -> Truth:
    putting_in_order(a, b)
    return _compare(a, b, lt)


def less_eq(a: V, b: V) -> Truth:
    putting_in_order(a, b)
    return _compare(a, b, le)


def choose(cases: list[tuple[Bool, V]], default: V, widen: bool = False) -> V:
    """The value of the first case whose condition holds, as CASE and COALESCE need.

    ``widen`` says that a decimal is written with the most places of any case, not with those of the case taken.
    """
    t = _shared_type([default, *(v for _, v in cases)])
    out = convert(default, t)
    null, val = out.null, out.val
    wide = default.wide or any(v.wide for _, v in cases)
    floating = default.floating or any(v.floating for _, v in cases)
    maybe_whole = out.maybe_whole
    for cond, v in reversed(cases):
        v = convert(v, t)
        null, val = ite(cond, v.null, null), ite(cond, v.val, val)
        maybe_whole = maybe_whole or v.maybe_whole
    vs = [v for v in (default, *(v for _, v in cases)) if v.type is not T.NULL]
    scale = shared_scale([convert(v, t) for v in vs], widen)
    return V(
        t,
        null,
        val,
        wide=wide,
        floating=floating,
        maybe_whole=maybe_whole,
        scale=scale,
        enum=any(v.enum for v in vs),
        by_letter=any_by_letter(vs),
        unsigned=shared_sign(vs),
    )


def any_by_letter(vs: list[V]) -> bool | None:
    return None if any(v.by_letter is None for v in vs) else any(v.by_letter for v in vs)


#: Why MySQL stops, where DuckDB goes on.
BELOW_ZERO = "an UNSIGNED number below zero"


def shared_sign(vs: list[V]) -> bool | None:
    """Where numbers with and without a sign meet, MySQL looks for a type that holds both."""
    kinds = {v.unsigned for v in vs}
    return kinds.pop() if len(kinds) == 1 else None if kinds else False


def alike(column: list[V], widen: bool = False) -> list[V]:
    """The values of one column, with the one type that a column has. ``VALUES (1), (2.5)`` holds no integer."""
    t = _shared_type(column)
    vs = [convert(v, t) for v in column]
    real = [v for v, given in zip(vs, column, strict=True) if given.type is not T.NULL]
    scale = shared_scale(real, True) if widen and t is T.REAL else None
    return [
        replace(
            v,
            wide=any(x.wide for x in vs),
            floating=any(x.floating for x in vs),
            maybe_whole=any(x.maybe_whole for x in vs),
            enum=any(x.enum for x in vs),
            by_letter=any_by_letter(vs),
            scale=scale if widen and t is T.REAL else v.scale,
            unsigned=shared_sign(real),
        )
        for v in vs
    ]


def shared_scale(vs: list[V], widen: bool) -> int | None:
    """How many places are written when any of these may be the value."""
    scales = {v.scale for v in vs}
    if len(scales) == 1 and scales != {AS_STORED}:
        return scales.pop()
    known = [k for k in scales if k is not None and k >= 0]
    return max(known) if widen and scales and len(known) == len(scales) else None


def derive(t: T, null: Bool, val: Any, *sources: V, scale: int | None = None) -> V:
    """A value computed from others, stored as wide and as inexactly as they are."""
    return V(
        t,
        null,
        val,
        wide=any(v.wide for v in sources),
        floating=any(v.floating for v in sources),
        maybe_whole=all(v.maybe_whole for v in sources),
        scale=scale,
        enum=any(v.enum for v in sources),
        unsigned=None if any(v.unsigned is None for v in sources) else False,
    )


def places(*vs: V) -> list[int] | None:
    """The digits after the decimal point of each value, or None if that is not certain for all of them."""
    known = [0 if v.type is T.INT else None if v.floating else v.scale for v in vs]
    return [k for k in known if k is not None] if all(k is not None and k >= 0 for k in known) else None


def tuple_same(xs: list[V] | tuple[V, ...], ys: list[V] | tuple[V, ...]) -> Bool:
    return all_(same(x, y) for x, y in zip(xs, ys, strict=True))


def any_null(vs: list[V]) -> Bool:
    return any_(v.null for v in vs)


def fingerprint(v: V) -> object:
    """Equal fingerprints mean the *same term*, hence the same value on every database.

    A join of four 3-row tables has 81 possible rows but only 3 different salaries. Grouping rows
    by fingerprint before comparing them turns thousands of solver terms into a handful.
    """
    if v.null is True:
        return None
    null = v.null if is_const(v.null) else v.null.get_id()
    val = ("const", v.val) if is_const(v.val) else v.val.get_id()
    return v.type, null, val


def fingerprints(vs: list[V] | tuple[V, ...]) -> tuple[object, ...]:
    return tuple(fingerprint(v) for v in vs)

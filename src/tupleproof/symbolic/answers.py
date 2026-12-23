"""Could a query have returned these rows, as far as the solver knows?

On known data the interpreter is compared with real engines, value by value. That does not reach what it treats as a
black box, such as the text that ``TO_CHAR`` makes. The solver is told a few facts about such a box, and a wrong one
would pass unnoticed. So here it goes the other way round: what a real engine returned has to be among the answers that
the facts leave open.
"""

from __future__ import annotations

import datetime as dt
import math
from collections.abc import Callable, Sequence
from decimal import Decimal
from fractions import Fraction
from typing import Any

import z3

from ..types import T
from .logic import Bool, and_, eq, le, not_
from .relation import Relation
from .value import MICROS_PER_DAY, V, micros

_EPOCH = dt.datetime(1970, 1, 1)


class Incomparable(Exception):
    """The engine hands this value over in a form that the solver's value cannot be compared with."""


def returned(r: Relation, rows: Sequence[tuple[Any, ...]], code: Callable[[str], int], slack: float) -> list[Bool]:
    """Conditions under which the symbolic result ``r`` is this bag of rows. ``slack`` allows for rounding."""
    out = [_exactly(len(rows), [row.present for row in r.rows])]
    for one in dict.fromkeys(rows):
        times = sum(all(_near(x, y, slack) for x, y in zip(one, other, strict=True)) for other in rows)
        same = [
            and_(row.present, *(_is(c, x, code, slack) for c, x in zip(row.cells, one, strict=True))) for row in r.rows
        ]
        out.append(_exactly(times, same))
    return out


def _exactly(n: int, conditions: list[Bool]) -> Bool:
    open_ = [c for c in conditions if not isinstance(c, bool)]
    left = n - sum(c is True for c in conditions)
    return z3.Sum([z3.If(c, 1, 0) for c in open_]) == left if open_ else left == 0


def _near(x: Any, y: Any, slack: float) -> bool:
    if isinstance(x, (float, Decimal)) and isinstance(y, (float, Decimal)):
        return abs(float(x) - float(y)) <= _room(float(x), slack)
    return bool(x == y)


def _room(x: float, slack: float) -> float:
    return slack * max(1.0, abs(x))


def _is(cell: V, x: Any, code: Callable[[str], int], slack: float) -> Bool:
    if x is None:
        return cell.null
    if cell.type is T.NULL:
        return False
    if cell.type is T.REAL:
        value = _number(x)
        room = Fraction(_room(float(value), slack))
        return and_(not_(cell.null), le(value - room, cell.val), le(cell.val, value + room))
    value = _plain(cell.type, x, code)
    return False if value is None else and_(not_(cell.null), eq(cell.val, value))


def _number(x: Any) -> Fraction:
    if isinstance(x, (bool, int, Decimal, float)) and math.isfinite(x):
        return Fraction(x)
    raise Incomparable(x)


def _plain(t: T, x: Any, code: Callable[[str], int]) -> Any:
    """The number or truth value that stands for ``x`` in a column of type ``t``, or None if there is none."""
    if t is T.TEXT and isinstance(x, str):
        return code(x)
    if t is T.BOOL and x in (0, 1):
        return bool(x)
    if t is T.INT:
        n = _number(x)
        return int(n) if n.denominator == 1 else None
    if isinstance(x, str) and t in (T.DATE, T.TS):
        try:
            x = dt.datetime.fromisoformat(x)
        except ValueError:
            raise Incomparable(x) from None
    if t is T.TIME and isinstance(x, dt.timedelta):  # as MySQL's driver has it
        return x // dt.timedelta(microseconds=1)
    if t is T.TIME and isinstance(x, dt.time):
        return micros(x)
    if t in (T.DATE, T.TS) and isinstance(x, dt.date):
        when = x if isinstance(x, dt.datetime) else dt.datetime(x.year, x.month, x.day)
        since = (when.replace(tzinfo=None) - _EPOCH) // dt.timedelta(microseconds=1)
        return since if t is T.TS else None if since % MICROS_PER_DAY else since // MICROS_PER_DAY
    raise Incomparable(x)

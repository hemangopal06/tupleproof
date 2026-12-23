"""Comparing answers that came back from a real engine."""

from __future__ import annotations

import datetime as dt
import math
import re
from collections import Counter
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from ..folding import fold

Row = tuple[Any, ...]


@dataclass(frozen=True)
class Result:
    """What one query returned, or the error it stopped with."""

    columns: tuple[str, ...] = ()
    rows: tuple[Row, ...] = ()
    error: str | None = None
    #: What the engine says to the query exactly as its author wrote it. The rows come from a tidied version, in
    #: which the parser may have repaired something that this engine does not accept.
    complaint: str | None = None

    @property
    def ok(self) -> bool:
        return self.error is None


def plain(v: Any) -> Any:
    """One representation per value, so 1, 1.0 and Decimal('1.00') compare equal."""
    if isinstance(v, float):
        if math.isnan(v) or math.isinf(v):
            return str(v)
        return int(v) if v.is_integer() and abs(v) < 1e15 else v
    if isinstance(v, Decimal):
        return int(v) if v == v.to_integral_value() else float(v)
    if isinstance(v, dt.datetime):
        return v.replace(tzinfo=None)
    if isinstance(v, dt.date):
        return dt.datetime(v.year, v.month, v.day)
    if isinstance(v, (list, dict, set)):
        return str(v)
    return v


def _close(a: Any, b: Any, tolerance: float) -> bool:
    if a is None or b is None:
        return a is b
    if isinstance(a, bool) or isinstance(b, bool):
        return a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return math.isclose(a, b, rel_tol=1e-9, abs_tol=tolerance)
    return type(a) is type(b) and a == b


def _rank(v: Any) -> tuple[int, Any]:
    if v is None:
        return (0, 0)
    if isinstance(v, (bool, int, float)):
        return (1, round(float(v), 6))
    return (2, str(v))


def _plain_row(r: Row, ignore_case: bool) -> Row:
    return tuple(fold(v) if ignore_case and isinstance(v, str) else plain(v) for v in r)


def same_rows(
    a: tuple[Row, ...],
    b: tuple[Row, ...],
    ordered: bool = False,
    ignore_case: bool = False,
    tolerance: float = 1e-9,
) -> bool:
    """Equal as bags (or as lists), allowing for floating-point noise. MySQL is the one that ignores case."""
    if len(a) != len(b):
        return False
    if _same_rows(a, b, ordered, ignore_case, tolerance):
        return True
    written = _write_dates(a, b) if ignore_case else None
    return written is not None and _same_rows(*written, ordered, ignore_case, tolerance)


def _write_dates(a: tuple[Row, ...], b: tuple[Row, ...]) -> tuple[tuple[Row, ...], tuple[Row, ...]] | None:
    """MySQL makes text of a date that meets a quoted one, as in ``COALESCE(day, '2024-01-31')``, and prints both alike.

    So where one answer has dates and the other has text, the dates are written out before they are compared.
    """

    def dated(column: Row) -> bool:
        return any(isinstance(v, (dt.date, dt.time)) for v in column)

    columns = zip(zip(*a, strict=True), zip(*b, strict=True), strict=False)
    mixed = {k for k, (x, y) in enumerate(columns) if dated(x) != dated(y)}
    if not mixed:
        return None

    def write(rows: tuple[Row, ...]) -> tuple[Row, ...]:
        return tuple(tuple(_written(v) if k in mixed else v for k, v in enumerate(r)) for r in rows)

    return write(a), write(b)


def _written(v: Any) -> Any:
    if isinstance(v, (dt.date, dt.time)):
        v = v.isoformat(sep=" ") if isinstance(v, dt.datetime) else v.isoformat()
    return re.sub(r"(:\d\d)(\.0+|(\.\d*[1-9])0+)$", r"\1\3", v) if isinstance(v, str) else v


def _same_rows(a: tuple[Row, ...], b: tuple[Row, ...], ordered: bool, ignore_case: bool, tolerance: float) -> bool:
    x = [_plain_row(r, ignore_case) for r in a]
    y = [_plain_row(r, ignore_case) for r in b]
    if ordered:
        return x == y or all(_row_close(p, q, tolerance) for p, q in zip(x, y, strict=True))
    if Counter(x) == Counter(y):
        return True

    def key(r: Row) -> list[tuple[int, Any]]:
        return [_rank(v) for v in r]

    try:
        pairs = zip(sorted(x, key=key), sorted(y, key=key), strict=True)
        return all(_row_close(p, q, tolerance) for p, q in pairs)
    except TypeError:
        return False


def _row_close(p: Row, q: Row, tolerance: float) -> bool:
    return len(p) == len(q) and all(_close(a, b, tolerance) for a, b in zip(p, q, strict=True))


def differ(a: Result, b: Result, ordered: bool = False, ignore_case: bool = False) -> bool:
    """Different answers from two queries that both ran. Errors are handled separately."""
    return a.ok and b.ok and not same_rows(a.rows, b.rows, ordered, ignore_case)


def only_in(a: tuple[Row, ...], b: tuple[Row, ...], ignore_case: bool = False) -> list[int]:
    """Positions of rows in ``a`` that have no partner in ``b``, for highlighting."""
    spare = Counter(_plain_row(r, ignore_case) for r in b)
    out = []
    for i, r in enumerate(a):
        k = _plain_row(r, ignore_case)
        if spare[k]:
            spare[k] -= 1
        else:
            out.append(i)
    return out

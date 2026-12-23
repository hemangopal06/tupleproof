"""What a quoted value means next to a value of another type.

``created >= '2024-01-31'`` compares dates in most databases, and texts in SQLite. ``COALESCE(price, '0')`` is a number
in PostgreSQL. In MySQL it is text, which sorts 10 before 9. Who reads what in which way is written down here.
"""

from __future__ import annotations

import datetime as dt
import re
from fractions import Fraction

from ..dialects import Dialect
from ..errors import InvalidInput, Unsupported
from .calendar import day_number
from .value import MICROS_PER_DAY, NUMERIC, T, V

_DAY = r"\s*([0-9]{4})-([0-9]{1,2})-([0-9]{1,2})"
_CLOCK = r"([0-9]{1,2}):([0-9]{2})(?::([0-9]{2})(?:\.([0-9]{1,6}))?)?\s*"
_NUMBER = r"\s*[+-]?([0-9]+(\.[0-9]*)?|\.[0-9]+)([eE][+-]?[0-9]{1,3})?\s*"


def parse_date(s: str, in_mysql: bool = False) -> int:
    m = re.fullmatch(_DAY + r"(?:[ T]00:00(?::00(?:\.0+)?)?)?\s*", s)
    if not m:
        raise Unsupported("a date written this way", repr(s))
    year, month, day = map(int, m.groups())
    if year == 0 and not in_mysql:
        raise Unsupported("the year 0", repr(s))
    # MySQL's TO_DAYS counts from year 0, which Python's calendar lacks. In MySQL it is no leap year.
    try:
        return day_number(dt.date(year or 1, month, day)) - (365 if year == 0 else 0)
    except ValueError:
        raise InvalidInput(f"{s!r} is not a real date.") from None


def parse_time(s: str) -> int:
    m = re.fullmatch(r"\s*" + _CLOCK, s)
    if not m:
        raise Unsupported("a time written this way", repr(s))
    hour, minute, second = (int(x or 0) for x in m.groups()[:3])
    if hour > 23 or minute > 59 or second > 59:
        raise Unsupported("a time written this way", repr(s))
    return (hour * 3600 + minute * 60 + second) * 1_000_000 + int((m[4] or "").ljust(6, "0"))


def parse_timestamp(s: str) -> int:
    m = re.fullmatch(f"({_DAY})[ T]({_CLOCK})", s)
    return parse_date(m[1]) * MICROS_PER_DAY + parse_time(m[5]) if m else parse_date(s) * MICROS_PER_DAY


def read_literal(v: V, to: T, d: Dialect) -> V:
    """``'2024-01-31'`` next to a date column is a date, not text."""
    s = v.lit
    if s is None or to in (T.TEXT, T.NULL):
        return v
    if to is T.DATE:
        return V(T.DATE, False, parse_date(s, d.name == "mysql"))
    if to is T.TS:
        return V(T.TS, False, parse_timestamp(s))
    if to is T.TIME:
        return V(T.TIME, False, parse_time(s))
    if to in NUMERIC:
        return _number(s, to, d)
    if to is T.BOOL and d.booleans_are_numbers:
        return _number(s, T.REAL, d)  # 'true' is 0 in MySQL
    if to is T.BOOL and s.strip().lower() in ("t", "true", "f", "false", "1", "0"):
        return V(T.BOOL, False, s.strip().lower() in ("t", "true", "1"))
    raise Unsupported("text used as another type", f"{s!r} as {to.value}")


def _number(s: str, to: T, d: Dialect) -> V:
    if not re.fullmatch(_NUMBER, s):
        raise Unsupported("text used as a number", repr(s))
    number = Fraction(s.strip())
    if number.denominator == 1 and (d.text_is_any_number or re.fullmatch(r"\s*[+-]?[0-9]+\s*", s)):
        return V(T.INT, False, int(number))
    if to is T.INT and not d.text_is_any_number:
        if d.name == "postgres":
            raise InvalidInput(f"{s!r} is not a whole number, and PostgreSQL does not compare it with one.")
        raise Unsupported("text used as a whole number", repr(s))  # DuckDB rounds it
    return V(T.REAL, False, number)


# ----------------------------------------------------------- letter by letter


def among_texts(s: str, kind: T, digits: int | None, zeros: bool) -> V:
    """Where a quoted text stands among the texts of all dates or times, for a database that compares those.

    ``'09:00'`` comes just before ``'09:00:00'``, and no time is written like that. So it becomes a time half a
    microsecond early, which lies between two others and equals none.

    ``digits`` is how many of the second's fraction are written, always (``zeros``) or only when it has any.
    """
    m = re.fullmatch(_SHAPES[kind], s)
    if not m or digits is None or s.isdigit():  # SQLite takes '2024' for a number, and no text is below a number
        raise Unsupported("comparing dates or times letter by letter with", repr(s))
    whole, _, fraction = s.partition(".")
    full = "0001-01-01 00:00:00" if kind is T.TS else "00:00:00" if kind is T.TIME else "0001-01-01"
    day_only = kind is T.DATE
    after = day_only and len(whole) > len(full)  # '2024-01-31 09:00' comes right after '2024-01-31'
    padded = whole[: len(full)] + full[len(whole) :]
    try:
        base = parse_date(padded) if day_only else parse_timestamp(padded) if kind is T.TS else parse_time(padded)
    except InvalidInput as e:
        raise Unsupported("comparing dates letter by letter with", repr(s)) from e
    if after or len(whole) < len(full) or day_only:
        return _between(kind, base, 1 if after else -1 if len(whole) < len(full) else 0)
    written = digits if zeros or int(fraction or 0) else 0
    base += int(fraction[:digits].ljust(6, "0")) if digits else 0
    return _between(kind, base, (len(fraction) > written) - (len(fraction) < written))


_SECONDS = r"[0-9]{2}(:[0-9]{2}(:[0-9]{2}(\.[0-9]+)?)?)?"
_DAYS = rf"[0-9]{{4}}(-[0-9]{{2}}(-[0-9]{{2}}( {_SECONDS})?)?)?"
_SHAPES = {T.TIME: _SECONDS, T.DATE: _DAYS, T.TS: _DAYS}


def _between(kind: T, base: int, side: int) -> V:
    return V(kind, False, Fraction(2 * base + side, 2) if side else base)


def is_written_out(s: str, kind: T, digits: int | None, zeros: bool) -> bool:
    """Whether this is just how the database itself would write some date or time."""
    try:
        return isinstance(among_texts(s, kind, digits, zeros).val, int)
    except Unsupported:
        return False

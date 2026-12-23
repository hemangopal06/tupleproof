"""Months and years of a symbolic date.

Dates are day numbers, so comparing them is ordinary arithmetic. Splitting one into year and month
is not: the textbook formula needs ten nested divisions and took the solver up to ten seconds on
small cases. Instead each date gets an unknown *month index*, tied to the date by one fact per
month boundary: "the date is on or after 1 March 2024 exactly when the index is at least 38".
Those facts are simple bounds, which is the kind of reasoning the solver is fastest at.

The cost is a finite window of years. Stored dates are taken from it, and that is reported as part
of the proof's scope. A *computed* date may still fall outside: one that is NULL, or one moved by
ten years. Nothing is assumed about its month then, so the solver may give it any month at all.
Assuming that it falls inside would quietly rule out every database where it does not.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable
from dataclasses import dataclass, field

import z3

from ..errors import Unsupported
from .logic import Bool, Num, and_, eq, implies, is_const, ite, le, lt

EPOCH = dt.date(1970, 1, 1)


def day_number(d: dt.date) -> int:
    return (d - EPOCH).days


def from_day_number(n: int) -> dt.date:
    return EPOCH + dt.timedelta(days=n)


def month_start(year: int, month: int) -> int:
    """The day number of the first of a month. ``month`` counts from 0 and may leave the year."""
    y, m = divmod(year * 12 + month, 12)
    if not 1 <= y <= 9999:
        raise Unsupported("a date outside the years 1 to 9999")
    return day_number(dt.date(y, m + 1, 1))


@dataclass
class Calendar:
    """Exact calendar arithmetic. Stored dates lie between 1 January ``first`` and 31 December ``last``."""

    first: int
    last: int
    #: How many years beyond that a computed date is still followed.
    reach: int = 0
    facts: list[Bool] = field(default_factory=list)
    used: bool = False
    #: Terms known to lie between ``first`` and ``last`` when they matter: the stored dates.
    _stored: set[int] = field(default_factory=set)
    _months: dict[int, tuple[Num, Num]] = field(default_factory=dict)
    _written: dict[int, Num] = field(default_factory=dict)
    _outside: dict[tuple[int, int], Num] = field(default_factory=dict)
    _keep: list[object] = field(default_factory=list)

    def month_index(self, day: Num) -> Num:
        """Months since January of the first year."""
        return self._split(day)[0]

    def note_stored(self, day: Num) -> None:
        self._stored.add(day.get_id())
        self._keep.append(day)

    def covers(self, day: Num) -> Bool:
        """Does this day lie in the years that stored dates are taken from?"""
        return and_(le(month_start(self.first, 0), day), lt(day, month_start(self.last + 1, 0)))

    def followed(self) -> list[Num]:
        """Every date that has been taken apart so far."""
        return [x for x in self._keep if isinstance(x, z3.ArithRef) and x.get_id() in self._months]

    def _range(self, day: Num) -> range:
        """The months, counted from January of the first year, that get facts for this date."""
        reach = 0 if day.get_id() in self._stored else self.reach
        return range(-12 * reach, 12 * (self.last - self.first + 1 + reach))

    def _split(self, day: Num) -> tuple[Num, Num]:
        if is_const(day):
            d = from_day_number(day)
            index = (d.year - self.first) * 12 + d.month - 1
            return index, day_number(d.replace(day=1))
        key = day.get_id()
        if key in self._months:
            return self._months[key]
        self.used = True
        self._keep.append(day)  # keeps the Z3 id from being reused
        n = len(self._months)
        index, start = z3.Int(f"month!{n}"), z3.Int(f"month_start!{n}")
        months = self._range(day)
        inside = z3.Bool(f"month_known!{n}")
        self.facts += [
            eq(
                inside,
                and_(le(month_start(self.first, months.start), day), lt(day, month_start(self.first, months.stop))),
            ),
            implies(inside, and_(le(months.start, index), lt(index, months.stop))),
        ]
        for k in months:
            first_day = month_start(self.first, k)
            if k > months.start:
                self.facts.append(implies(inside, eq(le(first_day, day), le(k, index))))
            self.facts.append(implies(and_(inside, eq(index, k)), eq(start, first_day)))
        self._months[key] = (index, start)
        return index, start

    def written(self, day: Num) -> Num:
        """The date as MySQL sees it in arithmetic: 31 January 2024 is the number 20240131."""
        if is_const(day):
            d = from_day_number(day)
            return d.year * 10_000 + d.month * 100 + d.day
        index, start = self._split(day)
        key = day.get_id()
        if key not in self._written:
            first = z3.Int(f"month_number!{len(self._written)}")
            for k in self._range(day):
                number = (self.first + k // 12) * 10_000 + (k % 12 + 1) * 100 + 1
                self.facts.append(implies(eq(index, k), eq(first, number)))
            self._written[key] = first
        return self._written[key] + (day - start)

    def year(self, day: Num) -> Num:
        index = self.month_index(day)
        return self.first + index // 12 if is_const(index) else self.first + index / 12

    def month(self, day: Num) -> Num:
        return self.month_index(day) % 12 + 1

    def day_of_month(self, day: Num) -> Num:
        _, start = self._split(day)
        return day - start + 1

    def start_of_month(self, day: Num) -> Num:
        return self._split(day)[1]

    def start_of(self, unit: str, day: Num) -> Num:
        if unit == "month":
            return self.start_of_month(day)
        if unit == "week":  # Monday; 1970-01-01 was a Thursday
            return day - (day + 3) % 7
        size = {"quarter": 3, "year": 12}[unit]
        index = self.month_index(day)
        if is_const(index):
            return month_start(self.first, index - index % size)
        return self._by_month(day, index, lambda k: month_start(self.first, k - k % size), -size)

    def _by_month(self, day: Num, index: Num, value: Callable[[int], int], tag: int) -> Num:
        """A number that depends only on the month of ``day``. Unknown where that month is."""
        key = (index.get_id(), tag)
        if key not in self._outside:
            self._outside[key] = z3.Int(f"month_unknown!{len(self._outside)}")
        out = self._outside[key]
        for k in reversed(self._range(day)):
            out = ite(eq(index, k), value(k), out)
        return out

    def add_months(self, day: Num, n: int) -> Num:
        """Move by whole months, stopping at the end of a shorter month as SQL engines do."""
        if is_const(day):
            d = from_day_number(day)
            first = from_day_number(month_start(d.year, d.month - 1 + n))
            following = from_day_number(month_start(d.year, d.month + n))
            return day_number(first) + min(d.day, (following - first).days) - 1
        index, start = self._split(day)
        target = self._by_month(day, index, lambda k: month_start(self.first, k + n), 2 * n)
        following = self._by_month(day, index, lambda k: month_start(self.first, k + n + 1), 2 * n + 1)
        length, offset = following - target, day - start
        return target + ite(lt(offset, length), offset, length - 1)

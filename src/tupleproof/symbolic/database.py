"""Tables whose contents are unknown, and the way back from a solver's answer to real rows."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from decimal import Decimal
from fractions import Fraction
from typing import Any

import z3
from sqlglot import exp

from ..data import Database
from ..dialects import Dialect
from ..errors import Unsupported
from ..schema import Schema, Table
from ..types import to_decimal
from .arithmetic import floor_div
from .blackbox import BlackBoxes
from .calendar import Calendar, day_number, from_day_number
from .choice import Choice
from .interpreter import Interpreter
from .logic import Bool, and_, any_, eq, implies, is_const, le, lift, lt, not_, or_
from .relation import Context, Relation, Row
from .strings import Strings
from .value import MICROS_PER_DAY, T, V, encode, micros, stored

FIRST_DAY, LAST_DAY = day_number(dt.date(1, 1, 1)), day_number(dt.date(9999, 12, 31))


@dataclass
class SymbolicDatabase:
    """Every database with at most ``bound`` rows per table, as one set of unknowns."""

    schema: Schema
    dialect: Dialect
    strings: Strings
    calendar: Calendar
    bound: int
    #: Whether the queries ask what day it is. If not, today may lie in any year.
    clock_matters: bool = True
    tables: dict[str, Relation] = field(default_factory=dict)
    #: What the schema guarantees, plus the range each type can hold.
    rules: list[Bool] = field(default_factory=list)
    facts: list[Bool] = field(default_factory=list)
    boxes: BlackBoxes = field(default_factory=BlackBoxes)
    #: CHECK constraints the interpreter could not read. Leaving them out only makes a proof harder,
    #: and the replay engine still rejects any counterexample that breaks one.
    unread: list[tuple[str, int]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.now, self.clock = z3.Int("today"), z3.Int("time of day")
        self.calendar.note_stored(self.now)
        self.rules += [le(FIRST_DAY, self.now), le(self.now, LAST_DAY)]
        self.rules += [le(0, self.clock), lt(self.clock, MICROS_PER_DAY)]
        if self.dialect.clock_ticks_in_seconds:
            self.rules.append(eq(self.clock % 1_000_000, 0))
        for t in self.schema.tables.values():
            self.tables[t.name] = self._table(t)
        for t in self.schema.tables.values():
            self._keys(t)
            self._foreign_keys(t)
            for k, check in enumerate(t.checks):
                try:
                    self.rules += self.holds(t.name, check)
                except Unsupported:
                    self.unread.append((t.name, k))

    def _table(self, t: Table) -> Relation:
        rows = []
        before: Bool = True
        for k in range(self.bound):
            present = z3.Bool(f"{t.name}[{k}]")
            # Rows have no order, so "rows 1 and 3 exist" adds nothing to "rows 1 and 2 exist".
            self.rules.append(implies(present, before))
            before = present
            cells = []
            for c in t.columns:
                name = f"{t.name}[{k}].{c.name}"
                null: Bool = z3.Bool(f"{name} is null") if c.nullable else False
                cells.append(stored(V(c.type, null, self._unknown(name, c.type)), c, self.dialect))
            rows.append(Row(present, tuple(cells)))
        return Relation(t.names, rows)

    def _unknown(self, name: str, t: T) -> Any:
        if t is T.BOOL:
            return z3.Bool(name)
        if t is T.REAL:
            return z3.Real(name)
        x = z3.Int(name)
        if t is T.TEXT:
            self.rules.append(le(0, x))
        elif t is T.DATE:
            self.rules += [le(FIRST_DAY, x), le(x, LAST_DAY)]
            self.calendar.note_stored(x)
        elif t is T.TS:
            self.rules += [le(FIRST_DAY * MICROS_PER_DAY, x), lt(x, (LAST_DAY + 1) * MICROS_PER_DAY)]
            self.calendar.note_stored(floor_div(x, MICROS_PER_DAY))
        elif t is T.TIME:
            self.rules += [le(0, x), lt(x, MICROS_PER_DAY)]
        return x

    # ------------------------------------------------------------- constraints

    def _keys(self, t: Table) -> None:
        for key in t.keys:
            self.rules += self.unique(t.name, key)

    def unique(self, table: str, key: tuple[str, ...]) -> list[Bool]:
        """No two rows agree on every column of the key. NULLs never count as equal."""
        r = self.tables[table]
        at = [r.names.index(c) for c in key]
        out = []
        for i, a in enumerate(r.rows):
            for b in r.rows[:i]:
                equal = [
                    and_(not_(a.cells[k].null), not_(b.cells[k].null), eq(a.cells[k].val, b.cells[k].val)) for k in at
                ]
                out.append(not_(and_(a.present, b.present, *equal)))
        return out

    def _foreign_keys(self, t: Table) -> None:
        for f in t.foreign_keys:
            self.rules += self.contained(t.name, f.columns, f.ref_table, f.ref_columns)

    def contained(self, child: str, columns: tuple[str, ...], parent: str, ref: tuple[str, ...]) -> list[Bool]:
        """Every non-NULL reference in the child has a matching parent row."""
        a, b = self.tables[child], self.tables[parent]
        at = [a.names.index(c) for c in columns]
        to = [b.names.index(c) for c in ref]
        out = []
        for r in a.rows:
            some_null = any_(r.cells[k].null for k in at)
            found = any_(
                and_(
                    p.present,
                    *(
                        and_(not_(p.cells[y].null), eq(r.cells[x].val, p.cells[y].val))
                        for x, y in zip(at, to, strict=True)
                    ),
                )
                for p in b.rows
            )
            out.append(implies(r.present, or_(some_null, found)))
        return out

    def not_null(self, table: str, column: str) -> list[Bool]:
        r = self.tables[table]
        k = r.names.index(column)
        return [implies(row.present, not_(row.cells[k].null)) for row in r.rows]

    def not_empty(self, table: str) -> list[Bool]:
        return [self.tables[table].rows[0].present]

    def fits(self, table: str, column: str) -> list[Bool]:
        """Every stored value is one that the column's type can hold. The same rules as in ``Column.holds``."""
        c = self.schema[table].column(column)
        out: list[Bool] = []
        for x in (row.cells[self.tables[table].names.index(column)].val for row in self.tables[table].rows):
            if c.limits is not None:
                low, high = c.limits
                out += [le(low, x), *([le(x, high)] if high is not None else [])]
            if c.type is T.REAL and c.scale is not None:
                out.append(z3.IsInt(x * 10**c.scale))
                if c.digits is not None:
                    most = Fraction(10) ** (c.digits - c.scale)
                    out += [lt(-most, x), lt(x, most)]
            if c.tick > 1:
                out.append(eq(x % c.tick, 0))
            if c.length is not None and not self.strings.ignore_case:  # else one letter may equal two: 'ß' and 'ss'
                too_long = (s for s in self.strings.literals if len(s) > c.length)
                out += [not_(eq(x, self.strings.code(s))) for s in too_long]
        return out

    def typed(self) -> list[Bool]:
        """Every value fits its type. Left out until a proof turns out to need it, which is rare."""
        return [rule for t in self.schema.tables.values() for c in t.columns for rule in self.fits(t.name, c.name)]

    def holds(self, table: str, check: exp.Expression) -> list[Bool]:
        """Every row passes a CHECK: the test is not definitely false, and it does not stop with an error either."""
        interp = self.interpreter()
        index = {(table, c): k for k, c in enumerate(self.schema[table].names)}
        tree = check.copy()
        for c in tree.find_all(exp.Column):
            c.set("table", exp.to_identifier(table))
        out = []
        for row in self.tables[table].rows:
            before = len(interp.errors)
            broken = interp.truth(tree, Context(index, row.cells, live=row.present)).f
            out.append(implies(row.present, not_(or_(broken, *(failed for _, failed in interp.errors[before:])))))
        return out

    def neat(self) -> list[Bool]:
        """Numbers that are easy to write down, in columns that would take others too.

        For finding a counterexample that every engine stores as it is. Never part of a proof: a DOUBLE holds more
        than sixteenths, and a NUMERIC more than four decimal places.
        """
        out = []
        for t in self.schema.tables.values():
            for k, c in enumerate(t.columns):
                if c.type is T.REAL and c.scale is None:
                    parts = 16 if c.floating else 10**4
                    out += [z3.IsInt(r.cells[k].val * parts) for r in self.tables[t.name].rows]
        return out

    def pinned(self, model: z3.ModelRef) -> list[Any]:
        """Assertions that allow only the database described by a satisfying assignment."""
        unknowns = [self.now, self.clock, *self.boxes.outputs()]
        for r in self.tables.values():
            for row in r.rows:
                unknowns += [row.present, *(x for c in row.cells for x in (c.null, c.val))]
        return [x == model.eval(x, model_completion=True) for x in unknowns if not is_const(x)]

    def interpreter(self, deadline: float | None = None, choice: Choice | None = None) -> Interpreter:
        return Interpreter(
            self.tables,
            self.schema,
            self.dialect,
            self.strings,
            self.calendar,
            self.facts,
            self.now,
            deadline,
            choice,
            self.boxes,
            self.clock,
        )

    def scope(self) -> list[Bool]:
        """Stored dates lie in the years the calendar follows. The report says so, see ``checker._scope``."""
        if not self.calendar.used:
            return []
        out = [self.calendar.covers(self.now)] if self.clock_matters else []
        for t in self.schema.tables.values():
            for k, c in enumerate(t.columns):
                if c.type in (T.DATE, T.TS):
                    for cell in (r.cells[k] for r in self.tables[t.name].rows):
                        day = cell.val if c.type is T.DATE else floor_div(cell.val, MICROS_PER_DAY)
                        out.append(or_(cell.null, self.calendar.covers(day)))
        return out

    def assertions(self) -> list[Any]:
        """Everything the solver may assume about the database and the helper symbols."""
        every = [*self.rules, *self.facts, *self.scope(), *self.calendar.facts, *self.boxes.facts()]
        return [z3.BoolVal(False) if a is False else a for a in every if a is not True]

    def pinned_to(self, db: Database, codes: dict[str, int] | None = None) -> list[Any]:
        """Assertions that allow only this one database."""
        out = [self.now == day_number(db.today), self.clock == micros(db.clock)]
        codes = codes or self.strings.placed(x for _, _, _, x in db.cells() if isinstance(x, str))
        for t in self.schema.tables.values():
            stored_rows = db.rows.get(t.name, [])
            for k, row in enumerate(self.tables[t.name].rows):
                here = k < len(stored_rows)
                out.append(row.present == here)
                for c, cell, x in zip(t.columns, row.cells, stored_rows[k] if here else (), strict=False):
                    if not is_const(cell.null):
                        out.append(cell.null == (x is None))
                    if x is not None and c.type is T.TEXT:
                        out.append(cell.val == codes[self.strings.fold(x)])
                    elif x is not None:
                        out.append(cell.val == lift(encode(x, c.type, self.strings).val, c.type is T.REAL))
        return out

    # ------------------------------------------------------------------ decode

    def decode(self, model: z3.ModelRef) -> Database:
        """Read one concrete database out of a satisfying assignment."""

        def number(x: Any) -> Any:
            if is_const(x):
                return x
            v = model.eval(x, model_completion=True)
            if z3.is_int_value(v):
                return v.as_long()
            if z3.is_rational_value(v):
                return Fraction(v.numerator_as_long(), v.denominator_as_long())
            if z3.is_algebraic_value(v):
                return Fraction(v.approx(6).as_fraction())
            return z3.is_true(v)

        raw: dict[str, list[list[Any]]] = {}
        codes: set[int] = set()
        for name, r in self.tables.items():
            raw[name] = []
            for row in r.rows:
                if not number(row.present):
                    continue
                cells = [None if number(c.null) else number(c.val) for c in row.cells]
                raw[name].append(cells)
                codes |= {v for v, c in zip(cells, row.cells, strict=True) if c.type is T.TEXT and v is not None}
        words = self.strings.decode(codes)
        rows = {
            name: [
                tuple(_concrete(v, c, words) for v, c in zip(cells, self.schema[name].columns, strict=True))
                for cells in raw[name]
            ]
            for name in raw
        }
        clock = (dt.datetime(1970, 1, 1) + dt.timedelta(microseconds=number(self.clock))).time()
        return Database(rows, from_day_number(number(self.now)), clock)


def _concrete(v: Any, column: Any, words: dict[int, str]) -> Any:
    if v is None:
        return None
    t = column.type
    if t is T.TEXT:
        return words[v]
    if t is T.DATE:
        return from_day_number(v)
    if t is T.TS:
        return dt.datetime(1970, 1, 1) + dt.timedelta(microseconds=v)
    if t is T.TIME:
        return (dt.datetime(1970, 1, 1) + dt.timedelta(microseconds=v)).time()
    if t is T.REAL:
        whole = v.denominator == 1
        return Decimal(v.numerator) if whole else to_decimal(v, 4 if column.scale is None else column.scale)
    return v

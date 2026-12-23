"""Tables, columns and the constraints a proof is allowed to rely on.

Constraints are not decoration here. "These two queries match" is often true only because a column is
``NOT NULL`` or unique, so what the schema declares decides the verdict. ``ddl.py`` reads one from a script.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from fractions import Fraction
from typing import Any

from sqlglot import exp

from .data import ident, idents, parents_first
from .errors import InvalidInput
from .types import T

_FAMILIES: dict[T, set[str]] = {
    T.INT: {
        "INT", "BIGINT", "SMALLINT", "TINYINT", "MEDIUMINT", "INT128", "INT256", "UINT", "UBIGINT",
        "USMALLINT", "UTINYINT", "UMEDIUMINT", "UINT128", "SERIAL", "BIGSERIAL", "SMALLSERIAL",
        "YEAR",
    },
    T.REAL: {
        "DECIMAL", "BIGDECIMAL", "UDECIMAL", "DOUBLE", "FLOAT", "UDOUBLE", "MONEY", "SMALLMONEY",
    },
    T.TEXT: {
        "VARCHAR", "NVARCHAR", "CHAR", "NCHAR", "BPCHAR", "TEXT", "TINYTEXT", "MEDIUMTEXT",
        "LONGTEXT", "ENUM", "UUID", "NAME",
    },
    T.DATE: {"DATE", "DATE32"},
    T.TS: {
        "TIMESTAMP", "TIMESTAMPTZ", "TIMESTAMPLTZ", "TIMESTAMPNTZ", "DATETIME", "DATETIME2",
        "SMALLDATETIME", "DATETIME64", "TIMESTAMP_S", "TIMESTAMP_MS", "TIMESTAMP_NS",
    },
    T.TIME: {"TIME", "TIMETZ"},
    T.BOOL: {"BOOLEAN", "BIT"},
}  # fmt: skip
_BY_NAME = {name: family for family, names in _FAMILIES.items() for name in names}

_Kind = exp.DataType.Type
Limits = tuple[int, int | None]
#: What each family is stored as when a small database is built on a real engine.
STORAGE = {
    T.INT: "BIGINT",
    T.REAL: "DECIMAL(18,4)",
    T.TEXT: "VARCHAR",
    T.DATE: "DATE",
    T.TS: "TIMESTAMP",
    T.TIME: "TIME",
    T.BOOL: "BOOLEAN",
}


def family_of(kind: exp.DataType | None, dialect: str) -> T:
    if kind is None:
        raise InvalidInput("It has no type.")
    name = str(getattr(kind.this, "value", kind.this)).upper()
    family = _BY_NAME.get(name)
    several_bits = name == "BIT" and (dialect != "mysql" or [p.name for p in kind.expressions] not in ([], ["1"]))
    odd = family is T.REAL and not all(p.name.isdigit() for p in kind.expressions)
    if family is None or several_bits or odd:
        raise InvalidInput(f"Its type {kind.sql(dialect)} is not supported.")
    return family


_TICKS = {exp.DataType.Type.TIMESTAMP_S: 1_000_000, exp.DataType.Type.TIMESTAMP_MS: 1_000}


def tick_of(kind: exp.DataType, family: T, dialect: str) -> int:
    """How finely a time is stored, in microseconds. MySQL drops the fraction unless told to keep it."""
    if family not in (T.TS, T.TIME) or dialect == "sqlite":
        return 1
    if kind.expressions and kind.expressions[0].name.isdigit():
        places = int(kind.expressions[0].name)
        if dialect == "duckdb":  # rounds the 2 of TIMESTAMP(2) up to 3
            places = 0 if places == 0 else 3 if places <= 3 else 6
        return int(10 ** max(6 - places, 0))
    return 1_000_000 if dialect == "mysql" else _TICKS.get(kind.this, 1)


def fraction_of(tick: int) -> int:
    """How many digits of a second's fraction that is."""
    return 7 - len(str(tick))


def decimal_type(digits: int | None, scale: int) -> str:
    """A type for these decimals that DuckDB has as well. It stops at 38 digits."""
    digits = max(18 if digits is None else digits, scale)
    return f"DECIMAL({digits}, {scale})" if digits <= 38 else f"DECIMAL(38, {min(scale, 10)})"


@dataclass(frozen=True, slots=True)
class Column:
    name: str
    type: T
    nullable: bool = True
    #: Digits after the decimal point, when the type declares them. None means "any fraction".
    scale: int | None = None
    #: How the column is declared, narrowed to types DuckDB and PostgreSQL share.
    declared: str = ""
    #: The values of an ENUM, in the order in which the database sorts them.
    labels: tuple[str, ...] = ()
    #: A timestamp that is stored with a time zone.
    zoned: bool = False
    #: The smallest and the largest number the type holds, if that is less than 64 bits.
    limits: Limits | None = None
    #: The most digits a decimal can have in all.
    digits: int | None = None
    #: Stored times are multiples of this many microseconds.
    tick: int = 1
    uuid: bool = False
    #: The most characters a text can have.
    length: int | None = None
    #: A collation that compares plain ASCII text without blanks at the end like the default, and other text not.
    collation: str = ""
    #: Why a query cannot be checked if it reads this column.
    refused: str = ""
    #: ``INVISIBLE`` in MySQL: ``*`` leaves it out.
    hidden: bool = False

    @property
    def sql(self) -> str:
        return self.declared or ("INTEGER" if self.type is T.INT else STORAGE[self.type])

    @property
    def wide(self) -> bool:
        return self.declared == "BIGINT"

    @property
    def floating(self) -> bool:
        return self.declared == "DOUBLE PRECISION"

    @property
    def unsigned(self) -> bool:
        """``INT UNSIGNED`` and the like, but not ``YEAR``."""
        return self.type is T.INT and self.limits is not None and self.limits[0] == 0 and self.limits[1] != 2155

    def holds(self, x: Any) -> bool:
        """Could this value be stored here just as it is?"""
        if x is None:
            return self.nullable
        if self.limits is not None:
            low, high = self.limits
            if x < low or (high is not None and x > high):
                return False
        if self.length is not None and len(x) > self.length:
            return False
        if self.type is T.REAL and self.scale is not None:
            exact = Fraction(x)
            too_big = self.digits is not None and abs(exact) >= Fraction(10) ** (self.digits - self.scale)
            return not too_big and (exact * 10**self.scale).denominator == 1
        return self.tick == 1 or x.microsecond % self.tick == 0

    @property
    def fits(self) -> str:
        """In words, what ``holds`` asks of a value that is not NULL. Empty if the type allows anything of its kind."""
        out = []
        if self.limits is not None:
            low, high = self.limits
            out.append(f"is at least {low}" if high is None else f"lies between {low} and {high}")
        if self.type is T.REAL and self.scale is not None:
            places = "no fraction" if self.scale == 0 else f"at most {self.scale} decimal places"
            out.append(f"has {places}" + (f" and {self.digits} digits" if self.digits is not None else ""))
        if self.length is not None:
            out.append(f"has at most {self.length} character{'s' * (self.length != 1)}")
        if self.tick > 1:
            n = 7 - len(str(self.tick))
            out.append(f"has {'no fraction' if n == 0 else f'at most {n} digits'} of a second")
        return " and ".join(out)


@dataclass(frozen=True, slots=True)
class ForeignKey:
    columns: tuple[str, ...]
    ref_table: str
    ref_columns: tuple[str, ...]


@dataclass(frozen=True)
class Table:
    name: str
    columns: tuple[Column, ...]
    #: Sets of columns that identify a row. The first entry is the primary key when there is one.
    keys: tuple[tuple[str, ...], ...] = ()
    foreign_keys: tuple[ForeignKey, ...] = ()
    checks: tuple[exp.Expression, ...] = ()

    def column(self, name: str) -> Column:
        for c in self.columns:
            if c.name == name:
                return c
        raise InvalidInput(f"Table {self.name} has no column {name}.")

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(c.name for c in self.columns)


@dataclass(frozen=True, slots=True)
class Note:
    """Something in the definition of a table that was left out, or is read differently from how it is written."""

    table: str
    text: str


@dataclass(frozen=True)
class Schema:
    tables: dict[str, Table]
    notes: tuple[Note, ...] = ()
    #: Tables and views that exist and that a query cannot use, with the reason.
    unread: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_ddl(cls, ddl: str, dialect: str = "postgres") -> Schema:
        from .ddl import read

        return read(ddl, dialect)

    @classmethod
    def of(cls, tables: Iterable[Table]) -> Schema:
        return cls({t.name: t for t in tables})

    def __getitem__(self, name: str) -> Table:
        try:
            return self.tables[name]
        except KeyError:
            raise InvalidInput(self.unread.get(name, f"Unknown table: {name}.")) from None

    def notes_on(self, names: Iterable[str]) -> list[str]:
        names = set(names)
        return [n.text for n in self.notes if n.table in names]

    @property
    def literals(self) -> frozenset[str]:
        """The text constants that CHECK constraints mention."""
        checks = (c for t in self.tables.values() for c in t.checks)
        return frozenset(n.this for c in checks for n in c.find_all(exp.Literal) if n.is_string)

    def for_sqlglot(self, names: Iterable[str] | None = None) -> dict[str, object]:
        tables = self.tables.values() if names is None else [self[n] for n in names]
        return {t.name: {c.name: STORAGE[c.type] for c in t.columns} for t in tables}

    def restricted_to(self, names: Iterable[str], read: set[tuple[str, str]] | None = None) -> Schema:
        """Only these tables and the columns that are read, and whatever has rules that can limit what these hold.

        Everything else cannot change an answer, because it can always be filled in: a parent row can be added, a
        column that nobody reads can take any value. See ``_Relevant``. Without ``read``, all columns count.
        """
        wanted = {n: set(self.tables[n].names) if read is None else set() for n in names if n in self.tables}
        for table, column in read or ():
            wanted.setdefault(table, set()).add(column)
        keep = {
            n: k - {c.name for c in self.tables[n].columns if c.refused} for n, k in _relevant(self, wanted).items()
        }
        for n, columns in keep.items():
            t = self.tables[n]
            if not columns:  # COUNT(*) reads none, and still there has to be one
                columns |= {c for c in (t.keys[0] if t.keys else ()) if not t.column(c).refused} or {t.names[0]}
        tables = {}
        for n, t in self.tables.items():
            if n in keep:
                foreign = [f for f in t.foreign_keys if set(f.columns) <= keep[n]]
                tables[n] = replace(
                    t,
                    columns=tuple(c for c in t.columns if c.name in keep[n]),
                    keys=tuple(k for k in t.keys if set(k) <= keep[n]),
                    checks=tuple(c for c in t.checks if _mentions(c) <= keep[n]),
                    foreign_keys=tuple(f for f in foreign if set(f.ref_columns) <= keep.get(f.ref_table, set())),
                )
        return Schema(tables, self.notes, self.unread)

    def to_ddl(self) -> str:
        """Readable DDL for reports and for replaying a counterexample by hand."""
        out = []
        for name in parents_first(self):
            t = self.tables[name]
            lines = [f"  {ident(c.name)} {c.sql}{'' if c.nullable else ' NOT NULL'}" for c in t.columns]
            for i, key in enumerate(t.keys):
                kind = "PRIMARY KEY" if i == 0 and self._is_primary(t, key) else "UNIQUE"
                lines.append(f"  {kind} ({idents(key)})")
            lines += [f"  CHECK ({c.unnest().sql()})" for c in t.checks]
            lines += [
                f"  FOREIGN KEY ({idents(f.columns)}) REFERENCES {ident(f.ref_table)} ({idents(f.ref_columns)})"
                for f in t.foreign_keys
            ]
            out.append(f"CREATE TABLE {ident(t.name)} (\n" + ",\n".join(lines) + "\n);")
        return "\n".join(out)

    @staticmethod
    def _is_primary(t: Table, key: tuple[str, ...]) -> bool:
        return all(not t.column(c).nullable for c in key)


def _relevant(schema: Schema, wanted: dict[str, set[str]]) -> dict[str, set[str]]:
    return _Relevant(schema, wanted).columns


def _mentions(check: exp.Expression) -> set[str]:
    return {c.name for c in check.find_all(exp.Column)}


def _leaves_plenty(check: exp.Expression) -> bool:
    """Can the column that this CHECK is about still take any number of different values?"""
    c = check.unnest()
    if isinstance(c, (exp.NEQ, exp.GT, exp.GTE)):
        return isinstance(c.this.unnest(), exp.Column) and not c.expression.find(exp.Column)
    most = c.expression.unnest() if isinstance(c, (exp.LT, exp.LTE)) else None
    text = isinstance(c.this, exp.Length) and isinstance(c.this.this.unnest(), exp.Column)
    return text and isinstance(most, exp.Literal) and most.name.isdigit() and int(most.name) > 1


#: A test made of these is not false when the only column in it is NULL.
_UNKNOWN_FOR_NULL = (
    exp.Column, exp.Identifier, exp.Literal, exp.Paren, exp.Neg, exp.And, exp.Or, exp.Not, exp.EQ, exp.NEQ, exp.GT,
    exp.GTE, exp.LT, exp.LTE, exp.In, exp.Between, exp.Like, exp.Length, exp.Lower, exp.Upper, exp.Cast, exp.DataType,
)  # fmt: skip


def _passes_null(check: exp.Expression) -> bool:
    return len(_mentions(check)) == 1 and all(isinstance(n, _UNKNOWN_FOR_NULL) for n in check.walk())


class _Relevant:
    """Which columns of which tables have a say in what the wanted columns can hold.

    The others are left out, so it has to be possible to fill them in again, for any content of the rest that obeys
    the rest's rules. A rule about a column that is left out stands in the way only if

    * it is a CHECK that also speaks about a column that is kept,
    * it is a key, and none of the columns left out of it is free to take new values,
    * it is a foreign key that cannot be NULL and leads to a table whose rows are given, or to one where a row
      with the right values may be impossible for one of these reasons.
    """

    def __init__(self, schema: Schema, wanted: dict[str, set[str]]) -> None:
        self.tables = schema.tables
        self.columns = wanted
        waiting = sorted(wanted)
        while waiting:
            name = waiting.pop()
            for table in self._extend(name):
                waiting += [table] if table not in waiting else []

    def _extend(self, name: str) -> set[str]:
        """Add what the columns kept so far need. The result says which tables to look at again."""
        t, kept, changed = self.tables[name], self.columns[name], set()
        before = len(kept)
        for check in t.checks:
            if _mentions(check) & kept:
                kept |= _mentions(check)
        for key in t.keys:
            if not set(key) & self._free(t, kept):
                kept |= set(key)
        for f in t.foreign_keys:
            left = set(f.columns) - kept
            if left & self._may_be_null(t) or (left == set(f.columns) and f.ref_table == name):
                continue  # it can be NULL, or a row can refer to itself
            given = frozenset(f.ref_columns if left < set(f.columns) else ())
            if f.ref_table in self.columns or self._binds(f.ref_table, given):
                kept |= set(f.columns)
                parent = self.columns.setdefault(f.ref_table, set())
                if not set(f.ref_columns) <= parent:
                    parent |= set(f.ref_columns)
                    changed.add(f.ref_table)
        return changed | ({name} if len(kept) > before else set())

    def _binds(self, name: str, given: frozenset[str]) -> bool:
        """Could it be impossible to add a row with any values in the ``given`` columns to this table?"""
        waiting, seen = [(name, given)], set()
        while waiting:
            name, given = waiting.pop()
            if name in self.columns:
                return True
            if (name, given) in seen:
                continue
            seen.add((name, given))
            t, free = self.tables[name], self._free(self.tables[name], given)
            if any(_mentions(c) & given for c in t.checks):
                return True
            if given and any(set(k) != given and not set(k) & free for k in t.keys):
                return True
            for f in t.foreign_keys:
                if not (set(f.columns) - given) & self._may_be_null(t):
                    waiting.append((f.ref_table, frozenset(f.ref_columns if given & set(f.columns) else ())))
        return False

    @staticmethod
    def _free(t: Table, kept: Iterable[str]) -> set[str]:
        """Columns left out that can take as many different values as it needs."""
        limited = {n for c in t.checks if not _leaves_plenty(c) for n in _mentions(c)}
        limited |= {n for f in t.foreign_keys for n in f.columns}
        return {c.name for c in t.columns if c.type is not T.BOOL} - limited - set(kept)

    @staticmethod
    def _may_be_null(t: Table) -> set[str]:
        """Columns that can be NULL, also as far as the CHECKs go."""
        strict = {n for c in t.checks if not _passes_null(c) for n in _mentions(c)}
        return {c.name for c in t.columns if c.nullable} - strict

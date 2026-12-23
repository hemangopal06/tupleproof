"""Which columns and tables may be left out of a check?

Those that can always be filled in again. For random schemas, take random contents of what was kept and ask the
solver for the rest: rows of the parents, values for the other columns, and all the rules of the full schema. If
there is no such database, a rule was dropped that mattered, and a difference could be reported that cannot happen.
"""

from __future__ import annotations

import random
from typing import Any

import pytest
import z3

from tupleproof.data import Database, violations
from tupleproof.dialects import get_dialect
from tupleproof.schema import Schema
from tupleproof.search.generate import Generator
from tupleproof.symbolic.calendar import Calendar
from tupleproof.symbolic.database import SymbolicDatabase
from tupleproof.symbolic.strings import Strings
from tupleproof.symbolic.value import encode
from tupleproof.types import T

from .conftest import scaled

TABLES = ("a", "b", "c", "d")
CHECKS = [
    "x > 0", "x BETWEEN 1 AND 2", "x IN (1, 2)", "x IS NOT NULL", "s IN ('p', 'q')", "s <> ''", "LENGTH(s) <= 3",
    "(x IS NULL) <> (s IS NULL)", "x < id", "f", "x IS NULL OR f", "NOT f OR s = 'p'", "id > 1", "x <> 2",
]  # fmt: skip


def a_schema(r: random.Random) -> str:
    """Four tables that refer to each other at random, with keys and checks in all the wrong places."""
    out, later = [], []
    for t in TABLES:
        must = lambda share=0.5: " NOT NULL" if r.random() < share else ""  # noqa: E731
        lines = ["id INT PRIMARY KEY", f"x INT{must()}", f"s VARCHAR(9){must()}", f"f BOOLEAN{must()}"]
        refs = [f"r{k}" for k in range(r.choice([0, 1, 1, 2]))]
        lines += [f"{c} INT{must()}" for c in refs]
        for _ in range(r.choice([0, 1, 1, 2])):
            lines.append(f"UNIQUE ({', '.join(r.sample(['x', 's', 'f', *refs], r.choice([1, 1, 2])))})")
        lines += [f"CHECK ({c})" for c in r.sample(CHECKS, r.choice([0, 0, 1, 2]))]
        out.append(f"CREATE TABLE {t} ({', '.join(lines)});")
        later += [f"ALTER TABLE {t} ADD FOREIGN KEY ({c}) REFERENCES {r.choice(TABLES)} (id);" for c in refs]
        if r.random() < 0.3:  # a reference to more than the key
            out[-1] = out[-1][:-2] + ", UNIQUE (id, x));"
            later.append(
                f"ALTER TABLE {r.choice(TABLES)} ADD COLUMN y{len(later)} INT{must(0.3)}, "
                f"ADD COLUMN z{len(later)} INT{must(0.3)}, "
                f"ADD FOREIGN KEY (y{len(later)}, z{len(later)}) REFERENCES {t} (id, x);"
            )
    return "\n".join(out + later)


def _whole(full: Schema, rows: int) -> tuple[SymbolicDatabase, z3.Solver]:
    strings = Strings({"p", "q", "a", "b", *full.literals})
    whole = SymbolicDatabase(full, get_dialect("postgres"), strings, Calendar(2020, 2025, 0), rows)
    assert not whole.unread
    s = z3.Solver()
    s.set("timeout", 20_000)
    s.add(*whole.assertions())
    return whole, s


def makes_sense(full: Schema) -> bool:
    """Can every table hold a row? The rule does not look for CHECKs that contradict each other."""
    whole, s = _whole(full, 2)
    return bool(s.check(*(t.rows[0].present for t in whole.tables.values())) == z3.sat)


def can_be_completed(full: Schema, kept: Schema, read: set[str], db: Database) -> bool:
    whole, s = _whole(full, 6)
    strings = whole.strings
    codes = strings.placed(x for _, _, _, x in db.cells() if isinstance(x, str))

    def pin(term: Any, value: Any) -> None:
        s.add(z3.BoolVal(term == value) if isinstance(term, bool) else term == value)

    for name in read:
        table, rows = whole.tables[name], db.rows.get(name, [])
        for k, row in enumerate(table.rows):
            pin(row.present, k < len(rows))
            for c, x in zip(kept[name].columns, rows[k], strict=True) if k < len(rows) else ():
                cell = row.cells[table.names.index(c.name)]
                pin(cell.null, x is None)
                if x is not None:
                    pin(cell.val, codes[x] if c.type is T.TEXT else encode(x, c.type, strings).val)
    answer = s.check()
    assert answer != z3.unknown
    return bool(answer == z3.sat)


@pytest.mark.parametrize("part", range(4))
def test_what_is_left_out_can_always_be_filled_in(part: int) -> None:
    tried, dropped = 0, 0
    for n in range(scaled(60)):
        r = random.Random(100 * n + part)
        ddl = a_schema(r)
        full = Schema.from_ddl(ddl)
        if full.unread or not makes_sense(full):
            continue
        read = set(r.sample(TABLES, r.choice([1, 1, 2])))
        columns = {(t, c) for t in read for c in full[t].names if r.random() < 0.4}
        kept = full.restricted_to(read, columns)
        assert read <= set(kept.tables) and all(c in kept[t].names for t, c in columns)
        before, after = (sum(len(t.columns) for t in s.tables.values()) for s in (full, kept))
        dropped += before - after
        for db in Generator(kept, [], seed=n, max_rows=3).databases(3):
            if violations(kept, db) or not _passes(kept, db):
                continue
            story = f"{ddl}\n\nread {sorted(columns)}\n{kept.to_ddl()}\n{db.rows}"
            assert can_be_completed(full, kept, read, db), story
            tried += 1
    assert tried > scaled(60) and dropped > scaled(300), (tried, dropped)


def _passes(schema: Schema, db: Database) -> bool:
    """The CHECKs too, which the generator leaves to the engine."""
    import duckdb

    from tupleproof.data import insert_script

    c = duckdb.connect()
    for t in schema.tables.values():
        c.execute(f"CREATE TABLE {t.name} ({', '.join(f'{x.name} {x.sql}' for x in t.columns)})")
    c.execute(insert_script(schema, db) or "SELECT 1")
    return not any(
        c.execute(f"SELECT 1 FROM {t.name} WHERE NOT ({k.sql('duckdb')})").fetchone()
        for t in schema.tables.values()
        for k in t.checks
    )


def test_the_test_above_can_fail() -> None:
    """If the CHECK on the parent were dropped, a child could refer to a row that cannot exist."""
    full = Schema.from_ddl(
        "CREATE TABLE a (id INT PRIMARY KEY, CHECK (id > 1)); CREATE TABLE b (r INT REFERENCES a (id))"
    )
    kept = Schema.from_ddl("CREATE TABLE b (r INT)")
    assert not can_be_completed(full, kept, {"b"}, Database({"b": [(1,)]}))
    assert can_be_completed(full, kept, {"b"}, Database({"b": [(2,)]}))


A = "CREATE TABLE a (id INT PRIMARY KEY); "


@pytest.mark.parametrize(
    ("ddl", "read", "left"),
    [
        # Nobody reads b.a_id, and a row can always be added to a table that nobody reads.
        (A + "CREATE TABLE b (id INT, a_id INT NOT NULL REFERENCES a (id))", "b.id", {"b": ["id"]}),
        # Here a is read as well. A row in b means that there is one in a.
        (A + "CREATE TABLE b (id INT, a_id INT NOT NULL REFERENCES a (id))", "a.id b.id",
         {"a": ["id"], "b": ["id", "a_id"]}),
        # The same reference can be NULL, so it says nothing.
        (A + "CREATE TABLE b (id INT, a_id INT REFERENCES a (id))", "a.id b.id", {"a": ["id"], "b": ["id"]}),
        # Two rows with the same x can have different names. With different flags there can be only two.
        ("CREATE TABLE a (x INT, name TEXT, UNIQUE (x, name))", "a.x", {"a": ["x"]}),
        ("CREATE TABLE a (x INT, flag BOOLEAN NOT NULL, UNIQUE (x, flag))", "a.x", {"a": ["x", "flag"]}),
        # Up to 255 letters can still be anything. One of two values cannot.
        ("CREATE TABLE a (x INT, s TEXT CHECK (LENGTH(s) <= 255), UNIQUE (x, s))", "a.x", {"a": ["x"]}),
        ("CREATE TABLE a (x INT, s TEXT CHECK (s IN ('p', 'q')), UNIQUE (x, s))", "a.x", {"a": ["x", "s"]}),
        # COUNT(*) reads nothing, and there still has to be a column.
        ("CREATE TABLE a (x INT, id INT PRIMARY KEY)", "", {"a": ["id"]}),
    ],
)  # fmt: skip
def test_what_stays(ddl: str, read: str, left: dict[str, list[str]]) -> None:
    columns = {(c.split(".")[0], c.split(".")[1]) for c in read.split()}
    small = Schema.from_ddl(ddl).restricted_to({t for t, _ in columns} or {"a"}, columns)
    assert {t.name: list(t.names) for t in small.tables.values()} == left

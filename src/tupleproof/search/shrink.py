"""Making a counterexample as small and as plain as it can be.

A failing database found by luck is full of noise. This removes a row or simplifies a cell, checks
that the two queries still disagree, and repeats until nothing more can go. What is left is the
reason for the bug and nothing else. (The idea is delta debugging, from compiler testing.)

Every candidate of a round is tried in a single batch, so a round costs one query, not one per
candidate.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable
from decimal import Decimal
from typing import Any

from ..data import Cell, Database, simple_value, violations
from ..schema import Schema
from ..types import T

#: Given candidates, say for each whether the two queries still give different answers.
StillFails = Callable[[list[Database]], list[bool]]

MAX_ROUNDS = 60


def shrink(schema: Schema, db: Database, still_fails: StillFails) -> Database:
    best = db
    for step in (_fewer_rows, _plainer_cells):
        for _ in range(MAX_ROUNDS):
            candidates = [c for c in step(schema, best) if not violations(schema, c)]
            if not candidates:
                break
            verdicts = still_fails(candidates)
            winner = next((c for c, bad in zip(candidates, verdicts, strict=True) if bad), None)
            if winner is None:
                break
            best = winner
    return best


def _fewer_rows(schema: Schema, db: Database) -> list[Database]:
    """Drop a whole table's rows, then one row, then a row together with rows that refer to it."""
    out = []
    for t, rows in db.rows.items():
        if len(rows) > 1:
            smaller = db.copy()
            smaller.rows[t] = []
            out.append(smaller)
    for t, rows in db.rows.items():
        for k in range(len(rows)):
            smaller = db.copy()
            del smaller.rows[t][k]
            _drop_orphans(schema, smaller)
            out.append(smaller)
    return out


def _drop_orphans(schema: Schema, db: Database) -> None:
    changed = True
    while changed:
        changed = False
        for t in schema.tables.values():
            for f in t.foreign_keys:
                parent = schema[f.ref_table]
                known = {tuple(r[parent.names.index(c)] for c in f.ref_columns) for r in db.rows.get(parent.name, [])}
                at = [t.names.index(c) for c in f.columns]
                rows = db.rows.get(t.name, [])
                kept = [r for r in rows if None in (k := tuple(r[i] for i in at)) or k in known]
                if len(kept) != len(rows):
                    db.rows[t.name] = kept
                    changed = True


def _plainer_cells(schema: Schema, db: Database) -> list[Database]:
    """Replace values with simpler ones, changing equal values together so that joins survive."""
    out = []
    seen: set[tuple[T, Cell]] = set()
    for t, _, j, cell in db.cells():
        kind = schema[t].columns[j].type
        if cell is None or (kind, cell) in seen:
            continue
        seen.add((kind, cell))
        for plain in _simpler(kind, cell):
            out.append(_replace_everywhere(schema, db, kind, cell, plain))
    for table in schema.tables.values():
        for j, column in enumerate(table.columns):
            rows = db.rows.get(table.name, [])
            if sum(r[j] is None for r in rows) > 1:
                # Two NULLs may matter only because they are equal. Then two equal values do as well.
                filled = db.copy()
                same = simple_value(column.type, 1)
                filled.rows[table.name] = [(*r[:j], same, *r[j + 1 :]) if r[j] is None else r for r in rows]
                out.append(filled)
    for t, i, j, cell in db.cells():
        column = schema[t].columns[j]
        choices = _simpler(column.type, cell)
        if cell is None:
            choices = [simple_value(column.type, n) for n in (1, 2, 0)]
        for plain in choices:
            simpler = db.copy()
            row = list(simpler.rows[t][i])
            row[j] = plain
            simpler.rows[t][i] = tuple(row)
            out.append(simpler)
    return [c for c in out if _cost(c) < _cost(db)]


def _simpler(kind: T, cell: Cell) -> list[Cell]:
    if cell is None:
        return []
    options: list[Cell] = [simple_value(kind, n) for n in (1, 2, 3, 0)]
    if kind is T.TS and isinstance(cell, dt.datetime):
        options.append(dt.datetime(cell.year, cell.month, cell.day))
        options.append(cell.replace(microsecond=0))
    if kind is T.REAL and isinstance(cell, Decimal):
        options.append(cell.to_integral_value())
    return [o for o in options if o != cell and _weight(o) < _weight(cell)]


def _replace_everywhere(schema: Schema, db: Database, kind: T, old: Cell, new: Cell) -> Database:
    out = db.copy()
    for t, rows in out.rows.items():
        kinds = [c.type for c in schema[t].columns]
        out.rows[t] = [
            tuple(new if k is kind and c == old and c is not None else c for c, k in zip(r, kinds, strict=True))
            for r in rows
        ]
    return out


def _weight(v: Any) -> float:
    """How distracting a value is. NULL costs more than any plain value: it should mean something."""
    if v is None:
        return 6
    if isinstance(v, bool):
        return 0 if v else 0.1
    if isinstance(v, (int, Decimal)):
        n = abs(float(v))
        plainest = {1.0: 0.2, 2.0: 0.3, 3.0: 0.4, 0.0: 0.5}
        base = plainest.get(n, 1 + min(n, 1e6) / 1e6 + (n > 9))
        return base + (v < 0) + 2 * (v != int(v))
    if isinstance(v, dt.datetime):
        whole = v == dt.datetime(v.year, v.month, v.day)
        return _weight(v.date()) + (0 if whole else 1.5 if v.microsecond == 0 else 2)
    if isinstance(v, dt.date):
        plain = v.year == 2024 and v.month == 1
        return 0.2 + v.day / 100 if plain else 2 + abs(v.year - 2024) / 1e4
    if isinstance(v, str):
        return (0.2 + ord(v) / 1000 if len(v) == 1 and v.islower() else 1 + len(v) / 100) if v else 3
    return 1


def _cost(db: Database) -> float:
    return sum(10 + sum(_weight(c) for c in r) for rows in db.rows.values() for r in rows)

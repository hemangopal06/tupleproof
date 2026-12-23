"""Loads the public VeriEQL benchmark (LeetCode, Calcite and literature query pairs).

The data is CC BY-NC-SA and is not redistributed here. ``bench/fetch.sh`` clones the authors'
repository; this module only reads it.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import sqlglot
from sqlglot import exp

from tupleproof.schema import Column, ForeignKey, Schema, Table
from tupleproof.types import T

ROOT = Path(os.environ.get("VERIEQL_DIR", Path(__file__).parent / "data" / "VeriEQL"))
FILES = {
    "leetcode": "benchmarks/leetcode/leetcode.jsonlines",
    "calcite": "benchmarks/calcite/calcite2.jsonlines",
    "literature": "benchmarks/literature/literature.jsonlines",
}
#: LeetCode submissions are MySQL. Calcite and the literature pairs use standard SQL.
DIALECTS = {"leetcode": "mysql", "calcite": "postgres", "literature": "postgres"}

_TYPES = {
    "INT": T.INT, "INTEGER": T.INT, "BIGINT": T.INT, "NUMERIC": T.REAL, "DECIMAL": T.REAL,
    "FLOAT": T.REAL, "VARCHAR": T.TEXT, "TEXT": T.TEXT, "DATE": T.DATE, "TIME": T.TIME,
    "DATETIME": T.TS, "TIMESTAMP": T.TS, "BOOL": T.BOOL, "BOOLEAN": T.BOOL,
}  # fmt: skip


@dataclass(frozen=True)
class Case:
    suite: str
    #: Line number in the benchmark file. Its own "index" field repeats within LeetCode.
    index: int
    schema: Schema
    dialect: str
    a: str
    b: str
    #: Constraints in the benchmark that Tupleproof's schema model cannot express.
    dropped: tuple[str, ...]


class CannotLoad(Exception):
    pass


def _ref(v: dict[str, Any]) -> tuple[str, str]:
    table, column = v["value"].lower().split("__", 1)
    return table, column


def _operand(v: Any) -> tuple[str | None, exp.Expression]:
    """One side of a benchmark constraint: a column, a constant, or something we cannot read."""
    if isinstance(v, dict) and set(v) == {"value"}:
        table, column = _ref(v)
        return table, exp.column(column)
    if isinstance(v, dict) and set(v) == {"date"}:
        return None, exp.Literal.string(str(v["date"]))
    if isinstance(v, dict) and set(v) == {"literal"}:
        return _operand(v["literal"])
    if isinstance(v, bool) or v is None:
        raise CannotLoad(str(v))
    if isinstance(v, int | float):
        return None, exp.convert(v)
    if isinstance(v, str):
        return None, exp.Literal.string(v)
    raise CannotLoad(str(v))


_BINARY = {"gt": exp.GT, "gte": exp.GTE, "lt": exp.LT, "lte": exp.LTE, "neq": exp.NEQ, "eq": exp.EQ}


def _condition(c: dict[str, Any]) -> tuple[str, exp.Expression]:
    ((kind, v),) = c.items()
    if kind in _BINARY:
        (t1, a), (t2, b) = _operand(v[0]), _operand(v[1])
        tables = {t for t in (t1, t2) if t}
        if len(tables) != 1:
            raise CannotLoad(f"{kind} across tables")
        return tables.pop(), _BINARY[kind](this=a, expression=b)
    if kind == "between":
        t, x = _operand(v[0])
        (_, low), (_, high) = _operand(v[1]), _operand(v[2])
        return t or "", exp.Between(this=x, low=low, high=high)
    if kind == "in":
        t, x = _operand(v[0])
        return t or "", exp.In(this=x, expressions=[_operand(o)[1] for o in v[1]])
    raise CannotLoad(kind)


def build_schema(raw: dict[str, dict[str, str]], constraints: list[Any] | None) -> tuple[Schema, tuple[str, ...]]:
    columns: dict[str, dict[str, Column]] = {}
    checks: dict[str, list[exp.Expression]] = {}
    primary: dict[str, tuple[str, ...]] = {}
    unique: dict[str, list[tuple[str, ...]]] = {}
    foreign: dict[str, list[ForeignKey]] = {}
    dropped: list[str] = []
    for table, cols in raw.items():
        t = table.lower()
        columns[t], checks[t] = {}, []
        for name, kind in cols.items():
            n = name.lower()
            if kind.startswith("ENUM,"):
                columns[t][n] = Column(n, T.TEXT)
                labels = [exp.Literal.string(x) for x in kind.split(",")[1:]]
                checks[t].append(exp.In(this=exp.column(n), expressions=labels))
            elif kind.upper() in _TYPES:
                stored = {"BIGINT": "BIGINT", "FLOAT": "DOUBLE PRECISION"}.get(kind.upper(), "")
                columns[t][n] = Column(n, _TYPES[kind.upper()], declared=stored)
            else:
                raise CannotLoad(f"type {kind}")
    for c in constraints or []:
        kind = next(iter(c))
        try:
            if kind == "primary":
                refs = [_ref(v) for v in c[kind]]
                if refs[0][0] in primary:
                    unique.setdefault(refs[0][0], []).append(tuple(r[1] for r in refs))
                else:
                    primary[refs[0][0]] = tuple(r[1] for r in refs)
            elif kind == "foreign":
                (t1, c1), (t2, c2) = _ref(c[kind][0]), _ref(c[kind][1])
                foreign.setdefault(t1, []).append(ForeignKey((c1,), t2, (c2,)))
            elif kind == "not_null":
                t, n = _ref(c[kind])
                columns[t][n] = replace(columns[t][n], nullable=False)
            else:
                t, check = _condition(c)
                checks[t].append(check)
        except (CannotLoad, KeyError, ValueError, TypeError, IndexError):
            dropped.append(kind)
    tables = []
    for t, cols in columns.items():
        key = primary.get(t)
        fixed = [replace(x, nullable=x.nullable and not (key and x.name in key)) for x in cols.values()]
        keys = tuple(dict.fromkeys([*([key] if key else []), *unique.get(t, [])]))
        tables.append(Table(t, tuple(fixed), keys, tuple(foreign.get(t, [])), tuple(checks[t])))
    return Schema.of(tables), tuple(dropped)


def _star_order(schema: Schema, *queries: str) -> Schema:
    """Settle what ``SELECT * FROM EMP`` means for one Calcite pair.

    The benchmark was generated with two different column orders for EMP. One query of a pair says
    ``*`` and the other lists the columns, so the list shows which order that pair was made with.
    """
    emp = schema.tables.get("emp")
    if emp is None:
        return schema
    for q in queries:
        try:
            select = sqlglot.parse_one(q, read="postgres")
        except sqlglot.errors.SqlglotError:
            continue
        listed = [e.alias_or_name.lower() for e in select.selects]
        order = [n for n in dict.fromkeys(listed) if n in emp.names]
        if set(order) == set(emp.names):
            tables = dict(schema.tables)
            tables["emp"] = replace(emp, columns=tuple(emp.column(n) for n in order))
            return replace(schema, tables=tables)
    return schema


def load(suite: str) -> Iterator[Case]:
    path = ROOT / FILES[suite]
    if not path.exists():
        raise SystemExit(f"{path} is missing. Run bench/fetch.sh first.")
    cache: dict[str, tuple[Schema, tuple[str, ...]]] = {}
    with path.open() as f:
        for number, line in enumerate(f):
            r = json.loads(line)
            key = json.dumps([r["schema"], r["constraint"]], sort_keys=True)
            if key not in cache:
                cache[key] = build_schema(r["schema"], r["constraint"])
            schema, dropped = cache[key]
            a, b = r["pair"]
            if suite == "calcite":
                # Calcite names generated columns $f0, $f1. Elsewhere a dollar sign is a parameter.
                a, b = a.replace("$", "_"), b.replace("$", "_")
                schema = _star_order(schema, b, a)
            yield Case(suite, number, schema, DIALECTS[suite], a, b, dropped)

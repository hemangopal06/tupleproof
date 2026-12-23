"""The grid of ``mixtures.py`` on real engines: wherever the interpreter has an answer, it has to be theirs.

What it refuses is no mistake, only a proof less. The whole grid takes a while, so a run tries a part of it, and
``TUPLEPROOF_TEST_SCALE=100`` tries all.
"""

from __future__ import annotations

import math
import random
from collections.abc import Iterable, Sequence
from dataclasses import replace
from itertools import batched

import pytest

from tupleproof.engines import replayers
from tupleproof.engines.duck import Bench
from tupleproof.engines.lite import SQLiteReplay, text_dates
from tupleproof.engines.replay import Replayer
from tupleproof.engines.results import Result
from tupleproof.errors import EngineError, TupleproofError
from tupleproof.parse import Query, parse_query
from tupleproof.schema import Schema
from tupleproof.symbolic.concrete import Allowed, NotConcrete, allowed_answers, note_types

from . import mixtures
from .conftest import scaled

DB = mixtures.rows()


def answers(schema: Schema, dialect: str, texts: Iterable[str]) -> list[tuple[Query, Allowed | None]]:
    """What the interpreter says, and None where it says that the query stops with an error."""
    out: list[tuple[Query, Allowed | None]] = []
    for text in texts:
        try:
            q = parse_query(text, schema, dialect)
            note_types(q, schema, [DB])
            out.append((q, allowed_answers(q, schema, DB)))
        except (NotConcrete, TupleproofError, OverflowError) as e:
            if "stops with an error" in str(e):
                out.append((q, None))
    return out


def translated(schema: Schema, queries: Sequence[Query]) -> list[Result]:
    out = []
    for q in queries:
        bench = None
        try:
            bench = Bench(schema, [q])
            out.append(bench.run(DB)[0])
        except EngineError as e:  # it says that it has no translation, which is an answer too
            out.append(Result(error=str(e)))
        finally:
            if bench is not None:
                bench.close()
    return out


def replayed(engine: Replayer, schema: Schema, queries: Sequence[Query]) -> list[Result]:
    return [r for part in batched(queries, 200) for r in engine.many(schema, [DB], part)[1][0]]


def compare(dialect: str, engine: Replayer | None, count: int, seed: int) -> None:
    schema = Schema.from_ddl(mixtures.ddl(dialect), dialect)
    r = random.Random(seed)
    grid = list(mixtures.pairs(dialect))
    calls = list(mixtures.calls(dialect))
    texts = r.sample(grid, min(len(grid), scaled(count))) + r.sample(calls, min(len(calls), scaled(count // 2)))
    known = answers(schema, dialect, texts)
    queries = [q for q, _ in known]
    results = translated(schema, queries) if engine is None else replayed(engine, schema, queries)
    agreed, wrong = 0, []
    for (q, allowed), real in zip(known, results, strict=True):
        if not real.ok:  # SQL that this database does not have, or that this version of DuckDB cannot run
            continue
        rows = real.rows
        if any(isinstance(x, float) and not math.isfinite(x) for row in rows for x in row):
            continue  # division by zero in DuckDB, which every report leaves out
        if allowed is None:
            wrong.append(f"{q.text}\nonly the interpreter fails, and the engine says {rows}")
            continue
        if dialect == "sqlite":  # a date is text there
            allowed, rows = replace(allowed, answers=[text_dates(a) for a in allowed.answers]), text_dates(rows)
        if allowed.includes(rows):
            agreed += 1
        else:
            wrong.append(f"{q.text}\ninterpreter: {allowed.answers[0]}\nengine:      {rows}")
    assert not wrong, f"{len(wrong)} of {len(texts)}, such as\n" + "\n\n".join(wrong[:20])
    assert agreed > len(texts) * 0.1, f"only {agreed} of {len(texts)} were compared"


def test_on_duckdb() -> None:
    compare("duckdb", None, 1_000, 1)


def test_on_sqlite() -> None:
    compare("sqlite", SQLiteReplay(), 1_000, 2)


@pytest.mark.parametrize("dialect", ["postgres", "mysql", "sqlite"])
def test_translated_for_duckdb(dialect: str) -> None:
    compare(dialect, None, 1_000, 3)


def test_on_postgres(postgres_url: str) -> None:
    compare("postgres", replayers(postgres_url)[0], 1_200, 4)


def test_on_mysql(mysql_url: str) -> None:
    compare("mysql", replayers(mysql_url)[0], 1_200, 5)

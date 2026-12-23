"""Is "proven" ever wrong? Is "different" ever a false alarm?

The checker searches with DuckDB and proves with Z3, so neither may judge itself here. SQLite
checks the verdicts on random query pairs, and cvc5 checks Z3's proofs.
"""

from __future__ import annotations

import contextlib
import random
import sqlite3
import time
from pathlib import Path

import pytest

from tupleproof import Options, Verdict, check
from tupleproof.data import Database
from tupleproof.engines import replayers
from tupleproof.engines.results import same_rows
from tupleproof.errors import InvalidInput
from tupleproof.gallery import EXAMPLES
from tupleproof.parse import parse_query
from tupleproof.prover import Answer, Prover
from tupleproof.schema import Schema
from tupleproof.search.generate import Generator

from . import test_features, widegen
from .conftest import SHOP, scaled
from .sqlgen import SqlGen, mutate


def _random_pairs(count: int, seed: int, dialect: str) -> list[tuple[str, str]]:
    schema = Schema.from_ddl(SHOP, dialect)
    r = random.Random(seed)
    pairs = []
    while len(pairs) < count:
        a = SqlGen(r.randrange(10**9), dialect).query()
        b = mutate(a, r)
        with contextlib.suppress(InvalidInput):  # a slip can also break the syntax
            parse_query(b, schema, dialect)
            if a != b:
                pairs.append((a, b))
    return pairs


def _on_sqlite(schema: Schema, db: Database, *queries: str) -> list[tuple[tuple[object, ...], ...]]:
    c = sqlite3.connect(":memory:")
    for t in schema.tables.values():
        c.execute(f"CREATE TABLE {t.name} ({', '.join(t.names)})")
        for row in db.rows.get(t.name, []):
            marks = ", ".join("?" * len(row))
            c.execute(f"INSERT INTO {t.name} VALUES ({marks})", [getattr(v, "isoformat", lambda v=v: v)() for v in row])
    return [tuple(c.execute(q).fetchall()) for q in queries]


def test_verdicts_on_random_pairs_hold_on_another_engine() -> None:
    schema = Schema.from_ddl(SHOP, "sqlite")
    verdicts = dict.fromkeys(Verdict, 0)
    options = Options(max_rows=2, seconds=6, find_fixes=False)
    for n, (a, b) in enumerate(_random_pairs(scaled(60), 7, "sqlite")):
        report = check(schema, a, b, "sqlite", options)
        verdicts[report.verdict] += 1
        qa, qb = parse_query(a, schema, "sqlite"), parse_query(b, schema, "sqlite")
        small = schema.restricted_to(qa.tables | qb.tables)
        if report.verdict is Verdict.PROVEN and not report.proof.ties_excluded:  # type: ignore[union-attr]
            bound = report.proof.bound or 2  # type: ignore[union-attr]
            for db in Generator(small, [qa, qb], seed=1000 + n).databases(400):
                if max(map(len, db.rows.values()), default=0) <= bound:
                    x, y = _on_sqlite(small, db, a, b)
                    assert same_rows(x, y), f"proven, yet SQLite disagrees\n{a}\n{b}\n{db.rows}\n{x}\n{y}"
        if report.verdict is Verdict.DIFFERENT and not report.counterexample.on_tie:  # type: ignore[union-attr]
            ce = report.counterexample
            assert ce is not None
            rows = {t.name: [tuple(r) for r in t.rows] for t in ce.tables}
            shown = schema.restricted_to(qa.tables | qb.tables, {*qa.reads, *qb.reads})
            x, y = _on_sqlite(shown, Database(rows), a, b)
            assert not same_rows(x, y), f"SQLite sees no difference\n{a}\n{b}\n{rows}\n{x}"
    # The test means nothing if one verdict never comes up.
    enough = min(5, scaled(5))
    assert verdicts[Verdict.PROVEN] >= enough and verdicts[Verdict.DIFFERENT] >= enough, verdicts


@pytest.mark.parametrize("dialect", ["postgres", "mysql"])
def test_verdicts_on_the_whole_grammar_hold_on_the_real_server(dialect: str, request: pytest.FixtureRequest) -> None:
    """Pairs nobody chose, judged on data the checker did not choose. For MySQL some words come in two spellings."""
    engine = replayers(request.getfixturevalue(f"{dialect}_url"))[0]
    schema = Schema.from_ddl(widegen.ddl(dialect), dialect)
    options = Options(max_rows=2, seconds=5, find_fixes=False)
    verdicts = dict.fromkeys(Verdict, 0)
    for n in range(scaled(40)):
        r = random.Random(n)
        a = widegen.WideGen(800_000 + n, dialect, boxes=n % 2 == 0).query()
        b = mutate(a, r)
        try:
            qa, qb = parse_query(a, schema, dialect), parse_query(b, schema, dialect)
        except InvalidInput:
            continue
        report = check(schema, a, b, dialect, options)
        verdicts[report.verdict] += 1
        if report.proof is None or report.proof.ties_excluded:
            continue
        small = schema.restricted_to(qa.tables | qb.tables)
        window = Prover(small, qa, qb, time.monotonic() + 5).window
        fold = qa.dialect.ignores_case
        databases = [widegen.database(r, rows=report.proof.bound or 3, spellings=fold) for _ in range(100)]
        for db in databases:
            db.rows = {t: db.rows[t] for t in small.tables}
        databases = [db for db in databases if window.covers(db)]
        for db, (x, y) in zip(databases, engine.many(small, databases, [qa, qb])[1], strict=True):
            assert not (x.ok and y.ok) or same_rows(x.rows, y.rows, ignore_case=fold, tolerance=1e-4), (
                f"proven, yet the server disagrees\n{a}\n{b}\n{db.rows}\n{x.rows}\n{y.rows}"
            )
    assert verdicts[Verdict.PROVEN] >= scaled(5), verdicts


@pytest.mark.parametrize("example", [e for e in EXAMPLES if e.same], ids=lambda e: e.id)
def test_a_second_solver_accepts_the_proof(example) -> None:
    cvc5 = pytest.importorskip("cvc5")
    schema = Schema.from_ddl(example.schema, example.dialect)
    a, b = (parse_query(q, schema, example.dialect) for q in (example.a, example.b))
    prover = Prover(schema.restricted_to(a.tables | b.tables), a, b, time.monotonic() + 60)
    assert prover.decide(2).answer is Answer.SAME
    assert _ask_cvc5(cvc5, prover.smtlib(2)) == "unsat"


def test_the_second_solver_can_say_no() -> None:
    cvc5 = pytest.importorskip("cvc5")
    schema = Schema.from_ddl("CREATE TABLE t (id INT PRIMARY KEY, x INT)")
    a, b = (parse_query(q, schema) for q in ("SELECT COUNT(*) FROM t", "SELECT COUNT(x) FROM t"))
    assert _ask_cvc5(cvc5, Prover(schema, a, b, time.monotonic() + 60).smtlib(1)) == "sat"


def _ask_cvc5(cvc5, problem: str) -> str:  # type: ignore[no-untyped-def]
    terms = cvc5.TermManager()
    solver = cvc5.Solver(terms)
    solver.setOption("tlimit", "120000")
    symbols, answer = cvc5.SymbolManager(terms), ""
    parser = cvc5.InputParser(solver, symbols)
    parser.setStringInput(cvc5.InputLanguage.SMT_LIB_2_6, problem, "proof")
    while not (command := parser.nextCommand()).isNull():
        answer = str(command.invoke(solver, symbols)).strip() or answer
    return answer


def _to_prove() -> list[tuple[str, str, str]]:
    """The pairs in proofs.sql, each for every dialect that its heading names."""
    found, dialects = [], []
    for block in (Path(__file__).parent / "proofs.sql").read_text(encoding="utf-8").split("\n\n"):
        lines = block.strip().splitlines()
        while lines and lines[0].startswith("--"):
            dialects = lines.pop(0)[2:].split()
        if lines:
            a, b = lines
            found += [(dialect, a, b) for dialect in dialects]
    return found


@pytest.mark.parametrize("dialect", ["postgres", "mysql", "sqlite", "duckdb", "snowflake redshift bigquery"])
def test_what_has_to_be_proven_is(dialect: str) -> None:
    """A prover that never proves anything makes no mistakes either."""
    options = Options(max_rows=2, seconds=12, find_fixes=False)
    for name, a, b in _to_prove():
        if name in dialect.split():
            report = check(test_features.schema_for(name), a, b, name, options)
            assert report.verdict is Verdict.PROVEN, f"{name}: {report.reason or report.summary}\n{a}\n{b}"

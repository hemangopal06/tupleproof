"""Pairs that were once proven to match although a real database tells them apart.

They were found by a review whose only job was to break the prover, and every one was confirmed on the
engine it names. Many look odd. They filter on July, for example, because the test databases of the time had
no July in them, so that nothing but the solver stood between the mistake and the verdict.

Each pair is tried twice: with everything the checker has, and with the solver alone.
"""

from __future__ import annotations

import time
from typing import NamedTuple

import pytest

from tupleproof import InvalidInput, Options, Verdict, check
from tupleproof.errors import Unsupported
from tupleproof.parse import parse_query
from tupleproof.prover import Answer, Prover
from tupleproof.schema import Schema

VISITS = "CREATE TABLE visits (id INT PRIMARY KEY, day DATE NOT NULL)"
EVENTS = "CREATE TABLE t (id INT PRIMARY KEY, ts TIMESTAMP, day DATE, x INT)"
PLAIN = "CREATE TABLE t (id INT PRIMARY KEY, s VARCHAR(20), x INT)"
PAIR = "CREATE TABLE t (id INT PRIMARY KEY, a INT, b INT)"
SQLITE = "CREATE TABLE t (id INTEGER PRIMARY KEY, g INTEGER, x INTEGER)"
THREE = """
    CREATE TABLE a (id INT PRIMARY KEY); CREATE TABLE b (id INT PRIMARY KEY);
    CREATE TABLE c (id INT PRIMARY KEY, day DATE NOT NULL)
"""
NAMES = "CREATE TABLE a (id INT PRIMARY KEY, name VARCHAR(20)); CREATE TABLE b (id INT PRIMARY KEY, name VARCHAR(20))"
KINDS = "CREATE TABLE t (id INTEGER PRIMARY KEY, d DECIMAL(8, 2), ts TIMESTAMP, tm TIME)"
FINE = "CREATE TABLE t (id INTEGER PRIMARY KEY, ts DATETIME(6))"
LAG = "EXTRACT(MONTH FROM LAG(day) OVER (ORDER BY day, id)) AS prev"
JULY = "EXTRACT(MONTH FROM day) = 7"


class Case(NamedTuple):
    name: str
    dialects: str
    schema: str
    a: str
    b: str


CASES = [
    # Facts about dates that ruled out every database with a NULL date, or with one moved far away.
    Case(
        "a date that is NULL",
        "postgres mysql duckdb",
        VISITS,
        f"SELECT id, prev FROM (SELECT id, day, {LAG} FROM visits) q WHERE {JULY}",
        f"SELECT id, {LAG} FROM visits WHERE {JULY}",
    ),
    Case(
        "a date moved by years",
        "postgres duckdb",
        VISITS,
        f"SELECT id, day + INTERVAL '5 years' AS d FROM visits WHERE {JULY}",
        f"SELECT id, day + INTERVAL '10 years' AS d FROM visits WHERE {JULY}",
    ),
    Case(
        "a date long ago",
        "postgres duckdb",
        VISITS,
        "SELECT id FROM visits WHERE day <= CURRENT_DATE - INTERVAL '18 years'",
        "SELECT id FROM visits WHERE day <= CURRENT_DATE - INTERVAL '21 years'",
    ),
    Case(
        "a date long ago",
        "mysql",
        VISITS,
        "SELECT id FROM visits WHERE day <= DATE_SUB(CURDATE(), INTERVAL 18 YEAR)",
        "SELECT id FROM visits WHERE day <= DATE_SUB(CURDATE(), INTERVAL 21 YEAR)",
    ),
    Case(
        "a year written as a number",
        "postgres mysql duckdb",
        VISITS,
        "SELECT id FROM visits WHERE EXTRACT(YEAR FROM day) = 2019",
        "SELECT id FROM visits WHERE EXTRACT(YEAR FROM day) = 2018",
    ),
    # Facts about a text that is always NULL, which narrowed down the text it came from.
    Case(
        "a text that is NULL",
        "postgres duckdb",
        """
        CREATE TABLE c (id INT PRIMARY KEY, name TEXT NOT NULL);
        CREATE TABLE o (id INT PRIMARY KEY, c_id INT, day DATE NOT NULL)
        """,
        f"SELECT o.id FROM o LEFT JOIN c ON c.id = o.c_id WHERE {JULY} AND LOWER(c.name) = 'acme' "
        "AND NOT EXISTS (SELECT 1 FROM c x WHERE x.name <> 'acme')",
        "SELECT o.id FROM o WHERE FALSE",
    ),
    # Databases left out because "the query fails there", when it does not.
    Case(
        "a division that is guarded",
        "postgres",
        "CREATE TABLE t (id INT PRIMARY KEY, day DATE NOT NULL, x INT)",
        f"SELECT id FROM t WHERE {JULY} AND (x = 0 OR 100 / x > 5)",
        f"SELECT id FROM t WHERE {JULY} AND x <> 0 AND 100 / x > 5",
    ),
    # Rules that were wrong in every dialect.
    Case(
        "sorting by an output name",
        "postgres mysql sqlite duckdb",
        PAIR,
        "SELECT a AS total, b AS net FROM t ORDER BY total LIMIT 1",
        "SELECT a AS net, b AS total FROM t ORDER BY total LIMIT 1",
    ),
    Case(
        "distinct on an output name",
        "postgres",
        PAIR,
        "SELECT DISTINCT ON (k) a AS k, b AS v FROM t",
        "SELECT DISTINCT ON (k) a AS v, b AS k FROM t",
    ),
    Case(
        "a comma before a right join",
        "postgres mysql duckdb",
        THREE,
        f"SELECT c.id FROM a, b RIGHT JOIN c ON b.id = c.id WHERE {JULY}",
        f"SELECT c.id FROM a CROSS JOIN b RIGHT JOIN c ON b.id = c.id WHERE {JULY}",
    ),
    Case(
        "now is not midnight",
        "postgres mysql duckdb",
        EVENTS,
        "SELECT id FROM t WHERE ts <= CURRENT_TIMESTAMP",
        "SELECT id FROM t WHERE ts <= CURRENT_DATE",
    ),
    Case(
        "today is before now",
        "postgres duckdb",
        EVENTS,
        "SELECT id FROM t WHERE day < NOW()",
        "SELECT id FROM t WHERE day < CURRENT_DATE",
    ),
    Case(
        "a constraint that is not valid",
        "postgres",
        "CREATE TABLE t (id INT PRIMARY KEY, x INT); ALTER TABLE t ADD CONSTRAINT pos CHECK (x > 0) NOT VALID",
        "SELECT id FROM t WHERE x > 0",
        "SELECT id FROM t WHERE x IS NOT NULL",
    ),
    # PostgreSQL
    Case(
        "extract is a decimal",
        "postgres",
        EVENTS,
        "SELECT id, (EXTRACT(MONTH FROM day) - 1) / 3 + 1 AS q FROM t",
        "SELECT id, EXTRACT(QUARTER FROM day) AS q FROM t",
    ),
    Case(
        "seconds have a fraction",
        "postgres",
        EVENTS,
        "SELECT id FROM t WHERE EXTRACT(SECOND FROM ts) > 59",
        "SELECT id FROM t WHERE FALSE",
    ),
    Case(
        "1.5 and 1.50 are written differently",
        "postgres mysql",
        "CREATE TABLE a (id INT PRIMARY KEY, v DECIMAL(10,1)); CREATE TABLE b (id INT PRIMARY KEY, v DECIMAL(10,2))",
        "SELECT CAST(a.v AS CHAR(9)) AS s FROM a JOIN b ON a.v = b.v",
        "SELECT CAST(b.v AS CHAR(9)) AS s FROM a JOIN b ON a.v = b.v",
    ),
    Case(
        "true is written t by CONCAT",
        "postgres",
        "CREATE TABLE t (id INT PRIMARY KEY, flag BOOLEAN NOT NULL)",
        "SELECT CONCAT('flag=', flag) AS s FROM t",
        "SELECT 'flag=' || flag AS s FROM t",
    ),
    # MySQL and SQLite
    Case(
        "the logarithm of zero",
        "mysql sqlite",
        SQLITE,
        "SELECT id FROM t WHERE LN(x) IS NOT NULL",
        "SELECT id FROM t WHERE x IS NOT NULL",
    ),
    Case(
        "the root of a negative number",
        "mysql sqlite",
        SQLITE,
        "SELECT COUNT(SQRT(x)) AS n FROM t",
        "SELECT COUNT(x) AS n FROM t",
    ),
    Case(
        "a text that is no date",
        "mysql",
        PLAIN,
        "SELECT id FROM t WHERE CAST(s AS DATE) IS NULL",
        "SELECT id FROM t WHERE s IS NULL",
    ),
    Case(
        "accents are ignored",
        "mysql",
        PLAIN,
        "SELECT id FROM t WHERE s = 'café' AND s <> 'cafe'",
        "SELECT id FROM t WHERE s = 'café'",
    ),
    Case(
        "replace minds the case",
        "mysql",
        NAMES,
        "SELECT REPLACE(a.name, 'a', 'x') AS s FROM a JOIN b ON a.name = b.name",
        "SELECT REPLACE(b.name, 'a', 'x') AS s FROM a JOIN b ON a.name = b.name",
    ),
    Case(
        "a decimal in quotes cast to an integer",
        "mysql sqlite",
        SQLITE,
        "SELECT id FROM t WHERE x = CAST('1.5' AS INTEGER)",
        "SELECT id FROM t WHERE x = 2",
    ),
    Case(
        "a negative number cast to unsigned",
        "mysql",
        PLAIN,
        "SELECT id, CAST(x AS UNSIGNED) AS u FROM t",
        "SELECT id, x AS u FROM t",
    ),
    Case(
        "a primary key that may be NULL",
        "sqlite",
        "CREATE TABLE t (id INT PRIMARY KEY, x INT)",
        "SELECT COUNT(*) AS n FROM t",
        "SELECT COUNT(id) AS n FROM t",
    ),
    Case(
        "a subquery with several rows",
        "sqlite",
        "CREATE TABLE c (id INTEGER PRIMARY KEY); CREATE TABLE o (id INTEGER PRIMARY KEY, c_id INT, amount INT)",
        "SELECT c.id, (SELECT o.amount FROM o WHERE o.c_id = c.id) AS a FROM c",
        "SELECT c.id, o.amount AS a FROM c LEFT JOIN o ON o.c_id = c.id",
    ),
    Case(
        "a column beside MAX",
        "sqlite",
        SQLITE,
        "SELECT g, id, MAX(x) AS m FROM t GROUP BY g",
        "SELECT g, MIN(id) AS id, MAX(x) AS m FROM t GROUP BY g",
    ),
    # DuckDB
    Case(
        "a NULL inside a row",
        "duckdb",
        "CREATE TABLE t (id INT PRIMARY KEY, day DATE NOT NULL, a INT, s TEXT)",
        f"SELECT id FROM t WHERE {JULY} AND (a, s) NOT IN ((2, 'b'), (3, 'c'))",
        f"SELECT id FROM t WHERE {JULY} AND NOT (a = 2 AND s = 'b') AND NOT (a = 3 AND s = 'c')",
    ),
    # Found much later, when what real engines return was held against what the solver thinks possible. Values that
    # are equal and are written differently, read as text by a function that the solver does not look inside.
    Case("decimal places", "mysql", KINDS, "SELECT LEFT(d, 5) AS v FROM t", "SELECT LEFT(d + 0.000, 5) AS v FROM t"),
    Case("their number", "mysql", KINDS, "SELECT LENGTH(d) AS v FROM t", "SELECT LENGTH(d * 1.0) AS v FROM t"),
    Case("joined", "mysql", KINDS, "SELECT GROUP_CONCAT(d) AS v FROM t", "SELECT GROUP_CONCAT(d * 1.0) AS v FROM t"),
    Case(
        "in a list", "duckdb", KINDS, "SELECT STRING_AGG(d, ',') v FROM t", "SELECT STRING_AGG(d * 1.0, ',') v FROM t"
    ),
    Case(
        "searched",
        "mysql",
        KINDS,
        "SELECT id FROM t WHERE d REGEXP '5$'",
        "SELECT id FROM t WHERE d * 1.0 REGEXP '5$'",
    ),
    Case("a whole number", "sqlite", KINDS, "SELECT LENGTH(d) AS v FROM t", "SELECT LENGTH(d * 1.0) AS v FROM t"),
    Case(
        "digits of a second",
        "mysql",
        KINDS,
        "SELECT LENGTH(ts) AS v FROM t",
        "SELECT LENGTH(CAST(ts AS DATETIME(3))) AS v FROM t",
    ),
    # Times whose fraction or whole time of day got lost on the way to the solver.
    Case(
        "a format that shows the hour",
        "postgres",
        KINDS,
        "SELECT TO_CHAR(ts, 'HH24:MI') AS v FROM t",
        "SELECT TO_CHAR(ts::date, 'HH24:MI') AS v FROM t",
    ),
    Case("a time cut short", "postgres", KINDS, "SELECT tm AS v FROM t", "SELECT tm::time(0) AS v FROM t"),
    Case("a timestamp cut short", "postgres", KINDS, "SELECT ts AS v FROM t", "SELECT ts::timestamp(0) AS v FROM t"),
    Case("one cut by default", "mysql", FINE, "SELECT ts AS v FROM t", "SELECT CAST(ts AS DATETIME) AS v FROM t"),
    # 'Café' = 'cafe' in MySQL, but [a-z] does not match an é.
    Case(
        "equal texts, spelled differently",
        "mysql",
        "CREATE TABLE t (id INTEGER PRIMARY KEY, s VARCHAR(20))",
        "SELECT a.id FROM t a JOIN t b ON a.s = b.s WHERE a.s REGEXP '^[a-z]+$'",
        "SELECT a.id FROM t a JOIN t b ON a.s = b.s WHERE b.s REGEXP '^[a-z]+$'",
    ),
    # MySQL rounds a cast to whole seconds, but not a moment that is written out. The parser makes them look alike.
    Case(
        "half a second before midnight",
        "mysql",
        FINE,
        "SELECT id FROM t WHERE ts < TIMESTAMP '2024-01-31 23:59:59.5'",
        "SELECT id FROM t WHERE ts < TIMESTAMP '2024-02-01 00:00:00'",
    ),
]
EACH = [pytest.param(c, d, id=f"{c.name} - {d}") for c in CASES for d in c.dialects.split()]


@pytest.mark.parametrize(("case", "dialect"), EACH)
def test_it_is_not_proven_any_more(case: Case, dialect: str) -> None:
    options = Options(max_rows=2, seconds=8, find_fixes=False)
    assert check(case.schema, case.a, case.b, dialect, options).verdict is not Verdict.PROVEN


@pytest.mark.parametrize(("case", "dialect"), EACH)
def test_the_solver_alone_does_not_prove_it_either(case: Case, dialect: str) -> None:
    schema = Schema.from_ddl(case.schema, dialect)
    a, b = parse_query(case.a, schema, dialect), parse_query(case.b, schema, dialect)
    prover = Prover(schema.restricted_to(a.tables | b.tables), a, b, time.monotonic() + 20)
    try:
        answers = [prover.decide(bound).answer for bound in (1, 2)]
    except Unsupported:
        return
    assert answers != [Answer.SAME, Answer.SAME]


@pytest.mark.parametrize(
    ("dialect", "schema", "a", "b", "says"),
    [
        (
            "postgres",
            "CREATE TABLE t (id INT PRIMARY KEY, tz TIMESTAMPTZ)",
            "SELECT id, tz + INTERVAL '1 day' AS n FROM t",
            "SELECT id, tz + INTERVAL '24 hours' AS n FROM t",
            "read as UTC",
        ),
        (
            "postgres",
            "CREATE TABLE t (id INT PRIMARY KEY, f REAL)",
            "SELECT id FROM t WHERE f = 0.1",
            "SELECT id FROM t WHERE CAST(f AS NUMERIC) = 0.1",
            "floating point are not modelled",
        ),
        (
            "postgres",
            "CREATE TABLE t (id INT PRIMARY KEY, n NUMERIC)",
            "SELECT id FROM t WHERE n - n = 0",
            "SELECT id FROM t WHERE n IS NOT NULL",
            "NaN",
        ),
        (
            "mysql",
            "CREATE TABLE t (id INT PRIMARY KEY, active BOOLEAN)",
            "SELECT id FROM t WHERE active",
            "SELECT id FROM t WHERE active = TRUE",
            "hold only true, false or NULL",
        ),
        (
            "bigquery",
            "CREATE TABLE t (id INT64, x INT64, PRIMARY KEY (id) NOT ENFORCED)",
            "SELECT DISTINCT id FROM t",
            "SELECT id FROM t",
            "does not enforce keys",
        ),
    ],
)
def test_what_is_not_modelled_is_said(dialect: str, schema: str, a: str, b: str, says: str) -> None:
    """These proofs hold in the world the report describes, and it has to describe it."""
    report = check(schema, a, b, dialect, Options(max_rows=2, seconds=8))
    assert report.verdict is Verdict.PROVEN and report.proof is not None
    assert any(says in line for line in report.proof.scope), report.proof.scope


@pytest.mark.parametrize("dialect", ["postgres", "mysql"])
def test_an_enum_is_not_sorted_by_the_alphabet(dialect: str) -> None:
    ddl = {
        "postgres": "CREATE TYPE prio AS ENUM ('low', 'medium', 'high'); CREATE TABLE t (id INT, p prio NOT NULL)",
        "mysql": "CREATE TABLE t (id INT, p ENUM('low', 'medium', 'high') NOT NULL)",
    }[dialect]
    for query in (
        "SELECT id FROM t WHERE p >= 'medium'",
        "SELECT MAX(p) FROM t",
        "SELECT id FROM t ORDER BY p LIMIT 1",
    ):
        with pytest.raises(InvalidInput, match="ENUM column is sorted"):
            check(ddl, query, "SELECT id FROM t", dialect)
    sorted_twice = check(ddl, "SELECT id FROM t ORDER BY p, id", "SELECT id FROM t ORDER BY p DESC, id", dialect)
    assert sorted_twice.verdict is Verdict.PROVEN  # the same rows, and nothing is claimed about their order
    same = check(ddl, "SELECT id FROM t WHERE p <> 'low'", "SELECT id FROM t WHERE p IN ('medium', 'high')", dialect)
    assert same.verdict is Verdict.PROVEN


# ----------------------------------------------------------------- true verdict, false claim


def test_a_constraint_that_matters_from_three_rows_on_is_named() -> None:
    schema = "CREATE TABLE m (a BOOLEAN NOT NULL, b INT NOT NULL, UNIQUE (a, b))"
    a, b = "SELECT b FROM m GROUP BY b HAVING COUNT(*) <= 2", "SELECT DISTINCT b FROM m"
    report = check(schema, a, b, options=Options(max_rows=3, seconds=10))
    assert report.proof is not None and "(a, b) in m is unique" in report.proof.relied_on


def test_a_condition_that_is_not_enough_is_not_suggested() -> None:
    a, b = "SELECT g FROM t GROUP BY g HAVING COUNT(*) < 6", "SELECT DISTINCT g FROM t WHERE g IS NOT NULL"
    report = check("CREATE TABLE t (id INT PRIMARY KEY, g INT)", a, b, options=Options(seconds=10))
    assert report.verdict is Verdict.DIFFERENT
    assert all([x.sentence for x in f.assumptions] != ["t.g is never NULL"] for f in report.fixes)


def test_no_condition_is_suggested_when_there_is_none() -> None:
    schema = "CREATE TABLE p (id INT PRIMARY KEY, price DECIMAL(10, 2))"
    report = check(schema, "SELECT '$' || price AS s FROM p", "SELECT '$' || (price * 1.00) AS s FROM p")
    assert report.verdict is Verdict.DIFFERENT and all(f.assumptions for f in report.fixes)


@pytest.mark.parametrize(
    ("schema", "a", "b"),
    [
        (
            """
            CREATE TABLE persons (id INT PRIMARY KEY);
            CREATE TABLE employees (id INT PRIMARY KEY REFERENCES persons (id));
            CREATE TABLE managers (id INT PRIMARY KEY REFERENCES employees (id))
            """,
            "SELECT m.id FROM managers m",
            "SELECT m.id FROM managers m JOIN persons p ON p.id = m.id",
        ),
        (
            """
            CREATE TABLE c (id INT PRIMARY KEY CHECK (id > 0));
            CREATE TABLE o (id INT PRIMARY KEY, c_id INT REFERENCES c (id))
            """,
            "SELECT id FROM o WHERE c_id > 0",
            "SELECT id FROM o WHERE c_id IS NOT NULL",
        ),
    ],
)
def test_a_table_that_no_query_reads_can_still_matter(schema: str, a: str, b: str) -> None:
    """These were called different, on data that the foreign keys rule out."""
    assert check(schema, a, b, options=Options(max_rows=3, seconds=10)).verdict is Verdict.PROVEN

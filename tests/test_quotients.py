"""``AVG(x) * 100`` is 33.3333 in MySQL, and 33.3300 when the average was stored on the way. And a stored average is
not equal to the same average that was not stored.

The solver takes a quotient as exact. So where that matters nothing may be called proven, and where it is said not
to matter, a real MySQL has to return exactly the same.
"""

from __future__ import annotations

import random

import pytest

from tupleproof import Options, Verdict, check
from tupleproof.data import Database
from tupleproof.engines import replayers
from tupleproof.engines.results import same_rows
from tupleproof.parse import parse_query
from tupleproof.quotients import depends_on_lost_digits
from tupleproof.schema import Schema

from .conftest import scaled

SCHEMA = Schema.from_ddl("CREATE TABLE q (id INT PRIMARY KEY, g INT, r INT, p INT, d DECIMAL(8, 2))", "mysql")
AVERAGE = "SELECT AVG(r < 3) AS s FROM q"

MATTERS = [
    ("SELECT AVG(r < 3) * 100 AS x FROM q", f"WITH a AS ({AVERAGE}) SELECT s * 100 AS x FROM a"),
    ("SELECT AVG(r < 3) * 100 AS x FROM q", f"SELECT s * 100 AS x FROM ({AVERAGE}) AS t"),
    ("SELECT (SELECT AVG(r) FROM q) * 100 AS x FROM q", "SELECT AVG(r) OVER () * 100 AS x FROM q"),
    ("SELECT r / p * 100 AS x FROM q", "SELECT ROUND(r / p, 4) * 100 AS x FROM q"),
    ("SELECT r / p * 100 AS x FROM q", "SELECT ROUND(r / p, 6) * 100 AS x FROM q"),
    ("SELECT r / p > 0.3333 AS x FROM q", "SELECT s > 0.3333 AS x FROM (SELECT DISTINCT id, r / p AS s FROM q) AS t"),
    ("SELECT AVG(r / p) AS x FROM q", "SELECT AVG(s) AS x FROM (SELECT DISTINCT id, r / p AS s FROM q) AS t"),
    (
        "SELECT SUM(r / p) * 100 AS x FROM q",
        "SELECT SUM(s) * 100 AS x FROM (SELECT DISTINCT id, r / p AS s FROM q) AS t",
    ),
    ("SELECT AVG(r) + AVG(p) AS x FROM q", "SELECT a + b AS x FROM (SELECT AVG(r) AS a, AVG(p) AS b FROM q) AS t"),
    ("SELECT AVG(d) * 3 AS x FROM q", "SELECT s * 3 AS x FROM (SELECT AVG(d) AS s FROM q LIMIT 1) AS t"),
    (
        "SELECT MAX(s) * 9 AS x FROM (SELECT r / p AS s FROM q) AS t",
        "SELECT MAX(s) * 9 AS x FROM (SELECT r / p AS s FROM q GROUP BY id) AS t",
    ),
    (
        "SELECT g FROM q GROUP BY g HAVING AVG(r) > (SELECT AVG(r) FROM q)",
        "WITH a AS (SELECT g, AVG(r) AS s FROM q GROUP BY g) SELECT g FROM a WHERE s > (SELECT AVG(r) FROM q)",
    ),
    (
        "SELECT g FROM q GROUP BY g HAVING AVG(r) >= (SELECT AVG(r) FROM q)",
        "SELECT g FROM q GROUP BY g HAVING AVG(r) >= (SELECT s FROM (SELECT AVG(r) AS s FROM q) AS t)",
    ),
    (
        "SELECT COUNT(r) > 0 AS x FROM q GROUP BY g",
        "SELECT COALESCE(AVG(r) IN (SELECT AVG(r) FROM q GROUP BY g), FALSE) AS x FROM q GROUP BY g",
    ),
    (
        "SELECT id FROM q WHERE r IS NOT NULL",
        "SELECT id FROM q AS a WHERE EXISTS (SELECT 1 FROM q AS b WHERE b.r / 3 = a.r / 3)",
    ),
    ("SELECT COUNT(DISTINCT r) AS x FROM q", "SELECT COUNT(DISTINCT r / 30000) AS x FROM q"),
    ("SELECT id FROM q ORDER BY r DESC, id LIMIT 1", "SELECT id FROM q ORDER BY r / 30000 DESC, id LIMIT 1"),
    ("SELECT COUNT(*) AS x FROM q GROUP BY r", "SELECT COUNT(*) AS x FROM q GROUP BY r / 30000"),
    ("SELECT id, RANK() OVER (ORDER BY r) AS x FROM q", "SELECT id, RANK() OVER (ORDER BY r / 30000) AS x FROM q"),
    (
        "SELECT id, COUNT(*) OVER (PARTITION BY r) AS x FROM q",
        "SELECT id, COUNT(*) OVER (PARTITION BY r / 30000) AS x FROM q",
    ),
    ("SELECT MAX(r) = MIN(r) AS x FROM q GROUP BY g", "SELECT MAX(r / 30000) = MIN(r / 30000) AS x FROM q GROUP BY g"),
    (
        "SELECT COUNT(*) AS x FROM (SELECT r FROM q UNION SELECT r FROM q) AS t",
        "SELECT COUNT(*) AS x FROM (SELECT r / 30000 FROM q UNION SELECT r / 30000 FROM q) AS t",
    ),
    (
        "SELECT id, SUM(r) OVER (ORDER BY id) / 3 AS x FROM q",
        "SELECT id, SUM(r / 3) OVER (ORDER BY id) AS x FROM q",
    ),
    ("SELECT r = r AS x FROM q", "SELECT r / 3 * 3 = r AS x FROM q"),
    ("SELECT ROUND(r / 2, 0) AS x FROM q", "SELECT ROUND(r / 3 * 3 / 2, 0) AS x FROM q"),
    (
        "SELECT CASE WHEN COUNT(r) > 0 THEN 1 END AS x FROM q",
        "SELECT a = b AS x FROM (SELECT AVG(r) AS a FROM q) AS s, (SELECT AVG(r * 1.0) AS b FROM q) AS t",
    ),
]
HARMLESS = [
    ("SELECT AVG(r) AS x FROM q", "SELECT a AS x FROM (SELECT AVG(r) AS a FROM q) AS t"),
    ("SELECT ROUND(AVG(d), 2) AS x FROM q", "SELECT ROUND(a, 2) AS x FROM (SELECT AVG(d) AS a FROM q) AS t"),
    (
        "SELECT ROUND(100 * SUM(r < 3) / COUNT(*), 2) AS x FROM q",
        "SELECT ROUND(s, 2) AS x FROM (SELECT 100 * SUM(r < 3) / COUNT(*) AS s FROM q) AS t",
    ),
    ("SELECT r / p * 100 AS x FROM q", "SELECT s * 100 AS x FROM (SELECT r / p AS s FROM q) AS t"),
    (
        "SELECT id FROM q WHERE r > (SELECT AVG(r) FROM q)",
        "SELECT q.id FROM q JOIN (SELECT AVG(r) AS a FROM q) AS t ON q.r > t.a",
    ),
    (
        "SELECT id FROM q WHERE d >= (SELECT AVG(d) FROM q)",
        "SELECT id FROM (SELECT id, d, AVG(d) OVER () AS a FROM q) AS t WHERE d >= a",
    ),
    (
        "SELECT g FROM q GROUP BY g HAVING AVG(r) > 1.5",
        "SELECT g FROM (SELECT g, AVG(r) AS a FROM q GROUP BY g) AS t WHERE a > 1.5",
    ),
    (
        "SELECT CAST(ROUND(AVG(r), 1) AS CHAR) AS x FROM q",
        "SELECT CAST(ROUND(a, 1) AS CHAR) AS x FROM (SELECT AVG(r) AS a FROM q) AS t",
    ),
    (
        f"SELECT s * 100 AS x FROM ({AVERAGE}) AS t",
        "WITH a AS (SELECT AVG(q.r < 3) AS m FROM q) SELECT m * 100 AS y FROM a",
    ),
    (
        "SELECT g FROM q GROUP BY g HAVING AVG(r) * 100 >= 150",
        "SELECT g FROM q GROUP BY g HAVING SUM(r) * 100 >= 150 * COUNT(r)",
    ),
    (
        "SELECT g, ROUND(AVG(r / p), 2) AS x FROM q GROUP BY g",
        "SELECT g, ROUND(SUM(r / p) / COUNT(r / p), 2) AS x FROM q GROUP BY g",
    ),
    (
        "SELECT g FROM q GROUP BY g ORDER BY AVG(r) DESC, g LIMIT 1",
        "SELECT g FROM (SELECT g, RANK() OVER (ORDER BY AVG(r) DESC, g) AS k FROM q GROUP BY g) AS t WHERE k = 1",
    ),
    (
        "WITH a AS (SELECT g, AVG(r) AS s FROM q GROUP BY g) SELECT g FROM a WHERE s = (SELECT MAX(s) FROM a)",
        "SELECT g FROM (SELECT g, AVG(r) AS s, RANK() OVER (ORDER BY AVG(r) DESC) AS k FROM q GROUP BY g) AS t "
        "WHERE k = 1 AND s IS NOT NULL",
    ),
    ("SELECT r / 100 * 3 AS x FROM q", "SELECT s * 3 AS x FROM (SELECT DISTINCT id, r / 100 AS s FROM q) AS t"),
    ("SELECT DISTINCT r / 30000 AS x FROM q", "SELECT r / 30000 AS x FROM q GROUP BY r / 30000"),
    (
        "SELECT g FROM q GROUP BY g HAVING AVG(r) > (SELECT AVG(r) FROM q)",
        "SELECT g FROM q GROUP BY g HAVING SUM(r) / COUNT(r) > (SELECT SUM(r) / COUNT(r) FROM q)",
    ),
]


def databases(n: int) -> list[Database]:
    r = random.Random(8)

    def row(k: int) -> tuple[object, ...]:
        return (
            k,
            r.choice([1, 2, None]),
            r.choice([1, 2, 3, 5, None]),
            r.choice([3, 6, 7, None]),
            r.choice([0.5, 1.25, 7]),
        )

    return [Database({"q": [row(k) for k in range(1, r.randint(0, 7) + 1)]}) for _ in range(n)]


def disagreements(a: str, b: str, url: str) -> int:
    """How often MySQL returns something else, to the last digit."""
    queries = [parse_query(x, SCHEMA, "mysql") for x in (a, b)]
    server, n = replayers(url)[0], 0
    for db in databases(scaled(25)):
        x, y = server(SCHEMA, db, queries)[1]
        assert x.ok and y.ok, (x.error, y.error)
        n += sorted(map(str, x.rows)) != sorted(map(str, y.rows))
    return n


@pytest.mark.parametrize(("a", "b"), MATTERS)
def test_what_is_cut_is_not_called_proven(a: str, b: str) -> None:
    for x, y, which in ((a, b, "second"), (b, a, "first")):
        found = depends_on_lost_digits(SCHEMA, *(parse_query(q, SCHEMA, "mysql") for q in (x, y)))
        assert found is not None and found[0] == which
    report = check(SCHEMA, a, b, "mysql", Options(max_rows=2, seconds=4))
    assert report.verdict is Verdict.TESTED and "decimal places" in (report.reason or "")


@pytest.mark.parametrize(("a", "b"), HARMLESS)
def test_what_does_not_matter_is_still_proven(a: str, b: str) -> None:
    assert depends_on_lost_digits(SCHEMA, *(parse_query(q, SCHEMA, "mysql") for q in (a, b))) is None
    assert check(SCHEMA, a, b, "mysql", Options(max_rows=2, seconds=20)).verdict is Verdict.PROVEN


def test_mysql_agrees_about_which_is_which(mysql_url: str) -> None:
    assert [pair for pair in MATTERS if not disagreements(*pair, mysql_url)] == []
    assert [pair for pair in HARMLESS if disagreements(*pair, mysql_url)] == []


#: The same number of each group in different words. ``{o}`` is where an OVER clause goes.
VALUES = [
    ("AVG(r){o}", "SUM(r){o} / COUNT(r){o}"),
    ("AVG(d){o}", "SUM(d){o} / COUNT(d){o}"),
    ("AVG(r * 1.0){o}", "AVG(r){o}", "SUM(r){o} * 1.0 / COUNT(r){o}"),
    ("AVG(r){o} * 100", "100 * SUM(r){o} / COUNT(r){o}", "AVG(r * 100){o}"),
    ("AVG(r){o} * 3", "SUM(r * 3){o} / COUNT(r){o}"),
    ("AVG(r / p){o}", "SUM(r / p){o} / COUNT(r / p){o}"),
    ("SUM(r / 3){o}", "SUM(r){o} / 3"),
    ("MAX(r / 30000){o}", "MAX(r){o} / 30000"),
    ("SUM(d){o} / SUM(r){o}",),
    ("ROUND(AVG(r){o}, 2)", "ROUND(SUM(r){o} / COUNT(r){o}, 2)"),
    ("ABS(AVG(r){o} - 2)", "ABS(2 - SUM(r){o} / COUNT(r){o})"),
]
#: Where the number is taken, and where the one of the whole table is.
PLACES = [
    "(SELECT g, {} AS s FROM q GROUP BY g)",
    "(SELECT g, {} AS s FROM q GROUP BY g HAVING COUNT(*) > 0 ORDER BY g LIMIT 9)",
    "(SELECT g, s FROM (SELECT g, {} AS s FROM q GROUP BY g) AS y)",
    "(SELECT a.g, (SELECT {} FROM q WHERE q.g <=> a.g) AS s FROM (SELECT DISTINCT g FROM q) AS a)",
    "(SELECT DISTINCT g, {} AS s FROM q)",
]
WHOLE = ["(SELECT {} FROM q)", "(SELECT s FROM (SELECT {} AS s FROM q) AS w)"]
USES = [
    "SELECT g, s AS x FROM {t}",
    "SELECT g, s * 100 AS x FROM {t}",
    "SELECT g, ROUND(s, 2) AS x FROM {t}",
    "SELECT g, s < {w} AS x FROM {t}",
    "SELECT g FROM {t} WHERE s >= 2",
    "SELECT g FROM {t} WHERE s = {w}",
    "SELECT g FROM {t} WHERE s > {w}",
    "SELECT g FROM {t} WHERE s = (SELECT MAX(s) FROM {u})",
    "SELECT g FROM {t} ORDER BY s DESC, g LIMIT 1",
    "SELECT COUNT(DISTINCT s) AS x FROM {t}",
    "SELECT t.g FROM {t} JOIN {u} ON t.s = u.s",
]


def in_other_words(r: random.Random) -> tuple[str, str]:
    """Two queries that are equal as long as no digit is lost."""
    use, value = r.choice(USES), r.choice(VALUES)

    def write() -> str:
        def table() -> str:
            place = r.choice(PLACES)
            return place.format(r.choice(value).format(o=" OVER (PARTITION BY g)" if place == PLACES[-1] else ""))

        whole = r.choice(WHOLE).format(r.choice(value).format(o=""))
        return use.format(t=f"{table()} AS t", u=f"{table()} AS u", w=whole)

    return write(), write()


def test_where_no_lost_digit_is_seen_mysql_agrees(mysql_url: str) -> None:
    r, pairs = random.Random(22), []
    while len(pairs) < scaled(150):
        a, b = (parse_query(q, SCHEMA, "mysql") for q in in_other_words(r))
        if a.text != b.text and depends_on_lost_digits(SCHEMA, a, b) is None:
            pairs.append((a, b))
    server = replayers(mysql_url)[0]
    for db in databases(scaled(12)):
        results = server(SCHEMA, db, [q for pair in pairs for q in pair])[1]
        assert all(x.ok for x in results)
        for k, (a, b) in enumerate(pairs):
            x, y = results[2 * k : 2 * k + 2]
            assert same_rows(x.rows, y.rows, tolerance=a.dialect.tolerance), (a.text, b.text, db)


@pytest.mark.parametrize(
    "pair",
    [
        MATTERS[0],
        (
            "SELECT g FROM q GROUP BY g HAVING AVG(r) > (SELECT AVG(r) FROM q)",
            "WITH a AS (SELECT g, AVG(r) AS s FROM q GROUP BY g) SELECT g FROM a WHERE s > (SELECT AVG(r) FROM q)",
        ),
    ],
)
def test_a_real_mysql_shows_the_lost_digits(pair: tuple[str, str], mysql_url: str) -> None:
    report = check(SCHEMA, *pair, "mysql", Options(replay_on=replayers(mysql_url)))
    assert report.verdict is Verdict.DIFFERENT and report.counterexample is not None
    assert [x.split()[0] for x in report.counterexample.confirmed_on] == ["MySQL"]
    assert report.explanation is not None and report.explanation.trap == "cut-quotient"

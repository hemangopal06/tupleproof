"""SQL as people write it: operators without parentheses, joins and set operations in a row, odd spellings.

What the parser makes of such a text has to be what the database makes of it. So these are run on the real engines
exactly as they stand here, and not as the package would write them.
"""

from __future__ import annotations

import datetime as dt
import random
import sqlite3
from collections.abc import Callable, Iterator, Sequence
from itertools import product
from typing import Any

import duckdb
import psycopg

from tupleproof.data import Database, insert_script
from tupleproof.engines import replayers
from tupleproof.engines.my import MySQLReplay, MySQLSession
from tupleproof.schema import Schema

DDL = """
CREATE TABLE t (id INT PRIMARY KEY, i INT, j INT, k INT, b BOOLEAN, c BOOLEAN, s VARCHAR(10), d DATE);
CREATE TABLE q (x INT, y INT); CREATE TABLE r (x INT, z INT);
CREATE TABLE u (x INT, y INT); CREATE TABLE v (y INT, z INT);
"""


def rows() -> Database:
    t = []
    for n, (i, j, k) in enumerate(product((0, 1, 2, 5, None), (1, 3, 4), (2, 3)), 1):
        b, c = (True, False, None)[n % 3], (True, False, None)[n // 3 % 3]
        t.append((n, i, j, k, b, c, ("a", "1", "ab", None)[n % 4], dt.date(2024, 1, 1 + n % 28)))
    return Database(
        {
            "t": t,
            "q": [(1, 1), (1, 1), (2, 3), (4, None)],
            "r": [(1, 1), (2, 2), (2, 2), (None, 5)],
            "u": [(2, 3), (3, 1), (1, 1), (5, 4)],
            "v": [(1, 1), (3, 2), (3, 5), (None, 1)],
        }
    )


Run = Callable[[str], Sequence[tuple[Any, ...]]]


def as_written(dialect: str, url: str | None) -> tuple[Run, Callable[[], None], type[Exception]]:
    """A way to run a text on the engine itself, one to close it, and what it raises."""
    schema, script = Schema.from_ddl(DDL, dialect), insert_script(Schema.from_ddl(DDL, dialect), rows())
    if dialect == "mysql":
        server = replayers(url)[0]
        assert isinstance(server, MySQLReplay)
        session = MySQLSession(server.dsn, schema)
        session.run(rows(), [])

        def on_mysql(text: str) -> Sequence[tuple[Any, ...]]:
            session.cursor.execute(text)
            return session.cursor.fetchall()

        return on_mysql, session.close, Exception
    if dialect == "postgres":
        c = psycopg.connect(url or "", autocommit=True)
        c.execute(DDL.replace("CREATE TABLE", "CREATE TEMP TABLE").encode())
        c.execute(script.encode())
        return lambda text: c.execute(text.encode(), prepare=False).fetchall(), c.close, psycopg.Error
    if dialect == "sqlite":
        lite = sqlite3.connect(":memory:")
        lite.executescript(DDL + script.replace("DATE '", "'"))
        return lambda text: lite.execute(text).fetchall(), lite.close, sqlite3.Error
    duck = duckdb.connect()
    duck.execute(DDL + script)
    return lambda text: duck.execute(text).fetchall(), duck.close, duckdb.Error


_BETWEEN = "+ - * / % || = <> != < <= > >= AND OR LIKE".split()
_BETWEEN += ["NOT LIKE", "IS DISTINCT FROM", "IS NOT DISTINCT FROM"]
_OWN = {
    "mysql": ["&&", "<=>", "DIV", "MOD", "XOR", "&", "|", "^", "<<", ">>", "REGEXP", "NOT REGEXP", "IS"],
    "postgres": ["^", "&", "|", "#", "<<", ">>", "~", "!~", "~*", "ILIKE", "IS"],
    "duckdb": ["^", "**", "&", "|", "<<", ">>", "~", "//", "ILIKE", "==", "IS", "GLOB"],
    "sqlite": ["&", "|", "<<", ">>", "==", "IS", "IS NOT", "GLOB"],
}
_BEFORE = ["NOT", "-", "+", "~"]
_AFTER = [
    "IS NULL", "IS NOT NULL", "IS TRUE", "IS NOT TRUE", "IS FALSE", "IN (1, 2)", "NOT IN (1, 2)", "BETWEEN 1 AND 3",
    "NOT BETWEEN 1 AND 3", "BETWEEN 1 AND 1 + 1", "BETWEEN 0 AND i",
]  # fmt: skip
_AFTER_OWN = {
    "mysql": ["IS UNKNOWN"],
    "postgres": ["ISNULL", "NOTNULL", "IS UNKNOWN", "::int", "::text", "::numeric", "::boolean"],
    "duckdb": ["ISNULL", "NOTNULL", "NOT NULL", "::int", "::text", "::boolean"],
    "sqlite": ["ISNULL", "NOTNULL", "NOT NULL"],
}


def operators(dialect: str, r: random.Random) -> Iterator[str]:
    """Up to five values with operators between, before and after them."""
    between, after = _BETWEEN + _OWN[dialect], _AFTER + _AFTER_OWN[dialect]
    before = _BEFORE + (["!", "BINARY"] if dialect == "mysql" else [])
    numbers, truths = ["i", "j", "k", "2", "3"], ["b", "c", "TRUE"]
    while True:
        parts = []
        values = r.choice([numbers, truths, numbers + truths, [*numbers, "s", "'1'"]])
        for n in range(r.randint(2, 5)):
            parts += [r.choice(between)] if n else []
            parts += [r.choice(before)] if r.random() < 0.15 else []
            parts.append(r.choice(values))
            parts += [r.choice(after)] if r.random() < 0.15 else []
        yield f"SELECT id, {' '.join(parts)} AS x FROM t"


def statements() -> Iterator[str]:
    selects = ["SELECT x FROM q", "SELECT x FROM r", "SELECT y FROM u", "SELECT z FROM v"]
    a, b, c, d = selects
    ways = ["UNION", "UNION ALL", "INTERSECT", "EXCEPT", "INTERSECT ALL", "EXCEPT ALL"]
    for one, two in product(ways, repeat=2):
        yield f"{a} {one} {b} {two} {c}"
        yield f"{a} {one} {b} {two} {c} ORDER BY x LIMIT 2"
        yield from (f"{a} {one} {b} {two} {c} {three} {d}" for three in ways)
    joins = ["JOIN", "LEFT JOIN", "RIGHT JOIN", "FULL JOIN"]
    for one, two in product([*joins, "SEMI JOIN", "ANTI JOIN"], joins):
        yield f"SELECT q.y, r.z, u.y FROM q {one} r ON q.x = r.x {two} u ON u.x = r.x"
        yield f"SELECT q.y, r.z, u.y FROM q {one} r {two} u ON u.x = r.x ON q.x = r.x"
        yield f"SELECT * FROM q {one} r USING (x) {two} u USING (x)"
        yield f"SELECT x FROM q {one} r USING (x) {two} u USING (x)"
        yield f"SELECT q.y, r.z, v.y FROM q, r {one} v ON v.z = r.z {two} u ON u.x = r.x WHERE q.x = r.x"
        yield f"SELECT q.y, r.z, v.y FROM q {one} r ON q.x = r.x, v {two} u ON u.y = v.y"
        yield f"SELECT * FROM q NATURAL {one} r NATURAL {two} u"
    yield from _CLAUSES


_CLAUSES = [
    "SELECT x FROM q WHERE x > 1 OR x < 3 AND y = 9",
    "SELECT x FROM q WHERE NOT x > 1 AND y = 1",
    "SELECT DISTINCT (x), y FROM q",
    "SELECT x y FROM q",
    "SELECT x AS y, y AS x FROM q ORDER BY y LIMIT 1",
    "SELECT x AS y FROM q GROUP BY y",
    "SELECT -x AS x FROM q ORDER BY x LIMIT 1",
    "SELECT -x AS x FROM q ORDER BY x + 0 LIMIT 1",
    "SELECT x FROM q ORDER BY -x LIMIT 1",
    "SELECT x FROM q ORDER BY 1 DESC LIMIT 2",
    "SELECT x, COUNT(*) FROM q GROUP BY 1",
    "SELECT x FROM q ORDER BY x LIMIT 1, 2",
    "SELECT x FROM q ORDER BY x OFFSET 1",
    "SELECT x FROM q ORDER BY x FETCH FIRST 2 ROWS ONLY",
    "SELECT x FROM q UNION SELECT x FROM r ORDER BY x LIMIT 1",
    "(SELECT x FROM q ORDER BY x LIMIT 1) UNION ALL (SELECT x FROM r ORDER BY x DESC LIMIT 1)",
    "SELECT x FROM q WHERE (x, y) IN (SELECT x, z FROM r)",
    "SELECT CASE x WHEN 1 THEN 'a' WHEN 2 THEN 'b' END FROM q",
    "SELECT CASE WHEN x = 1 THEN 1 ELSE 2 END + 1 FROM q",
    "SELECT o.p FROM q AS o (p, z)",
    "SELECT p FROM (SELECT x, y FROM q) AS o (p, z)",
    "SELECT COUNT(x) - COUNT(DISTINCT x) FROM q",
    "SELECT x, SUM(y) OVER (w ORDER BY x) FROM q WINDOW w AS (PARTITION BY y)",
    "WITH q AS (SELECT x, y FROM q WHERE x > 1) SELECT x FROM q",
    "WITH q AS (SELECT x FROM r) SELECT x FROM (WITH q AS (SELECT y AS x FROM u) SELECT x FROM q) AS o",
    "SELECT NOT (x, y) IS NULL, (x, y) = (1, 1) FROM q",
    "SELECT COUNT(DISTINCT x, y) FROM q",
    "SELECT q.x FROM (q JOIN r ON q.x = r.x)",
    "SELECT q.x FROM (q, r) WHERE q.x = r.x",
    "SELECT q.x FROM q JOIN r",
    "SELECT x FROM q WHERE x AND NOT y",
    "SELECT x AS y FROM q HAVING y > 1",
    "SELECT x AS y, SUM(y) FROM q GROUP BY y",
    "SELECT x + 1 AS y FROM q GROUP BY y",
    "SELECT y AS x FROM q ORDER BY q.x LIMIT 1",
    "SELECT y AS x, x AS y FROM q ORDER BY x + y, x LIMIT 2",
    "SELECT x FROM q ORDER BY 1 + 0 LIMIT 100",
    "SELECT x FROM q ORDER BY 'x' LIMIT 100",
    "SELECT x, y, COUNT(*) FROM q GROUP BY x, ROLLUP (y)",
    "SELECT x, COUNT(*) FROM q GROUP BY ()",
    "SELECT CASE x WHEN NULL THEN 1 ELSE 0 END, CASE TRUE WHEN x = 1 THEN 1 ELSE 0 END FROM q",
    "SELECT x FROM q WHERE x > ALL (SELECT y FROM q WHERE FALSE)",
    "SELECT x FROM q WHERE EXISTS (SELECT NULL)",
    "SELECT x FROM q WHERE x BETWEEN SYMMETRIC 3 AND 1 OR x BETWEEN 3 AND 1",
    "SELECT COUNT(1), COUNT(NULL), COUNT(x), COUNT(*), COUNT(x > 1), COUNT(x > 1 OR NULL) FROM q",
    "SELECT x, SUM(x) OVER (ORDER BY x ROWS 1 PRECEDING), SUM(x) OVER (ORDER BY x) FROM q",
    "SELECT x, LAST_VALUE(y) OVER (ORDER BY x, y) FROM q",
    "SELECT x, SUM(COUNT(*)) OVER () FROM q GROUP BY x",
    "SELECT q.x, o.m FROM q, LATERAL (SELECT MAX(z) AS m FROM r WHERE r.x = q.x) AS o",
    "SELECT x FROM q WHERE x > 1 IS TRUE",
    "SELECT x FROM q WHERE x <> 1 IS NOT FALSE",
    "SELECT -5 / 2, 5 / -2, -5 % 3, 5 % -3, 5 / 2.0, 100 / 10 / 5, 8 / 4 * 2, 9 % 5 % 3 FROM q",
    "SELECT 5 DIV 2, -5 DIV 2, 5 MOD 3, MOD(-5, 3) FROM q",
    "SELECT INTERVAL 1 DAY + d, d - INTERVAL 1 MONTH, d + INTERVAL (i + 1) DAY FROM t",
    "SELECT d + INTERVAL '1 day', d + INTERVAL '1' DAY, d - DATE '2024-01-01' FROM t",
    "SELECT d + INTERVAL 1 + 1 DAY FROM t",
    "SELECT MAX(x, y), MIN(x, 2) FROM q",
    "SELECT x FROM q GROUP BY ALL",
    "SELECT * EXCLUDE (y) FROM q",
    "SELECT x + 1 AS a FROM q WHERE a > 2",
]

SPELLINGS = {
    "mysql": [
        "SELECT x--1\nFROM q",
        "SELECT x -- 1\nFROM q",
        "SELECT x # 1\nFROM q",
        "SELECT x /* /* */ + 1 /* */ FROM q",
        "SELECT /*+ NO_MERGE(q) MAX_EXECUTION_TIME(1000) */ x FROM q",
        "SELECT /*! DISTINCT */ x FROM q",
        "SELECT x FROM q /*!50000 WHERE x > 1 */",
        "SELECT /*M! DISTINCT */ x FROM q",
        r"SELECT 'it''s', 'it\'s', "
        '"it\'s", "a""b"'
        r", 'a\nb', 'a\\b', 'a\%b', 'a\_b', 'a\db', 'a\tb', 'a\0b', 'a\Zb', 'a\"b' FROM q",
        "SELECT 'a' 'b', 'a'\n'b' FROM q",
        "SELECT _utf8mb4'A' = 'a', _binary'A' = 'a' FROM q",
        "SELECT _utf8mb4'A' = 'a' FROM q",
        "SELECT x FROM q WHERE x = 1e0 OR x = 2. OR x = .4e1",
        "SELECT !x, NOT x, - -x, +x FROM q",
        "SELECT x || y, x && y FROM q",
        "SELECT x FROM q USE INDEX () WHERE x > 1",
        "SELECT (SELECT COUNT(*) FROM q) / 2 AS half FROM DUAL WHERE 1 = 1",
        "SELECT o.x, q.y FROM (SELECT 1 AS x FROM dual UNION SELECT 5 FROM dual) AS o LEFT JOIN q USING (x)",
        "SELECT COUNT(*) FROM dual WHERE 1 = 0",
    ],
    "postgres": [
        "SELECT x--1\nFROM q",
        "SELECT x /* /* */ + 1 */ FROM q",
        r"SELECT 'it''s', 'a\nb', 'a'" "\n'b' FROM q",
        "SELECT x FROM q WHERE x = 0x1 OR x = 1_0 OR x = 2. OR x = .4e1",
        "SELECT \"x\", q.\"y\", 'a' || 'b' || x FROM q",
        "SELECT x::numeric::text, CAST(x AS text) FROM q",
    ],
    "duckdb": [
        "SELECT x /* /* */ + 1 */ FROM q",
        r"SELECT 'it''s', 'a\nb' FROM q",
        "SELECT x FROM q WHERE x = 1_0 OR x = 2. OR x = .4e1",
        "SELECT x // 2, x ** 2, x == 1 FROM q",
        "FROM q SELECT x",
    ],
    "sqlite": [
        "SELECT x /* /* */ + 1 /* */ FROM q",
        "SELECT x--1\nFROM q",
        r"SELECT 'it''s', 'a\nb', [x], `y`" ' , "x" FROM q',
        "SELECT x FROM q WHERE x = 0x1 OR x = 2. OR x = .4e1",
        "SELECT y IS TRUE, y IS NOT DISTINCT FROM TRUE, y IS DISTINCT FROM TRUE, y = TRUE, y IS NOT TRUE FROM q",
        "SELECT x FROM q WHERE y NOT NULL AND x NOTNULL",
    ],
}

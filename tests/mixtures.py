"""Every pair of types in every place where two values meet, and every function on every type.

Random queries put a number next to a number. People also write ``COALESCE(points, '0')``, which is text in MySQL and
sorts 10 before 9, and no random query ever did. So this writes them all down.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterator
from decimal import Decimal

from tupleproof.data import Database

#: What some types are called.
_NAMES = {
    "postgres": ("TIMESTAMP", "DOUBLE PRECISION"),
    "mysql": ("DATETIME", "DOUBLE"),
    "duckdb": ("TIMESTAMP", "DOUBLE"),
    "sqlite": ("DATETIME", "REAL"),
}


def ddl(dialect: str) -> str:
    ts, number = _NAMES[dialect]
    return (
        "CREATE TABLE t (id INT PRIMARY KEY, i INT, big BIGINT, n DECIMAL(10,2), "
        f"f {number}, d DATE, ts {ts}, tm TIME, b BOOLEAN, s VARCHAR(30))"
    )


def rows() -> Database:
    """Zeros, noon and midnight, numbers that sort differently as text, and texts that look like something else."""
    day, at, clock = dt.date, dt.datetime, dt.time
    n = Decimal
    return Database(
        {
            "t": [
                (1, 0, 0, n("0.00"), 0.0, day(2024, 1, 31), at(2024, 1, 31), clock(0), False, "0"),
                (2, 1, 10, n("1.50"), 1.5, day(2024, 2, 1), at(2024, 1, 31, 9), clock(0, 0, 9), True, "2024-01-31"),
                (3, 2, 2, n("2.00"), 2.0, day(2023, 12, 31), at(2024, 1, 31, 9, 0, 1), clock(9), True, "1.5"),
                (
                    4,
                    -1,
                    20240131,
                    n("0.33"),
                    100000.0,
                    day(1000, 1, 1),
                    at(2024, 2, 1),
                    clock(23, 59, 59),
                    False,
                    "abc",
                ),
                (5, 10, 1, n("10.00"), 0.25, day(2024, 10, 1), at(2024, 10, 1), clock(0, 9), True, "09:00"),
                (6, None, None, None, None, None, None, None, None, None),
                (7, 9, 9, n("9.10"), 9.0, day(2024, 1, 1), at(2023, 12, 31, 23, 59, 59), clock(12), None, "true"),
                (8, 2024, 2024, n("1.00"), 1.0, day(2024, 1, 31), at(2024, 1, 31), clock(9), True, "1"),
            ]
        }
    )


_COMMON = """
    i; big; n; f; d; ts; tm; b; s; '1'; '10'; '1.5'; '0'; 'abc'; ''; 'true'; '-1'; ' 1 '; '1e1'; '1/3'; '2024-01-31';
    '2024-01-31 09:00:00'; '09:00:00'; '09:00'; '9:00'; '09'; '2024-1-31'; '2024-01'; 1; 1.5; -1; TRUE; NULL; (i + 0);
    (big + 1); (n * 2); (i / 2); (i = 1); UPPER(s); CASE WHEN id > 3 THEN i END; COALESCE(s, s); COALESCE(d, d);
    NULLIF(d, NULL); COALESCE(i, '1'); COALESCE(n, '1'); COALESCE(d, '2024-01-31'); COALESCE(ts, '2024-01-31 09:00:00');
    (SELECT '2024-01-31'); (SELECT '1'); (SELECT MAX(i) FROM t); (SELECT MAX(d) FROM t)
"""
_OWN = {
    "postgres": """
        DATE '2024-01-31'; ts::time; ts::date; (d + 1); (d + INTERVAL '1 day'); i::text; EXTRACT(YEAR FROM d);
        DATE_TRUNC('month', d); TO_CHAR(d, 'YYYY-MM')
    """,
    "mysql": """
        DATE '2024-01-31'; TIME(ts); DATE(ts); DATE_ADD('2024-01-31', INTERVAL 1 DAY); DATE_ADD(d, INTERVAL 1 DAY);
        DATE_ADD(ts, INTERVAL 1 HOUR); YEAR(d); GREATEST(d, '2024-02-01'); CAST('2024-01-31' AS DATE);
        IF(id > 3, d, '2024-01-31'); DATE_FORMAT(d, '%Y-%m'); CAST(i AS UNSIGNED)
    """,
    "duckdb": """
        DATE '2024-01-31'; ts::time; ts::date; (d + 1); (d + INTERVAL 1 DAY); i::VARCHAR; EXTRACT(YEAR FROM d);
        DATE_TRUNC('month', d)
    """,
    "sqlite": "DATE(ts); TIME(ts); DATE(d, '+1 day'); STRFTIME('%Y', d); CAST(i AS TEXT)",
}


def values(dialect: str) -> list[str]:
    return [x.strip() for x in f"{_COMMON};{_OWN[dialect]}".split(";")]


def places(dialect: str) -> list[str]:
    """Where ``{a}`` and ``{b}`` meet. The last ones show in which order the result sorts."""
    greatest = "MAX" if dialect == "sqlite" else "GREATEST"
    alike = {"mysql": "<=>", "sqlite": "IS"}.get(dialect, "IS NOT DISTINCT FROM")
    joined = "CONCAT({a}, {b})" if dialect == "mysql" else "{a} || {b}"
    shown = [
        "{a} = {b}", "{a} < {b}", "{a} <= {b}", "{a} <> {b}", "{a} IN ({b})", "{a} IN ({b}, {b})",
        "{a} BETWEEN {b} AND {b}", "CASE {a} WHEN {b} THEN 1 ELSE 0 END",
        "CASE WHEN id > 3 THEN {a} ELSE {b} END", "COALESCE({a}, {b})",
        "NULLIF({a}, {b})", f"{greatest}({{a}}, {{b}})", f"{{a}} {alike} {{b}}", "({a}, 1) = ({b}, 1)",
        "{a} IN (SELECT {b} FROM t WHERE id <> 6)", "{a} + {b}", "{a} - {b}", "{a} * {b}", joined,
    ]  # fmt: skip
    if dialect in ("postgres", "mysql"):
        shown.append("{a} = ANY (SELECT {b} FROM t WHERE id <> 6)")
    if dialect == "mysql":
        shown.append("IF(id > 3, {a}, {b})")
    return [
        *(f"SELECT id, {x} AS x FROM t" for x in shown),
        "SELECT {a} / {b} AS x FROM t WHERE id = 5",
        "SELECT {a} AS x FROM t WHERE id < 4 UNION ALL SELECT {b} FROM t WHERE id > 3",
        "SELECT {a} AS x FROM t UNION SELECT {b} FROM t",
        "SELECT SUM(COALESCE({a}, {b})) AS x FROM t",
        "SELECT MAX(COALESCE({a}, {b})) AS x FROM t",
        "SELECT id FROM t ORDER BY COALESCE({a}, {b}), id LIMIT 4",
        "SELECT id FROM t ORDER BY CASE WHEN id > 3 THEN {a} ELSE {b} END, id LIMIT 5",
    ]


def pairs(dialect: str) -> Iterator[str]:
    for place in places(dialect):
        for a in values(dialect):
            for b in values(dialect):
                if not (a.startswith("'") and b.startswith("'")):
                    yield place.format(a=a, b=b)


_FUNCTIONS = """
    ABS CEIL FLOOR ROUND SIGN SQRT EXP LN LENGTH UPPER LOWER TRIM LTRIM RTRIM REVERSE MD5 DATE YEAR MONTH DAY HOUR
    MINUTE SECOND DAYOFWEEK DAYOFMONTH DAYOFYEAR WEEKDAY WEEK QUARTER LAST_DAY TO_DAYS TIME DATETIME CHAR_LENGTH
    JULIANDAY INITCAP CBRT TRUNC LOG
""".split()
_AGGREGATES = "SUM AVG MIN MAX COUNT ANY_VALUE STDDEV VARIANCE BOOL_OR BOOL_AND TOTAL".split()
_TYPES = [
    "INT", "BIGINT", "DECIMAL(10,1)", "DECIMAL(10,0)", "DECIMAL", "DOUBLE", "FLOAT", "REAL", "DOUBLE PRECISION", "DATE",
    "TIMESTAMP", "TIMESTAMP(0)", "DATETIME", "TIME", "BOOLEAN", "VARCHAR", "VARCHAR(5)", "CHAR", "CHAR(5)", "TEXT",
    "SIGNED", "UNSIGNED",
]  # fmt: skip
_FORMS = [
    "-{a}", "NOT {a}", "{a} IS NULL", "{a} IS TRUE", "CASE WHEN {a} THEN 1 ELSE 0 END", "{a} LIKE '%1%'",
    "{a} LIKE '2024%'", "ROUND({a}, 1)", "ROUND({a}, -1)", "{a} % 2", "POWER({a}, 2)", "LEFT({a}, 4)",
    "RIGHT({a}, 2)", "SUBSTR({a}, 2, 3)",
    "REPLACE({a}, '1', '9')", "CONCAT({a}, 'x')", "CONCAT_WS('-', {a}, 'x')", "CONCAT_WS('-', 'x', {a}, 'y')",
    "{a} || 'x'", "LPAD({a}, 6, '0')", "REPEAT({a}, 2)", "POSITION('1' IN {a})", "LOCATE('1', {a})", "INSTR({a}, '1')",
    "EXTRACT(YEAR FROM {a})", "EXTRACT(HOUR FROM {a})", "DATE_TRUNC('month', {a})", "TO_CHAR({a}, 'YYYY-MM-DD')",
    "{a} + INTERVAL '1' DAY", "{a} - INTERVAL '1' MONTH", "DATE_ADD({a}, INTERVAL 1 DAY)",
    "DATE_SUB({a}, INTERVAL 1 HOUR)", "DATEDIFF({a}, '2024-01-01')", "TIMESTAMPDIFF(DAY, {a}, '2024-03-01')",
    "TIMESTAMPDIFF(MONTH, {a}, '2024-03-01')",
    "DATE_FORMAT({a}, '%Y-%m')", "STRFTIME('%Y-%m', {a})", "DATE({a}, '+1 day')", "DATETIME({a})", "IF({a}, 1, 0)",
    "IFNULL({a}, 0)", "COALESCE({a}, 0)", "GREATEST({a}, 0)", "{a} DIV 2", "TRUNCATE({a}, 1)", "FIELD({a}, 1, 2)",
]  # fmt: skip


def calls(dialect: str) -> Iterator[str]:
    for a in values(dialect):
        for name in _AGGREGATES:
            yield f"SELECT {name}({a}) AS x FROM t"
        yield f"SELECT COUNT(DISTINCT {a}) AS x FROM t"
        yield f"SELECT SUM(DISTINCT {a}) AS x FROM t"
        for name in _FUNCTIONS:
            yield f"SELECT id, {name}({a}) AS x FROM t"
        for kind in _TYPES:
            if "UNSIGNED" not in a or "DECIMAL" not in kind:  # -1 becomes too large for them, and overflow is left out
                yield f"SELECT id, CAST({a} AS {kind}) AS x FROM t"
        for form in _FORMS:
            yield f"SELECT id, {form.format(a=a)} AS x FROM t"

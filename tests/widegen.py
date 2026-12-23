"""A grammar of SQL, for testing the interpreter on combinations nobody thinks of.

``sqlgen.py`` writes queries that look like what people write, and can break them on purpose. This one
aims for coverage: every function, join, frame and set operation, nested in each other, over data full of
NULLs, month ends and empty strings. Most of these queries make no sense. Each still has one right answer.

A rule is a line of SQL with gaps. ``{int}`` is filled with another integer expression, ``{.int}`` with a
column or a constant, ``{=int}`` with a constant, and ``{unit}`` with a word from a list. The letters in
front say which dialects have it: PostgreSQL, MySQL, SQLite, DuckDB.
"""

from __future__ import annotations

import datetime as dt
import random
import re
from decimal import Decimal

from tupleproof.data import Database

TABLES = {
    "emp": {
        "id": "int", "boss": "int", "dept": "int", "pay": "int", "rate": "dec", "name": "text",
        "active": "bool", "hired": "date", "seen": "ts",
    },
    "dep": {"id": "int", "name": "text", "budget": "int", "opened": "date"},
    "log": {"emp_id": "int", "day": "date", "hours": "int", "note": "text"},
}  # fmt: skip

DDL = """
CREATE TABLE emp (
  id INTEGER PRIMARY KEY, boss INT, dept INT, pay INT, rate DECIMAL(8, 2), name VARCHAR(20), active BOOLEAN,
  hired DATE, seen TIMESTAMP
);
CREATE TABLE dep (id INTEGER PRIMARY KEY, name VARCHAR(20), budget BIGINT, opened DATE);
CREATE TABLE log (emp_id INT, day DATE NOT NULL, hours INT, note VARCHAR(20));
"""


def ddl(dialect: str) -> str:
    """The same tables everywhere. MySQL drops the fraction of a second unless it is asked for."""
    return DDL.replace("TIMESTAMP", "TIMESTAMP(6)") if dialect == "mysql" else DDL


RULES = {
    "int": """
        pmsd ({int} + {int})
        pmsd ({int} - {int})
        pmsd ({int} * {int})
        pmsd ({int} % {k})
        pmsd (- {.int})
        pmsd ABS({int})
        pmd  SIGN({int})
        pmsd NULLIF({int}, {int})
        pmsd COALESCE({int}, {int}, {=int})
        pmsd CASE WHEN {bool} THEN {int} WHEN {.bool} THEN {int} ELSE {int} END
        pmsd CASE WHEN {bool} THEN {int} END
        pmsd CASE {int} WHEN {=int} THEN {int} WHEN NULL THEN 99 ELSE {=int} END
        pmd  GREATEST({int}, {int})
        pmd  LEAST({int}, {int}, {int})
        s    MAX({int}, {int})
        s    MIN({int}, {int})
        pmsd LENGTH({text})
        ps   ({int} / {k})
        m    ({int} DIV {k})
        d    ({int} // {k})
        psd  CAST({dec} AS INTEGER)
        m    CAST({dec} AS SIGNED)
        m    CAST({.int} AS UNSIGNED)
        ms   CAST({=text} AS INTEGER)
        psd  CAST({bool} AS INTEGER)
        md   EXTRACT({part} FROM {date})
        md   EXTRACT({clock} FROM {.ts})
        p    CAST(EXTRACT({part} FROM {date}) AS INTEGER)
        p    ({.date} - {.date})
        p    POSITION({=text} IN {text})
        m    DATEDIFF({date}, {date})
        m    {mysql_part}({date})
        m    WEEKDAY({date})
        m    FIELD({text}, {=text}, {.text})
        m    IF({bool}, {int}, {int})
        m    TIMESTAMPDIFF({clock}, {.ts}, {.ts})
        d    DATE_DIFF('{span}', {date}, {date})
        s    CAST(STRFTIME('{digits}', {.date}) AS INTEGER)
        pmsd (SELECT {MANY} FROM {FROM} WHERE {LINK})
        pmsd (SELECT {EXTREME}({OWN int}) FROM {FROM} WHERE {LINK})
        pmsd (SELECT {OWN int} FROM {FROM} WHERE {LINK} ORDER BY {OWN int}, {KEY} LIMIT 1)
    """,
    "dec": """
        pmsd ({dec} + {int})
        pmsd ({dec} * {int})
        pmsd ({dec} - {dec})
        pmd  ({dec} / {k})
        pmsd ({int} / {half})
        p    (EXTRACT({part} FROM {date}) / {k})
        p    EXTRACT(SECOND FROM {.ts})
        pmsd ROUND({dec}, {places})
        pmsd ROUND({dec})
        pmd  ROUND({dec}, -1)
        pmd  FLOOR({dec})
        pmd  CEIL({dec})
        p    TRUNC({dec}, 1)
        m    TRUNCATE({dec}, 1)
        pmsd COALESCE({dec}, {int})
        pmsd CASE WHEN {bool} THEN {dec} ELSE {int} END
        pmd  GREATEST({dec}, {int})
        pmsd NULLIF({dec}, {int})
        pmd  POWER({.int}, 2)
        pmd  ({.dec} % 2)
        pmd  CAST({int} AS DECIMAL(12, 2))
        pmd  CAST({dec} AS DECIMAL(12, 1))
    """,
    "text": """
        pmsd LOWER({text})
        pmsd UPPER({text})
        pmsd CONCAT({text}, {text})
        psd  ({text} || {text})
        pmsd COALESCE({text}, {=text})
        pmsd NULLIF({text}, {=text})
        pmsd CASE WHEN {bool} THEN {text} ELSE {text} END
        pmd  GREATEST({text}, {text})
        pmsd (SELECT {EXTREME}({OWN text}) FROM {FROM} WHERE {LINK})
    """,
    "date": """
        pd   CAST(({date} {sign} INTERVAL '{few} {step}') AS DATE)
        m    CAST(({date} {sign} INTERVAL {few} {step}) AS DATE)
        pmsd COALESCE({.date}, {=date})
        pmsd CASE WHEN {bool} THEN {.date} END
        pmd  NULLIF({date}, {=date})
        pmd  CAST({.ts} AS DATE)
        md   LAST_DAY({date})
        pd   CAST(DATE_TRUNC('{trunc}', {date}) AS DATE)
        pd   ({.date} + {days})
        pmd  GREATEST({date}, {.date})
        pmd  (SELECT {EXTREME}({OWN date}) FROM {FROM} WHERE {LINK})
    """,
    "ts": """
        pd   ({.ts} {sign} INTERVAL '{few} {clock_step}')
        m    ({.ts} {sign} INTERVAL {few} {clock_step})
        pd   ({.ts} {sign} INTERVAL '1 MONTH')
        pd   DATE_TRUNC('{clock_trunc}', {.ts})
        pd   ({.date} {sign} INTERVAL '{few} {step}')
        pmd  COALESCE({.ts}, {=ts})
    """,
    "bool": """
        pmsd {int} {op} {int}
        pmsd {dec} {op} {int}
        pmsd {text} {op} {text}
        pmsd {date} {op} {date}
        pmd  {ts} {op} {ts}
        pd   CAST({.ts} AS TIME) {op} '12:30:15'
        m    TIME({.ts}) {op} '12:30:15'
        pmsd {int} {not}BETWEEN {.int} AND {.int}
        pmsd {date} {not}BETWEEN {.date} AND NULL
        pmsd {int} {not}IN ({=int}, {.int}, NULL)
        pmsd {text} {not}IN ({=text}, {.text})
        pmsd ({.int}, {.text}) {not}IN (({=int}, {=text}), ({=int}, NULL))
        pmsd ({.int}, {.text}) {same} ({.int}, {=text})
        pmsd {int} {not}IN (SELECT {OWN int} FROM {FROM} WHERE {LINK})
        pmsd {text} {not}IN (SELECT {OWN text} FROM {FROM})
        pmd  {.int} {op} {quantifier} (SELECT {OWN int} FROM {FROM} WHERE {LINK})
        pmsd {not}EXISTS (SELECT 1 FROM {FROM} WHERE {LINK} AND {OWN int} {op} {.int})
        pmsd {text} {not}LIKE '{pattern}'
        pd   {text} ILIKE '{pattern}'
        pmsd ({int}) IS {not}NULL
        pmsd ({text}) IS {not}NULL
        pmsd ({bool}) IS {not}TRUE
        pmsd NOT ({bool})
        pmsd ({.bool} = {.bool})
        pmsd ({bool} AND {bool})
        pmsd ({bool} OR {bool})
        psd  {int} IS {not}DISTINCT FROM {int}
        m    {int} <=> {int}
        m    ({bool} XOR {bool})
        p    {.int} BETWEEN SYMMETRIC {.int} AND {.int}
        pmsd COALESCE({bool}, {=bool})
        pmsd CASE WHEN {bool} THEN {bool} ELSE {.bool} END
    """,
    "aggregate": """
        pmsd COUNT(*)
        pmsd COUNT({int})
        pmsd COUNT(DISTINCT {int})
        pmsd COUNT(DISTINCT {text})
        pmsd SUM({int})
        pmsd SUM(DISTINCT {int})
        pmsd MIN({int})
        pmsd MAX({int})
        pmsd AVG({int})
        pmsd SUM({dec})
        pmsd MAX({dec})
        pmsd MIN({text})
        pmsd MAX({date})
        psd  COUNT(*) FILTER (WHERE {bool})
        psd  SUM({int}) FILTER (WHERE {bool})
        psd  MIN({date}) FILTER (WHERE {bool})
        pd   BOOL_AND({bool})
        pd   BOOL_OR({bool})
    """,
    "window": """
        pmsd {over}({.int}) OVER ({PART} {SORTED} {frame})
        pmsd {over}({.int}) OVER ({PART} {SORTED})
        pmsd {over}({.int}) OVER ({PART} {LOOSE})
        pmsd {step_to}({.int}, {few}, {.int}) OVER ({PART} {SORTED})
        pmsd {step_to}({.date}) OVER ({PART} {SORTED})
        pmsd {end}({.int}) OVER ({PART} {SORTED} {frame})
        pmsd NTH_VALUE({.int}, 2) OVER ({PART} {SORTED} {frame})
        pmsd ROW_NUMBER() OVER ({PART} {SORTED})
        pmsd {rank}() OVER ({PART} {LOOSE})
        pmsd NTILE({few}) OVER ({PART} {SORTED})
        pmsd COUNT(*) OVER ({PART})
    """,
}

#: Functions that the solver does not look inside. The interpreter has no answer for them, so only tests that hold it
#: against a real engine's answers ask for these as well.
BOXES = {
    "int": """
        pmsd LENGTH({text})
        m    LENGTH({dec})
        m    LENGTH({int})
        m    LENGTH({ts})
        s    LENGTH({int})
        m    CHAR_LENGTH({date})
        m    LOCATE({=text}, {text})
        m    FIND_IN_SET({text}, 'ab,a b,,paid')
    """,
    "dec": """
        pmsd SQRT(ABS({int}))
        pmsd EXP({.int})
        pmsd LN(ABS({int}) + 1)
        pmsd POWER({.int}, {few})
    """,
    "text": """
        pmsd LOWER({text})
        pmsd TRIM({text})
        pmsd REPLACE({text}, 'a', 'bc')
        pmsd SUBSTRING({text}, {few}, {few})
        pmd  LEFT({text}, {few})
        pmd  RIGHT({text}, {few})
        pmd  LPAD({text}, {few}, 'x')
        pmsd CONCAT({text}, {int})
        pmsd CONCAT({text}, '-', {date})
        pmd  CONCAT({dec}, {text})
        psd  ({text} || {int})
        pd   ({dec} || {text})
        p    CONCAT({bool}, {text})
        psd  CAST({int} AS VARCHAR)
        pd   CAST({dec} AS VARCHAR)
        pd   CAST({date} AS VARCHAR)
        pd   CAST({bool} AS VARCHAR)
        m    CAST({int} AS CHAR)
        m    CAST({dec} AS CHAR)
        m    CAST({ts} AS CHAR)
        m    LEFT({date}, 7)
        m    REPLACE({dec}, '.', ',')
        p    TO_CHAR({date}, '{shown}')
        p    TO_CHAR({ts}, '{shown}')
        m    DATE_FORMAT({date}, '{dated}')
        m    DATE_FORMAT({ts}, '{dated}')
        d    STRFTIME({ts}, '{dated}')
        s    STRFTIME('{dated}', {date})
        s    SUBSTRING({.date}, 1, 7)
        pmd  REPEAT({text}, {few})
        pd   TRANSLATE({text}, 'ab', 'x')
        pmd  REGEXP_REPLACE({text}, '[ab]+', '-')
        p    REGEXP_REPLACE({text}, 'a', '-', 'g')
        pm   REGEXP_SUBSTR({text}, '[a-c]+')
        d    REGEXP_EXTRACT({text}, '[a-c]+')
    """,
    "aggregate": """
        pd   STRING_AGG({text}, ',' {SORTED})
        pd   STRING_AGG({text}, '-' {SORTED}) FILTER (WHERE {bool})
        m    GROUP_CONCAT({text} {SORTED})
        m    GROUP_CONCAT({dec} {SORTED} SEPARATOR '-')
        s    GROUP_CONCAT({text}, ',' {SORTED})
    """,
    "bool": """
        p    {text} ~ '^a'
        m    {text} REGEXP '^a'
        m    {dec} REGEXP '5$'
        d    REGEXP_MATCHES({text}, '^a')
        p    TO_CHAR({date}, 'YYYY-MM') = '2024-01'
        m    DATE_FORMAT({date}, '%Y-%m') = '2024-01'
        d    STRFTIME({date}, '%Y-%m') = '2024-01'
        s    STRFTIME('%Y-%m', {date}) = '2024-01'
        pmd  LEFT({text}, 1) = 'a'
        pmsd SUBSTRING({text}, 1, 2) = 'ab'
        pmsd LENGTH({text}) = 0
        pmsd LOWER({text}) = 'ab'
    """,
}

LISTS = {
    "shown": "YYYY YYYY-MM YYYY-MM-DD HH24:MI MI:SS DD/MM",
    "dated": "%Y %Y-%m %Y-%m-%d %H:%M %d/%m",
    "k": "2 3 -2 7",
    "few": "1 2 3",
    "half": "2.0 4.0 -2.0",
    "places": "0 1 2",
    "days": "1 30 -1",
    "op": "= <> < <= > >=",
    "same": "= <>",
    "sign": "+ -",
    "quantifier": "ANY ALL",
    "part": "YEAR MONTH DAY QUARTER",
    "clock": "HOUR MINUTE SECOND DAY",
    "span": "day month year",
    "step": "DAY MONTH YEAR",
    "clock_step": "HOUR MINUTE DAY",
    "trunc": "day week month quarter year",
    "clock_trunc": "minute hour day month",
    "mysql_part": "YEAR MONTH DAYOFMONTH DAYOFWEEK DAYOFYEAR QUARTER",
    "digits": "%Y %m %d",
    "pattern": "a% %a _ a_ %b% ab% P% %",
    "over": "SUM COUNT MIN MAX AVG",
    "step_to": "LAG LEAD",
    "end": "FIRST_VALUE LAST_VALUE",
    "rank": "RANK DENSE_RANK",
}
FRAMES = [
    "ROWS BETWEEN 1 PRECEDING AND 1 FOLLOWING",
    "ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING",
    "ROWS BETWEEN CURRENT ROW AND UNBOUNDED FOLLOWING",
    "ROWS BETWEEN 1 FOLLOWING AND 2 FOLLOWING",
    "ROWS 1 PRECEDING",
    "RANGE BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW",
    "RANGE BETWEEN CURRENT ROW AND UNBOUNDED FOLLOWING",
    "RANGE BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING",
]

INTS = [-7, -3, -2, -1, 0, 0, 1, 1, 2, 2, 3, 5, 7, 10]
DECIMALS = [Decimal(x) for x in ("-1.50", "0", "0.25", "1", "1.5", "2.5", "3.75", "99.99")]
TEXTS = ["a", "b", "ab", "abc", "a b", "", "paid", "10", "a_b", "%"]
#: Other spellings of the same words, which MySQL counts as equal.
SPELLINGS = ["A", "á", "Ab", "Áb", "PAID"]
DATES = [
    dt.date(2023, 2, 28), dt.date(2024, 1, 1), dt.date(2024, 1, 31), dt.date(2024, 2, 29), dt.date(2024, 3, 31),
    dt.date(2024, 7, 15), dt.date(2024, 12, 31), dt.date(2025, 1, 1), dt.date(2025, 6, 30), dt.date(2025, 12, 31),
]  # fmt: skip
STAMPS = [
    dt.datetime(2024, 1, 1), dt.datetime(2024, 1, 31, 23, 59, 59), dt.datetime(2024, 1, 31, 23, 59, 59, 500_000),
    dt.datetime(2024, 2, 29, 12, 30, 15), dt.datetime(2024, 7, 15, 0, 0, 1), dt.datetime(2025, 12, 31, 18, 45),
]  # fmt: skip
VALUES = {"int": INTS, "dec": DECIMALS, "text": TEXTS, "bool": [True, False], "date": DATES, "ts": STAMPS}

Scope = list[tuple[str, str, str]]  # alias, column, kind


def database(r: random.Random, rows: int = 3, spellings: bool = False) -> Database:
    """A few rows for each table. Small pools make matches and duplicates likely."""
    nulls, spread = r.choice([0, 0.15, 0.4]), r.choice([2, 4, 99])
    values = {**VALUES, "text": [*TEXTS, *SPELLINGS]} if spellings else VALUES
    pools = {kind: r.sample(xs, len(xs))[:spread] for kind, xs in values.items()}
    db = Database()
    for table, columns in TABLES.items():
        made: list[tuple[object, ...]] = []
        for k in range(r.choice([0, 1, 2, 2, rows, rows])):
            row: list[object] = []
            for name, kind in columns.items():
                if name == "id":
                    row.append(k + 1 if spread < 99 else 7 - 2 * k)
                elif name != "day" and r.random() < nulls:
                    row.append(None)
                elif name in ("boss", "dept", "emp_id"):
                    row.append(r.randint(1, 4))
                else:
                    row.append(r.choice(pools[kind]))
            made.append(tuple(row))
        db.rows[table] = made
    return db


class WideGen:
    def __init__(self, seed: int, dialect: str, boxes: bool = False) -> None:
        self.r = random.Random(seed)
        self.dialect = dialect
        letter = dialect[0]
        self.rules = {}
        for kind, text in RULES.items():
            text += BOXES.get(kind, "") if boxes else ""
            lines = [line.split(maxsplit=1) for line in text.splitlines() if line.strip()]
            self.rules[kind] = [rule for letters, rule in lines if letter in letters]
        self.aliases = 0

    # ------------------------------------------------------------- expressions

    def constant(self, kind: str) -> str:
        r = self.r
        if kind == "int":
            return str(r.choice([0, 1, 2, 3, 5, 7, 10, -1, -3]))
        if kind == "dec":
            return r.choice(["0.5", "1.5", "2.50", "-0.25", "100.0"])
        if kind == "bool":
            return r.choice(["TRUE", "FALSE"])
        if kind == "text":
            return "'" + r.choice(["a", "b", "ab", "abc", "", "paid", "a b", "12"]) + "'"
        word = "" if self.dialect == "sqlite" else "DATE " if kind == "date" else "TIMESTAMP "
        return f"{word}'{r.choice(VALUES[kind])}'"

    def column(self, scope: Scope, kind: str) -> str | None:
        found = [f"{a}.{c}" for a, c, k in scope if k == kind]
        return self.r.choice(found) if found else None

    def leaf(self, scope: Scope, kind: str) -> str:
        column = self.column(scope, kind)
        return column if column and self.r.random() < 0.8 else self.constant(kind)

    def expr(self, scope: Scope, kind: str, depth: int = 2) -> str:
        if kind in VALUES and (depth <= 0 or self.r.random() < 0.3):
            return self.leaf(scope, kind)
        return self.fill(self.r.choice(self.rules[kind]), scope, depth)

    def fill(self, rule: str, scope: Scope, depth: int) -> str:
        own: Scope = []
        table = ""
        if "{FROM}" in rule:  # the columns of the subquery that this rule opens
            table, own = self.table()

        def gap(m: re.Match[str]) -> str:
            mark, name, of = m[1], m[2], m[3]
            if name == "not":
                return self.r.choice(["", "NOT "])
            if name == "frame":
                return self.r.choice(FRAMES)
            if name in LISTS:
                return self.r.choice(LISTS[name].split())
            if name == "FROM":
                return table
            if name == "OWN":
                return self.column(own, of) or self.constant(of)
            if name == "MANY":
                return self.r.choice(["COUNT(*)", f"COUNT({self.column(own, 'int')})"])
            if name == "EXTREME":
                return self.r.choice(["MIN", "MAX"])
            if name == "LINK":
                outer = self.column(scope, "int")
                return f"{self.column(own, 'int')} = {outer}" if outer else "1 = 1"
            if name == "KEY":
                return self.total_order(own)
            if name == "PART":
                column = self.column(scope, self.r.choice(["int", "text", "date"]))
                return f"PARTITION BY {column}" if column and self.r.random() < 0.5 else ""
            if name in ("SORTED", "LOOSE"):
                keys = [self.column(scope, "int") or "1", *([self.total_order(scope)] if name == "SORTED" else [])]
                return f"ORDER BY {keys[0]}{self.r.choice(['', ' DESC'])}" + "".join(f", {k}" for k in keys[1:])
            if mark == "=":
                return self.constant(name)
            return self.leaf(scope, name) if mark == "." else self.expr(scope, name, depth - 1)

        return re.sub(r"\{([.=]?)(\w+)(?: (\w+))?\}", gap, rule)

    # ----------------------------------------------------------------- queries

    def table(self) -> tuple[str, Scope]:
        name = self.r.choice(list(TABLES))
        self.aliases += 1
        alias = f"q{self.aliases}"
        return f"{name} {alias}", [(alias, c, k) for c, k in TABLES[name].items()]

    @staticmethod
    def total_order(scope: Scope) -> str:
        """Every column that can be sorted, so that rows tie only when they are the same."""
        return ", ".join(f"{a}.{c}" for a, c, _ in scope)

    def source(self) -> tuple[str, Scope]:
        r = self.r
        text, scope = self.table()
        for _ in range(r.choice([0, 0, 1, 1, 2])):
            more, own = self.table()
            joins = ["JOIN", "LEFT JOIN", "LEFT JOIN", "RIGHT JOIN", "CROSS JOIN", ","]
            joins += [] if self.dialect == "mysql" else ["FULL JOIN"]
            join = r.choice(joins)
            if join == ",":
                text += f", {more}"
            elif join == "CROSS JOIN":
                text += f" CROSS JOIN {more}"
            else:
                # After a comma, ON can only see what was joined since.
                near = [c for c in scope if c[0] in text.rpartition(",")[2].split()]
                text += f" {join} {more} ON {self.column(own, 'int')} = {self.column(near, 'int')}"
            scope = scope + own
        return text, scope

    def select(self, kinds: list[str], depth: int = 2) -> str:
        r = self.r
        source, scope = self.source()
        where = f" WHERE {self.expr(scope, 'bool', depth)}" if r.random() < 0.6 else ""
        shape = r.random()
        if shape < 0.3:
            keys = [k for k in (self.column(scope, r.choice(["int", "text", "date"])) for _ in range(2)) if k]
            group = ", ".join(dict.fromkeys(keys)) or str(self.column(scope, "int"))
            if self.dialect in ("postgres", "duckdb") and r.random() < 0.35:
                group = r.choice([f"ROLLUP ({group})", f"CUBE ({group})", f"GROUPING SETS (({group}), ())"])
            having = f" HAVING COUNT(*) {r.choice(['>', '=', '<='])} {r.choice([1, 2])}" if r.random() < 0.3 else ""
            shown = ", ".join(self.expr(scope, "aggregate", 1) for _ in kinds)
            return f"SELECT {shown} FROM {source}{where} GROUP BY {group}{having}"
        if shape < 0.4:
            return f"SELECT {', '.join(self.expr(scope, 'aggregate', 1) for _ in kinds)} FROM {source}{where}"
        shown = [self.expr(scope, k, depth) for k in kinds]
        if shape < 0.6:
            shown[0] = self.expr(scope, "window", 1)
        distinct = "DISTINCT " if r.random() < 0.2 else ""
        return f"SELECT {distinct}{', '.join(shown)} FROM {source}{where}"

    def query(self) -> str:
        r = self.r
        kinds = r.choice([["int"], ["int", "text"], ["date"], ["bool", "int"], ["dec"], ["int", "date"], ["text"]])
        shape = r.random()
        if shape < 0.6:
            return self.select(kinds)
        if shape < 0.72:
            operators = ["UNION", "UNION ALL", "INTERSECT", "EXCEPT"]
            operators += ["INTERSECT ALL", "EXCEPT ALL"] if self.dialect in ("postgres", "duckdb") else []
            plain = [f"SELECT {self.expr(s, 'int')} FROM {t}" for t, s in (self.source(), self.source())]
            return f"{plain[0]} {r.choice(operators)} {plain[1]}"
        if shape < 0.84:
            source, scope = self.table()
            shown = ", ".join(self.expr(scope, k, 1) for k in kinds)
            order = f"{self.column(scope, 'int')}{r.choice(['', ' DESC'])}, {self.total_order(scope)}"
            offset = f" OFFSET {r.choice([1, 2])}" if r.random() < 0.4 else ""
            return f"SELECT {shown} FROM {source} ORDER BY {order} LIMIT {r.choice([1, 2])}{offset}"
        if self.dialect == "sqlite":
            return self.select(kinds, 3)
        name = r.choice(list(TABLES))  # a WITH query that takes the name of the table it reads, which SQLite refuses
        own = [(name, c, k) for c, k in TABLES[name].items()]
        return f"WITH {name} AS (SELECT * FROM {name} WHERE {self.expr(own, 'bool', 1)}) {self.select(kinds, 1)}"

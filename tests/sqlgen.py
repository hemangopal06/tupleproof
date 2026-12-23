"""Random SQL over the shop schema.

Hand-written test queries cover what their author thought of. This writes queries nobody thought
of: nested subqueries in odd places, NULL-heavy logic, windows over grouped joins. Each one is
valid in every dialect it is asked for, so the same query can be put to several real engines.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field

COLUMNS = {
    "customers": {"id": "int", "name": "text", "region": "text"},
    "orders": {"id": "int", "customer_id": "int", "amount": "int", "status": "text", "day": "date"},
}
WORDS = ["'a'", "'b'", "'paid'"]
DAYS = ["DATE '2024-01-31'", "DATE '2024-02-01'", "DATE '2024-02-29'"]


@dataclass
class SqlGen:
    seed: int
    dialect: str = "postgres"
    r: random.Random = field(init=False)
    _aliases: int = 0

    def __post_init__(self) -> None:
        self.r = random.Random(self.seed)

    # ------------------------------------------------------------- expressions

    def column(self, scope: dict[str, str], kind: str) -> str | None:
        found = [f"{a}.{c}" for a, t in scope.items() for c, k in COLUMNS[t].items() if k == kind]
        return self.r.choice(found) if found else None

    def day_text(self) -> str:
        day = self.r.choice(DAYS)
        return day.removeprefix("DATE ") if self.dialect == "sqlite" else day

    def value(self, scope: dict[str, str], kind: str, depth: int = 2) -> str:
        column = self.column(scope, kind)
        if column and self.r.random() < 0.6:
            return column
        if depth <= 0:
            return column or {"int": "1", "text": "'a'", "date": self.day_text()}[kind]
        x = lambda k=kind: self.value(scope, k, depth - 1)  # noqa: E731
        case = f"CASE WHEN {self.test(scope, depth - 1)} THEN {x()} ELSE {x()} END"
        if kind == "int":
            return self.r.choice(
                [str(self.r.randint(-1, 3)), f"({x()} + {x()})", f"({x()} - 1)", f"COALESCE({x()}, 0)", case,
                 f"NULLIF({x()}, 1)", f"ABS({x()})", f"({x()} * 2)"]
            )  # fmt: skip
        if kind == "text":
            return self.r.choice([self.r.choice(WORDS), f"COALESCE({x()}, 'a')", case, f"NULLIF({x()}, 'b')"])
        return self.r.choice([self.day_text(), column or self.day_text(), f"COALESCE({x()}, {self.day_text()})"])

    def test(self, scope: dict[str, str], depth: int = 2) -> str:
        r = self.r
        if depth > 0 and r.random() < 0.45:
            a, b = self.test(scope, depth - 1), self.test(scope, depth - 1)
            return r.choice([f"({a} AND {b})", f"({a} OR {b})", f"NOT ({a})"])
        kind = r.choice(["int", "int", "text", "date"])
        a, b = self.value(scope, kind, depth - 1), self.value(scope, kind, depth - 1)
        plain = [
            f"{a} {r.choice(['=', '<>', '<', '<=', '>', '>='])} {b}",
            f"{a} IS NULL",
            f"{a} IS NOT NULL",
            f"{a} BETWEEN {b} AND {self.value(scope, kind, 0)}",
        ]
        if kind == "text":
            words = ", ".join(r.sample(WORDS, 2))
            plain += [f"{a} IN ({words})", f"{a} NOT IN ({words})", f"{a} LIKE '{r.choice(['a%', '%a', 'pa%', '_'])}'"]
        if depth > 0 and r.random() < 0.35:
            return self.subquery_test(scope, depth)
        return r.choice(plain)

    def subquery_test(self, scope: dict[str, str], depth: int) -> str:
        table = self.r.choice(list(COLUMNS))
        alias = self.alias()
        inner = {alias: table}
        both = {**scope, **inner}
        kind = self.r.choice(["int", "text"])
        mine, theirs = self.value(scope, kind, 0), self.value(inner, kind, 0)
        where = self.test(both, depth - 1)
        source = f"FROM {table} {alias}"
        return self.r.choice(
            [
                f"{mine} IN (SELECT {theirs} {source} WHERE {where})",
                f"{mine} NOT IN (SELECT {theirs} {source} WHERE {where})",
                f"EXISTS (SELECT 1 {source} WHERE {where})",
                f"NOT EXISTS (SELECT 1 {source} WHERE {where})",
                f"{self.value(scope, 'int', 0)} >= (SELECT COUNT(*) {source} WHERE {where})",
                f"{mine} = (SELECT MAX({theirs}) {source} WHERE {where})",
            ]
        )

    # ----------------------------------------------------------------- queries

    def alias(self) -> str:
        self._aliases += 1
        return f"t{self._aliases}"

    def source(self) -> tuple[str, dict[str, str]]:
        first, a = self.r.choice(list(COLUMNS)), self.alias()
        scope = {a: first}
        text = f"FROM {first} {a}"
        if self.r.random() < 0.55:
            second, b = self.r.choice(list(COLUMNS)), self.alias()
            joins = ["JOIN", "JOIN", "LEFT JOIN", "LEFT JOIN", "RIGHT JOIN"]
            joins += ["FULL JOIN"] if self.dialect != "mysql" else []
            kind = self.r.choice(joins)
            on = f"{self.column({a: first}, 'int')} = {self.column({b: second}, 'int')}"
            scope[b] = second
            if kind != "FULL JOIN" and self.r.random() < 0.3:
                on += f" AND {self.test(scope, 0)}"
            text += f" {kind} {second} {b} ON {on}"
        return text, scope

    def aggregate(self, scope: dict[str, str]) -> str:
        x, t = self.value(scope, "int", 1), self.value(scope, "text", 0)
        return self.r.choice(
            ["COUNT(*)", f"COUNT({x})", f"COUNT(DISTINCT {t})", f"SUM({x})", f"MIN({x})", f"MAX({x})",
             f"SUM(CASE WHEN {self.test(scope, 0)} THEN 1 ELSE 0 END)", f"COALESCE(SUM({x}), 0)"]
        )  # fmt: skip

    def window(self, scope: dict[str, str]) -> str:
        part = f"PARTITION BY {self.column(scope, self.r.choice(['int', 'text']))} " if self.r.random() < 0.6 else ""
        x = self.column(scope, "int")
        order = f"ORDER BY {self.column(scope, 'int')}, " + ", ".join(f"{a}.id" for a in scope)
        whole, by_x = f"{part}{order}", f"{part}ORDER BY {x}"
        call = self.r.choice(
            [f"ROW_NUMBER() OVER ({whole})", f"RANK() OVER ({by_x})", f"DENSE_RANK() OVER ({by_x})",
             f"SUM({x}) OVER ({whole})", f"COUNT(*) OVER ({part.strip()})", f"LAG({x}) OVER ({whole})",
             f"FIRST_VALUE({x}) OVER ({whole})"]
        )  # fmt: skip
        return call

    def select(self, kinds: tuple[str, ...]) -> str:
        source, scope = self.source()
        where = f" WHERE {self.test(scope)}" if self.r.random() < 0.7 else ""
        shape = self.r.random()
        if shape < 0.35:
            keys = [self.column(scope, "text") or "1", self.column(scope, "int")]
            keys = [k for k in keys if k][: self.r.choice([1, 2])]
            outputs = [self.aggregate(scope) if k == "int" else f"MAX({self.value(scope, k, 0)})" for k in kinds]
            having = (
                f" HAVING {self.aggregate_int(scope)} {self.r.choice(['>', '=', '<='])} 1"
                if self.r.random() < 0.4
                else ""
            )
            return f"SELECT {', '.join(outputs)} {source}{where} GROUP BY {', '.join(keys)}{having}"
        outputs = [self.value(scope, k) for k in kinds]
        if shape < 0.55 and "int" in kinds:
            outputs[kinds.index("int")] = self.window(scope)
        distinct = "DISTINCT " if self.r.random() < 0.25 else ""
        return f"SELECT {distinct}{', '.join(outputs)} {source}{where}"

    def aggregate_int(self, scope: dict[str, str]) -> str:
        return self.r.choice(["COUNT(*)", f"COUNT({self.column(scope, 'int')})"])

    def query(self) -> str:
        kinds = tuple(self.r.choice([["int"], ["int", "text"], ["text"]]))
        text = self.select(kinds)
        if self.r.random() < 0.25:
            word = self.r.choice(["UNION", "UNION ALL", "INTERSECT", "EXCEPT"])
            text = f"{text} {word} {self.select(kinds)}"
        elif self.r.random() < 0.15:
            a = self.alias()
            names = ", ".join(f"c{k}" for k in range(len(kinds)))
            text = f"WITH {a} ({names}) AS ({text}) SELECT * FROM {a} WHERE c0 IS NOT NULL"
        return text


NUMBERS = "CREATE TABLE m (id INT PRIMARY KEY, g INT, n INT, b BIGINT, d DECIMAL(8, 2), f DOUBLE PRECISION);"
#: Quarters, so that floating-point sums are exact and halves are common.
QUARTERS = ["0.5", "2.5", "-0.5", "-1.5", "0.25", "1.75", "12.5", "3"]


class NumberGen:
    """Random arithmetic. What ``/``, AVG, ROUND and CAST do depends on whether a number is whole,
    decimal or floating-point, and no two dialects have the same rules."""

    def __init__(self, seed: int, dialect: str) -> None:
        self.r = random.Random(seed)
        self.dialect = dialect
        self.whole = "SIGNED" if dialect == "mysql" else "INTEGER"
        self.float = "DOUBLE" if dialect in ("mysql", "duckdb") else "DOUBLE PRECISION"
        #: Whether ``n > 1`` is the number 0 or 1, and can be summed, divided and rounded.
        self.counts_tests = dialect in ("mysql", "sqlite")

    def value(self, columns: list[str], depth: int) -> str:
        r = self.r
        if depth <= 0 or r.random() < 0.2:
            return r.choice([*columns, *columns, r.choice(QUARTERS), str(r.randint(-1, 3))])
        x = lambda: self.value(columns, depth - 1)  # noqa: E731
        if self.counts_tests and r.random() < 0.15:
            return self.test(x(), x())
        return r.choice(
            [
                f"({x()} + {x()})",
                f"({x()} - {x()})",
                f"({x()} * {r.choice(['2', '0.5', '-1', '1.0'])})",
                f"({x()} / {r.choice(['2', '4', '2.0', '-2'])})",
                f"ROUND({x()})",
                self.rounded(x()),
                f"CAST({x()} AS {self.whole})",
                f"CAST({x()} AS {self.whole})",
                f"CAST({x()} AS {self.float})",
                f"CAST({x()} AS DECIMAL(10, 1))" if self.dialect != "sqlite" else f"ABS({x()})",
                f"COALESCE({x()}, {x()})",
                f"CASE WHEN {x()} > {x()} THEN {x()} ELSE {x()} END",
                f"NULLIF({x()}, {x()})",
                f"ABS({x()})",
                f"FLOOR({x()})" if self.dialect != "sqlite" else f"(- {x()})",
                f"CEIL({x()})" if self.dialect != "sqlite" else x(),
            ]
        )

    def test(self, a: str, b: str) -> str:
        return self.r.choice([f"({a} > {b})", f"({a} = {b})", f"({a} <= {b} OR {a} IS NULL)", f"({b} IS NOT NULL)"])

    def rounded(self, x: str) -> str:
        return f"ROUND(CAST({x} AS DECIMAL(12, 3)), 1)" if self.dialect == "postgres" else f"ROUND({x}, 1)"

    def query(self) -> str:
        r = self.r
        plain = ["id", "n", "b", "d", "f", "f", "d"]
        if r.random() < 0.45:
            return f"SELECT {self.value(plain, 3)} AS v FROM m WHERE {self.value(plain, 1)} <= {self.value(plain, 1)}"
        totals = [f"{f}({self.value(plain, 1)})" for f in ("AVG", "SUM", "AVG", "MIN", "MAX")] + [
            "COUNT(*)",
            "COUNT(n)",
        ]
        if self.counts_tests:
            share = self.test(self.value(plain, 1), self.value(plain, 1))
            totals += [f"(SUM({share}) / COUNT(*))", f"AVG({share})", f"SUM({share})", f"MAX({share})"]
        return f"SELECT g, {self.value(totals, 2)} AS v FROM m GROUP BY g"


SWAPS = [
    (" < ", " <= "), (" <= ", " < "), (" > ", " >= "), (" >= ", " > "), (" = ", " <> "), (" AND ", " OR "),
    (" OR ", " AND "), ("LEFT JOIN", "JOIN"), (" JOIN ", " LEFT JOIN "), ("DISTINCT ", ""), ("UNION ALL", "UNION"),
    ("UNION ", "UNION ALL "), ("COUNT(*)", "COUNT(1)"), ("IS NOT NULL", "IS NULL"), ("NOT ", ""),
    ("RANK()", "ROW_NUMBER()"), ("MIN(", "MAX("), (" 1", " 2"), ("'a'", "'b'"), ("COALESCE(", "NULLIF("),
]  # fmt: skip


def mutate(text: str, r: random.Random) -> str:
    """The same query with one small slip, the kind people make."""
    choices = [(old, new) for old, new in SWAPS if old in text]
    if not choices:
        return text
    old, new = r.choice(choices)
    at = r.choice([k for k in range(len(text)) if text.startswith(old, k)])
    return text[:at] + new + text[at + len(old) :]

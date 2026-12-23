"""Do the test databases hold the texts on which text functions differ?"""

from __future__ import annotations

import re

import pytest

from tupleproof import Options, Verdict, check
from tupleproof.search.telling import _example, telling_texts

SCHEMA = "CREATE TABLE t (id INT PRIMARY KEY, name VARCHAR(40), code VARCHAR(10))"


@pytest.mark.parametrize(
    ("dialects", "a", "b"),
    [
        ("postgres mysql sqlite duckdb", "TRIM(name)", "name"),
        ("postgres mysql sqlite duckdb", "LENGTH(name) > 3", "LENGTH(name) >= 3"),
        ("postgres mysql sqlite duckdb", "LENGTH(name) > 25", "LENGTH(name) >= 25"),
        ("mysql", "LENGTH(name)", "CHAR_LENGTH(name)"),
        ("mysql", "LENGTH(name) > 8", "CHAR_LENGTH(name) > 8"),
        ("postgres sqlite duckdb", "LOWER(name)", "name"),
        ("postgres sqlite duckdb", "LOWER(name) = 'ann'", "name = 'ann'"),
        ("postgres duckdb", "name ILIKE '%ann%'", "name LIKE '%ann%'"),
        ("postgres mysql sqlite duckdb", "SUBSTRING(name, 2)", "SUBSTRING(name, 3)"),
        ("postgres mysql sqlite duckdb", "SUBSTRING(code, 4, 2) = 'XY'", "SUBSTRING(code, 3, 2) = 'XY'"),
        ("postgres mysql duckdb", "LEFT(name, 1)", "name"),
        ("postgres mysql duckdb", "REVERSE(name)", "name"),
        ("postgres mysql duckdb", "LPAD(code, 5, '0')", "RIGHT(CONCAT('00000', code), 5)"),
        ("postgres mysql sqlite duckdb", "REPLACE(name, ' ', '')", "TRIM(name)"),
        ("postgres duckdb", "SPLIT_PART(name, '@', 2)", "SPLIT_PART(name, '@', 3)"),
        ("mysql", "SUBSTRING_INDEX(name, '@', 1)", "SUBSTRING_INDEX(name, '@', 2)"),
        ("postgres", "INITCAP(name)", "UPPER(name)"),
        ("mysql", "name REGEXP '^[a-z]+@corp'", "name LIKE '%@corp%'"),
        ("mysql", "name REGEXP '^[0-9]{3}-[0-9]{4}$'", "name REGEXP '^[0-9]{3}-[0-9]+$'"),
        ("postgres duckdb", "REGEXP_REPLACE(name, 'a', 'b')", "REGEXP_REPLACE(name, 'a', 'b', 'g')"),
        ("mysql", "FIND_IN_SET('x', name) > 0", "name LIKE '%x%'"),
        ("mysql", "BINARY name = 'ann'", "name = 'ann'"),
        ("sqlite duckdb", "name = 'Ann' COLLATE NOCASE", "name = 'Ann'"),
        ("postgres mysql sqlite duckdb", "SQRT(id) > 3", "SQRT(id) >= 3"),
        ("postgres duckdb", "CAST(id AS TEXT) LIKE '1%'", "id = 1 OR id BETWEEN 10 AND 19"),
        ("postgres duckdb", "CAST(code AS INTEGER) > 5", "code > '5'"),
        ("mysql", "STR_TO_DATE(code, '%d/%m/%Y') > '2024-01-01'", "STR_TO_DATE(code, '%d/%m/%Y') >= '2024-01-01'"),
        ("postgres", "TO_DATE(code, 'DD.MM.YYYY') > '2024-01-01'", "TO_DATE(code, 'DD.MM.YYYY') >= '2024-01-01'"),
    ],
)
def test_a_difference_in_texts_is_found_without_the_solver(dialects: str, a: str, b: str) -> None:
    for dialect in dialects.split():
        report = check(
            SCHEMA,
            f"SELECT id, {a} AS v FROM t",
            f"SELECT id, {b} AS v FROM t",
            dialect,
            Options(prove=False, seconds=6),
        )
        assert report.verdict is Verdict.DIFFERENT, f"{dialect}: {a} / {b}: {report.summary}"
        assert report.databases_tested <= 400, "in the quick round"


@pytest.mark.parametrize(
    ("dialect", "a", "b", "trap"),
    [
        ("mysql", "LENGTH(name)", "CHAR_LENGTH(name)", "length-in-bytes"),
        ("postgres", "TRIM(name)", "name", "blanks"),
        ("postgres", "LOWER(name) LIKE '%ann%'", "name LIKE '%ann%'", "letter-case"),
        ("postgres", "name ILIKE 'ann'", "name = 'ann'", "letter-case"),
    ],
)
def test_the_text_in_question_is_named(dialect: str, a: str, b: str, trap: str) -> None:
    report = check(SCHEMA, f"SELECT id, {a} AS v FROM t", f"SELECT id, {b} AS v FROM t", dialect, Options(seconds=6))
    assert report.explanation is not None and report.explanation.trap == trap, report.explanation


@pytest.mark.parametrize(
    "pattern",
    ["^[a-z]+$", r"^[a-zA-Z][a-zA-Z0-9_.-]*@corp\.com$", "a|bc|def", "^(foo|bar)+x?$", r"\d{3}-\d{4}", "^.{2,5}$",
     "(?:ab)*c", "[^a]b", r"\bDIAB1", r"^\w+\s\w+$", "[]a]", "a+?b", "x{2}", "(a(b(c)))"],
)  # fmt: skip
def test_examples_match_their_pattern(pattern: str) -> None:
    for repeat, last in ((1, False), (2, True), (0, False)):
        text = _example(pattern, repeat, last)
        assert text is not None and re.search(pattern, text), (pattern, text)


@pytest.mark.parametrize(
    "pattern", ["((a)", "(?<n>a)", "a{100000}", "((((a{50}){50}){50}){50})", "(" * 5000, "[a", "\\"]
)
def test_a_pattern_that_is_too_much_gives_no_example(pattern: str) -> None:
    assert _example(pattern, 1, False) is None


def test_queries_that_compare_texts_only_as_a_whole_get_none() -> None:
    import sqlglot

    assert telling_texts([sqlglot.parse_one("SELECT id FROM t WHERE name = 'paid' OR id > 3")]) == []

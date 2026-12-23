"""Does a database read our version of a query as it reads the query itself?

    python bench/readings.py --postgres postgresql://... --mysql mysql://... --out bench/results/readings.json

A proof is about what the parser made of a text. If the parser groups ``a = b < c`` in another way than MySQL does, the
proof is about a different query. So every public query goes to its own database twice: as it was written, and as the
package writes it, with parentheses around everything that stands inside something else. EXPLAIN then shows how the
database understood each of them. Nothing is run.
"""

from __future__ import annotations

import argparse
import json
import re
from collections import Counter, defaultdict
from collections.abc import Callable
from pathlib import Path
from typing import Any

import psycopg
import pymysql
from sqlglot import exp

import verieql
from tupleproof.data import parents_first, quoted
from tupleproof.engines import replayers
from tupleproof.engines.my import MySQLReplay, MySQLSession
from tupleproof.engines.pg import _type
from tupleproof.errors import TupleproofError
from tupleproof.parse import parse_query
from tupleproof.schema import Schema

_OPERATORS = (exp.Binary, exp.Not, exp.Neg, exp.Between, exp.In)
Explain = Callable[[str], str]


def grouped(tree: exp.Expression) -> exp.Expression:
    """The tree with its shape written out in parentheses."""
    tree = tree.copy()
    for n in list(tree.find_all(*_OPERATORS)):
        if isinstance(n.parent, (*_OPERATORS, exp.Cast)) and not isinstance(n, exp.Dot):
            n.replace(exp.paren(n.copy(), copy=False))
    return tree


def on_mysql(url: str, schema: Schema) -> tuple[Explain, Callable[[], None]]:
    server = replayers(url)[0]
    assert isinstance(server, MySQLReplay)
    session = MySQLSession(server.dsn, schema)

    def explain(text: str) -> str:
        session.cursor.execute(f"EXPLAIN {text}")
        session.cursor.execute("SHOW WARNINGS")  # the query after MySQL has read it, with all of its parentheses
        return " ".join(row[2] for row in session.cursor.fetchall() if row[1] == 1003)

    return explain, session.close


def on_postgres(url: str, schema: Schema) -> tuple[Explain, Callable[[], None]]:
    c = psycopg.connect(url, autocommit=True)
    for t in parents_first(schema):
        columns = ", ".join(f"{quoted(k.name)} {_type(k)}" for k in schema[t].columns)
        c.execute(f"CREATE TEMP TABLE {quoted(t)} ({columns})".encode())

    def explain(text: str) -> str:
        rows = c.execute(f"EXPLAIN (VERBOSE, COSTS OFF) {text}".encode(), prepare=False).fetchall()
        return "\n".join(row[0] for row in rows)

    return explain, c.close


#: A string, or a name in backticks with the AS before it.
_QUOTED = re.compile(r"('(?:[^'\\]|\\.|'')*'|(?:\bAS )?`(?:[^`]|``)*`)")


def plain(text: str) -> str:
    """Without what may differ: names that MySQL makes up from the text, letter case, and two spellings of one thing."""
    parts = _QUOTED.split(text)
    for k, part in enumerate(parts):
        if part.startswith("AS `") or (part.startswith("`") and re.search("[ (]", part)):
            parts[k] = " _ "  # SUM(x) OVER (...) is named after its own text
        elif not part.startswith("'"):
            parts[k] = part.lower()
    text = re.sub(r"\s+", " ", "".join(parts))
    while (start := text.find("<cache>(")) >= 0:  # a part that MySQL works out only once
        end, depth = start + 8, 1
        while depth and end < len(text):
            depth += (text[end] == "(") - (text[end] == ")")
            end += 1
        text = f"{text[:start]}{text[start + 8 : end - 1]}{text[end:]}"
    text = re.sub(r"interval '?(-?)\(?(\d+)\)?'? ", r"interval \1\2 ", text)
    text = re.sub(r"cast\(('[^']*') as date\)", r"date\1", text)
    text = re.sub(r"mod\(([\w.]+), (\d+)\)", r"(\1 % \2)", text)
    return text.replace("ifnull(", "coalesce(").replace("_utf8mb4'", "'")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--postgres", required=True)
    p.add_argument("--mysql", required=True)
    p.add_argument("--out", type=Path, required=True)
    args = p.parse_args()
    out: dict[str, Any] = {}
    for suite in verieql.FILES:
        schemas: dict[str, tuple[Schema, str]] = {}
        texts: dict[str, set[str]] = defaultdict(set)
        for case in verieql.load(suite):
            schemas[repr(case.schema)] = case.schema, case.dialect
            texts[repr(case.schema)] |= {case.a, case.b}
        count: Counter[str] = Counter()
        for key, (schema, dialect) in schemas.items():
            explain, close = on_mysql(args.mysql, schema) if dialect == "mysql" else on_postgres(args.postgres, schema)
            for text in sorted(texts[key]):
                try:
                    ours = grouped(parse_query(text, schema, dialect).raw).sql(dialect=dialect, comments=False)
                except TupleproofError:
                    count["refused here"] += 1
                    continue
                try:
                    theirs = explain(text)
                except (psycopg.Error, pymysql.Error):
                    count["refused by the database"] += 1
                    continue
                try:
                    same = plain(explain(ours)) == plain(theirs)
                except (psycopg.Error, pymysql.Error):
                    same = False
                count["read alike" if same else "read differently"] += 1
                if not same:
                    print(f"{suite}\n  {text}\n  {ours}\n")
            close()
        out[suite] = dict(count)
        print(suite, dict(count), flush=True)
    args.out.write_text(json.dumps(out, indent=1) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()

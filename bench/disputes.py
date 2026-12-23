"""Settles pairs we call proven and VeriEQL's published run calls refuted, by trying everything.

    python bench/disputes.py bench/results/leetcode.jsonl --replay mysql://root@127.0.0.1

The published refutations come without a counterexample, so there is nothing to replay. Instead both
queries run on every database with up to three rows per table whose values come from a small set:
NULL, two numbers, two texts, two dates. No solver takes part. A sample also goes to a real server.
"""

from __future__ import annotations

import argparse
import datetime as dt
import itertools
import json
import random
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).parent))

import summarize
import verieql
from tupleproof.data import Cell, Database, violations
from tupleproof.engines import duck, replayers
from tupleproof.engines.results import differ
from tupleproof.parse import parse_query
from tupleproof.schema import Schema, Table
from tupleproof.types import T

SMALL: dict[T, list[Cell]] = {
    T.INT: [1, 2],
    T.REAL: [1, 2],
    T.TEXT: ["a", "b"],
    T.DATE: [dt.date(2024, 1, 1), dt.date(2024, 1, 2)],
    T.BOOL: [False, True],
}


def _rows(t: Table, n: int, schema: Schema) -> Iterator[list[tuple[Cell, ...]]]:
    """Every way to fill ``n`` rows. A one-column key just counts up, since only its identity matters."""
    counter = next((k[0] for k in t.keys if len(k) == 1 and t.column(k[0]).type is T.INT), None)
    own = {f.columns[0] for f in t.foreign_keys if f.ref_table == t.name and len(f.columns) == 1}
    choices: list[list[Cell]] = []
    for c in t.columns:
        values = SMALL[c.type] if c.name not in own else list(range(1, n + 1))
        choices.append(values if not c.nullable else [None, *values])
    cells = [
        [i + 1] if c.name == counter else values
        for i in range(n)
        for c, values in zip(t.columns, choices, strict=True)
    ]  # fmt: skip
    width = len(t.columns)
    for flat in itertools.product(*cells):
        yield [flat[i * width : (i + 1) * width] for i in range(n)]


def databases(schema: Schema, most: int) -> Iterator[Database]:
    for sizes in itertools.product(range(most + 1), repeat=len(schema.tables)):
        parts = (_rows(t, n, schema) for t, n in zip(schema.tables.values(), sizes, strict=True))
        for filled in itertools.product(*(list(p) for p in parts)):
            db = Database(dict(zip(schema.tables, filled, strict=True)))
            if not violations(schema, db):
                yield db


def settle(case: verieql.Case, most: int, server: Any, sample: int) -> dict[str, Any]:
    a, b = (parse_query(q, case.schema, case.dialect) for q in (case.a, case.b))
    schema = case.schema.restricted_to(a.tables | b.tables)
    batch = duck.Batch(schema, [a, b])
    seen: dict[str, Any] = {"index": case.index, "databases": 0, "with_rows_in_the_answer": 0, "differences": 0}
    fold = a.dialect.ignores_case
    pool: list[Database] = []
    every = databases(schema, most)
    while chunk := list(itertools.islice(every, 4_000)):
        out = batch.run(chunk, 120)
        if out is None:
            raise SystemExit(f"Pair {case.index} cannot be run in batches.")
        for x, y in zip(*out, strict=True):
            if not (x.ok and y.ok):  # breaks a CHECK constraint, so it is not a database of this schema
                continue
            seen["databases"] += 1
            seen["with_rows_in_the_answer"] += bool(x.rows)
            seen["differences"] += differ(x, y, ignore_case=fold)
        pool += chunk
    if server is not None:
        chosen = random.Random(0).sample(pool, min(sample, len(pool)))
        runs = [server(schema, db, [a, b]) for db in chosen]
        seen["server"] = runs[0][0]
        seen["databases_on_server"] = len(runs)
        seen["differences_on_server"] = sum(differ(*r, ignore_case=fold) for _, r in runs)
    return seen


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("results", type=Path)
    p.add_argument("--rows", type=int, default=3)
    p.add_argument("--replay", help="a real server that runs a sample too (URL)")
    p.add_argument("--sample", type=int, default=300)
    args = p.parse_args()
    about, _ = summarize.read(args.results)
    wanted = set(summarize.summarise(args.results).get("conflicts", []))
    server = replayers(args.replay)[0] if args.replay else None
    settled = []
    for case in verieql.load(about["suite"]):
        if case.index in wanted:
            settled.append(settle(case, args.rows, server, args.sample))
            print(settled[-1], flush=True)
    out = Path(__file__).parent / "results" / f"disputes-{about['suite']}.json"
    out.write_text(json.dumps(settled, indent=1) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()

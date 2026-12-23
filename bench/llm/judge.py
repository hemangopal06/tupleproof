"""Checks SQL rewrites written by a language model, and writes the feedback for the ones that are wrong.

    python bench/llm/judge.py bench/llm/answers/*.json --replay postgresql://...

``tasks.json`` holds forty everyday queries, each with a goal such as "replace NOT IN with something
that uses an index". A model was given those and ``schema.sql``, with one of the texts in ``prompts/``.
It was not told that its answers would be checked. An answers file maps each task to its rewrite.

The results land in ``results.json``. For rewrites that change the results, ``feedback/`` gets what the MCP
tool would have told the model, ready for a second attempt.

With a server to replay on, every rewrite that was proven also runs there on random data, with more rows
than the proof covers. A difference would mean that the proof is wrong, and stops the script.
"""

from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path
from typing import Any

from tupleproof import InvalidInput, Options, Verdict, check
from tupleproof.engines import replayers
from tupleproof.engines.results import differ
from tupleproof.mcp_server import summarise
from tupleproof.parse import parse_query
from tupleproof.schema import Schema
from tupleproof.search.generate import Generator

HERE = Path(__file__).parent


def judge(task: dict[str, str], answer: str, schema: str, options: Options) -> tuple[dict[str, Any], dict[str, Any]]:
    """One line for the results, and what a model would be told."""
    line: dict[str, Any] = {"id": task["id"], "unchanged": " ".join(answer.split()) == " ".join(task["sql"].split())}
    try:
        r = check(schema, task["sql"], answer, options=options)
    except InvalidInput as e:
        return {**line, "verdict": "invalid", "why": str(e)}, {"error": str(e)}
    line |= {"verdict": r.verdict.value, "bound": r.proof.bound if r.proof else None}
    if r.verdict is Verdict.DIFFERENT and r.explanation:
        line |= {"why": r.explanation.title, "trap": r.explanation.trap}
        line["confirmed_on"] = r.counterexample.confirmed_on if r.counterexample else []
        line["on_tie"] = bool(r.counterexample and r.counterexample.on_tie)
    elif r.reason:
        line["why"] = r.reason
    return line, summarise(r)


def run_for_real(schema: str, a: str, b: str, servers: Any, databases: int, rows: int) -> int:
    """Run both queries on random data on each server, and return how many times they were compared."""
    s = Schema.from_ddl(schema, "postgres")
    qa, qb = parse_query(a, s, "postgres"), parse_query(b, s, "postgres")
    s = s.restricted_to(qa.tables | qb.tables)
    compared = 0
    for db in Generator(s, [qa, qb], seed=99, max_rows=rows).databases(databases):
        for server in servers:
            name, (x, y) = server(s, db, [qa, qb])
            if differ(x, y):
                raise SystemExit(f"A proof is wrong. {name} disagrees:\n{a}\n{b}\n{db.rows}\n{x}\n{y}")
            compared += x.ok and y.ok
    return compared


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("answers", type=Path, nargs="+")
    p.add_argument("--replay", action="append", default=[], help="server that must also show each difference (URL)")
    p.add_argument("--seconds", type=float, default=20)
    p.add_argument("--rows", type=int, default=4)
    p.add_argument("--databases", type=int, default=25, help="random databases for each proven rewrite")
    args = p.parse_args()
    schema = (HERE / "schema.sql").read_text()
    tasks = json.loads((HERE / "tasks.json").read_text())
    options = Options(max_rows=args.rows, seconds=args.seconds, replay_on=replayers(*args.replay))
    out = HERE / "results.json"
    results = json.loads(out.read_text()) if out.exists() else {}

    for path in args.answers:
        answers = json.loads(path.read_text())
        lines, feedback = [], {}
        for task in tasks:
            if task["id"] not in answers:
                continue
            line, told = judge(task, answers[task["id"]], schema, options)
            if line["verdict"] == "proven" and options.replay_on:
                line["ran_for_real"] = run_for_real(
                    schema, task["sql"], answers[task["id"]], options.replay_on, args.databases, args.rows + 2
                )
            lines.append(line)
            if line["verdict"] in ("different", "invalid"):
                feedback[task["id"]] = {**task, "your_rewrite": answers[task["id"]], "check_rewrite": told}
        results[path.stem] = {"verdicts": dict(Counter(x["verdict"] for x in lines)), "tasks": lines}
        if feedback:
            told_model = HERE / "feedback" / path.name
            told_model.parent.mkdir(exist_ok=True)
            told_model.write_text(json.dumps(feedback, indent=1, default=str) + "\n")
        print(path.stem, results[path.stem]["verdicts"], sum(x.get("ran_for_real", 0) for x in lines), "real runs")
        for x in lines:
            if x["verdict"] != "proven":
                print(f"  {x['id']:24} {x['verdict']:10} {x.get('why', '')}")
    out.write_text(json.dumps(results, indent=1) + "\n")


if __name__ == "__main__":
    main()

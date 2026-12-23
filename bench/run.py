"""Runs Tupleproof over the VeriEQL benchmark and records every result as one JSON line.

    python bench/run.py --suite leetcode --sample 2000 --out bench/results/leetcode.jsonl

Pairs are chosen before anything is checked. Those whose benchmark entry states a rule that a
``CREATE TABLE`` cannot express, such as "seat numbers are consecutive", are set aside first:
without the rule, a pair meant to match can truly differ. The first line of the output says how
many that was, along with everything else needed to repeat the run.

The queries themselves are not in the output, only their line in the benchmark's file. Its licence does
not allow them to be copied here.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import random
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from importlib.metadata import version
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

import verieql
from tupleproof import Options, TupleproofError
from tupleproof.engines import replayers
from tupleproof.isolate import Task, WorkerPool
from valid import taken_by_the_database


def rows_of(script: str) -> str:
    """The data of a counterexample, without the tables and the queries."""
    data = script.partition("-- first query")[0]
    return data[data.index("INSERT INTO") :].strip() if "INSERT INTO" in data else ""


def own_words(message: str) -> str:
    """MySQL quotes the place where it stopped reading."""
    return re.sub(r"(the right syntax to use) near .*", r"\1", message, flags=re.DOTALL)


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--suite", choices=list(verieql.FILES), required=True)
    p.add_argument("--sample", type=int, default=0, help="random sample size; 0 means every pair")
    p.add_argument("--seed", type=int, default=2026)
    p.add_argument("--seconds", type=float, default=10.0)
    p.add_argument("--max-rows", type=int, default=5)
    p.add_argument("--workers", type=int, default=2)
    p.add_argument("--replay", action="append", default=[], help="server that must also show each difference (URL)")
    p.add_argument("--out", type=Path, required=True)
    args = p.parse_args()

    every = list(verieql.load(args.suite))
    cases = [c for c in every if not c.dropped]
    set_aside = len(every) - len(cases)
    if args.sample and args.sample < len(cases):
        cases = random.Random(args.seed).sample(cases, args.sample)
    options = Options(max_rows=args.max_rows, seconds=args.seconds, find_fixes=False, replay_on=replayers(*args.replay))
    args.out.parent.mkdir(parents=True, exist_ok=True)
    lock = threading.Lock()
    done = 0
    started = time.monotonic()
    about = {
        "suite": args.suite,
        "pairs_in_suite": len(every),
        "set_aside": set_aside,
        "chosen": len(cases),
        "seed": args.seed if args.sample else None,
        "seconds_per_pair": args.seconds,
        "max_rows": args.max_rows,
        "workers": args.workers,
        "cpus": os.cpu_count(),
        "python": platform.python_version(),
        "versions": {n: version(n) for n in ("tupleproof", "z3-solver", "duckdb", "sqlglot")},
        "date": time.strftime("%Y-%m-%d"),
    }

    with WorkerPool(args.workers, start_method="forkserver") as pool, args.out.open("w") as f:
        f.write(json.dumps({"about": about}) + "\n")

        def one(c: verieql.Case) -> dict[str, object]:
            began = time.monotonic()
            row: dict[str, object] = {"suite": c.suite, "index": c.index}
            try:
                r = pool.run(Task(c.schema, c.a, c.b, c.dialect, options))
                row |= {"verdict": r.verdict.value, "reason": r.reason, "tested": r.databases_tested}
                if r.proof:
                    row |= {
                        "bound": r.proof.bound,
                        "ties_covered": r.proof.ties_covered,
                        "ties_excluded": r.proof.ties_excluded,
                    }
                if r.counterexample:
                    ce = r.counterexample
                    row |= {
                        "found_by": ce.found_by,
                        "confirmed_on": ce.confirmed_on,
                        "order_only": ce.order_only,
                        "on_tie": ce.on_tie,
                        "rows": [len(t.rows) for t in ce.tables],
                        "trap": r.explanation.trap if r.explanation else None,
                        "data": rows_of(ce.script),
                    }
            except TupleproofError as e:
                valid = any(taken_by_the_database(c, url) for url in args.replay)
                row |= {
                    "verdict": "unknown" if valid else "invalid",
                    "reason": own_words(f"{type(e).__name__}: {e}"),
                }
            row["seconds"] = round(time.monotonic() - began, 3)
            return row

        with ThreadPoolExecutor(args.workers) as threads:
            for future in as_completed([threads.submit(one, c) for c in cases]):
                with lock:
                    f.write(json.dumps(future.result()) + "\n")
                    f.flush()
                    done += 1
                    if done % 100 == 0:
                        rate = done / (time.monotonic() - started)
                        print(f"{done}/{len(cases)}  {rate:.1f}/s  killed={pool.killed}", flush=True)


if __name__ == "__main__":
    main()

"""Breaks the code in small ways, one at a time, and asks whether the tests notice.

    python scripts/mutation_test.py --count 100 --jobs 2 --out mutants.json

A test suite that passes says little unless it would fail on wrong code. So this picks random places in the part that
a proof rests on, turns a ``<`` into ``<=`` or an ``and`` into ``or``, and runs the tests. A change that no test
notices is printed, to be looked at by a person: it is a gap in the tests, or it changes nothing that matters.

Set ``TUPLEPROOF_TEST_POSTGRES`` and ``_MYSQL`` first, or everything that needs a real server is skipped, and
``TUPLEPROOF_TEST_SCALE=0.25`` to spend a minute instead of three on each change.
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
PACKAGE = ROOT / "src" / "tupleproof"
#: What a proof rests on. A mistake anywhere else shows itself.
CORE = [
    *sorted((PACKAGE / "symbolic").glob("*.py")),
    *(PACKAGE / f"{x}.py" for x in ("prover", "assumptions", "dialects", "folding", "parse", "schema", "ddl", "types")),
]
#: Quick ones first, since the first failure ends the run.
TESTS = "sql_basics ddl features relevant refinement semantics false_proofs encoding checker types"

SWAPS: dict[type[ast.AST], type[ast.AST]] = {
    ast.Lt: ast.LtE, ast.LtE: ast.Lt, ast.Gt: ast.GtE, ast.GtE: ast.Gt, ast.Eq: ast.NotEq, ast.NotEq: ast.Eq,
    ast.Is: ast.IsNot, ast.IsNot: ast.Is, ast.In: ast.NotIn, ast.NotIn: ast.In, ast.And: ast.Or, ast.Or: ast.And,
    ast.Add: ast.Sub, ast.Sub: ast.Add, ast.Mult: ast.Add, ast.BitOr: ast.BitAnd, ast.BitAnd: ast.BitOr,
}  # fmt: skip
NAMES = {"and_": "or_", "or_": "and_", "min": "max", "max": "min", "any": "all", "all": "any"}


def places(tree: ast.Module) -> Iterator[tuple[ast.expr, ast.expr]]:
    """Every expression that can be broken, with its broken form. Annotations and messages are left alone."""
    skip: set[ast.AST] = set()
    for node in ast.walk(tree):
        parts: list[ast.AST | None] = []
        if isinstance(node, ast.AnnAssign):
            parts = [node.annotation]
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            a = node.args
            parts = [
                node.returns,
                *(x.annotation for x in [*a.args, *a.kwonlyargs, *a.posonlyargs, a.vararg, a.kwarg] if x),
            ]
        elif isinstance(node, ast.Raise) or (isinstance(node, ast.If) and "TYPE_CHECKING" in ast.unparse(node.test)):
            parts = [node]
        for p in filter(None, parts):
            skip |= set(ast.walk(p))
    for node in ast.walk(tree):
        if node in skip or not isinstance(node, ast.expr):
            continue
        broken: ast.expr | None = None
        if isinstance(node, ast.Compare) and len(node.ops) == 1 and type(node.ops[0]) in SWAPS:
            broken = ast.Compare(node.left, [SWAPS[type(node.ops[0])]()], node.comparators)  # type: ignore[list-item]
        elif isinstance(node, ast.BoolOp):
            broken = ast.BoolOp(SWAPS[type(node.op)](), node.values)  # type: ignore[arg-type]
        elif (
            isinstance(node, ast.BinOp)
            and type(node.op) in SWAPS
            and not isinstance(node.left, (ast.JoinedStr, ast.Constant))
        ):
            broken = ast.BinOp(node.left, SWAPS[type(node.op)](), node.right)  # type: ignore[arg-type]
        elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            broken = node.operand
        elif isinstance(node, ast.IfExp):
            broken = ast.IfExp(node.test, node.orelse, node.body)
        elif isinstance(node, ast.Constant) and isinstance(node.value, bool):
            broken = ast.Constant(not node.value)
        elif isinstance(node, ast.Constant) and isinstance(node.value, int):
            broken = ast.Constant(node.value + 1)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.args and not node.keywords:
            if node.func.id in NAMES:
                broken = ast.Call(ast.Name(NAMES[node.func.id], ast.Load()), node.args, [])
            elif node.func.id == "not_":
                broken = node.args[0]
        if broken is not None:
            yield node, broken


def splice(source: str, node: ast.expr, broken: ast.expr) -> str:
    """The source with one expression replaced, and everything else as it was."""
    lines = source.encode().splitlines(keepends=True)
    start = sum(map(len, lines[: node.lineno - 1])) + node.col_offset
    end = sum(map(len, lines[: (node.end_lineno or 0) - 1])) + (node.end_col_offset or 0)
    raw = source.encode()
    return (raw[:start] + f"({ast.unparse(broken)})".encode() + raw[end:]).decode()


def run(change: dict[str, Any], tests: list[str], seconds: float) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="mutant-") as tmp:
        there = Path(tmp)
        shutil.copytree(ROOT / "src", there / "src", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copytree(ROOT / "tests", there / "tests", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copy(ROOT / "pyproject.toml", there)
        (there / "src" / "tupleproof" / change["file"]).write_text(change.pop("source"), encoding="utf-8")
        env = {**os.environ, "PYTHONPATH": str(there / "src"), "PYTHONDONTWRITEBYTECODE": "1"}
        command = [sys.executable, "-m", "pytest", "-x", "-q", "-p", "no:cacheprovider", "--no-header"]
        command += [f"tests/test_{t}.py" for t in tests]
        started = time.monotonic()
        with subprocess.Popen(  # noqa: S603
            command, cwd=there, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            start_new_session=True,
        ) as p:  # fmt: skip
            try:
                out = p.communicate(timeout=seconds)[0]
                noticed = "no" if p.returncode == 0 else "yes"
            except subprocess.TimeoutExpired:
                os.killpg(p.pid, 9)
                out, noticed = p.communicate()[0], "ran out of time"
        failed = [line for line in out.splitlines() if line.startswith(("FAILED", "ERROR"))]
        by = failed[0].split(" - ")[0].split("::", 1)[0].rsplit("/", 1)[-1] if failed else ""
        return {**change, "noticed": noticed, "by": by, "seconds": round(time.monotonic() - started, 1)}


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--count", type=int, default=100)
    p.add_argument("--seed", type=int, default=2026)
    p.add_argument("--jobs", type=int, default=2)
    p.add_argument("--seconds", type=float, default=600, help="after this long a change counts as noticed")
    p.add_argument("--tests", default=TESTS, help="names of test files, in this order")
    p.add_argument("--out", type=Path)
    args = p.parse_args()
    changes = []
    for path in CORE:
        source = path.read_text(encoding="utf-8")
        for node, broken in places(ast.parse(source)):
            changes.append({
                "file": str(path.relative_to(PACKAGE)), "line": node.lineno, "was": ast.unparse(node),
                "is": ast.unparse(broken), "source": splice(source, node, broken),
            })  # fmt: skip
    chosen = random.Random(args.seed).sample(changes, min(args.count, len(changes)))  # noqa: S311
    print(f"{len(changes):,} places, {len(chosen)} chosen", flush=True)
    results = []
    with ThreadPoolExecutor(args.jobs) as pool:
        for r in pool.map(lambda c: run(c, args.tests.split(), args.seconds), chosen):
            results.append(r)
            print(f"{r['noticed']:16} {r['seconds']:6} s {r['by']:24} {r['file']}:{r['line']}", flush=True)
            if r["noticed"] == "no":
                print(f"      was {r['was'][:200]}\n      is  {r['is'][:200]}", flush=True)
            if args.out:
                args.out.write_text(json.dumps(results, indent=1) + "\n", encoding="utf-8")
    print(dict(Counter(r["noticed"] for r in results)))


if __name__ == "__main__":
    main()

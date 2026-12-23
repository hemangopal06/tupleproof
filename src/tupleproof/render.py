"""Reports as terminal output and as Markdown for pull requests.

Values and names come from whoever wrote the queries. Both formats have characters with a meaning of
their own, so everything that is not this module's own wording is printed literally.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

from rich import box
from rich.console import Console, Group
from rich.table import Table as RichTable
from rich.text import Text

from .report import Counterexample, Fix, Proof, Report, ResultData, Verdict

_STYLE = {
    Verdict.PROVEN: "bold green",
    Verdict.DIFFERENT: "bold red",
    Verdict.TESTED: "bold yellow",
    Verdict.UNKNOWN: "bold yellow",
}


def depends_on(proof: Proof) -> str:
    """One sentence on which of the schema's rules the proof stands on."""
    rules = "; ".join(proof.relied_on)
    if not proof.relied_on:
        return "It needs none of the constraints in the schema."
    return f"It depends on {rules}." if proof.relied_on_exact else f"It may depend on {rules}."


def condition(fix: Fix) -> str:
    """What would make the rewrite safe, and how far that has been proven."""
    needed = " and ".join(a.sentence for a in fix.assumptions)
    return f"{needed} (proven for up to {fix.bound} {'row' if fix.bound == 1 else 'rows'} per table)"


def shown(v: Any) -> str:
    return "NULL" if v is None else "true" if v is True else "false" if v is False else str(v)


def to_terminal(report: Report, console: Console) -> None:
    console.print(Text(report.summary, style=_STYLE[report.verdict]))
    if report.explanation:
        console.print()
        console.print(Text(report.explanation.title, style="bold"))
        console.print(Text(report.explanation.detail))
    if report.counterexample:
        console.print()
        console.print(_tables(report.counterexample))
    for n, fix in enumerate(report.fixes):
        lead = "Safe if" if n == 0 else "Or if"
        console.print(Text(f"{lead} {condition(fix)}", style="bold cyan"))
        for a in fix.assumptions:
            if a.violations is not None:
                state = "holds today" if a.violations == 0 else f"broken by {a.violations:,} rows"
                console.print(f"  Your data: {state} ({a.rows_checked or 0:,} rows checked)")
            console.print(Text(f"  {a.ddl}", style="dim"))
    if report.proof:
        console.print()
        for line in report.proof.scope:
            console.print(Text(f"  {line}", style="dim"))
        if report.proof.bound:
            console.print(Text(f"  {depends_on(report.proof)}", style="dim"))
    for note in report.caveats:
        console.print(Text("Note: ", style="yellow") + Text(note))
    engines = report.counterexample.confirmed_on if report.counterexample else []
    tail = f"{report.milliseconds} ms, {report.databases_tested:,} databases tested"
    console.print(Text(tail + (f", confirmed on {' and '.join(engines)}" if engines else ""), style="dim"))


def _tables(ce: Counterexample) -> Group:
    parts: list[Any] = []
    for t in ce.tables:
        keep = [i for i, used in enumerate(t.used) if used] or list(range(len(t.columns)))
        rows = [[shown(r[i]) for i in keep] for r in t.rows]
        parts += _block(t.name, [t.columns[i] for i in keep], rows, "(empty)")
    for title, result in (("First query returns", ce.result_a), ("Second query returns", ce.result_b)):
        rows = [[shown(v) for v in r] for r in result.rows]
        parts += _block(title, result.columns, rows, "(no rows)", result.unmatched)
    return Group(*parts)


def _block(title: str, columns: list[str], rows: list[list[str]], empty: str, marked: Iterable[int] = ()) -> list[Any]:
    if not rows:
        return [Text.assemble((title, "bold"), f"  {empty}"), Text()]
    table = RichTable(box=box.SIMPLE_HEAD, show_edge=False, pad_edge=False)
    for c in columns:
        table.add_column(Text(c))
    for i, r in enumerate(rows):
        table.add_row(*map(Text, r), style="red" if i in marked else "")
    return [Text(title, style="bold"), table, Text()]


# ------------------------------------------------------------------ Markdown


_PLAIN = re.compile(r"[\w\s.,:;+/%$#()'\"=!?-]*")


def _cell(v: Any) -> str:
    """Text that could be read as formatting, a link, or a mention of somebody goes in a code span."""
    text = " ".join(shown(v).split("\n"))
    return text if _PLAIN.fullmatch(text) else _fenced(text, "`").replace("|", "\\|")


def _fenced(text: str, mark: str, start: str = "", end: str = "") -> str:
    """Between fences longer than any run of backticks inside."""
    longest = max((len(run) for run in re.findall("`+", text)), default=0)
    fence = "`" * max(len(mark), longest + 1)
    pad = " " if not start and longest else ""
    return f"{fence}{start}{pad}{text}{pad}{end}{fence}"


def _grid(columns: list[str], rows: Iterable[list[Any]], empty: str) -> str:
    rows = list(rows)
    lines = ["| " + " | ".join(map(_cell, columns)) + " |", "|" + " --- |" * len(columns)]
    lines += ["| " + " | ".join(map(_cell, r)) + " |" for r in rows]
    if not rows:
        lines.append(f"| *{empty}* |" + " |" * (len(columns) - 1))
    return "\n".join(lines)


def _result(title: str, r: ResultData) -> str:
    return f"{title}\n\n{_grid(r.columns, r.rows, 'no rows')}"


def to_markdown(report: Report) -> str:
    parts = [f"**{report.summary}**"]
    if report.explanation:
        parts.append(f"{report.explanation.title}. {report.explanation.detail}")
    if ce := report.counterexample:
        for t in ce.tables:
            keep = [i for i, used in enumerate(t.used) if used] or list(range(len(t.columns)))
            grid = _grid([t.columns[i] for i in keep], [[r[i] for i in keep] for r in t.rows], "empty")
            parts.append(f"With this in `{t.name}`:\n\n{grid}")
        parts.append(_result("Before this change:", ce.result_a))
        parts.append(_result("After this change:", ce.result_b))
    for n, fix in enumerate(report.fixes):
        lead = "Safe if" if n == 0 else "Or safe if"
        parts.append(f"{lead} {condition(fix)}.")
        if n == 0:
            ddl = "\n".join(a.ddl for a in fix.assumptions)
            parts.append(_fenced(ddl, "```", "sql\n", "\n"))
    if report.proof:
        parts.append(" ".join([*report.proof.scope, *([depends_on(report.proof)] if report.proof.bound else [])]))
    parts += [f"Note: {c}" for c in report.caveats]
    if ce:
        script = _fenced(ce.script, "```", "sql\n", "\n")
        parts.append(f"<details><summary>SQL to reproduce this</summary>\n\n{script}\n\n</details>")
    return "\n\n".join(parts)

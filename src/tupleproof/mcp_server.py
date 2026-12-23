"""An MCP server: lets an AI agent check its own SQL rewrites before anyone relies on them.

An agent that rewrites a query will say it kept the results the same. This gives it a way to find
out, and gives it back something it can act on: a small table that breaks the rewrite, the reason,
and the condition under which the rewrite would have been fine.
"""

from __future__ import annotations

from typing import Any

from mcp.server import MCPServer

from . import __version__
from .checker import Options
from .dialects import DIALECTS
from .errors import TupleproofError
from .isolate import Task, WorkerPool
from .render import condition
from .report import Report, Verdict

INSTRUCTIONS = """\
Call check_rewrite whenever you change a SQL query that is supposed to keep returning the same rows:
optimising it, refactoring it, translating it, or tidying it up. Do not tell the user a rewrite is
equivalent on your own judgement.

Read the verdict literally.
- proven: the rewrite is safe for tables up to the stated size. Pass on the scope and any caveats.
- different: the rewrite is wrong. Use the counterexample and explanation to fix it, then check again.
  If safe_if is given, the rewrite is acceptable only when that condition is known to hold. Ask the
  user or check the data. Do not assume it.
- tested or unknown: there is no proof. Say so.
"""

_NEXT = {
    Verdict.PROVEN: "The rewrite can be used. Mention the scope and caveats.",
    Verdict.DIFFERENT: "Do not use this rewrite. Fix it using the counterexample, then check it again.",
    Verdict.TESTED: "No difference was found, but this is not a proof. Say so if you use the rewrite.",
    Verdict.UNKNOWN: "There is no answer. Do not claim the rewrite is safe.",
}


def summarise(r: Report) -> dict[str, Any]:
    """The parts of a report an agent needs, without the parts only a page would show."""
    out: dict[str, Any] = {"verdict": r.verdict.value, "summary": r.summary, "next_step": _NEXT[r.verdict]}
    if r.explanation:
        out["why"] = f"{r.explanation.title}. {r.explanation.detail}"
    if ce := r.counterexample:
        out["counterexample"] = {
            "tables": {t.name: [dict(zip(t.columns, row, strict=True)) for row in t.rows] for t in ce.tables},
            "original_returns": ce.result_a.rows,
            "rewrite_returns": ce.result_b.rows,
            "confirmed_on": ce.confirmed_on,
        }
    if r.fixes:
        out["safe_if"] = [condition(f) for f in r.fixes]
    if r.proof:
        out["scope"] = r.proof.scope
        if r.proof.relied_on:
            out["depends_on" if r.proof.relied_on_exact else "may_depend_on"] = r.proof.relied_on
    if r.caveats:
        out["caveats"] = r.caveats
    return out


def build(pool: WorkerPool | None = None) -> MCPServer:
    server = MCPServer("tupleproof", version=__version__, instructions=INSTRUCTIONS)
    workers = pool

    @server.tool()
    def check_rewrite(
        schema: str, original: str, rewrite: str, dialect: str = "postgres", seconds: float = 10
    ) -> dict[str, Any]:
        """Check whether a rewritten SQL query returns the same rows as the original.

        Returns a proof, or a small set of rows on which the two queries disagree, confirmed on a
        real database engine.

        Args:
            schema: CREATE TABLE statements, or a dump, with every table the queries read. Include NOT NULL,
                PRIMARY KEY, UNIQUE and FOREIGN KEY: the verdict often depends on them.
            original: The query as it was.
            rewrite: The query as changed.
            dialect: postgres, duckdb, mysql, snowflake, bigquery, redshift or sqlite.
            seconds: Time budget, up to 60.
        """
        nonlocal workers
        if dialect not in DIALECTS:
            return {"error": f"Unknown dialect. Use one of: {', '.join(DIALECTS)}."}
        if workers is None:
            workers = WorkerPool(1)
        options = Options(seconds=max(1.0, min(seconds, 60.0)))
        try:
            return summarise(workers.run(Task(schema, original, rewrite, dialect, options)))
        except TupleproofError as e:
            return {"error": str(e)}

    return server

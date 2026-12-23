"""The whole check, from two strings to a report.

    parse -> identical? -> quick search -> prove for 1, 2, 3... rows -> longer search
                               |                  |
                               +---- a difference +--> replay -> shrink -> explain -> what would fix it

Search and proof cover for each other. Search runs any SQL the engine can run but can only find
differences. The solver can prove there are none but understands less SQL. Whichever finds a
difference first, a real engine has to reproduce it before it is reported.
"""

from __future__ import annotations

import datetime as dt
import math
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field, replace
from decimal import Decimal, localcontext
from enum import Enum
from functools import cached_property
from itertools import islice
from typing import Any

from sqlglot import exp
from sqlglot.errors import SqlglotError

from .assumptions import _origin, every_constraint, find_fixes, needed_constraints
from .canonical import same_text
from .data import Database, insert_script, violations
from .engines import built_in, duck
from .engines.replay import Replayer
from .engines.results import Result, differ, only_in, same_rows
from .errors import BudgetExceeded, EngineError, InvalidInput, TupleproofError, Unsupported
from .explain import explain
from .parse import Query, parse_query
from .prover import Answer, Outcome, Prover
from .quotients import data_without_an_end, depends_on_lost_digits
from .refused import refusal
from .report import (
    Counterexample,
    Explanation,
    Proof,
    Report,
    ResultData,
    TableData,
    Verdict,
)
from .schema import STORAGE, Schema
from .search.generate import Generator
from .search.shrink import shrink
from .symbolic.concrete import Allowed, NotConcrete, allowed_answers, interpret, note_types
from .symbolic.logic import not_, or_
from .symbolic.value import BELOW_ZERO
from .thresholds import grown, rows_needed, with_smaller_numbers
from .types import T

#: Largest table built when testing, however large the numbers in the queries are.
MAX_TEST_ROWS = 14
#: Largest bound the prover will jump to because a query compares a count with a constant.
MAX_JUMP = 9
#: The solver's share of the time. The rest goes to testing larger tables than a proof can reach.
PROVING_SHARE = 0.75
#: Databases on which the prover's model of SQL is compared with a real engine before a proof is claimed.
AUDITED = 24
#: Once the queries' own engine has denied this many differences, there is no point in asking about more of them.
PATIENCE_WITH_DENIALS = 5
#: Seconds for making a difference smaller when each attempt goes to a server.
SHRINKING_AT_HOME = 4.0
#: Seconds for finding data that shows a difference with the queries' own large numbers.
GROWING = 3.0
#: With more rows than this, the interpreter is not asked what a query may answer.
MAX_INTERPRETED = 60

Progress = Callable[[dict[str, Any]], None]


@dataclass(frozen=True)
class Options:
    #: Prove for tables of up to this many rows.
    max_rows: int = 4
    #: Total time budget.
    seconds: float = 10.0
    seed: int = 0
    #: Use the solver. Off in the browser build, which has none: it can then only test.
    prove: bool = True
    #: Look for assumptions that would make a failing rewrite safe.
    find_fixes: bool = True
    #: Real servers that must also reproduce a difference in their own dialect.
    replay_on: tuple[Replayer, ...] = ()
    #: Databases tried before the solver starts. Most wrong rewrites fall here.
    quick_tests: int = 400


#: Stands in for the result of a database that was not run.
LEFT_OUT = Result(error="not run")


@dataclass
class _Shown:
    """A difference that a real engine showed, and the stored rows it showed it on."""

    database: Database
    results: tuple[Result, Result]
    #: The rewrite left a tie open, and another choice would have agreed with the original.
    on_tie: bool = False
    #: What the original may answer, when that is more than one thing.
    allowed: Allowed | None = None
    #: The prover's model of SQL sees the difference too.
    modelled: bool = False


@dataclass
class _Found:
    database: Database
    results: tuple[Result, Result]
    engines: list[str]
    found_by: str
    order_only: bool = False
    on_tie: bool = False
    #: The prover's model of SQL sees the difference too.
    modelled: bool = True
    #: The queries' own engine shows it. DuckDB, which runs a translation of them, does not.
    only_at_home: bool = False


@dataclass
class _Scaled:
    """What came of asking the same with small numbers in place of large ones. See ``thresholds.py``."""

    #: 2 stands for 100, say.
    stands_for: dict[int, int]
    proven: bool = False
    differs: bool = False

    def __str__(self) -> str:
        return f"{_listed(self.stands_for)} in place of {_listed(self.stands_for.values())}"


@dataclass
class _Check:
    schema: Schema
    a: Query
    b: Query
    options: Options
    progress: Progress
    started: float = field(default_factory=time.monotonic)
    tested: int = 0
    #: The same, for the engine that the queries were written for.
    tested_at_home: int = 0
    home_name: str = ""
    home_is_down: str = ""
    #: Differences that DuckDB showed and this engine did not.
    denied: int = 0
    #: A difference that depends on how a tie falls. Reported if nothing more definite turns up.
    tie_difference: _Found | None = None
    #: A real engine whose answer contradicts the prover's model of SQL. No proof is claimed then.
    disputed_by: str = ""
    scaled: _Scaled | None = None
    #: Said next to the queries in the script, when they are not quite the ones that were asked about.
    note: str = ""

    def __post_init__(self) -> None:
        self.deadline = self.started + self.options.seconds
        self.queries = [self.a, self.b]
        self.needed = rows_needed(self.queries)
        size = max(4, min(self.needed + 1, MAX_TEST_ROWS))
        samples = [Database(), *Generator(self.schema, self.queries, seed=1).databases(30)]
        for q in self.queries:
            note_types(q, self.schema, samples)
        self.generator = Generator(self.schema, self.queries, self.options.seed, size)  # it reads those notes
        self.fold = self.a.dialect.ignores_case

    def same(self, x: Result, y: Result, ordered: bool = False) -> bool:
        return same_rows(x.rows, y.rows, ordered, self.fold)

    def differ(self, x: Result, y: Result, ordered: bool = False) -> bool:
        return differ(x, y, ordered, self.fold)

    @property
    def has_decimals(self) -> bool:
        return any(x.type is T.REAL for t in self.schema.tables.values() for x in t.columns)

    # ------------------------------------------------------------ real engines

    def cannot_run(self) -> str | None:
        """Why the replay engine rejects a query outright, if it does.

        A query that fails on one database, such as ``1 / COUNT(*)`` on an empty one, may run on the next.
        """
        for name, r in zip(("first", "second"), self.run_one(Database()), strict=True):
            if not r.ok and not duck.depends_on_data(r.error or ""):
                return f"DuckDB cannot run the {name} query: {r.error}."
        return None

    def run_many(self, databases: list[Database], patience: int = 40) -> list[tuple[Result, Result]]:
        """Both queries on each database, all in one pass when DuckDB can manage it.

        One bad database, such as one that leads to a division by zero, spoils a pass. Then it is split until the
        bad ones stand alone, and after ``patience`` tries the rest is left out. In random data they are common.
        """
        if self.batch is None:
            return [self.run_one(d) for d in databases]
        out: list[tuple[Result, Result]] = [(LEFT_OUT, LEFT_OUT)] * len(databases)
        # Most divisors that are zero come from a zero in the data, so those databases go last.
        waiting = [list(range(len(databases)))]
        first = True
        while waiting and patience > 0:
            part = waiting.pop(0)
            done = self.batch.run([databases[k] for k in part])
            if done is not None:
                for k, x, y in zip(part, *done, strict=True):
                    out[k] = x, y
            elif len(part) <= 4:
                patience -= len(part)
                for k in part:
                    out[k] = self.run_one(databases[k])
            elif first:
                risky = [k for k in part if any(x == 0 and x is not False for *_, x in databases[k].cells())]
                waiting = [half for half in ([k for k in part if k not in set(risky)], risky) if half]
            else:
                patience -= 1
                waiting += [part[: len(part) // 2], part[len(part) // 2 :]]
            first = False
        return out

    @cached_property
    def batch(self) -> duck.Batch | None:
        try:
            batch = duck.Batch(self.schema, self.queries)
        except (EngineError, SqlglotError, duck.Error):
            return None
        return batch if batch.works() else None

    @cached_property
    def bench(self) -> duck.Bench:
        return duck.Bench(self.schema, self.queries)

    @cached_property
    def home(self) -> Replayer | None:
        """The engine that the queries were written for, if there is one to ask. DuckDB runs a translation of them."""
        return next((e for e in self.options.replay_on if e.dialect == self.a.dialect.name), None)

    def ask(self, databases: Sequence[Database], until: float = math.inf) -> list[tuple[Result, Result]]:
        """Both queries on that engine. Results are missing at the end if time ran out, or all if it is away."""
        if self.home is None or self.home_is_down or not databases:
            return []
        try:
            self.home_name, out = self.home.many(self.schema, databases, self.queries, until)
        except EngineError as e:
            self.home_is_down = str(e)
            return []
        for label, r in zip(("first", "second"), out[0] if out else (), strict=False):
            if r.complaint is not None:
                raise InvalidInput(
                    f"{self.home_name} does not accept the {label} query as it is written: {r.complaint}"
                )
        return [(x, y) for x, y in out]

    def run_one(self, db: Database) -> tuple[Result, Result]:
        try:
            a, b = self.bench.run(db)
        except EngineError as e:
            return Result(error=str(e)), Result(error=str(e))
        return a, b

    def allowed(self, q: Query, db: Database) -> Allowed | None:
        """The answers SQL lets this query give here. None if the interpreter cannot tell."""
        if db.size() > MAX_INTERPRETED:
            return None
        try:
            return allowed_answers(q, self.schema, db)
        except (NotConcrete, TupleproofError):
            return None

    def stops(self, q: Query, db: Database) -> bool:
        """Would MySQL stop with an error here, where DuckDB goes on? Only asked if there is no MySQL to try it on."""
        asked = self.home is not None and not self.home_is_down
        if q.dialect.name != "mysql" or asked or db.size() > MAX_INTERPRETED:
            return False
        try:
            return BELOW_ZERO in interpret(q, self.schema, db)[1]
        except (NotConcrete, TupleproofError):
            return False

    def really_differ(self, db: Database, ordered: bool = False) -> _Shown | None:
        """Does a real engine show the rewrite giving an answer that the original could not give?

        Without ties that simply means different rows. With them, two queries can return different
        rows and both be right, as ``LIMIT 1`` between two equal rows does. Then the rewrite's
        answer has to fall outside everything SQL allows the original to return.
        """
        if violations(self.schema, db):
            return None
        variants = _reorderings(db)
        runs = [self.run_one(v) for v in variants]
        if any(not (x.ok and y.ok) for x, y in runs):
            return None
        mine = theirs = None
        if not ordered:
            mine, theirs = self.allowed(self.a, db), self.allowed(self.b, db)
            if (mine is None and self.stops(self.a, db)) or (theirs is None and self.stops(self.b, db)):
                self.denied += 1
                return None
        if mine is not None and theirs is not None and (mine.reasons or theirs.reasons):
            for variant, (x, y) in zip(variants, runs, strict=True):
                if not mine.includes(y.rows) and not self.same(x, y):
                    on_tie = not theirs.complete or any(mine.includes(r) for r in theirs.answers)
                    return _Shown(variant, (x, y), on_tie, mine if mine.reasons else None, modelled=True)
            return None
        # Nothing is open as far as the interpreter can see. Row order must then make no difference.
        for x, _ in runs:
            for _, y in runs:
                if self.same(x, y, ordered):
                    return None
        if mine is not None and theirs is not None and theirs.includes(mine.answers[0]):
            # Either this is a quirk of DuckDB, such as how it rounds 12.5, or the model is wrong.
            # Both are reasons not to report a difference, and not to claim a proof either.
            self.disputed_by = f"DuckDB {duck.VERSION}"
            return None
        return _Shown(db, runs[0], modelled=mine is not None and theirs is not None)

    def confirm(self, db: Database, found_by: str, ordered: bool = False) -> _Found | None:
        """Accept a counterexample only if a real engine shows it, and no other engine refutes it."""
        shown = self.really_differ(db, ordered)
        if shown is None:
            return None
        results = shown.results
        engines = [f"DuckDB {duck.VERSION}"]
        for x, y in self.ask([shown.database]):
            agrees = self.differ(x, y, ordered) and not (
                shown.allowed is not None and shown.allowed.as_in(self.a.dialect.name).includes(y.rows)
            )
            if agrees:
                engines.insert(0, self.home_name)
                results = (x, y)
            elif not shown.on_tie:  # with a tie, the other engine may simply have picked the other row
                self.denied += 1
                if shown.modelled:
                    self.disputed_by = self.home_name
                return None
        return _Found(shown.database, results, engines, found_by, ordered, shown.on_tie, shown.modelled)

    def shown_at_home(self, db: Database, found_by: str) -> _Found | None:
        """A difference that DuckDB misses, because it cannot run a query or writes a value in a way of its own.

        What counts is the engine that the queries were written for.
        """
        if self.home is None or violations(self.schema, db):
            return None
        variants = _reorderings(db)
        runs = self.ask(variants)
        if len(runs) < len(variants) or not all(x.ok and y.ok for x, y in runs):
            return None
        if any(self.same(x, y) for x, _ in runs for _, y in runs):
            return None
        mine = self.allowed(self.a, db)
        if mine is not None and mine.reasons and mine.as_in(self.a.dialect.name).includes(runs[0][1].rows):
            return None  # rows tie, and the original may give the rewrite's answer too
        return _Found(db, runs[0], [self.home_name], found_by, only_at_home=True)

    def settle(self, db: Database, found_by: str) -> _Found | None:
        """Confirm a difference. One that depends on a tie is set aside while looking for a better one."""
        found = self.confirm(db, found_by)
        if found is not None and found.on_tie:
            self.tie_difference = self.tie_difference or found
            return None
        return found

    def smallest(self, found: _Found) -> _Found:
        self.progress({"stage": "shrink", "rows": found.database.size()})
        if found.order_only:

            def fails(candidates: list[Database]) -> list[bool]:
                return [self.really_differ(c, True) is not None for c in candidates]

        elif found.on_tie:

            def fails(candidates: list[Database]) -> list[bool]:
                # Which tied row comes back depends on storage order, so try each candidate in full.
                out = [False] * len(candidates)
                for k, c in enumerate(candidates):
                    if self.really_differ(c) is not None:
                        out[k] = True
                        break
                return out

        elif found.only_at_home:
            until = time.monotonic() + SHRINKING_AT_HOME

            def fails(candidates: list[Database]) -> list[bool]:
                out = [False] * len(candidates)
                for k, (x, y) in enumerate(self.ask(candidates, until)):
                    if self.differ(x, y) and self.shown_at_home(candidates[k], found.found_by) is not None:
                        out[k] = True
                        break
                return out

        else:

            def fails(candidates: list[Database]) -> list[bool]:
                quick = [self.differ(x, y) for x, y in self.run_many(candidates, patience=1_000)]
                # Only the first survivor is used, so only survivors before it need the full test.
                out = [False] * len(candidates)
                for k, maybe in enumerate(quick):
                    shown = self.really_differ(candidates[k]) if maybe else None
                    if shown is not None and not shown.on_tie:
                        out[k] = True
                        break
                return out

        small = shrink(self.schema, found.database, fails)
        if found.only_at_home:
            return self.shown_at_home(small, found.found_by) or found
        return self.confirm(small, found.found_by, found.order_only) or found

    # ----------------------------------------------------------------- search

    def search(self, count: int, until: float) -> _Found | None:
        """Try random databases until one works, the count is reached, or time is up."""
        size = 200 if self.batch is not None else 20
        count = count if self.batch is not None else max(count // 10, 20)
        done = 0
        while done < count and time.monotonic() < until:
            started = time.monotonic()
            batch = self.generator.databases(min(size, count - done))
            done += len(batch)
            runs = self.run_many(batch)
            self.tested += sum(1 for x, y in runs if x.ok and y.ok)
            self.progress({"stage": "search", "tested": self.tested})
            for db, (x, y) in zip(batch, runs, strict=True):
                if self.differ(x, y) and (self.tie_difference is None or time.monotonic() < until):
                    found = self.settle(db, "search")
                    if found is not None:
                        return found
                    if self.denied >= PATIENCE_WITH_DENIALS:
                        return None
            pace = len(batch) / max(time.monotonic() - started, 1e-3)
            size = max(1, min(size * 2, 2_000, int(pace / 2)))  # at most half a second, to stop on time
        return None

    def search_at_home(self, count: int, until: float, first: Iterable[Database] = ()) -> _Found | None:
        """Random databases on the engine that the queries were written for, which has the last word."""
        if self.home is None:
            return None
        databases = [*first, *(d for d in self.generator.databases(count) if d.size())]
        runs = self.ask(databases, until)
        self.tested_at_home += sum(1 for x, y in runs if x.ok and y.ok)
        for db, (x, y) in zip(databases, runs, strict=False):  # there may be fewer runs, if time was up
            if self.differ(x, y) and self.tie_difference is None:
                found = self.settle(db, "search")
                if found is None and self.tie_difference is None:
                    found = self.shown_at_home(db, "search")
                if found is not None:
                    return found
        return None

    @property
    def share_for_home(self) -> float:
        """Seconds that are kept for random databases on that engine."""
        return 0.0 if self.home is None else min(1.0, self.options.seconds / 10)

    def what_was_tested(self) -> str:
        if not self.tested:
            return f"{self.tested_at_home:,} test databases on {self.home_name}"
        more = f", nor in {self.tested_at_home:,} more on {self.home_name}" if self.tested_at_home else ""
        return f"{self.tested:,} test databases{more}"

    def grow(self, small: Database, stands_for: dict[int, int]) -> _Found | None:
        """The difference that this data shows for small numbers, in more data and for the queries' own numbers."""
        until = time.monotonic() + GROWING
        larger = grown(self.schema, small, stands_for)
        while time.monotonic() < until and (batch := list(islice(larger, 8))):
            for db, (x, y) in zip(batch, self.run_many(batch), strict=True):
                found = self.confirm(db, "proof") if self.differ(x, y) else None
                if found is not None:
                    return found
        return None

    def learn(self, prover: Prover, bound: int) -> None:
        """Have the solver find data that meets each condition in the queries, and test around that from now on."""
        try:
            for db in prover.telling(min(bound, 2), min(1.0, self.options.seconds / 10)):
                self.generator.learn(db)
        except (Unsupported, BudgetExceeded):
            pass

    # ------------------------------------------------------------------ audit

    def audit(self, prover: Prover, bound: int) -> None:
        """Before a proof is claimed, check the model it rests on against real engines.

        The proof is about a model of SQL. On a few databases that it covers, the model has to give the
        answers a real engine gives, and the solver's assumptions have to allow the database at all.
        """
        limit = min(time.monotonic() + max(1.0, self.options.seconds / 10), self.deadline + 1.0)
        generator = Generator(self.schema, self.queries, seed=7, max_rows=bound)
        generator.seeds = self.generator.seeds
        covered = [d for d in generator.databases(200) if d.size()]
        covered = [d for d in covered if max(map(len, d.rows.values())) <= bound and prover.window.covers(d)]
        runs = zip(covered, self.run_many(covered), strict=True)
        # The most telling ones first: many rows out, from few rows in.
        ran = sorted(((d, r) for d, r in runs if r[0].ok and r[1].ok), key=lambda x: -len(x[1][0].rows))
        chosen = [d for d, _ in ran[:AUDITED]] or covered[:AUDITED]  # DuckDB may be unable to run the queries
        answers = [[(f"DuckDB {duck.VERSION}", r)] for _, r in ran[:AUDITED]] or [[] for _ in chosen]
        for given, there in zip(answers, self.ask(chosen, (time.monotonic() + limit) / 2), strict=False):
            given.append((self.home_name, there))
        for k, (db, given) in enumerate(zip(chosen, answers, strict=True)):
            if time.monotonic() > limit:
                return
            stops = False
            for query, position in ((self.a, 0), (self.b, 1)):
                allowed = self.allowed(query, db)
                stops = stops or (allowed is None and self.stops(query, db))
                for name, results in given:
                    if allowed is None or not results[position].ok:
                        continue
                    if not allowed.as_in(name.split()[0].lower()).includes(results[position].rows):
                        self.disputed_by = name
                        return
            for name, results in given[-1:] if k % 4 == 0 and not stops else ():  # their own engine, if it was asked
                if not all(r.ok for r in results):
                    continue
                # The model is exact. A real MySQL keeps only so many digits of a quotient.
                slack = max(self.a.dialect.tolerance if name == self.home_name else 0.0, 1e-6)
                try:
                    if not prover.admits(bound, db, [r.rows for r in results], slack):
                        self.disputed_by = name
                        return
                except (Unsupported, BudgetExceeded):
                    return


def _reorderings(db: Database) -> list[Database]:
    """The same rows stored in a few different orders, because engines break ties by what they meet first."""
    out = [db]
    if any(len(r) > 1 for r in db.rows.values()):
        out.append(replace(db, rows={t: r[::-1] for t, r in db.rows.items()}))
    if any(len(r) > 2 for r in db.rows.values()):
        out.append(replace(db, rows={t: r[1:] + r[:1] for t, r in db.rows.items()}))
    return out


def check(
    schema: Schema | str,
    a: str,
    b: str,
    dialect: str = "postgres",
    options: Options | None = None,
    progress: Progress | None = None,
) -> Report:
    """Decide whether query ``b`` always returns the same rows as query ``a``."""
    options = options or Options()
    options = replace(options, replay_on=(*options.replay_on, *built_in(dialect)))
    report_progress = progress or (lambda _: None)
    started = time.monotonic()
    if isinstance(schema, str):
        schema = Schema.from_ddl(schema, dialect)
    report_progress({"stage": "parse"})
    qa = parse_query(a, schema, dialect, "first query")
    qb = parse_query(b, schema, dialect, "second query")
    report = _check(schema, qa, qb, options, report_progress)
    report.caveats = [*schema.notes_on(qa.tables | qb.tables), *report.caveats]
    report.milliseconds = int((time.monotonic() - started) * 1000)
    report_progress({"stage": "done", "verdict": report.verdict.value})
    return report


def _check(schema: Schema, a: Query, b: Query, options: Options, progress: Progress) -> Report:
    base = Report(Verdict.UNKNOWN, "", a.dialect.name, engine=f"DuckDB {duck.VERSION}")
    if len(a.columns) != len(b.columns):
        base.verdict = Verdict.DIFFERENT
        base.summary = f"The first query returns {len(a.columns)} columns and the second returns {len(b.columns)}."
        base.explanation = Explanation("The results have different shapes", base.summary, "column-count")
        return base
    small = schema.restricted_to(a.tables | b.tables, set(a.reads | b.reads))
    if not a.dialect.tested:
        name = a.dialect.label
        base.caveats.append(
            f"The rules for {name} come from its documentation and were not tested against {name} itself."
        )
    if a.columns != b.columns:
        renamed = [f"{x} / {y}" for x, y in zip(a.columns, b.columns, strict=True) if x != y]
        renamed = [r for r in renamed if "_col_" not in r]
        if renamed:
            base.caveats.append(f"Columns are matched by position. Their names differ: {', '.join(renamed)}.")
    same = same_text(a, b)
    c = _Check(small, a, b, options, progress)
    if c.home is None:
        base.caveats += _refusals(a, b)
    problem = c.cannot_run()
    if problem is not None and a.dialect.name == "duckdb":
        raise InvalidInput(problem)
    if small.tables:
        count = AUDITED if same else options.quick_tests
        if problem is None:
            found = c.search(count, c.deadline)
        else:
            found = c.search_at_home(count, time.monotonic() + c.share_for_home)
        if problem is not None:
            where = f"Only {c.home_name} was asked." if c.home_name else "Nothing could be replayed on a real engine."
            base.caveats.append(f"{problem} {where}")
        if found is not None:
            return _different(c, found, base)
    if same:
        c.ask([Database({t: [] for t in small.tables})])  # it may still refuse one of them as it is written
        base.verdict = Verdict.PROVEN
        base.summary = "The two queries are the same query written differently, so they match on any data."
        base.proof = Proof(0, [], ["Holds for tables of any size."], [], [])
        base.databases_tested = c.tested
        return base

    if c.needed > MAX_JUMP and problem is None:
        report = _with_smaller_numbers(c, base, 0.45 * options.seconds)
        if report is not None:
            return report
    prover = Prover(small, a, b, c.started + PROVING_SHARE * options.seconds)
    if options.prove:
        proof, found = _prove(c, prover, base)
        if proof is not None and (cut := depends_on_lost_digits(small, a, b)) is not None:
            proof = None  # and the search goes on, with the queries' own database if it is there
            base.reason = (
                "MySQL cuts an average or a quotient to a few decimal places when it stores or rounds one, and to nine "
                f"or more elsewhere. The answer of the {cut[0]} query can depend on what is lost: {cut[1]}."
            )
            found = c.search_at_home(0, c.deadline, islice(data_without_an_end(small), 60))
    else:
        proof, found = None, None
        base.reason = "this version runs without the solver."
    if found is not None:
        return _different(c, found, base)
    if options.prove and problem is None and time.monotonic() < c.deadline:
        c.learn(prover, proof.bound if proof is not None else 2)
    if proof is None:
        # No proof. Spend what is left of the budget looking harder.
        until = c.deadline if c.tie_difference is None else min(c.deadline, time.monotonic() + 1.0)
        found = c.search(200_000, until - c.share_for_home) if problem is None else None
        found = found or c.search_at_home(200, max(until, time.monotonic() + c.share_for_home)) or c.tie_difference
        if found is not None:
            return _different(c, found, base)
        base.databases_tested = c.tested + c.tested_at_home
        if c.disputed_by and c.disputed_by == c.home_name:
            return _disputed(c, base)
        if c.scaled is not None and c.scaled.differs:
            base.reason = _only_when_scaled(c.scaled)
        if base.databases_tested:
            base.verdict = Verdict.TESTED
            base.summary = f"No difference in {c.what_was_tested()}. This is evidence, not a proof: {base.reason}"
        else:
            base.summary = f"No answer: {base.reason}"
        if c.home_is_down:
            base.caveats.append(f"Tested on DuckDB only. {c.home_is_down}")
        return base

    # Testing uses larger tables than the proof did, so it still has something to add, most of all
    # when the solver gave up early.
    cut_short = proof.bound < min(3, options.max_rows)
    until = c.deadline if cut_short else min(c.deadline, time.monotonic() + 1.0)
    found = c.search(200_000 if cut_short else 2_000, until) if problem is None else None
    if found is not None:
        return _different(c, found, base)
    base.databases_tested = c.tested + c.tested_at_home
    if not c.disputed_by and (problem is None or c.tested_at_home):
        c.progress({"stage": "audit"})
        c.audit(prover, proof.bound)
    if c.disputed_by:
        return _disputed(c, base)
    if c.needed > proof.bound:
        if c.scaled is None and problem is None:
            report = _with_smaller_numbers(c, base, max(1.0, c.deadline - time.monotonic()))
            if report is not None:
                return report
        if c.scaled is None or not c.scaled.proven:
            base.verdict = Verdict.TESTED
            base.reason = (
                f"the queries count rows up to {c.needed - 1:,}, and the solver covered only up to {proof.bound}."
            )
            if c.scaled is not None and c.scaled.differs:
                base.reason = _only_when_scaled(c.scaled)
            base.summary = f"No difference in {c.what_was_tested()}. This is evidence, not a proof: {base.reason}"
            return base
        proof.scope.append(
            f"The queries count rows up to {c.needed - 1:,}, which tables of this size do not reach. With {c.scaled} "
            "they are proven to match as well."
        )
    base.verdict, base.proof = Verdict.PROVEN, proof
    rows = "1 row" if proof.bound == 1 else f"{proof.bound} rows"
    if proof.ties_covered:
        base.summary = (
            f"Proven: for every database with up to {rows} per table, the rewrite returns one of the answers that the "
            "original may give."
        )
    else:
        base.summary = f"Proven: the queries return the same rows for every database with up to {rows} per table"
        base.summary += ", as long as no rows tie." if proof.ties_excluded else "."
    _add_caveats(c, prover, proof, base)
    return base


def _refusals(a: Query, b: Query) -> list[str]:
    """What the queries' own database would say about them, when there is none to ask."""
    name, (x, y) = a.dialect.label, (refusal(a), refusal(b))
    if x and x == y:
        return [f"{name} refuses both queries as they are written: {x}."]
    return [
        f"{name} refuses the {which} query as it is written: {why}."
        for which, why in (("first", x), ("second", y))
        if why
    ]


def _with_smaller_numbers(c: _Check, base: Report, seconds: float) -> Report | None:
    """``LIMIT 100`` makes no difference on four rows, and ``LIMIT 2`` does. So ask about that instead.

    A difference counts once it is also found for the queries' own numbers. The report shows the small example.
    """
    smaller = with_smaller_numbers(c.a, c.b)
    if smaller is None or not smaller[2]:
        return None
    a, b, stands_for = smaller
    options = replace(c.options, seconds=seconds, max_rows=min(c.options.max_rows, 3))
    c.scaled = _Scaled(stands_for)
    s = _Check(c.schema, a, b, options, lambda _: None, note=f", with {c.scaled}")
    if s.cannot_run() is not None:
        return None
    proof = None
    found = s.search(options.quick_tests, s.deadline)
    if found is None and options.prove:
        prover = Prover(c.schema, a, b, s.started + PROVING_SHARE * seconds)
        proof, found = _prove(s, prover, Report(Verdict.UNKNOWN, "", a.dialect.name))
        if proof is not None:
            s.audit(prover, proof.bound)
    if proof is None and found is None:
        found = s.search(20_000, s.deadline)
    c.tested += s.tested
    c.scaled.proven = proof is not None and proof.bound >= s.needed and not s.disputed_by
    if found is None or found.on_tie:
        return None
    found = s.smallest(found)
    c.scaled.differs = True
    real = c.grow(found.database, stands_for)
    if real is None:
        return None
    report = _different(s, found, base)
    n = found.database.size()
    report.summary = (
        f"Different: {n} row{'s' * (n != 1)} of data {'are' if n != 1 else 'is'} enough to make the answers disagree, "
        f"with {c.scaled} to keep the example small."
    )
    report.databases_tested = c.tested
    if report.counterexample is not None:
        report.counterexample.note = f"This is with {c.scaled}, to keep the example small."
    report.caveats.append(
        f"The queries' own numbers were tried as well: on {' and '.join(real.engines)}, a database of "
        f"{real.database.size():,} rows shows the difference."
    )
    return report


def _only_when_scaled(scaled: _Scaled) -> str:
    return f"with {scaled}, the queries return different rows. No data was found that shows it for their own numbers."


def _listed(numbers: Iterable[int]) -> str:
    *most, last = (f"{n:,}" for n in numbers)
    return f"{', '.join(most)} and {last}" if most else last


def _disputed(c: _Check, base: Report) -> Report:
    base.verdict = Verdict.TESTED
    base.reason = f"{c.disputed_by} and the prover disagree about what one of the queries returns."
    base.summary = f"No difference that could be confirmed, but no proof either: {base.reason}"
    return base


def _prove(c: _Check, prover: Prover, base: Report) -> tuple[Proof | None, _Found | None]:
    """Raise the bound one row at a time until the limit, the clock, or a difference."""
    seconds: list[float] = []
    reached = 0
    ties = _Ties.NONE
    bounds = list(range(1, c.options.max_rows + 1))
    if bounds[-1] < c.needed <= MAX_JUMP:
        bounds.append(c.needed)  # the first size at which the queries' own numbers matter
    for bound in bounds:
        c.progress({"stage": "prove", "bound": bound})
        try:
            e = prover.encode(bound)
            rough = bool(e.nonlinear) or c.has_decimals
            if bound <= 2 and or_(*e.errors) is not False:
                hidden = prover.differ_despite_errors(bound, 1.0).database
                found = c.settle(hidden, "proof") if hidden is not None else None
                if found is not None:
                    return None, found
            outcome = prover.differ_at(bound, not_(e.ties))
            if outcome.database is not None:
                found = c.settle(outcome.database, "proof")
                if found is None and (rough or violations(c.schema, outcome.database)):
                    # No engine shows it, because a number was only approximated or does not fit its column.
                    outcome = prover.differ_at(bound, not_(e.ties), exact=True)
                    found = c.settle(outcome.database, "proof") if outcome.database is not None else None
                if found is None and outcome.database is not None and c.tie_difference is None:
                    found = c.shown_at_home(outcome.database, "proof")
                if found is not None:
                    return None, found
                if outcome.answer is Answer.DIFFERENT:
                    base.reason = _why_stuck(e.abstracted)
                    break
            if outcome.answer is Answer.SAME and ties is not _Ties.EXCLUDED and prover.can_tie(bound):
                ties = _refine(c, prover, bound, rough, outcome)
                if c.tie_difference is not None and bound >= min(2, bounds[-1]):
                    return None, c.tie_difference
        except Unsupported as u:
            base.reason = f"the prover does not support {u}."
            break
        except BudgetExceeded as x:
            base.reason = str(x)
            break
        seconds.append(round(outcome.seconds, 4))
        if outcome.answer is Answer.UNKNOWN:
            base.reason = "the solver ran out of time."
            break
        reached = bound
    if reached < min(2, bounds[-1]):
        # Most mistakes in SQL need two rows to show. Calling one row a proof would mislead.
        if reached and base.reason:
            base.reason += " It had only covered tables of one row."
        return None, None
    settled = False
    for spelled_out in (False, True):
        try:
            order = prover.order_differs_at(min(reached, 3), spelled_out)
        except (Unsupported, BudgetExceeded, InvalidInput):  # the last for an ENUM, which is sorted by its labels
            break
        settled = order.answer is Answer.SAME
        if order.database is None:
            break
        found = c.confirm(order.database, "proof", ordered=True)
        if found is not None:
            return None, found
    if not settled:
        base.caveats.append("Both queries sort their result. Whether they sort it the same way was not settled.")
    if c.tie_difference is not None:
        return None, c.tie_difference
    scope = _scope(c, prover, reached, ties)
    covered, excluded = ties is _Ties.COVERED, ties is _Ties.EXCLUDED
    needs = None
    if not excluded:
        c.progress({"stage": "depends"})
        spare = min(prover.remaining(), max(1.0, c.options.seconds / 5))
        needs = needed_constraints(prover, reached, time.monotonic() + spare)
    exact = needs is not None
    return Proof(
        reached,
        needs if needs is not None else every_constraint(c.schema, bool(prover.spelled_out)),
        scope,
        bounds[: len(seconds)],
        seconds,
        covered,
        excluded,
        exact,
    ), None


class _Ties(Enum):
    NONE = "no database in range makes rows tie"
    COVERED = "every answer the rewrite may give is one the original may give"
    EXCLUDED = "left out of the proof"


def _refine(c: _Check, prover: Prover, bound: int, rough: bool, outcome: Outcome) -> _Ties:
    """The queries match where nothing ties. Now ask about the databases where something does."""
    try:
        tied = prover.refines_at(bound)
        if tied.database is not None and (rough or violations(c.schema, tied.database)):
            tied = prover.refines_at(bound, exact=True)
    except (Unsupported, BudgetExceeded):
        return _Ties.EXCLUDED
    outcome.seconds += tied.seconds
    if tied.answer is Answer.SAME:
        return _Ties.COVERED
    if tied.database is not None:
        c.settle(tied.database, "proof")
    return _Ties.EXCLUDED


def _why_stuck(abstracted: set[str]) -> str:
    if abstracted:
        names = " and ".join(sorted(abstracted))
        verb = "returns" if len(abstracted) == 1 else "return"
        return f"the answer depends on what {names} {verb}, which the prover treats as a black box."
    return "the solver found a possible difference that no real engine reproduced."


def _scope(c: _Check, prover: Prover, bound: int, ties: _Ties) -> list[str]:
    e = prover.encode(bound)
    rows = "1 row" if bound == 1 else f"{bound} rows"
    out = [f"Every database with up to {rows} per table. Larger tables are not covered."]
    read = [c.schema[t].column(n) for t, n in sorted(_columns_read(c))]
    if e.db.calendar.used:
        years = f"{prover.window.first} to {prover.window.last}"
        out.append(f"Dates from {years}, because the queries take dates apart.")
    elif any(x.type in (T.DATE, T.TS) for x in read):
        out.append("Dates from the years 1 to 9999.")
    if ties is _Ties.COVERED:
        choice = "When rows tie, SQL lets the database choose."
        if loose := _taken_from_any_row(c, c.a):
            choice = f"The original takes {loose} from any row of its group."
        out.append(f"{choice} Every answer the rewrite can give, the original can too. The reverse was not asked.")
    if ties is _Ties.EXCLUDED:
        out.append("Data where rows tie is left out, because SQL does not say which row comes first.")
    d = c.a.dialect
    if c.fold and any(x.type is T.TEXT for x in read):
        out.append(
            "Letter case and accents are ignored, as in MySQL's default collation, and a change in only those is not "
            "reported. Letters that count as two, such as ß, and invisible characters are left out."
        )
    if others := sorted({x.collation for x in read if x.collation}):
        out.append(
            f"Text with the collation {' or '.join(others)} is plain ASCII and has no blanks at the end. There it "
            "compares like MySQL's default collation."
        )
    if d.name == "redshift" and any(x.type is T.TEXT for x in read):
        out.append("Text has no blanks at the end. Redshift ignores those in comparisons.")
    if "text order" in e.notes:
        out.append("Text is ordered by character code, as in the C collation.")
    if "order of joined texts" in e.notes:
        out.append("STRING_AGG and GROUP_CONCAT join the same texts. In which order is left to the database.")
    if "ties in joined texts" in e.notes:
        out.append(
            "STRING_AGG and GROUP_CONCAT join the same texts, by the same ORDER BY. Where rows tie in it, which text "
            "comes first is left to the database."
        )
    if d.keeps_stored_types:
        out.append(
            "SQLite does not enforce the types of columns. They are taken to hold what they declare: whole numbers in "
            "INTEGER, dates written YYYY-MM-DD."
        )
    if any(x.type is T.TIME for x in read):
        out.append("TIME columns hold a time of day, from 00:00:00 to 23:59:59.")
    if e.db.unread:
        checks = "; ".join(f"{t}: CHECK ({c.schema[t].checks[k].unnest().sql(d.name)})" for t, k in e.db.unread)
        out.append(f"Not used, because the prover cannot read it: {checks}.")
    sums = (exp.Sum, exp.Avg, exp.Add, exp.Sub, exp.Mul, exp.Div, exp.Pow, exp.Interval, exp.DateAdd, exp.DateSub)
    casts = [n.args["to"].this for q in (c.a, c.b) for n in q.qualified.find_all(exp.Cast, exp.TryCast)]
    computes = any(q.qualified.find(*sums) for q in (c.a, c.b)) or any(k in exp.DataType.NUMERIC_TYPES for k in casts)
    if computes or any(x.floating for x in read):
        out.append(
            "Arithmetic is exact. Overflow, infinity, NaN, negative zero, and the digits lost in / and floating point "
            "are not modelled."
        )
    elif d.name == "postgres" and any(x.type is T.REAL for x in read):
        out.append("NUMERIC columns hold numbers. PostgreSQL would also store NaN there.")
    if any(x.zoned for x in read) or exp.DataType.Type.TIMESTAMPTZ in casts:
        out.append("Timestamps with a time zone are read as UTC, where every day has 24 hours.")
    if d.booleans_are_numbers and any(x.type is T.BOOL for x in read):
        out.append(f"BOOLEAN columns hold only true, false or NULL. {d.label} would store other numbers too.")
    reasons = sorted({reason for r in e.runs for reason, _ in r.errors})
    if reasons:
        out.append(
            f"Data that leads to {reasons[0]} anywhere in a query is left out, even where a database would skip that "
            "part or carry on."
        )
    if d.keys_are_promises and any(t.keys or t.foreign_keys for t in c.schema.tables.values()):
        out.append(f"{d.label} does not enforce keys. The proof takes the declared ones to be true.")
    if d.references_are_optional and any(t.foreign_keys for t in c.schema.tables.values()):
        out.append("Foreign keys hold. SQLite enforces them only after PRAGMA foreign_keys = ON.")
    return out


def _taken_from_any_row(c: _Check, q: Query) -> str:
    """The columns that a grouped query selects without grouping by them, where the rows of a group can differ."""
    if not q.dialect.loose_group_by:
        return ""
    names: set[str] = set()
    for db in Generator(c.schema, [q], seed=5, max_rows=3).databases(40):
        allowed = c.allowed(q, db)
        names |= {r.keys for r in allowed.reasons if r.kind == "group"} if allowed is not None else set()
    return " and ".join(sorted(names))


def _add_caveats(c: _Check, prover: Prover, proof: Proof, base: Report) -> None:
    """Things a careful reviewer would still want to know about a proven pair."""
    bound = min(proof.bound, 2)
    for which, q in (("first", c.a), ("second", c.b)) if c.a.dialect.name == "mysql" else ():
        if loose := _taken_from_any_row(c, q):
            base.caveats.append(
                f"The {which} query takes {loose} from any row of a group. MySQL refuses that, unless "
                "ONLY_FULL_GROUP_BY is switched off."
            )
    try:
        for which, reason, certain in prover.new_failures(bound):
            one, other = ("first", "second") if which == "a" else ("second", "first")
            if certain:
                base.caveats.append(f"The {one} query can fail with {reason} on data where the {other} runs fine.")
            else:
                base.caveats.append(
                    f"The {one} query relies on AND or OR to avoid {reason}. SQL does not promise to look at the left "
                    "side first. CASE does."
                )
        if (proof.ties_covered or proof.ties_excluded) and prover.can_tie(bound, only_rewrite=True):
            base.caveats.append(
                "The rewrite does not say which row to take when rows tie, so its answer may vary between runs. "
                "A unique column at the end of the ORDER BY would settle it."
            )
        elif prover.loses_order(bound):
            base.caveats.append(
                "The rewrite's ORDER BY leaves some rows tied that the original puts in a fixed order. The rows match; "
                "their order may vary."
            )
    except (Unsupported, BudgetExceeded, InvalidInput):
        pass
    sorted_ = [bool(q.qualified.args.get("order")) for q in (c.a, c.b)]
    if sorted_[0] != sorted_[1]:
        which = "first" if sorted_[0] else "second"
        base.caveats.append(f"Only the {which} query sorts its result. The rows match; their order may not.")


def _different(c: _Check, found: _Found, base: Report) -> Report:
    found = c.smallest(found)
    base.verdict = Verdict.DIFFERENT
    base.reason = None
    base.databases_tested = c.tested + c.tested_at_home
    if c.options.prove and c.options.find_fixes and not found.order_only:
        c.progress({"stage": "fix"})
        budget = max(c.deadline, time.monotonic() + min(4.0, c.options.seconds / 2))
        size = max((len(r) for r in found.database.rows.values()), default=1)
        sizes = [c.options.max_rows, *([c.needed] if c.needed <= MAX_JUMP else [])]
        try:
            base.fixes = find_fixes(Prover(c.schema, c.a, c.b, budget), max(2, min(size, 3)), sizes)
        except (Unsupported, BudgetExceeded):
            base.fixes = []
    open_ = (c.allowed(c.a, found.database), c.allowed(c.b, found.database)) if found.on_tie else None
    base.explanation = explain(
        c.schema, c.a, c.b, found.database, found.results, base.fixes, found.order_only, open_, found.only_at_home
    )
    base.counterexample = _present(c, found)
    if c.home_is_down and not found.only_at_home:
        base.caveats.append(f"Confirmed on DuckDB only. {c.home_is_down}")
    elif not found.modelled and len(found.engines) == 1 and c.a.dialect.name != "duckdb":
        base.caveats.append(
            f"Seen on DuckDB only, and the answer depends on something that {c.a.dialect.label} may do differently. "
            f"To be sure, run the script on {c.a.dialect.label}."
        )
    n = found.database.size()
    rows = "1 row" if n == 1 else f"{n} rows"
    if found.on_tie:
        base.summary = f"Different: with {rows} of data the rewrite may return something the original never does."
    elif n == 0:
        base.summary = "Different: an empty database is enough to make the answers disagree."
    else:
        base.summary = f"Different: {rows} of data {'is' if n == 1 else 'are'} enough to make the answers disagree."
    return base


def _present(c: _Check, found: _Found) -> Counterexample:
    a, b = found.results
    used = _columns_read(c)
    tables = [
        TableData(
            t.name,
            [x.name for x in t.columns],
            [x.type.value for x in t.columns],
            [(t.name, x.name) in used for x in t.columns],
            [[cell(v) for v in r] for r in found.database.rows.get(t.name, [])],
        )
        for t in c.schema.tables.values()
    ]
    tie = " (rows tie here, so your database may pick another one)" if found.on_tie else ""
    script = "\n\n".join(
        filter(
            None,
            [
                c.schema.to_ddl(),
                insert_script(c.schema, found.database),
                f"-- first query{c.note}\n{c.a.text.strip().rstrip(';')};",
                f"-- second query{c.note}{tie}\n{c.b.text.strip().rstrip(';')};",
            ],
        )
    )
    return Counterexample(
        tables,
        ResultData(list(c.a.columns), [[cell(v) for v in r] for r in a.rows], only_in(a.rows, b.rows, c.fold)),
        ResultData(list(c.b.columns), [[cell(v) for v in r] for r in b.rows], only_in(b.rows, a.rows, c.fold)),
        found.engines,
        found.found_by,
        found.order_only,
        found.on_tie,
        script,
    )


def _columns_read(c: _Check) -> set[tuple[str, str]]:
    out = set()
    for q in (c.a, c.b):
        for select in q.qualified.find_all(exp.Select):
            for column in select.find_all(exp.Column):
                origin = _origin(column, select, c.schema)
                if origin:
                    out.add(origin)
    return out


def cell(v: Any) -> Any:
    """A value as JSON can carry it."""
    if isinstance(v, Decimal):
        with localcontext(prec=400):
            return format(v.normalize(), "f")
    if isinstance(v, dt.datetime):
        return v.isoformat(sep=" ")
    if isinstance(v, (dt.date, dt.time)):
        return v.isoformat()
    if v is None or isinstance(v, (bool, int, float, str)):
        return v
    return str(v)


__all__ = ["STORAGE", "EngineError", "InvalidInput", "Options", "check"]

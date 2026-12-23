"""Asking the solver one question: is there a small database on which these queries differ?

If the answer is "no", the queries match on *every* database up to that size. If it is "yes", the
solver hands over a database, which still has to convince a real engine before anyone hears of it.
"""

from __future__ import annotations

import datetime as dt
import re
import time
from collections.abc import Iterable, Iterator, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from enum import Enum
from math import ceil
from typing import Any

import z3
from sqlglot import exp

from .data import DEFAULT_TODAY, Database
from .errors import BudgetExceeded, Unsupported
from .parse import Query
from .schema import Schema
from .symbolic.answers import Incomparable, returned
from .symbolic.arithmetic import definitions
from .symbolic.calendar import Calendar
from .symbolic.choice import Choice, Fixed, Follow, Free
from .symbolic.compare import bags_differ, loose, order_differs
from .symbolic.database import SymbolicDatabase
from .symbolic.interpreter import Interpreter
from .symbolic.logic import Bool, and_, any_, is_const, not_, or_
from .symbolic.relation import Relation
from .symbolic.strings import NeedLiteral, Strings
from .symbolic.value import noting, remembering

Rows = Sequence[tuple[Any, ...]]

MAX_RESULT_ROWS = 1_200
#: Ways of breaking the original's ties to try before giving up on a proof that covers ties.
MAX_WAYS = 30


class Answer(Enum):
    SAME = "same"
    DIFFERENT = "different"
    UNKNOWN = "unknown"


@dataclass
class Encoding:
    """Both queries, evaluated on the same symbolic database."""

    db: SymbolicDatabase
    a: Relation
    b: Relation
    runs: tuple[Interpreter, Interpreter]
    differ: Bool
    #: What the comparisons depend on beyond the values, such as how text is sorted. Belongs in the report.
    notes: set[str] = field(default_factory=set)

    @property
    def errors(self) -> tuple[Bool, Bool]:
        return any_(c for _, c in self.runs[0].errors), any_(c for _, c in self.runs[1].errors)

    @property
    def ties(self) -> Bool:
        return any_(t for r in self.runs for t in r.ties)

    @property
    def nonlinear(self) -> list[Any]:
        return [*self.runs[0].nonlinear, *self.runs[1].nonlinear]

    @property
    def abstracted(self) -> set[str]:
        return self.runs[0].abstracted | self.runs[1].abstracted


@dataclass
class Open:
    """The question once ties are in play: can the rewrite answer in a way the original could not?

    See ``symbolic/choice.py`` for what that means and why it is the right question.
    """

    #: Each query, breaking its ties in any way at all.
    a: Relation
    b: Relation
    ways_a: Choice
    ways_b: Choice
    #: Every evaluation involved, for its errors and approximations.
    runs: list[Interpreter]
    #: For each way of breaking the original's ties tried so far: where its answer still differs.
    misses: list[Bool] = field(default_factory=list)

    @property
    def failing(self) -> Bool:
        return any_(c for r in self.runs for _, c in r.errors)


@dataclass
class Outcome:
    answer: Answer
    database: Database | None = None
    seconds: float = 0.0


@dataclass
class Prover:
    schema: Schema
    a: Query
    b: Query
    deadline: float
    #: Text constants to know about besides those in the queries and the schema.
    words: frozenset[str] = frozenset()
    window: Window = field(init=False)
    literals: set[str] = field(init=False)
    given: frozenset[str] = field(init=False)
    #: Bounds at which the answer was the same only once everything known was spelled out. See ``_spell_out``.
    spelled_out: set[int] = field(default_factory=set)
    _encodings: dict[int, Encoding] = field(default_factory=dict)
    _opens: dict[int, Open] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.literals = {*self.a.literals, *self.b.literals, *self.schema.literals, *self.words}
        self.given = frozenset(self.literals)
        self.window = years_covered([self.a, self.b], self.literals)

    def encode(self, bound: int) -> Encoding:
        if bound in self._encodings:
            return self._encodings[bound]
        for _ in range(60):
            try:
                with remembering():
                    e = self._encode(bound)
            except NeedLiteral as missing:
                self.literals.add(missing.text)
                continue
            self._encodings[bound] = e
            return e
        raise Unsupported("too many computed strings")

    def _encode(self, bound: int) -> Encoding:
        strings = Strings(self.literals, self.given, self.a.dialect.ignores_case)
        calendar = Calendar(self.window.first, self.window.last, self.window.reach)
        db = SymbolicDatabase(self.schema, self.a.dialect, strings, calendar, bound, self.window.clock)
        runs = (db.interpreter(self.deadline), db.interpreter(self.deadline))
        notes: set[str] = set()
        with noting(notes):
            a = runs[0].run(self.a.qualified)
            b = runs[1].run(self.b.qualified)
        if len(a.names) != len(b.names):
            raise Unsupported("results with different numbers of columns")
        if len(a.rows) + len(b.rows) > MAX_RESULT_ROWS:
            raise BudgetExceeded("The results have too many possible rows to compare.")
        return Encoding(db, a, b, runs, bags_differ(a, b, runs[0].check_budget), notes)

    def open(self, bound: int) -> Open:
        """Both queries again, this time free to break ties as they like."""
        if bound in self._opens:
            return self._opens[bound]
        for _ in range(60):
            e = self.encode(bound)
            try:
                with remembering():
                    o = self._open(e)
            except NeedLiteral as missing:
                self.literals.add(missing.text)
                del self._encodings[bound]
                continue
            self._opens[bound] = o
            return o
        raise Unsupported("too many computed strings")

    def _open(self, e: Encoding) -> Open:
        results, ways, runs = [], [], []
        for name, query, run, fixed in (("original", self.a, e.runs[0], e.a), ("rewrite", self.b, e.runs[1], e.b)):
            if any_(run.ties) is not False:
                run = e.db.interpreter(self.deadline, Free(name))
                fixed = run.run(query.qualified)
            results.append(fixed)
            ways.append(run.choice)
            runs.append(run)
        o = Open(results[0], results[1], ways[0], ways[1], runs)
        # The first guess is that the original breaks ties the way the rewrite does. It is nearly
        # always right when the two queries really are the same.
        if o.a is e.a:
            o.misses.append(bags_differ(o.a, o.b, runs[0].check_budget))
        else:
            self._try(e, o, Follow(o.ways_b))
        return o

    def _try(self, e: Encoding, o: Open, way: Choice) -> None:
        run = e.db.interpreter(self.deadline, way)
        a = run.run(self.a.qualified)
        o.runs.append(run)
        o.misses.append(bags_differ(a, o.b, run.check_budget))

    # ---------------------------------------------------------------- solving

    def remaining(self) -> float:
        return self.deadline - time.monotonic()

    def solver(self, e: Encoding, *extra: Bool) -> z3.Solver:
        s = z3.Solver()
        for c in e.db.assertions():
            s.add(c)
        for c in extra:
            if c is not True:
                s.add(z3.BoolVal(False) if c is False else c)
        return s

    def ask(self, s: z3.Solver, *assumptions: Any, limit: float | None = None) -> z3.CheckSatResult:
        left = self.remaining() if limit is None else min(limit, self.remaining())
        if left <= 0.01:
            return z3.unknown
        s.set("timeout", int(left * 1000))
        return s.check(*assumptions)

    def differ_at(self, bound: int, *extra: Bool, exact: bool = False, limit: float | None = None) -> Outcome:
        """Can the results differ with at most ``bound`` rows per table?

        Databases on which either query would stop with an error are left out here; whether one
        query fails where the other does not is a separate question (``new_failures``).
        """
        return self._differ(bound, not_(or_(*self.encode(bound).errors)), *extra, exact=exact, limit=limit)

    def differ_despite_errors(self, bound: int, limit: float) -> Outcome:
        """The same with those databases included. A database that skips the failing part may well show it."""
        e = self.encode(bound)
        return self._differ(bound, or_(*e.errors), not_(e.ties), limit=limit)

    def _differ(self, bound: int, *extra: Bool, exact: bool = False, limit: float | None = None) -> Outcome:
        e = self.encode(bound)
        started = time.monotonic()
        for neat in self._attempts(e, exact):
            s = self.solver(e, e.differ, *extra)
            if exact:
                self._spell_out(s, e, list(e.runs), neat)
            r = self.ask(s, limit=limit)
            if r != z3.unsat:
                break
        took = time.monotonic() - started
        if r == z3.unsat:
            if exact:
                self.spelled_out.add(bound)
            return Outcome(Answer.SAME, seconds=took)
        if r == z3.sat:
            return Outcome(Answer.DIFFERENT, e.db.decode(s.model()), took)
        return Outcome(Answer.UNKNOWN, seconds=took)

    def refines_at(self, bound: int, *extra: Bool, exact: bool = False) -> Outcome:
        """With ties included, can the rewrite give an answer that the original never could?

        That needs a database, and a way for the rewrite to break its ties, that *no* way of
        breaking the original's ties can match. "No way" is settled by trial and error. Ask with
        the ways tried so far; if the solver finds a gap, look for a way that fills it and add that
        one for every database at once. A few ways are usually enough.
        """
        started = time.monotonic()
        e, o = self.encode(bound), self.open(bound)

        def done(answer: Answer, model: z3.ModelRef | None = None) -> Outcome:
            took = time.monotonic() - started
            return Outcome(answer, e.db.decode(model) if model is not None else None, took)

        neat = self._attempts(e, exact)
        for _ in range(MAX_WAYS):
            s = self.solver(e, *self.refute(bound), *extra)
            if exact:
                self._spell_out(s, e, o.runs, neat[0])
            r = self.ask(s)
            if r == z3.unsat and len(neat) > 1:
                neat = neat[1:]
                continue
            if r != z3.sat:
                if exact and r == z3.unsat:
                    self.spelled_out.add(bound)
                return done(Answer.SAME if r == z3.unsat else Answer.UNKNOWN)
            model = s.model()
            answer, ranks = self._match(e, o, model, exact)
            if answer == z3.unsat:
                return done(Answer.DIFFERENT, model)
            if answer != z3.sat:
                return done(Answer.UNKNOWN)
            self._try(e, o, Fixed(ranks))
        return done(Answer.UNKNOWN)

    def _match(
        self, e: Encoding, o: Open, model: z3.ModelRef, exact: bool
    ) -> tuple[z3.CheckSatResult, list[list[int]]]:
        """On this one database, can the original be made to give the rewrite's answer?"""
        chosen = [r for _, order in o.ways_b.made for r in order.rank or [] if not is_const(r)]
        s = self.solver(e, *e.db.pinned(model), not_(o.failing), not_(bags_differ(o.a, o.b, o.runs[0].check_budget)))
        s.add(*(r == model.eval(r, model_completion=True) for r in chosen))
        if exact:
            self._spell_out(s, e, o.runs)
        answer = self.ask(s, limit=3.0)
        if answer != z3.sat:
            return answer, []
        found = s.model()
        return answer, [
            [found.eval(r, model_completion=True).as_long() for r in order.rank or []] for _, order in o.ways_a.made
        ]

    def refute(self, bound: int) -> list[Bool]:
        """What the solver must satisfy to show a difference, ties included."""
        e = self.encode(bound)
        if e.ties is False:
            return [not_(or_(*e.errors)), e.differ]
        o = self.open(bound)
        return [not_(or_(*e.errors, o.failing)), *o.misses]

    @staticmethod
    def _spell_out(s: z3.Solver, e: Encoding, runs: list[Interpreter], neat: bool = False) -> None:
        """What products and rounding give exactly, and what the columns' types can hold.

        Both are true of every database. They are kept back because most proofs do without, and are faster for it.
        With ``neat``, numbers that no type rules out are left out as well, so the answer "same" means nothing.
        """
        rules = [d for r in runs for d in definitions(r.nonlinear)] + e.db.typed() + (e.db.neat() if neat else [])
        s.add(*(z3.BoolVal(False) if x is False else x for x in rules if x is not True))

    @staticmethod
    def _attempts(e: Encoding, exact: bool) -> list[bool]:
        """Look for a readable example first, where that is a restriction. Only then for any at all."""
        return [True, False] if exact and e.db.neat() else [False]

    def decide(self, bound: int, *extra: Bool, exact: bool = False) -> Outcome:
        """The whole question at one bound: first where nothing ties, then where something does."""
        e = self.encode(bound)
        outcome = self.differ_at(bound, not_(e.ties), *extra, exact=exact)
        if outcome.answer is not Answer.SAME or not self.can_tie(bound):
            return outcome
        return self.refines_at(bound, *extra, exact=exact)

    def telling(self, bound: int, seconds: float) -> Iterator[Database]:
        """Databases on which, between them, every condition in the two queries holds at least once.

        Random data never meets ``price - 500 = 23456``, and a test that no row passes tests nothing. If the model
        of SQL is wrong about what happens behind such a condition, this is how a real engine gets to say so.
        """
        e = self.encode(bound)
        goals = [any_(holds) for r in e.runs for holds in r.branches.values()]
        for r in e.runs:
            goals += [any_(c for why, c in r.errors if why == reason) for reason in {why for why, _ in r.errors}]
        goals += [any_(row.present for row in result.rows) for result in (e.a, e.b)]
        full = and_(*(row.present for r in e.db.tables.values() for row in r.rows))
        until = time.monotonic() + seconds
        self.deadline = max(self.deadline, until)
        s = self.solver(e, *e.db.typed())
        open_ = [g for g in goals if not is_const(g)]
        while open_ and time.monotonic() < until:
            goal = open_.pop(0)
            s.push()
            s.add(goal)
            r = self.ask(s, *([] if is_const(full) else [full]), limit=min(0.3, until - time.monotonic()))
            if r != z3.sat:
                r = self.ask(s, limit=min(0.3, until - time.monotonic()))
            if r == z3.sat:
                model = s.model()
                open_ = [g for g in open_ if not z3.is_true(model.eval(g, model_completion=True))]
                yield e.db.decode(model)
            s.pop()

    def admits(self, bound: int, db: Database, answers: Sequence[Rows] = (), slack: float = 1e-6) -> bool:
        """Is this database really among those that the proof at this bound talks about?

        A proof says "no database satisfies the assumptions and makes the queries differ". If the
        assumptions rule out a perfectly good database, that sentence is true and worthless. So the
        assumptions are tried on databases on which both queries are known to run. With ``answers``, what a
        real engine returned for the first query, and for the second, has to be possible as well.
        """
        e = self.encode(bound)
        self.deadline = max(self.deadline, time.monotonic() + 2.0)
        texts = {x for _, _, _, x in db.cells() if isinstance(x, str)}
        texts |= {x for rows in answers for row in rows for x in row if isinstance(x, str)}
        codes = e.db.strings.placed(texts)
        s = self.solver(e, *e.db.pinned_to(db, codes), not_(or_(*e.errors)))
        if e.ties is False and not (e.notes & {"order of joined texts", "ties in joined texts"}):
            with suppress(Incomparable):
                for result, rows in zip((e.a, e.b), answers, strict=False):
                    for c in returned(result, rows, lambda x: codes[e.db.strings.fold(x)], slack):
                        s.add(c)
                s.add(*definitions(e.nonlinear))
        if bound in self.spelled_out:
            self._spell_out(s, e, self.open(bound).runs if bound in self._opens else list(e.runs))
        return bool(self.ask(s, limit=2.0) != z3.unsat)

    def order_differs_at(self, bound: int, exact: bool = False) -> Outcome:
        """With equal bags, can the two ORDER BYs still put different rows in the same place?"""
        e = self.encode(bound)
        if e.a.order is None or e.b.order is None:
            return Outcome(Answer.SAME)
        started = time.monotonic()
        wrong, loose = order_differs(e.a, e.b)
        s = self.solver(e, not_(or_(*e.errors)), not_(e.ties), not_(loose), wrong)
        if exact:
            self._spell_out(s, e, list(e.runs))
        r = self.ask(s)
        took = time.monotonic() - started
        if r == z3.sat:
            return Outcome(Answer.DIFFERENT, e.db.decode(s.model()), took)
        return Outcome(Answer.SAME if r == z3.unsat else Answer.UNKNOWN, seconds=took)

    def can_tie(self, bound: int, only_rewrite: bool = False) -> bool:
        """Could there be a database where SQL itself leaves the answer open?"""
        e = self.encode(bound)
        ties = any_(e.runs[1].ties) if only_rewrite else e.ties
        if ties is False:
            return False
        s = self.solver(e, not_(or_(*e.errors)), ties)
        return bool(self.ask(s, limit=2.0) != z3.unsat)

    def loses_order(self, bound: int) -> bool:
        """Is there a result that the original puts in one definite order and the rewrite does not?"""
        e = self.encode(bound)
        if e.a.order is None or e.b.order is None:
            return False
        s = self.solver(e, not_(or_(*e.errors)), not_(e.ties), loose(e.b), not_(loose(e.a)))
        return bool(self.ask(s, limit=2.0) == z3.sat)

    def new_failures(self, bound: int) -> list[tuple[str, str, bool]]:
        """Ways in which one query can stop with an error where the other runs: (which, why, for certain).

        Not for certain means that only the left side of an AND or OR prevents it. No engine has to look at
        that side first.
        """
        e = self.encode(bound)
        a, b = e.runs
        out: list[tuple[str, str, bool]] = []
        for name, mine, other in (("a", a, b), ("b", b, a)):
            for certain, found, others in ((True, mine.errors, other.errors), (False, mine.risks, other.risks)):
                known = {reason for which, reason, _ in out if which == name}
                for reason in dict.fromkeys(r for r, _ in found if r not in known):
                    hit = any_(c for r, c in found if r == reason)
                    alike = any_(c for r, c in others if certain or r == reason)
                    if and_(hit, not_(alike)) is False:
                        continue
                    if self.ask(self.solver(e, hit, not_(alike), *e.db.typed()), limit=2.0) == z3.sat:
                        out.append((name, reason, certain))
        return out

    def smtlib(self, bound: int) -> str:
        """The exact question asked, in the standard solver format, so another solver can check it."""
        e = self.encode(bound)
        needs_more = self.decide(bound).answer is not Answer.SAME
        s = self.solver(e, *self.refute(bound))
        if needs_more:
            self._spell_out(s, e, self.open(bound).runs if bound in self._opens else list(e.runs))
        return (
            f"; Tupleproof proof obligation: at most {bound} rows per table.\n"
            "; 'unsat' means no such database makes the two queries differ.\n" + s.to_smt2()
        )


@dataclass(frozen=True)
class Window:
    """The years a proof covers when a query takes dates apart, and how far computed dates may leave them."""

    first: int
    last: int
    reach: int
    #: Do the queries ask what day it is?
    clock: bool

    def covers(self, db: Database) -> bool:
        dates = [c for _, _, _, c in db.cells() if isinstance(c, dt.date)]
        return all(self.first <= d.year <= self.last for d in (*dates, *([db.today] if self.clock else [])))


#: More years make the proof cover more, and cost the solver twelve facts each for every date.
MAX_YEARS = 40
_YEARS_IN = {"YEAR": 1.0, "QUARTER": 0.25, "MONTH": 1 / 12, "WEEK": 7 / 365, "DAY": 1 / 365}


def years_covered(queries: list[Query], literals: Iterable[str]) -> Window:
    """The years that the queries mention, one more on each side, and as many as their intervals add up to."""
    years = {int(s.strip()[:4]) for s in literals if re.match(r"\s*(19[5-9]\d|20\d\d|2100)(-|$)", s)}
    moved, clock = 0.0, False
    for q in queries:
        for node in q.qualified.walk():
            if isinstance(node, (exp.Year, exp.Extract)) and _asks_for_year(node):
                years |= _compared_with(node)
            elif isinstance(node, (exp.CurrentDate, exp.CurrentTimestamp, exp.CurrentDatetime, exp.Localtimestamp)):
                years.add(DEFAULT_TODAY.year)
                clock = True
            elif isinstance(node, exp.Interval) or node.args.get("unit") is not None:
                moved += _length_in_years(node)
    low, high = (min(years) - 1, max(years) + 1) if years else (DEFAULT_TODAY.year - 3, DEFAULT_TODAY.year)
    reach = min(ceil(moved), MAX_YEARS)
    low, high = max(low - reach, 2), min(high + reach, 9_990)
    return Window(max(low, high - MAX_YEARS - 1), high, max(reach, 1), clock)


def _asks_for_year(node: exp.Expression) -> bool:
    return isinstance(node, exp.Year) or node.name.upper() == "YEAR"


def _compared_with(part: exp.Expression) -> set[int]:
    """The years in ``EXTRACT(YEAR FROM day) = 2019`` or ``YEAR(day) IN (2018, 2019)``."""
    test = part.find_ancestor(exp.Predicate)
    numbers = [] if test is None else [n.name for n in test.find_all(exp.Literal) if not n.is_string]
    return {int(n) for n in numbers if n.isdigit() and 1950 <= int(n) <= 2100}


def _length_in_years(node: exp.Expression) -> float:
    """How far an interval can move a date. ``INTERVAL '18 years'`` and ``INTERVAL 18 YEAR`` are both read."""
    unit = node.args.get("unit")
    amount = node.this if isinstance(node, exp.Interval) else node.expression
    if not isinstance(amount, exp.Literal):
        return 0.0
    number, _, word = amount.name.strip().partition(" ")
    name = (unit.name if unit is not None else word).upper().rstrip("S")
    return abs(int(number)) * _YEARS_IN.get(name, 0.0) if re.fullmatch(r"-?\d{1,4}", number) else 0.0

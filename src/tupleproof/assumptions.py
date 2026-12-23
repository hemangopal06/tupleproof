"""What would have to be true for the rewrite to be safe?

"These differ" is only half useful. Often the rewrite is wrong in theory and fine in practice,
because a column that *could* be NULL never is. This module finds the smallest set of such
properties that makes the two queries provably equal.

The method is an unsat core. Each candidate property is attached to a switch. With every switch
on, the solver is asked for a difference. If it says there is none, it also reports which switches
its reasoning used, and removing the unnecessary ones leaves a minimal answer: turn off any one of
them and a counterexample comes back.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from dataclasses import dataclass, replace
from itertools import combinations

import z3
from sqlglot import exp

from .data import ident, idents
from .errors import BudgetExceeded, Unsupported
from .prover import Answer, Prover
from .report import Assumption, Fix
from .schema import Schema
from .symbolic.arithmetic import definitions
from .symbolic.logic import Bool, all_, any_, implies
from .symbolic.strings import NeedLiteral

MAX_CANDIDATES = 40


@dataclass(frozen=True)
class Candidate:
    kind: str  # "not_null" | "unique" | "reference" | "not_empty", or a declared "type", "key" or "check"
    table: str
    columns: tuple[str, ...]
    parent: str = ""
    parent_columns: tuple[str, ...] = ()

    @property
    def cost(self) -> int:
        """Preference order: properties people already enforce come first."""
        order = ("type", "not_null", "key", "unique", "check", "reference", "not_empty")
        return 10 * order.index(self.kind) + len(self.columns)

    def implies(self, other: Candidate) -> bool:
        if self == other:
            return True
        same_table = self.kind == "unique" and self.table == other.table
        if same_table and other.kind == "not_null":
            return other.columns[0] in self.columns
        return same_table and other.kind == "unique" and set(self.columns) < set(other.columns)


def find_fixes(prover: Prover, bound: int, sizes: Sequence[int] = (), limit: int = 3) -> list[Fix]:
    """Up to ``limit`` minimal, provably sufficient sets of assumptions, simplest first.

    They are found with ``bound`` rows per table and then tried at the larger ``sizes``.
    """
    e = prover.encode(bound)
    candidates = list(_candidates(prover))[:MAX_CANDIDATES]
    if not candidates:
        return []
    switches = {c: z3.Bool(f"assume:{k}") for k, c in enumerate(candidates)}
    rules: list[Bool] = [implies(switches[c], all_(_meaning(prover, bound, c))) for c in candidates]
    s = prover.solver(e, *prover.refute(bound), *rules)
    found: list[tuple[Candidate, ...]] = []
    banned: list[set[Candidate]] = [set()]
    while banned and len(found) < limit and prover.remaining() > 0.2:
        out = banned.pop(0)
        core = _minimal(prover, s, [c for c in candidates if c not in out], switches)
        if core == ():
            return []  # the solver sees no difference to fix, so its advice on this one is worth nothing
        if core is None or core in found or not _possible(prover, bound, core):
            continue
        found.append(core)
        # A different answer must do without at least one member of this one, and without anything
        # that quietly implies it: "never repeated or NULL" is no alternative to "never NULL".
        banned += [out | {x for x in candidates if x.implies(c)} for c in core]
    fixes = []
    for core in found:
        reached = _confirm(prover, bound, sizes, core)
        if reached:
            fixes.append(Fix([describe(prover.schema, c) for c in core], reached))
    return fixes


def needed_constraints(proven: Prover, bound: int, deadline: float) -> list[str] | None:
    """The smallest set of the schema's own constraints that the proof cannot do without.

    The same question as ``find_fixes``, asked about rules that are already there. Every declared
    constraint gets a switch, and the solver says which ones it needs. Drop one of those from the
    database and the rewrite may stop being safe. None if time ran out before there was an answer.

    Two rows per table are quick to ask about, and often settle it. But a constraint can matter only
    from three rows on, so the answer has to hold at the full bound as well.
    """
    schema, exact = proven.schema, bool(proven.spelled_out)
    unread = proven.encode(bound).db.unread
    declared = [c for c in _declared(schema, exact) if c.kind != "check" or (c.table, int(c.columns[0])) not in unread]
    bare = Schema.of(
        replace(t, columns=tuple(replace(c, nullable=True) for c in t.columns), keys=(), foreign_keys=(), checks=())
        for t in schema.tables.values()
    )
    prover = Prover(bare, proven.a, proven.b, deadline, frozenset(proven.literals))

    def ask(size: int, rules: list[Bool]) -> z3.Solver:
        e = prover.encode(size)
        question = prover.refute(size)
        runs = prover.open(size).runs if e.ties is not False else e.runs
        more = [d for r in runs for d in definitions(r.nonlinear)] if exact else []
        return prover.solver(e, *question, *rules, *more)

    try:
        for size in dict.fromkeys((min(bound, 2), bound)):
            switches = {c: z3.Bool(f"rule:{k}") for k, c in enumerate(declared)}
            rules = [implies(switches[c], all_(_meaning(prover, size, c, schema))) for c in declared]
            core = _minimal(prover, ask(size, rules), declared, switches)
            if core is None:
                return None
            if size == bound:
                return [_declared_as(schema, c) for c in core]
            # Do these constraints alone still prove it, with more rows?
            s = ask(bound, [all_(_meaning(prover, bound, c, schema)) for c in core])
            if prover.ask(s, limit=max(prover.remaining() / 2, 0.1)) == z3.unsat:
                return [_declared_as(schema, c) for c in core]
    except (Unsupported, BudgetExceeded, NeedLiteral):
        pass
    return None


def _declared(schema: Schema, types: bool) -> Iterator[Candidate]:
    for t in schema.tables.values():
        yield from (Candidate("type", t.name, (c.name,)) for c in t.columns if types and c.fits)
        yield from (Candidate("not_null", t.name, (c.name,)) for c in t.columns if not c.nullable)
        yield from (Candidate("key", t.name, k) for k in t.keys)
        yield from (Candidate("reference", t.name, f.columns, f.ref_table, f.ref_columns) for f in t.foreign_keys)
        yield from (Candidate("check", t.name, (str(k),)) for k in range(len(t.checks)))


def _declared_as(schema: Schema, c: Candidate) -> str:
    if c.kind == "check":
        return f"every row of {c.table} passes CHECK ({schema[c.table].checks[int(c.columns[0])].unnest().sql()})"
    what = f"{c.table}.{c.columns[0]}" if len(c.columns) == 1 else f"({', '.join(c.columns)}) in {c.table}"
    if c.kind == "reference":
        return f"{what} refers to {c.parent}"
    if c.kind == "type":
        return f"{what} {schema[c.table].column(c.columns[0]).fits}"
    return f"{what} is {'never NULL' if c.kind == 'not_null' else 'unique'}"


def every_constraint(schema: Schema, types: bool = False) -> list[str]:
    return [_declared_as(schema, c) for c in _declared(schema, types)]


def _minimal(
    prover: Prover, s: z3.Solver, pool: list[Candidate], switches: dict[Candidate, z3.BoolRef]
) -> tuple[Candidate, ...] | None:
    if prover.ask(s, *(switches[c] for c in pool), limit=3.0) != z3.unsat:
        return None
    named = {switches[c].get_id(): c for c in pool}
    core = [named[x.get_id()] for x in s.unsat_core()]
    # The core is sufficient but may hold spares. Try to drop the costliest first.
    for c in sorted(core, key=lambda c: -c.cost):
        rest = [x for x in core if x != c]
        if prover.ask(s, *(switches[x] for x in rest), limit=1.5) == z3.unsat:
            core = rest
    return tuple(sorted(core, key=lambda c: (c.cost, c.table, c.columns)))


def _possible(prover: Prover, bound: int, core: tuple[Candidate, ...]) -> bool:
    """Reject assumptions that only work by making the result empty."""
    e = prover.encode(bound)
    some_row = any_(r.present for r in e.a.rows)
    s = prover.solver(e, some_row, *(all_(_meaning(prover, bound, c)) for c in core))
    return bool(prover.ask(s, limit=1.0) == z3.sat)


def _confirm(prover: Prover, bound: int, sizes: Sequence[int], core: tuple[Candidate, ...]) -> int:
    """The largest bound at which the assumptions are proven sufficient, or 0."""
    reached = 0
    for k in (*range(1, bound + 1), *(n for n in sizes if n > bound)):
        if k > bound and prover.remaining() < 0.5:
            break
        rules = [all_(_meaning(prover, k, c)) for c in core]
        answer = prover.decide(k, *rules).answer
        if answer is Answer.DIFFERENT:
            return 0
        if answer is Answer.UNKNOWN:
            break
        reached = k
    return reached if reached >= bound else 0


def _meaning(prover: Prover, bound: int, c: Candidate, declared: Schema | None = None) -> list[Bool]:
    db = prover.encode(bound).db
    if c.kind == "type":
        return db.fits(c.table, c.columns[0])
    if c.kind == "key":
        return db.unique(c.table, c.columns)
    if c.kind == "check" and declared is not None:
        return db.holds(c.table, declared[c.table].checks[int(c.columns[0])])
    if c.kind == "not_null":
        return db.not_null(c.table, c.columns[0])
    if c.kind == "unique":
        return db.unique(c.table, c.columns) + [
            # A key with NULLs in it identifies nothing, so ask for real values too.
            r
            for name in c.columns
            for r in db.not_null(c.table, name)
        ]
    if c.kind == "reference":
        return db.contained(c.table, c.columns, c.parent, c.parent_columns)
    return db.not_empty(c.table)


def _candidates(prover: Prover) -> Iterator[Candidate]:
    """Properties worth trying, drawn from how the two queries use their columns."""
    schema = prover.schema
    seen: set[Candidate] = set()
    used: dict[tuple[str, str], None] = {}
    joins: dict[tuple[str, str, str, str], None] = {}
    combos: dict[tuple[str, tuple[str, ...]], None] = {}
    for q in (prover.a, prover.b):
        for select in q.qualified.find_all(exp.Select):
            sources = _sources(select, schema)
            for c in select.find_all(exp.Column):
                if c.table in sources:
                    used[sources[c.table], c.name] = None
            for x in select.find_all(exp.EQ):
                a, b = _origin(x.left, select, schema), _origin(x.right, select, schema)
                if a and b and a[0] != b[0]:
                    joins[*a, *b] = None
            for x in select.find_all(exp.In):
                sub = x.args.get("query")
                inner = sub.this if isinstance(sub, exp.Subquery) else None
                if isinstance(inner, exp.Select) and len(inner.selects) == 1:
                    a = _origin(x.this, select, schema)
                    b = _origin(inner.selects[0].unalias(), inner, schema)
                    if a and b and a[0] != b[0]:
                        joins[*a, *b] = None
            for w in select.find_all(exp.Window):
                order = w.args.get("order")
                parts = list(w.args.get("partition_by") or [])
                parts += [o.this for o in (order.expressions if order else [])]
                _combine(parts, select, schema, combos)
            if select.args.get("distinct") or isinstance(select.parent, exp.Union):
                _combine([e.unalias() for e in select.selects], select, schema, combos)  # free of repeats already?
            for clause in ("order", "group"):
                node = select.args.get(clause)
                if node is not None:
                    _combine(
                        [o.this if isinstance(o, exp.Ordered) else o for o in node.expressions], select, schema, combos
                    )

    def offer(c: Candidate) -> Iterator[Candidate]:
        if c not in seen:
            seen.add(c)
            yield c

    for table, name in used:
        if schema[table].column(name).nullable:
            yield from offer(Candidate("not_null", table, (name,)))
    for a_table, a_col, b_table, b_col in joins:
        for t, n in ((a_table, a_col), (b_table, b_col)):
            combos.setdefault((t, (n,)))
        yield from offer(Candidate("reference", a_table, (a_col,), b_table, (b_col,)))
        yield from offer(Candidate("reference", b_table, (b_col,), a_table, (a_col,)))
    for table, names in combos:
        keys = [set(k) for k in schema[table].keys]
        if not any(k <= set(names) for k in keys):
            yield from offer(Candidate("unique", table, names))
    for table in schema.tables:
        yield from offer(Candidate("not_empty", table, ()))


def _combine(
    parts: list[exp.Expression],
    select: exp.Select,
    schema: Schema,
    combos: dict[tuple[str, tuple[str, ...]], None],
) -> None:
    by_table: dict[str, list[str]] = {}
    for p in parts:
        for c in p.find_all(exp.Column):
            origin = _origin(c, select, schema)
            if origin and origin[1] not in by_table.setdefault(origin[0], []):
                by_table[origin[0]].append(origin[1])
    for table, names in by_table.items():
        for size in range(1, min(len(names), 3) + 1):
            for some in combinations(names, size):
                combos.setdefault((table, some))


def _sources(select: exp.Select, schema: Schema) -> dict[str, str]:
    """Alias to table, for the stored tables this SELECT reads directly."""
    items = [select.args["from_"].this] if select.args.get("from_") else []
    items += [j.this for j in select.args.get("joins") or []]
    return {t.alias_or_name: t.name for t in items if isinstance(t, exp.Table) and t.name in schema.tables}


def _origin(node: exp.Expression, select: exp.Select, schema: Schema) -> tuple[str, str] | None:
    """The stored column behind an expression, following subqueries and outer queries."""
    while isinstance(node, (exp.Paren, exp.Alias)):
        node = node.this
    if not isinstance(node, exp.Column):
        return None
    scope: exp.Expression | None = select
    while scope is not None:
        if isinstance(scope, exp.Select):
            sources = _sources(scope, schema)
            if node.table in sources:
                name = node.name
                return (sources[node.table], name) if name in schema[sources[node.table]].names else None
            items = [scope.args["from_"].this] if scope.args.get("from_") else []
            items += [j.this for j in scope.args.get("joins") or []]
            for item in items:
                if item.alias_or_name != node.table:
                    continue
                inner = item.this if isinstance(item, exp.Subquery) else _cte(item)
                if isinstance(inner, exp.Select):
                    for e in inner.selects:
                        if e.alias_or_name == node.name:
                            return _origin(e, inner, schema)
                return None
        scope = scope.parent
    return None


def _cte(item: exp.Expression) -> exp.Expression | None:
    node = item.parent
    while node is not None:
        with_ = node.args.get("with_")
        for c in with_.expressions if with_ else []:
            if c.alias == item.name:
                return c.this
        node = node.parent
    return None


def describe(schema: Schema, c: Candidate) -> Assumption:
    """The assumption as a sentence, as DDL, as a dbt test, and as a query that looks for breaches."""
    table, columns = ident(c.table), idents(c.columns)
    first = c.columns[0] if c.columns else ""
    named = f"{c.table}.{first}" if len(c.columns) == 1 else f"({', '.join(c.columns)}) in {c.table}"
    if c.kind == "not_null":
        sentence = f"{named} is never NULL"
        ddl = f"ALTER TABLE {table} ALTER COLUMN {columns} SET NOT NULL;"
        dbt = _dbt(c.table, first, "not_null")
        probe = f"SELECT COUNT(*) FROM {table} WHERE {columns} IS NULL"
    elif c.kind == "unique":
        single = len(c.columns) == 1
        may_be_null = [ident(n) for n in c.columns if schema[c.table].column(n).nullable]
        if may_be_null:
            sentence = f"{named} is never repeated or NULL" if single else f"{named} never repeats or holds a NULL"
        else:
            sentence = f"{named} is never repeated" if single else f"{named} never repeats"
        rule = ident(f"{c.table}_{'_'.join(c.columns)}_key")
        ddl = f"ALTER TABLE {table} ADD CONSTRAINT {rule} UNIQUE ({columns});"
        ddl += "".join(f" ALTER TABLE {table} ALTER COLUMN {n} SET NOT NULL;" for n in may_be_null)
        tests = ("unique", "not_null") if may_be_null else ("unique",)
        dbt = _dbt(c.table, first, *tests) if single else _dbt_combination(c.table, c.columns)
        repeats = (
            f"SELECT COALESCE(SUM(n - 1), 0) FROM (SELECT COUNT(*) AS n FROM {table} GROUP BY {columns} "
            "HAVING COUNT(*) > 1) d"
        )
        nulls = " OR ".join(f"{n} IS NULL" for n in may_be_null)
        probe = f"SELECT (SELECT COUNT(*) FROM {table} WHERE {nulls}) + ({repeats})" if may_be_null else repeats
    elif c.kind == "reference":
        parent, key = ident(c.parent), ident(c.parent_columns[0])
        sentence = f"every {named} exists in {c.parent}.{c.parent_columns[0]}"
        ddl = f"ALTER TABLE {table} ADD FOREIGN KEY ({columns}) REFERENCES {parent} ({key});"
        target = f"relationships:\n              to: ref('{c.parent}')\n              field: {c.parent_columns[0]}"
        dbt = _dbt(c.table, first, target)
        probe = (
            f"SELECT COUNT(*) FROM {table} c WHERE c.{columns} IS NOT NULL AND NOT EXISTS "
            f"(SELECT 1 FROM {parent} p WHERE p.{key} = c.{columns})"
        )
    else:
        sentence = f"{c.table} is never empty"
        ddl = f"-- {c.table} must hold at least one row; no constraint can enforce this"
        dbt = (
            f"version: 2\nmodels:\n  - name: {c.table}\n    tests:\n"
            f"      - dbt_utils.at_least_one:\n          column_name: {schema[c.table].names[0]}\n"
        )
        probe = f"SELECT CASE WHEN EXISTS (SELECT 1 FROM {table}) THEN 0 ELSE 1 END"
    return Assumption(c.kind, c.table, list(c.columns), sentence, ddl, dbt, probe)


def _dbt(table: str, column: str, *tests: str) -> str:
    listed = "".join(f"          - {t}\n" for t in tests)
    return f"version: 2\nmodels:\n  - name: {table}\n    columns:\n      - name: {column}\n        tests:\n{listed}"


def _dbt_combination(table: str, columns: tuple[str, ...]) -> str:
    listed = "".join(f"            - {c}\n" for c in columns)
    return (
        f"version: 2\nmodels:\n  - name: {table}\n    tests:\n"
        f"      - dbt_utils.unique_combination_of_columns:\n          combination_of_columns:\n{listed}"
    )


__all__ = ["Candidate", "describe", "every_constraint", "find_fixes", "needed_constraints"]

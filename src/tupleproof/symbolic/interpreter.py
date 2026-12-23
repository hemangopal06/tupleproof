"""Runs a query on symbolic tables, clause by clause, in SQL's logical order.

    FROM -> WHERE -> GROUP BY -> HAVING -> window functions -> SELECT -> DISTINCT -> ORDER BY/LIMIT

Each step maps a list of possible rows to a list of possible rows. A WHERE does not remove a row;
it adds a condition to the row's ``present`` flag. A join of an n-row and an m-row table has
n * m possible rows, each present when both sides are and the condition holds. By the end, the
list describes the query's answer on every database of this size at once.

Three things are collected on the side, because they qualify what a proof means:

* ``errors``: conditions under which a real engine would stop with an error,
* ``ties``: conditions under which SQL leaves the answer open, such as LIMIT 1 between equal rows,
* ``facts``: truths about helper symbols (months, string functions) the solver must be told.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from dataclasses import replace
from typing import Any, TypeVar

import z3
from sqlglot import exp

from ..dialects import Dialect
from ..errors import BudgetExceeded, InvalidInput, Unsupported
from ..schema import Schema
from .blackbox import BlackBoxes, NotConcrete
from .calendar import Calendar
from .choice import Choice, Reason, StorageOrder, Tied
from .logic import Bool, Num, all_, and_, any_, count, is_const, le, lt, not_, or_
from .relation import (
    ColumnIndex,
    Context,
    Group,
    GroupInput,
    Peers,
    Relation,
    Row,
    SortKey,
    absent,
    align,
    column_key,
    is_query,
)
from .strings import Strings
from .value import (
    NULL,
    NUMERIC,
    TIMES,
    UNKNOWN,
    T,
    Truth,
    V,
    alike,
    boolean,
    choose,
    convert,
    default_of,
    equals,
    fingerprint,
    fingerprints,
    places,
    putting_in_order,
    same,
    tuple_same,
    unify,
)

R = TypeVar("R")
Handler = Callable[["Interpreter", Any, Context], "V | Truth"]
HANDLERS: dict[type[exp.Expression], tuple[Handler, frozenset[str]]] = {}

#: Parser annotations with no effect on meaning. ``negate`` is applied for every handler at once.
_HARMLESS = frozenset({"this", "expression", "expressions", "negate", "big_int", "typed", "safe", "binary", "over"})

MAX_ROWS = 2_500


def handles(*types: type[exp.Expression], args: str = "") -> Callable[[Handler], Handler]:
    """Register a function as the meaning of one or more kinds of SQL expression.

    ``args`` names every modifier the function takes into account. A modifier it does not name
    makes the expression unsupported instead of being quietly ignored: the parser records things
    like the NOT in ``IS NOT NULL`` as a flag, and a prover that overlooks a flag proves nonsense.
    """

    def register(fn: Handler) -> Handler:
        for t in types:
            HANDLERS[t] = (fn, _HARMLESS | set(args.split()))
        return fn

    return register


def only(node: exp.Expression, allowed: frozenset[str] | set[str]) -> None:
    """Refuse a node carrying a modifier that the caller does not know about."""
    for name, value in node.args.items():
        if name not in allowed and value not in (None, False, [], ""):
            # A bare flag has a name of the parser's making, which would tell nobody anything.
            option = "" if value is True else f" with {name.strip('_').replace('_', ' ').upper()}"
            raise Unsupported(f"{_called(node)}{option}")


def _called(node: exp.Expression) -> str:
    """What the author of the query calls this."""
    if isinstance(node, exp.WithinGroup):
        return f"{_called(node.this)} ... WITHIN GROUP"
    names = {exp.AtTimeZone: "AT TIME ZONE", exp.SimilarTo: "SIMILAR TO"}
    return names.get(type(node)) or (node.sql_name() if isinstance(node, exp.Func) else node.key.upper())


class Interpreter:
    """Evaluates one query. Make a new one per query so errors and ties are not mixed up."""

    def __init__(
        self,
        tables: dict[str, Relation],
        schema: Schema,
        dialect: Dialect,
        strings: Strings,
        calendar: Calendar,
        facts: list[Bool],
        now: Num,
        deadline: float | None = None,
        choice: Choice | None = None,
        boxes: BlackBoxes | None = None,
        clock: Num = 0,
        types_only: bool = False,
    ) -> None:
        self.tables = tables
        self.schema = schema
        self.dialect = dialect
        self.strings = strings
        self.calendar = calendar
        self.facts = facts
        #: Today as a day number, and the time of day in microseconds.
        self.now, self.clock = now, clock
        self.deadline = deadline
        #: Settles what SQL leaves open, such as which of two tied rows LIMIT 1 returns.
        self.choice = choice or StorageOrder()
        #: Shared by both queries of a pair. None when running on known values, where none may be used.
        self.boxes = boxes
        #: Only the types matter, so what a black box returns may be anything.
        self.types_only = types_only
        self.errors: list[tuple[str, Bool]] = []
        #: Errors that only the left side of an AND or OR holds off. Engines work from left to right, and
        #: SQL does not promise that they do.
        self.risks: list[tuple[str, Bool]] = []
        self.ties: list[Bool] = []
        #: For each WHERE, ON, CASE and so on, when it holds. The tests ask the solver for data that makes it hold.
        self.branches: dict[int, list[Bool]] = {}
        #: Products and quotients of two unknowns, kept abstract until a counterexample needs them.
        self.nonlinear: list[tuple[str, Any, Any, Any]] = []
        self.abstracted: set[str] = set()
        #: Upper bounds of counts, keyed by Z3 id. Dividing by a small count stays linear.
        self.small: dict[int, int] = {}
        self._averages: set[int] = set()
        self._keep: list[Any] = []
        self._ctes: list[dict[str, Relation]] = []
        self._uncorrelated: dict[int, Relation] = {}
        self._shallowest = 1 << 30
        self._path: Bool = True
        self._promised: Bool = True
        self._vetted: set[int] = set()

    # ---------------------------------------------------------------- queries

    def run(self, query: exp.Expression) -> Relation:
        return self.query(query, None)

    def query(self, node: exp.Expression, outer: Context | None) -> Relation:
        self.check_budget()
        if isinstance(node, exp.Subquery):
            only(node, _SUBQUERY)
            inner = self._with_ctes(node, outer, lambda: self.query(node.this, outer))
            if any(node.args.get(k) for k in ("limit", "offset", "order")):
                contexts = [self._output_context(inner, r, outer) for r in inner.rows]
                return self._order_and_limit(node, inner, contexts)
            return inner
        if isinstance(node, exp.Select):
            only(node, _SELECT)
            return self._with_ctes(node, outer, lambda: self._select(node, outer))
        if isinstance(node, exp.SetOperation):
            only(node, _SET_OPERATION)
            return self._with_ctes(node, outer, lambda: self._set_operation(node, outer))
        if isinstance(node, exp.Values):
            return self._values(node, outer)
        raise Unsupported("this kind of query", node.key.upper())

    def subquery(self, node: exp.Expression, ctx: Context) -> Relation:
        """A subquery inside an expression, evaluated once if it ignores the outer row."""
        key = id(node)
        if key in self._uncorrelated:
            return self._uncorrelated[key]
        saved, self._shallowest = self._shallowest, 1 << 30
        result = self.query(node, ctx)
        if self._shallowest > ctx.depth:
            self._uncorrelated[key] = result
        self._shallowest = min(saved, self._shallowest)
        return result

    def check_budget(self) -> None:
        if self.deadline is not None and time.monotonic() > self.deadline:
            raise BudgetExceeded("Out of time while building the formula.")

    def _with_ctes(self, node: exp.Expression, outer: Context | None, body: Callable[[], Relation]) -> Relation:
        with_ = node.args.get("with_")
        if with_ is None:
            return body()
        if with_.args.get("recursive") and any(_mentions_itself(c) for c in with_.expressions):
            raise Unsupported("a recursive WITH query")
        self._ctes.append({})
        try:
            for cte in with_.expressions:
                relation = self.query(cte.this, outer)
                names = [c.name for c in cte.args["alias"].columns] or relation.names
                self._ctes[-1][cte.alias] = Relation(tuple(names), relation.rows, relation.distinct)
            return body()
        finally:
            self._ctes.pop()

    def _select(self, s: exp.Select, outer: Context | None) -> Relation:
        index, rows = self._from(s, outer)
        contexts = [self._context(index, r, outer) for r in rows]

        if where := s.args.get("where"):
            for c in contexts:
                c.live = self.passes(where.this, c)
            left = [c for c in contexts if c.live is not False]
            contexts = left or [self._context(index, absent(r), outer) for r in rows[:1]]

        group = s.args.get("group")
        grouped = group is not None or any(_aggregates(s))
        if grouped:
            contexts = self._group(s, group, contexts, index, outer)
        if having := s.args.get("having"):
            if not grouped:
                raise Unsupported("HAVING without GROUP BY or an aggregate")
            for c in contexts:
                c.live = self.passes(having.this, c)

        peers = Peers([(c.live, c) for c in contexts])
        for i, c in enumerate(contexts):
            c.peers, c.position = peers, i
        if qualify := s.args.get("qualify"):
            kept = [self.passes(qualify.this, c) for c in contexts]
            for c, live in zip(contexts, kept, strict=True):
                c.live = live

        names = tuple(e.alias_or_name for e in s.expressions)
        out: list[Row] = []
        for c in contexts:
            cells = tuple(self.carried_out(self.value(e, c)) for e in s.expressions)
            c.aliases = dict(zip(names, cells, strict=False))
            out.append(Row(c.live, cells))
        # A lone aggregate always returns one row, and grouping by every output keeps rows unique.
        unique = grouped and group is None
        relation = Relation(names, out, distinct=unique or self._groups_are_output(s, group))

        distinct = s.args.get("distinct")
        if distinct is not None:
            if on := distinct.args.get("on"):
                relation = self._distinct_on(s, on, relation, contexts)
            else:
                _sorts_by_outputs(s)
                relation, kept_rows = self._distinct(relation)
                contexts = [contexts[i] for i in kept_rows]
        return self._order_and_limit(s, relation, contexts)

    def _values(self, node: exp.Values, outer: Context | None) -> Relation:
        ctx = Context({}, (), outer, depth=(outer.depth + 1) if outer else 0)
        listed = [t.expressions if isinstance(t, exp.Tuple) else [t] for t in node.expressions]
        columns = [
            alike([self.carried_out(self.value(e, ctx)) for e in column], self.dialect.decimals_widen)
            for column in zip(*listed, strict=True)
        ]
        rows = [Row(True, cells) for cells in zip(*columns, strict=True)]
        alias = node.args.get("alias")
        named = [c.name for c in alias.columns] if alias else []
        width = len(rows[0].cells) if rows else 0
        names = named or [f"col{i}" for i in range(width)]
        return Relation(tuple(names), rows)

    def _set_operation(self, node: exp.SetOperation, outer: Context | None) -> Relation:
        a, b = self.query(node.left, outer), self.query(node.right, outer)
        if len(a.names) != len(b.names):
            raise Unsupported("a set operation over different numbers of columns")
        if self.dialect.booleans_are_no_numbers:
            for column in zip(*(r.cells for r in (*a.rows, *b.rows)), strict=True):
                kinds = {v.type for v in column}
                if T.BOOL in kinds and kinds & {*NUMERIC}:
                    raise InvalidInput(f"{self.dialect.label} does not put booleans and numbers into one column.")
        a, b = align(a, b, self.dialect.decimals_widen)
        distinct = node.args.get("distinct", True)
        if isinstance(node, exp.Union):
            result = Relation(a.names, a.rows + b.rows)
            if distinct:
                result, _ = self._distinct(result)
        else:
            result = self._difference(a, b, distinct, keep=isinstance(node, exp.Intersect))
        contexts = [self._output_context(result, r, outer) for r in result.rows]
        return self._order_and_limit(node, result, contexts)

    def _difference(self, a: Relation, b: Relation, distinct: bool, keep: bool) -> Relation:
        """INTERSECT (keep) and EXCEPT (not keep)."""
        if distinct:
            a, _ = self._distinct(a)
            rows = []
            for r in a.rows:
                found = any_(and_(o.present, tuple_same(r.cells, o.cells)) for o in b.rows)
                rows.append(Row(and_(r.present, found if keep else not_(found)), r.cells))
            return Relation(a.names, _alive(rows), distinct=True)
        # ALL counts copies: the n-th copy on the left pairs with the n-th copy on the right.
        rows = []
        for i, r in enumerate(a.rows):
            nth = count(and_(o.present, tuple_same(r.cells, o.cells)) for o in a.rows[: i + 1])
            copies = count(and_(o.present, tuple_same(r.cells, o.cells)) for o in b.rows)
            paired = le(nth, copies)
            rows.append(Row(and_(r.present, paired if keep else not_(paired)), r.cells))
        return Relation(a.names, _alive(rows))

    # ------------------------------------------------------------------- FROM

    def _from(self, s: exp.Select, outer: Context | None) -> tuple[ColumnIndex, list[Row]]:
        source = s.args.get("from_")
        if source is None:
            return {}, [Row(True, ())]
        joins = s.args.get("joins") or []
        index: ColumnIndex = {}
        commas = [k for k, j in enumerate(joins) if _is_comma(j)]
        if commas and any(j.side in ("RIGHT", "FULL") for j in joins[commas[0] :]):
            return self._comma_separated(source.this, joins, outer)
        rows = self._source(source.this, index, outer).rows
        for join in joins:
            index, rows = self._join(index, rows, join, outer)
        return index, rows

    def _comma_separated(
        self, first: exp.Expression, joins: list[exp.Join], outer: Context | None
    ) -> tuple[ColumnIndex, list[Row]]:
        """``FROM a, b RIGHT JOIN c ON ...``: JOIN binds tighter than the comma, so ``b`` meets ``c`` first.

        For inner and left joins the order makes no difference. For these it does: rows of ``c`` without
        a match are still multiplied by ``a``, and disappear when ``a`` is empty.
        """
        groups: list[tuple[exp.Expression, list[exp.Join]]] = [(first, [])]
        for join in joins:
            if _is_comma(join):
                groups.append((join.this, []))
            else:
                groups[-1][1].append(join)
        index: ColumnIndex = {}
        rows = [Row(True, ())]
        for source, mine in groups:
            if isinstance(source, exp.Lateral):
                raise Unsupported("LATERAL after a comma next to a RIGHT or FULL JOIN")
            inside: ColumnIndex = {}
            right = self._source(source, inside, outer).rows
            for join in mine:
                inside, right = self._join(inside, right, join, outer)
            if len(rows) * len(right) > MAX_ROWS:
                raise BudgetExceeded("The joins produce too many row combinations.")
            base = len(index)
            for key, k in inside.items():
                if key in index:
                    raise Unsupported("two FROM items with the same name", key[0])
                index[key] = base + k
            rows = _alive([Row(and_(a.present, b.present), a.cells + b.cells) for a in rows for b in right])
        return index, rows

    def _source(self, node: exp.Expression, index: ColumnIndex, outer: Context | None) -> Relation:
        """Evaluate one FROM item and add its columns to ``index``."""
        inner = _parenthesised(node)
        if inner is not None:
            return self._joined(inner, index, outer)
        if isinstance(node, exp.Table):
            only(node, {"this", "alias", "db", "catalog"})
            relation = self._table(node.name)
        elif isinstance(node, exp.Values) or is_query(node):
            relation = self.query(node, outer)
        else:
            raise Unsupported("this FROM item", node.key.upper())
        alias = node.alias_or_name
        names: list[str] | tuple[str, ...] = relation.names
        table_alias = node.args.get("alias")
        if isinstance(table_alias, exp.TableAlias) and table_alias.columns:
            renamed = [c.name for c in table_alias.columns]
            names = [*renamed, *relation.names[len(renamed) :]]
        base = len(index)
        for i, name in enumerate(names):
            if (alias, name) in index:
                raise Unsupported("two FROM items with the same name", alias)
            index[alias, name] = base + i
        return relation

    def _joined(self, node: exp.Expression, index: ColumnIndex, outer: Context | None) -> Relation:
        """``a LEFT JOIN (b JOIN c ON ...)``: joined first, with ``b`` and ``c`` still visible outside."""
        first = node.copy()
        first.set("joins", None)
        inside: ColumnIndex = {}
        rows = self._source(first, inside, outer).rows
        for join in node.args.get("joins") or []:
            inside, rows = self._join(inside, rows, join, outer)
        base = len(index)
        for (alias, name), k in inside.items():
            if (alias, name) in index:
                raise Unsupported("two FROM items with the same name", alias)
            index[alias, name] = base + k
        return Relation(tuple(name for _, name in inside), rows)

    def _table(self, name: str) -> Relation:
        for scope in reversed(self._ctes):
            if name in scope:
                return scope[name]
        return self.tables[name]

    def _join(
        self, index: ColumnIndex, left: list[Row], join: exp.Join, outer: Context | None
    ) -> tuple[ColumnIndex, list[Row]]:
        only(join, {"this", "on", "side", "kind"})
        if isinstance(join.this, exp.Lateral):
            return self._lateral(index, left, join, outer)
        side, kind = (join.side or "").upper(), (join.kind or "").upper()
        if kind not in ("", "INNER", "OUTER", "CROSS", "SEMI", "ANTI") or side not in ("", "LEFT", "RIGHT", "FULL"):
            raise Unsupported(f"a {side} {kind} join")
        width = len(index)
        merged = dict(index)
        right = self._source(join.this, merged, outer)
        if len(left) * len(right.rows) > MAX_ROWS:
            raise BudgetExceeded("The joins produce too many row combinations.")
        on = join.args.get("on")
        rows: list[Row] = []
        matched_left: list[list[Bool]] = [[] for _ in left]
        matched_right: list[list[Bool]] = [[] for _ in right.rows]
        for i, a in enumerate(left):
            self.check_budget()
            for j, b in enumerate(right.rows):
                both = and_(a.present, b.present)
                if both is False:
                    continue
                cells = a.cells + b.cells
                if on is not None:
                    both = self.passes(on, self._context(merged, Row(both, cells), outer))
                    if both is False:
                        continue
                rows.append(Row(both, cells))
                matched_left[i].append(both)
                matched_right[j].append(both)
        if kind in ("SEMI", "ANTI"):
            kept = [
                Row(any_(m) if kind == "SEMI" else and_(a.present, not_(any_(m))), a.cells)
                for a, m in zip(left, matched_left, strict=True)
            ]
            return index, _alive(kept)
        if side in ("LEFT", "FULL"):
            blank = absent(right.rows[0]).cells if right.rows else (NULL,) * len(right.names)
            for a, m in zip(left, matched_left, strict=True):
                rows.append(Row(and_(a.present, not_(any_(m))), a.cells + blank))
        if side in ("RIGHT", "FULL"):
            blank = absent(left[0]).cells if left else (NULL,) * width
            for b, m in zip(right.rows, matched_right, strict=True):
                rows.append(Row(and_(b.present, not_(any_(m))), blank + b.cells))
        if not rows and left and right.rows:
            rows = [Row(False, left[0].cells + right.rows[0].cells)]
        return merged, _alive(rows)

    def _lateral(
        self, index: ColumnIndex, left: list[Row], join: exp.Join, outer: Context | None
    ) -> tuple[ColumnIndex, list[Row]]:
        """JOIN LATERAL: the right side is a query that runs once per left row and can see it."""
        node = join.this
        only(node, {"this", "alias"})
        side = (join.side or "").upper()
        if side not in ("", "LEFT") or not isinstance(node.this, exp.Subquery):
            raise Unsupported("this kind of LATERAL join")
        alias = node.args["alias"]
        merged, base = dict(index), len(index)
        rows: list[Row] = []
        on = join.args.get("on")
        for a in left:
            relation = self.query(node.this, self._context(index, a, outer))
            names = [c.name for c in alias.columns] or list(relation.names)
            for i, name in enumerate(names):
                merged[alias.name, name] = base + i
            matched = []
            for b in relation.rows:
                both = and_(a.present, b.present)
                cells = a.cells + b.cells
                if on is not None and both is not False:
                    both = self.passes(on, self._context(merged, Row(both, cells), outer))
                matched.append(both)
                rows.append(Row(both, cells))
            if side == "LEFT":
                blank = absent(relation.rows[0]).cells if relation.rows else (NULL,) * len(relation.names)
                rows.append(Row(and_(a.present, not_(any_(matched))), a.cells + blank))
            if len(rows) > MAX_ROWS:
                raise BudgetExceeded("The joins produce too many row combinations.")
        return merged, _alive(rows)

    def _context(self, index: ColumnIndex, row: Row, outer: Context | None) -> Context:
        depth = outer.depth + 1 if outer else 0
        return Context(index, row.cells, outer, row.present, depth=depth)

    def _output_context(self, r: Relation, row: Row, outer: Context | None) -> Context:
        c = self._context({}, row, outer)
        c.aliases = dict(zip(r.names, row.cells, strict=True))
        return c

    # --------------------------------------------------------------- grouping

    def _group(
        self,
        s: exp.Select,
        group: exp.Group | None,
        rows: list[Context],
        index: ColumnIndex,
        outer: Context | None,
    ) -> list[Context]:
        source = GroupInput(rows)
        if self.dialect.name == "sqlite":
            source.led_by_extreme = any(isinstance(a, (exp.Min, exp.Max)) for a in _aggregates(s))
        depth = outer.depth + 1 if outer else 0
        if group is None:
            source.groups.append([c.live for c in rows])
            whole = Group(source, source.groups[0], {}, {}, set(), None)
            return [Context(index, (), outer, True, whole, depth=depth)]
        only(group, {"expressions", "all", "rollup"})
        keys, sets = _grouping_sets(group)
        if group.args.get("all"):
            keys = [e.unalias() for e in s.expressions if not any(_aggregates_of(e))]
        if sets is not None and self.dialect.loose_group_by:
            raise Unsupported("ROLLUP in this dialect")
        values = [[self.value(k, c) for k in keys] for c in rows]
        determined = self._determined(s, keys) if sets is None else set()
        positions = _positions(s, keys)
        kinds = [next((v[n].type for v in values), T.NULL) for n in range(len(keys))]

        def make(shown: list[V], members: list[Bool], twins: list[Context] | None, rolled: list[int]) -> Group:
            source.groups.append(members)
            columns = {column_key(k): shown[n] for n, k in enumerate(keys) if isinstance(k, exp.Column)}
            nodes = {node: shown[n] for node, n in positions.items()}
            return Group(source, members, nodes, columns, determined, twins, keys, [keys[n] for n in rolled])

        out: list[Context] = []
        for active in sets if sets is not None else [tuple(range(len(keys)))]:
            rolled = [n for n in range(len(keys)) if n not in active]
            blank = {n: V(kinds[n], True, default_of(kinds[n])) for n in rolled}
            if not active and sets is not None:
                # The grand total is a row of its own, even when there is nothing to total.
                g = make([blank[n] for n in range(len(keys))], [c.live for c in rows], None, rolled)
                out.append(Context(index, (), outer, True, g, depth=depth))
                continue
            # Rows whose keys are the same term are always in the same group: treat them as one.
            classes: dict[tuple[object, ...], list[int]] = {}
            for i in range(len(rows)):
                classes.setdefault(fingerprints([values[i][n] for n in active]), []).append(i)
            alike = list(classes.values())
            alive = [any_(rows[i].live for i in c) for c in alike]
            parts = [[values[c[0]][n] for n in active] for c in alike]
            for x, mine in enumerate(alike):
                equal = [True if x == y else tuple_same(parts[x], parts[y]) for y in range(len(alike))]
                first = and_(alive[x], not_(any_(and_(alive[y], equal[y]) for y in range(x))))
                if first is False and (out or x < len(alike) - 1):
                    continue  # unless it is the last chance to say what types the result has
                members: list[Bool] = [False] * len(rows)
                for y, other in enumerate(alike):
                    for i in other:
                        members[i] = and_(rows[i].live, equal[y])
                shown = [blank[n] if n in blank else values[mine[0]][n] for n in range(len(keys))]
                twins = [rows[i] for i in mine]
                made = make(shown, members, twins, rolled)
                out.append(Context(index, twins[0].cells, outer, first, made, depth=depth))
                self.check_budget()
        return out

    def _determined(self, s: exp.Select, keys: list[exp.Expression]) -> set[tuple[str, str]]:
        """Columns fixed by the grouping keys: if a table's key is fixed, so is its whole row."""
        fixed = {column_key(k) for k in keys if isinstance(k, exp.Column)}
        sources = []
        if source := s.args.get("from_"):
            sources.append((source.this, None))
        for j in s.args.get("joins") or []:
            sources.append((j.this, j))
        equalities: list[tuple[exp.Expression, exp.Expression]] = []
        if where := s.args.get("where"):
            equalities += _equalities(where.this)
        outer_sides = [j for _, j in sources if j is not None and j.side]
        if not outer_sides:
            for _, j in sources:
                if j is not None and j.args.get("on"):
                    equalities += _equalities(j.args["on"])
        keys_of: dict[str, tuple[tuple[str, ...], ...]] = {}
        names_of: dict[str, tuple[str, ...]] = {}
        for node, _ in sources:
            if (
                isinstance(node, exp.Table)
                and node.name in self.schema.tables
                and not any(node.name in c for c in self._ctes)
            ):
                t = self.schema.tables[node.name]
                usable = tuple(k for k in t.keys if all(not t.column(c).nullable for c in k))
                keys_of[node.alias_or_name] = usable
                names_of[node.alias_or_name] = t.names
        changed = True
        while changed:
            before = len(fixed)
            for a, b in equalities:
                for x, y in ((a, b), (b, a)):
                    if isinstance(x, exp.Column) and (
                        isinstance(y, exp.Literal) or (isinstance(y, exp.Column) and column_key(y) in fixed)
                    ):
                        fixed.add(column_key(x))
            for alias, candidates in keys_of.items():
                if any(all((alias, c) in fixed for c in k) for k in candidates):
                    fixed |= {(alias, c) for c in names_of[alias]}
            changed = len(fixed) != before
        return fixed

    @staticmethod
    def _groups_are_output(s: exp.Select, group: exp.Group | None) -> bool:
        if group is None or not group.expressions or _grouping_sets(group)[1] is not None:
            return False
        outputs = [e.unalias() for e in s.expressions]
        return all(k in outputs for k in group.expressions)

    # ------------------------------------------------- DISTINCT, ORDER, LIMIT

    def _distinct(self, r: Relation) -> tuple[Relation, list[int]]:
        """Remove duplicates. Also says which input row each output row came from."""
        if r.distinct:
            return r, list(range(len(r.rows)))
        classes: dict[tuple[object, ...], list[int]] = {}
        for i, row in enumerate(r.rows):
            classes.setdefault(fingerprints(row.cells), []).append(i)
        kept = [g[0] for g in classes.values()]
        alive = [any_(r.rows[i].present for i in g) for g in classes.values()]
        rows = []
        for x, i in enumerate(kept):
            self.check_budget()
            cells = r.rows[i].cells
            seen = any_(and_(alive[y], tuple_same(cells, r.rows[kept[y]].cells)) for y in range(x))
            rows.append(Row(and_(alive[x], not_(seen)), cells))
        return Relation(r.names, rows, distinct=True), kept

    def _distinct_on(self, s: exp.Select, on: exp.Expression, r: Relation, contexts: list[Context]) -> Relation:
        items = on.expressions if isinstance(on, exp.Tuple) else [on]
        groups = [[self.value(e, c) for e in items] for c in contexts]
        keys = self._sort_keys(s.args.get("order"), contexts)
        size = range(len(r.rows))
        rivals = [[i != j and and_(r.rows[j].present, tuple_same(groups[i], groups[j])) for j in size] for i in size]
        tied = [[i != j and _tied(keys[i], keys[j]) for j in size] for i in size]
        order = self.choice.order(
            len(r.rows),
            Reason("distinct", self._keys_text(s.args.get("order"))),
            lambda j, k: and_(r.rows[j].present, rivals[j][k], tied[j][k]),
            _first_of,
        )
        ahead = [
            [
                i != j and and_(rivals[i][j], or_(_before(keys[j], keys[i]), and_(tied[i][j], order.first(j, i))))
                for j in size
            ]
            for i in size
        ]
        order.place = lambda k: count(ahead[k])
        rows = []
        for i, a in enumerate(r.rows):
            for j in range(i):
                differ = not_(tuple_same(a.cells, r.rows[j].cells))
                self.ties.append(and_(a.present, rivals[i][j], tied[i][j], differ))
            rows.append(Row(and_(a.present, not_(any_(ahead[i]))), a.cells))
        return Relation(r.names, rows)

    def _sort_keys(self, order: exp.Order | None, contexts: list[Context]) -> list[list[SortKey]]:
        if order is None:
            return [[] for _ in contexts]
        keys: list[list[SortKey]] = []
        for c in contexts:
            row = []
            for o in order.expressions:
                node = o
                if isinstance(o, exp.Ordered):
                    only(o, {"this", "desc", "nulls_first"})
                    node = o.this
                row.append(SortKey(self.value(node, c), bool(o.args.get("desc")), self._nulls_first(o)))
            keys.append(row)
        return keys

    def _nulls_first(self, o: exp.Expression) -> bool:
        explicit = o.args.get("nulls_first")
        if explicit is not None:
            return bool(explicit)
        if self.dialect.nulls_always_last:
            return False
        return bool(o.args.get("desc")) == self.dialect.nulls_are_large

    def _order_and_limit(self, node: exp.Expression, r: Relation, contexts: list[Context]) -> Relation:
        order, limit, offset = (node.args.get(k) for k in ("order", "limit", "offset"))
        if order is None and limit is None and offset is None:
            return r
        keys = self._sort_keys(order, contexts)
        if limit is None and offset is None:
            return Relation(r.names, r.rows, r.distinct, keys)
        skip = self._row_count(offset.expression) if offset is not None else 0
        take = None
        if limit is not None:
            if isinstance(limit, exp.Fetch):
                if (options := limit.args.get("limit_options")) and (
                    options.args.get("percent") or options.args.get("with_ties")
                ):
                    raise Unsupported("FETCH ... PERCENT or WITH TIES")
                take = self._row_count(limit.args["count"])
            else:
                only(limit, {"expression"})
                take = self._row_count(limit.expression)
        if offset is not None:
            only(offset, {"expression"})
        n = len(r.rows)
        if n * n > 4 * MAX_ROWS:
            raise BudgetExceeded("LIMIT over too many possible rows.")
        size = range(n)
        present = [x.present for x in r.rows]
        tied = [[i != j and _tied(keys[i], keys[j]) for j in size] for i in size]
        sooner = [[i != j and and_(present[j], _before(keys[j], keys[i])) for j in size] for i in size]

        def parts(group: list[int]) -> list[int]:
            """How the two cuts divide a run of tied rows. Order within a part changes nothing."""
            start = sum(1 for j in size if sooner[group[0]][j] is True)
            before = min(max(skip - start, 0), len(group))
            end = len(group) if take is None else min(max(skip + take - start, before), len(group))
            return [before, end - before, len(group) - end]

        reason = Reason("limit", self._keys_text(order))
        chosen = self.choice.order(n, reason, lambda j, k: and_(present[j], present[k], tied[j][k]), parts)
        rows = []
        kept: list[Bool] = []
        ahead: list[Num] = []
        for i, a in enumerate(r.rows):
            ahead.append(
                count(or_(sooner[i][j], and_(present[j], tied[i][j], chosen.first(j, i))) for j in size if j != i)
            )
            inside = and_(le(skip, ahead[i]), True if take is None else lt(ahead[i], skip + take))
            kept.append(and_(a.present, inside))
            rows.append(Row(kept[i], a.cells))
        chosen.place = ahead.__getitem__
        for i, a in enumerate(r.rows):
            for j, b in enumerate(r.rows):
                if i != j:
                    # A tie matters only when it straddles the cut and the two rows differ.
                    differ = not_(tuple_same(a.cells, b.cells))
                    self.ties.append(and_(kept[i], b.present, not_(kept[j]), tied[i][j], differ))
        return Relation(r.names, rows, r.distinct, keys)

    @staticmethod
    def _row_count(node: exp.Expression) -> int:
        if isinstance(node, exp.Literal) and not node.is_string and node.name.isdigit():
            return int(node.name)
        raise Unsupported("LIMIT or OFFSET that is not a plain number")

    # ------------------------------------------------------------ expressions

    def value(self, node: exp.Expression, ctx: Context) -> V:
        try:
            out = self._evaluate(node, ctx)
        except Unsupported:
            if self.types_only:  # the other parts of the query still have something to tell
                return NULL
            raise
        if isinstance(out, Truth):
            return boolean(out)
        if out.type is T.TIME and self.dialect.name == "mysql" and not isinstance(_inside(node), _PASSED_ON):
            node.meta["by_letter"] = out.scale  # for the translation to DuckDB; see engines/duck.py
            return replace(out, by_letter=True)
        if out.type in TIMES and self.dialect.keeps_stored_types and not out.by_letter:
            return replace(out, by_letter=True)
        return out

    def carried_out(self, v: V) -> V:
        """A value that leaves its query.

        A quoted one is text from then on, and no database guesses what it was meant to be. A time that MySQL has
        computed is one again if MySQL stores the rows in between, and whether it does is its own choice.
        """
        if v.lit is not None:
            return replace(v, by_letter=True)
        if v.type is T.TIME and v.by_letter and self.dialect.name == "mysql":
            return replace(v, by_letter=None)
        return v

    def truth(self, node: exp.Expression, ctx: Context) -> Truth:
        try:
            out = self._evaluate(node, ctx)
        except Unsupported:
            if self.types_only:
                return UNKNOWN
            raise
        return out if isinstance(out, Truth) else out.truth()

    def passes(self, node: exp.Expression, ctx: Context) -> Bool:
        """Is this row there, and does it meet the condition?"""
        holds = and_(ctx.live, self.truth(node, ctx).t)
        self.branch(node, ctx, holds)
        return holds

    def branch(self, node: exp.Expression, ctx: Context, holds: Bool) -> None:
        if self.boxes is not None:
            self.branches.setdefault(id(node), []).append(and_(ctx.live, self._path, holds))

    def _evaluate(self, node: exp.Expression, ctx: Context) -> V | Truth:
        if ctx.group is not None and id(node) in ctx.group.key_nodes:
            self._shallowest = min(self._shallowest, ctx.depth)
            return ctx.group.key_nodes[id(node)]
        for t in type(node).__mro__:
            if t in HANDLERS:
                handler, allowed = HANDLERS[t]
                break
        else:
            raise Unsupported(_called(node))
        if id(node) not in self._vetted and not is_query(node):
            only(node, allowed)
            self._vetted.add(id(node))
        out = handler(self, node, ctx)
        if node.args.get("negate"):
            return ~(out if isinstance(out, Truth) else out.truth())
        return out

    def column(self, node: exp.Column, ctx: Context) -> V:
        key = column_key(node)
        here: Context | None = ctx
        while here is not None:
            found = self._lookup(key, here)
            if found is not None:
                self._shallowest = min(self._shallowest, here.depth)
                return found
            here = here.outer
        raise Unsupported("a column that could not be traced to its table", node.sql())

    def _lookup(self, key: tuple[str, str], ctx: Context) -> V | None:
        table, name = key
        if not table:
            if ctx.aliases is not None and name in ctx.aliases:
                return ctx.aliases[name]
            # A column merged by NATURAL JOIN or USING: the first side that has a value.
            merged = [self._lookup(k, ctx) for k in ctx.index if k[1] == name]
            found = [v for v in merged if v is not None]
            return choose([(not_(v.null), v) for v in found[:-1]], found[-1]) if found else None
        if key not in ctx.index:
            return None
        g = ctx.group
        at = ctx.index[key]
        if g is None:
            return ctx.cells[at]
        if key in g.key_columns:
            return g.key_columns[key]
        if key in g.determined and g.twins is not None:
            return _pick([(c.live, c.cells[at]) for c in g.twins])
        if not self.dialect.loose_group_by:
            raise Unsupported("a column that is neither grouped nor aggregated", f"{table}.{name}")
        if g.source.led_by_extreme:
            raise Unsupported("a column that is neither grouped nor aggregated, next to MIN or MAX")
        # MySQL and SQLite pick some row's value. That is only well defined if all rows agree.
        options = [(m, c.cells[at]) for c, m in zip(g.source.contexts, g.members, strict=True)]
        if not options:
            return NULL
        mine = self.any_of(g.source, options, name)
        if g.twins is None:  # one group for the whole table, which may be empty
            mine = V(mine.type, or_(mine.null, not_(any_(g.members))), mine.val)
        for member, v in _by_term(options):
            self.ties.append(and_(ctx.live, member, not_(same(mine, v))))
        return mine

    def _keys_text(self, order: exp.Expression | None) -> str:
        """What the author sorts by, without direction or table names, for use in a sentence."""
        if order is None:
            return ""
        parts = []
        for o in order.expressions:
            key = (o.this if isinstance(o, exp.Ordered) else o).copy()
            for c in key.find_all(exp.Column):
                c.set("table", None)
            parts.append(key.sql(dialect=self.dialect.name))
        return " and ".join(parts)

    def any_of(self, source: GroupInput, options: list[tuple[Bool, V]], column: str) -> V:
        """The value from one member row of a group, given that there is one. SQL lets the engine choose."""
        if source.order is None:
            # With ROLLUP a row is in several groups at once, and each may pick a different one.
            overlap = any(sum(m is True for m in row) > 1 for row in zip(*source.groups, strict=True))
            source.order = self.choice.order(
                len(source.contexts), Reason("group", column), _together(source), None if overlap else _first_of
            )
        order = source.order
        if order.rank is None or len({fingerprint(v) for _, v in options}) == 1:
            return _pick(options)
        chosen = []
        for k, (member, v) in enumerate(options):
            sooner = any_(and_(m, order.first(j, k)) for j, (m, _) in enumerate(options) if j != k)
            chosen.append((and_(member, not_(sooner)), v))
        return _pick(chosen)

    def fail(self, reason: str, ctx: Context, when: Bool) -> None:
        """Note that a real engine would raise an error if this row is reached."""
        condition = and_(ctx.live, self._path, when)
        if condition is not False:
            self.errors.append((reason, condition))
        if self._path is not self._promised:
            self.risks.append((reason, and_(ctx.live, self._promised, when)))

    def know(self, out: V, *facts: Bool) -> None:
        """Facts about the result of a black box.

        They may describe the result, and must never narrow down the input: a fact that some input
        breaks removes every database with that input from the proof without a word. An always-NULL
        result is not an unknown but a placeholder, so nothing may be said about it.
        """
        if out.null is not True:
            self.facts += facts

    def guarded(self, condition: Bool, body: Callable[[], R], promised: bool = True) -> R:
        """Evaluate a branch that only runs when ``condition`` holds. CASE promises that, AND does not."""
        saved = self._path, self._promised
        self._path = and_(self._path, condition)
        if promised:
            self._promised = self._path if saved[0] is saved[1] else and_(self._promised, condition)
        try:
            return body()
        finally:
            self._path, self._promised = saved

    def note_small(self, x: Num, limit: int) -> Num:
        if not is_const(x):
            self.small[x.get_id()] = limit
            self._keep.append(x)
        return x

    def note_average(self, x: Num) -> None:
        if not is_const(x):
            self._averages.add(x.get_id())
            self._keep.append(x)

    def is_average(self, x: Num) -> bool:
        return x.get_id() in self._averages

    def quotient_scale(self, x: V) -> int | None:
        """How many decimal places ``x / y`` or an average of ``x`` is written with. MySQL adds four."""
        known = places(x) if self.dialect.name == "mysql" else None
        return known[0] + 4 if known else None

    def box(self, name: str, args: list[Any], sort: Any) -> Any:
        if self.boxes is None:
            raise NotConcrete(name)
        return self.boxes.call(name, args, sort)

    def function(self, name: str, args: list[V], result: T, label: str | None = None) -> V:
        """A function the prover treats as a black box: equal inputs give equal outputs.

        That is enough to prove a rewrite that leaves the call alone. A counterexample that
        depends on *what* the function returns is checked on a real engine before it is believed.
        """
        null = any_(a.null for a in args)
        if null is True:
            return V(result, True, default_of(result))
        self.abstracted.add(label or name.split(":")[0].split("/")[0].upper())
        if self.types_only:
            return V(result, null, self.strings.code("") if result is T.TEXT else default_of(result))
        if self.boxes is None:
            raise NotConcrete(name)
        sort = z3.BoolSort() if result is T.BOOL else z3.RealSort() if result is T.REAL else z3.IntSort()
        kinds = "".join(a.type.name[0] for a in args)
        val = self.box(f"{name}/{len(args)}{kinds}", [_term(a) for a in args], sort)
        if result is T.TEXT:
            self.facts.append(le(0, val))
        return V(result, null, val)


def _inside(node: exp.Expression) -> exp.Expression:
    while isinstance(node, (exp.Alias, exp.Paren)):
        node = node.this
    return node


#: These return a stored value as it is.
_PASSED_ON = (exp.Column, exp.Subquery)
_SELECT = frozenset(
    """
    expressions from_ joins where group having qualify windows distinct order limit offset with_ hint
    """.split()
)
_SUBQUERY = frozenset("this alias with_ order limit offset".split())
_SET_OPERATION = frozenset("this expression expressions distinct with_ order limit offset".split())


def _first_of(group: list[int]) -> list[int]:
    return [1, len(group) - 1]


def _together(source: GroupInput) -> Tied:
    return lambda j, k: any(g[j] is True and g[k] is True for g in source.groups)


def _by_term(options: list[tuple[Bool, V]]) -> list[tuple[Bool, V]]:
    """Merge options that hold the same term: any of them being chosen gives the same value."""
    merged: dict[object, tuple[list[Bool], V]] = {}
    for p, v in options:
        merged.setdefault(fingerprint(v), ([], v))[0].append(p)
    return [(any_(ps), v) for ps, v in merged.values()]


def _pick(options: list[tuple[Bool, V]]) -> V:
    """The value of the first option that is present, given that at least one is."""
    if len({fingerprint(v) for _, v in options}) == 1:
        return options[0][1]
    return choose(options[:-1], options[-1][1])


def _term(v: V) -> Any:
    from .logic import lift

    return lift(v.val, v.type is T.REAL)


def _before(a: list[SortKey], b: list[SortKey]) -> Bool:
    """Does the row with keys ``a`` sort strictly before the row with keys ``b``?"""
    earlier: Bool = False
    tied: Bool = True
    for x, y in zip(a, b, strict=True):
        earlier = or_(earlier, and_(tied, _key_before(x, y)))
        tied = and_(tied, same(x.value, y.value))
    return earlier


def _key_before(x: SortKey, y: SortKey) -> Bool:
    if x.value.type is T.NULL and y.value.type is T.NULL:
        return False
    putting_in_order(x.value, y.value)
    a, b = unify(x.value, y.value)
    if a.type is T.BOOL:
        a, b = convert(a, T.INT), convert(b, T.INT)
    ordered = lt(b.val, a.val) if x.descending else lt(a.val, b.val)
    values = and_(not_(a.null), not_(b.null), ordered)
    if x.nulls_first:
        return or_(values, and_(a.null, not_(b.null)))
    return or_(values, and_(not_(a.null), b.null))


def _tied(a: list[SortKey], b: list[SortKey]) -> Bool:
    return all_(same(x.value, y.value) for x, y in zip(a, b, strict=True))


def _parenthesised(node: exp.Expression) -> exp.Expression | None:
    """The joined tables inside ``(a JOIN b ON ...)``, or None if the node is anything else."""
    if isinstance(node, exp.Subquery) and isinstance(node.this, (exp.Table, exp.Subquery)) and not node.alias:
        only(node, {"this"})
        return node.this
    return None


def _is_comma(join: exp.Join) -> bool:
    return not any(join.args.get(k) for k in ("kind", "side", "on", "using", "method"))


def _alive(rows: list[Row]) -> list[Row]:
    """The rows that may be there. If none can be, one absent row stays, so the columns keep their types."""
    return [r for r in rows if r.present is not False] or [absent(r) for r in rows[:1]]


def _sorts_by_outputs(s: exp.Select) -> None:
    """SELECT DISTINCT can only be sorted by what it returns. Anything else has no single value any more."""
    outputs = [e.unalias() for e in s.expressions]

    def settled(n: exp.Expression) -> bool:
        if n in outputs or (isinstance(n, exp.Column) and not n.table):
            return True
        if isinstance(n, (exp.Column, exp.AggFunc, exp.Window)) or is_query(n):
            return False
        return all(map(settled, n.iter_expressions()))

    order = s.args.get("order")
    for o in order.expressions if order is not None else []:
        if not settled(o.this if isinstance(o, exp.Ordered) else o):
            raise Unsupported("SELECT DISTINCT sorted by something it does not return")


def _mentions_itself(cte: exp.CTE) -> bool:
    return any(t.name == cte.alias for t in cte.this.find_all(exp.Table))


def _positions(s: exp.Select, keys: list[exp.Expression]) -> dict[int, int]:
    """Where the grouping expressions reappear in SELECT, HAVING, QUALIFY and ORDER BY."""
    found: dict[int, int] = {}
    roots = list(s.expressions)
    roots += [s.args[k] for k in ("having", "qualify", "order") if s.args.get(k)]
    distinct = s.args.get("distinct")
    if distinct is not None and distinct.args.get("on"):
        roots.append(distinct.args["on"])

    def visit(node: exp.Expression) -> None:
        for n, k in enumerate(keys):
            if node == k:
                found[id(node)] = n
                return
        if isinstance(node, exp.AggFunc) and not isinstance(node.parent, exp.Window):
            return  # the argument of an aggregate belongs to the input rows, not the group
        for child in node.iter_expressions():
            if not is_query(child):
                visit(child)

    for root in roots:
        visit(root)
    return found


def _aggregates(s: exp.Select) -> Iterator[exp.Expression]:
    for e in s.expressions:
        yield from _aggregates_of(e)
    for k in ("having", "order", "qualify"):
        if s.args.get(k):
            yield from _aggregates_of(s.args[k])


def _aggregates_of(node: exp.Expression) -> Iterator[exp.Expression]:
    """Aggregates that belong to this query level, not to a subquery or a window."""
    if is_query(node):
        return
    if isinstance(node, exp.Window):
        inner = node.this
        while isinstance(inner, (exp.IgnoreNulls, exp.RespectNulls, exp.Filter)):
            inner = inner.this
        for child in inner.iter_expressions():
            yield from _aggregates_of(child)
        for part in node.args.get("partition_by") or []:
            yield from _aggregates_of(part)
        if node.args.get("order"):
            yield from _aggregates_of(node.args["order"])
        return
    if isinstance(node, exp.AggFunc):
        yield node
        return
    for child in node.iter_expressions():
        yield from _aggregates_of(child)


def _grouping_sets(
    group: exp.Group,
) -> tuple[list[exp.Expression], list[tuple[int, ...]] | None]:
    """The grouping expressions, and which of them each grouping set uses (None: all of them)."""
    keys: list[exp.Expression] = []

    def position(e: exp.Expression) -> int:
        if e not in keys:
            keys.append(e)
        return keys.index(e)

    def members(e: exp.Expression) -> tuple[int, ...]:
        if isinstance(e, (exp.Tuple, exp.Paren)):
            return tuple(position(x) for x in (e.expressions or [e.this]) if x is not None)
        return (position(e),)

    def expand(e: exp.Expression) -> list[tuple[int, ...]]:
        if isinstance(e, exp.Rollup):
            parts = [members(x) for x in e.expressions]
            return [sum(parts[:n], ()) for n in range(len(parts), -1, -1)]
        if isinstance(e, exp.Cube):
            parts = [members(x) for x in e.expressions]
            return [
                sum((p for k, p in enumerate(parts) if mask >> k & 1), ())
                for mask in range(2 ** len(parts) - 1, -1, -1)
            ]
        if isinstance(e, exp.GroupingSets):
            nested = (exp.Rollup, exp.Cube, exp.GroupingSets)
            return [s for x in e.expressions for s in (expand(x) if isinstance(x, nested) else [members(x)])]
        return [(position(e),)]

    plain = not any(isinstance(e, (exp.Rollup, exp.Cube, exp.GroupingSets)) for e in group.expressions)
    items = list(group.expressions)
    if group.args.get("rollup"):  # MySQL's GROUP BY ... WITH ROLLUP
        items, plain = [exp.Rollup(expressions=[e.copy() for e in items])], False
    if plain:
        return items, None
    sets: list[tuple[int, ...]] = [()]
    for e in items:  # several items multiply, as in GROUP BY a, ROLLUP (b)
        sets = [x + y for x in sets for y in expand(e)]
        if len(sets) > 64:
            raise Unsupported("more than 64 grouping sets")
    return keys, [tuple(sorted(set(x))) for x in sets]


def _equalities(node: exp.Expression) -> list[tuple[exp.Expression, exp.Expression]]:
    if isinstance(node, exp.Paren):
        return _equalities(node.this)
    if isinstance(node, exp.And):
        return _equalities(node.left) + _equalities(node.right)
    if isinstance(node, exp.EQ):
        return [(node.left, node.right)]
    return []


__all__ = ["HANDLERS", "Interpreter", "equals", "handles"]

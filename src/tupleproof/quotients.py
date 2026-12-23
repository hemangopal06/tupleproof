"""Where the digits that MySQL drops from a quotient can change an answer.

The solver takes every quotient as exact. MySQL has nine digits or more of one while it computes, and only four more
decimal places than the numerator has once it stores it: in the table that it makes for a subquery, for a window
function, for ``DISTINCT``, ``GROUP BY``, ``UNION`` and sorting, or in ``ROUND(x, 4)``. So one match in three rows
makes ``AVG(x) * 100`` 33.3333, and 33.3300 if a ``WITH`` clause took the average first. Worse, a stored average is
not equal to the same average that was not stored, and 1 / 30000 and 1 / 40000 are both stored as 0.0000.

A proof is given up when the answer of one query can depend on lost digits, unless the other query loses the same
digits at the same place.

What cannot matter is left out. An average of a few rows is k / n. Comparing it with an ordinary number, sorting by
it, or rounding it to two places gives the same with the lost digits and without, because k / n is never that close
to another such value, or to a half, without being equal to it.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, replace
from types import MappingProxyType

from sqlglot import exp

from .data import Cell, Database, simple_value, violations
from .parse import Query
from .schema import Column, Schema, Table
from .types import T

_COMPARISONS = (
    exp.EQ, exp.NEQ, exp.LT, exp.LTE, exp.GT, exp.GTE, exp.NullSafeEQ, exp.NullSafeNEQ, exp.Nullif, exp.Greatest,
    exp.Least,
)  # fmt: skip
_SIGNS = {exp.GT: ">", exp.LT: ">", exp.GTE: ">=", exp.LTE: ">="}
_PICKS = (exp.Greatest, exp.Least, exp.Nullif)
#: What only hands one of its values on.
_CHOICES = (exp.Coalesce, exp.If, exp.Case, exp.Max, exp.Min, exp.AnyValue, exp.Abs, exp.Neg, exp.Any, exp.All)
_ROWS = (exp.Lag, exp.Lead, exp.FirstValue, exp.LastValue, exp.NthValue)
_ROUNDING = (exp.Round, exp.Trunc, exp.Floor, exp.Ceil, exp.Cast, exp.TryCast)
_LOGIC = (exp.Is, exp.Not, exp.And, exp.Or, exp.Xor, exp.Exists)
_TEXT = (exp.Concat, exp.ConcatWs, exp.GroupConcat, exp.Order)
_WHOLE = (
    exp.Length, exp.Extract, exp.Year, exp.Month, exp.Day, exp.Quarter, exp.Week, exp.DayOfWeek, exp.DayOfYear,
    exp.DateDiff, exp.TimestampDiff, exp.RowNumber, exp.Rank, exp.DenseRank, exp.Ntile, exp.IntDiv, exp.Sign, exp.Hour,
    exp.Minute, exp.Second, exp.Null, exp.Boolean,
)  # fmt: skip


@dataclass(frozen=True)
class _Kind:
    """What is known about the digits of a value."""

    #: For the comparison of the two queries: the expression behind it, and whether it was stored on the way.
    text: str = ""
    #: A quotient, or what was computed from one. MySQL still has nine digits of it or more.
    long: bool = False
    #: The same after MySQL has stored it.
    cut: bool = False
    #: Its decimal places as a stored number. None if that is not known, or if it is a floating-point number.
    places: int | None = None
    #: It is k / n for a number of rows n, or that times a number.
    average: bool = False
    #: Whenever the exact value has few digits, MySQL has just that value. 1 / 3 * 3 is not like that.
    faithful: bool = True
    #: How it was made from a single quotient, "" for the quotient itself. None for anything else.
    made: str | None = ""
    #: It counts rows.
    count: bool = False
    #: It has no decimal places to lose.
    floating: bool = False

    @property
    def rough(self) -> bool:
        return self.long or self.cut


_STORED = "stored "
_PERHAPS = "perhaps stored ["
_MARKS = re.compile(r"perhaps stored \[[^\]]*\] |stored ")
_FLOATING = _Kind(floating=True)
_WHOLE_NUMBER = _Kind(places=0)
_Columns = Mapping[tuple[str, str], _Kind]
_Tables = Mapping[str, dict[str, _Kind]]


def depends_on_lost_digits(schema: Schema, a: Query, b: Query) -> tuple[str, str] | None:
    """Which query does, and the expression in which it does. None if neither does, or both do in the same way."""
    if a.dialect.name != "mysql":
        return None
    x, y = _Reader(schema), _Reader(schema)
    x.query(a.qualified, {}, {}, outermost=True)
    y.query(b.qualified, {}, {}, outermost=True)
    mine, theirs = Counter(k for k, _ in x.uses), Counter(k for k, _ in y.uses)
    for which, reader, more in (("second", y, theirs - mine), ("first", x, mine - theirs)):
        for key, shown in reader.uses:
            if key in more:
                return which, shown
    return None


def data_without_an_end(schema: Schema) -> Iterator[Database]:
    """Data that shows lost digits if any does: one number varies and nothing else, so its average is 4 / 3 or so."""
    for t in schema.tables.values():
        last = {key[-1] for key in t.keys}
        for c in t.columns:
            for numbers in _NUMBERS if c.type in (T.INT, T.REAL) and c.name not in last else ():
                for others in (1, 3):  # rows in the other tables, and a key may refer to each of them
                    db = Database({o.name: [_row(o, n) for n in range(1, others + 1)] for o in schema.tables.values()})
                    db.rows[t.name] = [_row(t, n, {c.name: x}) for n, x in enumerate(numbers, 1)]
                    if not violations(schema, db):
                        yield db
                        break


_NUMBERS = ((1, 1, 2), (0, 1, 1), (1, 2, 2), (30_000, 40_000, 70_000))


def _row(t: Table, n: int, given: Mapping[str, int] = MappingProxyType({})) -> tuple[Cell, ...]:
    """The ``n``-th row. It differs from the others in what is given, and in the last column of each key."""
    last = {key[-1] for key in t.keys}

    def cell(c: Column) -> Cell:
        if c.labels:
            return c.labels[0]
        return simple_value(c.type, given.get(c.name, n if c.name in last else 1))

    return tuple(map(cell, t.columns))


class _Reader:
    def __init__(self, schema: Schema) -> None:
        self._schema = schema
        #: Each place where lost digits matter: a key to compare it by, and how it is written.
        self.uses: list[tuple[str, str]] = []
        #: Does the query that is being read group its rows, and does it use window functions?
        self._grouped = self._windowed = False
        #: Which rows it groups and by what. Two queries that agree in this are taken to do it in the same way.
        self._groups = ""
        #: The stored tables behind each name of a WITH clause.
        self._behind: dict[str, set[str]] = {}
        #: Inside EXISTS or IN. MySQL makes a table of such a subquery, with what is looked up in it.
        self._looked_up = False

    # ----------------------------------------------------------------- queries

    def query(
        self, node: exp.Expression, tables: _Tables, outer: _Columns, outermost: bool = False
    ) -> dict[str, _Kind]:
        """The output columns, as they are inside the query."""
        if isinstance(node, exp.Subquery):
            return self.query(node.this, self._with(node, tables, outer), outer, outermost)
        tables = self._with(node, tables, outer)
        if isinstance(node, exp.SetOperation):
            sides = [self.stored(side, tables, outer) for side in (node.left, node.right)]
            pairs = list(zip(*(s.values() for s in sides), strict=False))
            if not isinstance(node, exp.Union) or node.args.get("distinct"):
                word = type(node).__name__.upper()
                for x, y in pairs:
                    self._told_apart(x, word)
                    self._told_apart(y, word)
                    self._compared(x, y, f"{x.text} {word} {y.text}")
            out = dict(zip(sides[0], (_either(x, y) for x, y in pairs), strict=False))
            self._sorted(node, {("", name): kind for name, kind in out.items()}, tables, outermost)
            return out
        if not isinstance(node, exp.Select):
            return {}
        before = self._grouped, self._windowed, self._groups
        out = self._select(node, tables, outer, outermost)
        self._grouped, self._windowed, self._groups = before
        return out

    def _select(self, node: exp.Select, tables: _Tables, outer: _Columns, outermost: bool) -> dict[str, _Kind]:
        columns = dict(outer)
        joins = node.args.get("joins") or []
        for source in filter(None, [node.args.get("from_"), *joins]):
            columns |= self._source(source.this, tables, outer)
        for join in joins:
            if join.args.get("on") is not None:
                self.value(join.args["on"], columns, tables)
        self._visit(node.args.get("where"), columns, tables)
        self._grouped = node.args.get("group") is not None
        self._windowed = any(isinstance(x, exp.Window) for e in _outputs(node) for x in _own(e))
        if self._grouped:
            by = [
                _key(x, columns)
                for k in ("group", "order")
                for x in (node.args[k].expressions if node.args.get(k) else [])
            ]
            self._groups = (
                f"{', '.join(sorted(self._tables_in(node)))} by {', '.join(by)} {bool(node.args.get('limit'))}"
            )
        out = {e.alias_or_name: self.value(e, columns, tables) for e in node.expressions}
        named = columns | {("", name): kind for name, kind in out.items()}
        for key in ("having", "qualify"):
            self._visit(node.args.get(key), named, tables)
        for x in node.args["group"].expressions if self._grouped else ():
            self._told_apart(self.value(x, named, tables), "GROUP BY", x)
        if node.args.get("distinct"):
            for x, kind in zip(node.expressions, out.values(), strict=False):
                self._told_apart(kind, "DISTINCT", x)
        self._sorted(node, named, tables, outermost)
        return out

    def _sorted(self, node: exp.Expression, columns: _Columns, tables: _Tables, outermost: bool) -> None:
        for x in node.args["order"].expressions if node.args.get("order") else ():
            kind = self.value(x, columns, tables)
            if outermost or node.args.get("limit"):
                self._ordered(kind, x)

    def stored(self, node: exp.Expression, tables: _Tables, outer: _Columns) -> dict[str, _Kind]:
        """The output columns, as another query reads them from ``FROM``."""
        out = self.query(node, tables, outer)
        inner = node.unnest() if isinstance(node, exp.Subquery) else node
        mark = _STORED if _is_stored(inner) else ""
        if not mark and any(e.find(exp.Query) for e in inner.expressions):
            mark = f"{_PERHAPS}{', '.join(sorted(self._tables_in(inner)))}] "  # it depends on the subquery
        return {name: _cut(kind, mark) if mark else kind for name, kind in out.items()}

    def _with(self, node: exp.Expression, tables: _Tables, outer: _Columns) -> _Tables:
        for cte in node.args["with_"].expressions if node.args.get("with_") else ():
            out = self.stored(cte.this, tables, outer)
            self._behind[cte.alias] = self._tables_in(cte.this)
            names = [c.name for c in cte.args["alias"].columns]
            tables = {**tables, cte.alias: dict(zip(names, out.values(), strict=False)) if names else out}
        return tables

    def _tables_in(self, node: exp.Expression) -> set[str]:
        names = {t.name for t in node.find_all(exp.Table)}
        return {x for name in names for x in self._behind.get(name, {name})}

    def _source(self, node: exp.Expression, tables: _Tables, outer: _Columns) -> dict[tuple[str, str], _Kind]:
        if isinstance(node, exp.Table):
            out = tables[node.name] if node.name in tables else self._base(node.name)
        elif isinstance(node, exp.Subquery):
            out = self.stored(node, tables, outer)
            names = [c.name for c in node.args["alias"].columns] if node.args.get("alias") else []
            out = dict(zip(names, out.values(), strict=False)) if names else out
        else:
            return {}
        found = {(node.alias_or_name, name): kind for name, kind in out.items()}
        for join in node.args.get("joins") or []:
            found |= self._source(join.this, tables, outer)
            if join.args.get("on") is not None:
                self.value(join.args["on"], {**outer, **found}, tables)
        return found

    def _base(self, name: str) -> dict[str, _Kind]:
        table = self._schema.tables.get(name)
        kinds = {}
        for c in table.columns if table is not None else ():
            number = c.type in (T.INT, T.BOOL) or (c.type is T.REAL and not c.floating)
            kinds[c.name] = _Kind(c.name, places=(c.scale if c.type is T.REAL else 0) if number else None)
            kinds[c.name] = replace(kinds[c.name], floating=not number)
        return kinds

    def _visit(self, node: exp.Expression | None, columns: _Columns, tables: _Tables) -> None:
        for part in node.iter_expressions() if node is not None else ():
            self.value(part, columns, tables)

    # ------------------------------------------------------------- expressions

    def value(self, n: exp.Expression, columns: _Columns, tables: _Tables) -> _Kind:
        if isinstance(n, exp.Column):
            return columns.get((n.table, n.name), _Kind(n.name))
        if isinstance(n, (exp.Subquery, exp.Query)):
            return next(iter(self.query(n, tables, columns).values()), _Kind())
        if isinstance(n, exp.Literal):
            places = len(n.name.partition(".")[2]) if "e" not in n.name.lower() else None
            return _FLOATING if n.is_string else _Kind(n.name, places=places)
        if isinstance(n, (exp.Alias, exp.Paren, exp.Ordered)):
            return self.value(n.this, columns, tables)
        if isinstance(n, exp.Window):
            return self._window(n, columns, tables)
        if isinstance(n, (exp.Exists, exp.In)):
            return self._lookup(n, columns, tables)
        parts = [x for x in n.iter_expressions() if not isinstance(x, exp.DataType)]
        kinds = [self.value(x, columns, tables) for x in parts]
        if isinstance(n, exp.AggFunc) and (self._grouped or self._windowed):
            # The groups are kept in a table while they are being made, unless an index hands them over one by one.
            kinds = [_cut(k, _STORED if self._windowed else f"{_PERHAPS}{self._groups}] ") for k in kinds]
        made = self._made(n, kinds)
        if isinstance(n, exp.Avg) and self._windowed:
            made = _cut(made)
        return made

    def _window(self, n: exp.Window, columns: _Columns, tables: _Tables) -> _Kind:
        """MySQL stores what goes into a window function, and what comes out of it."""
        for x in n.args.get("partition_by") or ():
            self._told_apart(self.value(x, columns, tables), "PARTITION BY", x)
        for x in n.args["order"].expressions if n.args.get("order") else ():
            self._ordered(self.value(x, columns, tables), x)
        out = _cut(self.value(n.this, columns, tables))
        shown = n.copy()
        shown.set("this", exp.to_identifier(out.text))
        return replace(out, text=_key(shown, columns))

    def _lookup(self, n: exp.Exists | exp.In, columns: _Columns, tables: _Tables) -> _Kind:
        """``x IN (SELECT …)`` is answered from a table of the subquery's rows."""
        found = n.args.get("query") if isinstance(n, exp.In) else n.this
        wanted = [n.this] if isinstance(n, exp.In) else []
        if wanted and isinstance(wanted[0], exp.Tuple):
            wanted = wanted[0].expressions
        kinds = [self.value(x, columns, tables) for x in wanted]
        if found is not None:
            before, self._looked_up = self._looked_up, True
            inside = self.query(found, tables, columns).values()
            self._looked_up = before
            for x, y in zip(kinds, inside, strict=False):
                self._compared(x, _cut(y), n)
        for y in n.expressions if len(kinds) == 1 else ():
            self._compared(kinds[0], self.value(y, columns, tables), n)
        return _WHOLE_NUMBER

    def _made(self, n: exp.Expression, kinds: list[_Kind]) -> _Kind:
        text = _text(n, kinds)
        if isinstance(n, exp.Distinct):
            for x, k in zip(n.expressions, kinds, strict=False):
                self._told_apart(k, "DISTINCT", x)
            return kinds[0] if kinds else _Kind()
        if isinstance(n, exp.Count):
            return _Kind(text, places=0, count=True)
        if isinstance(n, (exp.Avg, exp.Div)):
            return replace(self._quotient(n, text, kinds), text=text)
        if isinstance(n, _ROUNDING):
            return replace(self._rounded(n, kinds[0]) if kinds else _Kind(), text=text)
        if isinstance(n, exp.Between):
            self._compared(kinds[0], kinds[1], n, ">=")
            self._compared(kinds[2], kinds[0], n, ">=")
            return _Kind(text, places=0)
        if isinstance(n, _COMPARISONS):
            for k in kinds[1:]:
                x, y = (k, kinds[0]) if isinstance(n, (exp.LT, exp.LTE)) else (kinds[0], k)
                self._compared(x, y, n, _SIGNS.get(type(n), "="))
            return replace(_one_of(kinds), text=text) if isinstance(n, _PICKS) else _Kind(text, places=0)
        if isinstance(n, (*_CHOICES, *_ROWS)):
            if isinstance(n, exp.Case) and n.this is not None:
                for k in kinds:
                    self._compared(kinds[0], k, n)
            return replace(_one_of(kinds), text=text)
        if isinstance(n, exp.Sum):
            return replace(self._sum(n, text, kinds[0]), text=text) if kinds else _Kind(text)
        if isinstance(n, (exp.Add, exp.Sub, exp.Mul)):
            return replace(self._arithmetic(n, text, kinds), text=text)
        if isinstance(n, _LOGIC):
            return _Kind(text, places=0)
        for k in kinds:
            if k.cut or not k.faithful:
                self._use(text if not isinstance(n, _TEXT) else k.text, n)
        return _Kind(text, places=0 if isinstance(n, _WHOLE) else None)

    def _quotient(self, n: exp.Expression, text: str, kinds: list[_Kind]) -> _Kind:
        x, by = kinds[0], kinds[-1] if isinstance(n, exp.Div) else _WHOLE_NUMBER
        if x.floating or by.floating:
            return _FLOATING
        if isinstance(n, exp.Avg) and x.rough:
            total = self._sum(n, f"SUM({x.text})", x)
            if total.cut:
                self._use(text, n)
            return _Kind(long=True, places=_more(total.places, 4), faithful=False, made=None)
        if x.cut or by.cut:
            self._use(text, n)
        ends = None if isinstance(n, exp.Avg) or x.rough else _ends_after(n.expression)
        if ends is not None:
            return _Kind(places=_more(x.places, ends))
        few = isinstance(n, exp.Avg) or _is_few(n.expression, by)
        plain = not x.rough and not by.rough
        faithful = x.faithful and not x.cut and not by.rough
        return _Kind(
            long=True, places=_more(x.places, 4), average=few and plain, faithful=faithful, made="" if plain else None
        )

    def _sum(self, n: exp.Expression, text: str, x: _Kind) -> _Kind:
        """1 / 3 + 1 / 3 + 1 / 3 is not 1."""
        if not x.rough:
            return replace(x, average=False)
        if x.cut:
            self._use(text, n)
        return replace(x, average=False, faithful=False, made=None)

    def _arithmetic(self, n: exp.Expression, text: str, kinds: list[_Kind]) -> _Kind:
        if any(k.floating for k in kinds):
            return _FLOATING
        rough = [k for k in kinds if k.rough]
        places = [k.places for k in kinds]
        known = [p for p in places if p is not None]
        total = None if len(known) < len(places) else sum(known) if isinstance(n, exp.Mul) else max(known, default=0)
        if not rough:
            return _Kind(places=total, count=all(k.count for k in kinds) and not isinstance(n, exp.Sub))
        q, cut = rough[0], any(k.cut for k in rough)
        if len(rough) == 1 and not isinstance(n, exp.Mul):  # one more or one less changes nothing
            short = all(k.places is not None and k.places <= (q.places or 4) - 2 for k in kinds if not k.rough)
            return replace(q, places=total, made=None, average=q.average and short)
        if cut:
            self._use(text, n)
        by = next((x.unnest() for x in (n.left, n.right) if isinstance(x.unnest(), exp.Literal)), None)
        if len(rough) == 1 and by is not None and isinstance(n, exp.Mul):
            made = None if q.made is None else f"{q.made} * {by.name}"
            return replace(q, places=total, made=made, faithful=q.faithful and not cut and _has_an_end(by.name))
        return _Kind(long=not cut, cut=cut, places=total, faithful=False, made=None)

    # ---------------------------------------------------------- where it matters

    def _rounded(self, n: exp.Expression, x: _Kind) -> _Kind:
        """The solver rounds to fewer places as MySQL does. More than that is where MySQL cuts."""
        digits = _places(n)
        if digits is None:  # to text, or to a floating-point number
            real = isinstance(n, (exp.Cast, exp.TryCast)) and n.args["to"].this in exp.DataType.REAL_TYPES
            return replace(_FLOATING if not x.rough else x, floating=real and not x.rough)
        few = x.average and digits <= (x.places or 4) - 2
        if not x.faithful or (x.cut and not few):
            self._use(f"{digits} places of {x.text}", n)
        return replace(_cut(x), places=digits) if digits >= 4 and x.rough else _Kind(places=digits)

    def _compared(self, x: _Kind, y: _Kind, n: exp.Expression | str, sign: str = "=") -> None:
        if x.floating or y.floating or not (x.rough or y.rough):
            return
        if x.rough and y.rough:
            alike = x.cut == y.cut and x.made == y.made and x.made is not None and _same_places(x, y)
            alike = alike and _PERHAPS not in x.text + y.text
            looked_up = self._looked_up and isinstance(n, exp.Expression)
            fine = alike and not looked_up and (x.average and y.average if x.cut else True)
        else:
            q, plain = (x, y) if x.rough else (y, x)
            near = plain.places is None or plain.places > (q.places or 4) - 2
            fine = q.faithful if q.long else q.average and q.faithful and not near
        if not fine:
            self._use(f"{x.text} {sign} {y.text}", n)

    def _ordered(self, k: _Kind, n: exp.Expression) -> None:
        """MySQL stores what it sorts by."""
        if k.rough and not k.average:
            self._use(f"ORDER BY {k.text}", f"ORDER BY {self._shown(n)}")

    def _told_apart(self, k: _Kind, word: str, n: exp.Expression | None = None) -> None:
        """Rows are the same if this is, and MySQL stores it to find out. It does not matter which clause asks."""
        key = f"same {k.text.removeprefix(_STORED)}"
        if k.rough and not k.average and key not in [x for x, _ in self.uses]:
            self._use(key, f"{word} {k.text if n is None else self._shown(n)}")

    def _use(self, key: str, n: exp.Expression | str) -> None:
        self.uses.append((key, self._shown(n) if isinstance(n, exp.Expression) else _MARKS.sub("", n)))

    @staticmethod
    def _shown(n: exp.Expression) -> str:
        shown = n.this.copy() if isinstance(n, exp.Alias) else n.copy()
        for x in list(shown.walk()):
            if isinstance(x, exp.Column):
                x.set("table", None)
            elif isinstance(x, exp.Alias) and x.alias.startswith("_col_"):
                x.replace(x.this)
            elif isinstance(x, exp.Table) and x.alias == x.name:
                x.set("alias", None)
        return _plainly(shown)


def _key(n: exp.Expression, columns: _Columns) -> str:
    """The expression with what is behind each column, whatever the column is called."""
    n = n.copy()
    for c in list(n.find_all(exp.Column)):
        known = columns.get((c.table, c.name))
        name = exp.to_identifier(known.text if known is not None and known.text else c.name)
        if c is n:
            return str(name.name)
        c.replace(name)
    return _plainly(n)


def _plainly(n: exp.Expression) -> str:
    return str(n.sql(dialect="mysql")).replace("`", "")


def _text(n: exp.Expression, kinds: list[_Kind]) -> str:
    """The same for both queries wherever they mean the same value, whatever it is called on the way."""
    texts = [k.text for k in kinds]
    if isinstance(n, exp.Avg):
        return f"SUM({texts[0]}) / COUNT"
    if isinstance(n, exp.Count) and not isinstance(n.this, exp.Distinct):
        return "COUNT"
    if isinstance(n, (exp.Add, exp.Mul)):
        return (" + " if isinstance(n, exp.Add) else " * ").join(sorted(f"({t})" if " + " in t else t for t in texts))
    shown = n.copy()
    parts = [x for x in shown.iter_expressions() if not isinstance(x, exp.DataType)]
    for x, t in zip(parts, texts, strict=False):
        if t:
            x.replace(exp.to_identifier(t))
    return _plainly(shown)


def _is_stored(node: exp.Expression) -> bool:
    """MySQL merges a simple subquery into the query around it. For any other it makes a table."""
    if not isinstance(node, exp.Select):
        return True
    if any(node.args.get(k) for k in ("group", "having", "distinct", "limit", "offset", "qualify")):
        return True
    return any(isinstance(x, (exp.AggFunc, exp.Window)) for e in node.expressions for x in _own(e))


def _outputs(node: exp.Select) -> Iterator[exp.Expression]:
    yield from node.expressions
    if node.args.get("order"):
        yield node.args["order"]


def _own(n: exp.Expression) -> Iterator[exp.Expression]:
    """The parts of an expression, without those of the subqueries in it."""
    yield n
    for x in n.iter_expressions():
        if not isinstance(x, exp.Query):
            yield from _own(x)


def _cut(k: _Kind, mark: str = _STORED) -> _Kind:
    return replace(k, text=mark + k.text, long=False, cut=True) if k.rough and not k.text.startswith(mark) else k


def _either(a: _Kind, b: _Kind) -> _Kind:
    return replace(_one_of([a, b]), text=f"{a.text} or {b.text}")


def _one_of(kinds: list[_Kind]) -> _Kind:
    rough = [k for k in kinds if k.rough]
    places = {k.places for k in rough or kinds}
    known = [p for p in places if p is not None]
    alike = len(places) == 1 or (not rough and len(known) == len(places))
    ways = {k.made for k in rough}
    return _Kind(
        long=any(k.long for k in kinds),
        cut=any(k.cut for k in kinds),
        places=max(known, default=None) if alike else None,
        average=bool(rough) and all(k.average for k in rough),
        faithful=all(k.faithful for k in rough),
        made=ways.pop() if len(ways) == 1 else None if ways else "",
        count=bool(kinds) and all(k.count for k in kinds),
        floating=not rough and any(k.floating for k in kinds),
    )


def _same_places(x: _Kind, y: _Kind) -> bool:
    if x.places is None or y.places is None:
        return False
    return x.places == y.places if x.cut else (x.places - 1) // 9 == (y.places - 1) // 9


def _more(places: int | None, by: int) -> int | None:
    return None if places is None else places + by


def _has_an_end(number: str) -> bool:
    """Is k / n times this number never short when k / n is not? That holds for 100, and not for 3 or 60."""
    x = int(number.replace(".", "") or 0) if number.replace(".", "").isdigit() else 0
    for p in (2, 5):
        while x and x % p == 0:
            x //= p
    return x == 1


def _ends_after(by: exp.Expression) -> int | None:
    """How many decimal places a whole number divided by this has at most, if MySQL never cuts it: 2 for 100."""
    by = by.unnest()
    x = int(by.name) if isinstance(by, exp.Literal) and by.name.isdigit() else 0
    return next((p for p in range(5) if x and 10**p % x == 0), None)


def _is_few(n: exp.Expression, k: _Kind) -> bool:
    """Is this divisor a number of rows, or a small number?"""
    n = n.unnest()
    if isinstance(n, exp.Nullif):
        return _is_few(n.this, k) or isinstance(n.this.unnest(), exp.Count)
    if isinstance(n, exp.Literal):
        return n.name.isdigit() and int(n.name) <= 100
    if isinstance(n, exp.Sum):  # of ones and zeros
        x = n.this.unnest()
        if isinstance(x, (exp.Case, exp.If)):
            return all(isinstance(y, exp.Literal) and y.name in ("0", "1") for y in _results(x))
        return isinstance(x, exp.Predicate) or k.count
    return k.count


def _results(n: exp.Expression) -> Iterator[exp.Expression]:
    branches = [b.args["true"] for b in n.args["ifs"]] if isinstance(n, exp.Case) else [n.args.get("true")]
    other = n.args.get("default") if isinstance(n, exp.Case) else n.args.get("false")
    yield from (x for x in (*branches, other) if x is not None)


def _places(n: exp.Expression) -> int | None:
    """How many decimal places are left."""
    if isinstance(n, (exp.Round, exp.Trunc)):
        d = n.args.get("decimals")
        return 0 if d is None else int(d.name) if isinstance(d, exp.Literal) and d.name.isdigit() else 0
    if isinstance(n, (exp.Cast, exp.TryCast)):
        kind = n.args["to"]
        if kind.this in exp.DataType.INTEGER_TYPES:
            return 0
        if kind.this == exp.DataType.Type.DECIMAL:
            return int(kind.expressions[1].name) if len(kind.expressions) > 1 else 0
        return None
    return 0

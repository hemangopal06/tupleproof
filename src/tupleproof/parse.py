"""Turning query text into something safe to reason about and safe to run.

The checker executes SQL that strangers type, so this is a security boundary as well as a parser.
The rule is an allowlist (``allowlist.py``): one read-only query, over tables the schema defines,
using functions known to be free of side effects. Anything else is refused before it reaches a
database. The engines are locked down too; see ``engines/duck.py``. Neither layer relies on the other.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass, field

import sqlglot
from sqlglot import exp
from sqlglot.errors import OptimizeError, ParseError, SqlglotError, TokenError
from sqlglot.optimizer.qualify import qualify

from .allowlist import MAX_NODES, refuse_unsafe
from .dialects import Dialect, get_dialect
from .errors import InvalidInput
from .reading import check_reading
from .schema import Column, Schema, Table
from .types import T

MAX_SQL_CHARS = 20_000

QUERY_TYPES = (exp.Select, exp.SetOperation, exp.Subquery)


@dataclass(frozen=True)
class Query:
    """One parsed query, in the two forms the rest of the package needs."""

    text: str
    dialect: Dialect
    #: As written, with names in lower case. This is what real engines run.
    raw: exp.Expression
    #: Every column tied to its table and every ``*`` expanded. This is what the prover reads.
    qualified: exp.Expression
    tables: frozenset[str]
    columns: tuple[str, ...]
    literals: frozenset[str] = field(default=frozenset())
    #: The stored columns that the query looks at, as pairs of table and column.
    reads: frozenset[tuple[str, str]] = field(default=frozenset())


def parse_query(text: str, schema: Schema, dialect: str = "postgres", label: str = "query") -> Query:
    if not text or not text.strip():
        raise InvalidInput(f"The {label} is empty.")
    if len(text) > MAX_SQL_CHARS:
        raise InvalidInput(f"The {label} is longer than {MAX_SQL_CHARS:,} characters.")
    d = get_dialect(dialect)
    try:
        statements = [s for s in sqlglot.parse(text, read=d.name) if s is not None]
    except (ParseError, TokenError) as e:
        raise InvalidInput(f"The {label} could not be parsed. {_message(e)}") from e
    if len(statements) != 1:
        raise InvalidInput(f"The {label} must be exactly one statement, not {len(statements)}.")
    raw = statements[0]
    if not isinstance(raw, QUERY_TYPES):
        raise InvalidInput(f"The {label} must be a SELECT. Only read-only queries can be checked.")
    for size, node in enumerate(raw.walk()):
        if size > MAX_NODES:
            raise InvalidInput(f"The {label} is too large to check.")
        if isinstance(node, exp.Identifier):
            node.set("this", node.this.lower())
        elif isinstance(node, (exp.Table, exp.Column)):
            # The schema is flat. Dropping ``public.`` also keeps a replay inside its own tables.
            node.set("db", None)
            node.set("catalog", None)
    check_reading(text, raw, d, label)
    raw = spell_out(raw)
    refuse_unsafe(raw, f"The {label}")
    tables = _base_tables(raw, schema, label)
    if d.name == "mysql":
        _refuse_turned_star(raw)
        _refuse_star_without_hidden(raw, [schema[t] for t in tables])
        _keep_written_fractions(raw)
    if d.keeps_stored_types and any(c.type in (T.DATE, T.TS) for t in tables for c in schema[t].columns):
        _refuse_loose_dates(raw)
    qualified = _resolve(raw, schema, tables, d, label)
    _finish_merged_columns(qualified, schema)
    _settle_order_names(qualified, schema, d)
    respelled, reads = _look_at_columns(qualified, schema, tables)
    if any(j.method == "NATURAL" for j in raw.find_all(exp.Join)):  # joins on whatever columns there are
        reads |= {(t, c) for t in tables for c in schema[t].names}
    for n in raw.find_all(exp.Literal) if respelled else ():
        n.set("this", respelled.get(n.this, n.this) if n.is_string else n.this)
    if d.name == "mysql":
        _drop_idle_any_value(qualified)
    if d.having_filters_rows:
        _having_to_where(qualified)
    if d.drops_idle_group_by:
        _drop_idle_group_by(qualified)
    if d.values_take_first_row:
        _take_first_row(qualified)
    if d.name == "mysql":
        qualified = qualified.transform(_in_mysqls_sense)
    literals = {n.this for n in qualified.find_all(exp.Literal) if n.is_string}
    names = tuple(s.alias_or_name for s in qualified.selects)
    return Query(text, d, raw, qualified, tables, names, frozenset(literals), frozenset(reads))


def _resolve(raw: exp.Expression, schema: Schema, tables: frozenset[str], d: Dialect, label: str) -> exp.Expression:
    """Tie every column to its table and expand every ``*``."""

    def attempt(tree: exp.Expression) -> exp.Expression:
        return qualify(
            tree,
            schema=schema.for_sqlglot(tables),
            dialect=d.for_resolving,
            quote_identifiers=False,
            identify=False,
            validate_qualify_columns=True,
        )

    try:
        return attempt(raw.copy())
    except (OptimizeError, SqlglotError) as e:
        if d.loose_group_by:
            # MySQL settles an ambiguous name in GROUP BY by looking at the SELECT list first.
            try:
                return attempt(_group_by_output(raw.copy()))
            except (OptimizeError, SqlglotError):
                pass
        raise InvalidInput(f"The {label} does not fit the schema. {_message(e)}") from e


def _group_by_output(tree: exp.Expression) -> exp.Expression:
    for select in tree.find_all(exp.Select):
        outputs = {e.alias_or_name: e.unalias() for e in select.expressions if e.unalias().find(exp.Column)}
        for clause in ("group", "having"):
            node = select.args.get(clause)
            for column in list(node.find_all(exp.Column)) if node is not None else []:
                target = outputs.get(column.name)
                if not column.table and target is not None and not column.find_ancestor(exp.AggFunc):
                    column.replace(target.copy())
    return tree


def spell_out(tree: exp.Expression) -> exp.Expression:
    """The same expression without the forms that only one database writes."""
    return tree.transform(_over_a_list).transform(_standard_name)


def _over_a_list(n: exp.Expression) -> exp.Expression:
    """``x = ANY (ARRAY[1, 2])`` is ``x IN (1, 2)``. PostgreSQL prints every IN of a constraint like that."""
    if not isinstance(n, (exp.EQ, exp.NEQ, exp.LT, exp.LTE, exp.GT, exp.GTE)):
        return n
    right = n.expression
    word = right.key.upper() if isinstance(right, (exp.Any, exp.All)) else right.name.upper()
    if isinstance(right, exp.Anonymous) and word in ("ANY", "SOME", "ALL") and len(right.expressions) == 1:
        listed = right.expressions[0].unnest()
    elif isinstance(right, (exp.Any, exp.All)):
        listed = right.this.unnest()
    else:
        return n
    kind = None
    if isinstance(listed, exp.Cast) and listed.to.this == exp.DataType.Type.ARRAY and len(listed.to.expressions) == 1:
        kind, listed = listed.to.expressions[0], listed.this.unnest()
    values = listed.expressions if isinstance(listed, exp.Array) else []
    if not values or any(isinstance(v, exp.Query) for v in values):
        return n
    values = [exp.cast(v.copy(), kind.copy()) if kind is not None else v.copy() for v in values]
    if isinstance(n, exp.EQ) and word != "ALL":
        return exp.In(this=n.this.copy(), expressions=values)
    if isinstance(n, exp.NEQ) and word == "ALL":
        return exp.Not(this=exp.In(this=n.this.copy(), expressions=values))
    tests = [type(n)(this=n.this.copy(), expression=v) for v in values]
    return exp.paren(exp.and_(*tests) if word == "ALL" else exp.or_(*tests))


def _standard_name(n: exp.Expression) -> exp.Expression:
    """Functions that go by several names, and MySQL's ``_utf8mb4'text'``. (``_binary'A'`` compares differently.)"""
    if isinstance(n, exp.Introducer) and isinstance(n.expression, exp.Literal) and n.name.lower().startswith("_utf8"):
        return n.expression.copy()
    if isinstance(n, exp.Anonymous) and not n.expressions and n.name.lower() in ("now", "localtime", "today"):
        return exp.CurrentDate() if n.name.lower() == "today" else exp.CurrentTimestamp()
    if isinstance(n, exp.Anonymous) and n.name.lower() in ("adddate", "subdate") and len(n.expressions) == 2:
        when, by = n.expressions
        kind = exp.DateAdd if n.name.lower() == "adddate" else exp.DateSub
        if isinstance(by, exp.Interval):
            return kind(this=when, expression=by.this, unit=by.args.get("unit"))
        return kind(this=when, expression=by, unit=exp.var("DAY"))
    if isinstance(n, exp.Anonymous) and n.name.lower() == "weekday" and len(n.expressions) == 1:
        since = exp.Add(this=exp.DayOfWeek(this=n.expressions[0].copy()), expression=exp.Literal.number(5))
        return exp.paren(exp.Mod(this=exp.paren(since), expression=exp.Literal.number(7)))  # Monday is 0
    if isinstance(n, exp.Anonymous) and n.name.lower() == "field" and len(n.expressions) > 1:
        x, *listed = n.expressions
        tests = [
            exp.If(this=exp.EQ(this=x.copy(), expression=v.copy()), true=exp.Literal.number(k))
            for k, v in enumerate(listed, 1)
        ]
        return exp.Case(ifs=tests, default=exp.Literal.number(0))
    return n


def _base_tables(tree: exp.Expression, schema: Schema, label: str) -> frozenset[str]:
    """Tables read from the schema, with names defined by WITH left out."""
    found = set()
    for table in tree.find_all(exp.Table):
        name = table.name
        if is_cte(table):
            continue
        if name not in schema.tables:
            unknown = f"The {label} reads a table the schema does not define: {name}."
            raise InvalidInput(schema.unread.get(name, unknown))
        found.add(name)
    return frozenset(found)


def is_cte(table: exp.Table) -> bool:
    """Does this name refer to a WITH query rather than a stored table?

    Scoping matters: ``WITH orders AS (SELECT * FROM orders WHERE ...)`` reads the real table on
    the inside and the new one everywhere else.
    """
    node: exp.Expression | None = table
    inside: exp.Expression | None = None
    while node is not None:
        if isinstance(node, exp.CTE):
            inside = node
        with_ = node.args.get("with_")
        if with_ is not None:
            for cte in with_.expressions:
                if inside is not None and cte is inside:
                    if with_.args.get("recursive") and cte.alias.lower() == table.name:
                        return True
                    break
                if cte.alias.lower() == table.name:
                    return True
        node = node.parent
    return False


def _finish_merged_columns(tree: exp.Expression, schema: Schema) -> None:
    """Tie down columns that NATURAL JOIN or USING merged and the resolver left without a table.

    Such a column is the first non-NULL of the joined ones, so say exactly that.
    """
    for column in list(tree.find_all(exp.Column)):
        if column.table or isinstance(column.this, exp.Star):
            continue
        select = column.find_ancestor(exp.Select)
        if select is None or not select.args.get("joins"):
            continue
        if column.find_ancestor(exp.Order, exp.Select) is not select and column.name in {
            e.alias_or_name for e in select.expressions
        }:
            continue  # ORDER BY may name an output column
        sources = [select.args["from_"].this, *(j.this for j in select.args["joins"])]
        owners = [
            s.alias_or_name
            for s in sources
            if isinstance(s, exp.Table) and s.name in schema.tables and column.name in schema[s.name].names
        ]
        if not owners:
            continue
        parts = [exp.column(column.name, table=o) for o in owners]
        merged = parts[0] if len(parts) == 1 else exp.Coalesce(this=parts[0], expressions=parts[1:])
        column.replace(merged)


def _drop_idle_any_value(tree: exp.Expression) -> None:
    """MySQL: ``SELECT ANY_VALUE(price) FROM t`` gives every price. The function only silences an error."""
    from .symbolic.interpreter import _aggregates

    for select in tree.find_all(exp.Select):
        aggregates = list(_aggregates(select)) if select.args.get("group") is None else []
        if all(isinstance(a, exp.AnyValue) for a in aggregates):
            for a in aggregates:
                a.replace(a.this)


def _having_to_where(tree: exp.Expression) -> None:
    """MySQL: ``SELECT price * 2 AS p FROM t HAVING p > 3`` tests rows. Output names are expanded by now."""
    from .symbolic.interpreter import _aggregates

    for select in tree.find_all(exp.Select):
        having = select.args.get("having")
        if having is not None and select.args.get("group") is None and not any(_aggregates(select)):
            select.set("having", None)
            select.where(having.this, copy=False)


def _drop_idle_group_by(tree: exp.Expression) -> None:
    """MySQL: ``x IN (SELECT id FROM t GROUP BY g)`` looks at every id, not at one per group."""
    from .symbolic.interpreter import _aggregates

    def branches(query: exp.Expression) -> Iterator[exp.Select]:
        while isinstance(query, exp.Subquery):
            query = query.this
        if isinstance(query, exp.SetOperation):
            yield from branches(query.left)
            yield from branches(query.right)
        elif isinstance(query, exp.Select):
            yield query

    for test in tree.find_all(exp.In, exp.Any, exp.All, exp.Exists):
        inner = test.args.get("query") if isinstance(test, exp.In) else test.this
        for select in branches(inner) if inner is not None else ():
            group = select.args.get("group")
            if group is None or not group.expressions or group.args.get("rollup"):
                continue
            busy = any(select.args.get(k) for k in ("having", "limit", "offset")) or any(_aggregates(select))
            if not busy and not any(e.find(exp.Window) for e in select.expressions):
                select.set("group", None)


def _take_first_row(tree: exp.Expression) -> None:
    """SQLite: a subquery used as a value gives its first row, however many it has."""
    elsewhere = (exp.From, exp.Join, exp.Exists, exp.SetOperation, exp.Lateral, exp.CTE)
    for query in list(tree.find_all(exp.Select, exp.SetOperation)):
        top: exp.Expression = query
        limited = query if query.args.get("limit") else None
        while isinstance(top.parent, (exp.Subquery, exp.Paren)):
            top = top.parent
            limited = top if top.args.get("limit") else limited
        place = top.parent
        if place is None or isinstance(place, elsewhere) or top.arg_key == "query":
            continue  # the query itself, a table, or one side of IN: every row counts
        if limited is None:
            query.set("limit", exp.Limit(expression=exp.Literal.number(1)))
        else:
            count = limited.args["limit"].expression
            if not isinstance(count, exp.Literal) or count.name != "0":
                limited.set("limit", exp.Limit(expression=exp.Literal.number(1)))


def _in_mysqls_sense(n: exp.Expression) -> exp.Expression:
    """MySQL: STDDEV and VARIANCE are about all of the rows, not about a sample of more. ANY_VALUE takes NULL too."""
    turned = {exp.Stddev: exp.StddevPop, exp.Variance: exp.VariancePop, exp.AnyValue: exp.First}.get(type(n))
    return turned(**n.args) if turned else n


def _refuse_turned_star(raw: exp.Expression) -> None:
    for select in raw.find_all(exp.Select):
        joins = select.args.get("joins") or []
        turned = any(j.side == "RIGHT" and (j.args.get("using") or j.method == "NATURAL") for j in joins)
        if turned and any(isinstance(e, exp.Star) for e in select.expressions):
            raise InvalidInput(
                "With RIGHT JOIN ... USING, MySQL puts the columns of * in an order of its own. Name the columns."
            )


def _refuse_star_without_hidden(raw: exp.Expression, tables: list[Table]) -> None:
    hidden = [f"{t.name}.{c.name}" for t in tables for c in t.columns if c.hidden]
    stars = any(not isinstance(n.parent, exp.Count) for n in raw.find_all(exp.Star))
    if hidden and (stars or any(j.method == "NATURAL" for j in raw.find_all(exp.Join))):
        raise InvalidInput(f"{hidden[0]} is INVISIBLE, so MySQL leaves it out of * and NATURAL JOIN. Name the columns.")


def _keep_written_fractions(raw: exp.Expression) -> None:
    """``TIMESTAMP '... 23:59:59.5'`` keeps its fraction in MySQL. ``CAST(... AS DATETIME)`` rounds it away.

    The parser turns the first into a cast to TIMESTAMP, which nobody can write in MySQL.
    """
    for n in raw.find_all(exp.Cast):
        if n.this.is_string and n.to.this == exp.DataType.Type.TIMESTAMPTZ and not n.to.expressions:
            fraction = re.search(r"\.(\d+)\s*$", n.this.name)
            places = min(len(fraction[1]), 6) if fraction else 0
            n.set("to", exp.DataType.build(f"DATETIME({places})", dialect="mysql"))


_LOOSE_DATE = re.compile(r"\s*\d{1,4}-\d{1,2}-\d{1,2}([ T].*)?\s*")
_STRICT_DATE = re.compile(r"\d{4}-\d\d-\d\d( \d\d:\d\d:\d\d)?")


def _refuse_loose_dates(raw: exp.Expression) -> None:
    for n in raw.find_all(exp.Literal):
        if n.is_string and _LOOSE_DATE.fullmatch(n.this) and not _STRICT_DATE.fullmatch(n.this):
            raise InvalidInput(
                f"SQLite compares dates as text, so {n.this!r} would not be read as a date. Write YYYY-MM-DD, "
                "with HH:MM:SS after a space if there is a time."
            )


def _settle_order_names(tree: exp.Expression, schema: Schema, d: Dialect) -> None:
    """``ORDER BY x`` means the output x. Inside an expression, as in ``ORDER BY x + 1``, databases look for a
    column of the tables first, and the resolver leaves the name open."""
    for select in tree.find_all(exp.Select):
        order = select.args.get("order")
        if order is None:
            continue
        outputs = {e.alias_or_name: e.unalias() for e in select.expressions}
        for item in order.expressions:
            key = item.this if isinstance(item, exp.Ordered) else item
            if key.unnest() is key and isinstance(key, exp.Column):
                continue
            if isinstance(key.unnest(), exp.Column):
                continue
            for column in list(key.find_all(exp.Column)):
                if column.table or isinstance(column.this, exp.Star) or column.find_ancestor(exp.Select) is not select:
                    continue
                found = _input_column(column.name, select, schema, outputs.get(column.name))
                if found is not None and not d.tested and outputs.get(column.name) not in (None, found):
                    raise InvalidInput(
                        f"In ORDER BY, {column.name} is both a column and an output. {d.label} was not tested on that. "
                        "Rename the output."
                    )
                if found is not None:
                    column.replace(found)
                elif d.name in ("postgres", "redshift") and column.name in outputs:
                    raise InvalidInput(
                        f"In ORDER BY, {d.label} knows the output {column.name} only by itself, not in an expression."
                    )


def _input_column(
    name: str, select: exp.Select, schema: Schema, output: exp.Expression | None
) -> exp.Expression | None:
    """The column of a FROM item with this name. Columns merged by USING count as one."""
    owners = []
    joins = select.args.get("joins") or []
    items = [select.args["from_"].this, *(j.this for j in joins)] if select.args.get("from_") else []
    for item in items:
        alias = item.args.get("alias")
        listed = [c.name for c in alias.columns] if isinstance(alias, exp.TableAlias) else []
        inner = item
        if isinstance(item, exp.Table):
            inner = _with_query(item)
            if inner is None:
                listed = listed or list(schema[item.name].names)
        while isinstance(inner, (exp.Subquery, exp.Lateral)):
            inner = inner.this
        if not listed and isinstance(inner, exp.Query):
            listed = inner.named_selects
        if name in listed:
            owners.append(exp.column(name, table=item.alias_or_name))
    if len(owners) > 1:
        if isinstance(output, exp.Coalesce) and all(o in (output.this, *output.expressions) for o in owners):
            return output.copy()
        raise InvalidInput(f"In ORDER BY, {name} could be a column of several tables.")
    return owners[0] if owners else None


def _with_query(table: exp.Table) -> exp.Expression | None:
    """The WITH query that a name refers to, or None for a stored table."""
    if not is_cte(table):
        return None
    node = table.parent
    while node is not None:
        with_ = node.args.get("with_")
        for cte in with_.expressions if with_ else []:
            if cte.alias.lower() == table.name:
                return cte.this
        node = node.parent
    return None


def _stored_column(column: exp.Column, schema: Schema) -> tuple[str, Column] | None:
    """The stored column that a name refers to directly, if it does, with its table."""
    select = column.find_ancestor(exp.Select)
    while select is not None:
        items = [select.args["from_"].this] if select.args.get("from_") else []
        for item in [*items, *(j.this for j in select.args.get("joins") or [])]:
            if item.alias_or_name == column.table:
                stored = isinstance(item, exp.Table) and not is_cte(item) and column.name in schema[item.name].names
                return (item.name, schema[item.name].column(column.name)) if stored else None
        select = select.find_ancestor(exp.Select)
    return None


_UUID = re.compile(r"\{?([0-9a-f]{4}-?){8}\}?", re.IGNORECASE)


def _look_at_columns(
    tree: exp.Expression, schema: Schema, tables: frozenset[str]
) -> tuple[dict[str, str], set[tuple[str, str]]]:
    """Refuse columns that cannot be modelled, and write UUIDs the one way in which databases store them.

    Returns the new spellings, and which stored columns there are.
    """
    respelled: dict[str, str] = {}
    reads: set[tuple[str, str]] = set()
    foreign = [n for n in tree.find_all(exp.Literal) if n.is_string and not n.this.isascii()]
    for column in tree.find_all(exp.Column):
        found = _stored_column(column, schema) if column.table else None
        if found is None:  # the output of a subquery, most likely
            reads |= {(t, column.name) for t in tables if column.name in schema[t].names}
            continue
        table, c = found
        reads.add((table, c.name))
        if c.refused:
            raise InvalidInput(c.refused)
        if c.collation and foreign:
            raise InvalidInput(
                f"{column.sql()} has the collation {c.collation}, which has its own rules for letters like the ones in "
                f"{foreign[0].sql()}. They are not modelled."
            )
        test = column.find_ancestor(exp.EQ, exp.NEQ, exp.In)
        for n in list(test.find_all(exp.Literal)) if c.uuid and test is not None else []:
            if n.is_string and _UUID.fullmatch(n.this):
                digits = re.sub(r"[{}-]", "", n.this.lower())
                parts = (digits[:8], digits[8:12], digits[12:16], digits[16:20], digits[20:])
                respelled[n.this] = "-".join(parts)
                n.set("this", respelled[n.this])
    return respelled, reads


def _message(e: Exception) -> str:
    text = str(e).replace("\x1b[4m", "").replace("\x1b[0m", "")
    return text.splitlines()[0] if text else type(e).__name__

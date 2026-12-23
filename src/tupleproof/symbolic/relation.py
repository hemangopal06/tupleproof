"""Rows that may or may not exist, and the names an expression can see."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any

from sqlglot import exp

from .choice import Order
from .logic import Bool
from .value import V, alike

ColumnIndex = dict[tuple[str, str], int]


@dataclass(slots=True)
class Row:
    """A possible row: it is in the result exactly when ``present`` holds."""

    present: Bool
    cells: tuple[V, ...]


def absent(row: Row) -> Row:
    """The same columns with nothing in them. An empty result keeps one of these to say what types it has."""
    return Row(False, tuple(replace(c, null=True, lit=None) for c in row.cells))


@dataclass(slots=True)
class SortKey:
    value: V
    descending: bool
    nulls_first: bool


@dataclass
class Relation:
    """The result of a query, or a table, as a list of possible rows."""

    names: tuple[str, ...]
    rows: list[Row]
    #: No two present rows are equal. Lets the comparison use cheaper set reasoning.
    distinct: bool = False
    #: One list of sort keys per row, when the query has a final ORDER BY.
    order: list[list[SortKey]] | None = None


def align(a: Relation, b: Relation, widen: bool = False) -> tuple[Relation, Relation]:
    """Give matching columns of two relations one common type, as set operations require."""
    if not a.rows or not b.rows:
        return a, b
    both = [*a.rows, *b.rows]
    columns = [alike(list(c), widen) for c in zip(*(r.cells for r in both), strict=True)]
    cells = zip(*columns, strict=True) if columns else [()] * len(both)
    rows = [Row(r.present, tuple(c)) for r, c in zip(both, cells, strict=True)]
    k = len(a.rows)
    return Relation(a.names, rows[:k], a.distinct), Relation(b.names, rows[k:], b.distinct)


@dataclass(slots=True)
class GroupInput:
    """Everything the groups of one GROUP BY share: the rows going in."""

    contexts: list[Context]
    #: ``id(argument) -> its value on every input row``, so each argument is evaluated once.
    cache: dict[int, list[V]] = field(default_factory=dict)
    #: The same for an ORDER BY inside an aggregate.
    sort_keys: dict[int, list[list[SortKey]]] = field(default_factory=dict)
    #: The member lists of every group made so far, and the order for picking "any row" of a group.
    groups: list[list[Bool]] = field(default_factory=list)
    order: Order | None = None
    #: SQLite: with a MIN or MAX in the query, the other columns come from the row that holds it.
    led_by_extreme: bool = False


@dataclass(slots=True)
class Group:
    """One possible group. ``members[i]`` says whether input row ``i`` belongs to it."""

    source: GroupInput
    members: list[Bool]
    key_nodes: dict[int, V]
    key_columns: dict[tuple[str, str], V]
    #: Columns with one value per group, by functional dependency on the grouping keys.
    determined: set[tuple[str, str]]
    #: The input rows that share this group's key by construction. None for a grand total.
    twins: list[Context] | None
    #: All grouping expressions, and those this grouping set leaves out, for ``GROUPING()``.
    keys: list[exp.Expression] = field(default_factory=list)
    rolled_up: list[exp.Expression] = field(default_factory=list)


@dataclass(slots=True)
class Peers:
    """All rows a window function can look at, with their results cached per function."""

    rows: list[tuple[Bool, Context]]
    cache: dict[int, list[V]] = field(default_factory=dict)
    #: Windows with the same PARTITION BY and ORDER BY share one sort, so ties fall the same way.
    orders: dict[str, Order] = field(default_factory=dict)


@dataclass(slots=True)
class Context:
    """What an expression can refer to while it is evaluated for one row."""

    index: ColumnIndex
    cells: tuple[V, ...]
    outer: Context | None = None
    #: The condition under which this row exists, used to decide whether an error is reachable.
    live: Bool = True
    group: Group | None = None
    aliases: dict[str, V] | None = None
    peers: Peers | None = None
    position: int = 0
    depth: int = 0


def column_key(c: exp.Column) -> tuple[str, str]:
    return c.table, c.name


def is_query(node: Any) -> bool:
    return isinstance(node, (exp.Select, exp.SetOperation, exp.Subquery))

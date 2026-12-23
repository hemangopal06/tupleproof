"""A cheap proof for the easy case: the queries are the same once spelling is ignored.

Table aliases, the names of the output columns, brackets, and the order of AND, OR and ``=`` do not
change a result. If the two queries are identical without those choices they match on databases of
*any* size, which is stronger than anything the solver can say. So this has to be right: every step
below either renames all uses of a name alike, or gives up and leaves the pair to the solver.
"""

from __future__ import annotations

from collections.abc import Iterator

from sqlglot import exp

from .parse import Query

#: Starts every name invented here. No query may contain it, so no invented name can meet a real one.
MARK = "\ue000"

#: What can stand in AND and OR without ever failing. Around anything else their order may matter:
#: ``x <> 0 AND 1 / x > 1`` is not ``1 / x > 1 AND x <> 0`` in a database that stops at the zero.
_NEVER_FAILS = (
    exp.Column, exp.Identifier, exp.Literal, exp.Null, exp.Boolean, exp.Paren, exp.And, exp.Or, exp.Not, exp.Is,
    exp.EQ, exp.NEQ, exp.LT, exp.LTE, exp.GT, exp.GTE, exp.Between, exp.In, exp.Like, exp.NullSafeEQ, exp.NullSafeNEQ,
)  # fmt: skip


def same_text(a: Query, b: Query) -> bool:
    if MARK in a.text or MARK in b.text:
        return False
    x, y = canonical(a), canonical(b)
    return x is not None and x == y


def canonical(q: Query) -> str | None:
    """The query without its arbitrary choices, or None when a name is used in a way this does not follow."""
    tree = q.qualified.copy()
    names: dict[str, str] = {}
    for alias in list(tree.find_all(exp.TableAlias)):
        if isinstance(alias.parent, exp.CTE) or not isinstance(alias.this, exp.Identifier):
            continue  # the name of a WITH query stays, and has to be the same in both
        new = names.setdefault(alias.name, f"{MARK}{len(names)}")
        alias.set("this", exp.to_identifier(new))
    for column in list(tree.find_all(exp.Column)):
        if column.table in names:
            column.set("table", exp.to_identifier(names[column.table]))
        elif not column.table and column.name in names:
            return None  # possibly the whole row of that table
    if isinstance(tree, exp.Select) and not _forget_output_names(tree):
        return None
    return _text(tree)


def _forget_output_names(select: exp.Select) -> bool:
    """``a AS total`` and ``a AS net`` are the same column. But ``ORDER BY total`` must keep meaning it,
    so a reference to an output is replaced by its position first. False if a reference is hard to place."""
    place = {e.alias_or_name: k for k, e in reversed(list(enumerate(select.expressions)))}
    for key in ("expressions", "distinct", "where", "group", "having", "qualify", "windows", "order"):
        for column, inside in _loose_columns(select.args.get(key)):
            if column.name in place:
                if inside or key == "expressions":
                    return False
                column.set("this", exp.to_identifier(f"{MARK}output {place[column.name]}"))
    select.set("expressions", [e.unalias() for e in select.expressions])
    return True


def _loose_columns(clause: object, inside: bool = False) -> Iterator[tuple[exp.Column, bool]]:
    """Every column named without its table, and whether it stands in a query within the clause."""
    if isinstance(clause, list):
        for part in clause:
            yield from _loose_columns(part, inside)
    elif isinstance(clause, exp.Column):
        if not clause.table:
            yield clause, inside
    elif isinstance(clause, exp.Expression):
        for part in list(clause.args.values()):
            yield from _loose_columns(part, inside or isinstance(clause, exp.Query))


def _text(node: exp.Expression) -> str:
    """A string in which equivalent spellings coincide. Never parsed back, only compared."""
    while isinstance(node, exp.Paren):
        node = node.this
    if isinstance(node, (exp.And, exp.Or)):
        kind = type(node)
        operands: list[exp.Expression] = []

        def gather(n: exp.Expression) -> None:
            while isinstance(n, exp.Paren):
                n = n.this
            if type(n) is kind:
                gather(n.left)
                gather(n.right)
            else:
                operands.append(n)

        gather(node)
        texts = [_text(n) for n in operands]
        if all(isinstance(part, _NEVER_FAILS) for n in operands for part in n.walk()):
            texts.sort()
        return f"{kind.__name__}({', '.join(texts)})"
    if isinstance(node, (exp.EQ, exp.NEQ)):
        return f"{type(node).__name__}({', '.join(sorted((_text(node.left), _text(node.right))))})"
    if isinstance(node, (exp.LT, exp.LTE, exp.GT, exp.GTE)):
        small, large = (node.left, node.right) if isinstance(node, (exp.LT, exp.LTE)) else (node.right, node.left)
        return f"{'LT' if isinstance(node, (exp.LT, exp.GT)) else 'LTE'}({_text(small)}, {_text(large)})"
    parts = []
    for key in sorted(node.args):
        value = node.args[key]
        if value is None or value is False or value == []:
            continue
        items = value if isinstance(value, list) else [value]
        shown = [_text(v) if isinstance(v, exp.Expression) else repr(v) for v in items]
        parts.append(f"{key}=[{'; '.join(shown)}]")
    return f"{type(node).__name__}({', '.join(parts)})"

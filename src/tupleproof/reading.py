"""Texts that the database reads differently from the parser.

The parser reads the SQL of thirty databases with one grammar and is generous about it. Where it guesses wrong,
everything after it is right about another query. So what it is known to misread is refused here, going by the words
themselves. ``tests/test_reading.py`` compares the two readings.
"""

from __future__ import annotations

import re
from itertools import pairwise

import sqlglot
from sqlglot import exp
from sqlglot.tokens import Token, TokenType

from .dialects import Dialect
from .errors import InvalidInput
from .foreign import LACKS

_COMPARISONS = (
    exp.EQ, exp.NEQ, exp.NullSafeEQ, exp.NullSafeNEQ, exp.LT, exp.LTE, exp.GT, exp.GTE, exp.Is, exp.In, exp.Between,
    exp.Like, exp.ILike, exp.SimilarTo, exp.Glob, exp.RegexpLike, exp.RegexpILike,
)  # fmt: skip
_K = TokenType
_KIND = {
    **dict.fromkeys((_K.EQ, _K.NEQ, _K.NULLSAFE_EQ), "equal"),
    **dict.fromkeys((_K.LT, _K.LTE, _K.GT, _K.GTE), "less"),
    **dict.fromkeys((_K.IN, _K.LIKE, _K.ILIKE, _K.RLIKE, _K.IRLIKE, _K.GLOB, _K.SIMILAR_TO), "range"),
    **dict.fromkeys((_K.ISNULL, _K.NOTNULL), "test"),
    _K.BETWEEN: "between",
}
_TESTED = {_K.NULL, _K.TRUE, _K.FALSE, _K.UNKNOWN}
_OPENS = {_K.L_PAREN, _K.L_BRACKET, _K.L_BRACE, _K.CASE}
_CLOSES = {_K.R_PAREN, _K.R_BRACKET, _K.R_BRACE, _K.END}
_ENDS = {
    _K.AND, _K.OR, _K.XOR, _K.DAMP, _K.COMMA, _K.SEMICOLON, _K.SELECT, _K.FROM, _K.WHERE, _K.ON, _K.USING, _K.HAVING,
    _K.QUALIFY, _K.GROUP_BY, _K.ORDER_BY, _K.PARTITION_BY, _K.LIMIT, _K.OFFSET, _K.UNION, _K.EXCEPT, _K.INTERSECT,
    _K.JOIN, _K.STRAIGHT_JOIN, _K.WHEN, _K.THEN, _K.ELSE, _K.WINDOW, _K.ROWS, _K.RANGE,
}  # fmt: skip
#: Pairs that every database reads from left to right, like the parser: ``a = b IS NULL``, ``a < b = c``.
_CLEAR = {(k, "test") for k in ("equal", "less", "range", "between", "test")} | {
    ("equal", "equal"), ("less", "equal"), ("less", "less"), ("test", "equal"), ("range", "equal"),
}  # fmt: skip


def check_reading(text: str, raw: exp.Expression, d: Dialect, label: str) -> None:
    """Refuse what the parser misreads, and write out in ``raw`` what a rendered text would leave open."""
    tokens = sqlglot.tokenize(text, read=d.name)
    if d.name == "mysql" and any(c.startswith(("!", "M!")) for t in tokens for c in t.comments):
        raise InvalidInput(f"The {label} has a comment that MySQL runs, /*! ... */. Write its SQL out, or remove it.")
    _refuse_foreign(tokens, d, label)
    _refuse_foreign_joins(raw, d, label)
    _drop_hints(raw, label)
    inner = [n for n in raw.find_all(*_COMPARISONS) if isinstance(_around(n), _COMPARISONS)]
    if inner:
        _refuse_unclear_order(tokens, d, label)
    for n in inner:
        part = n.parent if isinstance(n.parent, exp.Not) else n
        if isinstance(part.parent, _COMPARISONS):
            part.replace(exp.paren(part))
    if d.name == "sqlite":
        _spell_truth_tests(raw)
    if d.name in ("mysql", "snowflake"):  # FROM dual is a way to say that there is no table
        for source in list(raw.find_all(exp.From)):
            table = source.this
            if isinstance(table, exp.Table) and table.name == "dual" and not (table.alias or table.this.quoted):
                source.pop()


def _around(n: exp.Expression) -> exp.Expression | None:
    outer = n.parent
    while isinstance(outer, (exp.Paren, exp.Not)):
        outer = outer.parent
    return outer


def _refuse_foreign(tokens: list[Token], d: Dialect, label: str) -> None:
    """The parser knows the functions of every database, and would translate one that this database does not have."""
    lacks = LACKS.get(d.name, frozenset())
    kinds = [t.token_type for t in tokens]
    for k, (name, after) in enumerate(pairwise(tokens)):
        quoted = name.token_type in (TokenType.STRING, TokenType.IDENTIFIER)
        if quoted or after.token_type is not TokenType.L_PAREN or name.text.upper() not in lacks:
            continue
        depth, end = 0, k + 1
        while end < len(kinds):
            depth += (kinds[end] is TokenType.L_PAREN) - (kinds[end] is TokenType.R_PAREN)
            if depth == 0:
                break
            end += 1
        defines = kinds[end + 1 : end + 3] == [TokenType.ALIAS, TokenType.L_PAREN]  # WITH month(m) AS (
        if not defines and (k == 0 or kinds[k - 1] not in (TokenType.ALIAS, TokenType.DOT, TokenType.DCOLON)):
            raise InvalidInput(
                f"The {label} calls {name.text.upper()}, a function that {d.label} does not have. If you have defined "
                "one of that name, the check cannot know what it does."
            )


def _refuse_foreign_joins(raw: exp.Expression, d: Dialect, label: str) -> None:
    """To MySQL, ``a FULL JOIN b USING (id)`` is an inner join of b with a, which it calls "full" from then on."""
    for join in raw.find_all(exp.Join):
        full = d.name == "mysql" and join.side == "FULL"
        half = d.name != "duckdb" and join.kind in ("SEMI", "ANTI")
        if full or half:
            word = join.side if full else join.kind
            raise InvalidInput(
                f"The {label} uses {word} JOIN, which {d.label} does not have. It would take {word} for a second name "
                "of the table before it."
            )


def _spell_truth_tests(raw: exp.Expression) -> None:
    """In SQLite, and only there, ``x IS NOT DISTINCT FROM TRUE`` means ``x IS TRUE``, and 2 is."""
    for n in list(raw.find_all(exp.NullSafeEQ, exp.NullSafeNEQ)):
        if isinstance(n.expression.unnest(), exp.Boolean):
            test = exp.Is(this=n.this, expression=n.expression.unnest())
            n.replace(exp.Not(this=test) if isinstance(n, exp.NullSafeNEQ) else test)


def _drop_hints(raw: exp.Expression, label: str) -> None:
    """``/*+ NO_MERGE(t) */`` says how to run a query. One hint can change what it returns."""
    for hint in list(raw.find_all(exp.Hint)):
        if re.search(r"(?i)\bset_var\b", hint.sql()):
            raise InvalidInput(
                f"The {label} changes a setting of the server with SET_VAR, which can change its answer."
            )
        hint.pop()


def _refuse_unclear_order(tokens: list[Token], d: Dialect, label: str) -> None:
    """Two comparisons in a row, as in ``a = b < c``. MySQL compares ``a = b`` first, and the parser ``b < c``."""
    ends = _ENDS | ({TokenType.DPIPE} if d.name == "mysql" else set())
    before: list[str | None] = [None]  # the last comparison on each level of parentheses, if nothing has ended it
    open_ranges = [0]  # BETWEENs that still wait for their AND
    for k, t in enumerate(tokens):
        kind = t.token_type
        previous = tokens[k - 1].token_type if k else None
        if kind in _OPENS:
            before.append(None)
            open_ranges.append(0)
        elif kind in _CLOSES and len(before) > 1:
            before.pop()
            open_ranges.pop()
        elif kind is TokenType.AND and open_ranges[-1]:
            open_ranges[-1] -= 1
        elif kind in ends and not (kind is TokenType.FROM and previous is TokenType.DISTINCT and before[-1]):
            before[-1] = None
            open_ranges[-1] = 0
        elif kind is TokenType.IS or kind in _KIND:
            now = _KIND.get(kind)
            if now is None:
                after = tokens[k + 1 : k + 3]
                word = after[1:] if after and after[0].token_type is TokenType.NOT else after
                now = "test" if word and word[0].token_type in _TESTED else "is"
            if before[-1] is not None and (before[-1], now) not in _CLEAR:
                raise InvalidInput(
                    f"The {label} compares the result of a comparison, near {t.text.upper()} on line {t.line}, and "
                    "databases disagree on which of the two comes first. Put parentheses around one of them."
                )
            before[-1] = now
            open_ranges[-1] += now == "between"

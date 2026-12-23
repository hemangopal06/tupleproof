"""DuckDB, used two ways: to replay one counterexample, and to search thousands at once.

**Replay** builds the tables under their real names and runs the two queries as written. This is
the ground truth a user can repeat by hand.

**Search** needs volume. Creating, filling and querying one small database costs about 4 ms, almost
all of it overhead. So many databases are stored in the same tables, told apart by a ``__db``
column, and each query is wrapped in a lateral join::

    SELECT d.__db, q.*
    FROM __dbs AS d, LATERAL (<the query, reading only rows of database d>) AS q

DuckDB rewrites the correlated subquery into joins and answers for every database in one pass.
"""

from __future__ import annotations

import datetime as dt
import re
import threading
from collections.abc import Callable, Collection, Iterable, Iterator
from contextlib import contextmanager, suppress
from decimal import Decimal
from typing import Any

import duckdb
import sqlglot
from sqlglot import exp
from sqlglot.errors import ErrorLevel, SqlglotError
from sqlglot.optimizer.annotate_types import TypeAnnotator, annotate_types

from ..data import Database, insert_script, parents_first, quoted
from ..dialects import READS_TEXT, YEAR_2000, Dialect
from ..errors import EngineError, InvalidInput, TupleproofError
from ..parse import Query, is_cte, parse_query
from ..schema import STORAGE, Column, Schema, family_of, tick_of
from ..types import T
from .results import Result, Row

VERSION = duckdb.__version__
Error = duckdb.Error
#: Stands in for a result when the database breaks one of the schema's CHECK constraints.
BROKEN = "the data violates a CHECK constraint"

_DATED = {exp.DataType.Type.DATE, exp.DataType.Type.DATETIME, exp.DataType.Type.TIMESTAMP}
_NOT_TEXT = {
    *exp.DataType.NUMERIC_TYPES,
    *exp.DataType.TEMPORAL_TYPES,
    exp.DataType.Type.TIME,
    exp.DataType.Type.BOOLEAN,
}

_CONFIG: dict[str, Any] = {
    "threads": 1,
    "memory_limit": "512MB",
    "max_temp_directory_size": "0MB",
    "enable_external_access": "false",
    "autoinstall_known_extensions": "false",
    "autoload_known_extensions": "false",
}


def _connect(ignore_case: bool = False) -> duckdb.DuckDBPyConnection:
    """An in-memory database that cannot touch files, the network, or its own settings."""
    c = duckdb.connect(":memory:", config=dict(_CONFIG))
    if ignore_case:
        c.execute("SET default_collation = 'nocase.noaccent'")
    with suppress(duckdb.Error):  # not known where time zones are left out, as in the browser
        c.execute("SET TimeZone = 'UTC'")
    c.execute("SET lock_configuration = true")
    return c


@contextmanager
def _time_limit(c: duckdb.DuckDBPyConnection, seconds: float) -> Iterator[None]:
    timer = threading.Timer(seconds, c.interrupt)
    timer.daemon = True
    with suppress(RuntimeError):  # no threads in a browser, where the page stops the worker instead
        timer.start()
    try:
        yield
    finally:
        timer.cancel()


def lower(query: Query, schema: Schema, now: dt.datetime) -> exp.Expression:
    """The query as DuckDB should run it, keeping the meaning it has in its own dialect."""
    if query.dialect.name == "duckdb":
        tree = query.raw.copy()
    else:
        tree = query.qualified.copy()
        if query.dialect.loose_group_by:
            _pick_first(tree, query.dialect)
        _make_text(tree)
        try:
            tree = _typed(tree, schema, query.dialect)
        except SqlglotError as e:  # pragma: no cover - qualify has already accepted the query
            raise EngineError(str(e)) from e
        if query.dialect.booleans_are_numbers:
            _count_booleans(tree)
        if query.dialect.dates_are_numbers:
            _spell_out_dates(tree)
        _spell_out_rows(tree)
        _level(tree, query.dialect)
        _spell_out_numbers(tree)
        _spell_out_times(tree, query.dialect)
        _spell_out_text(tree, query.dialect)
        _spell_out_bad_input(tree, query.dialect)
        _spell_out_rounding(tree)
        for n in tree.find_all(exp.DataType):
            if n.this == exp.DataType.Type.FLOAT:  # no 66.66999816894531 where 66.67 was meant
                n.set("this", exp.DataType.Type.DOUBLE)
        for n in tree.find_all(exp.Div):
            if "integer_division" in n.meta:
                n.set("typed", n.meta["integer_division"])
                for side in (n.left, n.right):
                    side.type = exp.DataType.build("BIGINT" if n.meta["integer_division"] else "DOUBLE")
    return _freeze_clock(tree, now)


def _typed(tree: exp.Expression, schema: Schema, d: Dialect) -> exp.Expression:
    """Write its type onto every expression.

    To sqlglot ``SUM(a = b)`` is a boolean, and so is a third of it. Where a test is 0 or 1, both are numbers.
    """
    kinds = meets = None
    if d.booleans_are_numbers:
        known = sqlglot.Dialect.get_or_raise(d.name)
        kinds = {**known.EXPRESSION_METADATA}
        for kind in (exp.Sum, *_COUNTS):
            if "annotator" in kinds.get(kind, {}):
                kinds[kind] = {"annotator": _number(kinds[kind]["annotator"])}
        meets = {**(known.COERCES_TO or TypeAnnotator.COERCES_TO)}
        meets[exp.DataType.Type.BOOLEAN] = set(exp.DataType.NUMERIC_TYPES)
    return annotate_types(
        tree, schema=schema.for_sqlglot(), expression_metadata=kinds, coerces_to=meets, dialect=d.for_resolving
    )


def _number(usual: Callable[..., Any]) -> Callable[..., Any]:
    def annotate(annotator: TypeAnnotator, n: exp.Expression) -> exp.Expression:
        usual(annotator, n)
        if _is_a(n, _BOOLEAN):
            n.type = exp.DataType.build("BIGINT")
        return n

    return annotate


def _inner_first(tree: exp.Expression, *kinds: type[exp.Expression]) -> list[exp.Expression]:
    """From the inside out. A node is replaced by something with a copy of it, and a change to the original is lost."""
    return list(tree.find_all(*kinds) if kinds else tree.walk())[::-1]


def _put(n: exp.Expression, made: exp.Expression) -> None:
    """Put ``made`` in place of ``n``. What is known about the type stays known."""
    if made.type is None:
        made.type = n.type
    n.replace(made)


def _make_text(tree: exp.Expression) -> None:
    """In MySQL ``COALESCE(price, '0')`` is text. DuckDB would read the ``'0'`` as a number instead."""
    for n in _inner_first(tree):
        if n.meta.get("becomes_text"):
            made = exp.cast(n.copy(), "VARCHAR")
            made.meta.update(made.this.meta)  # how the number is written
            made.this.meta.clear()
            del made.meta["becomes_text"]
            _put(n, made)


def _is_a(n: exp.Expression, kinds: Collection[exp.DataType.Type]) -> bool:
    return n.type is not None and n.type.this in kinds


def _side_by_side(n: exp.Expression) -> list[list[exp.Expression]]:
    """The values that meet in this expression, because they are compared, or because one of them is taken."""

    def values(x: exp.Expression) -> list[exp.Expression]:
        inner = (
            x.this.unnest() if isinstance(x, (exp.Any, exp.All)) else x.unnest() if isinstance(x, exp.Subquery) else x
        )
        return [y.unalias() for y in inner.selects[:1]] if isinstance(inner, exp.Query) else [x]

    if isinstance(n, exp.Case):
        branches = n.args["ifs"]
        compared = [n.this, *(x.this for x in branches)] if n.this is not None else []
        taken = [*(x.args["true"] for x in branches), n.args.get("default")]
        return [compared, [x for x in taken if x is not None]]
    if isinstance(n, exp.If):
        return [[x for x in (n.args.get("true"), n.args.get("false")) if x is not None]]
    return [[y for x in n.iter_expressions() for y in values(x)]]


_COMPARES = (
    exp.EQ, exp.NEQ, exp.LT, exp.LTE, exp.GT, exp.GTE, exp.NullSafeEQ, exp.NullSafeNEQ, exp.Between, exp.In, exp.Nullif,
)  # fmt: skip
#: What puts two rows in order, and what it asks of the columns before the last one.
_STRICT = {exp.LT: exp.LT, exp.LTE: exp.LT, exp.GT: exp.GT, exp.GTE: exp.GT}
_COMPUTES = (exp.Add, exp.Sub, exp.Mul, exp.Div, exp.IntDiv, exp.Mod)
_CHOOSES = (exp.Case, exp.If, exp.Coalesce, exp.Greatest, exp.Least)
_BOOLEAN = {exp.DataType.Type.BOOLEAN}
#: What computes with numbers, and takes a test for one in MySQL and SQLite.
_COUNTS = (
    exp.Avg, exp.Add, exp.Sub, exp.Mul, exp.Div, exp.IntDiv, exp.Mod, exp.Neg,
    exp.Abs, exp.Round, exp.Floor, exp.Ceil, exp.Sign,
)  # fmt: skip
#: How long the text of each is, without and with a fraction of a second.
_LENGTHS = {**dict.fromkeys(_DATED, (19, 26)), exp.DataType.Type.DATE: (10,), exp.DataType.Type.TIME: (8, 15)}
_TIMES = _LENGTHS.keys()
#: The units of TIMESTAMPDIFF that MySQL counts in whole months.
_MONTHS = {"MONTH": 1, "QUARTER": 3, "YEAR": 12}
_QUOTED_WHOLE = r"\s*[+-]?[0-9]+\s*"
_QUOTED_NUMBER = r"\s*[+-]?(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?\s*"


def _is_text_to_sqlite(dated: list[exp.Expression], values: list[exp.Expression]) -> bool:
    """SQLite compares texts, and ``'09:00'`` is not ``'09:00:00'``. That matters when they are written differently."""
    lengths = {_LENGTHS[x.type.this] for x in dated if x.type is not None}
    quoted = [len(x.name) for x in values if isinstance(x, exp.Literal) and x.is_string]
    return len(lengths) > 1 or any(size not in written for size in quoted for written in lengths)


def _level(tree: exp.Expression, d: Dialect) -> None:
    """Let values of different types meet as they do in the dialect. DuckDB is stricter, and rounds ``'1.5'`` to 2."""
    for n in _inner_first(tree, *_COMPARES, *_COMPUTES, *_CHOOSES):
        for k, values in enumerate(_side_by_side(n)):
            if any(isinstance(x, exp.Interval) for x in values):
                continue
            chosen = isinstance(n, _CHOOSES) and not (isinstance(n, exp.Case) and k == 0)
            numeric = isinstance(n, _COMPUTES) or any(_is_a(x, exp.DataType.NUMERIC_TYPES) for x in values)
            if d.name == "mysql" and not chosen and any(_is_a(x, _BOOLEAN) for x in values):
                numeric = numeric or any(_is_a(x, exp.DataType.TEXT_TYPES) for x in values)
            dated = [x for x in values if _is_a(x, _TIMES)]
            if d.keeps_stored_types and _is_text_to_sqlite(dated, values):
                for x in dated:
                    x.replace(exp.cast(x.copy(), "VARCHAR"))
                continue
            for x in values:
                quoted = isinstance(x, exp.Literal) and x.is_string
                if d.booleans_are_numbers and numeric and _is_a(x, _BOOLEAN):
                    x.replace(exp.cast(x.copy(), "INT"))
                elif d.name == "mysql" and numeric and not chosen and _is_a(x, exp.DataType.TEXT_TYPES):
                    x.replace(exp.cast(x.copy(), "DOUBLE"))
                elif quoted and numeric and d.name in ("postgres", "redshift"):
                    whole = any(_is_a(y, exp.DataType.INTEGER_TYPES) for y in values)
                    if not re.fullmatch(_QUOTED_WHOLE if whole else _QUOTED_NUMBER, x.name):
                        raise EngineError(f"{d.label} does not take {x.sql()} for a number here")
                    x.replace(exp.Literal.number(format(Decimal(x.name.strip()), "f")))
                elif quoted and isinstance(n, exp.Nullif) and d.name in ("postgres", "redshift"):
                    other = n.expression if x is n.this else n.this
                    if isinstance(other, (exp.DateTrunc, exp.TimestampTrunc)):
                        x.replace(exp.cast(x.copy(), "TIMESTAMP"))
                    elif _is_a(other, _TIMES | _BOOLEAN):
                        x.replace(exp.cast(x.copy(), other.type))


def _spell_out_rows(tree: exp.Expression) -> None:
    """``(a, b) IN ((1, 2), (3, 4))`` one column at a time. DuckDB compares whole rows with NULL as a value."""

    def pairs(x: exp.Expression, y: exp.Expression) -> list[tuple[exp.Expression, exp.Expression]]:
        if not (isinstance(x, exp.Tuple) and isinstance(y, exp.Tuple)) or len(x.expressions) != len(y.expressions):
            raise EngineError("Rows of different widths cannot be compared.")
        return list(zip(x.expressions, y.expressions, strict=True))

    def equal(x: exp.Tuple, y: exp.Expression) -> exp.Expression:
        return exp.paren(exp.and_(*(exp.EQ(this=a.copy(), expression=b.copy()) for a, b in pairs(x, y))))

    for n in _inner_first(tree, *_STRICT):
        if not isinstance(n.this, exp.Tuple) and not isinstance(n.expression, exp.Tuple):
            continue
        *before, (a, b) = pairs(n.this, n.expression)
        test: exp.Expression = type(n)(this=a.copy(), expression=b.copy())
        for a, b in reversed(before):  # (a, b) > (1, 2) is a > 1 OR (a = 1 AND b > 2)
            tied = exp.and_(exp.EQ(this=a.copy(), expression=b.copy()), test)
            test = exp.paren(exp.or_(_STRICT[type(n)](this=a.copy(), expression=b.copy()), exp.paren(tied)))
        _put(n, test)
    for n in _inner_first(tree, exp.EQ, exp.NEQ, exp.In):
        if not isinstance(n.this, exp.Tuple) or n.args.get("query"):
            continue
        listed = n.expressions if isinstance(n, exp.In) else [n.expression]
        test = exp.paren(exp.or_(*(equal(n.this, e) for e in listed)))
        turned = isinstance(n, exp.NEQ) != bool(n.args.get("negate"))
        _put(n, exp.paren(exp.Not(this=test)) if turned else test)


def _spell_out_text(tree: exp.Expression, d: Dialect) -> None:
    """LIKE, SUBSTRING, and values written as text, by the rules of the dialect."""
    for n in _inner_first(tree, exp.Greatest, exp.Least) if d.ignores_case else ():
        texts = [n.this, *n.expressions]
        if any(_is_a(x, exp.DataType.TEXT_TYPES) for x in texts):  # DuckDB's own GREATEST minds upper and lower case
            if len(texts) > 4:
                raise EngineError(f"{n.key} of more than four texts")
            best, beats = texts[0].copy(), exp.GT if isinstance(n, exp.Greatest) else exp.LT
            for x in texts[1:]:
                better = exp.If(this=beats(this=x.copy(), expression=best.copy()), true=x.copy())
                best = exp.Case(ifs=[better], default=best)
            known = exp.and_(*(exp.Not(this=exp.Is(this=x.copy(), expression=exp.Null())) for x in texts))
            _put(n, exp.Case(ifs=[exp.If(this=known, true=best)]))
    for n in _inner_first(tree, exp.Like, exp.ILike):
        if d.like_ignores_case and isinstance(n, exp.Like):
            turned = exp.ILike(**n.args)
            _put(n, turned)
            n = turned
        fixed = isinstance(n.expression, exp.Literal) and "\\" not in n.expression.name
        if d.like_escape and not fixed and not isinstance(n.parent, exp.Escape):
            marked = exp.Escape(this=n.copy(), expression=exp.Literal.string(d.like_escape))
            _put(n, marked)
    for n in _inner_first(tree, exp.Substring):
        start = n.args.get("start")
        whole = isinstance(start, exp.Literal) and start.name.isdigit() and start.name != "0"
        if start is None or whole:
            continue
        zero, one = exp.Literal.number(0), exp.Literal.number(1)
        if d.name == "mysql":  # nothing starts at 0
            nothing = exp.If(
                this=exp.EQ(this=start.copy(), expression=zero),
                true=exp.Left(this=n.this.copy(), expression=zero.copy()),
            )
            _put(n, exp.Case(ifs=[nothing], default=n.copy()))
        elif d.name in ("postgres", "redshift"):  # counts from the left also below 1
            length = n.args.get("length")
            if length is not None:
                end = exp.paren(exp.Add(this=exp.paren(start.copy()), expression=exp.paren(length.copy())))
                n.set("length", _call("GREATEST", exp.Sub(this=end, expression=_call("GREATEST", start, one)), zero))
            n.set("start", _call("GREATEST", start, one))
    for n in _inner_first(tree, *READS_TEXT):  # LEFT(day, 7) is fine in MySQL, and DuckDB insists on text
        for part in filter(None, map(n.args.get, READS_TEXT[type(n)])):
            while isinstance(part, (exp.Order, exp.Distinct)):  # inside GROUP_CONCAT
                part = part.this or part.expressions[0]
            if part.type is not None and part.type.this in _NOT_TEXT:
                part.replace(exp.cast(part.copy(), "VARCHAR"))
    _spell_out_patterns(tree, d)
    for n in _inner_first(tree, exp.FindInSet):
        place = "LIST_POSITION(STRING_SPLIT(LOWER(texts), ','), LOWER(x))"
        found = f"CASE WHEN texts = '' THEN 0 ELSE COALESCE({place}, 0) END"
        _put(
            n, _filled(f"CASE WHEN x IS NOT NULL AND texts IS NOT NULL THEN {found} END", x=n.this, texts=n.expression)
        )
    for n in _inner_first(tree, exp.SubstringIndex):
        k = n.args["count"].sql()
        if not re.fullmatch(r"-?\d+", k):
            raise EngineError("SUBSTRING_INDEX with a varying count")
        if n.args["delimiter"].name == "" and n.args["delimiter"].is_string:
            _put(n, exp.Left(this=n.this.copy(), expression=exp.Literal.number(0)))
            continue
        part = f"[1:{k}]" if int(k) >= 0 else f"[{k}:]"
        _put(n, _filled(f"ARRAY_TO_STRING(STRING_SPLIT(x, cut){part}, cut)", x=n.this, cut=n.args["delimiter"]))
    if d.name in ("postgres", "redshift"):
        for n in _inner_first(tree, exp.Concat):  # CONCAT(TRUE) is 't', though TRUE || '' is 'true'
            for part in list(n.expressions):
                if part.type is not None and part.type.is_type("boolean"):
                    part.replace(exp.Left(this=exp.cast(part.copy(), "VARCHAR"), expression=exp.Literal.number(1)))
        for n in tree.find_all(exp.TimeToStr):
            unread = re.sub(r"%-?[A-Za-z]", "", n.args["format"].name) if n.args.get("format") else ""
            if re.search("[A-Za-z]", unread):  # PostgreSQL knows Mon, Q, IW, FMDay and many more
                raise EngineError(f"DuckDB has no counterpart for part of this format: {to_sql(n)}")
    for n in tree.find_all(exp.Concat):  # sqlglot would write CONCAT(x) as x
        if len(n.expressions) == 1:
            n.append("expressions", exp.Literal.string(""))
    for n in _inner_first(tree):
        if n.meta.get("unsure_text"):
            raise EngineError(f"{d.label} writes this as text with decimal places that are not certain: {to_sql(n)}")
        to_text = isinstance(n, (exp.Cast, exp.TryCast)) and n.args["to"].this in exp.DataType.TEXT_TYPES
        value = n.this if to_text else n
        if n.meta.pop("written_as_number", False):
            value.replace(exp.cast(value.copy(), "BIGINT"))
        elif "places" in n.meta:
            value.replace(exp.cast(value.copy(), f"DECIMAL(38, {n.meta.pop('places')})"))
        elif "second_places" in n.meta:
            places = n.meta.pop("second_places")
            shown = places + 1 if places else 0  # with the point
            if value.type is not None and value.type.is_type("time"):
                since = exp.Add(this=exp.cast(exp.Literal.string("2000-01-01"), "DATE"), expression=value.copy())
                text, shown = _call("STRFTIME", since, "%H:%M:%S.%f"), shown + 8
            else:
                text, shown = _call("STRFTIME", value, "%Y-%m-%d %H:%M:%S.%f"), shown + 19
            value.replace(exp.Left(this=text, expression=exp.Literal.number(shown)))
        elif n.meta.pop("float_text", False):
            number = exp.cast(value.copy(), "DOUBLE")
            if d.name == "sqlite":
                value.replace(exp.cast(number, "VARCHAR"))
                continue
            # 3.0 is written 3
            whole = exp.EQ(this=number.copy(), expression=_call("TRUNC", number))
            small = exp.LT(this=_call("ABS", number), expression=exp.Literal.number(10**15))
            value.replace(
                exp.Case(
                    ifs=[exp.If(this=exp.and_(whole, small), true=exp.cast(exp.cast(number, "BIGINT"), "VARCHAR"))],
                    default=exp.cast(number.copy(), "VARCHAR"),
                )
            )
    for n in _inner_first(tree, exp.Length):
        if n.args.get("binary"):  # MySQL counts bytes
            _put(n, _call("STRLEN", n.this))
    for n in _inner_first(tree, exp.Cast, exp.TryCast):
        kind = n.args["to"]
        if kind.this in exp.DataType.TEXT_TYPES and kind.expressions and d.name != "sqlite":
            if d.pads_char and kind.this in (exp.DataType.Type.CHAR, exp.DataType.Type.NCHAR):
                raise EngineError(f"{d.label} pads CHAR with spaces")
            _put(n, exp.Left(this=exp.cast(n.this.copy(), "VARCHAR"), expression=kind.expressions[0].this.copy()))


def _spell_out_patterns(tree: exp.Expression, d: Dialect) -> None:
    """Looking for something in a text. MySQL takes ``a`` and ``A`` for the same there, as ``=`` does."""
    if d.name not in ("postgres", "mysql"):
        return
    ignore = "i" if d.ignores_case else ""
    for n in _inner_first(tree, exp.StrPosition) if d.ignores_case else ():
        if not any(v is not None for k, v in n.args.items() if k not in ("this", "substr")):
            # LOCATE ignores case, but not accents.
            _put(n, _filled("STRPOS(LOWER(x) COLLATE C, LOWER(part))", x=n.this, part=n.args["substr"]))
    for n in _inner_first(tree, exp.RegexpLike, exp.RegexpReplace, exp.RegexpSubstr):
        flags = n.args.get("flag") or n.args.get("modifiers") or n.args.get("parameters")
        given = flags.name if isinstance(flags, exp.Literal) else "" if flags is None else "?"
        known = {"this", "expression", "replacement", "flag", "modifiers", "parameters", "single_replace"}
        if any(v is not None and k not in known for k, v in n.args.items()) or set(given) - set("gi"):
            raise EngineError(f"DuckDB has no counterpart for this: {to_sql(n)}")
        parts = {"x": n.this, "pattern": n.expression}
        if isinstance(n, exp.RegexpLike):
            made = _filled(f"REGEXP_MATCHES(x, pattern, '{ignore or given or 'c'}')", **parts)
        elif isinstance(n, exp.RegexpSubstr):
            made = _filled(
                f"CASE WHEN REGEXP_MATCHES(x, pattern, '{ignore or 'c'}') "
                f"THEN REGEXP_EXTRACT(x, pattern, 0, '{ignore or 'c'}') END",
                **parts,
            )
        else:
            new = n.args["replacement"]
            if isinstance(new, exp.Literal) and any(c in new.name for c in ("$", "\\&")):
                raise EngineError(f"{d.label} fills in the groups of a regular expression in its own way")
            every = "g" if d.name == "mysql" or "g" in given else ""
            made = _filled(
                f"REGEXP_REPLACE(x, pattern, made, '{every}{ignore or given.replace('g', '') or 'c'}')",
                made=new,
                **parts,
            )
        _put(n, made)


def _filled(text: str, **parts: exp.Expression) -> exp.Expression:
    """DuckDB's SQL with these expressions where their names are."""
    return sqlglot.parse_one(text, read="duckdb").transform(
        lambda n: parts[n.name].copy() if isinstance(n, exp.Column) and n.name in parts else n
    )


def _spell_out_numbers(tree: exp.Expression) -> None:
    """MySQL's ``price DIV 1`` is a whole number. In DuckDB ``//`` between decimals is not."""
    for n in _inner_first(tree, exp.IntDiv):
        kinds = [side.type.this if side.type is not None else None for side in (n.left, n.right)]
        if any(k in exp.DataType.REAL_TYPES for k in kinds):
            quotient = exp.Div(this=exp.paren(n.left.copy()), expression=exp.paren(n.right.copy()), typed=False)
            made = exp.cast(_call("TRUNC", _call("ROUND", quotient, exp.Literal.number(10))), "BIGINT")
            made.type = exp.DataType.build("BIGINT")
            _put(n, made)
    for n in _inner_first(tree, exp.Add, exp.Sub):  # '2024-01-31' + INTERVAL 1 DAY
        for side, other in ((n.left, n.right), (n.right, n.left)):
            if isinstance(side, exp.Literal) and side.is_string and isinstance(other, exp.Interval):
                side.replace(exp.cast(side.copy(), "DATE" if len(side.name) == 10 else "TIMESTAMP"))


def _spell_out_times(tree: exp.Expression, d: Dialect) -> None:
    """``CAST(x AS DATETIME)`` drops the fraction of a second in MySQL, by rounding. DuckDB keeps it."""
    for n in tree.find_all(*_COMPARES, exp.Case):
        subject = n.this if isinstance(n, exp.Case) else None
        if (
            d.name == "mysql"
            and isinstance(subject, (exp.DateAdd, exp.DateSub))
            and isinstance(subject.this, exp.Literal)
        ):
            raise EngineError("MySQL compares a date like this one as text in CASE x WHEN y")
        if isinstance(n, exp.Case):  # CASE TIME(at) WHEN '12:00' compares times, and the other way around it is text
            sides = [subject, *(x.this for x in n.args["ifs"])] if isinstance(subject, exp.Literal) else []
        else:
            sides = list(n.iter_expressions())
        timed = [x for x in sides if "by_letter" in x.meta]
        if timed and all(x in timed or (isinstance(x, exp.Literal) and x.is_string) for x in sides):
            for x in timed:  # TIME(at) = '12:00' is false at noon, because that is written 12:00:00
                places = x.meta["by_letter"]
                x.meta.update({"unsure_text": True} if places is None else {"second_places": places})
    for n in _inner_first(tree, exp.Cast, exp.TryCast):
        try:
            family = family_of(n.args["to"], d.name)
        except InvalidInput:
            continue
        if family not in (T.TS, T.TIME) or (tick := tick_of(n.args["to"], family, d.name)) == 1:
            continue
        if family is T.TIME:
            if d.name != "mysql" or n.this.type is None or not n.this.type.is_type("time"):
                raise EngineError(f"{d.label} rounds a time of day in a way of its own")
            continue
        since = f"epoch_us(CAST(x AS TIMESTAMP)) - {0 if d.name == 'mysql' else YEAR_2000}"
        up = _floor_div(f"({since} + {tick // 2})", tick)
        if d.name != "mysql":  # PostgreSQL rounds a half away from the year 2000
            down = _floor_div(f"(-({since}) + {tick // 2})", tick)
            up = f"CASE WHEN {since} < 0 THEN -{down} ELSE {up} END"
        text = f"make_timestamp(({up}) * {tick} + {0 if d.name == 'mysql' else YEAR_2000})"
        made = _filled(text, x=n.this)
        made.type = exp.DataType.build("TIMESTAMP")
        made.meta.update(n.meta)
        _put(n, made)
    for n in tree.find_all(exp.DateAdd, exp.DateSub):  # sqlglot would drop the time of '2024-01-31 09:00'
        if isinstance(n.this, exp.Literal) and n.this.is_string and ":" in n.this.name:
            n.this.replace(exp.cast(n.this.copy(), "TIMESTAMP"))
    for n in _inner_first(tree, exp.Time):  # MySQL's TIME(x) keeps the fraction. sqlglot looks for a time zone
        made = exp.cast(n.this.copy(), "TIME")
        made.meta.update(n.meta)
        _put(n, made)
    if d.name == "mysql":
        _spell_out_moments(tree)


def _spell_out_moments(tree: exp.Expression) -> None:
    """Where DuckDB would cut a moment down to its day, or count 28 February 2025 as a year after 29 February 2024."""
    for n in _inner_first(tree, *_COMPARES, exp.Case):  # the last day of January is before '2024-01-31 12:00:00'
        for values in _side_by_side(n)[:1]:
            if any(_is_a(x, {exp.DataType.Type.DATE}) for x in values):
                for x in values:
                    if isinstance(x, exp.Literal) and x.is_string and ":" in x.name:
                        x.replace(exp.cast(x.copy(), "TIMESTAMP"))
    since = "epoch_us({0}) - epoch_us(DATE_TRUNC('month', {0}))"
    short, long = f"{since.format('b')} < {since.format('a')}", f"{since.format('a')} < {since.format('b')}"
    for n in _inner_first(tree, exp.TimestampDiff):
        if (per := _MONTHS.get(n.text("unit").upper())) is None:
            continue
        cut = f"CASE WHEN a <= b AND {short} THEN -1 WHEN a > b AND {long} THEN 1 ELSE 0 END"
        moments = {"a": exp.cast(n.expression.copy(), "TIMESTAMP"), "b": exp.cast(n.this.copy(), "TIMESTAMP")}
        made = _filled(f"((DATE_DIFF('month', a, b) + {cut}) // {per})", **moments)
        made.type = exp.DataType.build("BIGINT")
        made.meta.update(n.meta)
        _put(n, made)


def _floor_div(x: str, by: int) -> str:
    """DuckDB's ``//`` cuts off towards zero, which is the wrong way before 1970."""
    return f"(({x} - (({x} % {by}) + {by}) % {by}) // {by})"


def _call(name: str, *args: exp.Expression | str | None) -> exp.Expression:
    made = [exp.Literal.string(a) if isinstance(a, str) else a.copy() for a in args if a is not None]
    return exp.Anonymous(this=name, expressions=made)


def _leading_number(text: exp.Expression, to: exp.DataType | str) -> exp.Expression:
    """``'12abc'`` is 12, and ``'abc'`` is 0."""
    to = exp.DataType.build(to)
    number = r"[0-9]+"
    if to.this not in exp.DataType.INTEGER_TYPES:
        number = r"(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?"
    digits = _call("REGEXP_EXTRACT", text, rf"^\s*([+-]?{number})")
    digits.append("expressions", exp.Literal.number(1))
    zero = exp.Coalesce(this=exp.TryCast(this=digits, to=to.copy()), expressions=[exp.Literal.number(0)])
    missing = exp.Is(this=text.copy(), expression=exp.Null())
    return exp.Case(ifs=[exp.If(this=missing, true=exp.Null())], default=zero)


def _spell_out_bad_input(tree: exp.Expression, d: Dialect) -> None:
    """LN(0), SQRT(-1), 'abc' as a number: DuckDB has an answer of its own to each. Give the dialect's instead."""

    def only_if(test: exp.Expression, n: exp.Expression, why: str) -> exp.Expression:
        other = None if d.bad_input_is_null else _call("ERROR", why)
        good = test if d.bad_input_is_null else exp.or_(test, exp.Is(this=test.this.copy(), expression=exp.Null()))
        return exp.Case(ifs=[exp.If(this=good, true=n.copy())], default=other)

    if not d.zero_division_is_null:
        for n in _inner_first(tree, exp.Div, exp.IntDiv, exp.Mod):
            divisor = n.expression if isinstance(n, exp.Binary) else n.args.get("expression")
            if divisor is None or (isinstance(divisor.unnest(), exp.Literal) and divisor.unnest().name.strip("0.")):
                continue
            nothing = exp.Is(this=exp.paren(n.this.copy()), expression=exp.Null())
            test = exp.And(
                this=exp.EQ(this=divisor.copy(), expression=exp.Literal.number(0)), expression=exp.Not(this=nothing)
            )
            failed = exp.If(this=test, true=_call("ERROR", "division by zero"))
            made = exp.Case(ifs=[failed], default=n.copy())
            made.type = n.type
            _put(n, exp.paren(made))
    for n in _inner_first(tree, exp.Ln, exp.Log, exp.Sqrt):
        x = n.expression if isinstance(n, exp.Log) and n.expression is not None else n.this
        kind = exp.GTE if isinstance(n, exp.Sqrt) else exp.GT
        zero = exp.Literal.number(0)
        _put(n, only_if(kind(this=x.copy(), expression=zero), n, f"{n.key} of a number that has none"))
    for n in _inner_first(tree, exp.Extract) if d.sunday else ():
        if n.name.upper() == "DAYOFWEEK":
            _put(n, exp.paren(exp.Add(this=n.copy(), expression=exp.Literal.number(d.sunday))))
    if d.parts_are_decimals:
        for n in _inner_first(tree, exp.Extract):
            if n.name.upper() == "SECOND":
                micros = exp.Extract(this=exp.var("MICROSECOND"), expression=n.expression.copy())
                _put(n, exp.paren(exp.Div(this=micros, expression=exp.Literal.number("1000000.0"), typed=False)))
    for n in _inner_first(tree, exp.Cast, exp.TryCast):
        kind, source = n.args["to"].this, n.this.type
        from_text = source is not None and source.this in exp.DataType.TEXT_TYPES
        if d.name == "mysql" and kind == exp.DataType.Type.DECIMAL and not n.args["to"].expressions:
            n.args["to"].replace(exp.DataType.build("DECIMAL(38, 0)"))
        elif d.keeps_stored_types and kind == exp.DataType.Type.DECIMAL:  # just "a number", with all of its digits
            n.args["to"].replace(exp.DataType.build("DECIMAL(38, 10)"))
        if d.unsigned_wraps_around and kind in (exp.DataType.Type.UBIGINT, exp.DataType.Type.UINT):
            whole = exp.cast(_leading_number(n.this, "BIGINT") if from_text else n.this.copy(), "INT128")
            whole.meta["rounding"] = n.meta.get("rounding")
            wrapped = exp.Add(this=whole.copy(), expression=exp.Literal.number(2**64))
            below = exp.LT(this=whole.copy(), expression=exp.Literal.number(0))
            _put(n, exp.Case(ifs=[exp.If(this=below, true=wrapped)], default=whole))
        elif from_text and d.casts_read_leading_digits and kind in exp.DataType.NUMERIC_TYPES:
            _put(n, _leading_number(n.this, n.args["to"]))
        elif from_text and d.bad_input_is_null and kind not in exp.DataType.TEXT_TYPES:
            _put(n, exp.TryCast(this=n.this.copy(), to=n.args["to"].copy()))


def _spell_out_rounding(tree: exp.Expression) -> None:
    """2.5 becomes 2 or 3 depending on the dialect and on how the number is stored."""
    for n in _inner_first(tree, exp.Round, exp.Cast, exp.TryCast):
        rule = n.meta.get("rounding")
        if isinstance(n, exp.Round):
            if rule == "even":
                digits = n.args.get("decimals") or exp.Literal.number(0)
                _put(n, exp.func("ROUND_EVEN", n.this.copy(), digits.copy()))
        elif rule == "truncate":
            n.set("this", exp.Trunc(this=n.this.copy()))
        elif rule is not None:
            even = exp.func("ROUND_EVEN", n.this.copy(), exp.Literal.number(0))
            n.set("this", even if rule == "even" else exp.Round(this=n.this.copy()))


def _storage(c: Column, dialect: Dialect) -> str:
    """The column's type here. DuckDB queries run as written, so there a DOUBLE has to be a DOUBLE."""
    if c.floating and dialect.name == "duckdb":
        return "DOUBLE"
    return c.declared if c.type is T.REAL and c.declared.startswith("DECIMAL") else STORAGE[c.type]


def _count_booleans(tree: exp.Expression) -> None:
    """MySQL has no real booleans: ``AVG(a = b)`` and ``(a = b) + 1`` treat a test as 0 or 1."""
    for n in _inner_first(tree, *_COUNTS):
        for key in ("this", "expression"):
            child = n.args.get(key)
            if not isinstance(child, exp.Expression):
                continue
            test = isinstance(child.unnest(), (exp.Predicate, exp.And, exp.Or, exp.Not))
            if test or _is_a(child, _BOOLEAN):
                n.set(key, exp.cast(child.copy(), "INT"))


def _spell_out_dates(tree: exp.Expression) -> None:
    """MySQL reads 31 January 2024 as the number 20240131 when it stands next to a number."""
    for n in _inner_first(tree, exp.Add, exp.Sub):
        for side, other in ((n.left, n.right), (n.right, n.left)):
            dated = side.type is not None and side.type.this in _DATED
            if dated and not isinstance(other, exp.Interval) and not side.meta.get("date_as_number"):
                raise EngineError("this date arithmetic, which MySQL does on numbers, was not translated")
    for n in _inner_first(tree):
        if n.meta.pop("date_as_number", False):
            number = _filled("(YEAR(x) * 10000 + MONTH(x) * 100 + DAY(x))", x=n)
            number.type = exp.DataType.build("BIGINT")
            _put(n, number)


def _freeze_clock(tree: exp.Expression, now: dt.datetime) -> exp.Expression:
    """Replace "now" with the counterexample's own, so a replay gives the same answer tomorrow."""

    def fix(n: exp.Expression) -> exp.Expression:
        if isinstance(n, exp.CurrentDate):
            return exp.cast(exp.Literal.string(now.date().isoformat()), "DATE")
        if isinstance(n, (exp.CurrentTimestamp, exp.CurrentDatetime, exp.Localtimestamp)):
            return exp.cast(exp.Literal.string(now.isoformat(sep=" ")), "TIMESTAMP")
        return n

    return tree.transform(fix)


def _pick_first(tree: exp.Expression, d: Dialect) -> None:
    """MySQL lets a grouped query select an ungrouped column; spell out that it takes some row's value.

    SQLite does too, but next to a single MIN or MAX it takes the value from the row that holds it.
    """
    from ..symbolic.interpreter import _aggregates, _aggregates_of

    for s in list(tree.find_all(exp.Select)):
        group = s.args.get("group")
        if group is None and not any(_aggregates(s)):
            continue
        keys = list(group.expressions) if group else []
        roots = [*s.expressions, *(s.args[k] for k in ("having", "order") if s.args.get(k))]
        inside = [a.parent if isinstance(a.parent, exp.Filter) else a for r in roots for a in _aggregates_of(r)]
        aggregated = {id(c) for a in inside for c in a.find_all(exp.Column)}
        extremes = [a for a in _aggregates(s) if isinstance(a, (exp.Min, exp.Max))] if d.name == "sqlite" else []

        def wrap(c: exp.Expression, extremes: list[exp.Expression] = extremes) -> exp.Expression:
            if not extremes:
                return exp.First(this=c.copy())
            if any(x != extremes[0] for x in extremes):
                raise EngineError("SQLite does not say which of the MIN and MAX here decides the other columns")
            x = extremes[0]
            return _call("ARG_MIN_NULL" if isinstance(x, exp.Min) else "ARG_MAX_NULL", c, x.this)

        for root in roots:
            _wrap_loose_columns(root, keys, aggregated, wrap)


def _wrap_loose_columns(
    n: exp.Expression,
    keys: list[exp.Expression],
    aggregated: set[int],
    wrap: Callable[[exp.Expression], exp.Expression],
) -> None:
    if any(n == k for k in keys) or isinstance(n, (exp.Subquery, exp.Select)):
        return
    if isinstance(n, exp.Column):
        if n.table and id(n) not in aggregated:
            _put(n, wrap(n))
        return
    for child in list(n.iter_expressions()):
        _wrap_loose_columns(child, keys, aggregated, wrap)


def to_sql(tree: exp.Expression, dialect: str = "duckdb") -> str:
    # What does not translate exactly was dealt with in ``lower``, so there is nothing to warn about here.
    try:
        return tree.sql(dialect=dialect, comments=False, unsupported_level=ErrorLevel.IGNORE)
    except (AttributeError, IndexError, KeyError, TypeError, ValueError) as e:  # sqlglot, on a call it did not expect
        raise EngineError(f"one of the functions could not be translated ({type(e).__name__})") from e


#: What DuckDB reads in a CHECK just as every other database does.
_PLAIN = (
    exp.Column, exp.Identifier, exp.Literal, exp.Null, exp.Boolean, exp.Paren, exp.And, exp.Or, exp.Not, exp.Is, exp.In,
    exp.Between, exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE, exp.Neg, exp.Add, exp.Sub, exp.Mul,
)  # fmt: skip


def _checks(schema: Schema, dialect: Dialect, now: dt.datetime) -> list[tuple[str, str]]:
    """The table of each CHECK, and a test that is true for the rows it keeps out."""
    out = []
    for t in schema.tables.values():
        for check in t.checks:
            test: exp.Expression = exp.Not(this=exp.paren(check.copy()))
            if dialect.name != "duckdb" and not all(isinstance(n, _PLAIN) for n in check.walk()):
                # ``x / 2`` means something else here. Read as part of a query, it is translated like one.
                table = exp.Table(this=exp.to_identifier(t.name, quoted=True))
                query = exp.select("1").from_(table).where(test).sql(dialect=dialect.name)
                with suppress(TupleproofError):
                    test = _in_order(lower(parse_query(query, schema, dialect.name), schema, now).args["where"].this)
            out.append((t.name, to_sql(test)))
    return out


def _in_order(test: exp.Expression) -> exp.Expression:
    """``x = 0 OR 1 / x > 0`` from left to right. DuckDB may compute both sides, and fail where nothing is wrong."""

    def can_fail(n: exp.Expression) -> bool:
        return isinstance(n, exp.Cast) or (isinstance(n, exp.Anonymous) and n.name == "ERROR")

    risky = [n for n in test.find_all(exp.And, exp.Or) if any(map(can_fail, n.right.walk()))]
    for n in reversed(risky) if len(risky) < 8 else ():  # each one doubles what is on its left
        either = isinstance(n, exp.Or)
        settled = n.left.copy() if either else exp.Not(this=exp.paren(n.left.copy()))
        _put(n, exp.Case(ifs=[exp.If(this=settled, true=exp.Boolean(this=either))], default=exp.paren(n.copy())))
    return test


def depends_on_data(failure: str) -> bool:
    """Did a query fail while running, as ``1 / COUNT(*)`` does on an empty table? The next database may be fine."""
    return failure.startswith(("Invalid Input Error", "Conversion Error", "Out of Range Error"))


def _clean(e: Exception) -> str:
    return str(e).split("\n")[0][:300]


class Bench:
    """One database at a time, on one connection. Slower than ``Batch``, but runs anything."""

    def __init__(self, schema: Schema, queries: Iterable[Query]) -> None:
        self.schema = schema
        self.queries = list(queries)
        self.dialect = self.queries[0].dialect
        self.order = parents_first(schema)
        self._sql: dict[dt.datetime, list[str | Result]] = {}
        self._tests: dict[dt.datetime, list[tuple[str, str]]] = {}
        self.c = _connect(any(q.dialect.ignores_case for q in self.queries))
        for name in self.order:
            columns = ", ".join(f"{quoted(x.name)} {_storage(x, self.dialect)}" for x in schema[name].columns)
            self.c.execute(f"CREATE TABLE {quoted(name)} ({columns})")

    def run(self, db: Database, seconds: float = 5.0) -> list[Result]:
        try:
            for name in self.order:
                self.c.execute(f"DELETE FROM {quoted(name)}")
            script = insert_script(self.schema, db)
            if script:
                self.c.execute(script)
            with _time_limit(self.c, seconds):
                valid = self._valid(db.now)
        except duckdb.Error as e:
            raise EngineError(_clean(e)) from e
        if not valid:
            return [Result(error=BROKEN) for _ in self.queries]
        return [self._one(sql, seconds) for sql in self._statements(db.now)]

    def _valid(self, now: dt.datetime) -> bool:
        if now not in self._tests:
            self._tests[now] = _checks(self.schema, self.dialect, now)
        try:
            return not any(
                self.c.execute(f"SELECT 1 FROM {quoted(t)} WHERE {broken} LIMIT 1").fetchone()
                for t, broken in self._tests[now]
            )
        except duckdb.Error as e:
            if depends_on_data(_clean(e)):  # a row that a CHECK stops at with an error is not stored either
                return False
            raise

    def _statements(self, now: dt.datetime) -> list[str | Result]:
        if now not in self._sql:
            out: list[str | Result] = []
            for q in self.queries:
                try:
                    out.append(to_sql(lower(q, self.schema, now)))
                except (SqlglotError, EngineError) as e:
                    out.append(Result(error=_clean(e)))
            self._sql[now] = out
        return self._sql[now]

    def _one(self, sql: str | Result, seconds: float) -> Result:
        if isinstance(sql, Result):
            return sql
        try:
            with _time_limit(self.c, seconds):
                cursor = self.c.execute(sql)
                rows = cursor.fetchall()
            return Result(tuple(d[0] for d in cursor.description or []), tuple(rows))
        except (duckdb.Error, OverflowError) as e:
            return Result(error=_clean(e))

    def close(self) -> None:
        self.c.close()


def replay(schema: Schema, db: Database, queries: Iterable[Query], seconds: float = 5.0) -> list[Result]:
    """Build one database from scratch and run each query on it, exactly as a user would."""
    bench = Bench(schema, queries)
    try:
        return bench.run(db, seconds)
    finally:
        bench.close()


class Batch:
    """Runs a fixed set of queries over many small databases per call."""

    def __init__(self, schema: Schema, queries: list[Query], now: dt.datetime | None = None) -> None:
        self.schema = schema
        now = now or Database().now
        self.width = [len(q.columns) for q in queries]
        #: Why the last run failed.
        self.failure = ""
        self.dialect = queries[0].dialect
        self.checks = _checks(schema, self.dialect, now)
        self.c = _connect(any(q.dialect.ignores_case for q in queries))
        self.c.execute("CREATE TABLE __dbs (__db INTEGER)")
        for t in schema.tables.values():
            columns = ", ".join(f"{quoted(x.name)} {_storage(x, self.dialect)}" for x in t.columns)
            self.c.execute(f"CREATE TABLE {quoted(t.name)} (__db INTEGER, {columns})")
        self.sql = [self._wrap(lower(q, schema, now), len(q.columns)) for q in queries]

    def _wrap(self, tree: exp.Expression, width: int) -> str:
        for table in list(tree.find_all(exp.Table)):
            if is_cte(table):
                continue
            t = self.schema[table.name]
            columns = ", ".join(quoted(n) for n in t.names)
            alias = table.args.get("alias") or exp.TableAlias(this=exp.to_identifier(table.name))
            source = f"(SELECT {columns} FROM {quoted(t.name)} WHERE {quoted(t.name)}.__db = __dbs.__db)"
            table.replace(exp.Subquery(this=exp.maybe_parse(source[1:-1], dialect="duckdb"), alias=alias.copy()))
        names = ", ".join(f"c{i}" for i in range(width))
        return f"SELECT __dbs.__db, q.* FROM __dbs, LATERAL ({to_sql(tree)}) AS q({names})"

    def works(self) -> bool:
        """Can DuckDB run these queries in this form at all? A few correlated shapes are missing."""
        return self.run([Database()]) is not None or depends_on_data(self.failure)

    def run(self, databases: list[Database], seconds: float = 10.0) -> list[list[Result]] | None:
        """Results per query per database, or None if the batch failed as a whole."""
        try:
            self._load(databases)
            out = []
            with _time_limit(self.c, seconds):
                broken = {k for t, test in self.checks for k in self._breaking(t, test, len(databases))}
                for sql in self.sql:
                    rows: list[list[Row]] = [[] for _ in databases]
                    for r in self.c.execute(sql).fetchall():
                        rows[r[0]].append(r[1:])
                    out.append(
                        [Result(error=BROKEN) if k in broken else Result(rows=tuple(r)) for k, r in enumerate(rows)]
                    )
            return out
        except duckdb.Error as e:
            self.failure = _clean(e)
            return None

    def _breaking(self, table: str, test: str, count: int) -> Iterator[int]:
        """The databases with a row that a CHECK keeps out."""
        ask = f"SELECT DISTINCT __db FROM {quoted(table)} WHERE"
        try:
            yield from (r[0] for r in self.c.execute(f"{ask} {test}").fetchall())
        except duckdb.Error as e:
            if not depends_on_data(_clean(e)):
                raise
            for k in range(count):  # it stops with an error on some, so look at each on its own
                try:
                    if self.c.execute(f"{ask} CASE WHEN __db = {k} THEN {test} ELSE FALSE END").fetchone():
                        yield k
                except duckdb.Error:
                    yield k

    def _load(self, databases: list[Database]) -> None:
        self.c.execute("DELETE FROM __dbs")
        self.c.execute(f"INSERT INTO __dbs SELECT range FROM range({len(databases)})")
        for t in self.schema.tables.values():
            self.c.execute(f"DELETE FROM {quoted(t.name)}")
            rows = [(k, *r) for k, db in enumerate(databases) for r in db.rows.get(t.name, [])]
            if rows:
                # One typed list per column. Thirteen times faster than building VALUES text.
                kinds = ["INTEGER", *(_storage(c, self.dialect) for c in t.columns)]
                lists = ", ".join(f"unnest(?::{k}[])" for k in kinds)
                columns = [list(c) for c in zip(*rows, strict=True)]
                self.c.execute(f"INSERT INTO {quoted(t.name)} SELECT {lists}", columns)

    def close(self) -> None:
        self.c.close()

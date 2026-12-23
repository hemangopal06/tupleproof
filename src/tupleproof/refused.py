"""What a database does not run, though it is clear what it means.

``SELECT id, RANK() OVER (ORDER BY price) AS rank`` can be checked, and MySQL stops at its last word. A server says so.
Where none is at hand the report has to. Only what MySQL 8 and PostgreSQL 16 always refuse is written down here.
"""

from __future__ import annotations

import re

from sqlglot import exp

from .parse import Query

#: From MySQL 8.0's own list, ``information_schema.keywords``.
RESERVED = frozenset(
    """
    accessible add all alter analyze and as asc asensitive before between bigint binary blob both by call cascade case
    change char character check collate column condition constraint continue convert create cross cube cume_dist
    current_date current_time current_timestamp current_user cursor database databases day_hour day_microsecond
    day_minute day_second dec decimal declare default delayed delete dense_rank desc describe deterministic distinct
    distinctrow div double drop dual each else elseif empty enclosed escaped except exists exit explain false fetch
    first_value float float4 float8 for force foreign from fulltext function generated get grant group grouping groups
    having high_priority hour_microsecond hour_minute hour_second if ignore in index infile inner inout insensitive
    insert int int1 int2 int3 int4 int8 integer intersect interval into io_after_gtids io_before_gtids is iterate join
    json_table key keys kill lag last_value lateral lead leading leave left like limit linear lines load localtime
    localtimestamp lock long longblob longtext loop low_priority master_bind master_ssl_verify_server_cert match
    maxvalue mediumblob mediumint mediumtext middleint minute_microsecond minute_second mod modifies natural
    no_write_to_binlog not nth_value ntile null numeric of on optimize optimizer_costs option optionally or order out
    outer outfile over partition percent_rank precision primary procedure purge range rank read read_write reads real
    recursive references regexp release rename repeat replace require resignal restrict return revoke right rlike row
    row_number rows schema schemas second_microsecond select sensitive separator set show signal smallint spatial
    specific sql sql_big_result sql_calc_found_rows sql_small_result sqlexception sqlstate sqlwarning ssl starting
    stored straight_join system table terminated then tinyblob tinyint tinytext to trailing trigger true undo union
    unique unlock unsigned update usage use using utc_date utc_time utc_timestamp values varbinary varchar varcharacter
    varying virtual when where while window with write xor year_month zerofill
    """.split()
)


def refusal(query: Query) -> str | None:
    """Why the query's own database does not run it as it is written. None if nothing is known against it."""
    if query.dialect.name == "mysql":
        return _in_mysql(query.raw, query.text)
    if query.dialect.name == "postgres":
        return _in_postgres(query.qualified)
    return None


def _in_mysql(tree: exp.Expression, text: str) -> str | None:
    for n in tree.find_all(exp.In, exp.Any, exp.All):
        inner = n.args.get("query") if isinstance(n, exp.In) else n.this
        if isinstance(inner, exp.Query) and _is_limited(inner):
            return "it does not support LIMIT in a subquery after IN, ANY or ALL"
    if any(_is_nameless(n.this) for n in tree.find_all(exp.From, exp.Join)):
        return "every subquery in FROM needs a name"
    for name in tree.find_all(exp.Identifier):
        if not name.args.get("quoted") and name.name.lower() in RESERVED and _stands_alone(name, text):
            return f"{name.name} is a reserved word, so as a name it needs backticks"
    return None


def _is_limited(q: exp.Expression) -> bool:
    if q.args.get("limit") is not None:
        return True
    parts = [q.left, q.right] if isinstance(q, exp.SetOperation) else [q.this] if isinstance(q, exp.Subquery) else []
    return any(map(_is_limited, parts))


def _is_nameless(source: exp.Expression) -> bool:
    """Parentheses may also stand around tables that have names, as in ``FROM ((SELECT 1 AS n) one, orders)``."""
    if not isinstance(source, exp.Subquery) or source.alias:
        return False
    inner = source.this
    return _is_nameless(inner) if isinstance(inner, exp.Subquery) else isinstance(inner, exp.Query)


def _stands_alone(name: exp.Identifier, text: str) -> bool:
    """MySQL takes any word next to a point, as in ``t.rank``. ``UTC_DATE`` is a function, and ``DUAL`` no table."""
    n = name.parent
    if isinstance(n, exp.Column):
        return not n.table and not name.name.lower().startswith("utc_")
    if isinstance(n, exp.Table):  # the name of its database is no longer there
        return name.name.lower() != "dual" and re.search(rf"\.\s*{name.name}\b", text, re.IGNORECASE) is None
    return isinstance(n, (exp.Alias, exp.TableAlias))


def _in_postgres(tree: exp.Expression) -> str | None:
    """``SELECT DISTINCT city FROM shops ORDER BY opened``. One city can have several of those."""
    for s in tree.find_all(exp.Select):
        distinct, order = s.args.get("distinct"), s.args.get("order")
        if distinct is None or distinct.args.get("on") or order is None:
            continue
        shown = {(c.table, c.name) for e in s.expressions for c in e.find_all(exp.Column)}
        counts = any(e.find(exp.AggFunc) for e in s.expressions)
        for key in order.expressions:
            read = {(c.table, c.name) for c in key.find_all(exp.Column) if c.table}
            if read - shown or (key.find(exp.AggFunc) and not counts):
                return "after SELECT DISTINCT, ORDER BY takes only what the query returns"
    return None

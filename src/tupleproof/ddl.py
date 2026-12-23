"""From a script that creates tables to a ``Schema``.

Nobody writes a schema for this tool. They have a dump from ``pg_dump`` or ``mysqldump``, SQLite's ``.schema``, or an
``init.sql`` that has grown for years. Most of it says nothing about what the data can be, and parts of it no parser
knows. So the script is taken apart by hand, one statement, one column and one change at a time, and only the small
pieces go to the parser.

What happens to a piece that is not understood depends on what it could mean:

* It can only limit the data, like an exclusion constraint. It is left out and noted. The proof has to cover more.
* It is a column. A query that reads this column is refused, and others are not.
* It could allow more data or change the table's shape. The table is unusable, with a reason that is given when a
  query asks for it.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator
from dataclasses import replace

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError

from .allowlist import MAX_NODES, plain_name, refuse_unsafe
from .errors import InvalidInput
from .parse import spell_out
from .schema import Column, ForeignKey, Limits, Note, Schema, Table, decimal_type, family_of, tick_of
from .types import T

_Kind = exp.DataType.Type
#: Bits in the integer types smaller than 64 bits.
_BITS = {
    _Kind.TINYINT: 8, _Kind.SMALLINT: 16, _Kind.SMALLSERIAL: 16, _Kind.MEDIUMINT: 24, _Kind.INT: 32, _Kind.SERIAL: 32,
    _Kind.UTINYINT: 8, _Kind.USMALLINT: 16, _Kind.UMEDIUMINT: 24, _Kind.UINT: 32, _Kind.UBIGINT: 64,
}  # fmt: skip
_UNSIGNED = {_Kind.UTINYINT, _Kind.USMALLINT, _Kind.UMEDIUMINT, _Kind.UINT, _Kind.UBIGINT}
_FLOATS = {_Kind.FLOAT, _Kind.DOUBLE, _Kind.UDOUBLE}
_NUMBERED = {_Kind.SERIAL, _Kind.BIGSERIAL, _Kind.SMALLSERIAL}
_PADDED = {_Kind.CHAR, _Kind.NCHAR, _Kind.BPCHAR}
#: DECIMAL without digits: how many follow the decimal point.
_DEFAULT_SCALE = {"mysql": 0, "snowflake": 0, "redshift": 0, "duckdb": 3}
#: Where a key is a promise and not a rule. NOT ENFORCED is all there is, so it says nothing.
_PROMISES = ("bigquery", "snowflake", "redshift")

# ------------------------------------------------------------------ the script

_COMMENT = r"--[^\n]*|/\*.*?(?:\*/|\Z)"
#: Text in which a semicolon, a comma or a parenthesis means nothing. Whatever is not closed runs to the end.
_BACKSLASHES = r"""'(?:[^'\\]|\\(?:.|\Z)|\'\')*+(?:'|\Z)"""
_QUOTED = {
    "with backslashes": rf"""{_BACKSLASHES}|"(?:[^"\\]|\\(?:.|\Z)|"")*+(?:"|\Z)|`[^`]*(?:`|\Z)|\#[^\n]*|{_COMMENT}""",
    "standard": rf"""\b[eE]{_BACKSLASHES}|'[^']*(?:'|\Z)|"[^"]*(?:"|\Z)|`[^`]*(?:`|\Z)|"""
    rf"""\$(?P<tag>[A-Za-z_]\w*|)\$.*?(?:\$(?P=tag)\$|\Z)|{_COMMENT}""",
}
_PART = r'(?:"(?:[^"]|"")*"|`[^`]*`|\[[^\]]*\]|[^\s"`\[\](),;.]+)'
_NAME = rf"(?P<name>{_PART}(?:\s*\.\s*{_PART})*)"
_ANY = re.IGNORECASE | re.DOTALL

_CREATE_TABLE = re.compile(
    r"CREATE\s+(?:(?:OR\s+REPLACE|GLOBAL|LOCAL|TEMP|TEMPORARY|UNLOGGED|TRANSIENT|VOLATILE|FOREIGN|EXTERNAL|VIRTUAL)\s+)*"
    rf"TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?{_NAME}\s*(?P<rest>.*)",
    _ANY,
)
_ALTER_TABLE = re.compile(
    rf"ALTER\s+(?:FOREIGN\s+)?TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?{_NAME}\s*\*?\s*(?P<rest>.*)", _ANY
)
_UNIQUE_INDEX = re.compile(
    r"CREATE\s+UNIQUE\s+INDEX\s+(?:CONCURRENTLY\s+)?(?:IF\s+NOT\s+EXISTS\s+)?"
    rf"(?:{_PART}(?:\s*\.\s*{_PART})*\s+)??ON\s+(?:ONLY\s+)?{_NAME}\s*(?:USING\s+\w+\s*)?(?P<rest>.*)",
    _ANY,
)
_TYPE = re.compile(rf"CREATE\s+(?P<what>TYPE|DOMAIN)\s+{_NAME}\s+(?:AS\s+)?(?P<rest>.*)", _ANY)
_COLLATION = re.compile(
    rf"CREATE\s+COLLATION\s+(?:IF\s+NOT\s+EXISTS\s+)?{_NAME}\s*\(.*\bdeterministic\s*=\s*'?false\b", _ANY
)
_ALTER_TYPE = re.compile(rf"(?:ALTER|DROP)\s+TYPE\s+(?:IF\s+EXISTS\s+)?{_NAME}\s*(?P<rest>.*)", _ANY)
_DROP = re.compile(r"DROP\s+(?P<what>TABLE|INDEX)\s+(?:CONCURRENTLY\s+)?(?:IF\s+EXISTS\s+)?(?P<rest>.*)", _ANY)
_RENAME = re.compile(rf"RENAME\s+TABLE\s+{_NAME}", _ANY)
_ROWS = re.compile(rf"(?:INSERT|REPLACE)\s+(?:\w+\s+)*?INTO\s+(?:TABLE\s+)?{_NAME}", _ANY)
_VIEW = re.compile(rf"CREATE\b[^;(]*?\bVIEW\s+(?:IF\s+NOT\s+EXISTS\s+)?{_NAME}", _ANY)
_ROUTINE = re.compile(
    r"CREATE\s+(?:OR\s+REPLACE\s+)?(?:TEMP(?:ORARY)?\s+)?(?:DEFINER\s*=\s*\S+\s+)?"
    r"(?:TRIGGER|PROCEDURE|FUNCTION|EVENT)\b.*?\bBEGIN\b",
    _ANY,
)
_ENDS = re.compile(r"\bEND\s*(?:\w+\s*)?\Z", _ANY)

# ------------------------------------------------------------- parts of a table

_CONSTRAINT = re.compile(
    r"(?:CONSTRAINT|CHECK|UNIQUE|PRIMARY\s+KEY|FOREIGN\s+KEY)\b|EXCLUDE\s*(?:USING\b|\()", re.IGNORECASE
)
#: In MySQL these words need quotation marks to be the name of a column. Elsewhere ``key TEXT`` is one.
_PLAIN_INDEX = re.compile(r"(?:ADD\s+)?(?:KEY|INDEX|FULLTEXT|SPATIAL)\b", re.IGNORECASE)
#: ``VARCHAR(40) BINARY`` in MySQL compares letter by letter. The parser drops the word.
_LOUD = re.compile(rf"{_PART}\s+(?:LONG|MEDIUM|TINY)?(?:VAR)?(?:CHAR|TEXT)\b.*?\sBINARY\b", _ANY)
_VISIBILITY = re.compile(r"""('(?:[^'\\]|\\.|'')*'|"[^"]*"|`[^`]*`)|\s(?:IN)?VISIBLE\b""", _ANY)
_NOT_ENFORCED = re.compile(r"\bNOT\s+ENFORCED\b", re.IGNORECASE)
_NOT_VALID = re.compile(r"\bNOT\s+VALID\s*\Z", re.IGNORECASE)
_PLACED = re.compile(rf"\s+(?:(?P<first>FIRST)|AFTER\s+{_NAME})\s*\Z", re.IGNORECASE)

#: Changes to a table that say nothing about which data it can hold.
_HARMLESS = re.compile(
    rf"""OWNER|(NO\s+)?FORCE|(EN|DIS)ABLE\s+(ROW|RULE|KEYS|REPLICA|ALWAYS|TRIGGER)|VALIDATE|CLUSTER|REPLICA|RESET
    |COMMENT|(AT|DE)TACH\s+PARTITION|RENAME\s+(CONSTRAINT|INDEX|KEY)|ADD\s+PARTITION|AUTO_INCREMENT|ROW_FORMAT
    |SET\s+(TABLESPACE|LOGGED|UNLOGGED|WITHOUT|SCHEMA|ACCESS|\()|PARTITION\s+BY|REMOVE\s+PARTITIONING|ORDER\s+BY
    |(DEFAULT\s+)?(CHARSET|CHARACTER\s+SET)|ALGORITHM|LOCK\b|STATS_|PACK_KEYS|KEY_BLOCK_SIZE|ALTER\s+INDEX
    |ALTER\s+(COLUMN\s+)?{_PART}\s+(SET|DROP)\s+(DEFAULT|STATISTICS|STORAGE|COMPRESSION|IDENTITY|EXPRESSION|GENERATED|\()
    |ALTER\s+(COLUMN\s+)?{_PART}\s+(ADD\s+GENERATED|RESTART|RESET)|ALTER\s+CONSTRAINT\s+{_PART}\s+(NOT\s+)?DEFERRABLE""",
    re.IGNORECASE | re.VERBOSE,
)
_NULLABLE = re.compile(rf"ALTER\s+(?:COLUMN\s+)?{_NAME}\s+(?P<how>SET|DROP)\s+NOT\s+NULL", re.IGNORECASE)
_RETYPED = re.compile(
    rf"ALTER\s+(?:COLUMN\s+)?{_NAME}\s+(?:SET\s+DATA\s+)?TYPE\s+(?P<type>.*?)(?:\s+(?:USING|COLLATE)\b.*)?\Z", _ANY
)
_REDEFINED = re.compile(rf"(?P<how>MODIFY|CHANGE)\s+(?:COLUMN\s+)?{_NAME}\s+(?P<rest>.*)", _ANY)
_ADD_COLUMN = re.compile(r"ADD\s+(?:COLUMN\s+)?(?:IF\s+NOT\s+EXISTS\s+)?(?P<rest>[^(].*)", _ANY)

_CHARSET = r"(?:CHARSET|CHARACTER\s+SET)"

_FINAL = "Give its final definition instead, as pg_dump --schema-only or SHOW CREATE TABLE prints it"


def read(ddl: str, dialect: str = "postgres") -> Schema:
    return _Reader(dialect).read(ddl)


class _Unusable(Exception):
    """This table cannot be used. The message says why."""


class _Script:
    """Cuts a script into statements, and a statement into the parts between its commas."""

    def __init__(self, text: str, dialect: str) -> None:
        if dialect in ("postgres", "redshift"):
            # Rows end with a line that says \. and the other lines like that are commands to psql.
            text = re.sub(r"(?ims)^COPY\s[^;]*\bFROM\s+stdin\b[^;]*;.*?(?:^\\\.\s*?$|\Z)", "", text)
            text = re.sub(r"(?m)^\\.*$", "", text)
        elif dialect == "mysql":  # triggers and procedures stand between DELIMITER ;; and DELIMITER ;
            word = r"^[ \t]*DELIMITER[ \t]+"
            text = re.sub(rf"(?ims){word}(?!;[ \t]*$)\S+[ \t]*$.*?(?:{word};[ \t]*$|\Z)", "", text)
            text = re.sub(r"(?s)/\*!\d*(.*?)\*/", r" \1 ", text)  # MySQL runs what is in these comments
        quoted = _QUOTED["with backslashes" if dialect in ("mysql", "bigquery") else "standard"]
        self.quoted = re.compile(quoted, re.DOTALL)
        self.text = self.quoted.sub(lambda m: " " if m[0].startswith(("--", "/*", "#")) else m[0], text)
        self.ends = re.compile(f"{quoted}|;", re.DOTALL)
        self.marks = re.compile(f"{quoted}|[(),]", re.DOTALL)

    def statements(self) -> Iterator[str]:
        cuts = [m.start() for m in self.ends.finditer(self.text) if m.group() == ";"]
        start, routine = 0, False
        for end in [*cuts, len(self.text)]:
            text, start = self.text[start:end].strip(), end + 1
            plain = self.quoted.sub(" ", text) if routine or _ROUTINE.match(text) else ""
            # The body of a trigger may have semicolons of its own.
            routine = (routine or bool(_ROUTINE.match(plain))) and not _CREATE_TABLE.match(text)
            if text and not routine:
                yield text
            routine = routine and not _ENDS.search(plain)

    def parts(self, text: str) -> tuple[list[str], str]:
        """What stands between the commas of ``(a, b(1, 2), c) rest``, and the rest."""
        depth, start, out = 0, 1, []
        for m in self.marks.finditer(text):
            mark = m.group()
            depth += (mark == "(") - (mark == ")")
            if (mark == "," and depth == 1) or (mark == ")" and depth == 0):
                part = text[start : m.start()].strip()
                out += [part] if part else []
                start = m.end()
            if mark == ")" and depth == 0:
                return out, text[start:]
        raise _Unusable("a parenthesis is not closed")


class _Draft:
    """A table while its definition is still being read."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.columns: dict[str, Column] = {}
        self.primary: tuple[str, ...] | None = None
        self.unique: list[tuple[str, ...]] = []
        self.foreign: list[ForeignKey] = []
        self.checks: list[exp.Expression] = []
        #: SQLite only: its primary keys accept NULL, except a column declared INTEGER PRIMARY KEY.
        self.keys_may_be_null = False
        self.row_ids: set[str] = set()
        #: MySQL only: a storage engine that reads foreign keys and forgets them.
        self.forgetful_engine = ""
        #: How the table's texts are compared, unless a column has its own way. Empty for the default.
        self.collation = ""
        #: Other tables inherit from this one. Their rows are its rows as well, and its keys do not bind them.
        self.has_heirs = False

    def require(self, names: Iterable[str]) -> None:
        for n in names:
            if n not in self.columns:
                raise _Unusable(f"a constraint on it names an unknown column, {n}")

    def finish(self) -> Table:
        if self.primary:
            self.require(self.primary)
            for n in self.primary:
                if not (self.keys_may_be_null and not (len(self.primary) == 1 and n in self.row_ids)):
                    self.columns[n] = replace(self.columns[n], nullable=False)
        for key in self.unique:
            self.require(key)
        for f in self.foreign:
            self.require(f.columns)
        for check in self.checks:
            self.require(c.name for c in check.find_all(exp.Column))
        keys = [] if self.has_heirs else list(dict.fromkeys(filter(None, [self.primary, *self.unique])))
        foreign = () if self.has_heirs else tuple(dict.fromkeys(self.foreign))
        checks = tuple(c.transform(self._without_idle_cast) for c in self.checks)
        return Table(self.name, tuple(self.columns.values()), tuple(keys), foreign, checks)

    def _without_idle_cast(self, n: exp.Expression) -> exp.Expression:
        """PostgreSQL prints ``status IN ('new')`` as ``status::text IN ('new'::varchar::text)``."""
        while isinstance(n, exp.Cast) and n.to.this in exp.DataType.TEXT_TYPES and not n.to.expressions:
            inside = n.this.unnest()
            column = self.columns.get(inside.name) if isinstance(inside, exp.Column) else None
            text = column is not None and column.type is T.TEXT and not column.labels and not column.uuid
            if not (text or isinstance(inside, exp.Cast) or (isinstance(inside, exp.Literal) and inside.is_string)):
                break
            if isinstance(inside, exp.Cast) and (
                inside.to.this not in exp.DataType.TEXT_TYPES or inside.to.expressions
            ):
                break
            n = inside
        return n


class _Reader:
    def __init__(self, dialect: str) -> None:
        self.dialect = dialect
        self.drafts: dict[str, _Draft] = {}
        self.unread: dict[str, str] = {}
        self.enums: dict[str, list[str]] = {}
        self.domains: dict[str, exp.DataType] = {}
        #: Collations that count different texts as equal.
        self.loose: set[str] = set()
        self.notes: dict[Note, None] = {}

    def read(self, ddl: str) -> Schema:
        self.script = _Script(ddl, self.dialect)
        statements = list(self.script.statements())
        for s in statements:
            self._type(s)
        for s in statements:
            self._statement(s)
        return self._finish([_last(m["name"]) for m in map(_VIEW.match, statements) if m is not None])

    def _finish(self, views: list[str]) -> Schema:
        tables: dict[str, Table] = {}
        for name, d in list(self.drafts.items()):
            if d.forgetful_engine and d.foreign:
                self.note(name, f"{name} uses {d.forgetful_engine}, which does not enforce its foreign keys.")
                d.foreign.clear()
            if d.has_heirs:
                self.note(name, f"The keys of {name} were left out: tables that inherit from it may repeat them.")
            try:
                tables[name] = d.finish()
            except _Unusable as e:
                self.give_up(name, str(e))
        if not tables:
            raise InvalidInput(next(iter(self.unread.values()), "The schema has no CREATE TABLE statement."))
        for t in list(tables.values()):
            known = tuple(filter(None, (self._reference(t, f, tables) for f in t.foreign_keys)))
            tables[t.name] = replace(t, foreign_keys=known)
        how = "is a view. To use it, put its query in a WITH clause."
        hidden = {n: f"{n} {how}" for n in views if n not in tables}
        return Schema(tables, tuple(self.notes), {**hidden, **self.unread})

    def _reference(self, t: Table, f: ForeignKey, tables: dict[str, Table]) -> ForeignKey | None:
        """The foreign key with the columns it refers to, or None if it does not make sense here."""
        parent = tables.get(f.ref_table)
        if parent is None:
            why = "cannot be used" if f.ref_table in self.unread else "is not defined"
            self.note(t.name, f"The foreign key from {t.name} to {f.ref_table} was left out: {f.ref_table} {why}.")
            return None
        columns = f.ref_columns or (parent.keys[0] if parent.keys else ())
        fits = len(columns) == len(f.columns) and set(columns) <= set(parent.names)
        pairs = zip(f.columns, columns, strict=True) if fits else ()
        if not fits or any(t.column(a).type is not parent.column(b).type for a, b in pairs):
            self.note(t.name, f"The foreign key from {t.name} to {parent.name} was left out: its columns do not match.")
            return None
        return replace(f, ref_columns=tuple(columns))

    def note(self, table: str, text: str) -> None:
        self.notes[Note(table, text)] = None

    def give_up(self, name: str, why: str) -> None:
        self.drafts.pop(name, None)
        shown = name if name.isprintable() and len(name) < 64 else "A table"
        self.unread[name] = f"{shown} cannot be used: {why}."

    # -------------------------------------------------------------- statements

    def _type(self, s: str) -> None:
        """Types come first, because a table's type may still change after the table was made."""
        if (m := _TYPE.match(s)) is not None:
            name, column = _last(m["name"]), self._element(f"x {m['rest']}")
            kind = column.args.get("kind") if isinstance(column, exp.ColumnDef) else None
            if name in self.enums or name in self.domains:  # one in each of two schemas
                self.enums.pop(name, None)
                self.domains.pop(name, None)
            elif isinstance(kind, exp.DataType) and m["what"].upper() == "DOMAIN":
                self.domains[name] = kind
            elif isinstance(kind, exp.DataType) and kind.this == _Kind.ENUM:
                self.enums[name] = [e.name for e in kind.expressions]
        elif (m := _COLLATION.match(s)) is not None:
            self.loose.add(_last(m["name"]))
        elif (m := _ALTER_TYPE.match(s)) is not None and not re.match(r"OWNER|SET\s+SCHEMA", m["rest"], re.IGNORECASE):
            self.enums.pop(_last(m["name"]), None)  # it has other values than it was made with

    def _statement(self, s: str) -> None:
        if (m := _CREATE_TABLE.match(s)) is not None:
            self._create(m)
        elif (m := _ALTER_TABLE.match(s)) is not None:
            self._alter(m)
        elif (m := _UNIQUE_INDEX.match(s)) is not None:
            self._unique_index(m)
        elif (m := _DROP.match(s)) is not None:
            self._drop(m)
        elif (m := _RENAME.match(s)) is not None and _last(m["name"]) in self.drafts:
            self.give_up(_last(m["name"]), "the schema renames it")
        elif (m := _ROWS.match(s)) is not None:
            name = _last(m["name"])
            self.note(name, f"The rows that the schema puts in {name} were not used. The answer is about any data.")

    def _create(self, m: re.Match[str]) -> None:
        name = _last(m["name"])
        try:
            plain_name(name)
            if name in self.drafts or name in self.unread:
                raise _Unusable("the schema defines it twice")
            draft = self.drafts[name] = _Draft(name)
            draft.keys_may_be_null = self.dialect == "sqlite"
            if not m["rest"].startswith("("):
                raise _Unusable("its columns are not listed in the schema")
            parts, tail = self.script.parts(m["rest"])
            self._options(draft, tail)
            for part in parts:
                self._part(draft, part)
        except (_Unusable, InvalidInput) as e:
            self.give_up(name, str(e).rstrip("."))

    def _options(self, draft: _Draft, tail: str) -> None:
        """What follows the closing parenthesis."""
        if re.match(r"\s*(?:AS\b|SELECT\b|WITH\s+\w+\s+AS\b)", tail, re.IGNORECASE):
            raise _Unusable("it is filled from a query")
        if (m := re.search(r"\bINHERITS\s*\((.*?)\)", tail, _ANY)) is not None:
            self._inherit(m[1])
        if re.search(r"\bWITHOUT\s+ROWID\b", tail, re.IGNORECASE):
            draft.keys_may_be_null = False
        if (m := re.search(r"\bENGINE\s*=?\s*(\w+)", tail, re.IGNORECASE)) is not None:
            draft.forgetful_engine = m[1] if m[1].lower() not in ("innodb", "ndb", "ndbcluster") else ""
        named = [re.search(rf"\b{w}\s*=?\s*['\"`]?(\w+)", tail, re.IGNORECASE) for w in ("COLLATE", _CHARSET)]
        draft.collation = named[0][1].lower() if named[0] else _collation_of(named[1][1]) if named[1] else ""

    def _inherit(self, parents: str) -> None:
        for p in map(_last, parents.split(",")):
            if p in self.drafts:
                self.drafts[p].has_heirs = True
        raise _Unusable("it inherits from another table")

    def _unique_index(self, m: re.Match[str]) -> None:
        draft = self.drafts.get(_last(m["name"]))
        if draft is None or not m["rest"].startswith("("):
            return
        try:
            parts, tail = self.script.parts(m["rest"])
        except _Unusable:
            return
        if re.search(r"\bWHERE\b", tail, re.IGNORECASE):
            self.note(draft.name, f"A partial unique index on {draft.name} was left out.")
            return
        # Not ``lower(email)``, which says something about an expression. ``email(20)`` is the start of a column.
        names = [re.match(rf"{_NAME}\s*(?:\(\s*\d+\s*\)|(?!\())", p) for p in parts]
        key = tuple(_last(n["name"]) for n in names if n is not None)
        if key and len(key) == len(parts) and all(k in draft.columns for k in key):
            draft.unique.append(key)

    def _drop(self, m: re.Match[str]) -> None:
        if m["what"].upper() == "TABLE":  # dumps begin with DROP TABLE IF EXISTS, before the table is made
            for name in map(_last, re.sub(r"\s(?:CASCADE|RESTRICT)\s*\Z", "", m["rest"], flags=_ANY).split(",")):
                if name in self.drafts:
                    self.give_up(name, "the schema drops it again")
            return
        on = re.search(rf"\bON\s+{_NAME}", m["rest"], re.IGNORECASE)
        for d in list(self.drafts.values()):
            if (d.unique and on is None) or (on is not None and _last(on["name"]) == d.name):
                self.give_up(d.name, "the schema drops an index, which may be the one that keeps its values unique")

    # ----------------------------------------------------------------- changes

    def _alter(self, m: re.Match[str]) -> None:
        draft = self.drafts.get(_last(m["name"]))
        if draft is None:
            return
        try:
            for change in self.script.parts(f"({m['rest']}\n)")[0]:
                self._change(draft, change)
        except (_Unusable, InvalidInput) as e:
            self.give_up(draft.name, str(e).rstrip("."))

    def _change(self, d: _Draft, text: str) -> None:
        """One action of an ALTER TABLE."""
        mysql, whole = self.dialect == "mysql", text
        placed = _PLACED.search(text) if mysql else None
        if placed is not None:
            text = text[: placed.start()]
        if re.match(r"ADD\s+(?:(?:CONSTRAINT|CHECK|UNIQUE|PRIMARY|FOREIGN)\b|EXCLUDE\s*(?:USING\b|\())", text, _ANY):
            if _NOT_VALID.search(text):
                self.note(d.name, f"A NOT VALID constraint on {d.name} was left out: older rows may break it.")
            else:
                self._part(d, re.sub(r"^ADD\s+", "", text, flags=re.IGNORECASE))
        elif (m := _NULLABLE.match(text)) is not None:
            name = _last(m["name"])
            d.require((name,))
            d.columns[name] = replace(d.columns[name], nullable=m["how"].upper() == "DROP")
        elif (m := _RETYPED.match(text)) is not None:
            self._redefine(d, _last(m["name"]), f"{m['name']} {m['type']}", only_type=True)
        elif (m := re.match(rf"INHERIT\s+{_NAME}", text, re.IGNORECASE)) is not None:
            self._inherit(m["name"])
        elif re.match(r"DISABLE\s+TRIGGER\s+ALL", text, re.IGNORECASE):
            d.foreign.clear()
            self.note(d.name, f"The foreign keys of {d.name} were left out: their triggers are disabled.")
        elif re.match(r"(?:ENGINE|CONVERT|(?:DEFAULT\s+)?(?:COLLATE|CHARSET|CHARACTER\s+SET))\b", text, re.IGNORECASE):
            if not text[:6].upper() == "ENGINE":
                raise _Unusable("the schema changes its collation")
            self._options(d, text)
        elif _HARMLESS.match(text) or (mysql and _PLAIN_INDEX.match(text)):
            pass
        elif mysql and (m := _REDEFINED.match(text)) is not None:
            old = _last(m["name"])
            definition = m["rest"] if m["how"].upper() == "CHANGE" else f"{m['name']} {m['rest']}"
            if _first(definition) != old:
                raise _Unusable(f"the schema renames its column {old}")
            self._redefine(d, old, definition)
            self._place(d, old, placed)
        elif (m := _ADD_COLUMN.match(text)) is not None:
            self._part(d, m["rest"])
            self._place(d, _first(m["rest"]), placed)
        else:
            raise _Unusable(f"the schema changes it in a way that is not read ({_short(whole)}). {_FINAL}")

    def _redefine(self, d: _Draft, name: str, definition: str, only_type: bool = False) -> None:
        d.require((name,))
        order, old = list(d.columns), d.columns.pop(name)
        if old.labels:
            raise _Unusable(f"the schema changes the type of its column {name}")
        self._part(d, definition)
        if only_type:
            d.columns[name] = replace(d.columns[name], nullable=old.nullable)
        d.columns = {n: d.columns[n] for n in order}

    def _place(self, d: _Draft, name: str, placed: re.Match[str] | None) -> None:
        """MySQL can put a column first or after another one. ``SELECT *`` returns them in that order."""
        if placed is None or name not in d.columns:
            return
        order = [n for n in d.columns if n != name]
        after = _last(placed["name"] or "")
        at = 0 if placed["first"] else order.index(after) + 1 if after in order else len(order)
        d.columns = {n: d.columns[n] for n in [*order[:at], name, *order[at:]]}

    # -------------------------------------------------- columns and constraints

    def _element(self, text: str) -> exp.Expression | None:
        """One entry of a CREATE TABLE as the parser sees it, if it can read it."""
        if self.dialect == "sqlite":
            text = _mark_row_id(text)
        try:
            tree = sqlglot.parse_one(f"CREATE TABLE t ({text}\n)", read=self.dialect)
        except (SqlglotError, ValueError, TypeError, AttributeError, IndexError):
            return None
        found = tree.this.expressions if isinstance(tree, exp.Create) and isinstance(tree.this, exp.Schema) else []
        return found[0] if len(found) == 1 else None

    def _part(self, d: _Draft, text: str) -> None:
        """One entry of a CREATE TABLE: a column or a constraint."""
        if self.dialect == "mysql" and _PLAIN_INDEX.match(text):
            return
        if (m := re.match(rf"LIKE\s+{_NAME}", text, re.IGNORECASE)) is not None:
            source = self.drafts.get(_last(m["name"]))
            if source is None:
                raise _Unusable(f"it copies {_last(m['name'])}, which cannot be used")
            d.columns |= source.columns
            d.checks += [_one_of(c) for c in source.columns.values() if c.labels]
            self.note(d.name, f"{d.name} has the columns of {source.name}. Constraints that it copies were left out.")
            return
        only_said = self.dialect not in _PROMISES and _NOT_ENFORCED.search(text) is not None
        if only_said:
            self.note(d.name, f"A constraint on {d.name} was left out, because it is NOT ENFORCED.")
        if _CONSTRAINT.match(text):
            found = self._element(text)
            if found is None:
                self.note(d.name, f"A constraint on {d.name} was left out. It could not be read: {_short(text)}")
            elif not only_said:
                self._constraint(d, found)
            return
        hidden = False
        if self.dialect == "mysql":
            hidden = re.search(r"(?i)\sINVISIBLE\b", self.script.quoted.sub("''", text)) is not None
            text = _VISIBILITY.sub(lambda m: m[1] or " ", text)
        column = self._element(text)
        if isinstance(column, exp.ColumnDef):
            loud = self.dialect == "mysql" and _LOUD.match(self.script.quoted.sub("''", text))
            self._column(d, column, only_said, "binary" if loud else "")
            name = plain_name(column.name)
            d.columns[name] = replace(d.columns[name], hidden=hidden)
        else:
            name = _first(text)
            if not name or name in d.columns:
                raise _Unusable(f"this part of it could not be read: {_short(text)}")
            why = f"{d.name}.{name} cannot be used, because its definition could not be read: {_short(text)}"
            d.columns[plain_name(name)] = Column(name, T.TEXT, refused=why)

    def _column(self, d: _Draft, c: exp.ColumnDef, only_said: bool = False, collation: str = "") -> None:
        name = plain_name(c.name)
        if name in d.columns:
            raise _Unusable(f"its column {name} is defined twice")
        kind, labels = c.args.get("kind"), None
        for _ in range(5):  # a domain can be made from another one
            called = _last(str(kind.args.get("kind", ""))) if isinstance(kind, exp.DataType) else ""
            labels = self.enums.get(called)
            if called not in self.domains:
                break
            kind = self.domains[called]
            self.note(d.name, f"{d.name}.{name} has the type {called}. Rules that this type adds were left out.")
        try:
            family = T.TEXT if labels is not None else family_of(kind, self.dialect)
        except InvalidInput as e:
            d.columns[name] = Column(name, T.TEXT, refused=f"{d.name}.{name} cannot be used. {e}")
            return
        if kind.this == _Kind.ENUM:
            labels = [e.name for e in kind.expressions]
        if kind.this in _PADDED and kind.expressions and kind.expressions[0].name != "1":
            self.note(d.name, f"{d.name}.{name} is read as VARCHAR. The spaces that CHAR adds are not modelled.")
        scale = digits = None
        # The 24 of FLOAT(24) counts bits. SQLite reads the numbers of DECIMAL(10, 2) and ignores them.
        if family is T.REAL and kind.this not in _FLOATS and self.dialect != "sqlite":
            params = [int(p.name) for p in kind.expressions]
            if params:
                digits, scale = params[0], params[1] if len(params) > 1 else 0
            elif kind.this in (_Kind.DECIMAL, _Kind.BIGDECIMAL):
                scale = _DEFAULT_SCALE.get(self.dialect)
        constraints = c.args.get("constraints") or []
        kinds = [p.args["kind"] for p in constraints if isinstance(p, exp.ColumnConstraint)]
        own = [_last(k.this.sql(self.dialect)) for k in kinds if isinstance(k, exp.CollateColumnConstraint)]
        own += [_collation_of(k.name) for k in kinds if isinstance(k, exp.CharacterSetColumnConstraint)]
        collation = collation or (own[0] if own else d.collation)
        like = "nothing" if collation in self.loose else _like_which(collation, self.dialect)
        why = f"{d.name}.{name} cannot be used, because its collation {collation} is not modelled."
        d.columns[name] = Column(
            name,
            family,
            kind.this not in _NUMBERED,
            scale,
            _declared(kind, family, digits, scale),
            tuple(labels or ()),
            zoned=kind.this in (_Kind.TIMESTAMPTZ, _Kind.TIMESTAMPLTZ),
            limits=_limits(kind, self.dialect),
            digits=digits,
            tick=tick_of(kind, family, self.dialect),
            uuid=kind.this == _Kind.UUID,
            length=_length(kind, family, self.dialect),
            collation=collation if family is T.TEXT and like == "the default, for ASCII" else "",
            refused=why if family is T.TEXT and like == "nothing" else "",
        )
        if self.dialect == "sqlite" and kind.this == _Kind.MEDIUMINT:
            d.row_ids.add(name)
        if labels:
            d.checks.append(_one_of(d.columns[name]))
        for constraint in constraints:
            enforced = not constraint.find(exp.CheckColumnConstraint, exp.Reference)
            if enforced or not only_said:
                self._constraint(d, constraint, name)

    def _constraint(self, d: _Draft, c: exp.Expression, column: str | None = None) -> None:
        if isinstance(c, exp.ColumnConstraint):
            c = c.args["kind"]
        if isinstance(c, exp.Constraint):
            for inner in c.expressions:
                self._constraint(d, inner, column)
        elif isinstance(c, exp.ComputedColumnConstraint) or type(c).__name__.startswith("GeneratedAsRow"):
            self.note(d.name, f"{d.name}.{column} is a generated column. Its formula was left out.")
        elif isinstance(c, exp.NotNullColumnConstraint):
            if column and not c.args.get("allow_null"):
                d.columns[column] = replace(d.columns[column], nullable=False)
        elif isinstance(c, exp.GeneratedAsIdentityColumnConstraint) and column:
            if self.dialect in ("postgres", "redshift"):
                d.columns[column] = replace(d.columns[column], nullable=False)
        elif isinstance(c, exp.AutoIncrementColumnConstraint) and column:
            if self.dialect == "mysql":
                d.columns[column] = replace(d.columns[column], nullable=False)
        elif isinstance(c, exp.PrimaryKeyColumnConstraint) and column:
            d.primary = (column,)
            if c.args.get("desc"):  # SQLite keeps an old mistake alive: this one accepts NULL
                d.row_ids.discard(column)
        elif isinstance(c, exp.PrimaryKey):
            d.primary = _names(c.expressions)
        elif isinstance(c, exp.UniqueColumnConstraint):
            named = c.this.expressions if isinstance(c.this, (exp.Schema, exp.Tuple)) else []
            key = _names(named) if named else (column,) if column else ()
            if key:
                d.unique.append(key)
            if c.args.get("nulls"):
                self.note(d.name, f"NULLS NOT DISTINCT on {d.name} was left out: the data may hold several NULLs.")
        elif isinstance(c, (exp.CheckColumnConstraint, exp.Check)):
            try:
                d.checks.append(_vetted(c.this))
            except InvalidInput as e:
                self.note(d.name, f"A CHECK on {d.name} was left out: {_short(c.this.sql(self.dialect))}. {e}")
        elif isinstance(c, (exp.ForeignKey, exp.Reference)):
            self._foreign_key(d, c, column)
        elif isinstance(c, exp.ExcludeColumnConstraint):
            self.note(d.name, f"An exclusion constraint on {d.name} was left out.")

    def _foreign_key(self, d: _Draft, c: exp.Expression, column: str | None) -> None:
        r = c.args["reference"] if isinstance(c, exp.ForeignKey) else c
        target = r.this
        columns = _names(target.expressions) if isinstance(target, exp.Schema) else ()
        table = (target.this if isinstance(target, exp.Schema) else target).name.lower()
        if isinstance(c, exp.ForeignKey):
            d.foreign.append(ForeignKey(_names(c.expressions), table, columns))
        elif column and self.dialect == "mysql":
            self.note(
                d.name,
                f"REFERENCES in the definition of {d.name}.{column} was left out, as in MySQL before version 9. "
                f"Write FOREIGN KEY ({column}) REFERENCES {table} instead.",
            )
        elif column:
            d.foreign.append(ForeignKey((column,), table, columns))
        if "MATCH FULL" in (r.args.get("options") or []) and self.dialect != "mysql":
            self.note(d.name, f"MATCH FULL on {d.name} is read as MATCH SIMPLE: part of a reference may be NULL.")


# ------------------------------------------------------------------------ names


def _last(name: str) -> str:
    """``public."Order Items"`` is the table ``order items`` here. The schema is flat, and case does not count."""
    parts = re.findall(_PART, name)
    last = parts[-1] if parts else name.strip()
    if last[:1] in ('"', "`", "["):
        last = last[1:-1].replace('""', '"')
        last = last.rsplit(".", 1)[-1] if name.strip().startswith("`") else last  # BigQuery quotes a whole path
    return last.lower()


def _first(text: str) -> str:
    m = re.match(_PART, text)
    return _last(m[0]) if m is not None else ""


def _short(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= 70 else f"{text[:67]}..."


def _names(nodes: Iterable[exp.Expression]) -> tuple[str, ...]:
    return tuple((n.this if isinstance(n, exp.Ordered) else n).name.lower() for n in nodes)


# ------------------------------------------------------------------------ types


def _mark_row_id(text: str) -> str:
    """In SQLite only a column declared exactly ``INTEGER PRIMARY KEY`` can never be NULL, and the parser
    does not tell INTEGER from INT. So write it as MEDIUMINT, which means nothing to SQLite either."""
    m = re.match(rf"({_PART}\s+)(INTEGER|MEDIUMINT)\b(.*)", text, _ANY)
    if m is None:
        return text
    ends = r"\s*(?:\Z|--|/\*|(?:PRIMARY|NOT|NULL|UNIQUE|CHECK|DEFAULT|COLLATE|REFERENCES|CONSTRAINT|GENERATED|AS)\b)"
    exact = m[2].upper() == "INTEGER" and re.match(ends, m[3], re.IGNORECASE)
    return f"{m[1]}{'MEDIUMINT' if exact else 'INT'}{m[3]}"


def _one_of(c: Column) -> exp.Expression:
    """What an ENUM says about its column."""
    return exp.In(this=exp.column(c.name), expressions=[exp.Literal.string(x) for x in c.labels])


def _limits(kind: exp.DataType, dialect: str) -> Limits | None:
    """The smallest and the largest number a type holds, if that is worth knowing."""
    if dialect in ("sqlite", "bigquery", "snowflake"):  # one type for all integers, whatever it is called
        return None
    if kind.this == _Kind.YEAR:
        return 0, 2155
    if kind.this in (_Kind.UDECIMAL, _Kind.UDOUBLE):
        return 0, None
    bits = _BITS.get(kind.this)
    if bits is None:
        return None
    return (0, 2**bits - 1) if kind.this in _UNSIGNED else (-(2 ** (bits - 1)), 2 ** (bits - 1) - 1)


def _length(kind: exp.DataType, family: T, dialect: str) -> int | None:
    """VARCHAR(3) holds three characters. DuckDB and SQLite read the 3 and ignore it."""
    if family is not T.TEXT or dialect in ("duckdb", "sqlite") or kind.this == _Kind.ENUM:
        return None
    if kind.this == _Kind.TEXT and dialect != "bigquery":  # MySQL takes TEXT(3) as "three or more"
        return None
    if kind.expressions:
        return int(kind.expressions[0].name) if kind.expressions[0].name.isdigit() else None
    return 1 if kind.this in (_Kind.CHAR, _Kind.NCHAR) else None


def _collation_of(charset: str) -> str:
    """What MySQL 8 takes when only a character set is given."""
    charset = charset.lower()
    known = {"utf8mb4": "", "latin1": "latin1_swedish_ci", "latin5": "latin5_turkish_ci", "binary": "binary"}
    return known.get(charset, f"{charset}_general_ci")


#: Even plain letters are not what they seem: I and i are two letters in Turkish, y counts as i in Lithuanian.
_OWN_ALPHABET = re.compile(r"turkish|azeri|lithuanian|hungarian|_(tr|az|lt|hu)_")


def _like_which(collation: str, dialect: str) -> str:
    """Which of the collations that are modelled this one is like."""
    if dialect == "postgres" or not collation:
        return "the default"
    if dialect != "mysql":
        return "the default" if collation in ("binary", "c", "posix", "utf8") else "nothing"
    if collation == "utf8mb4_0900_ai_ci":
        return "the default"
    # All of these ignore case, as the default does. Beyond ASCII each has its own idea of which letters are the same.
    return "the default, for ASCII" if collation.endswith("_ci") and not _OWN_ALPHABET.search(collation) else "nothing"


def _declared(kind: exp.DataType, family: T, digits: int | None, scale: int | None) -> str:
    """The declaration, as far as it can change an answer: integer width, decimal places, floats."""
    name = getattr(kind.this, "value", "")
    if family is T.INT:
        return "BIGINT" if name in ("BIGINT", "BIGSERIAL", "INT128", "INT256", "UBIGINT", "UINT") else "INTEGER"
    if family is T.REAL and name in ("DOUBLE", "FLOAT", "UDOUBLE"):
        return "DOUBLE PRECISION"
    return decimal_type(digits, scale) if family is T.REAL and scale is not None else ""


def _vetted(check: exp.Expression) -> exp.Expression:
    """A CHECK constraint, held to the same rules as a query. It runs on the same databases."""
    check = spell_out(check)
    for size, node in enumerate(check.walk()):
        if size > MAX_NODES:
            raise InvalidInput("A CHECK constraint in the schema is too large.")
        if isinstance(node, (exp.Query, exp.AggFunc, exp.Window)):
            raise InvalidInput("A CHECK constraint may only look at its own row.")
        if isinstance(node, exp.Identifier):
            node.set("this", plain_name(node.this))
        elif isinstance(node, exp.Column):
            node.set("table", None)
            node.set("db", None)
            node.set("catalog", None)
    refuse_unsafe(check, "A CHECK constraint in the schema")
    return check

"""Values that show what the functions in a query do.

``TRIM(name)`` is ``name`` until a name has a blank at its end, ``LENGTH(code) > 3`` is ``>= 3`` until a code has three
characters, and ``SQRT(n) > 3`` is ``>= 3`` until n is 9. Values at random show none of this. So the functions and
constants in the queries decide what is tried.
"""

from __future__ import annotations

import datetime as dt
import re
from collections.abc import Iterable, Iterator, Sequence
from itertools import zip_longest

from sqlglot import exp

from ..schema import Schema
from ..types import T

LETTERS = "abcdefghijklmnopqrstuvwxyz" * 3
LONGEST = 60  # characters
MOST = 60  # texts

_CASE = (exp.Lower, exp.Upper, exp.Initcap, exp.Like, exp.ILike, exp.RegexpLike, exp.RegexpILike, exp.MD5)
_LENGTH = (exp.Length, exp.Left, exp.Right, exp.Substring, exp.Pad, exp.Reverse, exp.Initcap, exp.MD5)
_PARTS = (
    exp.StrPosition, exp.Replace, exp.SplitPart, exp.SubstringIndex, exp.Split, exp.Contains, exp.StartsWith,
    exp.EndsWith, exp.Trim, exp.Substring, exp.Left, exp.Right, exp.FindInSet, exp.Translate,
)  # fmt: skip


def telling_texts(trees: Iterable[exp.Expression]) -> list[str]:
    """The most telling ones first. Empty if no query looks inside a text."""
    nodes = [n for tree in trees for n in tree.walk()]
    words = [w for w in _words(nodes) if len(w) <= LONGEST]
    numbers = [k for k in _numbers(nodes) if k <= LONGEST]

    def used(*kinds: type[exp.Expression]) -> list[exp.Expression]:
        return [n for n in nodes if isinstance(n, kinds)]

    groups: list[list[str]] = []
    if used(*_CASE) or compares_bytes(nodes):
        groups.append(["A", "Ab", "aB c", "AB"])
    if compares_bytes(nodes):
        groups += [[w.swapcase(), f"{w} ", w.translate({97: "á", 101: "é"})] for w in dict.fromkeys(words)]
    if used(exp.Trim):
        groups.append([" a", "a ", " a b ", " "])
    if used(*_LENGTH):
        sizes = sorted({2, 3, *(k + d for k in numbers for d in (0, 1, -1) if k + d > 0)}, reverse=True)
        groups.append([LETTERS[:size] for size in sizes])
        groups.append(["ba", "a b"])
        if any(n.args.get("binary") for n in used(exp.Length)):  # counts bytes, and this letter has two
            groups.append(["é", *("é" + LETTERS[: size - 1] for size in sizes)])
    if used(*_PARTS):
        for word in dict.fromkeys(words):
            groups.append([f"a{word}b", f"a{word}b{word}c", f"{word}a", f"a{word}", word])
            groups.append([LETTERS[: k - 1] + word for k in numbers if 2 < k <= 10])
    for n in used(exp.Like, exp.ILike):
        pattern = n.expression
        if isinstance(pattern, exp.Literal):
            core = pattern.name.replace("%", "").replace("_", "a")
            groups.append([core.upper(), core.capitalize(), f"x{core}x", f"x{core}", f"{core}x"])
    for n in used(exp.RegexpLike, exp.RegexpILike, exp.RegexpReplace, exp.RegexpSubstr, exp.RegexpExtract):
        pattern = n.expression
        if isinstance(pattern, exp.Literal):
            groups.append(list(_near_matches(pattern.name)))
    if used(exp.Concat, exp.DPipe, exp.ConcatWs):  # what CONCAT(a, b) = 'x-17' may be made of
        for word in words:
            groups.append([part for k in range(1, min(len(word), 9)) for part in (word[:k], word[k:])])
    found = [text for turn in zip_longest(*groups) for text in turn if text]
    return [text for text in dict.fromkeys(found) if len(text) <= LONGEST][:MOST]


def telling_numbers(trees: Iterable[exp.Expression]) -> list[int]:
    """9 for ``SQRT(n) > 3``, 100 for ``LOG(10, n) > 2``, and 10 for ``CAST(n AS TEXT) LIKE '1%'``."""
    nodes = [n for tree in trees for n in tree.walk()]
    numbers = [k for k in _numbers(nodes) if k <= 1000]
    out: list[int] = []
    if any(isinstance(n, (exp.Sqrt, exp.Cbrt)) for n in nodes):
        out += [k**power for k in numbers for power in (2, 3)]
    if any(isinstance(n, (exp.Log, exp.Ln)) for n in nodes):
        out += [base**k for base in (10, 2) for k in numbers if k <= 19]
    if any(
        isinstance(n, (exp.Concat, exp.DPipe, exp.ConcatWs))
        or _casts_to(n, exp.DataType.TEXT_TYPES)
        or n.meta.get("becomes_text")  # as in MySQL's COALESCE(price, '0')
        for n in nodes
    ):
        out += [10, 12]  # as texts, these come before 2
        for word in _words(nodes):
            digits = re.search(r"\d{1,9}", word)
            if digits is not None:
                k = int(digits[0])
                out += [k, 10 * k + 1, 100 * k, *(int(digits[0][:j]) for j in range(1, len(digits[0])))]
    return [k for k in dict.fromkeys(out) if abs(k) <= 10**9][:MOST]


def telling_times(trees: Iterable[exp.Expression]) -> list[dt.time]:
    """``TO_CHAR(at, 'HH24:MI') = '09:30'`` is true for a whole minute, so offer its first and last second."""
    out: list[dt.time] = []
    for word in _words([n for tree in trees for n in tree.walk()]):
        parts = [int(x) for x in word.split(":")] if re.fullmatch(r"\d\d(:\d\d){0,2}", word) else [99]
        if all(x <= limit for x, limit in zip(parts, (23, 59, 59), strict=False)):
            first, last = (dt.time.fromisoformat(word + rest * (3 - len(parts))) for rest in (":00", ":59"))
            out += [first, last, _later(last, 1), _later(first, -1)]
    return list(dict.fromkeys(out))


def _later(t: dt.time, seconds: int) -> dt.time:
    return (dt.datetime.combine(dt.date(2024, 1, 2), t) + dt.timedelta(seconds=seconds)).time()


def readable_texts(
    trees: Iterable[exp.Expression], schema: Schema, days: Sequence[dt.date]
) -> dict[tuple[str, str], list[str]]:
    """For each column that a query reads as numbers or dates, texts for which that works.

    ``CAST(code AS INT)`` stops the query on most other texts, and a query that stops shows nothing.
    """
    nodes = [n for tree in trees for n in tree.walk()]
    out: dict[tuple[str, str], list[str]] = {}
    for n in nodes:
        made: list[str] = []
        if _casts_to(n, exp.DataType.NUMERIC_TYPES):
            made = ["1", "2", "10", "3", "01", "-1"] + [str(k) for j in _numbers(nodes) for k in (j, j + 1)]
        elif isinstance(n, (exp.StrToDate, exp.StrToTime)) and isinstance(n.args.get("format"), exp.Literal):
            try:
                made = [d.strftime(n.args["format"].name) for d in days]
            except ValueError:
                continue
        elif _casts_to(n, exp.DataType.TEMPORAL_TYPES) or isinstance(n, (exp.TsOrDsToDate, exp.Date)):
            made = [d.isoformat() for d in days]
        for column in n.this.find_all(exp.Column) if made and isinstance(n.this, exp.Expression) else ():
            for t in schema.tables.values():
                if column.name in t.names and t.column(column.name).type is T.TEXT:
                    out.setdefault((t.name, column.name), []).extend(made)
    return {at: list(dict.fromkeys(texts))[:MOST] for at, texts in out.items()}


def compares_bytes(nodes: Iterable[exp.Expression]) -> bool:
    """``BINARY name = 'ann'``, with which MySQL tells upper and lower case apart after all, or a ``COLLATE``."""
    binary = (exp.DataType.Type.BINARY, exp.DataType.Type.VARBINARY)
    return any(isinstance(n, exp.Collate) or _casts_to(n, binary) for n in nodes)


def _casts_to(n: exp.Expression, kinds: Iterable[exp.DataType.Type]) -> bool:
    return isinstance(n, (exp.Cast, exp.TryCast)) and n.args["to"].this in kinds


def _words(nodes: Iterable[exp.Expression]) -> list[str]:
    return list(dict.fromkeys(n.name for n in nodes if isinstance(n, exp.Literal) and n.is_string and n.name))


def _numbers(nodes: Iterable[exp.Expression]) -> list[int]:
    found = (n.name for n in nodes if isinstance(n, exp.Literal) and not n.is_string)
    return list(dict.fromkeys(int(x) for x in found if x.isdigit() and len(x) < 10))


def _near_matches(pattern: str) -> Iterator[str]:
    """Texts that a regular expression matches, and some that it just misses."""
    made = [text for repeat, last in ((1, False), (2, True), (0, False)) if (text := _example(pattern, repeat, last))]
    yield from made
    for text in made[:2]:
        yield from (text.upper(), text[:-1], f"{text} {text}", f"{text} ", f" {text}", f"x{text}x", f"{text}1")


#: What stands for each class of characters: the first and the last choice.
_CLASSES = {"d": "09", "w": "a_", "s": "  ", "D": "ax", "W": " -", "S": "a9", "b": "", "y": "", "m": "", "M": ""}


def _example(pattern: str, repeat: int, last: bool) -> str | None:
    """One text that matches, with every ``*`` and ``+`` taken ``repeat`` times. None if the pattern is too much."""
    at = 0

    def branch() -> str:
        nonlocal at
        out = ""
        while at < len(pattern) and pattern[at] not in "|)":
            piece = atom()
            low, high = quantity()
            if low > LONGEST:
                raise ValueError("too long to be of use")
            out += piece * max(low, min(repeat, high))
            if len(out) > LONGEST:
                raise ValueError("too long to be of use")
        return out

    def either() -> str:
        nonlocal at
        options = [branch()]
        while at < len(pattern) and pattern[at] == "|":
            at += 1
            options.append(branch())
        return options[-1 if last else 0]

    def pick(choices: str) -> str:
        return choices[-1 if last else 0] if choices else ""

    def atom() -> str:
        nonlocal at
        c = pattern[at]
        at += 1
        if c == "(":
            if pattern.startswith("?", at):
                at = pattern.index(":", at) + 1
            inner = either()
            at += 1  # the closing bracket
            return inner
        if c == "[":
            return listed()
        if c == "\\":
            at += 1
            return pick(_CLASSES[pattern[at - 1]]) if pattern[at - 1].isalpha() else pattern[at - 1]
        return "" if c in "^$" else pick("ax") if c == "." else c

    def listed() -> str:
        nonlocal at
        end = pattern.index("]", at + 1)
        body, at = pattern[at:end], end + 1
        if body.startswith("^"):
            return next(x for x in "a0 -_!" if x not in body)
        for name, choices in (("alpha", "az"), ("digit", "09"), ("alnum", "a9"), ("space", "  ")):
            if body.startswith(f"[:{name}:"):
                at += 1
                return pick(choices)
        return pick(body.replace("\\", ""))

    def quantity() -> tuple[int, int]:
        nonlocal at
        c = pattern[at : at + 1]
        if c in ("*", "+", "?"):
            at += 1
            low, high = (1 if c == "+" else 0), (1 if c == "?" else 9)
        elif c == "{" and "}" in pattern[at:]:
            end = pattern.index("}", at)
            first, _, second = pattern[at + 1 : end].partition(",")
            at = end + 1
            low, high = int(first or 0), int(second or first or 9)
        else:
            return 1, 1
        if pattern[at : at + 1] == "?":  # as few as possible, which matches the same texts
            at += 1
        return low, high

    if len(pattern) > 100:
        return None
    try:
        text = either()
    except (ValueError, KeyError, IndexError, StopIteration):
        return None
    return text if at == len(pattern) else None

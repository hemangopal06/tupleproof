"""Reviewing the SQL files a branch changes, for pull requests.

For every ``.sql`` file that exists on both sides of a change, the old text is checked against the
new text. dbt models work too: ``ref`` and ``source`` become table names. Any other templating is
left alone and reported as skipped, since guessing what a macro expands to would be worse than
saying nothing.
"""

from __future__ import annotations

import re
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from .checker import Options, check
from .errors import InvalidInput, TupleproofError
from .render import to_markdown
from .report import Report, Verdict
from .schema import Schema

#: Put this in a file whose results are meant to change.
SKIP_MARK = "tupleproof: results change"

_REF = re.compile(r"{{\s*ref\(\s*['\"]([^'\"]+)['\"](?:\s*,\s*['\"]([^'\"]+)['\"])?\s*\)\s*}}")
_SOURCE = re.compile(r"{{\s*source\(\s*['\"][^'\"]+['\"]\s*,\s*['\"]([^'\"]+)['\"]\s*\)\s*}}")
_CONFIG = re.compile(r"{{\s*config\(.*?\)\s*}}", re.DOTALL)
_COMMENT = re.compile(r"{#.*?#}", re.DOTALL)


class Skipped(Exception):
    """This file cannot be checked, for a reason worth telling the author."""


@dataclass
class FileReview:
    path: str
    report: Report | None = None
    skipped: str | None = None

    @property
    def failed(self) -> bool:
        return self.report is not None and self.report.verdict is Verdict.DIFFERENT


def expand_dbt(text: str) -> str:
    """Replace the common dbt calls with plain table names."""
    text = _COMMENT.sub("", _CONFIG.sub("", text))
    text = _REF.sub(lambda m: m[2] or m[1], text)
    text = _SOURCE.sub(lambda m: m[1], text)
    if "{{" in text or "{%" in text:
        raise Skipped("it uses templating other than ref, source and config")
    return text


def _git(root: Path, *args: str) -> str:
    done = subprocess.run(  # noqa: S603 - fixed program, arguments passed without a shell
        ["git", *args],  # noqa: S607
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    if done.returncode != 0:
        raise InvalidInput(f"git {args[0]} failed: {done.stderr.strip()[:300]}")
    return done.stdout


def changed_files(root: Path, base: str, paths: Sequence[str]) -> list[tuple[str, str]]:
    """(old path, new path) of each modified or renamed SQL file since the branch left ``base``."""
    if base.startswith("-"):
        raise InvalidInput("The base must be a branch, tag or commit.")
    fork = _git(root, "merge-base", base, "HEAD").strip()
    raw = _git(root, "diff", "--name-status", "-z", "-M", fork, "--", *(paths or ["*.sql"]))
    parts = raw.split("\0")
    out = []
    k = 0
    while k < len(parts) and parts[k]:
        status = parts[k]
        if status.startswith("R"):
            out.append((parts[k + 1], parts[k + 2]))
            k += 3
        else:
            if status == "M":
                out.append((parts[k + 1], parts[k + 1]))
            k += 2
    return [(a, b) for a, b in out if b.endswith(".sql")]


def review(
    root: Path, base: str, schema: Schema, dialect: str, options: Options, paths: Sequence[str] = ()
) -> list[FileReview]:
    fork = _git(root, "merge-base", base, "HEAD").strip()
    out = []
    for old_path, new_path in changed_files(root, base, paths):
        old = _git(root, "show", f"{fork}:{old_path}")
        new = (root / new_path).read_text(encoding="utf-8")
        out.append(_review_file(new_path, old, new, schema, dialect, options))
    return out


def _review_file(path: str, old: str, new: str, schema: Schema, dialect: str, options: Options) -> FileReview:
    if SKIP_MARK in new:
        return FileReview(path, skipped="it is marked as a change in results")
    try:
        return FileReview(path, check(schema, expand_dbt(old), expand_dbt(new), dialect, options))
    except Skipped as e:
        return FileReview(path, skipped=str(e))
    except TupleproofError as e:
        return FileReview(path, skipped=str(e))


_HEADINGS = {
    Verdict.DIFFERENT: "Results change",
    Verdict.UNKNOWN: "No answer",
    Verdict.TESTED: "No difference found",
    Verdict.PROVEN: "Same results",
}


def reviews_to_markdown(files: list[FileReview]) -> str:
    """One comment for the whole pull request, worst news first."""
    marker = "<!-- tupleproof -->"
    if not files:
        return f"{marker}\n### Tupleproof\n\nNo changed SQL files to check."
    checked = [f for f in files if f.report]
    bad = sum(f.failed for f in files)
    if bad:
        top = f"**{bad} of {len(checked)} rewritten queries can return different results.**"
    elif checked:
        top = f"**No difference in {len(checked)} rewritten {'query' if len(checked) == 1 else 'queries'}.**"
    else:
        top = "None of the changed files could be checked."
    parts = [marker, "### Tupleproof", top]
    order = list(_HEADINGS)
    for f in sorted(checked, key=lambda f: order.index(f.report.verdict)):  # type: ignore[union-attr]
        assert f.report is not None
        heading = _HEADINGS[f.report.verdict]
        if f.report.proof is not None and f.report.proof.ties_covered:
            heading = "Safe"  # one of the answers that the original may give
        body = to_markdown(f.report)
        if f.failed:
            parts.append(f"#### `{f.path}`: {heading}\n\n{body}")
        else:
            parts.append(f"<details><summary><code>{f.path}</code>: {heading}</summary>\n\n{body}\n\n</details>")
    skipped = [f for f in files if f.skipped]
    if skipped:
        parts.append("Not checked:\n" + "\n".join(f"- `{f.path}`: {f.skipped}" for f in skipped))
    if bad:
        parts.append(f"If a change is intended, add `-- {SKIP_MARK}` to the file.")
    return "\n\n".join(parts)

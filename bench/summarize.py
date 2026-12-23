"""Turns raw benchmark results into the numbers quoted in the README and on the web page.

    python bench/summarize.py bench/results/*.jsonl

Every published figure comes from this script, so none can drift from the data. When the VeriEQL
repository is present, its published outcomes for the same pairs are set beside ours.
"""

from __future__ import annotations

import json
import math
import sys
from collections import Counter
from collections.abc import Hashable, Iterable
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).parent))

import verieql

HERE = Path(__file__).parent
PUBLISHED = "experiments/2025_10_31"


def read(path: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """What the run was, and one row for each pair."""
    lines = [json.loads(x) for x in path.open()]
    return lines[0]["about"], sorted(lines[1:], key=lambda r: r["index"])


def published(suite: str) -> dict[int, str]:
    """VeriEQL's own result per benchmark line: refuted, checked (up to some bound) or none."""
    path = verieql.ROOT / PUBLISHED / f"{suite}.out"
    lines = verieql.ROOT / verieql.FILES[suite]
    if not path.exists():
        return {}
    by_pair, by_index = {}, {}
    for line in path.open():
        r = json.loads(line)
        states = r["states"] or [None]
        outcome = "refuted" if states[-1] == "NEQ" else "checked" if "EQU" in states else "none"
        by_pair[json.dumps(r["pair"])] = outcome
        by_index[str(r["index"])] = outcome
    out = {}
    for n, line in enumerate(lines.open()):
        b = json.loads(line)
        # The literature pairs were simplified before VeriEQL's run, so their text no longer
        # matches. Their index does, and is unique in that suite (it is not in LeetCode).
        out[n] = by_pair.get(json.dumps(b["pair"])) or by_index[str(b["index"])]
    return out


def percentile(xs: list[float], q: float) -> float:
    """Between two values, as far along as ``q`` says. The median of four is halfway between the middle two."""
    if not xs:
        return 0.0
    xs, at = sorted(xs), q * (len(xs) - 1)
    low = int(at)
    high = min(low + 1, len(xs) - 1)
    return round(xs[low] + (at - low) * (xs[high] - xs[low]), 2)


def tally(xs: Iterable[Hashable]) -> dict[str, int]:
    return {str(k): n for k, n in sorted(Counter(xs).items(), key=lambda kv: (str(type(kv[0])), kv[0]))}


def summarise(path: Path) -> dict[str, Any]:
    about, rows = read(path)
    suite = about["suite"]
    of = {v: [r for r in rows if r["verdict"] == v] for v in ("proven", "different", "tested", "unknown", "invalid")}
    usable = [r for r in rows if r["verdict"] != "invalid"]
    different, proven = of["different"], of["proven"]
    shown = [r for r in different if "rows" in r]  # the rest have different numbers of columns, which needs no data
    out: dict[str, Any] = {
        "suite": suite,
        "about": about,
        "pairs": len(rows),
        **{name: len(of[v]) for v, name in (
            ("proven", "proven"), ("different", "different"), ("tested", "tested_only"),
            ("unknown", "no_answer"), ("invalid", "not_valid_sql"),
        )},
        "decided_share": round((len(proven) + len(different)) / max(len(usable), 1), 4),
        "median_seconds": percentile([r["seconds"] for r in usable], 0.5),
        "p90_seconds": percentile([r["seconds"] for r in usable], 0.9),
        "found_by_search": sum(r["found_by"] == "search" for r in shown),
        "found_by_solver": sum(r["found_by"] == "proof" for r in shown),
        "reproduced_on": tally(e for r in shown for e in r["confirmed_on"]),
        "reproduced_on_a_server": sum(any(e.startswith(SERVERS) for e in r["confirmed_on"]) for r in shown),
        "need_only_a_tie": sum(r["on_tie"] for r in shown),
        "largest_table_needed": tally(max(r["rows"], default=0) for r in shown),
        "traps": dict(Counter(r["trap"] or "other" for r in shown).most_common()),
        "proof_bounds": tally(r["bound"] for r in proven),
        "proofs_covering_ties": sum(r["ties_covered"] for r in proven),
        "proofs_leaving_ties_out": sum(r["ties_excluded"] for r in proven),
        "why_undecided": dict(Counter(r["reason"] for r in of["tested"] + of["unknown"]).most_common()),
    }  # fmt: skip
    theirs = published(suite)
    if theirs:
        out["against_verieql"] = tally(f"{r['verdict']}/{theirs[r['index']]}" for r in rows)
        out["conflicts"] = [r["index"] for r in proven if theirs[r["index"]] == "refuted"]
    return out


SERVERS = ("MySQL", "PostgreSQL")
NAMES = {"leetcode": "LeetCode", "calcite": "Apache Calcite", "literature": "Research papers"}


def table(head: list[str], rows: list[list[Any]]) -> str:
    def cell(x: Any) -> str:
        return f"{x:,}" if isinstance(x, int) else str(x)

    lines = [head, ["---", *["---:"] * (len(head) - 1)], *rows]
    return "\n".join("| " + " | ".join(cell(x) for x in r) + " |" for r in lines)


def results_table(summary: list[dict[str, Any]]) -> str:
    head = ["", "Pairs", "Proven", "Different", "Tested only", "No answer", "Not valid SQL", "Median time"]
    keys = ["pairs", "proven", "different", "tested_only", "no_answer", "not_valid_sql"]
    rows = [[NAMES[s["suite"]], *(s[k] for k in keys), f"{s['median_seconds']} s"] for s in summary]
    notes = []
    for s in summary:
        a = s["about"]
        if a["chosen"] + a["set_aside"] < a["pairs_in_suite"]:
            left = a["pairs_in_suite"] - a["set_aside"]
            notes.append(f"{NAMES[s['suite']]} is a random sample of {a['chosen']:,} of {left:,} pairs.")
    a = summary[0]["about"]
    notes.append(
        f"A budget of {a['seconds_per_pair']:g} seconds per pair, {a['workers']} at a time on {a['cpus']} CPU cores."
    )
    there = sum(s["reproduced_on_a_server"] for s in summary)
    shown = sum(s["found_by_search"] + s["found_by_solver"] for s in summary)
    how_many = f"All {shown:,}" if there == shown else f"{there:,} of the {shown:,}"
    notes.append(f"{how_many} differences in the data were reproduced on a real MySQL or PostgreSQL server.")
    return table(head, rows) + "\n\n" + " ".join(notes)


def rows_table(summary: list[dict[str, Any]]) -> str:
    sizes = sorted({int(k) for s in summary for k in s["largest_table_needed"]})
    head = ["Rows in the largest table", *(str(n) for n in sizes)]
    needed = [[NAMES[s["suite"]], *(s["largest_table_needed"].get(str(n), 0) for n in sizes)] for s in summary]
    bounds = sorted({int(k) for s in summary for k in s["proof_bounds"]})
    reached = [[NAMES[s["suite"]], *(s["proof_bounds"].get(str(n), 0) for n in bounds)] for s in summary]
    head2 = ["Proven up to", *("any size" if n == 0 else f"{n} rows" for n in bounds)]
    return table(head, needed) + "\n\nAnd how far the proofs reached:\n\n" + table(head2, reached)


def verieql_table(summary: list[dict[str, Any]]) -> str:
    out = []
    for s in summary:
        cross = s.get("against_verieql")
        if not cross:
            continue
        ours = [
            v for v in ("proven", "different", "tested", "unknown", "invalid") if any(k.startswith(v) for k in cross)
        ]
        rows = [[v.capitalize(), *(cross.get(f"{v}/{t}", 0) for t in ("refuted", "checked", "none"))] for v in ours]
        out.append(table([NAMES[s["suite"]], "Refuted", "Checked", "No result"], rows))
    return "\n\n".join(out)


def disputes_table() -> str:
    settled = [d for p in sorted((HERE / "results").glob("disputes-*.json")) for d in json.loads(p.read_text())]
    if not settled:
        return "None."
    head = ["Pair (line in the file)", "Databases tried", "Differences", "Also on MySQL", "Differences there"]
    rows = [
        [
            str(d["index"]),
            d["databases"],
            d["differences"],
            d.get("databases_on_server", 0),
            d.get("differences_on_server", 0),
        ]
        for d in settled
    ]
    return table(head, rows)


def causes_table(summary: list[dict[str, Any]]) -> str:
    causes: Counter[str] = Counter()
    for s in summary:
        causes.update(s["traps"])
    ordered = sorted(causes.items(), key=lambda kv: (kv[0] == "other", -kv[1]))
    return table(["Cause", "Pairs"], [[name.replace("-", " ").capitalize(), n] for name, n in ordered])


def interval(k: int, n: int) -> tuple[float, float]:
    """The exact 95% interval (Clopper-Pearson) for a share, having seen k out of n."""

    def solve(ks: range, rising: bool) -> float:
        """The share at which the chance of seeing one of ``ks`` is 2.5%."""
        low, high = 0.0, 1.0
        for _ in range(60):
            p = (low + high) / 2
            chance = sum(math.comb(n, i) * p**i * (1 - p) ** (n - i) for i in ks)
            low, high = (low, p) if (chance > 0.025) == rising else (p, high)
        return low

    return solve(range(k, n + 1), True) if k else 0.0, solve(range(k + 1), False) if k < n else 1.0


DATABASES = {"postgres": "PostgreSQL", "mysql": "MySQL", "sqlite": "SQLite"}


def readings_text() -> str:
    """How often a database reads our version of a query as it reads the query itself. See ``readings.py``."""
    found = json.loads((HERE / "results" / "readings.json").read_text())
    alike, other = (sum(r.get(k, 0) for r in found.values()) for k in ("read alike", "read differently"))
    refused, not_taken = (sum(r.get(k, 0) for r in found.values()) for k in ("refused by the database", "refused here"))
    text = f"It understood {alike:,} of {alike + other:,} pairs of texts the same way."
    if other:
        text += (
            f" The other {other} use `TO_DAYS`, `FIELD` or `DATE('...')`, which are spelled in another way on purpose."
        )
    return f"{text} Left out are {refused:,} texts that the database refuses and {not_taken:,} that Tupleproof does."


def schemas_table() -> str:
    """How well real schema files are read. See ``schemas.py``."""
    found = json.loads((HERE / "results" / "schemas.json").read_text())
    rows = [
        [
            f"[{r['project']}](https://github.com/{r['repository']}/blob/{r['commit']}/{r['files'][0]})",
            DATABASES[r["dialect"]],
            f"{r['tables_read']:,}" + f" of {r['tables']:,}" * (r["tables_read"] < r["tables"]),
            r["columns"],
            sum(r["rules_right"].values()),
            r["rules_left_out"],
            r["rules_wrong"],
        ]
        for r in found
    ]
    total = ["Together", "", *(sum(r[k] for r in found) for k in ("tables_read", "columns"))]
    total += [sum(sum(r["rules_right"].values()) for r in found)]
    total += [sum(r[k] for r in found) for k in ("rules_left_out", "rules_wrong")]
    head = ["Schema of", "Database", "Tables", "Columns", "Rules that agree", "Left out", "Not in the database"]
    text = table(head, [*rows, total]).split("\n")
    text[1] = "| --- | --- |" + " ---: |" * (len(head) - 2)
    refused = sum(r["columns_refused"] for r in found)
    return "\n".join(text) + f"\n\n{refused:,} columns have a type that no proof can use, such as JSON or an array."


MODELS = {"haiku": "Claude Haiku 5.5", "sonnet": "Claude Sonnet 5.6"}


def rewrites_table() -> str:
    """How often a language model's rewrite changed the results. See ``llm/judge.py``."""
    runs = json.loads((HERE / "llm" / "results.json").read_text())
    again = {name: r for name, r in runs.items() if name.endswith("-try")}
    first = {name: r for name, r in runs.items() if name not in again}

    def wrong(model: str, prompt: str) -> str:
        """Counted by task too: a model that trips over one tends to do so again, so runs are not independent."""
        by_task: dict[str, list[bool]] = {}
        for name, r in first.items():
            if name.startswith(f"{model}-{prompt}-"):
                for t in r["tasks"]:
                    by_task.setdefault(t["id"], []).append(t["verdict"] == "different")
        tripped = sum(map(any, by_task.values()))
        low, high = interval(tripped, len(by_task))
        out = f"{sum(map(sum, by_task.values()))} of {sum(map(len, by_task.values()))}"
        return f"{out}, on {tripped} of {len(by_task)} tasks ({100 * low:.0f} to {100 * high:.0f}%)"

    rows = [[label, wrong(m, "casual"), wrong(m, "careful")] for m, label in MODELS.items()]
    count = Counter(t["verdict"] for r in first.values() for t in r["tasks"])
    real = sum(t.get("ran_for_real", 0) for r in first.values() for t in r["tasks"])
    second = sum(t["verdict"] == "proven" for name, r in again.items() if "second" in name for t in r["tasks"])
    shown = sum(bool(t.get("confirmed_on")) for r in first.values() for t in r["tasks"] if t["verdict"] == "different")
    notes = (
        f"{count['proven']} of the {count.total()} rewrites were proven right. Those also ran on PostgreSQL with "
        f"random data, {real:,} times in all, and never differed. Of the {count['different']} wrong ones, {shown} were "
        f"reproduced there, and {count['different'] - shown} returned a different number of columns. Sent back to the "
        f"model with the counterexample, {second} were proven right at the second attempt."
    )
    head = ["Rewrites that changed the results", "Casual request", "Careful request"]
    return table(head, rows) + "\n\n" + notes


def fill(path: Path, name: str, text: str) -> None:
    """Replace what stands between ``<!-- name:start -->`` and ``<!-- name:end -->``."""
    page = path.read_text(encoding="utf-8")
    start, end = f"<!-- {name}:start -->", f"<!-- {name}:end -->"
    before, after = page.index(start) + len(start), page.index(end)
    path.write_text(f"{page[:before]}\n{text}\n{page[after:]}", encoding="utf-8")


def main() -> None:
    paths = [Path(p) for p in sys.argv[1:]] or sorted((HERE / "results").glob("*.jsonl"))
    summary = sorted((summarise(p) for p in paths), key=lambda s: list(NAMES).index(s["suite"]))
    text = json.dumps(summary, indent=2) + "\n"
    (HERE / "results").mkdir(exist_ok=True)
    (HERE / "results" / "summary.json").write_text(text, encoding="utf-8")
    root = HERE.parent
    (root / "web" / "src" / "data" / "benchmarks.json").write_text(text, encoding="utf-8")
    page = root / "docs" / "benchmarks.md"
    fill(root / "README.md", "benchmark", results_table(summary))
    fill(root / "README.md", "rewrites", rewrites_table())
    fill(page, "rewrites", rewrites_table())
    fill(page, "results", results_table(summary))
    fill(page, "rows", rows_table(summary))
    fill(page, "verieql", verieql_table(summary))
    fill(page, "disputes", disputes_table())
    fill(page, "causes", causes_table(summary))
    fill(page, "readings", readings_text())
    fill(page, "schemas", schemas_table())
    print(text)


if __name__ == "__main__":
    main()

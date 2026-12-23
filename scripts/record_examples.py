"""Runs every gallery example through the real engine and saves the reports for the web page.

The page shows these at once, before anyone presses a button. They are recordings of real checks,
so run this again after changing the engine:

    python scripts/record_examples.py [--replay postgresql://...]
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
from pathlib import Path

from tupleproof import Options, __version__, check
from tupleproof.engines import replayers
from tupleproof.gallery import EXAMPLES

OUT = Path(__file__).parent.parent / "web" / "src" / "data" / "recorded.json"


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--replay", action="append", help="scratch server that must also reproduce each difference")
    replay_on = replayers(*(p.parse_args().replay or []))
    reports = {}
    for e in EXAMPLES:
        r = check(e.schema, e.a, e.b, e.dialect, Options(seconds=30, replay_on=replay_on))
        assert (r.verdict.value == "proven") == e.same, f"{e.id}: {r.summary}"
        reports[e.id] = r.to_dict()
        print(f"{e.id:26} {r.verdict.value:10} {r.milliseconds} ms")
    data = {
        "version": __version__,
        "recorded_on": dt.date.today().isoformat(),
        "examples": [e.to_dict() for e in EXAMPLES],
        "reports": reports,
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(data, indent=1) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()

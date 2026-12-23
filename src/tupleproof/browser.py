"""The entry point used when the engine runs inside a web page (see ``web/src/engine/worker.ts``).

There is no solver there, so a check can find a difference or report how much it tested. The one thing
it can prove is that two queries are the same query written differently.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from .checker import Options, check
from .errors import TupleproofError


def run(request: str, progress: Callable[[str], Any]) -> str:
    r = json.loads(request)
    options = Options(prove=False, seconds=6, max_rows=int(r.get("max_rows", 4)))
    try:
        report = check(r["schema"], r["a"], r["b"], r["dialect"], options, lambda e: progress(json.dumps(e)))
        return json.dumps({"report": report.to_dict()})
    except TupleproofError as e:
        return json.dumps({"error": str(e)})

"""Sends many different checks to a running service and times the answers.

    python scripts/load_test.py http://localhost:8000 --checks 200 --clients 20

Every check is new to the service, because identical questions are answered from the first result.
Start the server with TUPLEPROOF_REQUESTS_PER_MINUTE high enough, or the rate limit will do its job.
"""

from __future__ import annotations

import argparse
import asyncio
import collections
import json
import statistics
import time
import uuid

import httpx

from tupleproof.gallery import EXAMPLES


async def one(client: httpx.AsyncClient, k: int, run: str) -> tuple[str, bool, float]:
    """Submit one check, follow its event stream, and say whether the verdict was the right one."""
    e = EXAMPLES[k % len(EXAMPLES)]
    started = time.monotonic()
    body = {"schema": f"{e.schema}\n-- {run} {k}", "a": e.a, "b": e.b, "dialect": e.dialect, "max_rows": 3}
    r = await client.post("/api/v1/checks", json=body)
    if r.status_code != 202:
        return f"HTTP {r.status_code}", False, time.monotonic() - started
    async with client.stream("GET", f"/api/v1/checks/{r.json()['id']}/events") as events:
        async for line in events.aiter_lines():
            if line.startswith("data: ") and '"report"' in line:
                check = json.loads(line[6:])
                verdict = check["report"]["verdict"] if check["report"] else "failed"
                right = verdict == ("proven" if e.same else "different")
                return verdict, right, time.monotonic() - started
    return "no result", False, time.monotonic() - started


async def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("url")
    p.add_argument("--checks", type=int, default=100)
    p.add_argument("--clients", type=int, default=10, help="checks waiting for an answer at any one time")
    args = p.parse_args()
    run = uuid.uuid4().hex[:8]
    gate = asyncio.Semaphore(args.clients)

    async with httpx.AsyncClient(base_url=args.url, timeout=300) as client:

        async def limited(k: int) -> tuple[str, bool, float]:
            async with gate:
                return await one(client, k, run)

        started = time.monotonic()
        results = await asyncio.gather(*(limited(k) for k in range(args.checks)))
        took = time.monotonic() - started

    times = sorted(t for _, _, t in results)
    print(json.dumps({
        "checks": args.checks,
        "clients": args.clients,
        "answers": collections.Counter(v for v, _, _ in results),
        "right": sum(ok for _, ok, _ in results),
        "seconds": round(took, 1),
        "checks_per_second": round(args.checks / took, 2),
        "median_seconds": round(statistics.median(times), 2),
        "p95_seconds": round(times[int(0.95 * (len(times) - 1))], 2),
    }, indent=1))  # fmt: skip


if __name__ == "__main__":
    asyncio.run(main())

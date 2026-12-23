"""Collects what the in-browser engine needs into ``web/public/engine``.

    python scripts/build_browser_engine.py

The engine is the same Python code the server runs, on CPython compiled to WebAssembly. Pyodide and
the DuckDB wheel built for it are pinned by hash, sqlglot is the version in ``uv.lock``, and
Tupleproof itself is built from this checkout. Downloads are kept in ``.engine-cache``. Needs uv.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import tarfile
import tomllib
import urllib.request
from io import BytesIO
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "web" / "public" / "engine"
CACHE = ROOT / ".engine-cache"

VERSION = "314.0.8"
PYODIDE = f"https://registry.npmjs.org/pyodide/-/pyodide-{VERSION}.tgz"
PYODIDE_SHA256 = "9a52704e0ae5b07aaacb8e4fed9f1658e8024694a078695ea45ac79dee4cefcb"
WHEELS = f"https://cdn.jsdelivr.net/pyodide/v{VERSION}/full"
CORE = ["pyodide.mjs", "pyodide.asm.mjs", "pyodide.asm.wasm", "python_stdlib.zip", "pyodide-lock.json"]


def fetch(url: str, sha256: str) -> bytes:
    """Download once, and never accept a file that is not the expected one."""
    kept = CACHE / url.rsplit("/", 1)[1]
    if not kept.exists():
        CACHE.mkdir(exist_ok=True)
        with urllib.request.urlopen(url, timeout=120) as r:  # noqa: S310 - fixed https URLs above
            kept.write_bytes(r.read())
    data = kept.read_bytes()
    if hashlib.sha256(data).hexdigest() != sha256:
        kept.unlink()
        raise SystemExit(f"{url} does not have the expected contents. Nothing was built.")
    return data


def main() -> None:
    shutil.rmtree(OUT, ignore_errors=True)
    OUT.mkdir(parents=True)

    with tarfile.open(fileobj=BytesIO(fetch(PYODIDE, PYODIDE_SHA256))) as archive:
        for name in CORE:
            member = archive.extractfile(f"package/{name}")
            assert member is not None
            (OUT / name).write_bytes(member.read())

    duckdb = json.loads((OUT / "pyodide-lock.json").read_text())["packages"]["duckdb"]
    (OUT / duckdb["file_name"]).write_bytes(fetch(f"{WHEELS}/{duckdb['file_name']}", duckdb["sha256"]))

    locked = tomllib.loads((ROOT / "uv.lock").read_text())["package"]
    sqlglot = next(p for p in locked if p["name"] == "sqlglot")["wheels"][0]
    name = sqlglot["url"].rsplit("/", 1)[1]
    (OUT / name).write_bytes(fetch(sqlglot["url"], sqlglot["hash"].removeprefix("sha256:")))

    subprocess.run(["uv", "build", "--wheel", "--quiet", "--out-dir", str(OUT)], cwd=ROOT, check=True)  # noqa: S603, S607
    (OUT / ".gitignore").unlink(missing_ok=True)

    own = next(OUT.glob("tupleproof-*.whl")).name
    # The page counts bytes as they arrive to show progress. Scripts are loaded by other means.
    counted = [p for p in OUT.iterdir() if p.suffix != ".mjs"]
    manifest = {"bytes": sum(p.stat().st_size for p in counted), "wheels": [name, own]}
    (OUT / "manifest.json").write_text(json.dumps(manifest, indent=1) + "\n")
    print(f"{OUT.relative_to(ROOT)}: {sum(p.stat().st_size for p in OUT.iterdir()) / 1e6:.1f} MB")


if __name__ == "__main__":
    main()

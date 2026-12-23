/// <reference lib="webworker" />
import type { CheckInput, Progress, Report } from "../types";
import type { WorkerMessage } from "./browser";

/**
 * The Python engine, compiled to WebAssembly by the Pyodide project, with DuckDB beside it.
 *
 * It is the same code the server runs, minus the solver: Z3's browser build needs a kind of shared
 * memory that ordinary web pages are not allowed to use. So this can find differences, and says
 * "tested" where the server could say "proven".
 */

interface Pyodide {
  loadPackage(names: string[], options?: { messageCallback?: (m: string) => void }): Promise<unknown>;
  unpackArchive(data: ArrayBuffer, format: string): void;
  runPython(code: string): unknown;
  globals: { get(name: string): (...args: unknown[]) => unknown };
  FS: { writeFile(path: string, data: string): void };
}

interface Manifest {
  /** Total bytes, so that progress can be shown honestly. */
  bytes: number;
  wheels: string[];
}

const base = new URL(/* @vite-ignore */ "../engine/", self.location.href);
let ready: Promise<Pyodide> | null = null;

function send(message: WorkerMessage): void {
  self.postMessage(message);
}

async function boot(): Promise<Pyodide> {
  const progress = (loaded: number): void =>
    send({ kind: "progress", progress: { stage: "load", loaded: Math.min(loaded, 1) } });
  progress(0);
  const manifest = (await (await fetch(new URL("manifest.json", base))).json()) as Manifest;

  // Count bytes as they arrive, whoever asks for them.
  let received = 0;
  const plainFetch = self.fetch.bind(self);
  self.fetch = async (...args) => {
    const response = await plainFetch(...args);
    if (!response.body) return response;
    const counter = new TransformStream<Uint8Array, Uint8Array>({
      transform(chunk, out) {
        received += chunk.byteLength;
        progress(received / manifest.bytes);
        out.enqueue(chunk);
      },
    });
    return new Response(response.body.pipeThrough(counter), response);
  };

  const url = new URL("pyodide.mjs", base).href;
  const { loadPyodide } = (await import(/* @vite-ignore */ url)) as {
    loadPyodide(o: { indexURL: string; packageBaseUrl: string }): Promise<Pyodide>;
  };
  const py = await loadPyodide({ indexURL: base.href, packageBaseUrl: base.href });
  await py.loadPackage(["duckdb"]);
  for (const wheel of manifest.wheels) {
    const data = await (await self.fetch(new URL(wheel, base))).arrayBuffer();
    py.unpackArchive(data, "wheel");
  }
  self.fetch = plainFetch;
  py.runPython(PYTHON);
  progress(1);
  return py;
}

const PYTHON = `
import json, sys, types

class _Missing:
    """Stands in for the solver, which the search never calls."""
    def __getattr__(self, name): return _Missing()
    def __call__(self, *a, **k): return _Missing()
    def __mul__(self, other): return _Missing()
    def __setitem__(self, key, value): pass

def _stub(name):
    module = types.ModuleType(name)
    module.__getattr__ = lambda attribute: _Missing()
    return module

sys.modules["z3"] = _stub("z3")
sys.modules["z3.z3core"] = sys.modules["z3"].z3core = _stub("z3.z3core")

from tupleproof.browser import run
`;

self.onmessage = async ({ data }: MessageEvent<CheckInput>) => {
  let py: Pyodide;
  try {
    py = await (ready ??= boot());
  } catch {
    ready = null;
    send({ kind: "error", message: "What checks your own queries could not be loaded here. The examples still work." });
    return;
  }
  try {
    const run = py.globals.get("run");
    const text = run(JSON.stringify(data), (event: string) => {
      send({ kind: "progress", progress: JSON.parse(event) as Progress });
    }) as string;
    const answer = JSON.parse(text) as { report?: Report; error?: string };
    if (answer.report) send({ kind: "report", report: answer.report });
    else send({ kind: "error", message: answer.error ?? "The check failed." });
  } catch (e) {
    ready = null;
    const why = e instanceof Error ? `: ${e.message.split("\n")[0]}` : ".";
    send({ kind: "error", message: `The engine stopped${why}` });
  }
};

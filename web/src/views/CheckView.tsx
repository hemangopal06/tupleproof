import { useState } from "react";
import { Answer } from "../components/Answer";
import { Mark } from "../components/Mark";
import { SqlEditor } from "../components/SqlEditor";
import { EXAMPLES, REPORTS, recordedAnswer } from "../data";
import type { Engine, Example, Progress } from "../types";
import { useChecker } from "../useChecker";

const DIALECTS = [
  ["postgres", "PostgreSQL"],
  ["duckdb", "DuckDB"],
  ["mysql", "MySQL"],
  ["snowflake", "Snowflake"],
  ["bigquery", "BigQuery"],
  ["redshift", "Redshift"],
  ["sqlite", "SQLite"],
] as const;

function doing(p: Progress | null): string {
  switch (p?.stage) {
    case "load":
      return "Loading the engine into this page";
    case "search":
      return `Trying small databases: ${(p.tested ?? 0).toLocaleString("en")} so far`;
    case "prove":
      return `Proving for tables of up to ${p.bound} ${p.bound === 1 ? "row" : "rows"}`;
    case "depends":
      return "Working out which of your constraints the proof needs";
    case "audit":
      return "Checking the proof against a real engine";
    case "shrink":
      return "Found a difference. Making the example smaller";
    case "fix":
      return "Working out what would make the rewrite safe";
    default:
      return "Reading the queries";
  }
}

const first = EXAMPLES[0] as Example;

export function CheckView({ engine }: { engine: Engine | null }) {
  const [example, setExample] = useState<string>(first.id);
  const [schema, setSchema] = useState(first.schema);
  const [a, setA] = useState(first.a);
  const [b, setB] = useState(first.b);
  const [dialect, setDialect] = useState(first.dialect);
  const [rows, setRows] = useState(4);
  const { run, start, display } = useChecker(engine, REPORTS[first.id] ?? null);

  function open(id: string) {
    const next = EXAMPLES.find((e) => e.id === id);
    setExample(id);
    if (!next) return;
    setSchema(next.schema);
    setA(next.a);
    setB(next.b);
    setDialect(next.dialect);
    const report = REPORTS[id];
    display(report ? { state: "done", report } : { state: "idle" });
  }

  function edit(set: (v: string) => void) {
    return (v: string) => {
      set(v);
      setExample("");
      if (run.state !== "running") display({ state: "idle" });
    };
  }

  function check() {
    const input = { schema, a, b, dialect };
    // The browser engine cannot prove anything. For an untouched example, the recorded proof is better.
    const known = engine?.kind === "browser" ? recordedAnswer(input) : null;
    if (known) display({ state: "done", report: known });
    else void start({ ...input, max_rows: rows });
  }

  const busy = run.state === "running";
  const claim = EXAMPLES.find((e) => e.id === example)?.claim;
  return (
    <main>
      <div className="band">
        <div className="inner">
          <div className="intro">
            <div>
              <h1>Did the rewrite change the answer?</h1>
              <p>
                Paste a query and its new version. Tupleproof proves they return the same rows, or finds the smallest data
                where they don&rsquo;t.
              </p>
            </div>
            <div className="field">
              <label htmlFor="example">Example</label>
              <select id="example" value={example} onChange={(e) => open(e.target.value)}>
                <option value="">Your own queries</option>
                {EXAMPLES.map((e) => (
                  <option key={e.id} value={e.id}>
                    {e.title}
                  </option>
                ))}
              </select>
              <p className="soft">{claim ? <>&ldquo;{claim}&rdquo;</> : "Edit any of the three panes below."}</p>
            </div>
          </div>
        </div>
      </div>
      <div className="band">
        <div className="inner sheets">
          <div className="sheet tables">
            <label htmlFor="schema">
              Tables <small>CREATE TABLE statements, or a dump</small>
            </label>
            <SqlEditor id="schema" label="Tables" value={schema} dialect={dialect} onChange={edit(setSchema)} onSubmit={check} />
          </div>
          <div className="sheet a">
            <label htmlFor="a">Original</label>
            <SqlEditor id="a" label="Original query" value={a} dialect={dialect} onChange={edit(setA)} onSubmit={check} />
          </div>
          <div className="sheet b">
            <label htmlFor="b">Rewrite</label>
            <SqlEditor id="b" label="Rewritten query" value={b} dialect={dialect} onChange={edit(setB)} onSubmit={check} />
          </div>
        </div>
      </div>
      <div className="band">
        <div className="inner controls">
          <div className="field">
            <label htmlFor="dialect">Database</label>
            <select id="dialect" value={dialect} onChange={(e) => edit(setDialect)(e.target.value)}>
              {DIALECTS.map(([value, label]) => (
                <option key={value} value={value}>
                  {label}
                </option>
              ))}
            </select>
          </div>
          {engine?.kind !== "browser" && (
            <div className="field">
              <label htmlFor="rows">Prove for tables of up to</label>
              <select id="rows" value={rows} onChange={(e) => setRows(Number(e.target.value))}>
                {[2, 3, 4, 5, 6].map((n) => (
                  <option key={n} value={n}>
                    {n} rows
                  </option>
                ))}
              </select>
            </div>
          )}
          {engine?.kind === "browser" && (
            <p className="soft">
              Your own queries run inside this page and are never uploaded. This version can find differences. Proving there
              are none takes the full version.
            </p>
          )}
          <div className="go">
            <kbd>Ctrl + Enter</kbd>
            <button type="button" className="main" onClick={check} disabled={busy || !engine}>
              {busy ? "Checking" : "Check the rewrite"}
            </button>
          </div>
        </div>
      </div>
      <div aria-live="polite">
        {run.state === "running" && (
          <div className="band">
            <div className="inner working">
              <Mark state="wait" />
              <div>
                <strong>{doing(run.progress)}</strong>
                {run.progress?.stage === "load" && (
                  <div className="bar">
                    <span style={{ width: `${Math.round(100 * (run.progress.loaded ?? 0))}%` }} />
                  </div>
                )}
              </div>
            </div>
          </div>
        )}
        {run.state === "failed" && (
          <div className="band">
            <div className="inner">
              <div className="problem" role="alert">
                <strong>The check could not run</strong>
                <p>{run.message}</p>
              </div>
            </div>
          </div>
        )}
        {run.state === "done" && <Answer report={run.report} />}
      </div>
    </main>
  );
}

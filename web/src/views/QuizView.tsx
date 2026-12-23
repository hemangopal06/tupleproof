import { useMemo, useRef, useState } from "react";
import { Grid } from "../components/Grid";
import { Mark } from "../components/Mark";
import { SqlEditor } from "../components/SqlEditor";
import { EXAMPLES, REPORTS } from "../data";
import type { Example, Report } from "../types";

/** Mixed so that neither answer runs for long, and the friendliest pair comes first. */
const ORDER = [
  "no-orders",
  "de-morgan",
  "january",
  "count-paid-by-customer",
  "next-day",
  "customer-totals",
  "has-ordered",
  "newest-order",
  "newest-order-stable",
  "latest-order-fixed",
  "average-stars",
  "average-stars-postgres",
];

function verdictOf(guess: boolean, e: Example): string {
  if (guess === e.same) return e.same ? "Right. They always match." : "Right. They can differ.";
  return e.same ? "They do match, on every database." : "They can give different answers.";
}

function closing(right: number, total: number): string {
  if (right === total) return "Every one of them. Nicely done.";
  if (right >= total * 0.7) return "Good eye. The ones that slip through are the ones that reach production.";
  return "These are hard to see by eye, which is the point.";
}

export function QuizView() {
  const pairs = useMemo(() => ORDER.map((id) => EXAMPLES.find((e) => e.id === id)).filter((e) => e !== undefined), []);
  const [at, setAt] = useState(0);
  const [guesses, setGuesses] = useState<boolean[]>([]);
  const next = useRef<HTMLButtonElement>(null);
  const e = pairs[at];
  const guess = guesses[at];
  const right = guesses.filter((g, i) => g === pairs[i]?.same).length;

  function answer(same: boolean) {
    setGuesses((g) => [...g, same]);
    // Move focus to the button that replaces the two just used, so the keyboard is not stranded.
    setTimeout(() => next.current?.focus(), 0);
  }

  if (!e) {
    return (
      <main className="band">
        <div className="inner quiz">
          <h1>
            You got {right} of {pairs.length}
          </h1>
          <p>{closing(right, pairs.length)}</p>
          <ul className="list">
            {pairs.map((p, i) => (
              <li key={p.id}>
                <strong>{p.title}</strong>: {p.same ? "always the same" : (REPORTS[p.id]?.explanation?.title ?? "different")}
                {guesses[i] === p.same ? "" : " (you said otherwise)"}
              </li>
            ))}
          </ul>
          <div className="ask">
            <button
              type="button"
              className="main big"
              onClick={() => {
                setAt(0);
                setGuesses([]);
              }}
            >
              Play again
            </button>
          </div>
        </div>
      </main>
    );
  }

  return (
    <main className="band">
      <div className="inner quiz">
        <h1>Same answer, or not?</h1>
        <ol className="dots" aria-label={`Question ${at + 1} of ${pairs.length}`}>
          {pairs.map((p, i) => {
            const g = guesses[i];
            const state = g === undefined ? (i === at ? "now" : "") : g === p.same ? "right" : "wrong";
            return <li key={p.id} className={state} />;
          })}
        </ol>
        <p>
          <strong>{e.title}.</strong> The person who rewrote this query says: &ldquo;{e.claim}&rdquo;
          {e.dialect === "mysql" && " This one runs on MySQL."}
          {e.id === "average-stars-postgres" && " This one runs on PostgreSQL, like the rest."}
        </p>
        <div className="duo">
          <div className="sheet a">
            <h3>Original</h3>
            <SqlEditor key={`${e.id}-a`} id="quiz-a" label="Original query" value={e.a} />
          </div>
          <div className="sheet b">
            <h3>Rewrite</h3>
            <SqlEditor key={`${e.id}-b`} id="quiz-b" label="Rewritten query" value={e.b} />
          </div>
        </div>
        {guess === undefined ? (
          <div className="ask">
            <button type="button" className="big" onClick={() => answer(true)}>
              Same answer
            </button>
            <button type="button" className="big" onClick={() => answer(false)}>
              Can differ
            </button>
          </div>
        ) : (
          <>
            <div className="told" role="status">
              <Mark state={e.same ? "same" : "apart"} />
              <div>
                <h2>{verdictOf(guess, e)}</h2>
                <Told report={REPORTS[e.id]} />
              </div>
            </div>
            <div className="ask">
              <button ref={next} type="button" className="main big" onClick={() => setAt(at + 1)}>
                {at + 1 === pairs.length ? "See your score" : "Next pair"}
              </button>
            </div>
          </>
        )}
        <details>
          <summary>The tables these queries read</summary>
          <pre className="block" tabIndex={0}>
            <code style={{ display: "block", padding: 16 }}>{e.schema.trim()}</code>
          </pre>
        </details>
      </div>
    </main>
  );
}

function Told({ report }: { report: Report | undefined }) {
  if (!report) return null;
  if (report.verdict === "proven") {
    const bound = report.proof?.bound ?? 0;
    return <p>The solver covered every possible database with up to {bound} rows in each table and found no exception.</p>;
  }
  const ce = report.counterexample;
  return (
    <>
      <p className="why">
        <strong>{report.explanation?.title}</strong>
      </p>
      <p>{report.explanation?.detail}</p>
      {ce?.tables.map((t) => {
        const keep = t.columns.map((_, i) => i).filter((i) => t.used[i]);
        return t.rows.length > 0 ? (
          <Grid
            key={t.name}
            caption={t.name}
            columns={keep.map((i) => t.columns[i] ?? "")}
            rows={t.rows.map((r) => keep.map((i) => r[i] ?? null))}
          />
        ) : (
          <p key={t.name}>
            <strong>{t.name}</strong> is empty
          </p>
        );
      })}
    </>
  );
}

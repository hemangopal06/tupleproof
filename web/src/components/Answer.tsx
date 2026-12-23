import { useState } from "react";
import type { Counterexample, Fix, Proof, Report } from "../types";
import { Code } from "./Code";
import { Grid } from "./Grid";
import { Mark } from "./Mark";

const plural = (n: number, word: string): string => `${n.toLocaleString("en")} ${word}${n === 1 ? "" : "s"}`;

function headline(r: Report): string {
  if (r.verdict === "proven") {
    if (!r.proof || r.proof.bound === 0) return "Proven to match on any data";
    return `Proven ${r.proof.ties_covered ? "safe" : "to match"}, for tables of up to ${plural(r.proof.bound, "row")}`;
  }
  if (r.verdict === "tested") return `No difference in ${plural(r.databases_tested, "test database")}`;
  if (r.verdict === "unknown") return "No answer this time";
  const size = r.counterexample?.tables.reduce((n, t) => n + t.rows.length, 0);
  if (size === undefined) return "The results have different shapes";
  if (size === 0) return "Different, even on empty tables";
  if (r.counterexample?.on_tie) return `Can differ when rows tie. ${plural(size, "row")} are enough to show it`;
  return `Different. ${plural(size, "row")} of data ${size === 1 ? "is" : "are"} enough to show it`;
}

function lead(r: Report): string | null {
  if (r.verdict === "proven") {
    if (!r.proof || r.proof.bound === 0) return "These are the same query with different spelling.";
    const covered = "Every possible database of that size was covered, not a sample of them.";
    if (r.proof.ties_covered)
      return `The original may give more than one answer, and the rewrite always returns one of them. ${covered}`;
    return covered + (r.proof.ties_excluded ? " Data where rows tie is the one exception." : "");
  }
  if (r.verdict === "tested" || r.verdict === "unknown") {
    const why = r.reason ? r.reason.charAt(0).toUpperCase() + r.reason.slice(1) : "";
    return r.verdict === "tested" ? `This is evidence, not a proof. ${why}` : why;
  }
  return r.explanation?.detail ?? r.summary;
}

/** Everything a check found, worst news first. */
export function Answer({ report }: { report: Report }) {
  const { proof, counterexample, fixes, caveats, explanation } = report;
  return (
    <section className={`answer ${report.verdict}`} aria-label="Result">
      <div className="finding-band band">
        <div className="inner finding">
          <Mark state={report.verdict === "different" ? "apart" : "same"} />
          <div>
            <h2>{headline(report)}</h2>
            {explanation && <p className="why">{explanation.title}</p>}
            <p>{lead(report)}</p>
            {counterexample?.note && <p>{counterexample.note}</p>}
          </div>
        </div>
      </div>
      {counterexample && <Evidence ce={counterexample} />}
      <div className="band">
        <div className="inner follow">
          <div className="pair">
            {fixes.length > 0 && <SafeIf fixes={fixes} />}
            {proof && proof.bound > 0 && <Coverage proof={proof} />}
            {counterexample && (
              <section>
                <h3>Run it yourself</h3>
                <p>
                  This builds the tables above and runs both queries.
                  {counterexample.on_tie && " Rows tie here, so your database may happen to pick the other one."}
                </p>
                <Code text={counterexample.script} label="SQL script" />
              </section>
            )}
            {caveats.length > 0 && (
              <section>
                <h3>Worth knowing</h3>
                <ul className="list">
                  {caveats.map((c) => (
                    <li key={c}>{c}</li>
                  ))}
                </ul>
              </section>
            )}
          </div>
          <p className="meta">{footnote(report)}</p>
        </div>
      </div>
    </section>
  );
}

function footnote(r: Report): string {
  const parts = [`Answered in ${(r.milliseconds / 1000).toFixed(1)} seconds.`];
  if (r.databases_tested) parts.push(`${plural(r.databases_tested, "test database")} tried.`);
  if (r.counterexample?.confirmed_on.length) {
    parts.push(`Difference reproduced on ${r.counterexample.confirmed_on.join(" and ")}.`);
  }
  return parts.join(" ");
}

function Evidence({ ce }: { ce: Counterexample }) {
  const [all, setAll] = useState(false);
  const hidden = ce.tables.some((t) => t.used.includes(false));
  return (
    <div className="evidence">
      <section className="data">
        <h3>With this data</h3>
        {ce.tables.map((t) => {
          const some = t.used.some(Boolean);
          const keep = t.columns.map((_, i) => i).filter((i) => all || !some || t.used[i]);
          return t.rows.length ? (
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
        {hidden && (
          <label className="toggle">
            <input type="checkbox" checked={all} onChange={(e) => setAll(e.target.checked)} />
            Show columns the queries ignore
          </label>
        )}
      </section>
      <section className="ra">
        <h3>The original returns</h3>
        {ce.result_a.rows.length ? (
          <Grid columns={ce.result_a.columns} rows={ce.result_a.rows} alone={ce.order_only ? [] : ce.result_a.unmatched} />
        ) : (
          <p className="none">No rows</p>
        )}
      </section>
      <section className="rb">
        <h3>The rewrite returns</h3>
        {ce.result_b.rows.length ? (
          <Grid columns={ce.result_b.columns} rows={ce.result_b.rows} alone={ce.order_only ? [] : ce.result_b.unmatched} />
        ) : (
          <p className="none">No rows</p>
        )}
      </section>
    </div>
  );
}

function SafeIf({ fixes }: { fixes: Fix[] }) {
  const [kind, setKind] = useState<"ddl" | "dbt" | "probe">("ddl");
  const first = fixes[0];
  if (!first) return null;
  const labels = { ddl: "Enforce it", dbt: "Test it in dbt", probe: "Check your data" } as const;
  const text = first.assumptions.map((a) => (kind === "probe" ? `${a.probe};` : a[kind])).join("\n");
  return (
    <section>
      <h3>The rewrite is safe if {first.assumptions.map((a) => a.sentence).join(" and ")}</h3>
      <p>
        That is the least that has to be true. With it, the queries are proven to match for tables of up to{" "}
        {plural(first.bound, "row")}.
      </p>
      <div className="choice" role="group" aria-label="What to do with the condition">
        {(Object.keys(labels) as (keyof typeof labels)[]).map((k) => (
          <button key={k} type="button" aria-pressed={kind === k} onClick={() => setKind(k)}>
            {labels[k]}
          </button>
        ))}
      </div>
      <Code text={text} label={labels[kind]} />
      {fixes.length > 1 && (
        <p>
          It is also safe if{" "}
          {fixes
            .slice(1)
            .map((f) => f.assumptions.map((a) => a.sentence).join(" and "))
            .join(", or if ")}
          .
        </p>
      )}
    </section>
  );
}

function DependsOn({ proof }: { proof: Proof }) {
  const rules = proof.relied_on;
  if (rules.length === 0) {
    return (
      <section>
        <h3>What it depends on</h3>
        <p>Nothing in your schema. The queries would still match without any of its constraints.</p>
      </section>
    );
  }
  return (
    <section>
      <h3>What it depends on</h3>
      <p>
        {proof.relied_on_exact
          ? "The rewrite is safe because of these rules. Drop one, and it may stop being safe."
          : "Time ran out before the needed rules could be singled out, so this lists all of them."}
      </p>
      <ul className="list">
        {rules.map((r) => (
          <li key={r}>{r}</li>
        ))}
      </ul>
    </section>
  );
}

function Coverage({ proof }: { proof: Proof }) {
  const longest = Math.max(...proof.seconds, 0.001);
  return (
    <>
      <section>
        <h3>What the proof covers</h3>
        <ul className="list">
          {proof.scope.map((s) => (
            <li key={s}>{s}</li>
          ))}
        </ul>
      </section>
      <DependsOn proof={proof} />
      {proof.seconds.length > 1 && (
        <section>
          <h3>Solver time by table size</h3>
          <ol className="steps-bars">
            {proof.seconds.map((s, i) => (
              <li key={i}>
                <span>{plural(proof.bounds[i] ?? i + 1, "row")}</span>
                <span>
                  <i style={{ width: `${(100 * s) / longest}%` }} />
                </span>
                <b>{s < 1 ? `${Math.max(1, Math.round(s * 1000))} ms` : `${s.toFixed(1)} s`}</b>
              </li>
            ))}
          </ol>
        </section>
      )}
    </>
  );
}

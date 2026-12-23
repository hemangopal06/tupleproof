import { useState } from "react";
import { Mark } from "../components/Mark";
import benchmarks from "../data/benchmarks.json";

interface PossibleRow {
  exists: boolean;
  empty: boolean;
}

const NAMES: Record<string, { title: string; about: string }> = {
  leetcode: { title: "LeetCode", about: "answers people submitted to the same SQL problem" },
  calcite: { title: "Apache Calcite", about: "rewrites made by a real query optimiser" },
  literature: { title: "Research papers", about: "collected from earlier studies" },
};

/** How many of the differences need no table of more than two rows, in percent. */
function shownByTwoRows(): number {
  const sizes = benchmarks.flatMap((s) =>
    Object.entries(s.largest_table_needed).map(([rows, n]) => ({ rows: Number(rows), n: n ?? 0 })),
  );
  const count = (some: typeof sizes) => some.reduce((sum, x) => sum + x.n, 0);
  return Math.floor((100 * count(sizes.filter((x) => x.rows <= 2))) / count(sizes));
}

export function HowView() {
  return (
    <main className="how">
      <section className="band">
        <div className="inner">
          <h1>A query on rows that may not exist</h1>
          <p>
            Testing runs two queries on some data and compares. That only covers the data you thought of. Tupleproof runs
            them on rows whose contents are unknown, so one run covers every case at once.
          </p>
          <Switches />
        </div>
      </section>
      <section className="band">
        <div className="inner">
          <h2>What happens when you press the button</h2>
          <ol className="flow">
            <li>
              <h3>Try</h3>
              <p>
                Hundreds of tiny databases are built from the values in your queries, the ones next to them, NULL, and
                whatever shows a function at work, such as a name with a blank at its end. One lateral join runs your query
                on all of them together. Most wrong rewrites end here.
              </p>
            </li>
            <li>
              <h3>Prove</h3>
              <p>
                Both queries become formulas over unknown rows. A solver looks for any setting where they disagree, first with
                one row per table, then two, and so on.
              </p>
            </li>
            <li>
              <h3>Replay</h3>
              <p>
                A difference counts only when a real database shows it too. If the solver and the database disagree, the
                database wins.
              </p>
            </li>
            <li>
              <h3>Shrink</h3>
              <p>
                Rows are removed and values made plainer for as long as the queries still disagree. Whatever is left is the
                cause.
              </p>
            </li>
            <li>
              <h3>Repair</h3>
              <p>
                Each likely rule, such as &ldquo;this column is never NULL&rdquo;, gets a switch. The solver reports which
                switches it needs for a proof, and that is your missing constraint.
              </p>
            </li>
          </ol>
        </div>
      </section>
      <section className="band">
        <div className="inner">
          <h2>When SQL has more than one right answer</h2>
          <p>
            <code>ORDER BY price LIMIT 1</code> has two right answers when two rows share the lowest price, and a database
            returns whichever it meets first. So a rewrite passes only if every answer it can give is one the original could
            give too. Adding a tie-breaker passes. Losing one does not.
          </p>
        </div>
      </section>
      <section className="band">
        <div className="inner">
          <h2>Measured on pairs from outside this project</h2>
          <p>
            The VeriEQL benchmark holds query pairs from three sources. Each had a budget of ten seconds. Every difference
            counted here was reproduced on a real MySQL or PostgreSQL server.
          </p>
          <ul className="key">
            <li>
              <i style={{ background: "var(--both)" }} /> Proven to match
            </li>
            <li>
              <i style={{ background: "var(--red)" }} /> Shown to differ
            </li>
            <li>
              <i style={{ background: "var(--line)" }} /> No firm answer
            </li>
          </ul>
          <div className="suites">
            {benchmarks.map((s) => (
              <Suite key={s.suite} s={s} />
            ))}
          </div>
        </div>
      </section>
      <section className="band">
        <div className="inner">
          <h2>What it does not promise</h2>
          <ul className="list">
            <li>
              A proof covers tables up to a stated number of rows. A bug that needs more than that would be missed. In the
              benchmark, {shownByTwoRows()}% of the wrong rewrites show themselves with at most two rows in each table. For{" "}
              <code>LIMIT 100</code> and other numbers that small tables never reach, the queries are checked again with a
              small number in its place.
            </li>
            <li>Arithmetic is exact in a proof. Overflow and floating-point rounding are left out.</li>
            <li>
              Some SQL is only tested, not proven. When that happens the answer says &ldquo;no difference found&rdquo;, never
              &ldquo;proven&rdquo;.
            </li>
            <li>It compares two queries with each other. It cannot tell you whether the original was right.</li>
          </ul>
        </div>
      </section>
    </main>
  );
}

function Suite({ s }: { s: (typeof benchmarks)[number] }) {
  const valid = s.pairs - s.not_valid_sql;
  const open = s.tested_only + s.no_answer;
  const share = (n: number) => `${(100 * n) / valid}%`;
  const name = NAMES[s.suite] ?? { title: s.suite, about: "" };
  return (
    <div className="suite">
      <h3>{name.title}</h3>
      <p className="soft">
        {valid.toLocaleString("en")} pairs, {name.about}
      </p>
      <div
        className="share"
        role="img"
        aria-label={`${s.proven} proven to match, ${s.different} shown to differ, ${open} without a firm answer`}
      >
        <span className="s-proven" style={{ width: share(s.proven) }}>
          {s.proven.toLocaleString("en")}
        </span>
        <span className="s-different" style={{ width: share(s.different) }}>
          {s.different.toLocaleString("en")}
        </span>
        <span className="s-open" style={{ width: share(open) }} title={`${open} without a firm answer`}>
          {open / valid > 0.04 ? open.toLocaleString("en") : ""}
        </span>
      </div>
    </div>
  );
}

/** The idea behind the solver, small enough to work by hand. */
function Switches() {
  const [rows, setRows] = useState<PossibleRow[]>([
    { exists: true, empty: false },
    { exists: false, empty: false },
  ]);
  const set = (i: number, change: Partial<PossibleRow>) =>
    setRows((rs) => rs.map((r, k) => (k === i ? { ...r, ...change } : r)));
  const all = rows.filter((r) => r.exists).length;
  const filled = rows.filter((r) => r.exists && !r.empty).length;
  const same = all === filled;
  return (
    <div className="switches">
      <div className="grid">
        <table className="unknown">
          <caption>A table with at most two rows</caption>
          <thead>
            <tr>
              <th scope="col">Row</th>
              <th scope="col">Is it there?</th>
              <th scope="col">Its city</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((r, i) => (
              <tr key={i} className={r.exists ? "" : "gone"}>
                <td>{i + 1}</td>
                <td>
                  <label className="toggle">
                    <input
                      type="checkbox"
                      checked={r.exists}
                      onChange={(e) => set(i, { exists: e.target.checked })}
                      aria-label={`Row ${i + 1} is in the table`}
                    />
                    {r.exists ? "Yes" : "No"}
                  </label>
                </td>
                <td>
                  <label className="toggle">
                    <input
                      type="checkbox"
                      checked={r.empty}
                      disabled={!r.exists}
                      onChange={(e) => set(i, { empty: e.target.checked })}
                      aria-label={`The city in row ${i + 1} is NULL`}
                    />
                    {r.empty ? "NULL" : "some value"}
                  </label>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <div>
        <div className="sums">
          <div className="sa">
            <code>COUNT(*)</code>
            <output aria-label="COUNT(*) is">{all}</output>
          </div>
          <div className="sb">
            <code>COUNT(city)</code>
            <output aria-label="COUNT(city) is">{filled}</output>
          </div>
        </div>
        <div className="verdict-line" role="status">
          <Mark state={same ? "same" : "apart"} />
          {same ? "Same here. Can you find a setting where they differ?" : "Found one. That setting is the counterexample."}
        </div>
        <p>
          You are doing the solver&rsquo;s job by hand. It has the same switches for every row and column of your tables, plus
          the values themselves, and it reasons about all of them together instead of trying them one by one.
        </p>
      </div>
    </div>
  );
}

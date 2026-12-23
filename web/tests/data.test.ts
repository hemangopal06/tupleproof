import { describe, expect, it } from "vitest";
import { EXAMPLES, REPORTS, recordedAnswer } from "../src/data";
import type { Example } from "../src/types";

describe("recorded examples", () => {
  it("has plenty of both safe and unsafe rewrites", () => {
    const safe = EXAMPLES.filter((e) => e.same).length;
    expect(safe).toBeGreaterThanOrEqual(10);
    expect(EXAMPLES.length - safe).toBeGreaterThanOrEqual(10);
  });

  it.each(EXAMPLES.map((e) => [e.id, e] as const))("%s has the verdict it should", (id, e) => {
    const report = REPORTS[id];
    expect(report?.verdict).toBe(e.same ? "proven" : "different");
    expect(report?.explanation?.trap ?? null).toBe(e.trap);
  });

  it("reproduces every difference on the server the example is about", () => {
    for (const e of EXAMPLES.filter((x) => !x.same)) {
      const engines = REPORTS[e.id]?.counterexample?.confirmed_on ?? [];
      expect(engines[0], e.id).toMatch(e.dialect === "mysql" ? /^MySQL/ : /^PostgreSQL/);
    }
  });

  it("only gives the recorded answer to the exact question", () => {
    const e = EXAMPLES[0] as Example;
    expect(recordedAnswer(e)).toBe(REPORTS[e.id]);
    expect(recordedAnswer({ ...e, b: `${e.b} ` })).toBeNull();
    expect(recordedAnswer({ ...e, dialect: "mysql" })).toBeNull();
  });
});

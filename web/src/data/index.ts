import type { Example, Report } from "../types";
import recorded from "./recorded.json";

const data = recorded as unknown as {
  version: string;
  recorded_on: string;
  examples: Example[];
  reports: Record<string, Report>;
};

export const EXAMPLES = data.examples;
export const REPORTS = data.reports;

/** The recorded answer to an example, if these inputs are still exactly that example. */
export function recordedAnswer(input: { schema: string; a: string; b: string; dialect: string }): Report | null {
  const hit = EXAMPLES.find(
    (e) => e.schema === input.schema && e.a === input.a && e.b === input.b && e.dialect === input.dialect,
  );
  return hit ? (REPORTS[hit.id] ?? null) : null;
}

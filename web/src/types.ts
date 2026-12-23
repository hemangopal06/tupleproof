/** The report a check produces. Mirrors `src/tupleproof/report.py`. */

export type Cell = string | number | boolean | null;
export type VerdictName = "proven" | "different" | "tested" | "unknown";

export interface TableData {
  name: string;
  columns: string[];
  types: string[];
  used: boolean[];
  rows: Cell[][];
}

export interface ResultData {
  columns: string[];
  rows: Cell[][];
  unmatched: number[];
  error: string | null;
}

export interface Counterexample {
  tables: TableData[];
  result_a: ResultData;
  result_b: ResultData;
  confirmed_on: string[];
  found_by: "proof" | "search";
  order_only: boolean;
  /** Rows tie here and the rewrite leaves the choice open. Another run might agree by luck. */
  on_tie: boolean;
  script: string;
  /** Set when small numbers stand in for large ones. Missing in answers from before there was such a thing. */
  note?: string;
}

export interface Assumption {
  kind: string;
  table: string;
  columns: string[];
  sentence: string;
  ddl: string;
  dbt: string;
  probe: string;
  violations: number | null;
  rows_checked: number | null;
}

export interface Fix {
  assumptions: Assumption[];
  bound: number;
}

export interface Proof {
  bound: number;
  relied_on: string[];
  scope: string[];
  bounds: number[];
  seconds: number[];
  ties_covered: boolean;
  ties_excluded: boolean;
  /** False when time ran out and `relied_on` lists every constraint instead of only the needed ones. */
  relied_on_exact: boolean;
}

export interface Report {
  verdict: VerdictName;
  summary: string;
  dialect: string;
  proof: Proof | null;
  counterexample: Counterexample | null;
  explanation: { title: string; detail: string; trap: string | null } | null;
  fixes: Fix[];
  caveats: string[];
  reason: string | null;
  databases_tested: number;
  milliseconds: number;
  engine: string;
}

export interface Example {
  id: string;
  title: string;
  claim: string;
  schema: string;
  a: string;
  b: string;
  same: boolean;
  trap: string | null;
  dialect: string;
}

export interface CheckInput {
  schema: string;
  a: string;
  b: string;
  dialect: string;
  max_rows: number;
}

export interface Progress {
  stage: "load" | "parse" | "search" | "prove" | "depends" | "audit" | "shrink" | "fix" | "done";
  tested?: number;
  bound?: number;
  rows?: number;
  /** Share of the download finished, from 0 to 1. Only for the "load" stage. */
  loaded?: number;
}

/** Something that can answer a check: the server, or the engine running in this page. */
export interface Engine {
  kind: "server" | "browser";
  check(input: CheckInput, onProgress: (p: Progress) => void, signal: AbortSignal): Promise<Report>;
}

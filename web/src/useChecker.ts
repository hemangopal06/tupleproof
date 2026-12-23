import { useCallback, useEffect, useRef, useState } from "react";
import type { CheckInput, Engine, Progress, Report } from "./types";

export type Run =
  | { state: "idle" }
  | { state: "running"; progress: Progress | null }
  | { state: "done"; report: Report }
  | { state: "failed"; message: string };

/** Runs one check at a time. Starting another, or leaving the page, cancels the current one. */
export function useChecker(engine: Engine | null, initial: Report | null) {
  const [run, setRun] = useState<Run>(initial ? { state: "done", report: initial } : { state: "idle" });
  const current = useRef<AbortController | null>(null);

  const cancel = useCallback(() => {
    current.current?.abort();
    current.current = null;
  }, []);
  useEffect(() => cancel, [cancel]);

  const start = useCallback(
    async (input: CheckInput) => {
      if (!engine) return;
      cancel();
      const mine = new AbortController();
      current.current = mine;
      setRun({ state: "running", progress: null });
      try {
        const report = await engine.check(
          input,
          (progress) => {
            if (!mine.signal.aborted) setRun({ state: "running", progress });
          },
          mine.signal,
        );
        if (!mine.signal.aborted) setRun({ state: "done", report });
      } catch (e) {
        if (!mine.signal.aborted) setRun({ state: "failed", message: e instanceof Error ? e.message : String(e) });
      }
    },
    [engine, cancel],
  );

  const display = useCallback(
    (next: Run) => {
      cancel();
      setRun(next);
    },
    [cancel],
  );

  return { run, start, display };
}

import type { CheckInput, Engine, Progress, Report } from "../types";
import { CheckError } from "./server";

/** What the worker sends back. */
export type WorkerMessage =
  | { kind: "progress"; progress: Progress }
  | { kind: "report"; report: Report }
  | { kind: "error"; message: string };

const START_TIMEOUT = 120_000;

let worker: Worker | null = null;

function start(): Worker {
  worker ??= new Worker(new URL("./worker.ts", import.meta.url), { type: "module" });
  return worker;
}

/** Runs the counterexample search in a background thread of this page. Nothing leaves the browser. */
export const browserEngine: Engine = {
  kind: "browser",

  check(input: CheckInput, onProgress: (p: Progress) => void, signal: AbortSignal): Promise<Report> {
    return new Promise((resolve, reject) => {
      const w = start();
      let timer = setTimeout(giveUp, START_TIMEOUT);

      function finish(): void {
        clearTimeout(timer);
        w.onmessage = null;
        w.onerror = null;
        signal.removeEventListener("abort", cancel);
      }
      // A search cannot be interrupted from outside, so the thread is dropped and started afresh.
      function drop(): void {
        finish();
        w.terminate();
        worker = null;
      }
      function giveUp(): void {
        drop();
        reject(new CheckError("The check took too long and was stopped."));
      }
      function cancel(): void {
        drop();
        reject(new DOMException("Cancelled", "AbortError"));
      }

      signal.addEventListener("abort", cancel);
      w.onmessage = ({ data }: MessageEvent<WorkerMessage>) => {
        if (data.kind === "progress") {
          clearTimeout(timer);
          timer = setTimeout(giveUp, START_TIMEOUT);
          onProgress(data.progress);
        } else {
          finish();
          if (data.kind === "report") resolve(data.report);
          else reject(new CheckError(data.message));
        }
      };
      w.onerror = () => {
        drop();
        reject(new CheckError("The engine could not start in this browser."));
      };
      w.postMessage(input);
    });
  },
};

import type { CheckInput, Engine, Progress, Report } from "../types";

interface CheckResponse {
  id: string;
  status: "queued" | "running" | "done" | "failed";
  report: Report | null;
  error: string | null;
}

export class CheckError extends Error {}

async function readProblem(response: Response): Promise<string> {
  try {
    const body: unknown = await response.json();
    if (body && typeof body === "object" && "detail" in body) return String(body.detail);
  } catch {
    // Not JSON. Fall through to the generic message.
  }
  return `The server answered with an error (${response.status}).`;
}

function finished(check: CheckResponse): Report {
  if (check.report) return check.report;
  throw new CheckError(check.error ?? "The check stopped without an answer.");
}

/** Reads a server-sent event stream until it ends, calling back for each event. */
export async function readEvents(
  body: ReadableStream<Uint8Array>,
  onEvent: (event: string, data: string) => void,
): Promise<void> {
  const reader = body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  for (;;) {
    const { done, value } = await reader.read();
    if (done) return;
    buffer += decoder.decode(value, { stream: true });
    let end = buffer.indexOf("\n\n");
    while (end >= 0) {
      const lines = buffer.slice(0, end).split("\n");
      buffer = buffer.slice(end + 2);
      const event = lines.find((l) => l.startsWith("event: "))?.slice(7) ?? "message";
      const data = lines.filter((l) => l.startsWith("data: ")).map((l) => l.slice(6)).join("\n");
      onEvent(event, data);
      end = buffer.indexOf("\n\n");
    }
  }
}

export const serverEngine: Engine = {
  kind: "server",

  async check(input: CheckInput, onProgress: (p: Progress) => void, signal: AbortSignal): Promise<Report> {
    let response: Response;
    try {
      response = await fetch("/api/v1/checks", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify(input),
        signal,
      });
    } catch (e) {
      if (signal.aborted) throw e;
      throw new CheckError("The server could not be reached. Check that it is running.");
    }
    if (!response.ok) throw new CheckError(await readProblem(response));
    const check = (await response.json()) as CheckResponse;
    if (check.status === "done" || check.status === "failed") return finished(check);

    const events = await fetch(`/api/v1/checks/${check.id}/events`, { signal });
    if (!events.ok || !events.body) throw new CheckError(await readProblem(events));
    let result: CheckResponse | null = null;
    await readEvents(events.body, (event, data) => {
      if (event === "result") result = JSON.parse(data) as CheckResponse;
      if (event === "progress") {
        const { progress } = JSON.parse(data) as { progress: Progress | null };
        if (progress) onProgress(progress);
      }
    });
    if (!result) throw new CheckError("The check took too long. Try a smaller query.");
    return finished(result);
  },
};

/** Is this page being served by the Tupleproof API? */
export async function serverIsThere(): Promise<boolean> {
  if (__STATIC__) return false;
  try {
    const r = await fetch("/api/v1/dialects", { signal: AbortSignal.timeout(2_000) });
    return r.ok && (r.headers.get("content-type") ?? "").includes("json");
  } catch {
    return false;
  }
}

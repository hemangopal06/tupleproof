import { describe, expect, it, vi } from "vitest";
import { REPORTS } from "../src/data";
import { readEvents, serverEngine, serverIsThere } from "../src/engine/server";
import type { CheckInput, Progress, Report } from "../src/types";

const INPUT: CheckInput = { schema: "s", a: "a", b: "b", dialect: "postgres", max_rows: 3 };
const REPORT = REPORTS["no-orders"] as Report;

/** A stream that delivers the text in pieces of the given size, as a slow network would. */
function stream(text: string, size: number): ReadableStream<Uint8Array> {
  const bytes = new TextEncoder().encode(text);
  return new ReadableStream({
    start(c) {
      for (let i = 0; i < bytes.length; i += size) c.enqueue(bytes.slice(i, i + size));
      c.close();
    },
  });
}

const json = (body: unknown, status = 200): Response =>
  new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });

function answers(...responses: (Response | Error)[]): ReturnType<typeof vi.fn> {
  const f = vi.fn();
  for (const r of responses) {
    if (r instanceof Error) f.mockRejectedValueOnce(r);
    else f.mockResolvedValueOnce(r);
  }
  vi.stubGlobal("fetch", f);
  return f;
}

const ask = (onProgress: (p: Progress) => void = () => undefined) =>
  serverEngine.check(INPUT, onProgress, new AbortController().signal);

describe("event stream", () => {
  it.each([1, 3, 7, 1000])("reads events that arrive %i bytes at a time", async (size) => {
    const seen: [string, string][] = [];
    const text = "event: progress\ndata: {\"é\":1}\n\nevent: result\ndata: a\ndata: b\n\n";
    await readEvents(stream(text, size), (e, d) => seen.push([e, d]));
    expect(seen).toEqual([
      ["progress", '{"é":1}'],
      ["result", "a\nb"],
    ]);
  });
});

describe("server engine", () => {
  it("returns an answer the server already had", async () => {
    const f = answers(json({ id: "1", status: "done", report: REPORT, error: null }));
    await expect(ask()).resolves.toEqual(REPORT);
    expect(f).toHaveBeenCalledTimes(1);
    expect(JSON.parse(String(f.mock.calls[0]?.[1].body))).toEqual(INPUT);
  });

  it("follows progress until the result", async () => {
    const steps: Progress[] = [];
    const events =
      'event: progress\ndata: {"status":"queued","progress":null}\n\n' +
      'event: progress\ndata: {"status":"running","progress":{"stage":"prove","bound":2}}\n\n' +
      `event: result\ndata: ${JSON.stringify({ id: "1", status: "done", report: REPORT, error: null })}\n\n`;
    answers(json({ id: "1", status: "queued", report: null, error: null }, 202), new Response(stream(events, 50)));
    await expect(ask((p) => steps.push(p))).resolves.toEqual(REPORT);
    expect(steps).toEqual([{ stage: "prove", bound: 2 }]);
  });

  it.each([
    ["the server's own words", json({ detail: "Unknown table: nope." }, 422), "Unknown table: nope."],
    ["something for an answer that is not JSON", new Response("<html>", { status: 502 }), "error (502)"],
    ["a way forward when nothing answers", new TypeError("fetch failed"), "could not be reached"],
    ["why a check failed", json({ id: "1", status: "failed", report: null, error: "Gave up." }), "Gave up."],
  ])("shows %s", async (_, response, message) => {
    answers(response);
    await expect(ask()).rejects.toThrow(message);
  });

  it("says so when the stream ends without a result", async () => {
    answers(json({ id: "1", status: "queued", report: null, error: null }, 202), new Response(stream("event: timeout\ndata: {}\n\n", 9)));
    await expect(ask()).rejects.toThrow("took too long");
  });
});

describe("finding the server", () => {
  it("accepts the API and nothing that merely answers", async () => {
    answers(json([]));
    await expect(serverIsThere()).resolves.toBe(true);
    answers(new Response("<!doctype html>", { headers: { "content-type": "text/html" } }));
    await expect(serverIsThere()).resolves.toBe(false);
    answers(new TypeError("offline"));
    await expect(serverIsThere()).resolves.toBe(false);
  });
});

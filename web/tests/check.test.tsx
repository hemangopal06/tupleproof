import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { EXAMPLES, REPORTS } from "../src/data";
import { CheckError } from "../src/engine/server";
import type { CheckInput, Engine, Progress, Report } from "../src/types";
import { CheckView } from "../src/views/CheckView";

/** An engine that answers when the test tells it to. */
function puppet(kind: Engine["kind"] = "server") {
  const calls: {
    input: CheckInput;
    progress: (p: Progress) => void;
    resolve: (r: Report) => void;
    reject: (e: Error) => void;
    signal: AbortSignal;
  }[] = [];
  const engine: Engine = {
    kind,
    check: (input, progress, signal) =>
      new Promise((resolve, reject) => {
        calls.push({ input, progress, resolve, reject, signal });
      }),
  };
  return { engine, calls };
}

const button = () => screen.getByRole("button", { name: /^(Check the rewrite|Checking)$/ });

describe("check a rewrite", () => {
  it("opens with a worked example and its answer", () => {
    render(<CheckView engine={null} />);
    expect(screen.getByLabelText("Example")).toHaveValue("no-orders");
    expect(screen.getByRole("heading", { level: 2 })).toHaveTextContent(/Different/);
    expect(button()).toBeDisabled(); // no engine yet
  });

  it("sends what is on the page, shows progress, then the result", async () => {
    const { engine, calls } = puppet();
    render(<CheckView engine={engine} />);
    await userEvent.selectOptions(screen.getByLabelText("Example"), "de-morgan");
    await userEvent.selectOptions(screen.getByLabelText(/Prove for tables/), "3");
    await userEvent.click(button());
    const e = EXAMPLES.find((x) => x.id === "de-morgan");
    expect(calls[0]?.input).toEqual({ schema: e?.schema, a: e?.a, b: e?.b, dialect: e?.dialect, max_rows: 3 });

    act(() => calls[0]?.progress({ stage: "prove", bound: 2 }));
    expect(screen.getByText("Proving for tables of up to 2 rows")).toBeInTheDocument();
    act(() => calls[0]?.resolve(REPORTS["de-morgan"] as Report));
    await waitFor(() => expect(screen.getByRole("heading", { level: 2 })).toHaveTextContent(/^Proven/));
    expect(button()).toBeEnabled();
  });

  it("shows what went wrong and lets the person try again", async () => {
    const { engine, calls } = puppet();
    render(<CheckView engine={engine} />);
    await userEvent.click(button());
    act(() => calls[0]?.reject(new CheckError("Unknown table: nope.")));
    expect(await screen.findByRole("alert")).toHaveTextContent("Unknown table: nope.");
    expect(button()).toBeEnabled();
  });

  it("drops the old answer when the question changes", async () => {
    render(<CheckView engine={puppet().engine} />);
    await userEvent.selectOptions(screen.getByLabelText("Database"), "mysql");
    expect(screen.queryByRole("heading", { level: 2 })).toBeNull();
    expect(screen.getByLabelText("Example")).toHaveValue("");
  });

  it("ignores an answer that arrives after another example was opened", async () => {
    const { engine, calls } = puppet();
    render(<CheckView engine={engine} />);
    await userEvent.click(button());
    await userEvent.selectOptions(screen.getByLabelText("Example"), "de-morgan");
    expect(calls[0]?.signal.aborted).toBe(true);
    act(() => calls[0]?.resolve(REPORTS["no-orders"] as Report));
    expect(screen.getByRole("heading", { level: 2 })).toHaveTextContent(/^Proven/);
  });

  it("uses the recorded proof for an untouched example when there is no solver", async () => {
    const { engine, calls } = puppet("browser");
    render(<CheckView engine={engine} />);
    expect(screen.queryByLabelText(/Prove for tables/)).toBeNull();
    await userEvent.selectOptions(screen.getByLabelText("Example"), "de-morgan");
    await userEvent.click(button());
    expect(calls).toHaveLength(0);
    expect(screen.getByRole("heading", { level: 2 })).toHaveTextContent(/^Proven/);
    await userEvent.selectOptions(screen.getByLabelText("Database"), "duckdb");
    await userEvent.click(button());
    expect(calls).toHaveLength(1);
  });

  it("stops the check when the page is left", async () => {
    const { engine, calls } = puppet();
    const { unmount } = render(<CheckView engine={engine} />);
    await userEvent.click(button());
    unmount();
    expect(calls[0]?.signal.aborted).toBe(true);
    expect(vi.isFakeTimers()).toBe(false);
  });
});

import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import { Answer } from "../src/components/Answer";
import { EXAMPLES, REPORTS } from "../src/data";
import type { Report } from "../src/types";

const report = (id: string): Report => REPORTS[id] as Report;

describe("answer", () => {
  it.each(EXAMPLES.map((e) => e.id))("shows everything in the report for %s", (id) => {
    const r = report(id);
    render(<Answer report={r} />);
    expect(screen.getByRole("heading", { level: 2 })).toHaveTextContent(r.verdict === "proven" ? /^Proven/ : /differ/i);
    for (const c of r.caveats) expect(screen.getByText(c)).toBeInTheDocument();
    for (const s of r.proof?.scope ?? []) expect(screen.getByText(s)).toBeInTheDocument();
    for (const s of r.proof?.relied_on ?? []) expect(screen.getByText(s)).toBeInTheDocument();
    for (const e of r.counterexample?.confirmed_on ?? []) {
      expect(screen.getByText(/Difference reproduced on/)).toHaveTextContent(e);
    }
  });

  it("hides columns the queries ignore until asked", async () => {
    const r = structuredClone(report("no-orders"));
    for (const t of r.counterexample?.tables ?? []) {
      if (t.name !== "orders") continue;
      t.columns.push("amount"); // there because of a CHECK, say
      t.types.push("integer");
      t.used.push(false);
      for (const row of t.rows) row.push(5);
    }
    render(<Answer report={r} />);
    const orders = screen.getByRole("group", { name: "orders" });
    expect(within(orders).queryByRole("columnheader", { name: "amount" })).toBeNull();
    await userEvent.click(screen.getByRole("checkbox", { name: /columns the queries ignore/ }));
    expect(within(orders).getByRole("columnheader", { name: "amount" })).toBeInTheDocument();
  });

  it("offers the fix as DDL, a dbt test and a query", async () => {
    const r = report("no-orders");
    const fix = r.fixes[0]?.assumptions[0];
    render(<Answer report={r} />);
    expect(screen.getByRole("heading", { name: /safe if orders\.customer_id is never NULL/ })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Enforce it" })).toHaveAttribute("aria-pressed", "true");
    await userEvent.click(screen.getByRole("button", { name: "Check your data" }));
    expect(screen.getByLabelText("Check your data")).toHaveTextContent(fix?.probe.split("\n")[0] ?? "missing");
  });

  it("never calls testing a proof", () => {
    render(
      <Answer
        report={{
          ...report("de-morgan"),
          verdict: "tested",
          proof: null,
          databases_tested: 12_345,
          reason: "the prover does not support GROUPING.",
        }}
      />,
    );
    expect(screen.getByRole("heading", { level: 2 })).toHaveTextContent("No difference in 12,345 test databases");
    expect(screen.getByText(/evidence, not a proof\. The prover does not support GROUPING\./)).toBeInTheDocument();
    expect(screen.queryByText(/proven/i)).toBeNull();
  });

  it("admits when it listed more rules than the proof needs", () => {
    const r = report("count-paid-by-customer");
    render(<Answer report={{ ...r, proof: r.proof && { ...r.proof, relied_on: ["x is unique"], relied_on_exact: false } }} />);
    expect(screen.getByText(/Time ran out before the needed rules/)).toBeInTheDocument();
  });
});

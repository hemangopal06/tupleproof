import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import { EXAMPLES } from "../src/data";
import { QuizView } from "../src/views/QuizView";

const TOTAL = 12;

function current(): boolean {
  const title = screen.getByText(/\.$/, { selector: "p > strong" }).textContent.replace(/\.$/, "");
  const e = EXAMPLES.find((x) => x.title === title);
  if (!e) throw new Error(`No example is called ${title}`);
  return e.same;
}

async function play(guess: (truth: boolean) => boolean): Promise<void> {
  for (let i = 0; i < TOTAL; i++) {
    expect(screen.getByLabelText(`Question ${i + 1} of ${TOTAL}`)).toBeInTheDocument();
    const name = guess(current()) ? "Same answer" : "Can differ";
    await userEvent.click(screen.getByRole("button", { name }));
    await userEvent.click(screen.getByRole("button", { name: i + 1 === TOTAL ? "See your score" : "Next pair" }));
  }
}

describe("quiz", () => {
  it("counts a perfect score", async () => {
    render(<QuizView />);
    await play((truth) => truth);
    expect(screen.getByRole("heading", { level: 1 })).toHaveTextContent(`You got ${TOTAL} of ${TOTAL}`);
    await userEvent.click(screen.getByRole("button", { name: "Play again" }));
    expect(screen.getByLabelText(`Question 1 of ${TOTAL}`)).toBeInTheDocument();
  });

  it("cannot be passed by always giving the same answer", async () => {
    render(<QuizView />);
    await play(() => true);
    expect(screen.getByRole("heading", { level: 1 })).toHaveTextContent(`You got ${TOTAL / 2} of ${TOTAL}`);
    expect(screen.getAllByText(/you said otherwise/)).toHaveLength(TOTAL / 2);
  });

  it("explains each answer and moves the keyboard on", async () => {
    render(<QuizView />);
    await userEvent.click(screen.getByRole("button", { name: "Same answer" }));
    expect(screen.getByRole("status")).toHaveTextContent("They can give different answers.");
    expect(screen.getByRole("status")).toHaveTextContent("NOT IN returns nothing once the list contains a NULL");
    await waitFor(() => expect(screen.getByRole("button", { name: "Next pair" })).toHaveFocus());
  });
});

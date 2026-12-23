import { expect, test } from "@playwright/test";
import { expectAccessible, write } from "./helpers";

const result = "section[aria-label=Result] h2";

test("a wrong rewrite of one's own ends in data that shows it", async ({ page }) => {
  await page.goto("/");
  await write(page, "Tables", "CREATE TABLE pets (id INT PRIMARY KEY, owner INT);");
  await write(page, "Original query", "SELECT COUNT(*) FROM pets");
  await write(page, "Rewritten query", "SELECT COUNT(owner) FROM pets");
  await page.keyboard.press("ControlOrMeta+Enter");
  await expect(page.locator(result)).toHaveText("Different. 1 row of data is enough to show it");
  await expect(page.getByRole("group", { name: "pets" })).toContainText("NULL");
  await expect(page.getByText(/safe if pets\.owner is never NULL/)).toBeVisible();
  await expect(page.getByText(/Difference reproduced on DuckDB/)).toBeVisible();
});

test("a safe rewrite is proven, and the page says for how many rows", async ({ page }) => {
  await page.goto("/");
  await page.getByLabel("Prove for tables of up to").selectOption("3");
  await write(page, "Tables", "CREATE TABLE pets (id INT PRIMARY KEY, owner INT, name TEXT);");
  await write(page, "Original query", "SELECT DISTINCT owner FROM pets WHERE NOT (owner IS NULL)");
  await write(page, "Rewritten query", "SELECT owner FROM pets WHERE owner IS NOT NULL GROUP BY owner");
  await page.getByRole("button", { name: "Check the rewrite" }).click();
  await expect(page.locator(result)).toHaveText("Proven to match, for tables of up to 3 rows");
  await expect(page.getByRole("heading", { name: "What the proof covers" })).toBeVisible();
});

test("a typing mistake gets a message that names it", async ({ page }) => {
  await page.goto("/");
  await write(page, "Rewritten query", "SELECT nme FROM customers");
  await page.keyboard.press("ControlOrMeta+Enter");
  await expect(page.getByRole("alert")).toContainText("nme");
});

test("the script on the page is the whole story", async ({ page }) => {
  await page.goto("/");
  await page.getByLabel("Example").selectOption("gift-revenue");
  const script = page.getByLabel("SQL script", { exact: true });
  for (const part of ["CREATE TABLE", "INSERT INTO", "-- first query", "-- second query"]) {
    await expect(script).toContainText(part);
  }
});

test("the quiz can be played with the keyboard alone", async ({ page }) => {
  await page.goto("/#quiz");
  await page.getByRole("button", { name: "Can differ" }).focus();
  await page.keyboard.press("Enter");
  await expect(page.getByRole("status")).toContainText("Right. They can differ.");
  await expect(page.getByRole("button", { name: "Next pair" })).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(page.getByLabel("Question 2 of 12")).toBeVisible();
});

test("links to each view work, back button included", async ({ page }) => {
  await page.goto("/");
  await page.getByRole("link", { name: "How it works" }).click();
  await expect(page.getByRole("heading", { level: 1 })).toBeVisible();
  await expect(page).toHaveURL(/#how$/);
  await page.goBack();
  await expect(page.getByRole("heading", { name: "Did the rewrite change the answer?" })).toBeVisible();
});

for (const scheme of ["light", "dark"] as const) {
  for (const view of ["check", "quiz", "how"]) {
    test(`${view} meets WCAG 2.2 AA in ${scheme} mode`, async ({ page }) => {
      await page.emulateMedia({ colorScheme: scheme });
      await page.goto(`/#${view}`);
      await expect(page.getByRole("heading", { level: 1 })).toBeVisible();
      await expectAccessible(page);
      if (view === "check") {
        await page.getByLabel("Example").selectOption("de-morgan");
        await expectAccessible(page);
      }
      if (view === "quiz") {
        await page.getByRole("button", { name: "Same answer" }).click();
        await expectAccessible(page);
      }
    });
  }
}

test("nothing is loaded from other sites, and the console stays clean", async ({ page }) => {
  const foreign: string[] = [];
  const complaints: string[] = [];
  page.on("request", (r) => {
    const url = new URL(r.url());
    if (url.hostname !== "127.0.0.1" && url.protocol.startsWith("http")) foreign.push(r.url());
  });
  page.on("console", (m) => {
    if (m.type() === "error" || m.type() === "warning") complaints.push(m.text());
  });
  page.on("pageerror", (e) => complaints.push(String(e)));
  for (const view of ["check", "quiz", "how"]) {
    await page.goto(`/#${view}`);
    await expect(page.getByRole("heading", { level: 1 })).toBeVisible();
  }
  expect(foreign).toEqual([]);
  expect(complaints).toEqual([]);
});

import { expect, test } from "@playwright/test";
import { write } from "./helpers";

const result = "section[aria-label=Result] h2";

test("the demo finds a difference with no server at all", async ({ page }) => {
  test.setTimeout(180_000);
  const elsewhere: string[] = [];
  page.on("request", (r) => {
    if (!r.url().startsWith("http://127.0.0.1:8125/demo/") && r.url().startsWith("http")) elsewhere.push(r.url());
  });
  await page.goto("./");
  await expect(page.getByText(/run inside this page and are never uploaded/)).toBeVisible();
  await write(page, "Rewritten query", "SELECT name FROM customers WHERE id IN (SELECT customer_id FROM orders)");
  await page.getByRole("button", { name: "Check the rewrite" }).click();
  await expect(page.getByText("Loading the engine into this page")).toBeVisible();
  await expect(page.locator(result)).toContainText("Different", { timeout: 150_000 });
  await expect(page.getByText(/Difference reproduced on DuckDB/)).toBeVisible();

  // The second check reuses the loaded engine, and a safe rewrite is only ever called tested.
  await write(page, "Rewritten query", "SELECT c.name FROM customers c WHERE NOT EXISTS (SELECT 1 FROM orders o WHERE c.id = o.customer_id)");
  await write(page, "Original query", "SELECT c.name FROM customers c WHERE NOT EXISTS (SELECT 1 FROM orders o WHERE o.customer_id = c.id AND 1 = 1)");
  await page.keyboard.press("ControlOrMeta+Enter");
  await expect(page.locator(result)).toContainText(/^No difference in/, { timeout: 60_000 });
  expect(elsewhere).toEqual([]);
});

test("a missing engine is said plainly, and the examples stay", async ({ page }) => {
  await page.route("**/engine/python_stdlib.zip", (route) => route.fulfill({ status: 404, body: "" }));
  await page.goto("./");
  await write(page, "Rewritten query", "SELECT id FROM customers WHERE id > 1");
  await page.getByRole("button", { name: "Check the rewrite" }).click();
  await expect(page.getByText(/could not be loaded here\. The examples still work/)).toBeVisible();
  await page.getByLabel("Example").selectOption({ label: "Customers who never ordered" });
  await expect(page.locator(result)).toContainText("Different");
});

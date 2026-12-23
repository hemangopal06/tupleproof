import { expect, test } from "@playwright/test";
import { expectAccessible } from "./helpers";

for (const view of ["check", "quiz", "how"]) {
  test(`${view} fits a phone without sideways scrolling`, async ({ page }) => {
    await page.goto(`/#${view}`);
    await expect(page.getByRole("heading", { level: 1 })).toBeVisible();
    if (view === "quiz") await page.getByRole("button", { name: "Can differ" }).tap();
    const [content, window_] = await page.evaluate(() => [document.documentElement.scrollWidth, window.innerWidth]);
    expect(content).toBeLessThanOrEqual(window_ as number);
    await expectAccessible(page);
  });
}

test("every example can be read on a phone", async ({ page }) => {
  await page.goto("/");
  const select = page.getByLabel("Example");
  for (const id of await select.locator("option").evaluateAll((o) => o.map((x) => (x as HTMLOptionElement).value).filter(Boolean))) {
    await select.selectOption(id);
    const width = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
    expect(width, id).toBeLessThanOrEqual(0);
  }
});

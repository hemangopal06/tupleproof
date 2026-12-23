import { defineConfig, devices } from "@playwright/test";
import { existsSync, mkdtempSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

/** Set PW_CHROMIUM to use a browser that is already installed. */
const executablePath = process.env.PW_CHROMIUM || undefined;
/** The static site is only tested when its engine has been built. It is 23 MB, so CI skips it by default. */
const withStatic = existsSync("dist-static/engine/manifest.json");

export default defineConfig({
  testDir: "e2e",
  timeout: 60_000,
  retries: process.env.CI ? 1 : 0,
  reporter: process.env.CI ? [["github"], ["html", { open: "never" }]] : "list",
  use: { launchOptions: { executablePath }, trace: "retain-on-failure" },
  projects: [
    {
      name: "app",
      testMatch: "app.spec.ts",
      use: { ...devices["Desktop Chrome"], baseURL: "http://127.0.0.1:8124" },
    },
    {
      name: "phone",
      testMatch: "phone.spec.ts",
      use: { ...devices["Pixel 7"], baseURL: "http://127.0.0.1:8124" },
    },
    ...(withStatic
      ? [
          {
            name: "static",
            testMatch: "static.spec.ts",
            use: { ...devices["Desktop Chrome"], baseURL: "http://127.0.0.1:8125/demo/" },
          },
        ]
      : []),
  ],
  webServer: [
    {
      command: "uv run --no-sync tupleproof serve --port 8124",
      url: "http://127.0.0.1:8124/readyz",
      cwd: "..",
      env: {
        TUPLEPROOF_WEB_DIR: "web/dist",
        TUPLEPROOF_DATABASE_URL: `sqlite:///${join(mkdtempSync(join(tmpdir(), "tupleproof-")), "queue.sqlite3")}`,
        TUPLEPROOF_REQUESTS_PER_MINUTE: "600",
      },
      reuseExistingServer: false,
      timeout: 60_000,
    },
    ...(withStatic
      ? [{ command: "node e2e/serve-static.mjs 8125 /demo/", url: "http://127.0.0.1:8125/demo/", reuseExistingServer: false }]
      : []),
  ],
});

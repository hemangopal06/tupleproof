import react from "@vitejs/plugin-react";
import { defineConfig } from "vitest/config";

export default defineConfig(({ mode }) => ({
  // Relative paths, so the static build also works from a sub-folder such as GitHub Pages.
  base: mode === "static" ? "./" : "/",
  plugins: [react()],
  define: { __STATIC__: JSON.stringify(mode === "static") },
  build: {
    outDir: mode === "static" ? "dist-static" : "dist",
    target: "es2022",
    chunkSizeWarningLimit: 900,
  },
  worker: { format: "es" as const },
  server: { proxy: { "/api": "http://127.0.0.1:8000" } },
  test: {
    environment: "jsdom",
    setupFiles: ["./tests/setup.ts"],
    include: ["tests/**/*.test.{ts,tsx}"],
  },
}));

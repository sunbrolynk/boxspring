import react from "@vitejs/plugin-react";
import { defineConfig } from "vitest/config";

import { noInlineCode } from "./build/csp.ts";

export default defineConfig({
  plugins: [react(), noInlineCode()],
  build: {
    // A data: URI font would break under the server's CSP, which allows data: only for images.
    assetsInlineLimit: 0,
  },
  test: {
    environment: "jsdom",
    include: ["src/**/*.test.{ts,tsx}", "build/**/*.test.ts"],
  },
});

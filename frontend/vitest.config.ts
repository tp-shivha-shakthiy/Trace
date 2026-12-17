import { defineConfig, mergeConfig } from "vitest/config";
import viteConfig from "./vite.config";

// Component and API-client tests run in jsdom; nothing reaches a server
// (fetch is stubbed per test).
export default mergeConfig(
  viteConfig,
  defineConfig({
    test: {
      environment: "jsdom",
      include: ["src/**/*.test.{ts,tsx}"],
      setupFiles: ["src/test/setup.ts"],
      restoreMocks: true,
    },
  }),
);

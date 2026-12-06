import { defineConfig } from "vitest/config";

export default defineConfig({
  test: {
    // Backfill tests drive hundreds of fake RPC calls with jitter sleeps;
    // slow machines (Windows timer granularity, loaded CI) can exceed the
    // 5s default. The ceiling only trips on a real stall.
    testTimeout: 30000,
  },
});

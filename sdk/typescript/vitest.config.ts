import { defineConfig } from "vitest/config";

export default defineConfig({
  test: {
    include: ["test/**/*.test.ts"],
    // 往復の試験は Python の子を起こすので、立ち上がりを長めに待つ
    testTimeout: 60_000,
    typecheck: {
      // expectTypeOf の型の試験も Vitest の中で tsc に確かめさせる
      enabled: true,
      include: ["test/**/*.test.ts"],
      tsconfig: "./tsconfig.json",
    },
  },
});

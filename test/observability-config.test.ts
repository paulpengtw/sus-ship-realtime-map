import { describe, expect, it } from "vitest";
// Vite bundles the config as a string, so this assertion also runs inside the Workers pool.
import configText from "../wrangler.jsonc?raw";

describe("Workers observability configuration", () => {
  it("persists application logs for production diagnosis", () => {
    const config = JSON.parse(configText);
    expect(config.observability).toMatchObject({
      enabled: true,
      logs: { enabled: true, persist: true },
    });
  });
});

# src/do/

`tracker.ts`, the one Durable Object: the AIS websocket, the alarms, and the batched writes to D1 under the daily budget. Detection belongs in `../pipeline.ts`.

- Never add a second Durable Object that is always on: one uses about 83% of the free tier (`MEMORY.md`).
- Its stored state has a versioned key, `tracker-runtime-v1`. A restart must go on from it.
- To check a change: `npx vitest run test/tracker-do.test.ts test/tracker-runtime.test.ts test/write-meter.test.ts`.

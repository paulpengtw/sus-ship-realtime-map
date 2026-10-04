import { env, runInDurableObject } from "cloudflare:test";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { CONFIG } from "../src/config";
import { TrackerDO } from "../src/do/tracker";
import type { Env } from "../src/worker";
import { vesselAt, seedTracker, trackerStub } from "./helpers/tracker";

const T0 = 1_800_000_000_000;
const H = 3_600_000;
const D = 86_400_000;

const inDO = <R>(fn: (inst: TrackerDO) => R | Promise<R>) =>
  runInDurableObject(trackerStub(), (inst: TrackerDO) => fn(inst));

function keepStreamOpen(inst: TrackerDO): void {
  // Maintenance tests exercise D1/storage behavior, not the external AISStream socket.
  (inst as any).ws = { readyState: WebSocket.READY_STATE_OPEN };
}

async function insertOldPosition(ts: number): Promise<void> {
  await env.DB.prepare(`INSERT OR REPLACE INTO positions VALUES (1, ?1, 120, 22, 1, 90)`).bind(ts).run();
}

async function seedHydrationRows(now: number): Promise<void> {
  await env.DB.batch([
    env.DB.prepare(`
      INSERT INTO vessels (mmsi, name, callsign, last_lon, last_lat, last_sog, last_cog, last_ts,
                          score, score_ts, region, ship_type, destination, dim_bow, dim_stern, dim_port, dim_starboard)
      VALUES (1, 'HYDRATED', 'CALL1', 120, 22, 5, 90, ?1, 0, ?1, 'tw', 70, NULL, NULL, NULL, NULL, NULL)
    `).bind(now),
    env.DB.prepare(`
      INSERT INTO assessments (id, mmsi, category, status, confidence, opened_ts, updated_ts, closed_ts,
                               region, narrative, evidence, last_lon, last_lat)
      VALUES ('a-1', 1, 'dark_activity', 'open', 0.8, ?1, ?1, NULL, 'tw', 'test', '[]', 120, 22)
    `).bind(now),
  ]);
}

function failOnSecondPrepare(base: D1Database): { db: D1Database; calls: () => number } {
  let calls = 0;
  const db = new Proxy(base, {
    get(target, prop, receiver) {
      if (prop === "prepare") {
        return (...args: Parameters<D1Database["prepare"]>) => {
          calls++;
          if (calls === 2) throw new Error("hydration D1 failure");
          return target.prepare(...args);
        };
      }
      return Reflect.get(target, prop, receiver);
    },
  }) as unknown as D1Database;
  return { db, calls: () => calls };
}

describe("TrackerDO restart-safe runtime state", () => {
  beforeEach(async () => {
    await env.DB.batch([
      env.DB.prepare("DELETE FROM vessels"),
      env.DB.prepare("DELETE FROM positions"),
      env.DB.prepare("DELETE FROM events"),
      env.DB.prepare("DELETE FROM assessments"),
    ]);
    await seedTracker([]);
  });

  it("does not thin again inside the persisted daily interval after restart", async () => {
    await insertOldPosition(T0 - 181 * D);
    await inDO(async (inst) => {
      keepStreamOpen(inst);
      (inst as any).lastWsMessageAt = T0;
      await inst.alarmAtForTests(T0);
      await insertOldPosition(T0 - 181 * D + 1);
      inst.restartForTests();
      (inst as any).lastWsMessageAt = T0 + H;
      await inst.alarmAtForTests(T0 + H);
    });

    const rows = await env.DB.prepare("SELECT ts FROM positions ORDER BY ts").all<any>();
    expect(rows.results.map((r) => r.ts)).toEqual([T0 - 181 * D + 1]);
  });

  it("persists a successful zero-delete thinning run", async () => {
    await inDO(async (inst) => {
      keepStreamOpen(inst);
      (inst as any).lastWsMessageAt = T0;
      await inst.alarmAtForTests(T0);
      await insertOldPosition(T0 - 181 * D);
      inst.restartForTests();
      (inst as any).lastWsMessageAt = T0 + H;
      await inst.alarmAtForTests(T0 + H);
    });

    const rows = await env.DB.prepare("SELECT ts FROM positions").all<any>();
    expect(rows.results.map((r) => r.ts)).toEqual([T0 - 181 * D]);
  });

  it("does not advance the thinning marker when D1 rejects, so the next instance retries", async () => {
    await inDO(async (inst) => {
      keepStreamOpen(inst);
      const state = (inst as any).ctx;
      const failingDb = new Proxy(env.DB, {
        get(target, prop, receiver) {
          if (prop === "batch") return async () => { throw new Error("thinning D1 failure"); };
          return Reflect.get(target, prop, receiver);
        },
      }) as unknown as D1Database;
      const broken = new TrackerDO(state, { ...env, DB: failingDb } as Env);
      keepStreamOpen(broken);
      await broken.alarmAtForTests(T0);

      await insertOldPosition(T0 - 181 * D);
      const healthy = new TrackerDO(state, env as Env);
      keepStreamOpen(healthy);
      await healthy.alarmAtForTests(T0 + H);
    });

    const rows = await env.DB.prepare("SELECT ts FROM positions").all<any>();
    expect(rows.results).toHaveLength(0);
  });

  it("retries hydration after one D1 load fails without retaining partial state", async () => {
    const now = Date.now();
    await seedHydrationRows(now);
    const errors = vi.spyOn(console, "error").mockImplementation(() => {});
    const logs = vi.spyOn(console, "log").mockImplementation(() => {});

    await inDO(async (inst) => {
      const state = (inst as any).ctx;
      const failing = failOnSecondPrepare(env.DB);
      const fresh = new TrackerDO(state, { ...env, DB: failing.db } as Env);

      await expect(fresh.fetch(new Request("https://do/snapshot"))).rejects.toThrow("hydration D1 failure");
      expect(fresh.hydrated).toBe(false);
      expect(fresh.tracker.states.size).toBe(0);

      const second = await fresh.fetch(new Request("https://do/snapshot"));
      expect(second.ok).toBe(true);
      expect(fresh.hydrated).toBe(true);
      expect(fresh.tracker.states.get(1)?.assessments.dark_activity?.confidence).toBe(0.8);
      expect(failing.calls()).toBe(4);

      await fresh.fetch(new Request("https://do/snapshot"));
      expect(failing.calls()).toBe(4);
    });

    expect(errors.mock.calls.filter(([message]) => String(message).includes("hydration-failed"))).toHaveLength(1);
    const starts = logs.mock.calls
      .filter(([message]) => String(message).startsWith("tracker: instance-start"))
      .map(([message]) => JSON.parse(String(message).slice("tracker: instance-start ".length)));
    expect(starts).toHaveLength(2);
    expect(starts.find((payload) => payload.hydrationComplete === true)?.vessels).toBe(1);
    errors.mockRestore();
    logs.mockRestore();
  });

  it("logs collection sizes after startup hydration", async () => {
    const now = Date.now();
    await seedHydrationRows(now);
    const logs = vi.spyOn(console, "log").mockImplementation(() => {});

    await inDO(async (inst) => {
      const state = (inst as any).ctx;
      const fresh = new TrackerDO(state, env as Env);
      await fresh.fetch(new Request("https://do/snapshot"));
    });

    const starts = logs.mock.calls.filter(([message]) => String(message).startsWith("tracker: instance-start"));
    expect(starts).toHaveLength(1);
    const payload = JSON.parse(String(starts[0][0]).slice("tracker: instance-start ".length));
    expect(payload.vessels).toBe(1);
    expect(payload.trackedVessels).toBe(0);
    expect(payload.lastPersisted).toBe(0);
    expect(payload.lastVesselWrite).toBe(1);
    logs.mockRestore();
  });

  it("logs a startup breadcrumb for a health-only instance", async () => {
    await seedHydrationRows(Date.now());
    const logs = vi.spyOn(console, "log").mockImplementation(() => {});

    await inDO(async (inst) => {
      const state = (inst as any).ctx;
      const fresh = new TrackerDO(state, env as Env);
      const response = await fresh.fetch(new Request("https://do/status"));
      expect(response.ok).toBe(true);
      expect(fresh.hydrated).toBe(false);
      await fresh.fetch(new Request("https://do/snapshot"));
    });

    const starts = logs.mock.calls
      .filter(([message]) => String(message).startsWith("tracker: instance-start"))
      .map(([message]) => JSON.parse(String(message).slice("tracker: instance-start ".length)));
    expect(starts).toHaveLength(2);
    expect(starts.find((payload) => payload.hydrationComplete === true)?.vessels).toBe(1);
    logs.mockRestore();
  });

  it("accounts for D1 results committed before a later flush chunk fails", async () => {
    await inDO(async (inst) => {
      inst.pending.positions = Array.from({ length: 101 }, (_, i) => ({
        mmsi: 1, lon: 120, lat: 22, sog: 1, cog: 90, heading: null, ts: T0 + i,
      }));
      let batches = 0;
      const partial = {
        prepare: () => ({ bind: () => ({}) }),
        batch: async (statements: unknown[]) => {
          batches++;
          if (batches > 1) throw new Error("second D1 chunk failed");
          return statements.map(() => ({ meta: { rows_read: 2, rows_written: 1 } }));
        },
      } as unknown as D1Database;

      await inst.flushPending(T0, partial);

      expect(batches).toBe(2);
      expect(inst.status(T0).writes.usedToday).toBe(100);
      expect(inst.status(T0).writes.rowsReadToday).toBe(200);
      expect(inst.pending.positions).toHaveLength(101);
    });
  });

  it("checkpoints a budget pause after a partial flush failure", async () => {
    await inDO(async (inst) => {
      inst.meter.record(CONFIG.d1DailyWriteBudget - 50, T0);
      inst.pending.positions = Array.from({ length: 101 }, (_, i) => ({
        mmsi: 1, lon: 120, lat: 22, sog: 1, cog: 90, heading: null, ts: T0 + i,
      }));
      let batches = 0;
      const partial = {
        prepare: () => ({ bind: () => ({}) }),
        batch: async (statements: unknown[]) => {
          batches++;
          if (batches > 1) throw new Error("second D1 chunk failed");
          return statements.map(() => ({ meta: { rows_read: 2, rows_written: 1 } }));
        },
      } as unknown as D1Database;

      await inst.flushPending(T0, partial);

      const stored = await (inst as any).ctx.storage.get("tracker-runtime-v1") as any;
      expect(stored.meterUsed).toBe(CONFIG.d1DailyWriteBudget + 50);
      expect(inst.status(T0).writes.optionalWritesPaused).toBe(true);
    });
  });

  it("forces a metadata checkpoint when status rolls the UTC day", async () => {
    await inDO(async (inst) => {
      const state = (inst as any).ctx;
      await inst.fetch(new Request("https://do/status"));
      const nextDay = Math.floor(Date.now() / D) * D + D;
      (inst as any).lastRuntimePersistAt = nextDay - 1000;
      await inst.statusAtForTests(nextDay);

      const stored = await state.storage.get("tracker-runtime-v1") as any;
      expect(stored.meterDay).toBe(new Date(nextDay).toISOString().slice(0, 10));
      expect(stored.rowsReadDay).toBe(new Date(nextDay).toISOString().slice(0, 10));
    });
  });

  it("restores a spent write budget on a fresh instance and rolls it on a new day", async () => {
    const now = Date.now();
    await inDO(async (inst) => {
      inst.meter.record(CONFIG.d1DailyWriteBudget, now);
      const s = vesselAt(1, 120, 22, now);
      s.categories.dark_activity.score = 1;
      inst.tracker.states.set(1, s);
      inst.ingest({ kind: "ok", pos: { mmsi: 1, lon: 120, lat: 22, sog: 1, cog: 90, heading: null, ts: now + 1000 } });
      await inst.flushPending(now + 1000);
      expect(inst.status(now + 1000).writes.rowsReadToday).toBeGreaterThan(0);

      inst.restartForTests();
      const status = await inst.fetch(new Request("https://do/status"));
      const body = await status.json<any>();
      expect(body.writes.optionalWritesPaused).toBe(true);
      expect(body.writes.rowsReadToday).toBeGreaterThan(0);

      const next = await inst.fetch(new Request("https://do/status"));
      expect((await next.json<any>()).writes.usedToday).toBeGreaterThanOrEqual(0);
      expect(inst.status(now + D).writes.usedToday).toBe(0);
    });
  });

  it("status initializes metadata without hydrating D1", async () => {
    await inDO(async (inst) => {
      const state = (inst as any).ctx;
      const failingDb = new Proxy(env.DB, {
        get(target, prop, receiver) {
          if (prop === "prepare") return () => { throw new Error("D1 must not be queried by status"); };
          return Reflect.get(target, prop, receiver);
        },
      }) as unknown as D1Database;
      const fresh = new TrackerDO(state, { ...env, DB: failingDb } as Env);

      const responses = await Promise.all([
        fresh.fetch(new Request("https://do/status")),
        fresh.fetch(new Request("https://do/status")),
      ]);
      expect(responses.every((response) => response.ok)).toBe(true);
      expect(fresh.hydrated).toBe(false);
    });
  });
});

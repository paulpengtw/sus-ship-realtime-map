// test/thinning.test.ts — spec §1: tiered thinning keeps one point per bucket per tier, deletes > 180 d.
import { env } from "cloudflare:test";
import { beforeEach, describe, expect, it } from "vitest";
import { CONFIG } from "../src/config";
import { thinPositions } from "../src/db";

const NOW = 1_780_000_000_000;
const H = 3_600_000, D = 24 * H;

const insert = (mmsi: number, ts: number) =>
  env.DB.prepare(`INSERT OR REPLACE INTO positions VALUES (?1, ?2, 120.5, 22.5, 1, 90)`).bind(mmsi, ts).run();
const allTs = async () =>
  (await env.DB.prepare(`SELECT mmsi, ts FROM positions ORDER BY mmsi, ts`).all<any>()).results;

async function thinWithReadCount(seed: Array<[number, number]>): Promise<{ rowsRead: number; rowCount: number }> {
  await env.DB.batch(seed.map(([mmsi, ts]) =>
    env.DB.prepare(`INSERT OR REPLACE INTO positions VALUES (?1, ?2, 120.5, 22.5, 1, 90)`).bind(mmsi, ts)));
  const rowCount = seed.length;
  let rowsRead = 0;
  const db = new Proxy(env.DB, {
    get(target, prop, receiver) {
      if (prop === "batch") {
        return async (statements: D1PreparedStatement[]) => {
          const results = await target.batch(statements);
          rowsRead += results.reduce((sum, result) => sum + (result.meta?.rows_read ?? 0), 0);
          return results;
        };
      }
      return Reflect.get(target, prop, receiver);
    },
  }) as unknown as D1Database;
  await thinPositions(db, NOW, CONFIG.retentionTiers);
  return { rowsRead, rowCount };
}

describe("thinPositions", () => {
  beforeEach(async () => { await env.DB.prepare("DELETE FROM positions").run(); });

  it("keeps raw points younger than 48 h untouched", async () => {
    await insert(1, NOW - 1000);
    await insert(1, NOW - 2000);
    await insert(1, NOW - 3000);
    await thinPositions(env.DB, NOW, CONFIG.retentionTiers);
    expect(await allTs()).toHaveLength(3);
  });

  it("keeps the earliest point per 10-min bucket in the 48 h – 30 d tier", async () => {
    const bucketStart = Math.floor((NOW - 3 * D) / 600_000) * 600_000;
    await insert(1, bucketStart + 10_000);
    await insert(1, bucketStart + 20_000);  // same bucket — dropped
    await insert(1, bucketStart + 30_000);  // same bucket — dropped
    await insert(1, bucketStart + 610_000); // next bucket — kept
    await thinPositions(env.DB, NOW, CONFIG.retentionTiers);
    expect((await allTs()).map((r: any) => r.ts)).toEqual([bucketStart + 10_000, bucketStart + 610_000]);
  });

  it("thins per vessel independently — one point per (mmsi, bucket)", async () => {
    const bucketStart = Math.floor((NOW - 3 * D) / 600_000) * 600_000;
    await insert(1, bucketStart + 10_000);
    await insert(2, bucketStart + 20_000); // other vessel, same bucket — kept
    await thinPositions(env.DB, NOW, CONFIG.retentionTiers);
    expect(await allTs()).toHaveLength(2);
  });

  it("thins to hourly buckets in the 30 d – 180 d tier", async () => {
    const bucketStart = Math.floor((NOW - 60 * D) / H) * H;
    await insert(1, bucketStart + 60_000);
    await insert(1, bucketStart + 120_000);    // same hour — dropped
    await insert(1, bucketStart + H + 60_000); // next hour — kept
    await thinPositions(env.DB, NOW, CONFIG.retentionTiers);
    expect((await allTs()).map((r: any) => r.ts)).toEqual([bucketStart + 60_000, bucketStart + H + 60_000]);
  });

  it("deletes points older than 180 d", async () => {
    await insert(1, NOW - 181 * D);
    await insert(1, NOW - 1000);
    await thinPositions(env.DB, NOW, CONFIG.retentionTiers);
    expect((await allTs()).map((r: any) => r.ts)).toEqual([NOW - 1000]);
  });

  it("returns deleted rows and zero for empty retention tiers", async () => {
    await insert(1, NOW - 181 * D);
    await insert(1, NOW - 182 * D);
    await insert(1, NOW - 183 * D);
    await insert(1, NOW - 1000);
    const rows = await thinPositions(env.DB, NOW, CONFIG.retentionTiers);
    expect(rows).toBeGreaterThanOrEqual(3);
    expect(await thinPositions(env.DB, NOW, [])).toBe(0);
  });

  it("keeps the first point in a bucket that straddles a tier lower bound", async () => {
    const lower = NOW - 30 * D;
    const bucketStart = Math.floor((lower - 1) / H) * H;
    await insert(1, bucketStart + H - 30_000); // before the hourly tier lower bound
    await insert(1, lower + 10_000);            // first point inside the hourly tier
    await insert(1, lower + 20_000);            // same bucket, should be dropped

    await thinPositions(env.DB, NOW, CONFIG.retentionTiers);

    expect((await allTs()).map((r: any) => r.ts)).toEqual([lower + 10_000, bucketStart + H - 30_000]);
  });

  it("keeps thinning reads within a small multiple of the table size", async () => {
    const seed: Array<[number, number]> = [];
    for (const mmsi of [1, 2, 3, 4]) {
      const tenMinuteStart = Math.floor((NOW - 3 * D) / (10 * 60_000)) * (10 * 60_000);
      const hourlyStart = Math.floor((NOW - 60 * D) / H) * H;
      for (let i = 0; i < 20; i++) {
        seed.push([mmsi, tenMinuteStart + i * 1_000]);
        seed.push([mmsi, hourlyStart + i * 1_000]);
      }
    }

    const { rowsRead, rowCount } = await thinWithReadCount(seed);

    expect(rowsRead).toBeGreaterThan(0);
    expect(rowsRead).toBeLessThanOrEqual(rowCount * 9);
  });
});

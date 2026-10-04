import { describe, expect, it } from "vitest";
import { addRowsRead, readRows, utcUsageDay, type D1UsageSnapshot } from "../src/d1-usage";

const NOON = Date.UTC(2026, 8, 5, 12);

describe("D1 usage helpers", () => {
  it("extracts only non-negative rows_read metadata", () => {
    expect(readRows({ rows_read: 12 })).toBe(12);
    expect(readRows({ rows_read: -1 })).toBe(0);
    expect(readRows(undefined)).toBe(0);
  });

  it("rolls the read counter at the UTC-day boundary", () => {
    const snapshot: D1UsageSnapshot = { day: utcUsageDay(NOON), rowsRead: 40 };

    expect(addRowsRead(snapshot, 2, NOON + 1000)).toEqual({ day: "2026-09-05", rowsRead: 42 });
    expect(addRowsRead(snapshot, 5, Date.UTC(2026, 8, 6, 0, 0, 1))).toEqual({
      day: "2026-09-06",
      rowsRead: 5,
    });
  });
});

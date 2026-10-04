// test/write-meter.test.ts — per-UTC-day rows_written accounting (spec 2026-09-05 §3).
import { describe, expect, it } from "vitest";
import { WriteMeter, utcDay } from "../src/write-meter";

const NOON = Date.UTC(2026, 8, 5, 12); // 2026-09-05T12:00:00Z

describe("WriteMeter", () => {
  it("accumulates within a UTC day and pauses optional writes at the budget", () => {
    const m = new WriteMeter(100);
    m.record(60, NOON);
    expect(m.optionalAllowed(NOON)).toBe(true);
    m.record(40, NOON + 1000);
    expect(m.usedToday(NOON + 1000)).toBe(100);
    expect(m.optionalAllowed(NOON + 1000)).toBe(false);
    expect(m.status(NOON + 1000)).toEqual({ day: "2026-09-05", usedToday: 100, budget: 100, optionalWritesPaused: true });
  });

  it("resets when the UTC day rolls over", () => {
    const m = new WriteMeter(100);
    m.record(100, NOON);
    const next = Date.UTC(2026, 8, 6, 0, 0, 1);
    expect(utcDay(next)).toBe("2026-09-06");
    expect(m.usedToday(next)).toBe(0);
    expect(m.optionalAllowed(next)).toBe(true);
  });

  it("resets when the clock moves to an earlier UTC day", () => {
    const m = new WriteMeter(100);
    m.record(50, NOON);
    const previous = Date.UTC(2026, 8, 4, 23, 59);
    expect(utcDay(previous)).toBe("2026-09-04");
    expect(m.usedToday(previous)).toBe(0);
  });

  it("ignores negative counts", () => {
    const m = new WriteMeter(10);
    m.record(-5, NOON);
    expect(m.usedToday(NOON)).toBe(0);
  });

  it("pauses optional writes immediately with a zero budget", () => {
    const m = new WriteMeter(0);
    expect(m.optionalAllowed(NOON)).toBe(false);
    expect(m.status(NOON).optionalWritesPaused).toBe(true);
  });

  it("reset() forgets the day and the count", () => {
    const m = new WriteMeter(10);
    m.record(5, NOON);
    m.reset();
    expect(m.usedToday(NOON)).toBe(0);
  });

  it("round-trips a same-day snapshot and restores the paused state", () => {
    const original = new WriteMeter(100);
    original.record(100, NOON);

    const restored = new WriteMeter(100);
    restored.restore(original.snapshot(), NOON + 1000);

    expect(restored.status(NOON + 1000)).toEqual({
      day: "2026-09-05",
      usedToday: 100,
      budget: 100,
      optionalWritesPaused: true,
    });
  });

  it("starts a fresh day when restoring a prior-day or invalid snapshot", () => {
    const m = new WriteMeter(100);
    m.restore({ day: "2026-09-04", used: 100 }, NOON);
    expect(m.usedToday(NOON)).toBe(0);

    m.restore({ day: "2026-09-05", used: -10 }, NOON);
    expect(m.usedToday(NOON)).toBe(0);
    m.restore(undefined, NOON);
    expect(m.usedToday(NOON)).toBe(0);
  });
});

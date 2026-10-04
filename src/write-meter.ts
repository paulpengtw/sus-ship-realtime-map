// src/write-meter.ts — per-UTC-day rows_written accounting for the D1 free tier (spec 2026-09-05 §3).
export interface WriteMeterStatus { day: string; usedToday: number; budget: number; optionalWritesPaused: boolean }
export interface WriteMeterSnapshot { day: string; used: number }

export function utcDay(now: number): string {
  return new Date(now).toISOString().slice(0, 10);
}

export class WriteMeter {
  private day = "";
  private used = 0;

  constructor(private readonly budget: number) {}

  private roll(now: number): void {
    // Any UTC-day change, forward or backward, starts fresh; one DO's Date.now() makes backward rolls clock skew and errs toward allowing writes.
    const d = utcDay(now);
    if (d !== this.day) { this.day = d; this.used = 0; }
  }

  record(rowsWritten: number, now: number): void {
    this.roll(now);
    this.used += Math.max(0, rowsWritten);
  }

  usedToday(now: number): number {
    this.roll(now);
    return this.used;
  }

  optionalAllowed(now: number): boolean {
    return this.usedToday(now) < this.budget;
  }

  status(now: number): WriteMeterStatus {
    this.roll(now);
    return { day: this.day, usedToday: this.used, budget: this.budget, optionalWritesPaused: !this.optionalAllowed(now) };
  }

  snapshot(): WriteMeterSnapshot {
    return { day: this.day, used: this.used };
  }

  restore(snapshot: WriteMeterSnapshot | null | undefined, now: number): void {
    this.day = utcDay(now);
    this.used = 0;
    if (!snapshot || snapshot.day !== this.day || !Number.isFinite(snapshot.used) || snapshot.used < 0) return;
    this.used = Math.trunc(snapshot.used);
  }

  /** Forgets the current day and count; TrackerDO's test reset uses this. */
  reset(): void {
    this.day = "";
    this.used = 0;
  }
}

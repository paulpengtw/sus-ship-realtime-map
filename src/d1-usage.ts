// src/d1-usage.ts — pure helpers for the TrackerDO-scoped D1 read meter.
export type D1MetaLike = { rows_read?: number; rows_written?: number };
export type D1MetaObserver = (meta: D1MetaLike | undefined) => void;

export interface D1UsageSnapshot {
  day: string;
  rowsRead: number;
}

export function utcUsageDay(now: number): string {
  return new Date(now).toISOString().slice(0, 10);
}

export function readRows(meta: D1MetaLike | undefined): number {
  if (!meta || !Number.isFinite(meta.rows_read)) return 0;
  return Math.max(0, Math.trunc(meta.rows_read!));
}

export function addRowsRead(snapshot: D1UsageSnapshot, rowsRead: number, now: number): D1UsageSnapshot {
  const day = utcUsageDay(now);
  const current = snapshot.day === day && Number.isFinite(snapshot.rowsRead) && snapshot.rowsRead >= 0
    ? Math.trunc(snapshot.rowsRead)
    : 0;
  return { day, rowsRead: current + Math.max(0, Math.trunc(rowsRead)) };
}

// src/do/tracker.ts — websocket lifecycle, alarms, batching under the D1 write budget. Logic lives in pipeline.ts.
import { CONFIG } from "../config";
import { flushWrites, loadOpenAssessments, loadRecentVesselStates, newPendingWrites, thinPositions } from "../db";
import { addRowsRead, readRows, utcUsageDay, type D1MetaLike } from "../d1-usage";
import { GeoContext } from "../geo/context";
import { Tracker } from "../pipeline";
import { parseFrame, type FrameResult } from "../aisstream";
import {
  isTracked, newPendingQueue, ringBackfill, shouldPersistPosition, truncatePositions,
  vesselFingerprint, vesselWriteKind, type PendingQueue, type VesselWriteRecord,
} from "../persist-policy";
import { buildSnapshot, liveVessel, vesselCounts } from "../snapshot";
import { WriteMeter } from "../write-meter";
import { newVesselState, type AisPosition } from "../types";
import type { Env } from "../worker";

const RUNTIME_METADATA_KEY = "tracker-runtime-v1";

interface TrackerRuntimeMetadata {
  lastThinnedAt: number | null;
  lastStartedAt: number | null;
  meterDay: string;
  meterUsed: number;
  rowsReadDay: string;
  rowsRead: number;
}

const emptyRuntimeMetadata = (): TrackerRuntimeMetadata => ({
  lastThinnedAt: null,
  lastStartedAt: null,
  meterDay: "",
  meterUsed: 0,
  rowsReadDay: "",
  rowsRead: 0,
});

export class TrackerDO implements DurableObject, Rpc.DurableObjectBranded {
  declare [Rpc.__DURABLE_OBJECT_BRAND]: never;
  // Public for tests (cloudflare:test runInDurableObject); production code only touches them from inside this class.
  readonly tracker = new Tracker(new GeoContext());
  readonly meter = new WriteMeter(CONFIG.d1DailyWriteBudget);
  pending: PendingQueue = newPendingQueue();
  private ws: WebSocket | null = null;
  private lastWsMessageAt = 0;
  private backoffMs: number = CONFIG.backoffMinMs;
  hydrated = false;
  private lastPersisted = new Map<number, AisPosition>();   // breadcrumb downsampling reference
  private lastVesselWrite = new Map<number, VesselWriteRecord>(); // registry write-on-change reference
  private trackedMmsi = new Set<number>();                  // intentionally never pruned so a vessel's ring is backfilled only once
  private lastPruneAt = 0;
  private parseFailures = 0; // logged as one summary line per alarm window
  private runtimeMetadata = emptyRuntimeMetadata();
  private runtimeInitialized = false;
  private runtimeInitializationPromise: Promise<void> | null = null;
  private runtimePersistPromise: Promise<void> | null = null;
  private runtimeDirty = false;
  private lastRuntimePersistAt = 0;
  private rowsReadDay = "";
  private rowsRead = 0;
  private hydrationPromise: Promise<void> | null = null;
  private pendingInstanceStart: { sincePreviousStartMs: number | null } | null = null;
  private instanceStartFallbackLogged = false;

  constructor(private ctx: DurableObjectState, private env: Env) {}

  async fetch(req: Request): Promise<Response> {
    const url = new URL(req.url);
    const now = Date.now();
    if (url.pathname === "/ensure") {
      await this.ensureRunning();
      return Response.json(this.status());
    }
    if (url.pathname === "/status") {
      try {
        await this.initializeRuntimeMetadata();
      } catch {
        return new Response("tracker metadata unavailable", { status: 503 });
      }
      const status = await this.statusResponse(now);
      return Response.json(status);
    }
    if (url.pathname === "/snapshot") {
      await this.hydrate();
      return Response.json(buildSnapshot(this.tracker.states.values(), now, url.searchParams.get("region") ?? ""));
    }
    if (url.pathname === "/vessel-counts") {
      await this.hydrate();
      return Response.json(vesselCounts(this.tracker.states.values(), now));
    }
    const vesselMatch = /^\/vessel\/(\d{1,9})$/.exec(url.pathname);
    if (vesselMatch) {
      await this.hydrate();
      const v = liveVessel(this.tracker.states.get(Number(vesselMatch[1])));
      return v ? Response.json(v) : new Response("unknown vessel", { status: 404 });
    }
    return new Response("not found", { status: 404 });
  }

  status(now: number = Date.now()) {
    const meterBefore = this.meter.snapshot();
    const rowsReadDayBefore = this.rowsReadDay;
    const day = utcUsageDay(now);
    if (this.rowsReadDay !== day) {
      this.rowsReadDay = day;
      this.rowsRead = 0;
    }
    const meter = this.meter.status(now);
    if (meterBefore.day !== meter.day || rowsReadDayBefore !== this.rowsReadDay) this.runtimeDirty = true;
    return {
      connected: this.ws !== null && this.ws.readyState === WebSocket.READY_STATE_OPEN,
      vessels: this.tracker.states.size,
      lastWsMessageAt: this.lastWsMessageAt,
      writes: {
        ...meter,
        rowsReadToday: this.rowsRead,
        scope: "TrackerDO" as const,
      },
    };
  }

  /** Test seam for exercising status persistence at a chosen UTC timestamp. */
  async statusAtForTests(now: number): Promise<ReturnType<TrackerDO["status"]>> {
    await this.initializeRuntimeMetadata();
    return this.statusResponse(now);
  }

  private async statusResponse(now: number): Promise<ReturnType<TrackerDO["status"]>> {
    const meterDayBefore = this.meter.snapshot().day;
    const rowsReadDayBefore = this.rowsReadDay;
    const status = this.status(now);
    this.logInstanceStart(this.hydrated);
    const dayRolled = meterDayBefore !== status.writes.day || rowsReadDayBefore !== this.rowsReadDay;
    try { await this.persistRuntimeMetadata(now, dayRolled); }
    catch (err) { console.error("tracker: runtime-metadata-persist-failed", err); }
    return status;
  }

  /** Test hook: forget all in-memory state and skip D1 hydration. */
  async resetForTests(): Promise<void> {
    await this.ctx.storage.delete(RUNTIME_METADATA_KEY);
    this.hydrated = true;
    this.tracker.states.clear();
    this.tracker.drainChangedAssessments();
    this.pending = newPendingQueue();
    this.lastPersisted.clear();
    this.lastVesselWrite.clear();
    this.trackedMmsi.clear();
    this.lastPruneAt = 0;
    this.meter.reset();
    this.runtimeMetadata = emptyRuntimeMetadata();
    this.runtimeInitialized = true;
    this.runtimeInitializationPromise = null;
    this.runtimePersistPromise = null;
    this.runtimeDirty = false;
    this.lastRuntimePersistAt = 0;
    this.rowsReadDay = "";
    this.rowsRead = 0;
    this.hydrationPromise = null;
    this.pendingInstanceStart = null;
    this.instanceStartFallbackLogged = false;
  }

  /** Test hook: clear in-memory state while retaining Durable Object storage. */
  restartForTests(): void {
    this.hydrated = true;
    this.tracker.states.clear();
    this.tracker.drainChangedAssessments();
    this.pending = newPendingQueue();
    this.lastPersisted.clear();
    this.lastVesselWrite.clear();
    this.trackedMmsi.clear();
    this.lastPruneAt = 0;
    this.meter.reset();
    this.runtimeMetadata = emptyRuntimeMetadata();
    this.runtimeInitialized = false;
    this.runtimeInitializationPromise = null;
    this.runtimePersistPromise = null;
    this.runtimeDirty = false;
    this.lastRuntimePersistAt = 0;
    this.rowsReadDay = "";
    this.rowsRead = 0;
    this.hydrationPromise = null;
    this.pendingInstanceStart = null;
    this.instanceStartFallbackLogged = false;
  }

  private observeD1(meta: D1MetaLike | undefined, now: number): void {
    const next = addRowsRead({ day: this.rowsReadDay, rowsRead: this.rowsRead }, readRows(meta), now);
    this.rowsReadDay = next.day;
    this.rowsRead = next.rowsRead;
    this.runtimeDirty = true;
  }

  private runtimeSnapshot(): TrackerRuntimeMetadata {
    const meter = this.meter.snapshot();
    return {
      lastThinnedAt: this.lastPruneAt || null,
      lastStartedAt: this.runtimeMetadata.lastStartedAt,
      meterDay: meter.day,
      meterUsed: meter.used,
      rowsReadDay: this.rowsReadDay,
      rowsRead: this.rowsRead,
    };
  }

  private logInstanceStart(hydrationComplete: boolean): void {
    if (!this.pendingInstanceStart) return;
    if (!hydrationComplete && this.instanceStartFallbackLogged) return;
    const { sincePreviousStartMs } = this.pendingInstanceStart;
    console.log(`tracker: instance-start ${JSON.stringify({
      sincePreviousStartMs,
      hydrationComplete,
      vessels: this.tracker.states.size,
      trackedVessels: this.trackedMmsi.size,
      lastPersisted: this.lastPersisted.size,
      lastVesselWrite: this.lastVesselWrite.size,
    })}`);
    if (hydrationComplete) {
      this.pendingInstanceStart = null;
      this.instanceStartFallbackLogged = false;
    } else {
      this.instanceStartFallbackLogged = true;
    }
  }

  private async persistRuntimeMetadata(now: number, force = false): Promise<void> {
    if (force) this.runtimeDirty = true;
    if (!this.runtimeDirty) return;
    if (!force && now - this.lastRuntimePersistAt < CONFIG.usageMetadataPersistIntervalMs) return;
    if (this.runtimePersistPromise) return this.runtimePersistPromise;

    this.runtimePersistPromise = (async () => {
      while (this.runtimeDirty) {
        const snapshot = this.runtimeSnapshot();
        this.runtimeDirty = false;
        try {
          await this.ctx.storage.put(RUNTIME_METADATA_KEY, snapshot);
          this.lastRuntimePersistAt = now;
        } catch (err) {
          this.runtimeDirty = true;
          throw err;
        }
      }
    })();
    try {
      await this.runtimePersistPromise;
    } finally {
      this.runtimePersistPromise = null;
    }
  }

  private async initializeRuntimeMetadata(): Promise<void> {
    if (this.runtimeInitialized) return;
    if (this.runtimeInitializationPromise) return this.runtimeInitializationPromise;

    const attempt = (async () => {
      const stored = await this.ctx.storage.get<TrackerRuntimeMetadata>(RUNTIME_METADATA_KEY);
      const now = Date.now();
      const raw = stored && typeof stored === "object" ? stored : emptyRuntimeMetadata();
      const loaded: TrackerRuntimeMetadata = {
        lastThinnedAt: Number.isFinite(raw.lastThinnedAt) && raw.lastThinnedAt! >= 0 ? raw.lastThinnedAt! : null,
        lastStartedAt: Number.isFinite(raw.lastStartedAt) && raw.lastStartedAt! >= 0 ? raw.lastStartedAt! : null,
        meterDay: typeof raw.meterDay === "string" ? raw.meterDay : "",
        meterUsed: Number.isFinite(raw.meterUsed) && raw.meterUsed! >= 0 ? Math.trunc(raw.meterUsed!) : 0,
        rowsReadDay: typeof raw.rowsReadDay === "string" ? raw.rowsReadDay : "",
        rowsRead: Number.isFinite(raw.rowsRead) && raw.rowsRead! >= 0 ? Math.trunc(raw.rowsRead!) : 0,
      };
      this.runtimeMetadata = loaded;
      this.lastPruneAt = loaded.lastThinnedAt ?? 0;
      this.meter.restore({ day: loaded.meterDay, used: loaded.meterUsed }, now);
      const currentDay = utcUsageDay(now);
      this.rowsReadDay = loaded.rowsReadDay === currentDay ? loaded.rowsReadDay : currentDay;
      this.rowsRead = loaded.rowsReadDay === currentDay && Number.isFinite(loaded.rowsRead) ? Math.max(0, Math.trunc(loaded.rowsRead)) : 0;
      this.runtimeMetadata.lastStartedAt = now;
      this.pendingInstanceStart = {
        sincePreviousStartMs: loaded.lastStartedAt === null ? null : Math.max(0, now - loaded.lastStartedAt),
      };
      this.runtimeInitialized = true;
      this.runtimeDirty = true;
      await this.persistRuntimeMetadata(now, true);
    })();
    this.runtimeInitializationPromise = attempt.catch((err) => {
      this.runtimeInitialized = false;
      console.error("tracker: runtime-metadata-failed", err);
      throw err;
    }).finally(() => {
      this.runtimeInitializationPromise = null;
    });
    return this.runtimeInitializationPromise;
  }

  /** Load recent vessels + open assessments from D1 once per instance lifetime. */
  private async hydrate(): Promise<void> {
    await this.initializeRuntimeMetadata();
    if (this.hydrated) return;
    if (this.hydrationPromise) return this.hydrationPromise;

    const now = Date.now();
    const attempt = (async () => {
      // Window must exceed vesselRefreshMs: every active vessel's row is at most that old (spec §3).
      const [states, open] = await Promise.all([
        loadRecentVesselStates(this.env.DB, now - (CONFIG.vesselRefreshMs + CONFIG.snapshotWindowMs), (meta) => this.observeD1(meta, now)),
        loadOpenAssessments(this.env.DB, (meta) => this.observeD1(meta, now)),
      ]);

      for (const s of states) {
        this.tracker.states.set(s.mmsi, s);
        this.lastVesselWrite.set(s.mmsi, { ts: now, fp: vesselFingerprint(s) }); // row is current; next refresh in vesselRefreshMs
      }

      for (const a of open) {
        let s = this.tracker.states.get(a.mmsi);
        if (!s) {
          s = newVesselState(a.mmsi, a.updatedTs);
          this.tracker.states.set(a.mmsi, s);
        }
        s.assessments[a.category] = a;
        const cs = s.categories[a.category];
        cs.score = a.confidence * 2; // inverse of confidenceFor; damping state resets on restart (accepted)
        cs.ts = a.updatedTs;
      }
      this.hydrated = true;
      this.logInstanceStart(true);
      try { await this.persistRuntimeMetadata(now); }
      catch (err) { console.error("tracker: runtime-metadata-persist-failed", err); }
    })();
    this.hydrationPromise = attempt.catch((err) => {
      this.hydrated = false;
      this.logInstanceStart(false);
      console.error("tracker: hydration-failed", err);
      throw err;
    }).finally(() => {
      this.hydrationPromise = null;
    });
    return this.hydrationPromise;
  }

  private async ensureRunning(): Promise<void> {
    await this.hydrate();
    if ((await this.ctx.storage.getAlarm()) === null) {
      await this.ctx.storage.setAlarm(Date.now() + CONFIG.alarmIntervalMs);
    }
    this.connectStream();
  }

  private connectStream(): void {
    if (this.ws && (this.ws.readyState === WebSocket.READY_STATE_OPEN || this.ws.readyState === WebSocket.READY_STATE_CONNECTING)) return;
    try {
      const ws = new WebSocket("wss://stream.aisstream.io/v0/stream");
      this.ws = ws;
      ws.addEventListener("open", () => {
        this.backoffMs = CONFIG.backoffMinMs;
        this.lastWsMessageAt = Date.now();
        ws.send(JSON.stringify({
          APIKey: this.env.AISSTREAM_KEY,
          BoundingBoxes: CONFIG.regions.map((r) => [[r.bbox.minLat, r.bbox.minLon], [r.bbox.maxLat, r.bbox.maxLon]]), // AISStream expects [lat, lon]
          FilterMessageTypes: ["PositionReport", "ShipStaticData"],
        }));
      });
      ws.addEventListener("message", (ev) => this.onWsMessage(ev));
      ws.addEventListener("close", () => { this.ws = null; });
      ws.addEventListener("error", () => { try { ws.close(); } catch {} this.ws = null; });
    } catch (err) {
      console.error("ws connect failed:", err);
      this.ws = null;
    }
  }

  private async onWsMessage(ev: MessageEvent): Promise<void> {
    this.lastWsMessageAt = Date.now();
    try {
      this.ingest(await parseFrame(ev.data));
    } catch (err) {
      console.error("message handling error:", err);
    }
  }

  /** Apply one decoded frame to in-memory state and queue what may need persisting. Public for tests. */
  ingest(frame: FrameResult): void {
    if (frame.kind === "error") { this.parseFailures++; return; }
    if (frame.kind === "ignored") return;
    if (frame.pos) {
      for (const ev of this.tracker.handlePosition(frame.pos)) this.pending.events.set(ev.id, ev);
      this.pending.dirtyVessels.add(frame.pos.mmsi);
      this.maybeQueuePosition(frame.pos);
    }
    if (frame.ident) {
      for (const ev of this.tracker.handleStatic(frame.ident)) this.pending.events.set(ev.id, ev);
      this.pending.dirtyVessels.add(frame.ident.mmsi);
    }
  }

  // Breadcrumbs only for tracked vessels (spec §3). On the transition to tracked, backfill the ring once.
  private maybeQueuePosition(pos: AisPosition): void {
    const s = this.tracker.states.get(pos.mmsi);
    if (!s || !isTracked(s)) return;
    if (!this.trackedMmsi.has(pos.mmsi)) {
      this.trackedMmsi.add(pos.mmsi);
      this.pending.positions.push(...ringBackfill(s, pos.ts)); // ring already contains pos
      this.lastPersisted.set(pos.mmsi, pos);
      return;
    }
    if (!shouldPersistPosition(pos, this.lastPersisted.get(pos.mmsi))) return;
    this.lastPersisted.set(pos.mmsi, pos);
    this.pending.positions.push(pos);
  }

  async alarm(_alarmInfo?: AlarmInvocationInfo): Promise<void> {
    await this.runAlarm(Date.now());
  }

  /** Test seam for the alarm path; production alarms use the runtime timestamp above. */
  async alarmAtForTests(now: number): Promise<void> {
    await this.runAlarm(now);
  }

  private async runAlarm(now: number): Promise<void> {
    try {
      await this.hydrate();
    } catch {
      try { await this.ctx.storage.setAlarm(now + CONFIG.alarmIntervalMs); } catch (err) { console.error("tracker: alarm-reschedule-failed", err); }
      return;
    }

    // 0. Aggregated parse-failure log: one line per window keeps `wrangler tail` readable.
    if (this.parseFailures > 0) {
      console.error(`ws: ${this.parseFailures} unparseable frames since last alarm`);
      this.parseFailures = 0;
    }

    // 1. Watchdog: reconnect (with backoff) if the stream went quiet.
    const wsOpen = this.ws !== null && this.ws.readyState === WebSocket.READY_STATE_OPEN;
    if (!wsOpen || now - this.lastWsMessageAt > CONFIG.watchdogMs) {
      try { this.ws?.close(); } catch {}
      this.ws = null;
      this.backoffMs = Math.min(this.backoffMs * 2, CONFIG.backoffMaxMs);
      if (now - this.lastWsMessageAt > this.backoffMs) this.connectStream();
    }

    // 2. Gap detection + fusion tick.
    for (const ev of this.tracker.tick(now)) {
      this.pending.events.set(ev.id, ev);
      this.pending.dirtyVessels.add(ev.mmsi);
    }
    for (const a of this.tracker.drainChangedAssessments()) {
      this.pending.assessments.set(a.id, a);
      this.pending.dirtyVessels.add(a.mmsi);
    }

    // 3. Flush under the write budget.
    await this.flushPending(now);

    // 4. Daily tiered thinning (spec §3: was hourly; deletes count as rows_written).
    if (now - this.lastPruneAt >= CONFIG.pruneIntervalMs) {
      try {
        const thinRows = await thinPositions(this.env.DB, now, CONFIG.retentionTiers, (meta) => this.observeD1(meta, now));
        this.meter.record(thinRows, now);
        this.lastPruneAt = now;
        try { await this.persistRuntimeMetadata(now, true); }
        catch (err) { console.error("tracker: runtime-metadata-persist-failed", err); }
      } catch (err) { console.error("tracker: thinning-failed", err); }
    }

    await this.ctx.storage.setAlarm(now + CONFIG.alarmIntervalMs);
    try { await this.persistRuntimeMetadata(now); }
    catch (err) { console.error("tracker: runtime-metadata-persist-failed", err); }
  }

  /**
   * Decide what earns a D1 write this tick (spec §3), flush it, account for it.
   * Essential: events, assessments, vessels that are new / changed identity / touched by an event or assessment.
   * Optional: breadcrumbs and vesselRefreshMs refreshes — dropped (not deferred) once the daily budget is spent.
   * `db` is injectable so tests can simulate a D1 rejection.
   */
  async flushPending(now: number, db: D1Database = this.env.DB): Promise<void> {
    const q = this.pending;
    if (!q.events.size && !q.positions.length && !q.dirtyVessels.size && !q.assessments.size) return;

    const meterBefore = this.meter.snapshot();
    const rowsReadDayBefore = this.rowsReadDay;
    const optional = this.meter.optionalAllowed(now);
    const pausedBefore = !optional;
    const touched = new Set<number>();
    for (const ev of q.events.values()) touched.add(ev.mmsi);
    for (const a of q.assessments.values()) touched.add(a.mmsi);

    const batch = newPendingWrites();
    batch.events = [...q.events.values()];
    batch.assessments = new Map(q.assessments);
    for (const mmsi of q.dirtyVessels) {
      const s = this.tracker.states.get(mmsi);
      if (!s) continue;
      const kind = vesselWriteKind(s, this.lastVesselWrite.get(mmsi), now, touched.has(mmsi));
      if (kind === "essential" || (kind === "optional" && optional)) batch.vessels.set(mmsi, s);
    }
    if (optional) batch.positions = q.positions;
    else if (q.positions.length) console.warn(`write budget spent (${this.meter.usedToday(now)} rows today); dropping ${q.positions.length} breadcrumbs`);

    try {
      await flushWrites(db, batch, (meta) => {
        this.observeD1(meta, now);
        const rowsWritten = meta?.rows_written ?? 0;
        if (Number.isFinite(rowsWritten) && rowsWritten > 0) this.meter.record(rowsWritten, now);
      });
    } catch (err) {
      console.error("flush failed; retrying next tick:", err);
      q.positions = truncatePositions(q.positions, CONFIG.pendingPositionsCap);
      const pausedAfterFailure = !this.meter.optionalAllowed(now);
      const dayRolledAfterFailure = meterBefore.day !== this.meter.snapshot().day || rowsReadDayBefore !== this.rowsReadDay;
      try {
        await this.persistRuntimeMetadata(now, dayRolledAfterFailure || (pausedAfterFailure && !pausedBefore));
      } catch (metadataErr) {
        console.error("tracker: runtime-metadata-persist-failed", metadataErr);
      }
      return;
    }

    for (const s of batch.vessels.values()) this.lastVesselWrite.set(s.mmsi, { ts: now, fp: vesselFingerprint(s) });
    this.pending = newPendingQueue();
    const pausedAfter = !this.meter.optionalAllowed(now);
    const dayRolled = meterBefore.day !== this.meter.snapshot().day || rowsReadDayBefore !== this.rowsReadDay;
    try { await this.persistRuntimeMetadata(now, dayRolled || (pausedAfter && !pausedBefore)); }
    catch (err) { console.error("tracker: runtime-metadata-persist-failed", err); }
  }
}

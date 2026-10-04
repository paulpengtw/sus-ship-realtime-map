# Tracker Lifecycle, Thinning, and Observability — Design Spec

**Date:** 2026-10-04
**Status:** Approved by user (implementation scope approved after issue inventory)
**Builds on:** [D1 Free-Tier Write Budget](2026-09-05-d1-free-tier-write-budget-design.md)

## 1. Scope and issue disposition

The open backlog contains several tickets that share the TrackerDO lifecycle and D1 budget
boundary. This change implements the in-repository portions of issues #19–#23 as one coordinated
update because they touch the same alarm, hydration, and Durable Object metadata paths.

| Issue | Disposition in this change |
|---|---|
| #19 — thinning cost stays linear | Rewrite tiered deletes to use correlated primary-key existence checks; add a read-cost regression and boundary tests. |
| #20 — thinning once per day across restarts | Persist the last successful thinning timestamp in Durable Object storage and load it once per instance. |
| #21 — write budget survives restarts | Persist the write meter's UTC day/count in the same metadata record with bounded write frequency. |
| #22 — failed startup load retries | Coalesce hydration attempts, mark success only after both D1 loads complete, and retry after failure. |
| #23 — restarts visible in logs | Enable persisted Workers Logs, log instance starts and collection sizes, and expose the local D1 usage meter through health. |
| #24 — production restart/analytics investigation | Not implementable from the repository. It requires Cloudflare Workers Logs, account-plan information, and GraphQL analytics. The implementation will leave a precise evidence checklist and hypothesis, not fabricate findings. |
| #25 — cap TrackerDO memory | Explicitly deferred until #24 produces a go/no-go recommendation. |
| #3/#5 — migration/deploy follow-ups | No new code: remote `main` records the successful deployment and migration run. These tickets need issue-level closure evidence. |

Production deployment and account-level investigation are not performed by this change. The code
and tests must be deployable and must identify the remaining production verification steps.

## 2. Goals and constraints

- Keep tiered position thinning's retained rows byte-for-byte equivalent while making reads roughly
  linear in the positions table size.
- Ensure a fresh TrackerDO instance does not repeat daily thinning or reopen optional writes merely
  because process memory was lost.
- Never expose partially hydrated state as a successful startup. A failed D1 load remains retryable
  and concurrent callers share the same in-flight attempt.
- Keep the hot read path free of new D1 queries. Durable Object storage metadata reads are allowed
  once per instance; health must initialize that metadata before reporting it.
- Keep the existing synchronous `WriteMeter` decision API (`record`, `usedToday`, `optionalAllowed`,
  `status`). Persistence is orchestration owned by TrackerDO.
- Do not add a positions secondary index or a second always-on Durable Object.
- Treat D1 `meta.rows_read`/`meta.rows_written` values as the source for the TrackerDO-scoped local
  meter. The health response must label this scope; account-wide Cloudflare analytics remain a
  production investigation concern.

## 3. Durable Object runtime metadata

TrackerDO stores one versioned record under a namespaced key (for example,
`tracker-runtime-v1`) with this shape:

```ts
interface TrackerRuntimeMetadata {
  lastThinnedAt: number | null;
  meterDay: string;
  meterUsed: number;
  lastStartedAt: number | null;
  rowsReadDay: string;
  rowsRead: number;
}
```

The exact key is private to `src/do/tracker.ts`; no D1 migration is required.

Initialization is a single storage read per in-memory instance. The previous start timestamp is
captured before it is replaced, so the instance-start log can report the gap. The current start
timestamp is persisted once during initialization (coalesced with any pending metadata write), so
the next instance always has a prior-start value. A storage failure must be logged and must not make
D1 hydration appear successful.

### 3.1 Thinning marker (#20)

`alarm()` calls the shared initialization path before maintenance. If `now - lastThinnedAt` is
less than `CONFIG.pruneIntervalMs`, no thinning query runs. Otherwise it calls `thinPositions()`;
only after the promise resolves successfully does it set and persist `lastThinnedAt = now`, even if
zero rows were deleted. A rejected thinning call leaves the previous timestamp intact so the next
alarm can retry.

### 3.2 Write and read meters (#21/#23)

`WriteMeter` gains serializable snapshot/restore helpers but remains a pure synchronous counter.
TrackerDO restores the meter once during initialization. After a D1 result is observed, TrackerDO
records both rows written and rows read for the current UTC day.

Metadata persistence is bounded:

- persist on the first usage change after `CONFIG.usageMetadataPersistIntervalMs`;
- persist immediately when the write budget becomes paused or the UTC day rolls;
- coalesce concurrent persistence calls so at most one storage write is in flight.

This deliberately leaves a small non-atomic window between a D1 batch and its metadata write. The
soft budget and the immediate budget-boundary flush make the window bounded and visible; the README
documents the trade-off. `status()` reports the write meter plus a `rowsReadToday` value and an
explicit `scope: "TrackerDO"` field.

## 4. Hydration and lifecycle (#22/#23)

Hydration has two layers:

1. `initializeRuntimeMetadata()` loads the single Durable Object record once, restores counters,
   stages the instance-start metadata, and prepares the maintenance timestamps; status-only and
   failed-hydration paths emit a fallback record, while successful hydration emits the completion
   record with loaded collection sizes.
2. `hydrate()` coalesces concurrent callers through a stored promise. It loads recent vessel rows
   and open assessments into locals, then applies both collections only after both queries succeed.
   Only then does it set `hydrated = true`.

On any failure, the promise is cleared, `hydrated` remains false, and exactly one TrackerDO log
line for that attempt uses the prefix `tracker: hydration-failed`. The next `/ensure`, read route,
or alarm retries. An alarm that cannot hydrate reschedules itself and skips maintenance for that
tick rather than operating on empty state.

The test-only reset helper clears metadata and in-memory state for ordinary tests. A separate fresh-
instance seam resets only in-memory state so tests can verify storage survives a restart.

Workers Logs are enabled and persisted in `wrangler.jsonc`. Startup records use the prefix
`tracker: instance-start` and include `sincePreviousStartMs`, a `hydrationComplete` flag,
vessel-state size, tracked-vessel size, and the reference-map sizes. A status-only request or a
failed first hydration emits a fallback record while retaining the pending start metadata; a later
successful hydration emits the size-rich completion record. These prefixes make debug cleanup a
one-grep operation.

## 5. Thinning query (#19)

For each retention tier, delete a row `p` only when an earlier row `p2` exists for the same vessel,
inside the same tier bounds, and in the same integer time bucket:

```sql
DELETE FROM positions AS p
WHERE p.ts >= ?1 AND p.ts < ?2
  AND EXISTS (
    SELECT 1 FROM positions AS p2
    WHERE p2.mmsi = p.mmsi
      AND p2.ts >= ?1 AND p2.ts < p.ts
      AND CAST(p2.ts / ?3 AS INTEGER) = CAST(p.ts / ?3 AS INTEGER)
  )
```

The inner lower bound is required when a bucket straddles the tier boundary: the first point in the
tier must survive even if an older point in the same absolute bucket exists. The `(mmsi, ts)`
WITHOUT ROWID primary key supplies the per-row seek; no index changes are allowed.

The existing numeric rows-written return contract is preserved. Tests add a multi-vessel,
multi-bucket dataset, sum `meta.rows_read` from one thinning batch, require a non-zero metric and a
small constant multiple of the table size, and separately pin the lower-bound case. Existing
earliest-point, vessel-independence, raw-window, and deletion tests remain unchanged.

## 6. Error handling and compatibility

- D1 hydration, thinning, and metadata failures are logged with context and retried on the next
  eligible alarm/request; no failure marks the object hydrated or advances the thinning marker.
- A failed flush keeps the existing bounded pending queues and does not persist a usage snapshot for
  the failed batch.
- Existing API response shapes remain compatible. `/api/health` gains additive fields only.
- No migration is needed. The change is safe to deploy before the production investigation, but
  post-deploy verification must inspect Workers Logs and D1 insights.

## 7. Verification and follow-up

Local verification consists of focused red-green tests for each behavior, `npx tsc --noEmit`, the
web build, and the full Vitest suite. The full suite can emit transient workerd/network noise in
this environment, so failures are rerun by file and reported with their evidence.

After deployment, verify:

1. `tracker: instance-start` lines contain restart gaps and collection sizes.
2. `/api/health` shows a stable day/count across a forced DO restart and a TrackerDO-scoped read
   meter.
3. D1 insights show thinning statements below the expected read ceiling.
4. Collect the 48-hour evidence required by #24 before deciding whether #25 should be implemented
   or closed as not needed.

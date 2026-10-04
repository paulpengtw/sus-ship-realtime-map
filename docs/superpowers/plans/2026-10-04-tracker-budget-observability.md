# Tracker Lifecycle, Thinning, and Observability Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Implement the in-repository portions of issues #19–#23: linear-cost position thinning, restart-safe TrackerDO maintenance and write metering, retryable hydration, and restart observability.

**Architecture:** Keep D1 query logic in `src/db.ts`, pure write-meter serialization in `src/write-meter.ts`, and all Durable Object storage/lifecycle orchestration in `src/do/tracker.ts`. One versioned Durable Object metadata record carries the thinning marker, persisted counters, and previous-start timestamp; D1 metadata observers feed a TrackerDO-scoped usage report without adding hot-path D1 queries.

**Tech Stack:** TypeScript, Cloudflare Workers/ Durable Objects, D1, Vitest with `@cloudflare/vitest-pool-workers`, Wrangler, Vite.

**Spec:** `docs/superpowers/specs/2026-10-04-tracker-budget-observability-design.md`

## Global Constraints

- Preserve the existing `WriteMeter` synchronous decision API: `record`, `usedToday`, `optionalAllowed`, `status`.
- Do not add a secondary index to `positions` or create another always-on Durable Object.
- Do not add D1 queries to the 15-second hot read path; the one-per-instance Durable Object metadata read is the only new storage read on status/hydration initialization.
- Preserve the numeric `thinPositions()` rows-written return value and all existing retention semantics.
- Health usage is explicitly TrackerDO-scoped; do not claim account-wide Cloudflare analytics from request-local D1 metadata.
- Set `CONFIG.usageMetadataPersistIntervalMs` to `5 * 60 * 1000` (five minutes); persist immediately on a UTC-day roll, budget pause, successful thinning run, and instance-start timestamp.
- Every production behavior change follows red-green-refactor: write a failing behavior test, run it and observe the intended failure, implement the minimum code, then run the focused and full suites.

## Review Focus

- A tier bucket that straddles the lower retention bound must keep its first in-tier point — Task 1 regression test.
- A fresh instance must not thin again within 24 hours, but must retry and persist after a failed or zero-delete run — Task 3 restart/maintenance tests.
- A D1 hydration failure after one query succeeds must leave no partial state and must be retried exactly once on the next call — Task 3 hydration tests.
- A write-meter snapshot from the same UTC day must pause optional writes after a fresh instance, while a new UTC day resets usage — Task 2 pure tests and Task 3 integration test.
- Health/status initialization and instance-start logging must not issue D1 queries or emit duplicate startup records under concurrent callers — Task 4 tests.

---

### Task 1: Make tiered thinning linear in table size

**Files:**
- Modify: `src/db.ts:92-113`
- Test: `test/thinning.test.ts`
- Modify: `docs/superpowers/specs/2026-09-05-d1-free-tier-write-budget-design.md` (update the thinning decision/cost note)
- Modify: `docs/superpowers/plans/2026-07-05-historical-trajectories.md` (replace the stale `NOT IN` implementation note if present)

**Interfaces:**
- Consumes: `thinPositions(db: D1Database, now: number, tiers: readonly RetentionTier[]): Promise<number>` and the existing `(mmsi, ts)` `WITHOUT ROWID` primary key.
- Produces: the same `Promise<number>` rows-written contract and the same retained/deleted rows for every tier.

- [ ] **Step 1: Write the failing regression tests.**

  Add a multi-vessel, multi-bucket fixture spanning both retention tiers. Wrap only the test
  database's `batch()` method to sum each result's `meta.rows_read`, assert the metric is positive,
  and assert it stays below `10 * seededRowCount`. Add a separate lower-bound-straddling case with
  one point before the tier and two points inside the tier; assert the first in-tier point remains.

- [ ] **Step 2: Run the thinning tests to verify the regression fails.**

  Run `npx vitest run test/thinning.test.ts --reporter=verbose`.

  Expected: the retained-row tests continue to pass, while the new read-cost assertion fails against
  the materialized row-value `NOT IN` query (or the boundary test exposes an incorrect query rewrite).

- [ ] **Step 3: Replace the tier delete query.**

  In `thinPositions`, alias the outer row as `p` and delete it only when a correlated `EXISTS`
  subquery finds an earlier `p2` with the same `mmsi`, `p2.ts >= tierLowerBound`, `p2.ts < p.ts`,
  and equal integer `CAST(ts / bucketMs AS INTEGER)` values. Keep the outer tier bounds and the
  final oldest-row delete unchanged. Continue summing `meta.rows_written` from the batch.

- [ ] **Step 4: Run focused and existing thinning tests.**

  Run `npx vitest run test/thinning.test.ts --reporter=verbose`.

  Expected: all behavior and read-cost tests pass, including raw-window preservation, per-vessel
  independence, both tier bucket sizes, >180-day deletion, empty tiers, and the boundary case.

- [ ] **Step 5: Update the stale design/plan notes and commit.**

  State that correlated primary-key existence checks are intentional and no `positions` index is to
  be added. Run `git diff --check`, then commit:

  ```bash
  git add src/db.ts test/thinning.test.ts docs/superpowers/specs/2026-09-05-d1-free-tier-write-budget-design.md docs/superpowers/plans/2026-07-05-historical-trajectories.md
  git commit -m "fix(db): make position thinning linear"
  ```

### Task 2: Add serializable write-meter state and usage primitives

**Files:**
- Modify: `src/write-meter.ts`
- Create: `src/d1-usage.ts`
- Test: `test/write-meter.test.ts`
- Test: `test/d1-usage.test.ts`

**Interfaces:**
- Produces from `src/write-meter.ts`:
  - `export interface WriteMeterSnapshot { day: string; used: number }`
  - `snapshot(): WriteMeterSnapshot`
  - `restore(snapshot: WriteMeterSnapshot | null | undefined, now: number): void`
- Produces from `src/d1-usage.ts`:
  - `export type D1MetaLike = { rows_read?: number; rows_written?: number }`
  - `export type D1MetaObserver = (meta: D1MetaLike | undefined) => void`
  - `export interface D1UsageSnapshot { day: string; rowsRead: number }`
  - `export function utcUsageDay(now: number): string`
  - `export function addRowsRead(snapshot: D1UsageSnapshot, rowsRead: number, now: number): D1UsageSnapshot`
  - `export function readRows(meta: { rows_read?: number } | undefined): number`
- Consumes: the existing UTC-day rollover behavior and Cloudflare `D1Meta.rows_read` field.

- [ ] **Step 1: Write failing pure tests.**

  In `test/write-meter.test.ts`, assert a same-day snapshot/restore round trip preserves the paused
  state, a prior-day snapshot restores as zero for the requested day, and negative/absent snapshots
  are harmless. In `test/d1-usage.test.ts`, assert non-negative row extraction and UTC-day rollover
  of the read counter.

- [ ] **Step 2: Run the focused tests to verify they fail.**

  Run `npx vitest run test/write-meter.test.ts test/d1-usage.test.ts --reporter=verbose`.

  Expected: the new snapshot/restore and usage-module assertions fail because the interfaces do not
  exist yet; all pre-existing WriteMeter tests should remain green.

- [ ] **Step 3: Implement the minimal pure helpers.**

  Add `snapshot()` and `restore()` without changing the synchronous decision methods. Restore only a
  valid same-day non-negative count; otherwise initialize the meter at zero for `now`. Implement the
  read-day helper and metadata observer types as a separate pure module so `src/db.ts` can accept an
  optional `D1MetaObserver` on `flushWrites`, `loadRecentVesselStates`, `loadOpenAssessments`, and
  `thinPositions` without changing their existing return contracts.

- [ ] **Step 4: Run the focused tests and type-check.**

  Run `npx vitest run test/write-meter.test.ts test/d1-usage.test.ts --reporter=verbose` and
  `npx tsc --noEmit`.

  Expected: all focused tests pass and TypeScript exits 0.

- [ ] **Step 5: Commit.**

  ```bash
  git add src/write-meter.ts src/d1-usage.ts test/write-meter.test.ts test/d1-usage.test.ts
  git commit -m "feat: serialize tracker usage meters"
  ```

### Task 3: Make TrackerDO hydration and maintenance restart-safe

**Files:**
- Modify: `src/do/tracker.ts`
- Modify: `src/config.ts`
- Modify: `test/helpers/tracker.ts`
- Modify: `test/tracker-do.test.ts`
- Create: `test/tracker-runtime.test.ts`

**Interfaces:**
- Consumes: Task 1's `thinPositions`, Task 2's `WriteMeterSnapshot` and D1 read helpers, existing
  `loadRecentVesselStates`, `loadOpenAssessments`, `flushWrites`, and `DurableObjectState.storage`.
- Produces in `TrackerDO`:
  - a private versioned runtime metadata record containing `lastThinnedAt`, `lastStartedAt`,
    `meterDay`, `meterUsed`, `rowsReadDay`, and `rowsRead`;
  - `private initializeRuntimeMetadata(): Promise<void>` (one storage read per in-memory instance);
  - `private hydrate(): Promise<void>` backed by a coalesced in-flight promise;
  - `resetForTests(): Promise<void>` that clears both in-memory and test metadata;
  - `restartForTests(): void` that clears only in-memory state so storage survives the simulated restart;
  - `status(now?: number)` with additive `writes.rowsReadToday` and `writes.scope = "TrackerDO"` fields.

- [ ] **Step 1: Write failing runtime tests.**

  Add tests that:

  1. persist a last-thinned timestamp, simulate a fresh instance via `restartForTests`, and assert an
     alarm inside `CONFIG.pruneIntervalMs` does not issue a thinning batch;
  2. run thinning with no deletions, simulate restart, and assert the timestamp still suppresses a
     second run;
  3. make hydration fail once after a staged D1 load, assert `hydrated` remains false and no partial
     vessel/assessment state appears, then make the next call succeed and assert a third call performs
     no additional loads;
  4. flush enough D1 writes to cross the budget, simulate restart, and assert optional writes remain
     paused; advance to the next UTC day and assert the meter starts fresh;
  5. call two startup/read paths concurrently and assert only one metadata read and one pair of D1
     hydration reads occur.

  Use `runInDurableObject` with the same Durable Object state for restart tests. Keep ordinary
  `seedTracker()` tests isolated by awaiting the new async `resetForTests()`.

- [ ] **Step 2: Run the new runtime tests to verify they fail.**

  Run `npx vitest run test/tracker-runtime.test.ts test/tracker-do.test.ts --reporter=verbose`.

  Expected: restart-safe thinning, hydration retry, and persisted-budget assertions fail against the
  current in-memory `lastPruneAt`, meter, and eager `hydrated = true` behavior.

- [ ] **Step 3: Add the runtime metadata initialization path.**

  Load the versioned record once, restore the write/read day counters, capture the prior start time,
  log one `tracker: instance-start` record with the restart gap and collection sizes, and immediately
  persist the current start timestamp. Treat storage failures as initialization failures; do not
  continue as a successfully hydrated object.

- [ ] **Step 4: Coalesce and harden hydration.**

  Store an in-flight hydration promise. Stage both D1 result arrays before mutating
  `tracker.states`/reference maps, set `hydrated = true` only after both loads succeed, clear the
  promise and log one `tracker: hydration-failed` line on rejection. Make `alarm()` initialize and
  hydrate before ticking; on failure, reschedule the alarm and skip maintenance for that tick.

- [ ] **Step 5: Persist thinning and usage metadata.**

  Gate thinning on the restored marker, persist `lastThinnedAt` only after a successful call, and
  leave it unchanged on failure. Observe `rows_read` and `rows_written` from loader, flush, and
  thinning D1 results by passing the optional `D1MetaObserver` through each `src/db.ts` helper.
  Persist usage changes on the configured coarse interval, immediately at a UTC-day roll or when
  optional writes become paused, and coalesce overlapping storage writes. Keep failed flushes out of
  the persisted usage count.

- [ ] **Step 6: Run focused tests, type-check, and commit.**

  Run `npx vitest run test/tracker-runtime.test.ts test/tracker-do.test.ts test/db.test.ts test/thinning.test.ts --reporter=verbose` and `npx tsc --noEmit`.

  Expected: all runtime/persistence tests and existing write-policy/DB/thinning tests pass, with no
  duplicate hydration queries.

  ```bash
  git add src/do/tracker.ts src/config.ts test/helpers/tracker.ts test/tracker-do.test.ts test/tracker-runtime.test.ts
  git commit -m "fix(tracker): persist lifecycle state and retry hydration"
  ```

### Task 4: Enable observability and document the operational contract

**Files:**
- Modify: `wrangler.jsonc`
- Modify: `src/worker.ts`
- Modify: `test/api-health.test.ts`
- Modify: `test/tracker-runtime.test.ts`
- Create: `test/observability-config.test.ts`
- Modify: `README.md`
- Modify: `docs/superpowers/specs/2026-09-05-d1-free-tier-write-budget-design.md`
- Modify: `docs/superpowers/plans/2026-09-05-d1-free-tier-write-budget.md`
- Create: `docs/research/2026-10-04-d1-rows-read.md`

**Interfaces:**
- Consumes: Task 3's async metadata initialization and additive `status().writes` fields.
- Produces: `wrangler.jsonc` persisted observability settings; `/api/health` that awaits the DO
  status initialization and exposes the additive TrackerDO-scoped usage fields; a research note that
  records the production-only evidence checklist and explicitly does not claim #24 complete.

- [ ] **Step 1: Write failing health/config/documentation tests.**

  Assert `/api/health` includes `writes.rowsReadToday` and `writes.scope === "TrackerDO"` after a
  fresh status call, and that concurrent health/status calls do not trigger D1 hydration. In
  `test/observability-config.test.ts`, parse `wrangler.jsonc` and assert `observability.enabled`,
  `observability.logs.enabled`, and `observability.logs.persist` are true.

- [ ] **Step 2: Run the focused tests to verify the new assertions fail.**

  Run `npx vitest run test/api-health.test.ts test/tracker-runtime.test.ts --reporter=verbose`.

  Expected: the new fields/config assertions fail against the current status route and Wrangler
  configuration.

- [ ] **Step 3: Enable persisted Workers Logs and update health.**

  Add the Wrangler `observability.enabled` and `observability.logs.enabled/persist` settings. Make
  `/status` await only runtime metadata initialization (not a new D1 query) before serializing
  status. Preserve non-OK response draining and existing health fields.

- [ ] **Step 4: Write the operational/research documentation.**

  Update README and the prior budget design/plan to describe restart-safe meter/thinning metadata,
  the bounded persistence window, and the TrackerDO-only rows-read scope. Create
  `docs/research/2026-10-04-d1-rows-read.md` with the exact 48-hour log/GraphQL/account-plan
  evidence still required for #24, the code-level thinning hypothesis, and an explicit “not yet
  determined” status. Do not fabricate production numbers.

- [ ] **Step 5: Run focused verification and commit.**

  Run `npx vitest run test/api-health.test.ts test/tracker-runtime.test.ts --reporter=verbose`,
  `npx tsc --noEmit`, and `npm run build:web`.

  Expected: all commands exit 0; health fields are additive; the build produces `web/dist`.

  ```bash
  git add wrangler.jsonc src/worker.ts test/api-health.test.ts test/tracker-runtime.test.ts README.md docs/superpowers/specs/2026-09-05-d1-free-tier-write-budget-design.md docs/superpowers/plans/2026-09-05-d1-free-tier-write-budget.md docs/research/2026-10-04-d1-rows-read.md
  git commit -m "feat: expose tracker restart and usage observability"
  ```

### Task 5: Whole-branch verification and handoff

**Files:**
- No planned production-code changes; inspect the complete branch diff and generated artifacts.

**Interfaces:**
- Consumes: Tasks 1–4 commits and the approved design spec.
- Produces: fresh evidence for the full test suite, type-check, web build, and a handoff that
  distinguishes locally verified work from production-only #24/#25/#3/#5 status.

- [ ] **Step 1: Review the complete diff against the spec.**

  Check every acceptance criterion for #19–#23, inspect `git diff --check`, and confirm no migration,
  secondary index, extra DO, or hot-path D1 query was introduced.

- [ ] **Step 2: Run the full verification commands.**

  Run `npm test`, `npx tsc --noEmit`, and `npm run build:web` from a clean working tree. If the full
  Workers suite shows a transient workerd/network timeout, rerun the named failing files serially
  and report both outputs rather than suppressing the failure.

- [ ] **Step 3: Request a whole-branch code review.**

  Use the code-reviewer subagent with the approved spec and this plan, then fix any Critical or
  Important findings and rerun the affected tests.

- [ ] **Step 4: Handoff production follow-up without claiming it locally.**

  Report the exact commands for post-deploy Workers Logs/D1 insights verification. State that #24
  remains open pending account evidence and #25 remains gated; state that #3/#5 have remote deployment
  evidence but were not closed through this coding session.

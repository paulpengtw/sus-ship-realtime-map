# src/

The Cloudflare Worker: `worker.ts` holds the `/api/*` routes with their D1 queries and the cron jobs, `pipeline.ts` the detection without I/O, `db.ts` what the tracker reads from and writes to D1, `config.ts` every threshold.

- Never add a D1 query per poll or per flush: the free tier has a daily limit. Hot reads come from the memory of `do/tracker.ts`. Read `MEMORY.md` before you touch a query.
- Put a new threshold in `config.ts`, not beside its use.
- To check a change: `npx tsc --noEmit`, and `npx vitest run test/NAME.test.ts` for the tests of the file.

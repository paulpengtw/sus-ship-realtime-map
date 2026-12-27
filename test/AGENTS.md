# test/

Vitest in the Workers runtime, with a local D1 that gets every file of `migrations/`. The `web-*.test.ts` files test `web/src/`.

- In a new clone run `npm run build:web` first: `wrangler.jsonc` names `web/dist/`. One file: `npx vitest run test/NAME.test.ts`.
- All files at once take about 4 GB; `bash scripts/ci.sh --fast --checks unit` runs them in groups.
- Name a test `*.test.ts`. Use no real token and no live service, leave no `it.only`, and never loosen a test to get a pass.
- `fixtures/capture.ndjson` is the recorded input of the replay tests: a changed line changes what they expect.

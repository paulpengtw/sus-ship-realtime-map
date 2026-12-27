# scripts/

The CI, and two tools of the app that are started by hand.

- `ci.sh` is the one entry of the CI. `ci.sh`, `ci_engine.py`, `ci-secrets.sh`, `ci-push-secrets.sh` and `ci_vitest.mjs` are shared with other repos: change them at their source, then copy them here. `ci-setup.sh` pins the tools.
- `replay.ts` runs a recorded AIS capture through the detectors: `npm run replay -- test/fixtures/capture.ndjson`. `materialize-candidates.ts` makes candidates for labeling through a running Worker: see "Labeling" in `README.md`, and give it a local `--origin`.
- To check a change: `npx tsc --noEmit` for the `.ts` files, `bash scripts/ci.sh --fast` for the CI.

The owner's rules, word for word:

- 2026-12-13: "CI 不要全部重新跑，很蠢; 都要有 staging, let's make the full-project-run CI limited to main branch only"
- 2026-12-14: "the full CI only preserve to go to main, all the other CI will only limit to Tiered CI and incremental path-based CI, think about fast CI, medium CI; full CI only for push to main"

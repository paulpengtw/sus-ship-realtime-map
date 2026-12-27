# .bot-ci/

The settings of the CI: `checks.json` (what each check runs and reads), `contract.json` (time limits), `e2e-map.json` (empty: there is no e2e check). The section "The checks" of the root `AGENTS.md` explains them.

- After an edit, run `bash scripts/ci.sh --fast --list`, then the tier itself.
- Keep `inputs` too wide rather than too narrow: a change to a file that no check lists is skipped as unchanged.
- Never raise a limit or drop a check to get a pass.

The owner's rules, word for word:

- 2026-12-13: "CI 不要全部重新跑，很蠢; 都要有 staging, let's make the full-project-run CI limited to main branch only"
- 2026-12-14: "the full CI only preserve to go to main, all the other CI will only limit to Tiered CI and incremental path-based CI, think about fast CI, medium CI; full CI only for push to main"

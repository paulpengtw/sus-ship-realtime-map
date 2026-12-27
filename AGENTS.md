# AGENTS.md

`README.md` says what the app is and how it is deployed. `MEMORY.md` holds the lasting facts about D1, the write budget and the deployments. Read both before you change `src/` or `migrations/`. This file holds the rules for CI and releases.

Every folder with files that people or agents edit has its own `AGENTS.md`, and a `CLAUDE.md` that only imports it. `web/public/` has none, because all of it goes to the live site: its rules are in `web/AGENTS.md`.

## Branches and releases

- Work goes to a branch, and from there by pull request into `staging`. `main` gets its work only from a release: a pull request from `staging` into `main`.
- **A release to `main` needs a green full run first**, on `staging`'s head: `bash scripts/ci.sh --ask --full --report`. Then `gh pr create --base main --head staging`, merged on GitHub.
- A merge deploys nothing. The live Worker is deployed by hand: a person starts `.github/workflows/deploy.yml` on `main`. The CI never deploys and never applies a migration, and it needs no token.
- Add no test to `deploy.yml`, and no GitHub Actions workflow for the CI.

## CI

The owner's rules, word for word:

- 2026-12-13: "CI 不要全部重新跑，很蠢; 都要有 staging, let's make the full-project-run CI limited to main branch only"
- 2026-12-14: "the full CI only preserve to go to main, all the other CI will only limit to Tiered CI and incremental path-based CI, think about fast CI, medium CI; full CI only for push to main"

`scripts/ci.sh` is the one entry (`--help` has the usage). Turn the pre-push hook on once per clone:

    git config core.hooksPath .githooks

| Tier | Command | When |
|---|---|---|
| fast | `bash scripts/ci.sh --ask --fast` | every push; the pre-push hook asks for it |
| medium | `bash scripts/ci.sh --ask --medium` | before a pull request merges into `staging` |
| full | `bash scripts/ci.sh --ask --full` | before a release into `main`, on `staging`'s head |

- Commit first: `--ask` sends the committed HEAD to the CI queue, which is the gate. The queue may answer that the tier runs in your tree, so change no file until it ends. Without `--ask` the tier runs here at once, which is only a local check.
- `--report` with `--ask` posts the commit status: `local-ci/fast`, `local-ci/medium`, or `local-ci/run-all` for full. Never post one by hand.
- The hook first scans every commit of the push for secrets. A secret that a later commit took out is refused too: take it out of the branch's history. The hook refuses a direct push to `main`. A push to `staging` needs a green `local-ci/medium` or a docs-only change. Never push with `--no-verify`.
- A change is docs-only when this prints nothing: `git -c core.quotePath=false diff --no-renames --name-only origin/staging...HEAD | awk '/^(src|web|test|scripts|data|migrations)\// || !/\.md$/'`. The `not_docs=` line of `.githooks/pre-push` has the same filter: change the two together.
- A check whose inputs have not changed since its last pass is skipped. `--list` shows what would run, and why.
- Never skip or loosen a test, a check or a timeout to get a pass.

## The checks

Every check is in the fast tier. The repo has no e2e check, so medium and full run the same ones.

| Check | What it runs |
|---|---|
| `secrets` | the secret scan of every file |
| `typecheck` | `tsc --noEmit`: `src/`, `test/`, `scripts/` |
| `typecheck-web` | `tsc` on `web/src/`, which `tsconfig.json` leaves out; its compiler options stand in the command |
| `unit` | all Vitest tests, in the Workers runtime with a local D1 that gets every migration |
| `build` | `vite build web`, into a temporary folder |
| `worker` | `wrangler deploy --dry-run`: bundles the Worker and reads `wrangler.jsonc`; it needs no account |

Not covered: the live Worker, the production D1 and its pending migrations, the AIS and Global Fishing Watch services, the pages in a browser, and `npm audit`, which needs the network.

- `.bot-ci/checks.json`: what each check runs and its input files. `.bot-ci/contract.json`: the time limits. The names in the two must match. `.bot-ci/e2e-map.json` is empty.
- When a check starts to read a file that its `inputs` do not match, such as an `.npmrc`, add it there. Otherwise a change to that file is skipped as unchanged.
- A time limit is at least 1.5 times the median measured time, and at least 60 seconds. `unit` has a second limit in its command, 100 seconds for each group of test files, so that the wrapper can still say what failed.
- `unit` runs the test files in groups of 16, one group after another. The Workers pool starts one process per file, all at once, and has no setting for fewer. All files together take about 4 GB, a group about 1.4 GB, in the same time. A plain `npm test` still takes the 4 GB.
- `unit` starts `scripts/ci_vitest.mjs` from a copy in a temporary `node_modules/` folder. The Workers pool makes Vite rewrite `process.env` to `{}` in a file it loads from the repo, and the wrapper is also a Vitest reporter that reads `process.env`. Vite leaves a file under `node_modules/` alone.
- `unit` and `worker` make an empty `web/dist/` when there is none: `wrangler.jsonc` names that folder. For a plain `npm test` in a new clone, run `npm run build:web` first.
- A failed test file runs once more, alone. A test that passes there is green and named as flaky.
- `scripts/ci-setup.sh` pins the tools. Its Node has the major version of `deploy.yml`: change the two together.

These files are shared with other repos, so change them at their source and copy them here: `scripts/ci_engine.py`, `scripts/ci-secrets.sh`, `scripts/ci-push-secrets.sh`, `scripts/ci_vitest.mjs` and `.colab-ci/`. `scripts/ci.sh` differs only in its comment on the tiers, and `.githooks/pre-push` only in its `not_docs=` line.

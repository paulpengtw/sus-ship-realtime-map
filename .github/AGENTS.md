# .github/

One workflow and no CI: `workflows/deploy.yml` deploys the live Worker, and a person starts it by hand on `main`.

- Never start it to try something out: it acts on production. With `apply_migrations` it also changes the production database.
- Add no test and no other workflow for the CI. The checks run through `scripts/ci.sh`.
- No check runs a workflow, so read a change twice. Its Node version and that of `scripts/ci-setup.sh` move together.

The owner's rules, word for word:

- 2026-12-13: "CI 不要全部重新跑，很蠢; 都要有 staging, let's make the full-project-run CI limited to main branch only"
- 2026-12-14: "the full CI only preserve to go to main, all the other CI will only limit to Tiered CI and incremental path-based CI, think about fast CI, medium CI; full CI only for push to main"

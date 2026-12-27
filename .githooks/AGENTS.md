# .githooks/

`pre-push` scans the pushed commits for secrets, then asks for the fast tier. The section "CI" of the root `AGENTS.md` says what it refuses.

- Only the `not_docs=` line belongs to this repo; the root `AGENTS.md` has the same filter, so change the two together. Everything else is shared: change it at its source, then copy it here.
- To check a change: `bash -n .githooks/pre-push`, then push a feature branch.
- Never push with `--no-verify`.

The owner's rules, word for word:

- 2026-12-13: "CI 不要全部重新跑，很蠢; 都要有 staging, let's make the full-project-run CI limited to main branch only"
- 2026-12-14: "the full CI only preserve to go to main, all the other CI will only limit to Tiered CI and incremental path-based CI, think about fast CI, medium CI; full CI only for push to main"

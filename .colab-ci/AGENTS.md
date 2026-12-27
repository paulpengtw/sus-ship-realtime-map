# .colab-ci/

One short wrapper per tier. The CI queue unpacks the commit on a Colab machine, without `.git`, and runs `fast.sh`, `medium.sh` or `full.sh`.

- Shared with other repos: change a wrapper at its source, then copy it here. Logic belongs in `scripts/ci.sh`.
- To check a change: `bash -n .colab-ci/*.sh`, then `bash scripts/ci.sh --ask --fast` on the commit.

The owner's rules, word for word:

- 2026-12-13: "CI 不要全部重新跑，很蠢; 都要有 staging, let's make the full-project-run CI limited to main branch only"
- 2026-12-14: "the full CI only preserve to go to main, all the other CI will only limit to Tiered CI and incremental path-based CI, think about fast CI, medium CI; full CI only for push to main"

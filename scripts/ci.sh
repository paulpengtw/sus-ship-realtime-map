#!/usr/bin/env bash
# scripts/ci.sh: the one CI entry of this repo. The pre-push hook, the Colab jobs (.colab-ci/) and people all call it.
#
# Usage:
#   bash scripts/ci.sh --fast   [options]   every push: secrets, types of the Worker and the web app, unit tests, web build, Worker bundle
#   bash scripts/ci.sh --medium [options]   merge gate into staging: the same checks; this repo has no e2e check
#   bash scripts/ci.sh --full   [options]   release into main, on staging's head: every check
#   bash scripts/ci.sh -h | --help
#
# Options:
#   --ask            send the tier to the CI queue (colab-ci) for the committed HEAD, instead of running it here
#   --list           print what the tier would run or skip, and why; run nothing
#   --report         with --ask: post the queue's result on the tested commit as local-ci/fast, local-ci/medium or, for
#                    full, local-ci/run-all. Not with --checks or --base; posts nothing if HEAD or the tree changed.
#                    Refused beside an ignored file that a build can read (.env.local), for medium with no changed path, and
#                    when medium's base, or the head that full tests, is not where GitHub has that branch: git fetch origin
#   --checks "A B"   run only these checks of the tier (the queue passes this list to Colab)
#   --base REF       the ref the changed paths are compared with (default: base in .bot-ci/checks.json)
#
# A check whose declared inputs have not changed since its last pass is skipped. CI_JOBS sets how many checks run at
# once (default: half the CPUs, 2 to 4). Ctrl-C ends the run and its children. Exit status: 0 all passed or skipped,
# 1 a check failed or a status was not posted, 2 usage or setup error, 4 the tree changed before
# a queued run began, 5 or 6 the queue's superseded or refused, 128 and up stopped by that signal.
#
# What each check runs and reads: .bot-ci/checks.json. Timeouts: .bot-ci/contract.json. Paths to e2e checks:
# .bot-ci/e2e-map.json. The engine, scripts/ci_engine.py, holds nothing that is specific to this repo.
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
case " $* " in
  *" -h "* | *" --help "*) sed -n '2,/^set /{/^set /d;s/^# \{0,1\}//;p}' scripts/ci.sh; exit 0 ;;
esac
. scripts/ci-setup.sh   # sourced: only puts the pinned tools on PATH
exec python3 -I scripts/ci_engine.py "$@"   # -I: no module of the caller's PYTHONPATH in the engine

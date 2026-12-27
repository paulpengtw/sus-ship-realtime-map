#!/usr/bin/env bash
# .colab-ci/medium.sh: the medium job on Colab, asked for with `bash scripts/ci.sh --ask --medium`. The queue unpacks the commit
# (no .git) and runs this as root; COLAB_CI_CHECKS, when set, lists the checks the request named.
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." || exit 2
exec bash scripts/ci.sh --medium ${COLAB_CI_CHECKS:+--checks "$COLAB_CI_CHECKS"} </dev/null

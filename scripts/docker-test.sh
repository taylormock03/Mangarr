#!/usr/bin/env sh
# Runs the test suite inside the image's Python (3.12), which differs from the local virtualenv's.
#
# Usage: scripts/docker-test.sh [extra pytest arguments]
#   scripts/docker-test.sh tests/test_config.py -x
#
# The tests are passed as their own build context because .dockerignore keeps them out of the
# runtime image. Needs Docker with BuildKit (the default since Docker 23).
set -eu

IMAGE="${IMAGE:-mangarr:test}"

cd "$(dirname "$0")/.."

docker build --target test --build-context tests=tests --tag "$IMAGE" .
exec docker run --rm "$IMAGE" python -m pytest "$@"

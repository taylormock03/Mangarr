#!/usr/bin/env sh
# Builds the Mangarr image for linux/amd64 and linux/arm64.
#
# Usage: scripts/docker-build.sh [extra docker buildx build arguments]
#   IMAGE=registry.example/mangarr:1.0 scripts/docker-build.sh --push
#
# A multi-platform result cannot be loaded into the local image store, so pass
# --push or an --output option to keep it. Building the non-native platform
# needs QEMU binfmt handlers (docker run --privileged --rm tonistiigi/binfmt --install all).
set -eu

IMAGE="${IMAGE:-mangarr:latest}"
PLATFORMS="${PLATFORMS:-linux/amd64,linux/arm64}"
BUILDER="${BUILDER:-mangarr-builder}"

cd "$(dirname "$0")/.."

# The default docker driver cannot build for several platforms at once.
if ! docker buildx inspect "$BUILDER" >/dev/null 2>&1; then
    docker buildx create --name "$BUILDER" --driver docker-container >/dev/null
fi

exec docker buildx build \
    --builder "$BUILDER" \
    --platform "$PLATFORMS" \
    --tag "$IMAGE" \
    "$@" \
    .

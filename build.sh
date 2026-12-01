#!/bin/sh
# Builds cyble2mqtt for amd64 and arm64 (Raspberry Pi 4/5, 64-bit OS), after running the tests on both.
#   ./build.sh                 -> local images cyble2mqtt:<version>-amd64 and cyble2mqtt:<version>-arm64
#   ./build.sh --push <repo>   -> one multi-architecture image pushed to <repo>:<version> (e.g. ghcr.io/you/cyble2mqtt)
# On an x86 machine, building for arm64 needs QEMU emulation registered once:
#   docker run --privileged --rm tonistiigi/binfmt --install arm64
set -eu
cd "$(dirname "$0")"
VERSION=$(sed -n 's/^VERSION = "\(.*\)"/\1/p' cyble2mqtt.py)
PLATFORMS=linux/amd64,linux/arm64
docker buildx inspect cyble2mqtt-builder >/dev/null 2>&1 || docker buildx create --name cyble2mqtt-builder >/dev/null
B="docker buildx build --builder cyble2mqtt-builder"

echo "== all tests, amd64"
$B --platform linux/amd64 --target test .
# under QEMU the LoRa demodulation takes ~1000 s per test: quick tests only, unless FULL_ARM64=1
echo "== tests, arm64"
$B --platform linux/arm64 --target test --build-arg "FULL_TESTS=${FULL_ARM64:-0}" .

if [ "${1:-}" = "--push" ]; then
    $B --platform "$PLATFORMS" -t "$2:$VERSION" -t "$2:latest" --push .
else
    for p in amd64 arm64; do
        $B --platform "linux/$p" -t "cyble2mqtt:$VERSION-$p" --load .
    done
fi

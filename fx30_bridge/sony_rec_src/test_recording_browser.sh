#!/bin/bash
# SDK boundary mocks only: this executable never initializes a real camera.
set -euo pipefail
SOURCE_DIR="$(cd "$(dirname "$0")" && pwd)"
BRIDGE_DIR="$(cd "$SOURCE_DIR/.." && pwd)"
TEST_BINARY="$(mktemp -t studioos-recording-browser-test)"
trap 'rm -f "$TEST_BINARY"' EXIT
clang++ -std=c++17 -I "$SOURCE_DIR" \
  "$SOURCE_DIR/test_recording_browser.cpp" \
  -L "$BRIDGE_DIR" -lCr_Core -Wl,-rpath,"$BRIDGE_DIR" \
  -o "$TEST_BINARY"
"$TEST_BINARY"

#!/bin/bash
# Staging only. Legacy ref-only invocations must never displace an installation.
set -euo pipefail
if [[ $# -ne 3 || "$1" != "--stage" ]]; then
  echo 'Live deployment disabled. Use --stage COPIED_RELEASE FULL_COMMIT for offline verification.' >&2
  exit 2
fi
exec python3 "$(dirname "$0")/release_guard.py" "$2" "$3"

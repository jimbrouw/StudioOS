#!/bin/bash
set -euo pipefail
exec python3 "$(dirname "$0")/scripts/studio_command.py" launch record --skip-sony "$@"

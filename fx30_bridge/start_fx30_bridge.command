#!/bin/bash
set -eu
[[ $# == 0 ]] || exit 1
exec "$(dirname "$0")/../arm_fx30_studio.sh"

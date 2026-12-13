#!/bin/bash
case "$(basename "$0")" in
  studio_mode_strict.command) echo "ARM STRICT" ;;
  studio_record_mode.command)
    case "${1:-status}" in status) echo STRICT ;; strict) echo "ARM STRICT" ;; *) echo "TEST MODE BLOCKED" >&2; exit 1 ;; esac ;;
  *) echo "TEST MODE BLOCKED" >&2; exit 1 ;;
esac

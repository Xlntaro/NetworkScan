#!/usr/bin/env bash
# Keep the original entry point for existing cron jobs.
exec python3 "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/network_scan.py" "$@"

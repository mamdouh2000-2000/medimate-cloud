#!/usr/bin/env bash
set -euo pipefail
echo "=== Block devices / SD cards ==="
lsblk -o NAME,SIZE,TYPE,FSTYPE,MOUNTPOINT,MODEL
echo
echo "=== Filesystem capacity ==="
df -hT
echo
echo "=== CareBand data directory ==="
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
du -sh "$ROOT/data" "$ROOT/captures" "$ROOT/exports" "$ROOT/logs" 2>/dev/null || true

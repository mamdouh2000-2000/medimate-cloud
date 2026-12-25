#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
if [[ $# -lt 1 ]]; then
  echo "Usage: $0 /media/$USER/USB_NAME"
  exit 2
fi
DEST="$1/NEXTRONIC_CareBand_$(date +%Y%m%d_%H%M%S)"
mkdir -p "$DEST/data"
chmod 700 "$DEST"

# Use SQLite's online backup API so a live WAL-mode database is copied consistently.
"$ROOT/.venv/bin/python" - "$ROOT/data/careband.sqlite3" "$DEST/data/careband.sqlite3" <<'PY'
import sqlite3, sys
source = sqlite3.connect(sys.argv[1], timeout=30)
target = sqlite3.connect(sys.argv[2])
try:
    source.backup(target)
finally:
    target.close()
    source.close()
PY

# The key is required to decrypt the DB payloads. Treat this entire backup as sensitive.
cp -a "$ROOT/.secrets/data.key" "$DEST/data.key"
chmod 600 "$DEST/data.key" "$DEST/data/careband.sqlite3"
for folder in logs exports captures; do
  if [[ -d "$ROOT/$folder" ]]; then cp -a "$ROOT/$folder" "$DEST/"; fi
done
chmod -R go-rwx "$DEST"
echo "Backup written to: $DEST"
echo "WARNING: This backup includes the decryption key, logs, exports and captured images. Keep the USB private and physically secure."

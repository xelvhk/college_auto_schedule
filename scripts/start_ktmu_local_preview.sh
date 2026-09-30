#!/bin/bash
set -euo pipefail
PROJECT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
SITE_DIR="$PROJECT_DIR/tmp/ktmu-local-interface"
PREVIEW_DATA_DIR="$PROJECT_DIR/data/ktmu-local-preview"
test -f "$PREVIEW_DATA_DIR/storage.json"
test -f "$SITE_DIR/static/index.html"
# Never inherit a production PostgreSQL connection or listen on the LAN.
exec env DATABASE_URL="" DATA_DIR="$PREVIEW_DATA_DIR" \
  "$SITE_DIR/.venv/bin/gunicorn" --chdir "$SITE_DIR" \
  --bind 127.0.0.1:5088 --workers 1 --threads 2 --timeout 120 \
  --pid "$PREVIEW_DATA_DIR/server.pid" \
  --access-logfile "$PREVIEW_DATA_DIR/access.log" \
  --error-logfile "$PREVIEW_DATA_DIR/server.log" app:app

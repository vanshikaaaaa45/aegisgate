#!/usr/bin/env bash
set -euo pipefail

# PostgreSQL restore verification script. Always verify against a disposable DB before production use.
if [ $# -lt 1 ]; then
  echo "Usage: $0 <backup.dump> [target_database_url]" >&2
  exit 1
fi

DUMP_FILE="$1"
TARGET_URL="${2:-${DATABASE_URL:-}}"
CONTAINER_NAME="${PG_CONTAINER:-aegisgate-postgres}"
PG_USER="${POSTGRES_USER:-aegis}"
TARGET_DB="${TARGET_DB:-aegisgate_restore}"

if [ -f "${DUMP_FILE}.sha256" ]; then
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum -c "${DUMP_FILE}.sha256"
  else
    shasum -a 256 -c "${DUMP_FILE}.sha256"
  fi
fi

if [ -n "$TARGET_URL" ]; then
  pg_restore --clean --if-exists --no-owner --no-privileges -d "$TARGET_URL" "$DUMP_FILE"
else
  docker exec -i "$CONTAINER_NAME" pg_restore -U "$PG_USER" -d "$TARGET_DB" --clean --if-exists --no-owner --no-privileges < "$DUMP_FILE"
fi

echo "Restore verified from: $DUMP_FILE"

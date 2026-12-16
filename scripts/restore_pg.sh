#!/usr/bin/env bash
set -euo pipefail

# PostgreSQL restore verification script.
# Never defaults to DATABASE_URL; defaults to disposable TARGET_DB=aegisgate_restore.
if [ $# -lt 1 ]; then
  echo "Usage: $0 <backup.dump> [target_database_url]" >&2
  exit 1
fi

DUMP_FILE="$1"
TARGET_URL="${2:-}"
CONTAINER_NAME="${PG_CONTAINER:-aegisgate-postgres}"
PG_USER="${POSTGRES_USER:-aegis}"
TARGET_DB="${TARGET_DB:-aegisgate_restore}"

if [ ! -f "$DUMP_FILE" ]; then
  echo "ERROR: Dump file not found: $DUMP_FILE" >&2
  exit 1
fi

# Fail closed if checksum sidecar is missing or invalid
CHECKSUM_FILE="${DUMP_FILE}.sha256"
if [ ! -f "$CHECKSUM_FILE" ]; then
  echo "ERROR: Missing checksum file: $CHECKSUM_FILE (refusing unverified restore)" >&2
  exit 1
fi

if command -v sha256sum >/dev/null 2>&1; then
  sha256sum -c "$CHECKSUM_FILE"
else
  shasum -a 256 -c "$CHECKSUM_FILE"
fi

# Require explicit confirmation before restoring into a non-disposable/production database
TARGET_CHECK="${TARGET_URL:-$TARGET_DB}"
if [[ "$TARGET_CHECK" == *"prod"* ]] || { [[ "$TARGET_CHECK" == *"aegisgate"* ]] && [[ "$TARGET_CHECK" != *"restore"* ]] && [[ "$TARGET_CHECK" != *"test"* ]]; }; then
  if [ "${CONFIRM_RESTORE:-}" != "YES" ]; then
    echo "ERROR: Refusing to overwrite non-disposable target ($TARGET_CHECK) without CONFIRM_RESTORE=YES" >&2
    exit 1
  fi
fi

if [ -n "$TARGET_URL" ]; then
  pg_restore --clean --if-exists --no-owner --no-privileges -d "$TARGET_URL" "$DUMP_FILE"
else
  docker exec -i "$CONTAINER_NAME" pg_restore -U "$PG_USER" -d "$TARGET_DB" --clean --if-exists --no-owner --no-privileges < "$DUMP_FILE"
fi

echo "Restore verified from: $DUMP_FILE"

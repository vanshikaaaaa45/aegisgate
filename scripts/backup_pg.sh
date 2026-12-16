#!/usr/bin/env bash
set -euo pipefail

# PostgreSQL backup script with SHA-256 checksum, local retention pruning, and optional S3 off-instance upload.
BACKUP_DIR="${BACKUP_DIR:-./backups/postgres}"
CONTAINER_NAME="${PG_CONTAINER:-aegisgate-postgres}"
PG_USER="${POSTGRES_USER:-aegis}"
PG_DB="${POSTGRES_DB:-aegisgate}"
RETENTION_DAYS="${RETENTION_DAYS:-14}"
S3_BUCKET="${BACKUP_S3_BUCKET:-}"

mkdir -p "$BACKUP_DIR"
chmod 700 "$BACKUP_DIR"

TS="$(date -u +%Y%m%dT%H%M%SZ)"
OUT_FILE="${BACKUP_DIR}/aegisgate_${TS}.dump"

if [ -n "${DATABASE_URL:-}" ]; then
  pg_dump "$DATABASE_URL" --format=custom --no-owner --no-privileges -f "$OUT_FILE"
else
  docker exec "$CONTAINER_NAME" pg_dump -U "$PG_USER" -d "$PG_DB" --format=custom --no-owner --no-privileges > "$OUT_FILE"
fi

chmod 600 "$OUT_FILE"
if command -v sha256sum >/dev/null 2>&1; then
  sha256sum "$OUT_FILE" > "${OUT_FILE}.sha256"
else
  shasum -a 256 "$OUT_FILE" > "${OUT_FILE}.sha256"
fi

# Off-instance upload and S3 lifecycle retention if configured
if [ -n "$S3_BUCKET" ]; then
  aws s3 cp "$OUT_FILE" "s3://${S3_BUCKET}/postgres/$(basename "$OUT_FILE")" --sse AES256
  aws s3 cp "${OUT_FILE}.sha256" "s3://${S3_BUCKET}/postgres/$(basename "$OUT_FILE").sha256" --sse AES256
  LIFECYCLE_JSON="$(mktemp)"
  cat > "$LIFECYCLE_JSON" <<EOF
{"Rules":[{"ID":"aegisgate-postgres-backup-retention","Status":"Enabled","Filter":{"Prefix":"postgres/"},"Expiration":{"Days":${RETENTION_DAYS}}}]}
EOF
  aws s3api put-bucket-lifecycle-configuration --bucket "$S3_BUCKET" --lifecycle-configuration "file://${LIFECYCLE_JSON}"
  rm -f "$LIFECYCLE_JSON"
fi

# Prune old local backups
find "$BACKUP_DIR" -type f \( -name "aegisgate_*.dump" -o -name "aegisgate_*.sha256" \) -mtime +"$RETENTION_DAYS" -delete

echo "Backup complete: $OUT_FILE"
cat "${OUT_FILE}.sha256"

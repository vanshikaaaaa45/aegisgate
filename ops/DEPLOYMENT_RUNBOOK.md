# AegisGate — Production Deployment, Backup & Rollback Runbook

This runbook covers deploying AegisGate onto a **fresh AWS EC2 instance**, backing up and restoring PostgreSQL, and rolling back safely.

---

## 1. EC2 Sizing & Host Prerequisites
- **Recommended EC2 Instance:** `t3.medium` (2 vCPU, 4 GB RAM, 30 GB `gp3` EBS) — comfortable headroom for PostgreSQL (`768M`), Redis (`256M`), FastAPI (`768M`), Nginx (`128M`), and Caddy (`128M`), plus Docker builds.
- **Minimum EC2 Instance:** `t3.small` (2 vCPU, 2 GB RAM, 20+ GB `gp3` EBS) **only if** 2 GB swap is enabled before building images:
  ```bash
  sudo fallocate -l 2G /swapfile && sudo chmod 600 /swapfile && sudo mkswap /swapfile && sudo swapon /swapfile
  echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
  ```
- **Security Group:**
  - `22/tcp` (SSH) restricted to administrator IP only
  - `80/tcp` and `443/tcp` open for Caddy TLS / HTTPS
  - **Never** expose `5432`, `5434`, `6379`, `6381`, `8002`, or `8080`.

---

## 2. Fresh-Instance Deployment
1. Install Docker Engine & Compose plugin (`docker-compose-plugin`) on Ubuntu 24.04 LTS.
2. Clone the repository and create `.env` with `chmod 600 .env`:
   ```bash
   git clone https://github.com/vanshikaaaaa45/aegisgate.git
   cd aegisgate
   cp .env.example .env
   chmod 600 .env
   ```
3. Populate `.env` with strong random secrets (`openssl rand -hex 32`), `AEGIS_DOMAIN`, `CORS_ORIGINS=https://<AEGIS_DOMAIN>`, `APP_PUBLIC_URL=https://<AEGIS_DOMAIN>`, `AUTO_MIGRATE=false`, and your **SMTP** credentials (`SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `SMTP_FROM`, `SMTP_USE_TLS=starttls`).
4. Validate Compose config:
   ```bash
   python3 scripts/check_compose_prod.py
   docker compose -f docker-compose.yml -f docker-compose.prod.yml config --quiet
   ```
5. Start PostgreSQL & Redis first, then run controlled migrations:
   ```bash
   docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d postgres redis
   docker compose -f docker-compose.yml -f docker-compose.prod.yml run --rm --no-deps backend python -m app.migrate
   ```
6. Build and start the full stack:
   ```bash
   docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build
   ```
7. Verify health & readiness:
   ```bash
   curl -fsS https://<AEGIS_DOMAIN>/health
   curl -fsS https://<AEGIS_DOMAIN>/ready
   ```
8. Configure a provider key in the UI (or `.env`) and run a 1-request `/v1/chat/completions` smoke test.

---

## 3. PostgreSQL Backup, Off-Instance Storage & Restore
- **Run backup (local + optional encrypted S3 upload):**
  ```bash
  BACKUP_S3_BUCKET=<your-private-backup-bucket> RETENTION_DAYS=14 ./scripts/backup_pg.sh
  ```
- **Schedule daily cron (`02:15 UTC`):**
  ```cron
  15 2 * * * cd /home/ubuntu/aegisgate && BACKUP_S3_BUCKET=<your-private-backup-bucket> ./scripts/backup_pg.sh >> /var/log/aegisgate-backup.log 2>&1
  ```
- **Verify restore on a disposable database (never overwrite production blindly):**
  ```bash
  docker exec aegisgate-postgres psql -U "$POSTGRES_USER" -d postgres -c "CREATE DATABASE aegisgate_restore;"
  TARGET_DB=aegisgate_restore ./scripts/restore_pg.sh ./backups/postgres/aegisgate_<TS>.dump
  ```

---

## 4. Rollback Procedure
1. **Before any upgrade:** Always run `./scripts/backup_pg.sh` first.
2. **Code rollback:**
   ```bash
   git checkout <previous-known-good-commit>
   docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build backend frontend proxy
   ```
3. **Database rollback (only if a migration broke compatibility):**
   - Stop `backend`: `docker compose -f docker-compose.yml -f docker-compose.prod.yml stop backend`
   - Restore the pre-upgrade `.dump` into a clean DB or target DB with `./scripts/restore_pg.sh`
   - Restart `backend`: `docker compose -f docker-compose.yml -f docker-compose.prod.yml start backend`

---

## 5. Decommissioning the Previous EC2 Instance
Only terminate the old EC2 instance **after**:
1. The new EC2 instance passes `/health`, `/ready`, HTTPS, SMTP verification/reset, and a live LLM smoke test.
2. Any required historical data from the old instance has been backed up off-instance via `pg_dump` and restore-tested.

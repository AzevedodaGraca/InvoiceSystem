# InvoiceSystem — Production Operations Runbook (Stage 6.4)

This runbook provides practical day-2 operational procedures for a single-user InvoiceSystem deployment running on a Linux VPS with Docker Compose and Caddy.

---

## 1. Recommended Minimum VPS Sizing

`docker-compose.prod.yml` configures explicit container resource limits totaling **~2.38 GB max RAM**:

| Service | `mem_limit` | `cpus` | Role & Rationale |
|---|---:|---:|---|
| `worker` | `1024m` | `1.5` | Tesseract OCR + Poppler PDF rendering (peak memory consumer) |
| `api` | `512m` | `1.0` | FastAPI + 2 Uvicorn workers |
| `postgres` | `512m` | `1.0` | PostgreSQL 15 single-user workload |
| `redis` | `256m` | `0.5` | Redis 7 (`--maxmemory 200mb --maxmemory-policy noeviction` + AOF) |
| `caddy` | `128m` | `0.5` | HTTPS reverse proxy |

- **Recommended VPS:** **4 GB RAM / 2 vCPU / 40+ GB SSD** (leaves comfortable OS + disk cache headroom).
- **Absolute Minimum:** **2 GB RAM + 2 GB swap** (only for low-concurrency single-user uploads).

---

## 2. Starting, Stopping & Upgrading Production Services

```bash
# Start all services in detached mode
docker compose -f docker-compose.prod.yml up -d

# Check container status & healthchecks
docker compose -f docker-compose.prod.yml ps

# Gracefully stop all services (preserves volumes & PDFs)
docker compose -f docker-compose.prod.yml down

# Rebuild and restart API + Worker after code updates
docker compose -f docker-compose.prod.yml build api worker
docker compose -f docker-compose.prod.yml up -d api worker
```

> **Never run `docker compose down -v`** in production — `-v` destroys PostgreSQL (`pgdata`) and Redis (`redisdata`) volumes!

---

## 3. Checking Service Health & Operational Status

### Public Probes (No Auth Required)
```bash
# Liveness
curl -fsS https://<APP_DOMAIN>/health

# Readiness (DB + Redis + Storage)
curl -fsS https://<APP_DOMAIN>/ready
```

### Full Operational Telemetry (Authenticated via `X-Admin-Key` or Admin Session)
```bash
curl -fsS -H "X-Admin-Key: <ADMIN_API_KEY>" https://<APP_DOMAIN>/api/v1/ops/status
```
Returns sanitized JSON covering `database`, `redis`, `storage`, `celery_worker`, `backup`, job counts (`PENDING`, `PROCESSING`, `FAILED`, `stale_total`), queue length, Redis memory %, disk usage %, and active `alerts`.

### Automated CLI Check (Cron-Ready)
```bash
# Run inside the API container (returns exit code 0 if healthy, 1 if degraded)
docker compose -f docker-compose.prod.yml exec -T api python scripts/ops_check.py
```

---

## 4. Inspecting API & Worker Logs

Every API request is tagged with `X-Request-ID` (`req_id=...`), and Celery tasks log `Job <id> (invoice=<id>)` with `elapsed_s` / `duration_s`:

```bash
# Follow API logs
docker compose -f docker-compose.prod.yml logs -f --tail=100 api

# Follow Celery worker logs
docker compose -f docker-compose.prod.yml logs -f --tail=100 worker

# Search API logs by X-Request-ID
docker compose -f docker-compose.prod.yml logs api | grep "req_id=<REQUEST_ID>"

# Check Caddy TLS / proxy logs
docker compose -f docker-compose.prod.yml logs --tail=100 caddy
```

---

## 5. Checking Celery Workers & Queues

```bash
# Ping online workers
docker compose -f docker-compose.prod.yml exec -T worker celery -A src.worker.celery_app inspect ping

# Inspect currently executing tasks
docker compose -f docker-compose.prod.yml exec -T worker celery -A src.worker.celery_app inspect active

# Check Redis queue length (without modifying queue)
docker compose -f docker-compose.prod.yml exec -T api python scripts/ops_check.py --json
```

If `workers_online == 0`:
```bash
docker compose -f docker-compose.prod.yml logs --tail=100 worker
docker compose -f docker-compose.prod.yml restart worker
```

---

## 6. Diagnosing Stuck or Failed Invoices & Recovering Stale Jobs

1. Check `/api/v1/ops/status` (or `scripts/ops_check.py`) to see `jobs.stale_total`, `jobs.FAILED`, and `workers.workers_online`.
2. **If a worker is offline**, restart `worker` first. Queued Redis tasks will resume automatically.
3. **If jobs are stale (`PENDING` > 10 min or `PROCESSING` with expired lease)**, invoke the safe recovery endpoint (never purge Redis or edit DB rows manually):
   ```bash
   # Option A: Via API (using X-Admin-Key)
   curl -fsS -X POST -H "X-Admin-Key: <ADMIN_API_KEY>" https://<APP_DOMAIN>/api/v1/jobs/recover-stale

   # Option B: Via CLI inside container
   docker compose -f docker-compose.prod.yml exec -T api python scripts/ops_check.py --recover-stale
   ```
4. **If a job is `FAILED`** (e.g., transient OCR error or soft timeout after 180s):
   - Inspect worker logs for the Job ID.
   - Retry safely via the dashboard UI or `POST /api/v1/jobs/{job_id}/retry`.

---

## 7. Checking Disk Usage & Backup Freshness

```bash
# Check host filesystem usage
df -h

# Check sizes of uploads, quarantine, and backups
du -sh uploads/ quarantine/ backups/

# List & verify Stage 6.2 backups
docker compose -f docker-compose.prod.yml exec -T api python scripts/backup.py list
docker compose -f docker-compose.prod.yml exec -T api python scripts/backup.py verify
```

### Responding to Low Disk Space (≥ 80% Used)
1. Preview expired local backups (safe dry-run):
   ```bash
   docker compose -f docker-compose.prod.yml exec -T api python scripts/backup.py cleanup --dry-run --keep 14
   ```
2. Execute retention cleanup only after confirming recent valid backups exist:
   ```bash
   docker compose -f docker-compose.prod.yml exec -T api python scripts/backup.py cleanup --execute --keep 14
   ```
3. Prune unused Docker build caches/dangling images (never prune named volumes):
   ```bash
   docker image prune -f
   ```

---

## 8. Responding to PostgreSQL or Redis Failures / Memory Exhaustion

### PostgreSQL Unavailable
```bash
docker compose -f docker-compose.prod.yml ps postgres
docker compose -f docker-compose.prod.yml logs --tail=100 postgres
docker compose -f docker-compose.prod.yml restart postgres
```
Once `postgres` reports `healthy`, verify `curl -fsS https://<APP_DOMAIN>/ready`.

### Redis Unavailable or Memory Exhaustion (`noeviction`)
Redis runs with `--maxmemory 200mb --maxmemory-policy noeviction` so active sessions and queued jobs are **never silently evicted**. If `ops_check.py` alerts that Redis memory is ≥ 85%:
1. Inspect Redis memory stats:
   ```bash
   docker compose -f docker-compose.prod.yml exec -T redis sh -c 'redis-cli -a "$REDIS_PASSWORD" INFO memory'
   ```
2. Check whether Celery result keys or stalled queues accumulated:
   ```bash
   docker compose -f docker-compose.prod.yml exec -T redis sh -c 'redis-cli -a "$REDIS_PASSWORD" DBSIZE'
   ```
3. Ensure `worker` is healthy and consuming `celery`. If memory pressure persists, increase `--maxmemory` and `mem_limit` in `docker-compose.prod.yml`.

---

## 9. Suggested VPS Cron Schedule (Not Installed Automatically)

```cron
# Every 10 minutes: operational health check + optional webhook alert on degradation
*/10 * * * * cd /opt/invoicesystem && docker compose -f docker-compose.prod.yml exec -T api python scripts/ops_check.py

# Daily at 02:00 UTC: create & verify backup (Stage 6.2)
0 2 * * * cd /opt/invoicesystem && docker compose -f docker-compose.prod.yml exec -T api python scripts/backup.py create && docker compose -f docker-compose.prod.yml exec -T api python scripts/backup.py verify
```

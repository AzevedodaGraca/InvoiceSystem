# InvoiceSystem — Backup and Recovery Guide (Stage 6.2)

This guide explains how InvoiceSystem protects your PostgreSQL database and PDF documents (`uploads/` and `quarantine/`), how to verify backup integrity, how to run isolated restore tests, and how to recover manually if an incident occurs.

---

## 1. Backup Architecture

Each backup run creates an atomic, self-contained **backup set** under `backups/`:

```text
backups/
└── invoicesystem_backup_YYYYMMDD_HHMMSS/
    ├── invoicesystem_documents_YYYYMMDD_HHMMSS.tar.gz   # uploads/ + quarantine/
    ├── invoicesystem_db_YYYYMMDD_HHMMSS.dump            # PostgreSQL custom-format dump (pg_dump -Fc)
    └── manifest.json                                    # Sizes, SHA-256 checksums, file counts, status
```

### Consistency & Safety Guarantees
- **Documents First, Database Second:** PDFs in `uploads/` and `quarantine/` are archived first, followed by a transactional `pg_dump -Fc` snapshot. Because uploaded PDFs are immutable once written, every invoice row in the database dump is guaranteed to have its corresponding PDF inside the document archive.
- **Atomic Finalization:** Both the `.dump` file and `.tar.gz` archive are written to `.tmp` files first, verified (non-empty + `pg_restore -l` structure check), and renamed atomically via `os.replace()`.
- **No Overwriting:** Every backup set gets a unique UTC timestamp directory. Existing completed backups and historical stage backups (`stage_5_5_*`) are never overwritten or deleted.
- **Zero Secrets in Backups:** `manifest.json` and the backup archives never contain `.env`, passwords, `SESSION_SECRET_KEY`, `ADMIN_API_KEY`, or Argon2id hashes.
- **Host or Docker PostgreSQL Support:** Automatically uses local `pg_dump`/`pg_restore` when installed on a Linux server, or falls back seamlessly to `docker compose exec -T postgres` in local Docker Compose environments.

---

## 2. Daily CLI Commands

All commands are run from the project root using the virtual environment:

### Create a Complete Backup Set
```bash
.venv/bin/python scripts/backup.py create
```

### List All Managed Backup Sets
```bash
.venv/bin/python scripts/backup.py list
```

### Verify Backup Integrity (Manifest, Sizes, SHA-256, Structure)
```bash
# Verify the most recent backup set:
.venv/bin/python scripts/backup.py verify

# Verify a specific backup set:
.venv/bin/python scripts/backup.py verify --backup-id invoicesystem_backup_YYYYMMDD_HHMMSS
```
Returns exit code `0` if valid, or `1` if any file is missing, modified, corrupted, or incomplete.

### Run an Isolated Restore Validation Test
```bash
# Test the most recent backup set (extracts docs to temp dir + restores DB to temp PostgreSQL DB):
.venv/bin/python scripts/backup.py restore-test

# Test a specific backup set:
.venv/bin/python scripts/backup.py restore-test --backup-id invoicesystem_backup_YYYYMMDD_HHMMSS
```
> **Safe by design:** `restore-test` **never** touches your live `invoice_db`, `uploads/`, or `quarantine/`. It extracts documents into a temporary OS directory and restores the dump into a fresh temporary database (`invoicesystem_restore_test_<random>`), verifies the Alembic revision, table counts, and unique indexes, and immediately drops the temporary database and directory.

### Apply Retention Cleanup
The default retention policy keeps the **14 most recent valid `COMPLETE` backup sets** (configurable via `BACKUP_RETENTION_COUNT` in `.env` or `--keep N`).

```bash
# Preview what would be deleted (safe dry-run, deletes nothing):
.venv/bin/python scripts/backup.py cleanup --dry-run

# Execute cleanup explicitly:
.venv/bin/python scripts/backup.py cleanup --execute --keep 14
```
Safety rules enforced by `cleanup`:
- Only managed `invoicesystem_backup_*` directories are eligible. Historical `stage_5_5_*` backups are never touched.
- Incomplete or invalid backup sets are never deleted automatically.
- The last remaining valid backup set is **never** deleted.

---

## 3. Manual Recovery Procedures

> **WARNING:** Restoring a database or document directory overwrites the target state. **Always stop the FastAPI server and Celery worker first**, and take a safety backup of the current state before overwriting anything.

### A. Restoring PostgreSQL Manually

1. Stop the application and worker (`uvicorn` and `celery`).
2. Verify the backup set you intend to restore:
   ```bash
   .venv/bin/python scripts/backup.py verify --backup-id invoicesystem_backup_YYYYMMDD_HHMMSS
   ```
3. Restore into a **fresh/clean database** (recommended) or clean-restore into `invoice_db`:

   **Using Docker Compose (local macOS / Docker dev):**
   ```bash
   # Drop and recreate target DB (ONLY after confirming you want to replace it):
   docker compose exec -T postgres psql -U postgres -d postgres -c "DROP DATABASE IF EXISTS invoice_db WITH (FORCE);"
   docker compose exec -T postgres psql -U postgres -d postgres -c "CREATE DATABASE invoice_db;"

   # Restore the custom-format dump:
   docker compose exec -T postgres pg_restore --no-owner --no-privileges -U postgres -d invoice_db \
     < backups/invoicesystem_backup_YYYYMMDD_HHMMSS/invoicesystem_db_YYYYMMDD_HHMMSS.dump
   ```

   **Using local PostgreSQL tools (Linux VPS):**
   ```bash
   pg_restore --clean --if-exists --no-owner --no-privileges \
     -h localhost -p 5433 -U postgres -d invoice_db \
     backups/invoicesystem_backup_YYYYMMDD_HHMMSS/invoicesystem_db_YYYYMMDD_HHMMSS.dump
   ```
4. Verify the restored database:
   ```bash
   .venv/bin/alembic current
   ```

### B. Restoring PDF Documents (`uploads/` and `quarantine/`) Manually

1. Extract the document archive into a staging directory first so you can inspect it before moving files:
   ```bash
   mkdir -p /tmp/invoicesystem_restore_staging
   tar -xzf backups/invoicesystem_backup_YYYYMMDD_HHMMSS/invoicesystem_documents_YYYYMMDD_HHMMSS.tar.gz \
     -C /tmp/invoicesystem_restore_staging
   ```
2. Verify the extracted counts in `/tmp/invoicesystem_restore_staging/uploads` and `/tmp/invoicesystem_restore_staging/quarantine` against `manifest.json`.
3. Copy restored files into place (without deleting any newer files unless intended):
   ```bash
   rsync -av /tmp/invoicesystem_restore_staging/uploads/ ./uploads/
   rsync -av /tmp/invoicesystem_restore_staging/quarantine/ ./quarantine/
   ```
4. Remove the temporary staging folder:
   ```bash
   rm -rf /tmp/invoicesystem_restore_staging
   ```

---

## 4. Security & Encryption Limitations (Stage 6.2)

- **Current Status:** Backups created in Stage 6.2 are **unencrypted local files** inside `./backups/` (excluded from Git via `.gitignore`).
- **Important Limitations:**
  1. **Local-Only Risk:** Keeping backups only on the same machine protects against accidental deletion or database corruption, **not** against full disk failure, theft, or VPS loss.
  2. **Encryption at Rest Required Before Offsite Upload:** Because invoices contain personal and financial data, never upload unencrypted backups to cloud storage.
- **Recommended Production Strategy (Stage 6.5B — `age` + `rclone`):**
  - Generate an `age` keypair on your local Mac (`age-keygen -o ~/invoicesystem_backup_age_key.txt`) and store the private key strictly **outside** the VPS and **outside** `backups/` (e.g., in your password manager).
  - Encrypt any verified `COMPLETE` Stage 6.2 backup set using only the `age1...` public key:
    ```bash
    .venv/bin/python scripts/backup_encrypt.py encrypt --recipient age1<YOUR_PUBLIC_KEY>
    ```
    This produces `backups/encrypted/<backup_id>.tar.age` and a `.sha256` sidecar without modifying the original backup set.
  - Replicate `backups/encrypted/` offsite using `rclone` to Backblaze B2, Cloudflare R2, Hetzner Storage Box, or any S3-compatible bucket.
  - Test decryption and integrity into an isolated temporary directory on your Mac:
    ```bash
    .venv/bin/python scripts/backup_encrypt.py decrypt-verify \
      --archive <backup_id>.tar.age \
      --identity ~/invoicesystem_backup_age_key.txt
    ```

---

## 5. Proposed Production Schedule (Future Linux VPS)

Once deployed to a Linux server, schedule backups via `cron` or `systemd` timers (not installed automatically in Stage 6.2):

| Cadence | Command | Purpose |
|---|---|---|
| Daily at 02:00 UTC | `python scripts/backup.py create` | Create daily DB + documents backup set |
| Daily at 02:10 UTC | `python scripts/backup.py verify` | Verify SHA-256 checksums and archive readability |
| Daily at 02:15 UTC | *(Stage 6.4 offsite encrypted sync)* | Encrypt and copy backup set off-host |
| Weekly (Sunday 03:00 UTC) | `python scripts/backup.py restore-test` | Automated isolated DB + docs restore drill |
| Weekly (Sunday 03:30 UTC) | `python scripts/backup.py cleanup --execute --keep 14` | Prune expired valid backup sets |

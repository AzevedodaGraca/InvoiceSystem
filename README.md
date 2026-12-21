# InvoiceSystem

A full-stack, security-focused web application for ingesting PDF invoices, extracting structured accounting fields via digital text extraction and OCR, preventing duplicate records, and managing invoices through an authenticated web dashboard.

**Live Application (Portfolio Edition):** https://app.invoicesystem26.nl

---

## Overview

InvoiceSystem automates the end-to-end lifecycle of PDF invoices: upload validation, cryptographic and semantic deduplication, optical character recognition (OCR) with Dutch and English support, structured metadata parsing, relational persistence in PostgreSQL, private object storage, and authenticated PDF downloads.

This repository maintains two distinct deployment architectures on separate branches:

| Edition | Branch | Target Infrastructure | Processing & Session Architecture |
| :--- | :--- | :--- | :--- |
| **Portfolio Edition** *(this branch)* | `portfolio-edition` | Render Free (Docker) + Supabase Free (PostgreSQL & Private Storage) | **Zero Redis / Zero Celery** — synchronous OCR pipeline, stateless HMAC-SHA256 signed cookies with bounded in-memory revocation and rate limiting, private Supabase Storage bucket |
| **Production VPS Edition** | `github-clean` | Single Linux VPS (Docker Compose + Caddy auto-HTTPS) | Asynchronous Celery worker + Redis broker/sessions, local persistent filesystem storage, automated Stage 6.2 backups with `age` encryption |

---

## Key Features

- **Hardened PDF Upload Pipeline:** Enforces `.pdf` extension, `application/pdf` MIME type, `%PDF-` magic header signature, and a strict 10 MB streaming size limit with automatic cleanup of rejected or failed uploads.
- **Digital Text Extraction + OCR Fallback:** Uses `pdfplumber` for text-native PDFs and falls back to `pdf2image` (Poppler) + `pytesseract` (Tesseract OCR with Dutch `nld` language pack) with configurable page (`OCR_MAX_PAGES`) and resolution (`OCR_DPI`) limits.
- **Structured Invoice Parsing:** Extracts supplier name, invoice number, VAT/BTW number, invoice date, due date, purchase order, billing/delivery addresses, subtotal, VAT amount, total amount, and currency.
- **Multi-Layer Duplicate Prevention:**
  - Cryptographic SHA-256 content hash check before remote storage upload (`HTTP 409 Conflict`).
  - Normalized semantic identity matching (VAT + invoice number, or supplier + invoice number fallback).
  - PostgreSQL transaction-scoped advisory locks (`pg_advisory_xact_lock`) and database-level partial unique indexes (`uq_invoices_vat_invoice`, `uq_invoices_company_invoice`) to eliminate race conditions.
- **Pluggable Private Storage (`StorageService`):** Clean abstraction supporting `LocalStorageBackend` for local development and `SupabaseStorageBackend` (private bucket via server-side REST API, never exposing public URLs or `service_role` keys).
- **Single-Administrator Authentication:** Argon2id password verification with timing equalization, HMAC-SHA256 signed `HttpOnly` session cookies (12-hour TTL), immediate logout revocation, and bounded per-IP login rate limiting.
- **Dashboard & Invoice Management UI:** Responsive Vanilla JavaScript SPA with KPI summary cards, searchable/filterable paginated invoice table, detail inspection modal, authenticated PDF download, and safe invoice deletion.

---

## Screenshots

> *Screenshots using anonymized sample invoices will be added here after final UI capture.*

| View | Preview |
| :--- | :--- |
| **Login Screen** | `<!-- Placeholder: docs/screenshots/login.png -->` |
| **Dashboard Overview** | `<!-- Placeholder: docs/screenshots/dashboard.png -->` |
| **Synchronous PDF Upload & OCR** | `<!-- Placeholder: docs/screenshots/upload.png -->` |
| **Invoice List & Detail Modal** | `<!-- Placeholder: docs/screenshots/invoices.png -->` |

---

## Architecture Overview

```mermaid
flowchart TD
    Browser["Browser (Vanilla JS SPA)"]
    Render["Render Free Web Service (FastAPI + Uvicorn --workers 1)"]
    Auth["AuthService (Argon2id + HMAC-SHA256 Cookies + In-Memory Rate Limit)"]
    Upload["Upload & Deduplication (10 MB Stream, %PDF-, SHA-256, Advisory Locks)"]
    OCR["OCRService (pdfplumber + Poppler + Tesseract OCR)"]
    Storage["StorageService (SupabaseStorageBackend / LocalStorageBackend)"]
    SupaDB["Supabase PostgreSQL (Session Pooler, TLS require)"]
    SupaBucket["Supabase Storage (Private Bucket: invoices)"]

    Browser -->|"HTTPS (HttpOnly Signed Cookie)"| Render
    Render --> Auth
    Render --> Upload
    Upload -->|"1. SHA-256 & Semantic Check"| SupaDB
    Upload -->|"2. Store Validated PDF"| Storage
    Upload -->|"3. Extract & Parse"| OCR
    OCR -->|"Temp File (Cleaned in finally)"| Storage
    Storage -->|"Server-Side REST API (Private)"| SupaBucket
    Render -->|"Authenticated PDF Stream"| Browser
```

### Request Flow (Synchronous Upload)
1. Client submits a PDF to `POST /api/v1/upload-invoice?async_process=false` with a valid signed session cookie.
2. FastAPI streams the file into a temporary file, validating extension, MIME type, `%PDF-` header, 10 MB limit, and computing SHA-256.
3. Exact SHA-256 duplicate check executes against PostgreSQL **before** uploading to remote storage (`409 Conflict` if already present).
4. Validated PDF is persisted via `StorageService` under a generated UUID filename (`<uuid>.pdf`), and the temporary upload file is removed in `finally`.
5. `OCRService` retrieves the PDF (materializing a temporary file for remote storage and removing it unconditionally in `finally`), runs `pdfplumber` / Tesseract OCR, and parses invoice fields.
6. FastAPI acquires deterministic PostgreSQL `pg_advisory_xact_lock` keys, checks semantic duplicates, and commits the `Invoice` row. Any failure or duplicate rolls back the transaction and deletes the newly uploaded object from storage without affecting canonical records.

---

## Technology Stack

- **Backend:** Python 3.12 (compatible with 3.9+), FastAPI `0.111.0`, Uvicorn `0.30.1`
- **Database & ORM:** PostgreSQL 15–17, SQLAlchemy `2.0.31` (async `asyncpg` + sync `psycopg` v3), Alembic `1.13.1`
- **Document & OCR Processing:** `pdfplumber`, `pdf2image`, `pytesseract`, Tesseract OCR (`tesseract-ocr`, `tesseract-ocr-nld`), Poppler (`poppler-utils`)
- **Storage Integration:** `httpx` against Supabase Storage REST API (private bucket) / atomic local filesystem backend
- **Security & Auth:** `argon2-cffi` (Argon2id), Python stdlib `hmac` / `hashlib` / `secrets` / `threading`
- **Frontend:** Semantic HTML5, CSS3, Vanilla JavaScript (ES Modules, no frontend build step)
- **Container & Hosting:** Multi-stage non-root Docker image, Render Free Web Service, Supabase Free, TransIP DNS

---

## Application Security

- **Authentication & Sessions:**
  - Passwords hashed with Argon2id (`argon2-cffi`); constant-time username verification (`secrets.compare_digest`) with dummy-hash timing equalization to prevent username enumeration.
  - Stateless HMAC-SHA256 signed tokens (`<base64url(payload)>.<base64url(signature)>`) validated with `hmac.compare_digest`, strict claim/type checks (rejecting boolean and non-finite timestamps), and a 12-hour `exp` TTL.
  - Session cookies set with `HttpOnly`, `Secure` (in production), `SameSite=Lax`, `Path=/`, and `max_age=43200`.
  - Bounded, thread-safe in-memory logout revocation (`MAX_REVOKED_TOKENS = 10,000`) and per-IP login rate limiting (`MAX_RATE_LIMIT_IPS = 10,000`).
- **Private Document Access:**
  - Supabase Storage bucket is configured `public = false`, `file_size_limit = 10 MB`, `allowed_mime_types = ['application/pdf']`.
  - PDFs are streamed exclusively through `GET /api/v1/invoice/{invoice_id}/pdf` after session authentication; `SUPABASE_SERVICE_ROLE_KEY` never leaves the server.
  - Strict filename validation (`validate_storage_filename`) and `os.path.commonpath` checks prevent path traversal on all backends.
- **HTTP & Proxy Hardening:**
  - CSRF middleware validates `Origin`, `Referer`, and `Sec-Fetch-Site` on state-changing requests (`POST`, `PUT`, `PATCH`, `DELETE`).
  - Explicit `CORS_ORIGINS` allowlist (wildcards rejected).
  - Security headers on every response: `Content-Security-Policy` (`script-src 'self'`), `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: strict-origin-when-cross-origin`, `X-Request-ID`, and `Strict-Transport-Security` in production.
  - Production startup (`APP_ENV=production`) disables `/docs`, `/redoc`, and `/openapi.json` and fails closed if any required secret is missing, malformed, or a placeholder.
  - Uvicorn restricts `--forwarded-allow-ips` to private RFC1918/loopback proxy ranges (`127.0.0.1,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16`) to prevent `X-Forwarded-For` spoofing of login rate limits.

---

## Database and Storage Architecture

### Database Schema & Migrations
Managed via Alembic (`alembic/versions/`, 6 linear revisions up to `e502_unique_invoice_identity`):
- **`invoices`:** Stores extracted metadata (`company_name`, `invoice_number`, `vat_number`, `invoice_date`, `due_date`, `subtotal`, `vat_amount`, `total_amount`, `currency`, addresses, `purchase_order`), file references (`original_filename`, `stored_filename`, `file_hash`), `raw_text`, and normalized identity columns (`normalized_company_name`, `normalized_vat_number`, `normalized_invoice_number`).
- **`jobs`:** Retained for historical read-only job lookup (`GET /api/v1/jobs/{job_id}`) with foreign key to `invoices.id`.
- **Uniqueness Indexes:**
  - `uq_invoices_vat_invoice` — partial unique index on `(normalized_vat_number, normalized_invoice_number)` where both are non-null.
  - `uq_invoices_company_invoice` — partial unique index on `(normalized_company_name, normalized_invoice_number)` where VAT is null and both are non-null.
  - `ix_invoices_file_hash` — index on SHA-256 content hash.

### Connection Pooling & TLS
`src/database/session.py` builds both async (`asyncpg`) and sync (`psycopg`) engines from configurable settings (`DB_POOL_SIZE`, `DB_MAX_OVERFLOW`, `DB_SSL_MODE`, optional `DB_STATEMENT_CACHE_SIZE`), supporting local non-SSL PostgreSQL by default and Supabase Session Pooler (IPv4, port `5432`, `DB_SSL_MODE=require`, small pool `3/5`) in production.

### Storage Abstraction
`src/services/storage_service.py` defines `StorageBackend` (`save`, `save_from_path`, `read`, `delete`, `exists`, `health_check`):
- `STORAGE_BACKEND=local` (default): atomic writes into `UPLOAD_DIR`.
- `STORAGE_BACKEND=supabase`: authenticated REST calls to a private Supabase Storage bucket with explicit timeouts and secret redaction.

---

## API Overview

All `/api/v1/*` application routes (except `/api/v1/auth/login` and `/api/v1/auth/logout`) require a valid administrator session cookie.

| Method | Endpoint | Auth | Description |
| :--- | :--- | :--- | :--- |
| `GET` | `/health` | Public | Lightweight liveness probe (`{"status": "ok"}`) |
| `GET` | `/ready` | Public | Readiness probe verifying PostgreSQL and configured Storage backend |
| `POST` | `/api/v1/auth/login` | Public | Authenticates administrator and sets signed `HttpOnly` cookie |
| `POST` | `/api/v1/auth/logout` | Cookie | Revokes session token (`jti`) and clears cookie |
| `GET` | `/api/v1/auth/me` | Cookie | Returns current authentication status |
| `POST` | `/api/v1/upload-invoice` | Cookie | Synchronous PDF upload, validation, OCR, deduplication, and persistence (`async_process=true` returns `400`) |
| `GET` | `/api/v1/invoices` | Cookie | Paginated invoice list with company, supplier, invoice number, and date range filters |
| `GET` | `/api/v1/invoice/{invoice_id}` | Cookie | Retrieve single invoice details |
| `GET` | `/api/v1/invoice/{invoice_id}/pdf` | Cookie | Authenticated private PDF download (`application/pdf`) |
| `DELETE` | `/api/v1/invoice/{invoice_id}` | Cookie | Delete invoice record (`204 No Content`) |
| `GET` | `/api/v1/dashboard/summary` | Cookie | Aggregated invoice KPIs and currency totals |
| `POST` | `/api/v1/extract-text` | Cookie | Extract raw text from a stored PDF via `OCRService` |
| `POST` | `/api/v1/parse-invoice` | Cookie | Extract and parse structured fields from a stored PDF |
| `GET` | `/api/v1/jobs/{job_id}` | Cookie | Read-only lookup of historical job records |
| `POST` | `/api/v1/jobs/{job_id}/retry` | Cookie | Returns `501 Not Implemented` (synchronous-only edition) |
| `POST` | `/api/v1/jobs/recover-stale` | `X-Admin-Key` or Cookie | Returns `501 Not Implemented` (synchronous-only edition) |
| `GET` | `/api/v1/ops/status` | `X-Admin-Key` or Cookie | Sanitized PostgreSQL and Storage operational health telemetry |

---

## Local Development Setup

### 1. System Prerequisites
- Python 3.12 (or 3.9+)
- Docker (for local PostgreSQL)
- Tesseract OCR and Poppler:
  ```bash
  # macOS (Homebrew)
  brew install tesseract tesseract-lang poppler

  # Debian / Ubuntu
  sudo apt-get update && sudo apt-get install -y tesseract-ocr tesseract-ocr-nld poppler-utils
  ```

### 2. Clone and Install Dependencies
```bash
git clone -b portfolio-edition https://github.com/AzevedodaGraca/InvoiceSystem.git
cd InvoiceSystem

python3 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt
```

### 3. Configure Environment Variables
```bash
cp .env.example .env
```
Generate local authentication secrets (never commit `.env`):
```bash
# Generate an Argon2id password hash
.venv/bin/python -c "from argon2 import PasswordHasher; import getpass; print(PasswordHasher().hash(getpass.getpass('Password: ')))"

# Generate a 32-byte random secret (use separate values for SESSION_SECRET_KEY and ADMIN_API_KEY)
.venv/bin/python -c "import secrets; print(secrets.token_urlsafe(32))"
```

### 4. Start Local PostgreSQL and Run Migrations
```bash
docker compose up -d postgres
.venv/bin/alembic upgrade head
```

### 5. Run the Application
```bash
.venv/bin/uvicorn src.main:app --reload --port 8000
```
Open http://localhost:8000 (interactive Swagger docs are available at http://localhost:8000/docs when `APP_ENV=development`).

---

## Environment Variable Configuration

All variables below use placeholders only. See [`.env.example`](.env.example) for the complete template.

| Variable | Description | Example / Default |
| :--- | :--- | :--- |
| `APP_ENV` | Runtime mode (`development` or `production`) | `development` |
| `DATABASE_URL` | Async PostgreSQL URI (`asyncpg`) | `postgresql+asyncpg://user:pass@host:5432/db` |
| `SYNC_DATABASE_URL` | Sync PostgreSQL URI (`psycopg` v3, used by Alembic) | `postgresql+psycopg://user:pass@host:5432/db?sslmode=require` |
| `DB_POOL_SIZE` | SQLAlchemy connection pool size | `10` (`3` on Supabase Free) |
| `DB_MAX_OVERFLOW` | SQLAlchemy max overflow connections | `20` (`5` on Supabase Free) |
| `DB_SSL_MODE` | PostgreSQL TLS mode (`require` for Supabase) | *(empty locally)* |
| `DB_STATEMENT_CACHE_SIZE` | Optional `asyncpg` statement cache size (`0` for PgBouncer transaction pooler) | *(empty)* |
| `ASYNC_PROCESSING_ENABLED` | Must remain `false` in Portfolio Edition | `false` |
| `SESSION_BACKEND` | Session mechanism (`signed`) | `signed` |
| `SESSION_SECRET_KEY` | HMAC-SHA256 signing secret (`>= 32` random chars) | `replace_with_32_plus_random_chars` |
| `SESSION_TTL_HOURS` | Signed session lifetime in hours | `12` |
| `APP_ADMIN_USERNAME` | Administrator username | `admin` |
| `APP_ADMIN_PASSWORD_HASH` | Argon2id password hash (`$argon2id$...`) | `replace_with_argon2id_hash` |
| `ADMIN_API_KEY` | Operational API key for `X-Admin-Key` (`>= 16` chars) | `replace_with_random_admin_key` |
| `CORS_ORIGINS` | Comma-separated allowed origins (empty = same-origin) | `https://app.invoicesystem26.nl` |
| `STORAGE_BACKEND` | Storage provider (`local` or `supabase`) | `local` (`supabase` in production) |
| `SUPABASE_URL` | Supabase project URL (`https://<ref>.supabase.co`) | `https://your-project-ref.supabase.co` |
| `SUPABASE_SERVICE_ROLE_KEY` | Server-side Supabase secret key (never exposed to clients) | `replace_with_supabase_secret_key` |
| `SUPABASE_STORAGE_BUCKET` | Private Supabase Storage bucket name | `invoices` |
| `SUPABASE_STORAGE_TIMEOUT_SECONDS` | HTTP timeout for Supabase Storage requests | `15` |
| `OCR_MAX_PAGES` | Maximum pages converted for OCR | `20` (`10` on Render Free) |
| `OCR_DPI` | Image DPI used during OCR conversion | `200` (`150` on Render Free) |
| `UPLOAD_DIR` | Local upload directory when `STORAGE_BACKEND=local` | `./uploads` |
| `LOG_LEVEL` | Application log level | `INFO` |

---

## Testing

The test suite includes **211 automated tests** covering authentication, signed sessions, rate limiting, storage backends, path traversal prevention, upload validation, OCR limits, duplicate detection, advisory-lock concurrency, Alembic migration safety, and production configuration validation.

```bash
# Run the complete test suite (against local development PostgreSQL)
.venv/bin/pytest tests/

# Run targeted Portfolio Edition storage, auth, and migration tests
.venv/bin/pytest tests/test_portfolio_storage.py tests/test_portfolio_auth_and_sync.py tests/test_e502_migration.py -v
```

For post-deployment non-destructive verification against a live HTTPS instance:
```bash
.venv/bin/python scripts/smoke_test.py https://app.invoicesystem26.nl
```

---

## Deployment Overview (Render Free + Supabase Free)

1. **Supabase Free (EU Central / Frankfurt):**
   - Provision a PostgreSQL database and obtain the IPv4-compatible **Session Pooler** connection URI (port `5432`).
   - Create a private Storage bucket named `invoices` (`public = false`, 10 MB file size limit, `application/pdf` allowed MIME type).
   - Apply schema migrations once via `alembic upgrade head` using `SYNC_DATABASE_URL` with `?sslmode=require`.
2. **Render Free Web Service (Docker, EU Central / Frankfurt):**
   - Deploy from the `portfolio-edition` branch using the root [`Dockerfile`](Dockerfile).
   - Configure all production environment variables (`APP_ENV=production`, `STORAGE_BACKEND=supabase`, `DB_SSL_MODE=require`, `DB_POOL_SIZE=3`, `DB_MAX_OVERFLOW=5`, `OCR_MAX_PAGES=10`, `OCR_DPI=150`, and freshly generated secrets).
   - Set Health Check Path to `/health`.
3. **Custom Domain & TLS (`app.invoicesystem26.nl`):**
   - Add `app.invoicesystem26.nl` under Render Custom Domains and point a `CNAME` record for `app` in TransIP DNS to the Render service hostname. Render automatically provisions and renews Let's Encrypt TLS certificates.

---

## Current Limitations & Future Improvements

### Free-Tier Hosting Limitations
- **Cold starts (Render Free):** The web service spins down after 15 minutes of inactivity; the first request after idle takes ~30–60 seconds to wake.
- **Memory ceiling (512 MB RAM / 0.1 CPU):** Synchronous OCR runs in-process with `--workers 1`, `OCR_MAX_PAGES=10`, and `OCR_DPI=150` to stay within free-tier memory bounds.
- **Database inactivity pause (Supabase Free):** Free Supabase projects pause automatically after 7 days without database activity and can be resumed from the Supabase Dashboard without data loss.
- **In-memory revocation & rate limiting:** Without Redis, revoked logout `jti` entries and per-IP login attempt counters reset on container restart (mitigated by `--workers 1`, client cookie removal on logout, and a 12-hour token TTL).
- **No automated database backups on Supabase Free:** Suitable for a portfolio demonstration; real sensitive accounting records should use the VPS edition (`github-clean`) with encrypted Stage 6.2 backups.

### Planned Improvements
- Granular invoice line-item extraction and CSV/Excel export.
- Multi-user / multi-tenant workspace isolation.
- Optional background job queue when deployed on paid infrastructure (available in the `github-clean` VPS edition).

---

## Author

Developed and maintained by **AzevedodaGraca** — [GitHub Repository](https://github.com/AzevedodaGraca/InvoiceSystem).

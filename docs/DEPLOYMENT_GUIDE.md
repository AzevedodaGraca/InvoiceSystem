# InvoiceSystem — Production Deployment Guide (Ubuntu 24.04 LTS VPS)

This guide walks through deploying InvoiceSystem as a private, single-user production application on a Linux VPS using Docker Compose and Caddy (automatic HTTPS).

Commands are explicitly labeled **[Local Mac]** or **[VPS]** so you always know where to run them.

---

## 1. Prerequisites & Recommended VPS Sizing

- **Recommended VPS:** Ubuntu 24.04 LTS, **4 GB RAM**, **2 vCPU**, **40–80 GB NVMe SSD** (EU region recommended).
- **Minimum Viable VPS:** Ubuntu 24.04 LTS, **2 GB RAM + 2 GB swap**, **2 vCPU**, **40 GB SSD**.
- **Domain Name:** Any domain or subdomain (e.g., `invoices.yourdomain.com`) where you can manage DNS `A` records.

---

## 2. Generate SSH Key & Provision VPS

### [Local Mac] Generate an Ed25519 SSH key (if you don't already have one)
```bash
ssh-keygen -t ed25519 -C "invoicesystem-vps" -f ~/.ssh/id_ed25519_invoices
cat ~/.ssh/id_ed25519_invoices.pub
```
Paste the public key into your VPS provider's SSH Keys screen when creating the Ubuntu 24.04 LTS server.

---

## 3. Initial Server Hardening (Non-Root Admin, SSH, Firewall)

### [VPS] Connect as `root` for initial bootstrap
```bash
ssh -i ~/.ssh/id_ed25519_invoices root@<VPS_IP>
```

### [VPS] Update packages and create a non-root sudo administrator (`deploy`)
```bash
apt update && apt upgrade -y
adduser deploy
usermod -aG sudo deploy
rsync --archive --chown=deploy:deploy ~/.ssh /home/deploy
```

### [VPS] Harden SSH (key-only, no root login)
```bash
cat <<'EOF' > /etc/ssh/sshd_config.d/99-hardening.conf
PermitRootLogin no
PasswordAuthentication no
PubkeyAuthentication yes
ChallengeResponseAuthentication no
EOF
sshd -t && systemctl reload ssh
```
> **Verify before closing your root session:** Open a second terminal on your **[Local Mac]** and confirm `ssh -i ~/.ssh/id_ed25519_invoices deploy@<VPS_IP>` succeeds and `sudo whoami` returns `root`.

### [VPS] Configure UFW Firewall (Ports 22, 80, 443 ONLY)
```bash
sudo ufw default deny incoming
sudo ufw default allow outgoing
sudo ufw allow 22/tcp
sudo ufw allow 80/tcp
sudo ufw allow 443/tcp
sudo ufw allow 443/udp
sudo ufw enable
sudo ufw status verbose
```

---

## 4. Install Docker Engine, Compose v2 & `age`

### [VPS] Install official Docker Engine + Compose plugin + `age`
```bash
sudo apt-get update
sudo apt-get install -y ca-certificates curl gnupg age rclone
sudo install -m 0755 -d /etc/apt/keyrings
curl -fsSL https://download.docker.com/linux/ubuntu/gpg | sudo gpg --dearmor -o /etc/apt/keyrings/docker.gpg
sudo chmod a+r /etc/apt/keyrings/docker.gpg

echo \
  "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.gpg] \
  https://download.docker.com/linux/ubuntu $(. /etc/os-release && echo "$VERSION_CODENAME") stable" | \
  sudo tee /etc/apt/sources.list.d/docker.list > /dev/null

sudo apt-get update
sudo apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
sudo usermod -aG docker deploy
```
Log out and reconnect via SSH so group membership (`docker`) takes effect, then verify:
```bash
docker --version
docker compose version
age --version
```

---

## 5. Configure Domain DNS

At your DNS provider, create an `A` record pointing your chosen domain to the VPS IPv4 address:

| Type | Host / Name | Value | TTL |
|---|---|---|---|
| `A` | `invoices` (or `@`) | `<VPS_PUBLIC_IPV4>` | `300` |

### [Local Mac] Confirm DNS propagation before starting Caddy
```bash
dig +short invoices.yourdomain.com
```
Wait until it returns `<VPS_PUBLIC_IPV4>`.

---

## 6. Clone Repository & Configure Persistent Directories (UID 10001)

### [VPS] Clone code and prepare persistent storage owned by container `appuser` (UID `10001`)
```bash
sudo mkdir -p /opt/invoicesystem
sudo chown deploy:deploy /opt/invoicesystem
git clone <YOUR_GIT_REPO_URL> /opt/invoicesystem
cd /opt/invoicesystem
git checkout github-clean

mkdir -p uploads quarantine backups
sudo chown -R 10001:10001 uploads quarantine backups
```

---

## 7. Generate Fresh Production Secrets & Create `.env`

> **CRITICAL:** Never copy your local development `.env` to the VPS. Generate **brand-new** secrets for production (`POSTGRES_PASSWORD`, `REDIS_PASSWORD`, `SESSION_SECRET_KEY`, `ADMIN_API_KEY`, and a fresh Argon2id `APP_ADMIN_PASSWORD_HASH`).

### [VPS] Generate random secrets (run once per secret)
```bash
python3 -c "import secrets; print(secrets.token_urlsafe(32))"
```

### [VPS] Generate an Argon2id password hash (without saving plaintext in shell history)
Build the image once or use a temporary container to generate the Argon2id hash:
```bash
docker compose -f docker-compose.prod.yml --env-file .env.example build api
docker run --rm -it invoicesystem-api:latest \
  python -c "from argon2 import PasswordHasher; import getpass; print(PasswordHasher().hash(getpass.getpass('Admin password: ')))"
```

### [VPS] Create `.env` with strict permissions (`600`)
```bash
cp .env.example .env
chmod 600 .env
nano .env
```

Set these required values in `.env`:
- `APP_ENV=production`
- `APP_DOMAIN=invoices.yourdomain.com`
- `CORS_ORIGINS=https://invoices.yourdomain.com` *(or leave empty for same-origin only)*
- `POSTGRES_DB=invoice_db`
- `POSTGRES_USER=invoice_user`
- `POSTGRES_PASSWORD=<newly_generated_32_char_secret>`
- `REDIS_PASSWORD=<newly_generated_32_char_secret>`
- `APP_ADMIN_USERNAME=admin`
- `APP_ADMIN_PASSWORD_HASH='$argon2id$v=19$...'`  **(MUST be wrapped in single quotes `'...'` so Docker Compose does not interpolate `$` signs!)**
- `SESSION_SECRET_KEY=<newly_generated_32_char_secret>`
- `ADMIN_API_KEY=<newly_generated_32_char_secret>`
- `ALERT_WEBHOOK_URL=<optional_webhook_url>`

---

## 8. Build, Start Stack & Run Database Migrations

### [VPS] Validate config, build images, and start all 5 production services
```bash
cd /opt/invoicesystem
docker compose -f docker-compose.prod.yml config -q
docker compose -f docker-compose.prod.yml build
docker compose -f docker-compose.prod.yml up -d
docker compose -f docker-compose.prod.yml ps
```

### [VPS] Apply Alembic database migrations
```bash
docker compose -f docker-compose.prod.yml exec api alembic upgrade head
docker compose -f docker-compose.prod.yml exec api alembic current
```
Expected revision: `e502_unique_invoice_identity (head)`.

---

## 9. Verify HTTPS & Run Post-Deployment Smoke Test

### [Local Mac] Run the automated HTTPS smoke test
```bash
cd /Users/<your_user>/Developer/InvoiceSystem
SMOKE_TEST_USERNAME=admin .venv/bin/python scripts/smoke_test.py --url https://invoices.yourdomain.com
```
You will be prompted for the admin password without echo. Confirm all 8 checks return `[OK]` (valid TLS certificate, `/health`, `/ready`, security headers + HSTS, unauthenticated `401`, login, `/auth/me`, `/dashboard/summary`, logout, and post-logout `401`).

---

## 10. Automated Backups, Encrypted Offsite Sync & Monitoring

### [Local Mac] Generate an `age` keypair for offsite backups (KEEP PRIVATE KEY OFF THE VPS!)
```bash
brew install age
age-keygen -o ~/invoicesystem_backup_age_key.txt
chmod 600 ~/invoicesystem_backup_age_key.txt
```
- Copy the **private key** (`AGE-SECRET-KEY-...`) into your password manager and **never** store it on the VPS or inside `backups/`.
- Note the **public key** (`age1...`) — only this public key goes onto the VPS.

### [VPS] Configure `rclone` for your offsite provider (Backblaze B2 / Cloudflare R2 / S3 / Storage Box)
```bash
rclone config
# Example remote name: offsite_backups
```

### [VPS] Add cron jobs (`crontab -e` as user `deploy`)
All cron entries append stdout/stderr to `/opt/invoicesystem/cron.log` so failures are always recorded and never silently discarded (`&&` stops the chain on any error):

```cron
# Every 10 minutes: operational health check + optional webhook alert
*/10 * * * * cd /opt/invoicesystem && docker compose -f docker-compose.prod.yml exec -T api python scripts/ops_check.py >> /opt/invoicesystem/cron.log 2>&1

# Daily at 02:00 UTC: Stage 6.2 backup + verify + standalone age encryption + offsite sync
0 2 * * * cd /opt/invoicesystem && { echo "=== Backup $(date -u +\%Y-\%m-\%dT\%H:\%M:\%SZ) ==="; docker compose -f docker-compose.prod.yml exec -T api python scripts/backup.py create && docker compose -f docker-compose.prod.yml exec -T api python scripts/backup.py verify && AGE_RECIPIENT="age1<YOUR_PUBLIC_KEY>" python3 scripts/backup_encrypt.py encrypt && rclone copy /opt/invoicesystem/backups/encrypted offsite_backups:invoicesystem-backups/ || echo "[ERROR] Daily backup pipeline failed at $(date -u +\%Y-\%m-\%dT\%H:\%M:\%SZ)"; } >> /opt/invoicesystem/cron.log 2>&1

# Weekly (Sunday 03:00 UTC): isolated restore test + retention cleanup
0 3 * * 0 cd /opt/invoicesystem && { echo "=== Restore Test $(date -u +\%Y-\%m-\%dT\%H:\%M:\%SZ) ==="; docker compose -f docker-compose.prod.yml exec -T api python scripts/backup.py restore-test && docker compose -f docker-compose.prod.yml exec -T api python scripts/backup.py cleanup --execute --keep 14 || echo "[ERROR] Weekly restore-test/cleanup failed at $(date -u +\%Y-\%m-\%dT\%H:\%M:\%SZ)"; } >> /opt/invoicesystem/cron.log 2>&1
```

### [Local Mac] Periodically verify offsite encrypted backups using your private key
```bash
rclone copy offsite_backups:invoicesystem-backups/<backup_id>.tar.age /tmp/
python3 scripts/backup_encrypt.py decrypt-verify \
  --archive /tmp/<backup_id>.tar.age \
  --identity ~/invoicesystem_backup_age_key.txt
rm -f /tmp/<backup_id>.tar.age
```

---

## 11. Upgrades & Rollback Procedure

### [VPS] Safe Upgrade
```bash
cd /opt/invoicesystem
# 1. Always take a fresh backup before upgrading
docker compose -f docker-compose.prod.yml exec -T api python scripts/backup.py create
docker compose -f docker-compose.prod.yml exec -T api python scripts/backup.py verify

# 2. Pull code, rebuild, restart, and run migrations if any
git pull --ff-only
docker compose -f docker-compose.prod.yml build api worker
docker compose -f docker-compose.prod.yml up -d api worker
docker compose -f docker-compose.prod.yml exec api alembic upgrade head
```

### [VPS] Rollback
```bash
cd /opt/invoicesystem
git checkout <PREVIOUS_KNOWN_GOOD_COMMIT>
docker compose -f docker-compose.prod.yml build api worker
docker compose -f docker-compose.prod.yml up -d api worker
```
If a database rollback is required, follow the manual PostgreSQL restore procedure in [`docs/BACKUP_AND_RECOVERY.md`](BACKUP_AND_RECOVERY.md) using the pre-upgrade `.dump` file.

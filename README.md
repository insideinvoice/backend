# Inside Invoice Backend

## Quick Start

### Local Development
```bash
mvn spring-boot:run
```
Uses `application-local.yaml` — connects to Docker PostgreSQL on port 5433, backup disabled.

### Production
```bash
mvn spring-boot:run -Dspring-boot.run.profiles=prod
```
Or set in Railway: `SPRING_PROFILES_ACTIVE=prod`

---

## Database

### Profiles

| File | Profile | Database | Backup |
|------|---------|----------|--------|
| `application-local.yaml` | local | Docker PostgreSQL (localhost:5433) | Off |
| `application-prod.yaml` | prod | Neon (env vars) | On, 23:00 IST |

### Local Docker Setup

**Create container:**
```bash
docker run -d --name insideinvoice-db \
  -e POSTGRES_DB=inside_invoice \
  -e POSTGRES_USER=insideinvoice \
  -e POSTGRES_PASSWORD=YOUR_POSTGRES_PASSWORD \
  -p 5433:5432 \
  postgres:18-alpine
```

**Start/Stop container:**
```bash
docker start insideinvoice-db
docker stop insideinvoice-db
```

> No changes needed in `application.yaml` after restart. App connects automatically.

### Sync Production Data to Local

**Step 1: Dump from Neon prod (run in terminal):**
```bash
/opt/homebrew/opt/postgresql@18/bin/pg_dump "postgresql://neondb_owner:YOUR_NEON_PASSWORD@<YOUR_NEON_HOST>/neondb?sslmode=require" --no-privileges --no-owner -f /tmp/prod.sql
```

**Step 2: Drop existing tables (if any):**
```bash
PGPASSWORD=YOUR_PASSWORD psql -h localhost -p 5433 -U insideinvoice -d inside_invoice -c "DO \$\$ DECLARE r RECORD; BEGIN FOR r IN (SELECT tablename FROM pg_tables WHERE schemaname = 'public') LOOP EXECUTE 'DROP TABLE IF EXISTS ' || quote_ident(r.tablename) || ' CASCADE'; END LOOP; END \$\$;"
```

**Step 3: Restore to local Docker:**
```bash
PGPASSWORD=YOUR_PASSWORD psql -h localhost -p 5433 -U insideinvoice -d inside_invoice -f /tmp/prod.sql
```

**Step 4: Verify:**
```bash
PGPASSWORD=YOUR_PASSWORD psql -h localhost -p 5433 -U insideinvoice -d inside_invoice -c "
SELECT 'users' as t, COUNT(*) FROM users
UNION ALL SELECT 'customers', COUNT(*) FROM customers
UNION ALL SELECT 'invoices', COUNT(*) FROM invoices;
"
```

### Check Data

```bash
# Version
PGPASSWORD=YOUR_PASSWORD psql -h localhost -p 5433 -U insideinvoice -d inside_invoice -c "SELECT version();"

# Users
PGPASSWORD=YOUR_PASSWORD psql -h localhost -p 5433 -U insideinvoice -d inside_invoice -c "SELECT id, name, email FROM users;"

# Customers
PGPASSWORD=YOUR_PASSWORD psql -h localhost -p 5433 -U insideinvoice -d inside_invoice -c "SELECT id, name, email FROM customers;"

# Invoices
PGPASSWORD=YOUR_PASSWORD psql -h localhost -p 5433 -U insideinvoice -d inside_invoice -c "SELECT id, invoice_number, grand_total FROM invoices;"

# All table counts
PGPASSWORD=YOUR_PASSWORD psql -h localhost -p 5433 -U insideinvoice -d inside_invoice -c "
SELECT 'users' as t, COUNT(*) FROM users
UNION ALL SELECT 'businesses', COUNT(*) FROM businesses
UNION ALL SELECT 'customers', COUNT(*) FROM customers
UNION ALL SELECT 'products', COUNT(*) FROM products
UNION ALL SELECT 'invoices', COUNT(*) FROM invoices
UNION ALL SELECT 'invoice_items', COUNT(*) FROM invoice_items;
"
```

### Check Dump File
```bash
wc -l /tmp/prod.sql
head -20 /tmp/prod.sql
```

### Resend API Key

**Required for email functionality.**

| Variable | Description |
|----------|-------------|
| `APP_MAIL_RESEND_API_KEY` | Your Resend API key (get it from [resend.com](https://resend.com)) |

Set this environment variable when running the app, or add it to your hosting platform (Railway, Render, etc.):

```bash
export APP_MAIL_RESEND_API_KEY=re_XXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXX
```

> Note: The backend `EmailService` reads this via `@Value("${app.mail.resend-api-key:}")`, which maps to the `APP_MAIL_RESEND_API_KEY` environment variable.
### Production Environment Variables (Railway)

All credentials live as **service variables on Railway** — never in the repo.
The app reads them via strict `${...}` placeholders and refuses to boot in prod
if `DB_URL`, `DB_USERNAME`, `DB_PASSWORD` or `JWT_SECRET` are missing.

Required variables — and **where to get each one** if you don't have it:

| Variable | Where to get it |
|----------|-----------------|
| `DB_URL` · `DB_USERNAME` · `DB_PASSWORD` | [console.neon.tech](https://console.neon.tech) → project → **Connection details** (use the pooled host). You can paste the **full connection string** (`postgresql://user:pass@host/db?...`) straight into the script — it derives all three. Reset the password in the same panel if forgotten. |
| `JWT_SECRET` | No site — generate: `openssl rand -base64 48` |
| `RESEND_API_KEY` | [resend.com/api-keys](https://resend.com/api-keys) → Create |
| `GOOGLE_DRIVE_CLIENT_ID` · `GOOGLE_DRIVE_CLIENT_SECRET` | [console.cloud.google.com/apis/credentials](https://console.cloud.google.com/apis/credentials) → **OAuth 2.0 Client IDs** |
| `GOOGLE_DRIVE_REFRESH_TOKEN` | From the OAuth flow for the Drive account — easiest via [OAuth Playground](https://developers.google.com/oauthplayground) ("Use your own OAuth credentials" → run a Drive scope → copy `refresh_token`) |
| `GOOGLE_DRIVE_ROOT_FOLDER_ID` | Last path segment of your Drive folder URL: `drive.google.com/drive/folders/<ID>` |
| `BACKUP_ENCRYPTION_KEY` | No site — generate: `openssl rand -hex 32` |

### How to run the deploy script (`set-railway-secrets.py`)

Standalone, **Python 3 stdlib only** (no `pip install`). It signs in to Railway,
pushes credentials, deploys, generates a domain, health-checks the app, and
updates the frontend URL — one run.

**1. First-time setup (once per machine)**

```bash
git clone https://github.com/insideinvoice/backend.git
cd backend

cp railway-creds.env.example railway-creds.env
# open railway-creds.env and fill in your values (or fill them during the run)
```

> `railway-creds.env` is gitignored — it stays on your machine only. Never commit it.

**2. Run**

```bash
python3 set-railway-secrets.py            # full interactive run
python3 set-railway-secrets.py --dry-run  # validate + show the plan, change nothing
```

**3. What it asks (in order)**

1. **Railway sign-in** — your Railway email + API token (hidden). The token is verified against the API before anything else. (You can skip the prompts with `RAILWAY_TOKEN=... python3 set-railway-secrets.py`.)
2. **GitHub repo** — press Enter for the default `https://github.com/insideinvoice/backend.git`.
3. **Rotate any credentials now?** — `y` walks every key (shows the current value; **Enter keeps it**, typing a new value replaces it) and saves back to `railway-creds.env`.
   - **DB shortcut:** at the `DB_URL` prompt, paste the **full Neon connection string** in one go —
     `postgresql://user:pass@host/db?sslmode=require&channel_binding=require`
     — and the script derives `DB_URL` + `DB_USERNAME` + `DB_PASSWORD` automatically (no key-by-key).
4. **Target** — picks the existing Railway service for that repo, or lets you create one.
5. **Proceed?** — confirm, then it sets all variables, deploys, generates a public domain if missing, and health-checks `GET https://<domain>/api/heartbeat` until `200 {"status":"UP"}`.
6. **Frontend sync** — points `insideinvoice/ui` `.env.production` (`VITE_API_BASE_URL`) at the new domain, commits and pushes (Netlify rebuilds automatically).

**Options**

| Flag | What it does |
|------|--------------|
| `--dry-run` | Validate creds + show the plan, change nothing |
| `--no-deploy` | Set variables only (no deploy / domain / health check) |
| `--yes` | Skip confirmations (and the rotation question) |
| `--skip-frontend` | Don't update the UI repo's `.env.production` |
| `--frontend-repo URL` | Point a different UI repo at the new domain |
| `--file PATH` | Use a different creds file |

**To rotate a credential later:** edit `railway-creds.env` (or re-run and answer `y` to rotate), then run the script again — the file always wins over the Railway dashboard.

### Backup

- **Schedule:** Daily at 23:00 IST
- **Storage:** Google Drive (encrypted)
- **Retention:** 90 days
- **Encryption:** AES-256-GCM

**Restore backup:**
```bash
~/Desktop/restore-backup.sh
```

**Manual restore:**
```bash
# Decrypt
python3 -c "
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
key = bytes.fromhex('YOUR_ENCRYPTION_KEY_HEX')
data = open('backup.sql.enc','rb').read()
plain = AESGCM(key).decrypt(data[4:16], data[16:], None)
open('backup.sql','wb').write(plain)
"

# Restore to Neon
psql "$DATABASE_URL_UNPOOLED" -f backup.sql
```

### Docker Cleanup
```bash
# Remove container
docker stop insideinvoice-db && docker rm insideinvoice-db

# Remove volume (deletes all data)
docker volume rm insideinvoice-data

# Remove dump file
rm /tmp/prod.sql
```

---

## API

Base URL: `http://localhost:8080`

All protected endpoints require `Authorization: Bearer <token>`.

### Auth

**POST /auth/signup**
```json
{
  "name": "John Doe",
  "email": "john@example.com",
  "password": "password123"
}
```

**POST /auth/login**
```json
{
  "email": "john@example.com",
  "password": "password123"
}
```

### Business

**POST /business/setup**
```json
{
  "businessName": "Acme Corp",
  "gstIn": "29ABCDE1234F1Z5",
  "phone": "+919876543210",
  "email": "contact@acme.com",
  "website": "https://acme.com",
  "addressLine1": "123 Main Road",
  "city": "Bangalore",
  "state": "Karnataka",
  "country": "India",
  "pincode": "560034",
  "invoicePrefix": "ACME"
}
```

### Customers

**POST /customers**
```json
{
  "name": "Rajesh Kumar",
  "email": "rajesh@example.com",
  "phone": "+919876543210",
  "billingAddress": "456 Oak Street",
  "shippingAddress": "456 Oak Street",
  "gstIn": "29FGHI5678J2K5",
  "city": "Bangalore",
  "state": "Karnataka",
  "country": "India",
  "pincode": "560038"
}
```

### Products

**POST /products**
```json
{
  "name": "1 inch CPVC Pipe",
  "description": "Chlorinated Polyvinyl Chloride Pipe",
  "hsn": "39172390",
  "unit": "pcs",
  "rate": 580.00,
  "gstPercentage": 18.00
}
```

### Invoices

**POST /invoices**
```json
{
  "customerId": 1,
  "invoiceType": "TAX_INVOICE",
  "invoiceDate": "2026-02-18",
  "dueDate": "2026-02-28",
  "placeOfSupply": "Karnataka",
  "paymentTerms": "Net 10 Days",
  "notes": "Thank you for your business",
  "items": [
    {
      "productId": 1,
      "itemName": "1 inch CPVC Pipe",
      "hsn": "39172390",
      "qty": 20,
      "rate": 580.00,
      "gstPercentage": 18.00
    }
  ]
}
```

### Endpoints

| Endpoint | Description |
|----------|-------------|
| `POST /auth/signup` | Register user |
| `POST /auth/login` | Login |
| `POST /business/setup` | Setup business |
| `GET /business/me` | Get business |
| `POST /customers` | Create customer |
| `GET /customers` | List customers |
| `POST /products` | Create product |
| `GET /products` | List products |
| `POST /invoices` | Create invoice |
| `GET /invoices` | List invoices |
| `GET /actuator/health` | Health check |

# SpotLoc 2.0 — Operations, Migration, Security & Rollback Runbook

## 1. Architecture Overview

SpotLoc 2.0 preserves the proven 5-Reel prototype contract (`spotloc_api:app`) while upgrading the system into a modular, multi-user production platform:

- **API Service (`app/main.py` / `spotloc_api.py`)**: FastAPI 2.0 with SQLAlchemy 2.0 (PostgreSQL in production, SQLite fallback locally), Argon2id password hashing (with automatic legacy PBKDF2 upgrade on login), rotating hashed refresh tokens in `user_sessions`, DB-backed sliding-window rate limiting, HTTP security headers, and server-side RBAC Admin Analytics (`/admin` + `/api/admin/*`).
- **Persistent Worker (`app/workers/reel_worker.py`)**: Database-backed job queue supporting all 9 job stages (`queued`, `extracting`, `analyzing`, `resolving_location`, `saving_result`, `notifying`, `completed`, `partially_completed`, `failed`), atomic lease locking (`FOR UPDATE SKIP LOCKED` on PostgreSQL), stuck-job crash recovery, retries, and versioned public-Reel extraction caching (`reel_submissions`).
- **AI & Geocoding Services (`app/services/`)**: Replaceable `LocationAIProvider` (Gemini Flash default with Pydantic output validation, malformed-JSON recovery, verification guardrails, and token/cost metering), replaceable `ReelExtractorProvider` (Apify with configurable timeout, retries, and public caching), and DB-cached OpenStreetMap Nominatim geocoder exposing `match_precision` and `matched_query`.
- **Push Notifications (`app/services/notification_service.py`)**: FCM HTTP v1 sender using service account RSA JWTs, multi-device fanout (`device_tokens`), `event_id` deduplication, lock-screen address privacy masking, and invalid-token auto-deactivation.
- **Mobile App (`spotloc-mobile` v2.0.0 / Android `versionCode 9`)**: Normal App + Push Notifications as default (Modes A & B), Optional Floating Assistant (Mode C, opt-in), original 6-state animated **Pinny** mascot, original lightweight sound chimes (`res/raw/spotloc_*.wav` respecting Android DND), automatic refresh-token rotation, native `PATCH /api/reels/{reel_id}` edits, and GDPR data export.

---

## 2. CRITICAL Pre-Deployment Security Remediation (Public Git Repo)

Before pushing SpotLoc 2.0 to GitHub:
1. `spotloc.db`, `spotloc.db-shm`, and `spotloc.db-wal` were previously committed to the public `harishmaduraimani/spotloc-api` repository.
2. They have been removed from git tracking and added to `.gitignore`.
3. **Purge git history** so old commits no longer expose the legacy SQLite file:
   ```bash
   # Using git-filter-repo (recommended):
   git filter-repo --invert-paths --path spotloc.db --path spotloc.db-shm --path spotloc.db-wal
   git push --force origin main
   ```
4. **Rotate credentials**: Ask the 3 prototype test accounts to reset passwords, and rotate `SPOTLOC_SECRET_KEY`, `APIFY_TOKEN`, and `GEMINI_API_KEY` on Render.

---

## 3. Production Deployment on Render (`render.yaml`)

### Required Environment Variables
| Variable | Required | Notes |
|---|---|---|
| `SPOTLOC_ENV` | Yes | Set to `production` |
| `DATABASE_URL` | Yes | Render Managed PostgreSQL connection string (`postgres://` auto-normalized to `postgresql+psycopg://`) |
| `SPOTLOC_SECRET_KEY` | Yes | Random >= 48-char secret (required in production) |
| `APIFY_TOKEN` | Yes | Apify API token for public Instagram Reel extraction |
| `GEMINI_API_KEY` | Yes | Google Gemini API key |
| `GEMINI_MODEL` | Optional | Default: `gemini-3.1-flash-lite` |
| `SPOTLOC_EMBEDDED_WORKER` | Yes | Set `false` when deploying the dedicated `spotloc-reel-worker` service (`true` for single-service deployments) |
| `FIREBASE_SERVICE_ACCOUNT_JSON` | Recommended | Firebase service account JSON string for FCM HTTP v1 push notifications |
| `SPOTLOC_ADMIN_EMAILS` | Recommended | Comma-separated admin email addresses granted RBAC access to `/admin` |
| `SPOTLOC_SMTP_HOST`, `SPOTLOC_SMTP_FROM`, `SPOTLOC_WEB_URL` | Recommended | Enables password reset & email verification emails |

### Step-by-Step Deployment
1. Provision Render Managed PostgreSQL (`spotloc-postgres`).
2. Run schema migrations:
   ```bash
   alembic upgrade head
   ```
3. Migrate existing prototype data from backed-up SQLite (idempotent):
   ```bash
   # Dry-run first
   python scripts/migrate_sqlite_to_postgres.py \
     --source /path/to/spotloc.db \
     --target "$DATABASE_URL" \
     --dry-run

   # Execute migration
   python scripts/migrate_sqlite_to_postgres.py \
     --source /path/to/spotloc.db \
     --target "$DATABASE_URL"
   ```
4. Deploy using `render.yaml` Blueprint (starts `spotloc-api` web service with `alembic upgrade head` pre-deploy hook + `spotloc-reel-worker` background worker).
5. Verify health checks:
   - `GET https://spotloc-api.onrender.com/health` -> `{"status": "ok", "version": "2.0.0"}`
   - `GET https://spotloc-api.onrender.com/health/ready` -> `{"status": "ready", "database": "ok"}`
6. Sign into `https://spotloc-api.onrender.com/admin` with an email listed in `SPOTLOC_ADMIN_EMAILS`.

---

## 4. Enabling Firebase Cloud Messaging (FCM) on Android

1. In Firebase Console, create/open your SpotLoc project and add Android package `com.spotloc.app`.
2. Download `google-services.json` and place it at `spotloc-mobile/android/app/google-services.json`.
3. Add `implementation 'com.google.firebase:firebase-messaging:24.0.0'` in `android/app/build.gradle` (the `com.google.gms.google-services` plugin hook is already pre-wired in `build.gradle` lines 86–93, and `SpotLocPushPlugin.kt` automatically detects Firebase Messaging and registers the FCM token with `POST /api/devices/register`!).
4. Copy the Firebase Admin Service Account JSON into Render's `FIREBASE_SERVICE_ACCOUNT_JSON` environment variable.

---

## 5. Rollback Procedure

- **API / Code Rollback**: Roll back to the previous Render deployment in Render Dashboard (Zero-downtime instant redeploy). SpotLoc 2.0 preserves all v1 endpoints (`/api/auth/*`, `/api/me`, `/api/reels/*`, `/api/reel-jobs/*`, `/api/preferences`) so existing v1.1.0 APKs continue operating cleanly.
- **Database Rollback**:
  - Always take a PostgreSQL snapshot before running schema upgrades.
  - Revert latest Alembic migration with `alembic downgrade -1`.
  - Keep the backed-up legacy `spotloc.db` snapshot stored securely offline until 30 days of verified production stability.

---

## 6. How to Safely Extend SpotLoc 2.0

- **Swap AI Model**: Change `GEMINI_MODEL` env var (no code changes needed).
- **Add a New AI Provider (OpenAI / Claude / Local)**: Implement `LocationAIProvider` in `app/services/gemini_service.py` (or a new module) and register it in `get_ai_provider()`.
- **Add a New Extraction Provider**: Implement `ReelExtractorProvider` in `app/services/apify_service.py`.
- **Add Subscription Tiers / Billing**: Insert a new row in `subscription_plans` and connect Stripe/Play Billing webhook handlers to update `users.plan` + `users.subscription_status` + `audit_logs`.
- **Add New Database Entities**: Add the SQLAlchemy model to `app/database/models.py`, then run `alembic revision --autogenerate -m "describe_change"` and `alembic upgrade head`.

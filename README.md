# Autopost / Social Video Downloader

Small Flask service that monitors YouTube channels and downloads new videos as MP4 (via `yt-dlp`). Downloads can be stored locally or uploaded to a private S3 bucket. State is stored in a local SQLite DB.

## What it does

- Monitors YouTube channels (by `@handle` or channel URL) on a schedule.
- Detects new uploads and downloads them as MP4.
- Optionally uploads completed MP4s to S3 (a private bucket) and generates presigned download links.
- Keeps download/activity history in `downloader.db`.
- Exposes an HTTP JSON API and a web dashboard at `/` (with paginated tables, search, and status filters).
- Optionally cross-posts videos to **Earnon** (Feed, Show-off/Reels, or Story) using saved Earnon user accounts.

## Project files

- `main.py` - the application (API + web UI routes)
- `earnon_crypto.py` - stdlib password encryption at rest (PBKDF2-HMAC-SHA256 + HMAC stream + encrypt-then-MAC)
- `earnon_client.py` - Earnon HTTP client (`urllib3`, token cache, 401 refresh, error scrubbing, multipart & store calls)
- `earnon_store.py` - Earnon SQLite tables (`earnon_settings`, `earnon_accounts`, `earnon_jobs`), settings, caption rendering, queue helpers
- `earnon_worker.py` - background Earnon upload/post queue worker (S3 multipart resume, eligibility checks, cooldown/daily-limit deferrals, ambiguity recovery)
- `earnon_thumbnail.py` - picks the best video frame as the thumbnail (`ffmpeg`)
- `earnon_routes.py` - `/earnon/*` JSON API endpoints
- `templates/index.html` - web UI page (served at `/`)
- `static/style.css`, `static/app.js` - UI styles and browser logic
- `.env` - local configuration/credentials (created; fill in as needed)
- `requirements.txt` - Python dependencies
- `.gitignore` - ignores secrets/runtime data
- `downloader.db` - SQLite DB (created at runtime; runs in WAL mode with indexes on `downloads` and `activities` for fast paginated queries; also holds `earnon_settings`, `earnon_accounts`, and `earnon_jobs`)
- `.earnon_secret` - auto-generated local key for encrypting Earnon passwords (created on first use, mode `0600`, gitignored)
- `downloads/` - downloaded files (created at runtime)

## Requirements

- **Python 3.11+** (`yt-dlp` dropped Python 3.10; **3.12 recommended**)
- `ffmpeg` installed and on `PATH` (required for MP4 merge)
- (Recommended, for reliable YouTube extraction) `node` (or `deno`/`bun`) so `yt-dlp` can solve YouTube's JS challenges; auto-detected on `PATH` or in `~/.local/bin` / `~/.bun/bin`
- (Optional, for S3) an AWS S3 bucket and credentials

## Setup

If `python3 --version` is 3.10 or older, create the virtualenv with Python 3.12 (via `uv`, or `python3.12 -m venv .venv` if your distro's venv package is installed):

```bash
cd /home/eshare/wordpress-6.8.1/furqan/movie/autopost

# Option A: using uv (works on machines with Python 3.10 as system python)
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -r requirements.txt

# Option B: standard python3.12 venv
# python3.12 -m venv .venv
# source .venv/bin/activate
# pip install -r requirements.txt

source .venv/bin/activate
```

Install ffmpeg (Ubuntu/Debian):

```bash
sudo apt-get update
sudo apt-get install -y ffmpeg
```

## Configure environment

Edit `.env` as needed.

`main.py` auto-loads `.env` from the `autopost/` folder on startup (via `python-dotenv`).  
You can also export variables manually if you prefer:

```bash
set -a; source .env; set +a
```

### `.env` fields

```env
# Environment: development/dev/local/test = local storage, production/prod = S3 storage
APP_ENV=development

# S3 storage (required when APP_ENV=production). Ignored for local storage in dev.
S3_BUCKET=
AWS_DEFAULT_REGION=ap-south-1

# AWS credentials (needed when APP_ENV=production, unless using IAM role/profile)
AWS_ACCESS_KEY_ID=
AWS_SECRET_ACCESS_KEY=
# AWS_SESSION_TOKEN=

# App behavior
# true = delete local MP4 after successful S3 upload; false = keep local copy
DELETE_LOCAL_AFTER_UPLOAD=true

# Optional Earnon overrides (can also be configured in the portal UI)
# EARNON_BASE_URL=https://dev.earnon.ai/api      # used when portal env_mode=auto
# EARNON_DEV_BASE_URL=https://dev.earnon.ai/api
# EARNON_PROD_BASE_URL=https://earnon.ai/api
# EARNON_LOCAL_BASE_URL=http://127.0.0.1:8000/api
# EARNON_SECRET_KEY_FILE=/path/to/secret        # defaults to autopost/.earnon_secret (auto-created, 0600)
```

## Run

```bash
cd /home/eshare/wordpress-6.8.1/furqan/movie/autopost
source .venv/bin/activate
python main.py
```

The server starts on:

- `http://0.0.0.0:5000`
- **Web UI (dashboard)**: open `http://localhost:5000/` in a browser. From it you can add/pause/resume/remove monitored channels, run manual downloads, and view download and activity history.

## Quick checks

```bash
curl http://localhost:5000/health
curl http://localhost:5000/dashboard
```

Expected fresh-run response (normal, dev/local storage):
- `/health` shows `"status": "ok"`, `"scheduler_running": true`, `"env": "development"`, `"storage_mode": "local"`
- `s3_enabled` is `false` in dev (local storage is used)
- `/dashboard` shows zero totals and some `null` sum fields when there is no data yet (SQLite `SUM` over no rows returns `null`)

Example:

```json
{"accounts":{"active":null,"total":0},"activities":0,"bucket":null,"downloads":{"failed":null,"in_s3":null,"successful":null,"total":0,"total_bytes":null},"env":"development","s3_enabled":false,"storage_mode":"local","success":true}
{"bucket_configured":false,"env":"development","s3_enabled":false,"scheduler_running":true,"status":"ok","storage_mode":"local"}
```

## API

- `GET /health` - health/status
- `GET /dashboard` - summary counts
- `POST /accounts` - add a monitored YouTube account
  - body: `{"handle":"@ChannelHandle","quality":"best","interval_minutes":30}`
  - `quality`: `"best"` or a height like `"720"`
  - `interval_minutes`: `15` to `1440`
- `GET /accounts` - list accounts
- `POST /accounts/<id>/toggle` - pause/resume account
- `DELETE /accounts/<id>` - remove account (keeps download/activity history)
- `POST /download` - manual download
  - body: `{"url":"https://www.youtube.com/watch?v=...","quality":"best"}`
  - optional Earnon fields: `"earnon_account_id"` (saved Earnon mapping ID, or `"none"` to explicitly skip Earnon) and `"earnon_destination"` (`"feed"`, `"show-off"`, or `"story"`). Invalid mapping IDs are rejected with `400` before downloading. Response body is unchanged.
  - supported hosts: YouTube, Instagram, Facebook, `fb.watch`
- `GET /` - web UI dashboard
- `GET /downloads` - download history (paginated)
- `GET /downloads/<id>/link` - presigned S3 link (or local-file status)
- `GET /downloads/<id>/file` - download a locally stored file
- `GET /activities?limit=100` - activity/audit log (paginated; `limit` still supported)

### Pagination

`GET /accounts`, `GET /downloads`, and `GET /activities` support server-side pagination:

- `page` (1-based, default `1`)
- `per_page` (default `50` for `/accounts` and `/downloads`, `100` for `/activities`; min `1`, max `500`). `limit` is accepted as an alias for `per_page`, and `offset` can be used instead of `page`.
- Optional filters:
  - `/accounts`: `status` (`active` or `paused`), `q` (handle/URL search)
  - `/downloads`: `status` (`downloaded`, `queued`, `failed`, `s3_failed`), `platform`, `account_id`, `q` (title/URL search)
  - `/activities`: `status` (`success`, `started`, `failed`), `event_type`, `account_id`, `q` (message search)

Every paginated response keeps its original list key (`accounts`, `downloads`, or `activities`) and also includes a `pagination` object:

```json
{
  "success": true,
  "downloads": [ ... ],
  "pagination": {
    "page": 2,
    "per_page": 20,
    "total": 137,
    "total_pages": 7,
    "count": 20,
    "has_prev": true,
    "has_next": true
  }
}
```

Example:

```bash
curl 'http://localhost:5000/downloads?page=1&per_page=20&status=downloaded'
curl 'http://localhost:5000/activities?page=2&limit=50'
```

The web UI uses server-side pagination for the accounts, downloads, and activity tables (page numbers, Prev/Next, per-page selector, search, and status filters). Each table keeps its own current page and filters during the 20-second auto-refresh.

### Example: add a monitored channel

```bash
curl -X POST http://localhost:5000/accounts \
  -H 'Content-Type: application/json' \
  -d '{"handle":"@SomeChannel","quality":"best","interval_minutes":30}'
```

### Example: manual download

```bash
curl -X POST http://localhost:5000/download \
  -H 'Content-Type: application/json' \
  -d '{"url":"https://www.youtube.com/watch?v=VIDEO_ID","quality":"best"}'
```

## Earnon cross-posting

Earnon integration is **opt-in and OFF by default**:
- Existing downloads are never auto-backfilled.
- The master switch (**Auto-post new channel videos**) starts OFF and turns ON when you link a YouTube channel to an Earnon user (with auto-post enabled for that mapping). The channel is then checked immediately. Turn the switch off to stop auto-posting for every channel.
- Pausing a channel stops its checks and holds its queued auto-posts until you resume it; resuming also checks the channel immediately; removing a channel cancels them. Manual posts are not affected.
- No requests are sent to Earnon on startup or page load.
- Nothing is auto-posted for unmapped YouTube channels or unmapped manual downloads.

### Portal workflow
1. Open the **Earnon integration** panel on `/`.
2. Click **+ Add Earnon user** (or **Map** on a row in Monitored Accounts):
   - Optionally link a monitored YouTube channel (`None` = standalone/manual-only user).
   - Enter Earnon `email` and `password` (password field is never pre-filled; on edit, leave blank to keep the saved password).
   - Pick a default destination: **Feed**, **Show-off (Reels)**, or **Story** — one destination per post.
   - Optional **Advanced options**: Earnon channel (`Load channels` calls `get-channel-list` for a saved user), price (USD, `0` = free), adult flag, auto-post enabled for this mapping.
   - Click **Save & Fetch User**. The server signs in with those explicit credentials, fetches `GET /user` and `GET /v1/posts/create-post-check`, and **only saves after verification succeeds**. Failed verification never changes stored credentials.
   - Use **Verify** / **Test connection** to refresh profile, creator status, remaining daily posts, and cooldown/eligibility info on demand.
3. Environment selection in the portal:
   - `auto` — uses `APP_ENV`: `production` → `EARNON_PROD_BASE_URL` / `https://earnon.ai/api`, otherwise `EARNON_DEV_BASE_URL` / `https://dev.earnon.ai/api` (and `EARNON_BASE_URL` overrides in `auto` if set).
   - `dev`, `prod`, `local`, or `custom` — explicit override applied immediately at runtime.
4. **Caption template**: supports `{title}`, `{video_url}`, `{channel}`; captions are capped at 500 characters while preserving the video URL.
5. **Manual downloads**: pick an Earnon account (destination defaults to that mapping's destination) or **Do not post to Earnon**. When master auto-post is ON, submitting with no account selected is blocked with a prompt to map an account or choose *Do not post to Earnon*.
6. **Post to Earnon** button on any `downloaded` row posts on demand (with duplicate protection and a *Post anyway* option). **Earnon queue** opens a paginated job list with Retry/Cancel and links to published posts.

### How posting works
- Multipart upload to Earnon's S3: `init` (`post_type`: `"post"` for Feed/Story, `"show-off"` for Show-off) → presigned PUT per part (fresh URL per part, `ETag` quotes stripped) → `complete` returns `attachmentID`. Progress (`uploadId`, `key`, completed parts, `attachment_id`) is checkpointed in SQLite so retries resume instead of re-uploading, and never call `complete` twice once `attachment_id` exists. Videos already in S3 are streamed via ranged `GetObject`; local files are read from disk.
- **Thumbnails**: before a Feed or Show-off post is created, 6 evenly spaced frames are taken with `ffmpeg`, the clearest one is chosen automatically and uploaded to Earnon as the video's thumbnail. If this fails the job retries; it is not posted without a thumbnail. Stories are posted without one.
- Store endpoints (Bearer token, one automatic token refresh on HTTP 401):
  - `feed` → `POST /v1/posts/store/post` (`content_type: "video"`, `attachments: [{attachmentID}]`)
  - `show-off` → `POST /v1/posts/store/show-off` (`content_type: "show-off"`, `attachmentID`)
  - `story` → `POST /v1/create-story` (`attachmentID`, `postExpireDate` = now + 24h UTC)
- Eligibility (`create-post-check`) is checked before uploading. Cooldowns and daily limits defer the job (`status=retry` with `defer_reason`, **without** burning `attempts`). Transient errors retry with backoff up to `max_attempts`.
- Ambiguous failures (network timeout/5xx after sending a store request): Feed/Show-off non-adult jobs search `GET /users/{username}/posts` (`media_type=video` or `reels`) by `attachmentID` to recover an already-created post instead of duplicating it. **Stories and adult posts are never blind-auto-retried** after ambiguous failures — they are marked `failed` with a note to check Earnon before clicking Retry.
- Passwords are encrypted with a local key (`.earnon_secret` or `EARNON_SECRET_KEY_FILE`). Passwords, JWTs, and S3 presigned signatures are scrubbed from API responses, activity logs, and stored job errors.

### Earnon API endpoints

- `GET /earnon/settings` / `POST /earnon/settings` — master toggle, environment (`env_mode`, `local_base_url`, `custom_base_url`), `caption_template`, `max_attempts`; response `{success, settings, stats}`
- `GET /earnon/accounts` — list saved Earnon users (`{success, accounts, count}`; never returns passwords)
- `POST /earnon/accounts` — verify & save new mapping (`email`, `password`, optional `account_id`, `destination`, `channel_id`, `price`, `is_adult`, `active`); returns `409` with `code: "mapping_exists"` and `existing_id` if YouTube channel already mapped
- `POST` or `PUT /earnon/accounts/<id>` — verify & update mapping (blank `password` keeps saved password; failed verification leaves row unchanged)
- `POST /earnon/accounts/<id>/verify` — re-check saved credentials, profile, and eligibility
- `DELETE /earnon/accounts/<id>` — remove mapping (409 if it has active jobs; historical jobs kept)
- `GET /earnon/accounts/<id>/channels` — Earnon channels for that user (`{success, channels}`)
- `POST /earnon/downloads/<id>/post` — body `{"earnon_account_id": 1, "destination": "feed", "force": false}` → queues job (409 with `code: "already_posted"` if already posted to that user+destination)
- `POST /earnon/jobs/<id>/retry` — requeue a `failed` or `cancelled` job (reuses completed upload/`attachment_id`)
- `POST /earnon/jobs/<id>/cancel` — cancel an active job
- `GET /earnon/status?download_ids=1,2,3` — `{success, by_download: {"1": [...]}, summary}`
- `GET /earnon/jobs` — paginated queue (`page`, `per_page`, `status` incl. `active`, `destination`, `download_id`, `earnon_account_id`, `q`)

## Storage behavior

Storage is selected by `APP_ENV`:

- `APP_ENV=development` (or `dev`/`local`/`test`): **local storage only**. Downloads are saved under `downloads/`. S3 is not used.
- `APP_ENV=production` (or `prod`): **S3 storage**. `S3_BUCKET` + AWS credentials must be configured. On startup the app checks the bucket; uploads go to S3 and the local file is deleted after a successful upload by default (`DELETE_LOCAL_AFTER_UPLOAD=true`).
- In production, if S3 upload fails, the download is marked `s3_failed` and the local file is kept.
- In production, a missing `S3_BUCKET` causes startup/download to fail with a clear configuration error (to avoid silently falling back to local disk).

## Notes / limitations

- No API authentication/authorization; do not expose this service publicly as-is.
- Scheduler runs in-process. Run a single process (avoid multiple Gunicorn workers) to prevent duplicate checks.
- `monitor_due_accounts` runs every 5 minutes; each account is checked only when its `interval_minutes` has elapsed.
- `yt-dlp` and platform behavior change over time; keep `yt-dlp` updated (`.venv/bin/python -m pip install -U yt-dlp yt-dlp-ejs` or `uv pip install --python .venv/bin/python -U yt-dlp yt-dlp-ejs`). Do not run on Python 3.10.
- Channel URL monitoring supports channel URLs ending in `/videos`, `/shorts`, or `/streams` (default `/videos`). Channel handles/IDs are parsed cleanly (no `/shorts/videos` URLs).
- Failed downloads are retried automatically on later checks (up to 3 attempts per video). Each download uses its own subfolder under `downloads/` so files never collide.

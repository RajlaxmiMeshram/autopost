"""
Database storage, settings and job/account helpers for Earnon integration.

No network calls happen in this module (except none at all — HTTP lives in
earnon_client.py / earnon_worker.py). Dependencies from main.py (db context
manager, log_activity, now_utc, app env) are injected via `configure()` so
there is no circular import and tests can point `main.DB_PATH` at temp DBs.
"""

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

from earnon_client import EarnonApiError, validate_base_url
from earnon_crypto import decrypt_password, encrypt_password

DESTINATIONS = ("feed", "show-off", "story")
DESTINATION_LABELS = {
    "feed": "Feed",
    "show-off": "Show-off (Reels)",
    "story": "Story (24h)",
}
ACTIVE_JOB_STATUSES = ("queued", "uploading", "retry")
TERMINAL_JOB_STATUSES = ("posted", "failed", "cancelled")

DEFAULT_LOCAL_BASE_URL = "http://127.0.0.1:8000/api"
DEFAULT_DEV_BASE_URL = "https://dev.earnon.ai/api"
DEFAULT_PROD_BASE_URL = "https://earnon.ai/api"
DEFAULT_CAPTION_TEMPLATE = "{title}\n\n{video_url}"

DEFAULT_SETTINGS = {
    "enabled": "0",
    "env_mode": "auto",
    "local_base_url": DEFAULT_LOCAL_BASE_URL,
    "custom_base_url": "",
    "caption_template": DEFAULT_CAPTION_TEMPLATE,
    "max_attempts": "5",
}

_RUNTIME = {
    "db": None,
    "log_activity": None,
    "now_utc": None,
    "app_env": None,
}


def configure(db, log_activity, now_utc, app_env=None):
    _RUNTIME["db"] = db
    _RUNTIME["log_activity"] = log_activity
    _RUNTIME["now_utc"] = now_utc
    _RUNTIME["app_env"] = app_env


def _db():
    if _RUNTIME["db"] is None:
        raise RuntimeError("earnon_store is not configured with a db() provider.")
    return _RUNTIME["db"]


def _app_env():
    if _RUNTIME["app_env"] is not None:
        return str(_RUNTIME["app_env"]())
    return os.getenv("APP_ENV", "development")


def _log_activity(event_type, status, message, account_id=None, download_id=None, metadata=None):
    if _RUNTIME["log_activity"] is not None:
        try:
            _RUNTIME["log_activity"](
                event_type,
                status,
                message,
                account_id=account_id,
                download_id=download_id,
                metadata=metadata or {},
            )
        except TypeError:
            _RUNTIME["log_activity"](
                event_type, status, message, account_id, download_id, metadata or {}
            )


# ---------------------------------------------------------------------------
# Time helpers (ISO 8601 UTC strings, uniformly formatted for SQL comparison)
# ---------------------------------------------------------------------------

def utc_now():
    return datetime.now(timezone.utc)


def to_iso(dt):
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


def now_iso():
    return to_iso(utc_now())


def iso_after(seconds):
    return to_iso(utc_now() + timedelta(seconds=float(seconds)))


def parse_iso(value):
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def iso_from_timestamp(ts):
    return to_iso(datetime.fromtimestamp(float(ts), tz=timezone.utc))


def story_expire_utc(now=None):
    dt = (now or utc_now()) + timedelta(hours=24)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def seconds_until(value):
    dt = parse_iso(value)
    if dt is None:
        return 0
    return max(0, int((dt - utc_now()).total_seconds()))


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

def initialize_earnon_database(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS earnon_settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS earnon_accounts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_id INTEGER REFERENCES accounts(id) ON DELETE SET NULL,
            label TEXT,
            email TEXT NOT NULL,
            password_enc TEXT NOT NULL,
            destination TEXT NOT NULL DEFAULT 'feed',
            channel_id INTEGER,
            price REAL NOT NULL DEFAULT 0,
            is_adult INTEGER NOT NULL DEFAULT 0,
            active INTEGER NOT NULL DEFAULT 1,
            earnon_user_id INTEGER,
            earnon_username TEXT,
            earnon_name TEXT,
            earnon_avatar TEXT,
            email_verified INTEGER,
            two_factor_enabled INTEGER,
            is_creator INTEGER,
            can_post INTEGER,
            posts_remaining_today INTEGER,
            eligibility_note TEXT,
            last_verified_at TEXT,
            last_error TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS earnon_jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            download_id INTEGER NOT NULL,
            earnon_account_id INTEGER REFERENCES earnon_accounts(id) ON DELETE SET NULL,
            earnon_user_id INTEGER,
            earnon_username TEXT,
            earnon_base_url TEXT NOT NULL,
            destination TEXT NOT NULL,
            source TEXT NOT NULL DEFAULT 'manual',
            status TEXT NOT NULL DEFAULT 'queued',
            caption TEXT NOT NULL DEFAULT '',
            channel_id INTEGER,
            price REAL NOT NULL DEFAULT 0,
            is_adult INTEGER NOT NULL DEFAULT 0,
            upload_id TEXT,
            upload_key TEXT,
            parts_json TEXT NOT NULL DEFAULT '{}',
            attachment_id TEXT,
            thumbnail_key TEXT,
            earnon_post_id INTEGER,
            post_url TEXT,
            post_status TEXT,
            attempts INTEGER NOT NULL DEFAULT 0,
            max_attempts INTEGER NOT NULL DEFAULT 5,
            next_retry_at TEXT,
            defer_until TEXT,
            defer_reason TEXT,
            last_error TEXT,
            result_note TEXT,
            locked_at TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            posted_at TEXT
        )
    """)

    # Migration for databases created before thumbnails were added.
    job_columns = {r["name"] for r in conn.execute("PRAGMA table_info(earnon_jobs)").fetchall()}
    if "thumbnail_key" not in job_columns:
        conn.execute("ALTER TABLE earnon_jobs ADD COLUMN thumbnail_key TEXT")

    statements = (
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_earnon_accounts_channel "
        "ON earnon_accounts(account_id) WHERE account_id IS NOT NULL",
        "CREATE INDEX IF NOT EXISTS idx_earnon_jobs_status_retry "
        "ON earnon_jobs(status, next_retry_at)",
        "CREATE INDEX IF NOT EXISTS idx_earnon_jobs_download "
        "ON earnon_jobs(download_id, id DESC)",
        "CREATE INDEX IF NOT EXISTS idx_earnon_jobs_account "
        "ON earnon_jobs(earnon_account_id)",
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_earnon_jobs_inflight "
        "ON earnon_jobs(download_id, earnon_account_id, destination) "
        "WHERE status IN ('queued', 'uploading', 'retry')",
    )
    for sql in statements:
        conn.execute(sql)

    ts = now_iso()
    for key, value in DEFAULT_SETTINGS.items():
        conn.execute(
            "INSERT OR IGNORE INTO earnon_settings (key, value, updated_at) VALUES (?, ?, ?)",
            (key, value, ts),
        )
    conn.commit()


# ---------------------------------------------------------------------------
# Settings & base URL resolution
# ---------------------------------------------------------------------------

def get_raw_settings(conn=None):
    def _fetch(c):
        rows = c.execute("SELECT key, value FROM earnon_settings").fetchall()
        merged = dict(DEFAULT_SETTINGS)
        for r in rows:
            merged[r["key"]] = r["value"]
        if not merged.get("local_base_url"):
            merged["local_base_url"] = os.getenv("EARNON_LOCAL_BASE_URL", DEFAULT_LOCAL_BASE_URL)
        return merged

    if conn is not None:
        return _fetch(conn)
    with _db()() as c:
        return _fetch(c)


def _to_bool(value, default=False):
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    s = str(value).strip().lower()
    if s in ("1", "true", "yes", "on"):
        return True
    if s in ("0", "false", "no", "off", ""):
        return False
    raise ValueError(f"Invalid boolean value: {value!r}")


def save_settings(data, conn=None):
    if not isinstance(data, dict):
        raise ValueError("Settings payload must be a JSON object.")

    raw = get_raw_settings(conn)
    updates = {}

    if "enabled" in data:
        updates["enabled"] = "1" if _to_bool(data.get("enabled"), False) else "0"

    if "env_mode" in data:
        mode = str(data.get("env_mode") or "auto").strip().lower()
        aliases = {"development": "dev", "production": "prod", "local_dev": "local"}
        mode = aliases.get(mode, mode)
        if mode not in ("auto", "dev", "prod", "local", "custom"):
            raise ValueError("env_mode must be one of: auto, dev, prod, local, custom.")
        updates["env_mode"] = mode

    for key in ("local_base_url", "custom_base_url"):
        if key in data:
            val = str(data.get(key) or "").strip().rstrip("/")
            if val:
                val = validate_base_url(val)
            updates[key] = val

    if "caption_template" in data:
        tpl = str(data.get("caption_template") or "")
        tpl = tpl.replace("\r\n", "\n").strip("\n")
        if not tpl.strip():
            raise ValueError("Caption template cannot be empty.")
        if len(tpl) > 1000:
            raise ValueError("Caption template must be 1000 characters or fewer.")
        updates["caption_template"] = tpl

    if "max_attempts" in data:
        try:
            ma = int(data.get("max_attempts"))
        except (TypeError, ValueError):
            raise ValueError("max_attempts must be an integer between 1 and 20.") from None
        if ma < 1 or ma > 20:
            raise ValueError("max_attempts must be between 1 and 20.")
        updates["max_attempts"] = str(ma)

    candidate = dict(raw)
    candidate.update(updates)
    eff_mode = candidate.get("env_mode", "auto")
    if eff_mode == "custom":
        custom_url = candidate.get("custom_base_url") or ""
        if not custom_url:
            raise ValueError("Enter a custom Earnon API URL when environment mode is 'custom'.")
        validate_base_url(custom_url)
    if eff_mode == "local":
        loc = candidate.get("local_base_url") or os.getenv("EARNON_LOCAL_BASE_URL", DEFAULT_LOCAL_BASE_URL)
        validate_base_url(loc)

    ts = now_iso()

    def _write(c):
        for k, v in updates.items():
            c.execute(
                "INSERT INTO earnon_settings (key, value, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                (k, v, ts),
            )
        c.commit()

    if conn is not None:
        _write(conn)
    else:
        with _db()() as c:
            _write(c)

    return public_settings()


def resolve_earnon_base_url(raw_settings=None, app_env=None):
    s = raw_settings if raw_settings is not None else get_raw_settings()
    mode = (s.get("env_mode") or "auto").strip().lower()

    dev_default = os.getenv("EARNON_DEV_BASE_URL", "").strip() or DEFAULT_DEV_BASE_URL
    prod_default = os.getenv("EARNON_PROD_BASE_URL", "").strip() or DEFAULT_PROD_BASE_URL
    local_default = (
        s.get("local_base_url")
        or os.getenv("EARNON_LOCAL_BASE_URL", "").strip()
        or DEFAULT_LOCAL_BASE_URL
    )

    if mode == "local":
        url = local_default
    elif mode == "custom":
        url = (s.get("custom_base_url") or "").strip()
        if not url:
            raise ValueError("Custom Earnon API URL is empty. Save settings with a valid custom URL.")
    elif mode == "dev":
        url = dev_default
    elif mode == "prod":
        url = prod_default
    else:  # auto
        explicit = os.getenv("EARNON_BASE_URL", "").strip()
        if explicit:
            url = explicit
        else:
            env = (app_env or _app_env() or "development").strip().lower()
            url = prod_default if env in ("production", "prod") else dev_default

    return validate_base_url(url)


def public_settings(raw_settings=None):
    s = raw_settings if raw_settings is not None else get_raw_settings()
    try:
        ma = int(s.get("max_attempts") or 5)
    except (TypeError, ValueError):
        ma = 5
    ma = max(1, min(ma, 20))

    app_env = _app_env()
    base_url = None
    base_url_error = None
    try:
        base_url = resolve_earnon_base_url(s, app_env=app_env)
    except ValueError as exc:
        base_url_error = str(exc)

    return {
        "enabled": str(s.get("enabled", "0")) == "1",
        "env_mode": s.get("env_mode", "auto"),
        "local_base_url": s.get("local_base_url") or os.getenv("EARNON_LOCAL_BASE_URL", DEFAULT_LOCAL_BASE_URL),
        "custom_base_url": s.get("custom_base_url", ""),
        "caption_template": s.get("caption_template", DEFAULT_CAPTION_TEMPLATE),
        "max_attempts": ma,
        "base_url": base_url,
        "base_url_error": base_url_error,
        "app_env": app_env,
        "defaults": {
            "dev": os.getenv("EARNON_DEV_BASE_URL", "").strip() or DEFAULT_DEV_BASE_URL,
            "prod": os.getenv("EARNON_PROD_BASE_URL", "").strip() or DEFAULT_PROD_BASE_URL,
            "local": os.getenv("EARNON_LOCAL_BASE_URL", "").strip() or DEFAULT_LOCAL_BASE_URL,
        },
    }


# ---------------------------------------------------------------------------
# Caption rendering
# ---------------------------------------------------------------------------

def render_caption(template, title, video_url, channel_handle=None):
    tpl = template or DEFAULT_CAPTION_TEMPLATE
    clean_title = " ".join(str(title or "Video").split()) or "Video"
    url = str(video_url or "").strip()
    channel = str(channel_handle or "").strip()
    if channel and not channel.startswith("@"):
        channel = "@" + channel

    text = (
        tpl.replace("{title}", clean_title)
        .replace("{video_url}", url)
        .replace("{channel}", channel)
        .replace("\r\n", "\n")
    )
    while "\n\n\n" in text:
        text = text.replace("\n\n\n", "\n\n")
    text = text.strip()

    limit = 500
    if len(text) <= limit:
        return text

    # Preserve the video URL inside the 500-char cap when it was included.
    if url and url in text:
        body_only = text.replace(url, "").strip()
        budget = limit - len(url) - 3  # ellipsis + blank line separation
        if budget > 20 and len(body_only) > budget:
            body_only = body_only[: budget - 1].rstrip() + "…"
            return (body_only + "\n\n" + url)[:limit]
        text = text[:limit]
        if url not in text:
            cut = text[: limit - len(url) - 2].rstrip() + "\n\n"
            return (cut + url)[:limit]
        return text

    return text[: limit - 1].rstrip() + "…"


# ---------------------------------------------------------------------------
# Account (mapping) helpers
# ---------------------------------------------------------------------------

def _opt_bool(value):
    if value is None:
        return None
    return bool(value)


def serialize_account(row, youtube_handle=None):
    d = dict(row)
    acct_id = d.get("account_id")
    if youtube_handle is None and acct_id is not None:
        with _db()() as c:
            r = c.execute("SELECT handle FROM accounts WHERE id = ?", (acct_id,)).fetchone()
            youtube_handle = r["handle"] if r else None

    return {
        "id": d["id"],
        "account_id": acct_id,
        "youtube_handle": youtube_handle,
        "label": d.get("label"),
        "email": d["email"],
        "has_password": bool(d.get("password_enc")),
        "destination": d.get("destination") or "feed",
        "channel_id": d.get("channel_id"),
        "price": float(d.get("price") or 0),
        "is_adult": bool(d.get("is_adult")),
        "active": bool(d.get("active")),
        "earnon_user_id": d.get("earnon_user_id"),
        "earnon_username": d.get("earnon_username"),
        "earnon_name": d.get("earnon_name"),
        "earnon_avatar": d.get("earnon_avatar"),
        "email_verified": _opt_bool(d.get("email_verified")),
        "two_factor_enabled": _opt_bool(d.get("two_factor_enabled")),
        "is_creator": _opt_bool(d.get("is_creator")),
        "can_post": _opt_bool(d.get("can_post")),
        "posts_remaining_today": d.get("posts_remaining_today"),
        "eligibility_note": d.get("eligibility_note"),
        "last_verified_at": d.get("last_verified_at"),
        "last_error": d.get("last_error"),
        "created_at": d.get("created_at"),
        "updated_at": d.get("updated_at"),
    }


def get_account_row(earnon_account_id, conn=None):
    if conn is not None:
        r = conn.execute("SELECT * FROM earnon_accounts WHERE id = ?", (earnon_account_id,)).fetchone()
        return r
    with _db()() as c:
        return c.execute("SELECT * FROM earnon_accounts WHERE id = ?", (earnon_account_id,)).fetchone()


def get_account_row_for_youtube(account_id, conn=None, active_only=True):
    sql = "SELECT * FROM earnon_accounts WHERE account_id = ?"
    if active_only:
        sql += " AND active = 1"
    sql += " ORDER BY id DESC LIMIT 1"
    if conn is not None:
        return conn.execute(sql, (account_id,)).fetchone()
    with _db()() as c:
        return c.execute(sql, (account_id,)).fetchone()


def list_accounts():
    with _db()() as c:
        rows = c.execute("""
            SELECT ea.*, a.handle AS yt_handle
            FROM earnon_accounts ea
            LEFT JOIN accounts a ON a.id = ea.account_id
            ORDER BY ea.id DESC
        """).fetchall()
        items = []
        for r in rows:
            d = dict(r)
            items.append(serialize_account(d, youtube_handle=d.get("yt_handle")))
        return items


def apply_user_snapshot(earnon_account_id, user, eligibility=None, error_text=None):
    """Cache GET /user and create-post-check info onto an earnon_accounts row."""
    ts = now_iso()

    def _opt_b(v):
        if v is None:
            return None
        return 1 if v else 0

    fields = {
        "last_verified_at": ts,
        "updated_at": ts,
        "last_error": error_text[:500] if error_text else None,
    }

    if user:
        email_verified = user.get("email_verified_at") is not None
        enable_2fa = user.get("enable_2fa")
        two_factor = None
        if isinstance(enable_2fa, bool):
            two_factor = enable_2fa
        elif enable_2fa is not None:
            try:
                two_factor = int(enable_2fa) != 0
            except (TypeError, ValueError):
                two_factor = str(enable_2fa).strip().lower() in ("true", "yes", "enabled")

        fields.update({
            "earnon_user_id": user.get("id"),
            "earnon_username": user.get("username"),
            "earnon_name": user.get("name"),
            "earnon_avatar": user.get("avatar"),
            "email_verified": _opt_b(email_verified),
            "two_factor_enabled": _opt_b(two_factor),
        })

    if eligibility is not None:
        reason = eligibility.get("reason")
        can_post = eligibility.get("can_post")
        remaining = eligibility.get("posts_remaining_today")
        if remaining is None and eligibility.get("posts_created_today") is not None and eligibility.get("max_posts_per_day") is not None:
            try:
                remaining = max(0, int(eligibility["max_posts_per_day"]) - int(eligibility["posts_created_today"]))
            except (TypeError, ValueError):
                remaining = None

        note = eligibility.get("message") or ""
        if reason and reason not in str(note):
            note = f"{note} ({reason})".strip() if note else str(reason)

        fields.update({
            "is_creator": _opt_b(eligibility.get("is_creator")),
            "can_post": _opt_b(can_post),
            "posts_remaining_today": remaining if remaining is not None else None,
            "eligibility_note": str(note)[:500] if note else None,
        })

    with _db()() as c:
        cols = ", ".join(f"{k} = ?" for k in fields.keys())
        params = list(fields.values()) + [earnon_account_id]
        c.execute(f"UPDATE earnon_accounts SET {cols} WHERE id = ?", params)
        c.commit()


def record_account_error(earnon_account_id, message):
    with _db()() as c:
        c.execute(
            "UPDATE earnon_accounts SET last_error = ?, updated_at = ? WHERE id = ?",
            (str(message or "")[:500], now_iso(), earnon_account_id),
        )
        c.commit()


def fetch_user_and_eligibility(client):
    """Sign in (cached token ok), fetch GET /user + create-post-check.

    Returns (user_dict, eligibility_dict_or_None, eligibility_error_or_None).
    Raises EarnonApiError on auth/profile failure (caller decides HTTP status).
    """
    client.get_token()
    user = client.get_me()
    eligibility = None
    elig_error = None
    try:
        eligibility = client.create_post_check()
    except EarnonApiError as exc:
        # Profile worked, eligibility probe failed — still return user info + hint.
        elig_error = exc.message
        if exc.code == "requires_2fa":
            raise
    return user, eligibility, elig_error


# ---------------------------------------------------------------------------
# Job helpers & serialization
# ---------------------------------------------------------------------------

def serialize_job(row):
    d = dict(row)
    try:
        parts = json.loads(d.get("parts_json") or "{}")
        parts_completed = len(parts) if isinstance(parts, dict) else 0
    except (TypeError, ValueError):
        parts_completed = 0

    status = d.get("status")
    display_status = status
    if status == "retry" and d.get("defer_reason"):
        display_status = d["defer_reason"]  # e.g. 'cooldown', 'daily_limit'

    return {
        "id": d["id"],
        "download_id": d["download_id"],
        "earnon_account_id": d.get("earnon_account_id"),
        "earnon_user_id": d.get("earnon_user_id"),
        "earnon_username": d.get("earnon_username"),
        "earnon_base_url": d.get("earnon_base_url"),
        "destination": d.get("destination"),
        "source": d.get("source"),
        "status": status,
        "display_status": display_status,
        "caption": d.get("caption") or "",
        "channel_id": d.get("channel_id"),
        "price": float(d.get("price") or 0),
        "is_adult": bool(d.get("is_adult")),
        "attachment_id": d.get("attachment_id"),
        "parts_completed": parts_completed,
        "earnon_post_id": d.get("earnon_post_id"),
        "post_url": d.get("post_url"),
        "post_status": d.get("post_status"),
        "attempts": int(d.get("attempts") or 0),
        "max_attempts": int(d.get("max_attempts") or 5),
        "next_retry_at": d.get("next_retry_at"),
        "defer_until": d.get("defer_until"),
        "defer_reason": d.get("defer_reason"),
        "retry_in_seconds": (
            seconds_until(d.get("next_retry_at")) if status == "retry" else 0
        ),
        "last_error": d.get("last_error"),
        "result_note": d.get("result_note"),
        "created_at": d.get("created_at"),
        "updated_at": d.get("updated_at"),
        "posted_at": d.get("posted_at"),
    }


def _lookup_download(conn, download_id):
    row = conn.execute("SELECT * FROM downloads WHERE id = ?", (download_id,)).fetchone()
    return dict(row) if row else None


def _lookup_channel_handle(conn, account_id):
    if account_id is None:
        return None
    r = conn.execute("SELECT handle FROM accounts WHERE id = ?", (account_id,)).fetchone()
    return r["handle"] if r else None


class JobConflict(Exception):
    def __init__(self, kind, job_row):
        self.kind = kind  # 'already_queued' or 'already_posted'
        self.job_row = job_row
        super().__init__(kind)


def enqueue_job(download_id, earnon_account_id, destination=None, source="manual", force=False):
    """Queue an Earnon post job. Returns (job_dict, outcome_str).

    outcome_str: 'queued' | 'already_queued' | 'already_posted'
    Raises ValueError on invalid input, JobConflict if caller wants strict mode.
    """
    raw_settings = get_raw_settings()
    base_url = resolve_earnon_base_url(raw_settings)
    try:
        max_attempts = max(1, min(20, int(raw_settings.get("max_attempts") or 5)))
    except (TypeError, ValueError):
        max_attempts = 5

    with _db()() as c:
        dl = _lookup_download(c, download_id)
        if not dl:
            raise ValueError("Download not found.")
        if dl.get("status") != "downloaded":
            raise ValueError(
                f"Only downloads with status 'downloaded' can be posted to Earnon (this download is '{dl.get('status')}')."
            )

        ea = get_account_row(earnon_account_id, conn=c)
        if not ea:
            raise ValueError("Selected Earnon account was not found. Save an Earnon user first.")

        dest = (destination or ea["destination"] or "feed").strip().lower()
        if dest not in DESTINATIONS:
            raise ValueError("Destination must be feed, show-off, or story.")

        placeholders = ",".join("?" for _ in ACTIVE_JOB_STATUSES)
        active_row = c.execute(
            f"SELECT * FROM earnon_jobs WHERE download_id = ? AND earnon_account_id = ? "
            f"AND destination = ? AND status IN ({placeholders}) ORDER BY id DESC LIMIT 1",
            (download_id, earnon_account_id, dest, *ACTIVE_JOB_STATUSES),
        ).fetchone()
        if active_row:
            return serialize_job(active_row), "already_queued"

        if not force:
            posted_row = c.execute(
                "SELECT * FROM earnon_jobs WHERE download_id = ? AND earnon_account_id = ? "
                "AND destination = ? AND status = 'posted' ORDER BY id DESC LIMIT 1",
                (download_id, earnon_account_id, dest),
            ).fetchone()
            if posted_row:
                return serialize_job(posted_row), "already_posted"

        handle = _lookup_channel_handle(c, dl.get("account_id"))
        caption = render_caption(
            raw_settings.get("caption_template"),
            dl.get("title"),
            dl.get("video_url"),
            handle,
        )

        ts = now_iso()
        username = ea["earnon_username"]
        try:
            cur = c.execute("""
                INSERT INTO earnon_jobs (
                    download_id, earnon_account_id, earnon_user_id, earnon_username,
                    earnon_base_url, destination, source, status, caption, channel_id,
                    price, is_adult, parts_json, attempts, max_attempts, next_retry_at,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?, ?, '{}', 0, ?, ?, ?, ?)
            """, (
                download_id,
                earnon_account_id,
                ea["earnon_user_id"],
                username,
                base_url,
                dest,
                source,
                caption,
                ea["channel_id"],
                float(ea["price"] or 0),
                int(ea["is_adult"] or 0),
                max_attempts,
                ts,
                ts,
                ts,
            ))
            job_id = cur.lastrowid
            c.commit()
            job_row = c.execute("SELECT * FROM earnon_jobs WHERE id = ?", (job_id,)).fetchone()
        except Exception:
            # Race with another enqueue — return whichever active job won the unique index.
            placeholders = ",".join("?" for _ in ACTIVE_JOB_STATUSES)
            existing = c.execute(
                f"SELECT * FROM earnon_jobs WHERE download_id = ? AND earnon_account_id = ? "
                f"AND destination = ? AND status IN ({placeholders}) ORDER BY id DESC LIMIT 1",
                (download_id, earnon_account_id, dest, *ACTIVE_JOB_STATUSES),
            ).fetchone()
            if existing:
                return serialize_job(existing), "already_queued"
            raise

    label = f"@{username}" if username else ea["email"]
    _log_activity(
        "earnon_queued",
        "started",
        f"Queued for Earnon {dest} ({label})",
        account_id=dl.get("account_id"),
        download_id=download_id,
        metadata={
            "earnon_job_id": job_id,
            "destination": dest,
            "source": source,
            "earnon_username": username,
        },
    )
    return serialize_job(dict(job_row)), "queued"


def enqueue_after_download(download_id, account_id, earnon_target=None):
    """
    Hook invoked right after a download reaches 'downloaded' state.
    Must NEVER raise into the downloader — main.py wraps this in try/except,
    and internal logic also guards unexpected failures.

    Returns job dict when a job was created (or already existed), else None.
    """
    with _db()() as c:
        dl = _lookup_download(c, download_id)
        if not dl or dl.get("status") != "downloaded":
            return None

        target = earnon_target or {}
        if target.get("skip"):
            return None

        if target.get("earnon_account_id"):
            ea_id = int(target["earnon_account_id"])
            ea = get_account_row(ea_id, conn=c)
            if not ea:
                _log_activity(
                    "earnon_queue_skipped",
                    "failed",
                    "Earnon account mapping for manual download no longer exists.",
                    account_id=account_id,
                    download_id=download_id,
                )
                return None
            dest = target.get("destination") or ea["destination"]
            job, outcome = enqueue_job(
                download_id, ea_id, destination=dest, source="manual_download", force=False
            )
            return job if outcome == "queued" else None

        # Automatic channel-driven posting: master switch + explicit channel mapping only.
        if account_id is None:
            return None

        raw = get_raw_settings(conn=c)
        if str(raw.get("enabled", "0")) != "1":
            return None

        ea = get_account_row_for_youtube(account_id, conn=c, active_only=True)
        if not ea:
            # Never fall back to a default account: unmapped channels are not auto-posted.
            return None

        job, outcome = enqueue_job(
            download_id, ea["id"], destination=ea["destination"], source="auto", force=False
        )
        return job if outcome == "queued" else None


def get_jobs_for_downloads(download_ids):
    """Map download_id -> list of recent jobs (newest first, capped per download)."""
    ids = []
    for d in download_ids or []:
        try:
            iv = int(d)
            if iv > 0:
                ids.append(iv)
        except (TypeError, ValueError):
            continue
    ids = list(dict.fromkeys(ids))[:150]
    result = {str(i): [] for i in ids}
    if not ids:
        return result

    with _db()() as c:
        for did in ids:
            rows = c.execute(
                "SELECT * FROM earnon_jobs WHERE download_id = ? ORDER BY id DESC LIMIT 10",
                (did,),
            ).fetchall()
            result[str(did)] = [serialize_job(r) for r in rows]
    return result


def retry_job(job_id):
    with _db()() as c:
        row = c.execute("SELECT * FROM earnon_jobs WHERE id = ?", (job_id,)).fetchone()
        if not row:
            raise ValueError("Earnon job not found.")
        if row["status"] not in ("failed", "cancelled"):
            raise ValueError(
                f"Only failed or cancelled jobs can be retried (this job is '{row['status']}')."
            )

        ts = now_iso()
        c.execute("""
            UPDATE earnon_jobs
            SET status = 'queued',
                attempts = 0,
                next_retry_at = ?,
                defer_until = NULL,
                defer_reason = NULL,
                last_error = NULL,
                result_note = NULL,
                locked_at = NULL,
                updated_at = ?
            WHERE id = ?
        """, (ts, ts, job_id))
        c.commit()
        fresh = c.execute("SELECT * FROM earnon_jobs WHERE id = ?", (job_id,)).fetchone()

    _log_activity(
        "earnon_retry_queued",
        "started",
        f"Retrying Earnon {row['destination']} post (job #{job_id})",
        account_id=_download_account_id(fresh["download_id"]),
        download_id=fresh["download_id"],
        metadata={"earnon_job_id": job_id},
    )
    return serialize_job(dict(fresh))


def cancel_job(job_id):
    with _db()() as c:
        row = c.execute("SELECT * FROM earnon_jobs WHERE id = ?", (job_id,)).fetchone()
        if not row:
            raise ValueError("Earnon job not found.")
        if row["status"] not in ACTIVE_JOB_STATUSES:
            raise ValueError(f"Job in status '{row['status']}' cannot be cancelled.")

        ts = now_iso()
        c.execute("""
            UPDATE earnon_jobs
            SET status = 'cancelled',
                next_retry_at = NULL,
                locked_at = NULL,
                result_note = 'Cancelled from portal.',
                updated_at = ?
            WHERE id = ?
        """, (ts, job_id))
        c.commit()
        fresh = c.execute("SELECT * FROM earnon_jobs WHERE id = ?", (job_id,)).fetchone()

    _log_activity(
        "earnon_cancelled",
        "started",
        f"Cancelled Earnon {row['destination']} job #{job_id} (takes effect before next upload/post step)",
        account_id=_download_account_id(fresh["download_id"]),
        download_id=fresh["download_id"],
        metadata={"earnon_job_id": job_id},
    )
    return serialize_job(dict(fresh))


def cancel_auto_jobs_for_channel(account_id, conn):
    """Cancel unfinished auto-posts of a channel that is being removed."""
    placeholders = ",".join("?" for _ in ACTIVE_JOB_STATUSES)
    conn.execute(f"""
        UPDATE earnon_jobs
        SET status = 'cancelled', next_retry_at = NULL, locked_at = NULL,
            result_note = 'Cancelled because the channel was removed.', updated_at = ?
        WHERE source = 'auto' AND status IN ({placeholders})
          AND download_id IN (SELECT id FROM downloads WHERE account_id = ?)
    """, (now_iso(), *ACTIVE_JOB_STATUSES, account_id))


def _download_account_id(download_id):
    try:
        with _db()() as c:
            r = c.execute("SELECT account_id FROM downloads WHERE id = ?", (download_id,)).fetchone()
            return r["account_id"] if r else None
    except Exception:
        return None

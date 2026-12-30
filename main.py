
import os
import re
import json
import uuid
import shutil
import sqlite3
import logging
import threading
import mimetypes
from pathlib import Path
from contextlib import contextmanager
from functools import lru_cache
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlparse

import boto3
from botocore.exceptions import ClientError
from dotenv import load_dotenv

from flask import Flask, request, jsonify, send_file, render_template
from yt_dlp import YoutubeDL
from apscheduler.schedulers.background import BackgroundScheduler

from earnon_client import scrub_text
from earnon_store import (
    configure as configure_earnon_store,
    initialize_earnon_database,
    enqueue_after_download,
    cancel_auto_jobs_for_channel,
    get_account_row as get_earnon_account_row,
)
from earnon_worker import (
    configure as configure_earnon_worker,
    process_earnon_queue,
    recover_orphaned_uploads_on_startup,
)
from earnon_routes import register_earnon_routes


# =========================================================
# CONFIGURATION
# =========================================================

app = Flask(__name__)

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")
DB_PATH = BASE_DIR / "downloader.db"
DOWNLOAD_DIR = BASE_DIR / "downloads"

DOWNLOAD_DIR.mkdir(exist_ok=True)

# Environment controls storage backend:
# - development/dev/local/test => local storage
# - production/prod           => S3 storage
APP_ENV = os.getenv("APP_ENV", "development").strip().lower()
IS_PROD = APP_ENV in {"prod", "production"}
IS_DEV = APP_ENV in {"dev", "development", "local", "test"}

AWS_REGION = os.getenv("AWS_DEFAULT_REGION", "ap-south-1")
S3_BUCKET = os.getenv("S3_BUCKET", "")

# Delete local file after successful S3 upload.
DELETE_LOCAL_AFTER_UPLOAD = (
    os.getenv("DELETE_LOCAL_AFTER_UPLOAD", "true").lower() == "true"
)

MAX_NEW_DOWNLOADS_PER_CHECK = 5
MAX_DOWNLOAD_ATTEMPTS = 3
MONITOR_POLL_MINUTES = 5

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

scheduler = BackgroundScheduler(daemon=True)


# =========================================================
# AWS S3 CLIENT
# =========================================================

s3 = boto3.client(
    "s3",
    region_name=AWS_REGION
)


def s3_enabled():
    """S3 is used in production; local storage is used in development."""
    return IS_PROD and bool(S3_BUCKET)


def storage_mode():
    if IS_PROD:
        return "s3" if s3_enabled() else "s3_misconfigured"
    return "local"


def upload_to_s3(filepath, account_id=None, video_id=None):
    """
    Upload a completed MP4 to a private S3 bucket.
    Returns bucket, key and ETag.
    """

    if not s3_enabled():
        raise RuntimeError("S3_BUCKET is not configured.")

    filepath = Path(filepath)

    if not filepath.exists():
        raise FileNotFoundError("Local download file does not exist.")

    account_folder = (
        f"accounts/{account_id}" if account_id else "manual"
    )

    object_key = (
        f"social-downloader/{account_folder}/"
        f"{datetime.now(timezone.utc).strftime('%Y/%m/%d')}/"
        f"{uuid.uuid4().hex}_{filepath.name}"
    )

    content_type = mimetypes.guess_type(filepath.name)[0]
    content_type = content_type or "video/mp4"

    extra_args = {
        "ContentType": content_type,
        "ServerSideEncryption": "AES256"
    }

    s3.upload_file(
        str(filepath),
        S3_BUCKET,
        object_key,
        ExtraArgs=extra_args
    )

    result = s3.head_object(
        Bucket=S3_BUCKET,
        Key=object_key
    )

    return {
        "bucket": S3_BUCKET,
        "key": object_key,
        "etag": result.get("ETag"),
        "size": result.get("ContentLength", filepath.stat().st_size)
    }


def generate_s3_download_url(object_key, expires=900):
    """Generate a temporary private download URL."""

    if not S3_BUCKET:
        raise RuntimeError("S3 is not configured.")

    return s3.generate_presigned_url(
        "get_object",
        Params={
            "Bucket": S3_BUCKET,
            "Key": object_key
        },
        ExpiresIn=expires
    )


# =========================================================
# DATABASE
# =========================================================

@contextmanager
def db():
    """Open a SQLite connection that commits/rolls back and always closes."""
    connection = sqlite3.connect(DB_PATH, timeout=30)
    connection.row_factory = sqlite3.Row

    try:
        connection.execute("PRAGMA busy_timeout = 30000")
        connection.execute("PRAGMA synchronous = NORMAL")
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def now_utc():
    return datetime.now(timezone.utc).isoformat()


def initialize_database():
    with db() as conn:
        # Persisted on the DB file; allows readers while a writer is active.
        conn.execute("PRAGMA journal_mode = WAL")

        conn.execute("""
            CREATE TABLE IF NOT EXISTS accounts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                handle TEXT NOT NULL,
                channel_url TEXT NOT NULL UNIQUE,
                platform TEXT NOT NULL DEFAULT 'youtube',
                quality TEXT NOT NULL DEFAULT 'best',
                interval_minutes INTEGER NOT NULL DEFAULT 30,
                active INTEGER NOT NULL DEFAULT 1,
                last_checked TEXT,
                created_at TEXT NOT NULL
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS downloads (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id INTEGER,
                video_id TEXT NOT NULL,
                title TEXT,
                video_url TEXT,
                platform TEXT,
                resolution TEXT,
                file_path TEXT,
                file_size INTEGER DEFAULT 0,
                storage_backend TEXT DEFAULT 'local',
                s3_bucket TEXT,
                s3_key TEXT,
                s3_etag TEXT,
                status TEXT NOT NULL DEFAULT 'queued',
                error TEXT,
                created_at TEXT NOT NULL,
                completed_at TEXT,
                FOREIGN KEY(account_id) REFERENCES accounts(id)
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS activities (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id INTEGER,
                download_id INTEGER,
                event_type TEXT NOT NULL,
                status TEXT NOT NULL,
                message TEXT,
                metadata TEXT,
                created_at TEXT NOT NULL,
                FOREIGN KEY(account_id) REFERENCES accounts(id),
                FOREIGN KEY(download_id) REFERENCES downloads(id)
            )
        """)

        # Safe migration for databases created by earlier versions.
        existing = {
            row["name"]
            for row in conn.execute(
                "PRAGMA table_info(downloads)"
            ).fetchall()
        }

        migrations = {
            "storage_backend": "TEXT DEFAULT 'local'",
            "s3_bucket": "TEXT",
            "s3_key": "TEXT",
            "s3_etag": "TEXT",
            "resolution": "TEXT",
        }

        for column, definition in migrations.items():
            if column not in existing:
                conn.execute(
                    f"ALTER TABLE downloads ADD COLUMN {column} {definition}"
                )

        # Indexes for paginated history queries and per-account video lookups.
        indexes = (
            "CREATE INDEX IF NOT EXISTS idx_downloads_account_id "
            "ON downloads(account_id)",
            "CREATE INDEX IF NOT EXISTS idx_downloads_account_video "
            "ON downloads(account_id, video_id)",
            "CREATE INDEX IF NOT EXISTS idx_downloads_status "
            "ON downloads(status)",
            "CREATE INDEX IF NOT EXISTS idx_activities_account_id "
            "ON activities(account_id)",
            "CREATE INDEX IF NOT EXISTS idx_activities_status "
            "ON activities(status)",
            "CREATE INDEX IF NOT EXISTS idx_activities_created_at "
            "ON activities(created_at DESC)",
        )
        for statement in indexes:
            conn.execute(statement)

        initialize_earnon_database(conn)
        conn.commit()


# =========================================================
# PAGINATION HELPERS
# =========================================================

MAX_PER_PAGE = 500


def parse_pagination(default_per_page):
    """Read page/per_page (or limit/offset) query params safely."""

    default_per_page = max(1, min(int(default_per_page), MAX_PER_PAGE))

    raw_per_page = request.args.get("per_page")
    if raw_per_page is None:
        raw_per_page = request.args.get("limit")

    try:
        per_page = (
            int(raw_per_page)
            if raw_per_page is not None
            else default_per_page
        )
    except (TypeError, ValueError):
        per_page = default_per_page

    per_page = max(1, min(per_page, MAX_PER_PAGE))

    raw_offset = request.args.get("offset")
    if raw_offset is not None and request.args.get("page") is None:
        try:
            offset = max(0, int(raw_offset))
        except (TypeError, ValueError):
            offset = 0
        page = (offset // per_page) + 1
    else:
        try:
            page = int(request.args.get("page", 1))
        except (TypeError, ValueError):
            page = 1
        page = max(1, page)
        offset = (page - 1) * per_page

    return page, per_page, offset


def pagination_meta(page, per_page, total, count):
    total = max(0, int(total or 0))
    total_pages = (total + per_page - 1) // per_page if total > 0 else 0

    return {
        "page": page,
        "per_page": per_page,
        "total": total,
        "total_pages": total_pages,
        "count": count,
        "has_prev": page > 1 and total > 0,
        "has_next": (page * per_page) < total,
    }


def clean_filter(value, max_length=100):
    value = str(value or "").strip()
    return value[:max_length] if value else None


def like_pattern(term):
    escaped = (
        term.replace("\\", "\\\\")
        .replace("%", "\\%")
        .replace("_", "\\_")
    )
    return f"%{escaped}%"


# =========================================================
# ACTIVITY AUDIT LOG
# =========================================================

def log_activity(
    event_type,
    status,
    message,
    account_id=None,
    download_id=None,
    metadata=None
):
    with db() as conn:
        conn.execute("""
            INSERT INTO activities (
                account_id,
                download_id,
                event_type,
                status,
                message,
                metadata,
                created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (
            account_id,
            download_id,
            event_type,
            status,
            message,
            json.dumps(metadata or {}),
            now_utc()
        ))

        conn.commit()

    logger.info(
        "[%s] %s - %s",
        event_type,
        status,
        message
    )


# =========================================================
# YOUTUBE ACCOUNT HANDLES
# =========================================================

def normalize_youtube_handle(value):
    value = (value or "").strip()

    if not value:
        raise ValueError("Enter a YouTube handle or channel URL.")

    handle_pattern = r"[A-Za-z0-9._-]+"

    if value.startswith("@"):
        handle = value[1:]

        if not re.fullmatch(handle_pattern, handle):
            raise ValueError("Invalid YouTube handle.")

        return handle, f"https://www.youtube.com/@{handle}/videos"

    parsed = urlparse(value)
    host = (parsed.hostname or "").lower()

    if parsed.scheme not in ("http", "https"):
        raise ValueError("Enter a handle (@name) or full YouTube channel URL.")

    if host not in (
        "youtube.com", "www.youtube.com", "m.youtube.com"
    ):
        raise ValueError("Only YouTube accounts can be monitored.")

    segments = [s for s in parsed.path.split("/") if s]

    if not segments:
        raise ValueError("Enter a valid YouTube channel URL or handle.")

    if segments[0].startswith("@"):
        handle = segments[0][1:]
        if not re.fullmatch(handle_pattern, handle):
            raise ValueError("Invalid YouTube handle.")
        base = f"https://www.youtube.com/@{handle}"
        rest = segments[1:]
    elif segments[0] in ("channel", "c", "user") and len(segments) >= 2:
        handle = segments[1]
        if not re.fullmatch(handle_pattern, handle):
            raise ValueError("Invalid YouTube channel URL.")
        base = f"https://www.youtube.com/{segments[0]}/{handle}"
        rest = segments[2:]
    else:
        raise ValueError("Enter a valid YouTube channel URL or handle.")

    tab = "videos"
    if rest and rest[0] in ("videos", "shorts", "streams"):
        tab = rest[0]

    return handle, f"{base}/{tab}"


def validate_video_url(url):
    parsed = urlparse((url or "").strip())

    if parsed.scheme not in ("http", "https"):
        raise ValueError("Invalid URL.")

    host = (parsed.hostname or "").lower()

    allowed = (
        host == "youtube.com"
        or host.endswith(".youtube.com")
        or host == "youtu.be"
        or host == "instagram.com"
        or host.endswith(".instagram.com")
        or host == "facebook.com"
        or host.endswith(".facebook.com")
        or host == "fb.watch"
    )

    if not allowed:
        raise ValueError("Unsupported video platform.")

    # yt-dlp would download every video of a channel or playlist link.
    if host == "youtu.be":
        single = bool(parsed.path.strip("/"))
    elif host == "youtube.com" or host.endswith(".youtube.com"):
        single = (
            (parsed.path.rstrip("/") == "/watch" and bool(parse_qs(parsed.query).get("v")))
            or re.match(r"/(shorts|live|embed|v|clip)/[^/]+", parsed.path) is not None
        )
    else:
        single = True

    if not single:
        raise ValueError(
            "This link is a channel or playlist, not one video. Open the video and copy its own link. "
            "To download from a channel, add it under Monitor a YouTube channel."
        )

    return url.strip()


# =========================================================
# VIDEO DOWNLOAD
# =========================================================

@lru_cache(maxsize=1)
def find_js_runtimes():
    """Locate a JS runtime (node/bun/deno) for yt-dlp YouTube challenges."""

    candidates = {
        "node": [
            shutil.which("node"),
            str(Path.home() / ".local/bin/node"),
        ],
        "bun": [
            shutil.which("bun"),
            str(Path.home() / ".bun/bin/bun"),
        ],
        "deno": [
            shutil.which("deno"),
            str(Path.home() / ".deno/bin/deno"),
        ],
    }

    runtimes = {}
    for name, paths in candidates.items():
        for candidate in paths:
            if candidate and Path(candidate).is_file():
                runtimes[name] = {"path": candidate}
                break
        # yt-dlp prefers deno/node; one working runtime is enough.
        if runtimes:
            break

    return runtimes


def download_video(url, quality="best", output_folder=None):

    job_id = uuid.uuid4().hex

    folder = Path(output_folder or DOWNLOAD_DIR / job_id)
    folder.mkdir(parents=True, exist_ok=True)

    output_template = str(
        folder / "%(title).180B [%(id)s].%(ext)s"
    )

    if quality == "best":
        selectors = [
            "bv*[protocol=https]+ba[protocol=https]/b[protocol=https]/bv*+ba/b",
            "b[protocol=https]/b",
        ]
    else:
        height = int(quality)

        if height < 1 or height > 10000:
            raise ValueError("Invalid resolution.")

        selectors = [
            f"bv*[height<={height}][protocol=https]+ba[protocol=https]/"
            f"b[height<={height}][protocol=https]/"
            f"bv*[height<={height}]+ba/b[height<={height}]",
            f"b[height<={height}]/b",
        ]

    js_runtimes = find_js_runtimes()

    info = None
    last_error = None

    for format_selector in selectors:
        options = {
            "format": format_selector,
            "outtmpl": output_template,
            "merge_output_format": "mp4",
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "socket_timeout": 30,
            "retries": 3,
            "fragment_retries": 3
        }

        if js_runtimes:
            options["js_runtimes"] = js_runtimes

        try:
            with YoutubeDL(options) as ydl:
                info = ydl.extract_info(url, download=True)
            break
        except Exception as exc:
            last_error = exc
            # Clean partial files so the fallback selector starts clean.
            for partial in folder.glob("*"):
                if partial.is_file():
                    partial.unlink(missing_ok=True)
    else:
        raise last_error

    files = [
        p for p in folder.glob("*")
        if p.is_file()
        and p.suffix.lower() == ".mp4"
        and p.stat().st_size > 0
    ]

    if not files:
        raise RuntimeError("MP4 output not found. Check FFmpeg.")

    filepath = max(files, key=lambda p: p.stat().st_size)

    return filepath, info


# =========================================================
# DOWNLOAD DATABASE OPERATIONS
# =========================================================

def create_download_record(
    account_id,
    video_id,
    title,
    video_url,
    quality,
    platform="youtube"
):
    with db() as conn:
        cursor = conn.execute("""
            INSERT INTO downloads (
                account_id,
                video_id,
                title,
                video_url,
                platform,
                resolution,
                status,
                created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, 'queued', ?)
        """, (
            account_id,
            video_id,
            title,
            video_url,
            platform,
            quality,
            now_utc()
        ))

        conn.commit()
        return cursor.lastrowid


def update_download(
    download_id,
    status,
    filepath=None,
    s3_data=None,
    error=None,
    title=None
):
    file_size = 0
    local_path = None

    if filepath:
        filepath = Path(filepath)
        local_path = str(filepath)

        if filepath.exists():
            file_size = filepath.stat().st_size

    with db() as conn:
        conn.execute("""
            UPDATE downloads
            SET status = ?,
                title = COALESCE(?, title),
                file_path = ?,
                file_size = ?,
                storage_backend = ?,
                s3_bucket = ?,
                s3_key = ?,
                s3_etag = ?,
                error = ?,
                completed_at = ?
            WHERE id = ?
        """, (
            status,
            title,
            local_path,
            file_size,
            "s3" if s3_data else "local",
            s3_data.get("bucket") if s3_data else None,
            s3_data.get("key") if s3_data else None,
            s3_data.get("etag") if s3_data else None,
            error,
            now_utc() if status in ("downloaded", "failed", "s3_failed") else None,
            download_id
        ))

        conn.commit()


def process_download(
    download_id,
    account_id,
    video,
    quality,
    platform="youtube",
    earnon_target=None
):
    """
    Download -> upload to S3 -> save final status.
    """

    try:
        log_activity(
            "download_started",
            "started",
            f"Started download: {video['title']}",
            account_id,
            download_id
        )

        base_folder = (
            DOWNLOAD_DIR / f"account_{account_id}"
            if account_id else DOWNLOAD_DIR / "manual"
        )
        job_folder = base_folder / str(download_id)

        filepath, info = download_video(
            video["url"],
            quality,
            job_folder
        )

        file_size = filepath.stat().st_size

        completed_title = video["title"]
        if isinstance(info, dict) and info.get("title"):
            completed_title = str(info["title"]).strip() or completed_title

        log_activity(
            "download_completed",
            "success",
            f"Downloaded {completed_title}",
            account_id,
            download_id,
            {
                "file_size": file_size,
                "local_path": str(filepath)
            }
        )

        s3_data = None

        if IS_PROD:
            if not S3_BUCKET:
                raise RuntimeError(
                    "APP_ENV=production requires S3_BUCKET to be configured."
                )

            log_activity(
                "s3_upload_started",
                "started",
                f"Uploading {video['title']} to S3",
                account_id,
                download_id
            )

            try:
                s3_data = upload_to_s3(
                    filepath,
                    account_id,
                    video["video_id"]
                )

                log_activity(
                    "s3_upload_completed",
                    "success",
                    f"Uploaded {video['title']} to S3",
                    account_id,
                    download_id,
                    s3_data
                )

                if DELETE_LOCAL_AFTER_UPLOAD:
                    filepath.unlink(missing_ok=True)
                    try:
                        filepath.parent.rmdir()
                    except OSError:
                        pass

            except Exception as exc:
                update_download(
                    download_id,
                    "s3_failed",
                    filepath=filepath,
                    error=str(exc)[:1000]
                )

                log_activity(
                    "s3_upload_failed",
                    "failed",
                    str(exc),
                    account_id,
                    download_id
                )

                return

        real_title = None
        if isinstance(info, dict) and info.get("title"):
            real_title = str(info["title"]).strip() or None

        display_title = real_title or video["title"]

        update_download(
            download_id,
            "downloaded",
            filepath=filepath if filepath.exists() else None,
            s3_data=s3_data,
            title=real_title
        )

        log_activity(
            "download_stored",
            "success",
            f"Video stored successfully: {display_title}",
            account_id,
            download_id,
            {
                "storage": "s3" if s3_data else "local",
                "bucket": s3_data["bucket"] if s3_data else None,
                "key": s3_data["key"] if s3_data else None,
                "file_size": file_size
            }
        )

        # Optional Earnon auto-post hook. Never let Earnon enqueue errors
        # affect a successfully stored download.
        try:
            enqueue_after_download(
                download_id,
                account_id,
                earnon_target=earnon_target,
            )
        except Exception as earnon_exc:
            logger.warning(
                "Earnon enqueue skipped for download %s: %s",
                download_id,
                scrub_text(str(earnon_exc)),
            )

    except Exception as exc:
        logger.exception("Download processing failed")

        update_download(
            download_id,
            "failed",
            error=str(exc)[:1000]
        )

        log_activity(
            "download_failed",
            "failed",
            str(exc)[:1000],
            account_id,
            download_id
        )


# =========================================================
# YOUTUBE CHANNEL MONITORING
# =========================================================

def get_latest_channel_videos(channel_url):

    options = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": "in_playlist",
        "skip_download": True,
        "playlistend": 20,
        "ignoreerrors": True
    }

    js_runtimes = find_js_runtimes()
    if js_runtimes:
        options["js_runtimes"] = js_runtimes

    with YoutubeDL(options) as ydl:
        info = ydl.extract_info(channel_url, download=False)

    if not info:
        raise RuntimeError("Could not retrieve channel uploads.")

    videos = []

    for entry in info.get("entries") or []:
        if not entry or not entry.get("id"):
            continue

        video_id = entry["id"]
        url = entry.get("url")

        if re.fullmatch(r"[A-Za-z0-9_-]{11}", str(video_id)):
            url = f"https://www.youtube.com/watch?v={video_id}"
        elif not url or not str(url).startswith("http"):
            url = f"https://www.youtube.com/watch?v={video_id}"

        videos.append({
            "video_id": video_id,
            "title": entry.get("title") or "Untitled",
            "url": url
        })

    return videos


def video_already_processed(account_id, video_id):
    """Skip already-downloaded videos; retry failed ones up to MAX_DOWNLOAD_ATTEMPTS."""
    with db() as conn:
        result = conn.execute("""
            SELECT
                SUM(CASE WHEN status IN ('downloaded', 'queued') THEN 1 ELSE 0 END) AS completed,
                COUNT(*) AS attempts
            FROM downloads
            WHERE account_id = ? AND video_id = ?
        """, (account_id, video_id)).fetchone()

    if result["completed"]:
        return True

    return (result["attempts"] or 0) >= MAX_DOWNLOAD_ATTEMPTS


def filter_unprocessed_videos(account_id, videos):
    """Batch version of video_already_processed (single DB query per channel check)."""
    if not videos:
        return []

    video_ids = list({v["video_id"] for v in videos})
    placeholders = ",".join("?" for _ in video_ids)

    with db() as conn:
        rows = conn.execute(f"""
            SELECT
                video_id,
                SUM(CASE WHEN status IN ('downloaded', 'queued') THEN 1 ELSE 0 END) AS completed,
                COUNT(*) AS attempts
            FROM downloads
            WHERE account_id = ? AND video_id IN ({placeholders})
            GROUP BY video_id
        """, (account_id, *video_ids)).fetchall()

    stats = {row["video_id"]: row for row in rows}

    unprocessed = []
    for video in videos:
        row = stats.get(video["video_id"])

        if row is None:
            unprocessed.append(video)
        elif not row["completed"] and (row["attempts"] or 0) < MAX_DOWNLOAD_ATTEMPTS:
            unprocessed.append(video)

    return unprocessed


_account_checks_guard = threading.Lock()
_account_checks_running = set()


def account_is_active(account_id):
    with db() as conn:
        row = conn.execute(
            "SELECT active FROM accounts WHERE id = ?", (account_id,)
        ).fetchone()
    return bool(row and row["active"])


def process_account(account):
    """Check one channel; overlapping checks of the same channel are skipped."""

    account_id = account["id"]

    with _account_checks_guard:
        if account_id in _account_checks_running:
            logger.info("Check already running for account %s; skipped.", account_id)
            return
        _account_checks_running.add(account_id)

    try:
        _check_account(account)
    finally:
        with _account_checks_guard:
            _account_checks_running.discard(account_id)


def _check_account(account):

    account_id = account["id"]

    log_activity(
        "account_check_started",
        "started",
        f"Checking {account['handle']}",
        account_id
    )

    try:
        videos = get_latest_channel_videos(
            account["channel_url"]
        )

        new_videos = filter_unprocessed_videos(account_id, videos)

        for video in new_videos[:MAX_NEW_DOWNLOADS_PER_CHECK]:

            # Pausing or removing the channel stops a check that is under way.
            # last_checked stays unchanged so the rest is picked up after a resume.
            if not account_is_active(account_id):
                log_activity(
                    "account_check_stopped",
                    "success",
                    f"Check stopped because {account['handle']} was paused or removed",
                    account_id
                )
                return

            download_id = create_download_record(
                account_id,
                video["video_id"],
                video["title"],
                video["url"],
                account["quality"]
            )

            log_activity(
                "new_video_detected",
                "success",
                f"New video detected: {video['title']}",
                account_id,
                download_id
            )

            process_download(
                download_id,
                account_id,
                video,
                account["quality"]
            )

        with db() as conn:
            conn.execute("""
                UPDATE accounts SET last_checked = ?
                WHERE id = ?
            """, (now_utc(), account_id))

            conn.commit()

        log_activity(
            "account_check_completed",
            "success",
            f"Checked {account['handle']}; "
            f"found {len(new_videos)} new videos",
            account_id,
            metadata={"new_videos": len(new_videos)}
        )

    except Exception as exc:
        logger.exception("Account monitoring failed")

        log_activity(
            "account_check_failed",
            "failed",
            str(exc)[:1000],
            account_id
        )


def monitor_due_accounts():

    with db() as conn:
        accounts = conn.execute("""
            SELECT * FROM accounts WHERE active = 1
        """).fetchall()

    now = datetime.now(timezone.utc)

    for row in accounts:

        account = dict(row)
        last_checked = account.get("last_checked")

        if last_checked:
            try:
                previous = datetime.fromisoformat(last_checked)

                if previous.tzinfo is None:
                    previous = previous.replace(tzinfo=timezone.utc)

                elapsed = (now - previous).total_seconds() / 60

                if elapsed < account["interval_minutes"]:
                    continue

            except ValueError:
                pass

        process_account(account)


# =========================================================
# API: ADD ACCOUNT
# =========================================================

@app.route("/accounts", methods=["POST"])
def add_account():

    try:
        data = request.get_json(silent=True) or {}

        handle, channel_url = normalize_youtube_handle(
            data.get("handle", "")
        )

        quality = str(data.get("quality", "best")).lower()

        if quality != "best" and not quality.isdigit():
            raise ValueError("Invalid quality.")

        interval = int(data.get("interval_minutes", 30))

        if interval < 15 or interval > 1440:
            raise ValueError("Interval must be 15 to 1440 minutes.")

        with db() as conn:
            cursor = conn.execute("""
                INSERT INTO accounts (
                    handle,
                    channel_url,
                    quality,
                    interval_minutes,
                    active,
                    created_at
                )
                VALUES (?, ?, ?, ?, 1, ?)
            """, (
                handle,
                channel_url,
                quality,
                interval,
                now_utc()
            ))

            account_id = cursor.lastrowid
            conn.commit()

        log_activity(
            "account_created",
            "success",
            f"Monitoring account added: {handle}",
            account_id,
            metadata={
                "quality": quality,
                "interval_minutes": interval
            }
        )

        # Start an initial check.
        scheduler.add_job(
            lambda: monitor_single_account(account_id),
            trigger="date",
            id=f"initial_{account_id}",
            replace_existing=True
        )

        return jsonify({
            "success": True,
            "account_id": account_id,
            "message": "Account saved."
        })

    except sqlite3.IntegrityError:
        return jsonify({
            "success": False,
            "error": "Account already exists."
        }), 409

    except Exception as exc:
        return jsonify({
            "success": False,
            "error": str(exc)
        }), 400


def monitor_single_account(account_id):

    with db() as conn:
        row = conn.execute("""
            SELECT * FROM accounts
            WHERE id = ? AND active = 1
        """, (account_id,)).fetchone()

    if row:
        process_account(dict(row))


# =========================================================
# API: LIST ACCOUNTS
# =========================================================

@app.route("/accounts", methods=["GET"])
def list_accounts():

    page, per_page, offset = parse_pagination(default_per_page=50)

    where = []
    params = []

    status = clean_filter(request.args.get("status"), 20)
    if status in ("active", "paused"):
        where.append("a.active = ?")
        params.append(1 if status == "active" else 0)

    q = clean_filter(request.args.get("q"), 100)
    if q:
        where.append(
            "(a.handle LIKE ? ESCAPE '\\' OR a.channel_url LIKE ? ESCAPE '\\')"
        )
        pattern = like_pattern(q)
        params.extend([pattern, pattern])

    where_sql = f"WHERE {' AND '.join(where)}" if where else ""

    with db() as conn:
        total = conn.execute(
            f"SELECT COUNT(*) AS c FROM accounts a {where_sql}",
            params
        ).fetchone()["c"]

        rows = conn.execute(f"""
            SELECT a.*,
                (
                    SELECT COUNT(*)
                    FROM downloads d
                    WHERE d.account_id = a.id
                ) AS total_downloads
            FROM accounts a
            {where_sql}
            ORDER BY a.id DESC
            LIMIT ? OFFSET ?
        """, (*params, per_page, offset)).fetchall()

    items = [dict(row) for row in rows]

    return jsonify({
        "success": True,
        "accounts": items,
        "pagination": pagination_meta(page, per_page, total, len(items))
    })


# =========================================================
# API: PAUSE / RESUME
# =========================================================

@app.route("/accounts/<int:account_id>/toggle", methods=["POST"])
def toggle_account(account_id):

    with db() as conn:
        row = conn.execute("""
            SELECT active, handle FROM accounts WHERE id = ?
        """, (account_id,)).fetchone()

        if not row:
            return jsonify({
                "success": False,
                "error": "Account not found."
            }), 404

        new_status = 0 if row["active"] else 1

        conn.execute("""
            UPDATE accounts SET active = ? WHERE id = ?
        """, (new_status, account_id))

        conn.commit()

    log_activity(
        "account_status_changed",
        "success",
        f"Account {'resumed' if new_status else 'paused'}: {row['handle']}",
        account_id
    )

    if new_status:
        # Auto-posts held while the channel was paused can continue now.
        _kick_earnon_worker()
        _start_channel_check(account_id)

    return jsonify({
        "success": True,
        "active": new_status
    })


# =========================================================
# API: DELETE ACCOUNT
# =========================================================

@app.route("/accounts/<int:account_id>", methods=["DELETE"])
def delete_account(account_id):

    with db() as conn:
        row = conn.execute("""
            SELECT handle FROM accounts WHERE id = ?
        """, (account_id,)).fetchone()

        if not row:
            return jsonify({
                "success": False,
                "error": "Account not found."
            }), 404

        # Keep download and activity history for audit purposes.
        conn.execute("""
            DELETE FROM accounts WHERE id = ?
        """, (account_id,))

        cancel_auto_jobs_for_channel(account_id, conn)

        conn.commit()

    log_activity(
        "account_removed",
        "success",
        f"Monitoring removed: {row['handle']}"
    )

    return jsonify({"success": True})


# =========================================================
# API: DOWNLOAD HISTORY
# =========================================================

@app.route("/downloads", methods=["GET"])
def download_history():

    page, per_page, offset = parse_pagination(default_per_page=50)

    where = []
    params = []

    status = clean_filter(request.args.get("status"), 30)
    if status:
        where.append("d.status = ?")
        params.append(status)

    platform = clean_filter(request.args.get("platform"), 30)
    if platform:
        where.append("d.platform = ?")
        params.append(platform)

    account_id = request.args.get("account_id", type=int)
    if account_id is not None:
        where.append("d.account_id = ?")
        params.append(account_id)

    q = clean_filter(request.args.get("q"), 100)
    if q:
        where.append(
            "(d.title LIKE ? ESCAPE '\\' OR d.video_url LIKE ? ESCAPE '\\')"
        )
        pattern = like_pattern(q)
        params.extend([pattern, pattern])

    where_sql = f"WHERE {' AND '.join(where)}" if where else ""

    with db() as conn:
        total = conn.execute(
            f"SELECT COUNT(*) AS c FROM downloads d {where_sql}",
            params
        ).fetchone()["c"]

        rows = conn.execute(f"""
            SELECT d.*, a.handle
            FROM downloads d
            LEFT JOIN accounts a ON a.id = d.account_id
            {where_sql}
            ORDER BY d.id DESC
            LIMIT ? OFFSET ?
        """, (*params, per_page, offset)).fetchall()

    results = []

    for row in rows:
        item = dict(row)

        # Do not expose internal filesystem paths.
        item.pop("file_path", None)
        item.pop("s3_etag", None)

        results.append(item)

    return jsonify({
        "success": True,
        "downloads": results,
        "pagination": pagination_meta(page, per_page, total, len(results))
    })


# =========================================================
# API: ACTIVITY LOG
# =========================================================

@app.route("/activities", methods=["GET"])
def activity_history():

    page, per_page, offset = parse_pagination(default_per_page=100)

    where = []
    params = []

    status = clean_filter(request.args.get("status"), 30)
    if status:
        where.append("activities.status = ?")
        params.append(status)

    event_type = clean_filter(request.args.get("event_type"), 60)
    if event_type:
        where.append("activities.event_type = ?")
        params.append(event_type)

    account_id = request.args.get("account_id", type=int)
    if account_id is not None:
        where.append("activities.account_id = ?")
        params.append(account_id)

    q = clean_filter(request.args.get("q"), 100)
    if q:
        where.append("activities.message LIKE ? ESCAPE '\\'")
        params.append(like_pattern(q))

    where_sql = f"WHERE {' AND '.join(where)}" if where else ""

    with db() as conn:
        total = conn.execute(
            f"SELECT COUNT(*) AS c FROM activities {where_sql}",
            params
        ).fetchone()["c"]

        rows = conn.execute(f"""
            SELECT
                activities.*,
                accounts.handle
            FROM activities
            LEFT JOIN accounts
                ON activities.account_id = accounts.id
            {where_sql}
            ORDER BY activities.id DESC
            LIMIT ? OFFSET ?
        """, (*params, per_page, offset)).fetchall()

    items = [dict(row) for row in rows]

    return jsonify({
        "success": True,
        "activities": items,
        "pagination": pagination_meta(page, per_page, total, len(items))
    })


# =========================================================
# API: GET S3 DOWNLOAD LINK
# =========================================================

@app.route("/downloads/<int:download_id>/link", methods=["GET"])
def get_download_link(download_id):

    with db() as conn:
        row = conn.execute("""
            SELECT * FROM downloads WHERE id = ?
        """, (download_id,)).fetchone()

    if not row:
        return jsonify({
            "success": False,
            "error": "Download not found."
        }), 404

    if row["s3_key"] and row["s3_bucket"] == S3_BUCKET:

        try:
            url = generate_s3_download_url(row["s3_key"])

            log_activity(
                "s3_download_link_generated",
                "success",
                f"Generated download link for record {download_id}",
                row["account_id"],
                download_id
            )

            return jsonify({
                "success": True,
                "url": url,
                "expires_in": 900
            })

        except Exception as exc:
            return jsonify({
                "success": False,
                "error": str(exc)
            }), 500

    if row["file_path"] and Path(row["file_path"]).is_file():
        return jsonify({
            "success": True,
            "local_file_available": True,
            "message": "File is stored locally."
        })

    return jsonify({
        "success": False,
        "error": "No stored file is available."
    }), 404


# =========================================================
# API: MANUAL VIDEO DOWNLOAD
# =========================================================

@app.route("/download", methods=["POST"])
def manual_download():

    try:
        data = request.get_json(silent=True) or {}

        url = validate_video_url(data.get("url", ""))
        quality = str(data.get("quality", "best")).lower()

        if quality != "best" and not quality.isdigit():
            raise ValueError("Invalid quality.")

        # Validate optional Earnon mapping BEFORE creating any download record.
        earnon_target = None
        raw_ea_id = data.get("earnon_account_id")
        if raw_ea_id is not None and str(raw_ea_id).strip() != "":
            if str(raw_ea_id).strip().lower() == "none":
                earnon_target = {"skip": True}
            else:
                try:
                    ea_id = int(raw_ea_id)
                except (TypeError, ValueError):
                    return jsonify({
                        "success": False,
                        "error": "Invalid earnon_account_id."
                    }), 400

                if not get_earnon_account_row(ea_id):
                    return jsonify({
                        "success": False,
                        "error": "Selected Earnon account was not found. Save an Earnon user first."
                    }), 400

                earnon_dest = None
                if data.get("earnon_destination"):
                    earnon_dest = str(data.get("earnon_destination")).strip().lower()
                    if earnon_dest not in ("feed", "show-off", "story"):
                        return jsonify({
                            "success": False,
                            "error": "earnon_destination must be feed, show-off, or story."
                        }), 400

                earnon_target = {
                    "earnon_account_id": ea_id,
                    "destination": earnon_dest,
                }

        video_id = uuid.uuid4().hex

        video = {
            "video_id": video_id,
            "title": "Manual video download",
            "url": url
        }

        download_id = create_download_record(
            None,
            video_id,
            video["title"],
            url,
            quality,
            "manual"
        )

        process_download(
            download_id,
            None,
            video,
            quality,
            "manual",
            earnon_target=earnon_target
        )

        with db() as conn:
            row = conn.execute("""
                SELECT * FROM downloads WHERE id = ?
            """, (download_id,)).fetchone()

        if row["status"] != "downloaded":
            return jsonify({
                "success": False,
                "error": row["error"] or "Download failed."
            }), 500

        if row["s3_key"]:
            return jsonify({
                "success": True,
                "download_id": download_id,
                "storage": "s3",
                "message": "Video uploaded to S3."
            })

        return send_file(
            row["file_path"],
            as_attachment=True,
            download_name=Path(row["file_path"]).name,
            mimetype="video/mp4"
        )

    except Exception as exc:
        logger.exception("Manual download failed")

        return jsonify({
            "success": False,
            "error": str(exc)
        }), 400


# =========================================================
# API: DASHBOARD SUMMARY
# =========================================================

@app.route("/dashboard", methods=["GET"])
def dashboard():

    with db() as conn:
        accounts = conn.execute("""
            SELECT COUNT(*) AS total,
                SUM(CASE WHEN active = 1 THEN 1 ELSE 0 END) AS active
            FROM accounts
        """).fetchone()

        downloads = conn.execute("""
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN status = 'downloaded' THEN 1 ELSE 0 END) AS successful,
                SUM(CASE WHEN status IN ('failed', 's3_failed') THEN 1 ELSE 0 END) AS failed,
                SUM(CASE WHEN s3_key IS NOT NULL THEN 1 ELSE 0 END) AS in_s3,
                SUM(file_size) AS total_bytes
            FROM downloads
        """).fetchone()

        activities = conn.execute("""
            SELECT COUNT(*) AS total FROM activities
        """).fetchone()

    return jsonify({
        "success": True,
        "env": APP_ENV,
        "storage_mode": storage_mode(),
        "s3_enabled": s3_enabled(),
        "bucket": S3_BUCKET or None,
        "accounts": dict(accounts),
        "downloads": dict(downloads),
        "activities": activities["total"]
    })


# =========================================================
# HEALTH CHECK
# =========================================================

@app.route("/health", methods=["GET"])
def health():

    return jsonify({
        "status": "ok",
        "env": APP_ENV,
        "storage_mode": storage_mode(),
        "scheduler_running": scheduler.running,
        "s3_enabled": s3_enabled(),
        "bucket_configured": bool(S3_BUCKET)
    })


# =========================================================
# UI
# =========================================================

@app.route("/", methods=["GET"])
def index():
    return render_template("index.html")


@app.route("/downloads/<int:download_id>/file", methods=["GET"])
def serve_local_download(download_id):

    with db() as conn:
        row = conn.execute("""
            SELECT * FROM downloads WHERE id = ?
        """, (download_id,)).fetchone()

    if not row or not row["file_path"]:
        return jsonify({
            "success": False,
            "error": "Local file not found."
        }), 404

    filepath = Path(row["file_path"]).resolve()
    base = DOWNLOAD_DIR.resolve()

    if base not in filepath.parents or not filepath.is_file():
        return jsonify({
            "success": False,
            "error": "Local file not found."
        }), 404

    return send_file(
        filepath,
        as_attachment=True,
        download_name=filepath.name,
        mimetype="video/mp4"
    )


# =========================================================
# EARNON INTEGRATION (SETTINGS, USER MAPPINGS, POST QUEUE)
# =========================================================

def _kick_earnon_worker():
    """Start an immediate background queue pass when running under the live server."""
    if scheduler.running:
        threading.Thread(
            target=process_earnon_queue,
            name="earnon-queue-kick",
            daemon=True,
        ).start()


def _start_channel_check(account_id):
    """Check a newly mapped or resumed channel now, not at its next interval."""
    if scheduler.running:
        scheduler.add_job(
            monitor_single_account,
            args=[account_id],
            trigger="date",
            id=f"check_now_{account_id}",
            replace_existing=True
        )


configure_earnon_store(db, log_activity, now_utc, app_env=lambda: APP_ENV)
configure_earnon_worker(db, lambda: s3, lambda: S3_BUCKET, logger=logger)
register_earnon_routes(
    app,
    db=db,
    parse_pagination=parse_pagination,
    pagination_meta=pagination_meta,
    clean_filter=clean_filter,
    log_activity=log_activity,
    kick_worker=_kick_earnon_worker,
    start_channel_check=_start_channel_check,
)


# =========================================================
# START APPLICATION
# =========================================================

if __name__ == "__main__":

    initialize_database()
    recover_orphaned_uploads_on_startup()

    if IS_PROD:
        if not S3_BUCKET:
            raise RuntimeError(
                "APP_ENV is production but S3_BUCKET is not configured. "
                "Set S3_BUCKET and AWS credentials."
            )
        try:
            s3.head_bucket(Bucket=S3_BUCKET)
            logger.info("S3 bucket connection successful: %s", S3_BUCKET)
        except ClientError:
            logger.exception("S3 bucket check failed")
            raise
    else:
        logger.info(
            "APP_ENV=%s: using local storage (S3 uploads disabled).",
            APP_ENV
        )

    scheduler.add_job(
        monitor_due_accounts,
        trigger="interval",
        minutes=MONITOR_POLL_MINUTES,
        id="monitor_accounts",
        replace_existing=True,
        max_instances=1,
        coalesce=True
    )

    scheduler.add_job(
        process_earnon_queue,
        trigger="interval",
        seconds=30,
        id="earnon_queue_worker",
        replace_existing=True,
        max_instances=1,
        coalesce=True
    )

    scheduler.start()

    logger.info("Downloader started on port 5000 (env=%s, storage=%s)", APP_ENV, storage_mode())

    app.run(
        host="0.0.0.0",
        port=5000,
        debug=False,
        use_reloader=False
    )

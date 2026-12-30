"""
Background worker for Earnon auto-posting jobs.

- Runs on a 30s interval via APScheduler in main.py (also callable directly in tests).
- Atomic job claim (queued/retry -> uploading) + per-Earnon-user locks so two jobs
  for the same user never race past Earnon's cooldown/daily limit.
- Streams source bytes from local MP4 or S3 (Range GET using head_object size — never
  the downloads.file_size column which is 0 after local deletion).
- S3 multipart with per-part checkpointing in parts_json. Once attachment_id is set,
  NEVER uploads or completes again on retry.
- Checks create-post-check before uploading; cooldown & daily limit deferrals do not
  burn attempts. Ambiguous feed/show-off store failures look up the user's posts
  before retrying to avoid duplicate posts. Stories are never blindly auto-retried
  after an ambiguous failure.
"""

import json
import math
import shutil
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from botocore.exceptions import BotoCoreError, ClientError

from earnon_client import (
    EarnonApiError,
    EarnonClient,
    build_post_url,
    scrub_text,
)
from earnon_crypto import decrypt_password
from earnon_thumbnail import ThumbnailError, create_thumbnail
from earnon_store import (
    ACTIVE_JOB_STATUSES,
    DESTINATION_LABELS,
    apply_user_snapshot,
    iso_after,
    now_iso,
    parse_iso,
    record_account_error,
    story_expire_utc,
    utc_now,
)

PART_MIN_BYTES = 5 * 1024 * 1024  # S3 minimum non-final part size (5 MiB)
STALE_UPLOAD_SECONDS = 15 * 60    # reclaim uploads with no heartbeat for 15 minutes

_RUNTIME = {
    "db": None,
    "s3_provider": None,
    "s3_bucket_provider": None,
    "logger": None,
}

_running_guard = threading.Lock()
_user_locks_guard = threading.Lock()
_user_locks = {}


def configure(db, s3_provider, s3_bucket_provider, logger=None):
    _RUNTIME["db"] = db
    _RUNTIME["s3_provider"] = s3_provider
    _RUNTIME["s3_bucket_provider"] = s3_bucket_provider
    _RUNTIME["logger"] = logger


def _db():
    return _RUNTIME["db"]()


def _log(msg, *args):
    logger = _RUNTIME.get("logger")
    if logger is not None:
        logger.info(msg, *args)


def _log_exception(msg, *args):
    logger = _RUNTIME.get("logger")
    if logger is not None:
        logger.exception(msg, *args)


def _log_activity(event_type, status, message, account_id=None, download_id=None, metadata=None):
    from earnon_store import _log_activity as _store_log
    _store_log(
        event_type,
        status,
        message,
        account_id=account_id,
        download_id=download_id,
        metadata=metadata,
    )


def _user_lock(key):
    with _user_locks_guard:
        lock = _user_locks.get(key)
        if lock is None:
            if len(_user_locks) > 500:
                # Prune unlocked locks so the dict cannot grow forever.
                stale_keys = [k for k, v in _user_locks.items() if not v.locked()]
                for k in stale_keys[:250]:
                    _user_locks.pop(k, None)
            lock = threading.Lock()
            _user_locks[key] = lock
        return lock


def backoff_seconds(attempt_number):
    """30s, 60s, 120s, 240s, 480s, capped at 900s (15 min)."""
    n = max(1, int(attempt_number))
    return min(30 * (2 ** (n - 1)), 900)


# ---------------------------------------------------------------------------
# Small DB state helpers (all guarded by expected status to respect Cancel)
# ---------------------------------------------------------------------------

def _get_job(job_id):
    with _db() as c:
        r = c.execute("SELECT * FROM earnon_jobs WHERE id = ?", (job_id,)).fetchone()
        return dict(r) if r else None


def _is_uploading(job_id):
    with _db() as c:
        r = c.execute("SELECT status FROM earnon_jobs WHERE id = ?", (job_id,)).fetchone()
        return bool(r and r["status"] == "uploading")


def _touch_heartbeat(job_id, extra=None):
    fields = dict(extra or {})
    fields["locked_at"] = now_iso()
    fields["updated_at"] = fields["locked_at"]
    assignments = ", ".join(f"{k} = ?" for k in fields)
    with _db() as c:
        c.execute(
            f"UPDATE earnon_jobs SET {assignments} WHERE id = ? AND status = 'uploading'",
            (*fields.values(), job_id),
        )


# True for automatic jobs whose YouTube channel is paused. Manual posts are never held.
_CHANNEL_PAUSED_SQL = """
    earnon_jobs.source = 'auto' AND EXISTS (
        SELECT 1 FROM downloads d JOIN accounts a ON a.id = d.account_id
        WHERE d.id = earnon_jobs.download_id AND a.active = 0
    )
"""


def _hold_if_paused(job_id):
    """Return a claimed job to the queue if its channel was paused meanwhile."""
    with _db() as c:
        cur = c.execute(f"""
            UPDATE earnon_jobs
            SET status = 'queued', locked_at = NULL,
                result_note = 'On hold: channel is paused.', updated_at = ?
            WHERE id = ? AND status = 'uploading' AND {_CHANNEL_PAUSED_SQL}
        """, (now_iso(), job_id))
    return cur.rowcount > 0


def _mark_cancelled(job_id):
    ts = now_iso()
    with _db() as c:
        cur = c.execute("""
            UPDATE earnon_jobs
            SET status = 'cancelled', locked_at = NULL, next_retry_at = NULL,
                result_note = 'Cancelled from portal.', updated_at = ?
            WHERE id = ? AND status = 'uploading'
        """, (ts, job_id))
    return cur.rowcount > 0


def _mark_posted(job_id, post_id, base_url, username, result_note=None):
    ts = now_iso()
    post_url = build_post_url(base_url, post_id, username)
    with _db() as c:
        row = c.execute(
            "SELECT destination, download_id, earnon_username, attempts FROM earnon_jobs WHERE id = ?",
            (job_id,),
        ).fetchone()
        if not row:
            return None
        c.execute("""
            UPDATE earnon_jobs
            SET status = 'posted',
                earnon_post_id = ?,
                post_url = ?,
                post_status = 'posted',
                posted_at = ?,
                next_retry_at = NULL,
                defer_until = NULL,
                defer_reason = NULL,
                last_error = NULL,
                locked_at = NULL,
                result_note = ?,
                updated_at = ?
            WHERE id = ?
        """, (
            post_id,
            post_url,
            ts,
            result_note or "Posted to Earnon.",
            ts,
            job_id,
        ))
        fresh = c.execute("SELECT * FROM earnon_jobs WHERE id = ?", (job_id,)).fetchone()

    f = dict(fresh)
    label = DESTINATION_LABELS.get(f["destination"], f["destination"])
    user_label = f"@{username}" if username else (f"@{f['earnon_username']}" if f["earnon_username"] else "")
    _log_activity(
        "earnon_posted",
        "success",
        f"Posted to Earnon {label} {user_label}: {post_url}".strip(),
        account_id=_download_account_id(f["download_id"]),
        download_id=f["download_id"],
        metadata={
            "earnon_job_id": job_id,
            "earnon_post_id": post_id,
            "post_url": post_url,
            "destination": f["destination"],
            "earnon_username": f.get("earnon_username") or username,
            "attachment_id": f.get("attachment_id"),
        },
    )
    return f


def _mark_failed(job_id, message, attempts=None, record_on_account=None):
    clean_message = scrub_text(message) or "Earnon posting failed."
    ts = now_iso()
    with _db() as c:
        row = c.execute("SELECT * FROM earnon_jobs WHERE id = ?", (job_id,)).fetchone()
        if not row:
            return
        # Never overwrite a job that already succeeded.
        if row["status"] == "posted":
            return
        if attempts is None:
            attempts = int(row["attempts"] or 0)
        c.execute("""
            UPDATE earnon_jobs
            SET status = 'failed',
                attempts = ?,
                last_error = ?,
                result_note = ?,
                next_retry_at = NULL,
                locked_at = NULL,
                updated_at = ?
            WHERE id = ? AND status != 'posted'
        """, (attempts, clean_message, clean_message, ts, job_id))

    d = dict(row)
    label = DESTINATION_LABELS.get(d["destination"], d["destination"])
    _log_activity(
        "earnon_post_failed",
        "failed",
        f"Earnon {label} post failed: {clean_message[:300]}",
        account_id=_download_account_id(d["download_id"]),
        download_id=d["download_id"],
        metadata={
            "earnon_job_id": job_id,
            "attempts": attempts,
            "destination": d["destination"],
        },
    )
    if record_on_account is not None:
        record_account_error(record_on_account, clean_message)


def _defer_job(job_id, reason_code, delay_seconds, note, defer_until_iso=None):
    ts = now_iso()
    next_at = iso_after(delay_seconds)
    with _db() as c:
        cur = c.execute("""
            UPDATE earnon_jobs
            SET status = 'retry',
                next_retry_at = ?,
                defer_until = COALESCE(?, defer_until),
                defer_reason = ?,
                result_note = ?,
                last_error = NULL,
                locked_at = NULL,
                updated_at = ?
            WHERE id = ? AND status = 'uploading'
        """, (next_at, defer_until_iso, reason_code, str(note)[:500], ts, job_id))
    return cur.rowcount > 0


def _schedule_retry(job_id, message, ambiguous=False):
    job = _get_job(job_id)
    if not job or job["status"] != "uploading":
        return False
    clean_message = scrub_text(message)
    attempts = int(job["attempts"] or 0) + 1
    max_attempts = max(1, int(job["max_attempts"] or 5))
    if attempts >= max_attempts:
        _mark_failed(
            job_id,
            f"{clean_message} (failed after {attempts} of {max_attempts} attempts)",
            attempts=attempts,
        )
        return False

    delay = backoff_seconds(attempts)
    note = f"Retry {attempts}/{max_attempts} scheduled in {delay}s."
    post_status = "ambiguous_pending_check" if ambiguous else (job.get("post_status") or None)
    with _db() as c:
        cur = c.execute("""
            UPDATE earnon_jobs
            SET status = 'retry',
                attempts = ?,
                next_retry_at = ?,
                defer_reason = NULL,
                post_status = ?,
                last_error = ?,
                result_note = ?,
                locked_at = NULL,
                updated_at = ?
            WHERE id = ? AND status = 'uploading'
        """, (attempts, iso_after(delay), post_status, clean_message[:1000], note, now_iso(), job_id))
    return cur.rowcount > 0


def _download_account_id(download_id):
    try:
        with _db() as c:
            r = c.execute("SELECT account_id FROM downloads WHERE id = ?", (download_id,)).fetchone()
            return r["account_id"] if r else None
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Queue claim & scheduling entry point
# ---------------------------------------------------------------------------

def recover_orphaned_uploads_on_startup():
    """Called once at process start before the scheduler starts."""
    with _db() as c:
        c.execute("""
            UPDATE earnon_jobs
            SET status = 'queued', locked_at = NULL, next_retry_at = NULL, updated_at = ?
            WHERE status = 'uploading'
        """, (now_iso(),))


def _reclaim_stale_uploads():
    cutoff = iso_after(-STALE_UPLOAD_SECONDS)
    with _db() as c:
        c.execute("""
            UPDATE earnon_jobs
            SET status = 'queued', locked_at = NULL, next_retry_at = NULL,
                result_note = 'Recovered interrupted upload session; resuming completed parts.',
                updated_at = ?
            WHERE status = 'uploading'
              AND (locked_at IS NULL OR locked_at < ?)
        """, (now_iso(), cutoff))


def _claim_due_jobs(batch_size):
    now = now_iso()
    claimed = []
    with _db() as c:
        rows = c.execute(f"""
            SELECT id FROM earnon_jobs
            WHERE (status = 'queued'
               OR (status = 'retry' AND (next_retry_at IS NULL OR next_retry_at <= ?)))
              AND NOT ({_CHANNEL_PAUSED_SQL})
            ORDER BY id ASC
            LIMIT ?
        """, (now, int(batch_size))).fetchall()
        candidates = [r["id"] for r in rows]

    for job_id in candidates:
        ts = now_iso()
        with _db() as c:
            cur = c.execute("""
                UPDATE earnon_jobs
                SET status = 'uploading', locked_at = ?, updated_at = ?
                WHERE id = ? AND (status = 'queued' OR status = 'retry')
            """, (ts, ts, job_id))
        if cur.rowcount == 1:
            claimed.append(job_id)
    return claimed


def process_earnon_queue(batch_size=12, max_workers=3):
    """Process one batch of due Earnon jobs. Safe against overlapping ticks."""
    if not _running_guard.acquire(blocking=False):
        return {"skipped": True, "processed": 0, "job_ids": []}

    try:
        _reclaim_stale_uploads()
        claimed = _claim_due_jobs(min(max(1, int(batch_size)), 50))
        if not claimed:
            return {"skipped": False, "processed": 0, "job_ids": []}

        with ThreadPoolExecutor(max_workers=max(1, int(max_workers))) as pool:
            futures = [pool.submit(_process_job_safe, jid) for jid in claimed]
            for fut in futures:
                try:
                    fut.result()
                except Exception:
                    _log_exception("Unhandled exception collecting Earnon job future")

        return {"skipped": False, "processed": len(claimed), "job_ids": claimed}
    finally:
        _running_guard.release()


def _process_job_safe(job_id):
    try:
        _process_job(job_id)
    except Exception as exc:
        _log_exception("Unexpected Earnon worker failure for job %s", job_id)
        message = scrub_text(f"{type(exc).__name__}: {exc}")
        _schedule_retry(job_id, message, ambiguous=False)


# ---------------------------------------------------------------------------
# Source reader (local MP4 or S3 ranged reads)
# ---------------------------------------------------------------------------

class _VideoSource:
    def __init__(self, download):
        self.download = download
        self.local_path = None
        self.bucket = None
        self.key = None
        self.s3_client = None
        self.size = 0
        self._open()

    def _open(self):
        fp = self.download.get("file_path")
        if fp:
            p = Path(fp)
            if p.is_file():
                size = p.stat().st_size
                if size > 0:
                    self.local_path = p
                    self.size = size
                    return

        s3_key = self.download.get("s3_key")
        if s3_key:
            self.s3_client = _RUNTIME["s3_provider"]()
            self.bucket = self.download.get("s3_bucket") or _RUNTIME["s3_bucket_provider"]()
            if not self.bucket:
                raise EarnonApiError("S3 bucket is not configured for this download.", code="s3_missing", retryable=False)
            self.key = s3_key
            try:
                head = self.s3_client.head_object(Bucket=self.bucket, Key=self.key)
            except (ClientError, BotoCoreError) as exc:
                raise EarnonApiError(
                    f"Could not read S3 object metadata ({getattr(exc, 'response', {}).get('Error', {}).get('Code', type(exc).__name__) if isinstance(exc, ClientError) else type(exc).__name__}).",
                    code="s3_head",
                    retryable=True,
                ) from None
            self.size = int(head.get("ContentLength") or 0)
            if self.size <= 0:
                raise EarnonApiError("Stored S3 video object is empty.", code="source_empty", retryable=False)
            return

        raise EarnonApiError(
            "Video file is not available locally or in S3 for this download.",
            code="source_missing",
            retryable=False,
        )

    def read_range(self, start, end_inclusive):
        expected = end_inclusive - start + 1
        if self.local_path is not None:
            with open(self.local_path, "rb") as fh:
                fh.seek(start)
                data = fh.read(expected)
        else:
            try:
                resp = self.s3_client.get_object(
                    Bucket=self.bucket,
                    Key=self.key,
                    Range=f"bytes={start}-{end_inclusive}",
                )
                body = resp["Body"]
                try:
                    data = body.read()
                finally:
                    close_fn = getattr(body, "close", None)
                    if callable(close_fn):
                        close_fn()
            except (ClientError, BotoCoreError) as exc:
                raise EarnonApiError(
                    "Network/S3 error while reading a video byte range.",
                    code="s3_range",
                    retryable=True,
                ) from None

        if len(data) != expected:
            raise EarnonApiError(
                f"Unexpected short read from video source (got {len(data)} bytes, expected {expected}).",
                code="short_read",
                retryable=True,
            )
        return data


def _probe_dimensions(local_path):
    ffprobe = shutil.which("ffprobe")
    if not ffprobe or not local_path:
        return None, None
    try:
        proc = subprocess.run(
            [
                ffprobe, "-v", "error",
                "-select_streams", "v:0",
                "-show_entries", "stream=width,height",
                "-of", "json",
                str(local_path),
            ],
            capture_output=True,
            timeout=15,
            check=False,
        )
        if proc.returncode != 0:
            return None, None
        data = json.loads(proc.stdout.decode("utf-8", errors="replace") or "{}")
        streams = data.get("streams") or []
        if streams:
            w = int(streams[0].get("width") or 0)
            h = int(streams[0].get("height") or 0)
            if w > 0 and h > 0:
                return w, h
    except Exception:
        pass
    return None, None


def _clean_mp4_name(download):
    import re
    raw = str(download.get("title") or "video")
    slug = re.sub(r"[^A-Za-z0-9_-]+", "-", raw).strip("-_")[:60] or "video"
    return f"{slug}_{download['id']}.mp4"


# ---------------------------------------------------------------------------
# Job execution stages
# ---------------------------------------------------------------------------

def _process_job(job_id):
    with _db() as c:
        row = c.execute("SELECT * FROM earnon_jobs WHERE id = ?", (job_id,)).fetchone()
        if not row or row["status"] != "uploading":
            return
        job = dict(row)
        dl_row = c.execute("SELECT * FROM downloads WHERE id = ?", (job["download_id"],)).fetchone()
        ea_row = (
            c.execute("SELECT * FROM earnon_accounts WHERE id = ?", (job["earnon_account_id"],)).fetchone()
            if job.get("earnon_account_id") else None
        )

    if not dl_row or dl_row["status"] != "downloaded":
        _mark_failed(job_id, "Download record is missing or is no longer in 'downloaded' status.")
        return
    download = dict(dl_row)

    if not ea_row:
        _mark_failed(job_id, "The Earnon user mapping for this job was deleted.")
        return
    mapping = dict(ea_row)

    lock_key = (job["earnon_base_url"], str(job.get("earnon_user_id") or mapping.get("earnon_user_id") or mapping["email"].lower()))
    user_lock = _user_lock(lock_key)
    with user_lock:
        if not _is_uploading(job_id) or _hold_if_paused(job_id):
            return
        _touch_heartbeat(job_id)
        try:
            _run_pipeline(job, download, mapping)
        except EarnonApiError as exc:
            _handle_pipeline_error(job, exc, mapping, stage="pipeline")
        except Exception as exc:
            _log_exception("Earnon job %s pipeline exception", job_id)
            _schedule_retry(job_id, f"{type(exc).__name__}: {scrub_text(str(exc))}", ambiguous=False)


def _run_pipeline(job, download, mapping):
    job_id = job["id"]
    try:
        password = decrypt_password(mapping["password_enc"])
    except Exception as exc:
        _mark_failed(job_id, str(exc), record_on_account=mapping["id"])
        return

    client = EarnonClient(job["earnon_base_url"], email=mapping["email"], password=password)

    # --- Stage A: Auth + profile ---
    try:
        client.get_token()
        me = client.get_me()
    except EarnonApiError as exc:
        if not exc.retryable or exc.code in ("requires_2fa", "invalid_credentials", "email_not_verified"):
            _mark_failed(job_id, f"Earnon sign-in failed: {exc.message}", record_on_account=mapping["id"])
        else:
            _schedule_retry(job_id, f"Earnon sign-in temporarily failed: {exc.message}")
        return

    if mapping.get("earnon_user_id") and me.get("id") is not None and int(me["id"]) != int(mapping["earnon_user_id"]):
        _mark_failed(
            job_id,
            f"Signed-in Earnon user (#{me.get('id')}) does not match the saved mapping user "
            f"(#{mapping['earnon_user_id']}). Please re-save the Earnon user in the portal.",
            record_on_account=mapping["id"],
        )
        return

    username = me.get("username") or job.get("earnon_username")
    updates = {}
    if me.get("id") is not None and job.get("earnon_user_id") != me.get("id"):
        updates["earnon_user_id"] = me.get("id")
    if username and job.get("earnon_username") != username:
        updates["earnon_username"] = username
    if updates:
        _touch_heartbeat(job_id, updates)
        job.update(updates)

    # --- Stage B: Eligibility check (before uploading any bytes) ---
    try:
        check = client.create_post_check()
    except EarnonApiError as exc:
        if exc.code == "requires_2fa" or not exc.retryable:
            _mark_failed(job_id, f"Earnon posting eligibility check failed: {exc.message}", record_on_account=mapping["id"])
        else:
            _schedule_retry(job_id, f"Earnon eligibility check temporarily failed: {exc.message}")
        return

    apply_user_snapshot(mapping["id"], me, check, error_text=None)

    reason = str(check.get("reason") or "")
    can_post = check.get("can_post")
    try:
        cooling_wait = int(check.get("cooling_wait_seconds") or 0)
    except (TypeError, ValueError):
        cooling_wait = 0

    if reason == "NOT_A_CREATOR":
        msg = check.get("message") or "This Earnon account is not registered as a creator (Earnon requires creator status to post)."
        _mark_failed(job_id, str(msg))
        return

    if reason == "UNAUTHENTICATED":
        _mark_failed(job_id, "Earnon reported this session as unauthenticated.")
        return

    if reason == "COOLING_PERIOD_ACTIVE" or (can_post is False and cooling_wait > 0):
        wait = max(5, min(cooling_wait or 60, 7200))
        msg = check.get("message") or f"Earnon post cooldown is active. Retrying after cooldown."
        _defer_job(job_id, "cooldown", wait + 5, f"{msg} (resuming in ~{wait + 5}s)")
        return

    if reason == "DAILY_LIMIT_REACHED":
        _defer_for_daily_limit(job_id, check.get("message") or "Daily Earnon posting limit reached.")
        return

    if can_post is False:
        # Unknown soft block from eligibility — defer gently without burning attempts.
        msg = check.get("message") or "Earnon eligibility check currently says can_post=false."
        _defer_job(job_id, "cooldown", 300, f"{msg} (re-checking in 5 minutes)")
        return

    # --- Stage D: Multipart upload (skipped if attachment_id already exists) ---
    attachment_id = job.get("attachment_id")
    if not attachment_id:
        attachment_id = _ensure_uploaded(client, job, download)
        if not attachment_id:
            # Cancelled mid-upload (or failed internally with status update already done).
            return

    if not _is_uploading(job_id):
        # Cancelled while upload was finishing — attachment_id was still saved for future reuse.
        return

    # --- Stage E: Create post on the chosen destination ---
    dest = job["destination"]
    if dest in ("feed", "show-off") and not job.get("thumbnail_key"):
        _add_thumbnail(client, job, download, attachment_id)
    if job.get("post_status") == "ambiguous_pending_check" and dest in ("feed", "show-off"):
        found_id = client.find_post_with_attachment(username, attachment_id, dest)
        if found_id:
            _mark_posted(
                job_id, found_id, job["earnon_base_url"], username,
                result_note="Recovered existing Earnon post from an earlier attempt (no duplicate created).",
            )
            return

    if not _is_uploading(job_id) or _hold_if_paused(job_id):
        return

    caption = job.get("caption") or ""
    price = float(job.get("price") or 0)
    is_adult = bool(job.get("is_adult"))
    channel_id = job.get("channel_id")
    aid_str = str(attachment_id)

    try:
        if dest == "feed":
            payload = {
                "text": caption,
                "content_type": "video",
                "attachments": [{"attachmentID": aid_str}],
                "price": price,
                "is_adult": is_adult,
                "postCurrency": "usd",
            }
            if channel_id:
                payload["channel_id"] = int(channel_id)
            post_id, _ = client.store_feed(payload)
        elif dest == "show-off":
            payload = {
                "attachmentID": aid_str,
                "content_type": "show-off",
                "text": caption,
                "price": price,
                "is_adult": is_adult,
            }
            if channel_id:
                payload["channel_id"] = int(channel_id)
            post_id, _ = client.store_showoff(payload)
        else:  # story
            payload = {
                "attachmentID": aid_str,
                "text": caption,
                "price": 0,
                "postExpireDate": story_expire_utc(),
                "is_adult": is_adult,
            }
            if channel_id:
                payload["channel_id"] = int(channel_id)
            post_id, _ = client.create_story(payload)
    except EarnonApiError as exc:
        _handle_store_error(job, exc, client, username, attachment_id, mapping)
        return

    _mark_posted(job_id, post_id, job["earnon_base_url"], username)


def _add_thumbnail(client, job, download, attachment_id):
    """Pick a video frame and attach it. On failure the job retries before posting."""
    _touch_heartbeat(job["id"], {"result_note": "Creating thumbnail."})
    source = _VideoSource(download)
    if source.local_path is not None:
        location = source.local_path
    else:
        location = source.s3_client.generate_presigned_url(
            "get_object", Params={"Bucket": source.bucket, "Key": source.key}, ExpiresIn=900
        )
    try:
        jpeg = create_thumbnail(location)
    except ThumbnailError as exc:
        raise EarnonApiError(str(exc), code="thumbnail", retryable=exc.retryable) from None

    key = client.upload_thumbnail(attachment_id, jpeg)
    _touch_heartbeat(job["id"], {"thumbnail_key": key, "result_note": "Thumbnail added."})


def _defer_for_daily_limit(job_id, message):
    job = _get_job(job_id)
    if not job:
        return
    defer_until = job.get("defer_until") or iso_after(24 * 3600)
    until_dt = parse_iso(defer_until)
    if until_dt is not None and utc_now() >= until_dt:
        _mark_failed(
            job_id,
            f"{message} Daily limit is still active after 24 hours — click Retry once the daily window resets.",
        )
        return
    _defer_job(
        job_id,
        "daily_limit",
        30 * 60,
        f"{message} (will check again in 30 minutes)",
        defer_until_iso=defer_until,
    )


def _ensure_uploaded(client, job, download):
    """Upload via multipart with checkpointing; returns attachment_id or None."""
    job_id = job["id"]
    source = _VideoSource(download)
    size = source.size
    total_parts = max(1, math.ceil(size / PART_MIN_BYTES))
    part_size = PART_MIN_BYTES
    if total_parts > 9000:
        part_size = math.ceil(size / 9000 / (1024 * 1024)) * (1024 * 1024)
        total_parts = max(1, math.ceil(size / part_size))

    upload_id = job.get("upload_id")
    upload_key = job.get("upload_key")
    if upload_id and upload_key:
        try:
            completed = json.loads(job.get("parts_json") or "{}")
        except (TypeError, ValueError):
            completed = {}
        if not isinstance(completed, dict):
            completed = {}
    else:
        completed = {}

    if not upload_id or not upload_key:
        w, h = (None, None)
        if source.local_path is not None:
            w, h = _probe_dimensions(source.local_path)
        post_type = "show-off" if job["destination"] == "show-off" else "post"
        upload_id, upload_key = client.init_multipart(
            name=_clean_mp4_name(download),
            post_type=post_type,
            width=w,
            height=h,
        )
        # Fresh multipart session: completed parts from any older session cannot apply.
        completed = {}
        _touch_heartbeat(job_id, {
            "upload_id": upload_id,
            "upload_key": upload_key,
            "parts_json": "{}",
            "result_note": "Multipart upload initialized.",
        })

    for part_number in range(1, total_parts + 1):
        key = str(part_number)
        if key in completed and completed[key]:
            continue
        if not _is_uploading(job_id):
            return None

        start = (part_number - 1) * part_size
        end = min(size, part_number * part_size) - 1
        data_bytes = source.read_range(start, end)

        presigned_url = client.presign_part(upload_id, upload_key, part_number)
        etag = client.upload_part(presigned_url, data_bytes).replace('"', "").strip()
        completed[key] = etag
        _touch_heartbeat(job_id, {
            "parts_json": json.dumps(completed),
            "result_note": f"Uploaded part {part_number}/{total_parts}.",
        })

    if not _is_uploading(job_id):
        return None

    parts_payload = [
        {"ETag": str(completed[str(n)]).replace('"', "").strip(), "PartNumber": n}
        for n in range(1, total_parts + 1)
    ]

    # Complete may safely be retried with identical parts if it failed mid-flight;
    # once attachment_id is persisted we never call complete again.
    attachment_id = client.complete_multipart(upload_id, upload_key, parts_payload)
    ts = now_iso()
    with _db() as c:
        c.execute(
            "UPDATE earnon_jobs SET attachment_id = ?, updated_at = ? WHERE id = ? AND attachment_id IS NULL",
            (str(attachment_id), ts, job_id),
        )
    return str(attachment_id)


def _handle_pipeline_error(job, exc, mapping, stage="pipeline"):
    job_id = job["id"]
    clean_msg = scrub_text(exc.message, [mapping.get("password_enc")])

    if exc.code in ("invalid_credentials", "requires_2fa", "email_not_verified", "account_blocked", "not_a_creator"):
        _mark_failed(job_id, clean_msg, record_on_account=mapping["id"])
        return

    if exc.status == 429 or exc.code in ("cooling", "daily_limit"):
        if exc.code == "daily_limit":
            _defer_for_daily_limit(job_id, clean_msg)
        else:
            wait = float(exc.retry_after or 120)
            _defer_job(job_id, "cooldown", max(15.0, wait) + 5, f"{clean_msg} (deferred without counting an attempt)")
        return

    if not exc.retryable:
        _mark_failed(job_id, clean_msg, record_on_account=mapping["id"] if exc.code in ("forbidden", "auth") else None)
        return

    _schedule_retry(job_id, clean_msg, ambiguous=False)


def _handle_store_error(job, exc, client, username, attachment_id, mapping):
    job_id = job["id"]
    dest = job["destination"]
    clean_msg = scrub_text(exc.message, [mapping.get("password_enc")])

    # 429s are emitted by controller pre-checks before any post row is inserted — safe to defer.
    if exc.status == 429 or exc.code in ("cooling", "daily_limit", "rate_limited"):
        if exc.code == "daily_limit":
            _defer_for_daily_limit(job_id, clean_msg)
        else:
            wait = float(exc.retry_after or 120)
            _defer_job(job_id, "cooldown", max(15.0, wait) + 5, f"{clean_msg} (waiting before retry)")
        return

    # Definitive non-retryable rejections (422 validation/permissions, 403 creator/2FA, 401, etc.).
    if exc.code == "post_unconfirmed" and exc.status and 400 <= exc.status < 500 and exc.status != 429:
        _mark_failed(job_id, clean_msg)
        return
    if not exc.retryable and exc.code != "post_unconfirmed":
        _mark_failed(
            job_id,
            clean_msg,
            record_on_account=mapping["id"] if exc.code in ("invalid_credentials", "requires_2fa", "forbidden", "account_blocked") else None,
        )
        return

    # Ambiguous failure (network timeout, HTTP 5xx, or HTTP 200 with success:false):
    # the post may already exist on Earnon.
    if dest in ("feed", "show-off"):
        found_id = client.find_post_with_attachment(username, attachment_id, dest)
        if found_id:
            _mark_posted(
                job_id, found_id, job["earnon_base_url"], username,
                result_note="Recovered existing Earnon post after an ambiguous response (no duplicate created).",
            )
            return
        if job.get("is_adult"):
            _mark_failed(
                job_id,
                f"Earnon post response was uncertain ({clean_msg}). Adult posts are hidden from public "
                "lookup — check your Earnon profile before clicking Retry to avoid a duplicate post.",
            )
            return
        _schedule_retry(job_id, f"Earnon post response was uncertain: {clean_msg}", ambiguous=True)
        return

    # Stories cannot be looked up via profile posts endpoint (stories are filtered out).
    # Never blindly auto-retry them — fail so the user can check their profile first.
    _mark_failed(
        job_id,
        f"Story request returned an ambiguous response ({clean_msg}). "
        "Check your Earnon stories before clicking Retry to avoid a duplicate story.",
    )

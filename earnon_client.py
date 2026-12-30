"""
HTTP client for Earnon's native REST API (Laravel JWT auth + S3 multipart upload).

Transport: urllib3 (already installed via boto3). Hidden urllib3 retries are
disabled (`retries=False`) so retry/backoff/dedupe decisions live exclusively in
our worker — never letting the transport silently re-POST a post creation.
"""

import base64
import json
import re
import threading
import time
from urllib.parse import quote, urlencode, urlparse

import urllib3
from urllib3.exceptions import HTTPError as Urllib3HTTPError

# No implicit retries at the HTTP pool layer.
HTTP = urllib3.PoolManager(num_pools=8, maxsize=16, retries=False)

DEFAULT_TIMEOUT = urllib3.Timeout(connect=15, read=60)
SIGNIN_TIMEOUT = urllib3.Timeout(connect=15, read=45)
UPLOAD_TIMEOUT = urllib3.Timeout(connect=15, read=300)
STORE_TIMEOUT = urllib3.Timeout(connect=15, read=90)
COMPLETE_TIMEOUT = urllib3.Timeout(connect=15, read=120)

_TOKEN_CACHE = {}
_TOKEN_LOCK = threading.Lock()


class EarnonApiError(Exception):
    def __init__(self, message, status=None, code="upstream", retryable=True, retry_after=None):
        self.message = str(message or "Earnon request failed.")[:1000]
        self.status = status
        self.code = code
        self.retryable = bool(retryable)
        self.retry_after = retry_after
        super().__init__(self.message)


def scrub_text(value, extra_secrets=None):
    """Remove tokens, passwords and presigned S3 query strings from error text."""
    text = str(value or "")

    def _clean_url(match):
        url = match.group(0)
        if "?" in url:
            base, qs = url.split("?", 1)
            low = qs.lower()
            if "x-amz-" in low or "signature=" in low or "credential" in low:
                return base + "?[redacted]"
        return url

    text = re.sub(r"https?://[^\s\"'<>]+", _clean_url, text)
    text = re.sub(r"Bearer\s+[A-Za-z0-9._\-~+/=]+", "Bearer [redacted]", text, flags=re.I)

    for secret in extra_secrets or ():
        if secret and len(str(secret)) >= 3:
            text = text.replace(str(secret), "[redacted]")

    return text[:1000]


def validate_base_url(raw_url):
    url = str(raw_url or "").strip().rstrip("/")
    if not url:
        raise ValueError("Earnon API base URL is required.")

    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc or not parsed.hostname:
        raise ValueError("Earnon API base URL must start with http:// or https:// (e.g. https://dev.earnon.ai/api).")
    if parsed.username or parsed.password:
        raise ValueError("Do not put usernames or passwords inside the API base URL.")
    if parsed.query or parsed.fragment:
        raise ValueError("Earnon API base URL cannot contain query strings or fragments.")

    return url


def site_root_for(base_url):
    """https://dev.earnon.ai/api -> https://dev.earnon.ai"""
    normalized = validate_base_url(base_url)
    parsed = urlparse(normalized)
    path = parsed.path.rstrip("/")
    if path.endswith("/api"):
        path = path[:-4]
    return f"{parsed.scheme}://{parsed.netloc}{path}".rstrip("/")


def build_post_url(base_url, post_id, username=None):
    if not post_id:
        return None
    root = site_root_for(base_url)
    clean_user = quote(str(username or "").lstrip("@"), safe="._-")
    if clean_user:
        return f"{root}/posts/{int(post_id)}/{clean_user}"
    return f"{root}/posts/{int(post_id)}"


def _jwt_exp(token):
    try:
        parts = str(token).split(".")
        if len(parts) < 2:
            return None
        payload_part = parts[1] + "=" * (-len(parts[1]) % 4)
        payload = json.loads(base64.urlsafe_b64decode(payload_part.encode("ascii")))
        exp = payload.get("exp")
        return float(exp) if exp is not None else None
    except Exception:
        return None


def _token_is_fresh(entry):
    if not entry or not entry.get("token"):
        return False
    exp = entry.get("exp")
    if exp is None:
        return True
    # Refresh 5 minutes before expiry (30-day tokens).
    return (time.time() + 300) < exp


def _extract_message(body):
    if not isinstance(body, dict):
        return ""

    msg = body.get("message") or body.get("error") or ""
    if isinstance(msg, dict):
        msg = ""
    msg = str(msg or "").strip()

    errors = body.get("errors")
    details = []
    if isinstance(errors, dict):
        for field, values in list(errors.items())[:5]:
            if isinstance(values, list):
                joined = " ".join(str(v) for v in values[:2])
            else:
                joined = str(values)
            if joined and joined not in msg:
                details.append(f"{field}: {joined}")
    elif isinstance(errors, list):
        for item in errors[:3]:
            joined = str(item or "").strip()
            if joined and joined not in msg and joined not in details:
                details.append(joined)

    combined = msg
    for d in details:
        if d not in combined:
            combined = f"{combined} — {d}" if combined else d
    return combined.strip()


def _to_float(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _map_http_error(status, body, headers, is_signin=False, secrets=None):
    message = _extract_message(body)
    data = body.get("data") if isinstance(body, dict) and isinstance(body.get("data"), dict) else {}
    msg_low = message.lower()

    requires_2fa = (
        (isinstance(body, dict) and body.get("requires_2fa"))
        or data.get("requires_2fa")
        or (status == 403 and ("two-factor" in msg_low or "2fa" in msg_low))
    )
    requires_otp = (
        (isinstance(body, dict) and body.get("requires_otp_verification"))
        or data.get("requires_otp_verification")
        or "email" in msg_low and ("not verified" in msg_low or "verify" in msg_low and "verification" in msg_low)
    )

    if requires_2fa:
        return EarnonApiError(
            "Two-factor authentication (2FA) is required for this Earnon account. "
            "Turn off 2FA for this bot account in Earnon security settings.",
            status=status,
            code="requires_2fa",
            retryable=False,
        )

    if requires_otp:
        return EarnonApiError(
            message or "This Earnon account's email is not verified. Verify its email in Earnon first.",
            status=status,
            code="email_not_verified",
            retryable=False,
        )

    if status == 401:
        default_msg = "Invalid Earnon email or password." if is_signin else "Earnon session was rejected (unauthorized)."
        return EarnonApiError(
            message or default_msg,
            status=401,
            code="invalid_credentials" if is_signin else "auth",
            retryable=False,
        )

    if status == 403:
        code = "forbidden"
        if "only verified creators" in msg_low or "creator" in msg_low and "only" in msg_low:
            code = "not_a_creator"
        elif any(word in msg_low for word in ("suspend", "deactivat", "banned", "blocked by admin")):
            code = "account_blocked"
        return EarnonApiError(
            message or "Access denied by Earnon (HTTP 403).",
            status=403,
            code=code,
            retryable=False,
        )

    if status == 422:
        return EarnonApiError(
            message or "Earnon rejected the request (validation failed).",
            status=422,
            code="validation",
            retryable=False,
        )

    if status == 429:
        retry_after = (
            _to_float(headers.get("Retry-After"))
            or _to_float(data.get("cooling_wait_seconds"))
            or _to_float(body.get("cooling_wait_seconds") if isinstance(body, dict) else None)
            or _to_float(data.get("retry_after"))
            or _to_float(body.get("retry_after") if isinstance(body, dict) else None)
        )
        code = "rate_limited"
        if "maximum limit" in msg_low or "daily" in msg_low or "per day" in msg_low or "today" in msg_low:
            code = "daily_limit"
        elif "wait" in msg_low or "cooling" in msg_low or "publishing" in msg_low:
            code = "cooling"
        return EarnonApiError(
            message or "Earnon posting limit or cooldown active (HTTP 429).",
            status=429,
            code=code,
            retryable=True,
            retry_after=retry_after,
        )

    if status == 408 or status >= 500:
        default_msg = f"Earnon server error (HTTP {status})."
        if message.lower() in ("", "server error", "internal server error"):
            message = default_msg
        elif status >= 500 and f"HTTP {status}" not in message:
            message = f"{message} (HTTP {status})"
        return EarnonApiError(
            message or default_msg,
            status=status,
            code="upstream",
            retryable=True,
        )

    return EarnonApiError(
        message or f"Earnon request failed (HTTP {status}).",
        status=status,
        code="http_error",
        retryable=False,
    )


class EarnonClient:
    """One client per (base_url, credentials); token cache shared per (base_url, email)."""

    def __init__(self, base_url, email=None, password=None):
        self.base_url = validate_base_url(base_url)
        self.email = (email or "").strip()
        self.password = password or ""
        self._instance_token = None

    # ------------------------------------------------------------------
    # Auth
    # ------------------------------------------------------------------

    def _secrets(self):
        return [self.password] if self.password else []

    def invalidate_token(self, rejected_token=None):
        key = (self.base_url, self.email.lower())
        with _TOKEN_LOCK:
            if rejected_token is not None and self._instance_token and self._instance_token != rejected_token:
                pass
            else:
                self._instance_token = None
            entry = _TOKEN_CACHE.get(key)
            if entry and (rejected_token is None or entry.get("token") == rejected_token):
                _TOKEN_CACHE.pop(key, None)

    def _store_token(self, token, fallback_expires_in=None):
        exp = _jwt_exp(token)
        if exp is None:
            exp = time.time() + float(fallback_expires_in or 3600)
        key = (self.base_url, self.email.lower())
        with _TOKEN_LOCK:
            _TOKEN_CACHE[key] = {"token": token, "exp": exp}
            self._instance_token = token
        return token

    def signin_explicit(self, email, password):
        """Verify explicit credentials from the portal (ignores cached token)."""
        email = (email or "").strip()
        password = password or ""
        if not email or not password:
            raise EarnonApiError("Email and password are required.", code="validation", retryable=False)

        body = self._request(
            "POST",
            "/auth/signin",
            json_body={"email": email, "password": password, "device_name": "autopost"},
            token=None,
            use_auth=False,
            is_signin=True,
            timeout=SIGNIN_TIMEOUT,
        )
        data = body.get("data") if isinstance(body, dict) and isinstance(body.get("data"), dict) else {}
        if body.get("requires_2fa") or data.get("requires_2fa"):
            raise EarnonApiError(
                "Two-factor authentication (2FA) is enabled on this Earnon account. Turn it off in Earnon security settings.",
                status=403,
                code="requires_2fa",
                retryable=False,
            )

        token = data.get("access_token") or (body.get("access_token") if isinstance(body, dict) else None)
        if not token:
            raise EarnonApiError(
                "Earnon sign-in response did not include an access token.",
                code="upstream",
                retryable=False,
            )

        self.email = email
        self.password = password
        token = self._store_token(token, data.get("expires_in"))
        return {"token": token, "data": data}

    def get_token(self, force=False):
        key = (self.base_url, self.email.lower())
        if not force:
            if _token_is_fresh({"token": self._instance_token, "exp": _jwt_exp(self._instance_token)}):
                return self._instance_token
            with _TOKEN_LOCK:
                cached = _TOKEN_CACHE.get(key)
                if _token_is_fresh(cached):
                    self._instance_token = cached["token"]
                    return cached["token"]

        if not self.email or not self.password:
            raise EarnonApiError("Earnon email/password is not configured.", code="auth", retryable=False)

        body = self._request(
            "POST",
            "/auth/signin",
            json_body={"email": self.email, "password": self.password, "device_name": "autopost"},
            token=None,
            use_auth=False,
            is_signin=True,
            timeout=SIGNIN_TIMEOUT,
        )
        data = body.get("data") if isinstance(body, dict) and isinstance(body.get("data"), dict) else {}
        if body.get("requires_2fa") or data.get("requires_2fa"):
            raise EarnonApiError(
                "Two-factor authentication (2FA) is enabled on this Earnon account. Turn it off in Earnon security settings.",
                status=403,
                code="requires_2fa",
                retryable=False,
            )
        token = data.get("access_token") or body.get("access_token")
        if not token:
            raise EarnonApiError("Sign-in response missing access token.", code="upstream", retryable=True)
        return self._store_token(token, data.get("expires_in"))

    # ------------------------------------------------------------------
    # HTTP plumbing
    # ------------------------------------------------------------------

    def _send(self, method, url, headers, body_bytes, timeout):
        try:
            resp = HTTP.request(
                method,
                url,
                body=body_bytes,
                headers=headers,
                timeout=timeout or DEFAULT_TIMEOUT,
                preload_content=True,
                retries=False,
            )
            return resp.status, resp.headers, resp.data or b""
        except Urllib3HTTPError as exc:
            # Never embed raw exception strings (they can contain full URLs with query strings).
            raise EarnonApiError(
                f"Network error connecting to Earnon ({type(exc).__name__}).",
                code="network",
                retryable=True,
            ) from None

    def _request(
        self,
        method,
        path,
        json_body=None,
        token=None,
        use_auth=False,
        is_signin=False,
        retry_401=True,
        timeout=None,
    ):
        url = path if path.startswith("http://") or path.startswith("https://") else self.base_url + path

        headers = {
            "Accept": "application/json",
            "User-Agent": "autopost-earnon/1.0",
        }

        if token is None and use_auth:
            token = self.get_token()
        if token:
            headers["Authorization"] = f"Bearer {token}"

        body_bytes = None
        if json_body is not None:
            body_bytes = json.dumps(json_body).encode("utf-8")
            headers["Content-Type"] = "application/json"

        status, resp_headers, raw = self._send(method, url, headers, body_bytes, timeout)

        if status == 204:
            parsed = {}
        else:
            try:
                parsed = json.loads(raw.decode("utf-8", errors="replace")) if raw else {}
            except ValueError:
                parsed = {}

        if status == 401 and use_auth and retry_401 and not is_signin:
            self.invalidate_token(rejected_token=token)
            return self._request(
                method,
                path,
                json_body=json_body,
                token=None,
                use_auth=True,
                is_signin=False,
                retry_401=False,
                timeout=timeout,
            )

        if status < 200 or status >= 300:
            err = _map_http_error(
                status,
                parsed if isinstance(parsed, dict) else {},
                resp_headers,
                is_signin=is_signin,
            )
            raise EarnonApiError(
                scrub_text(err.message, self._secrets()),
                status=err.status,
                code=err.code,
                retryable=err.retryable,
                retry_after=err.retry_after,
            ) from None

        return parsed

    # ------------------------------------------------------------------
    # Earnon endpoints
    # ------------------------------------------------------------------

    def get_me(self):
        body = self._request("GET", "/user", use_auth=True)
        me = body
        if isinstance(me, dict) and isinstance(me.get("data"), dict) and "id" in me["data"]:
            me = me["data"]
        if not isinstance(me, dict) or me.get("id") is None:
            raise EarnonApiError("Unexpected user profile response from Earnon.", code="upstream", retryable=True)
        return me

    def create_post_check(self):
        body = self._request("GET", "/v1/posts/create-post-check", use_auth=True)
        data = body.get("data") if isinstance(body, dict) else None
        return data if isinstance(data, dict) else {}

    def list_channels(self):
        body = self._request("GET", "/v1/posts/get-channel-list", use_auth=True)
        if isinstance(body, dict):
            channels = body.get("channels") or []
        elif isinstance(body, list):
            channels = body
        else:
            channels = []
        return [c for c in channels if isinstance(c, dict) and c.get("id") is not None]

    def init_multipart(self, name, post_type, width=None, height=None):
        payload = {"name": name, "type": "video/mp4", "post_type": post_type}
        if width and height:
            payload["width"] = int(width)
            payload["height"] = int(height)

        body = self._request("POST", "/v1/s3/multipart/init", json_body=payload, use_auth=True)
        data = body
        if isinstance(body, dict) and isinstance(body.get("data"), dict) and "uploadId" in body["data"]:
            data = body["data"]
        upload_id = data.get("uploadId") if isinstance(data, dict) else None
        key = data.get("key") if isinstance(data, dict) else None
        if not upload_id or not key:
            raise EarnonApiError("Multipart init did not return uploadId/key.", code="upstream", retryable=True)
        return str(upload_id), str(key)

    def presign_part(self, upload_id, key, part_number):
        qs = urlencode({"uploadId": upload_id, "key": key, "partNumber": int(part_number)})
        body = self._request("GET", f"/v1/s3/multipart/presign-part?{qs}", use_auth=True)
        url = body.get("url") if isinstance(body, dict) else None
        if not url:
            raise EarnonApiError("Presign response did not include a url.", code="upstream", retryable=True)
        return str(url)

    def upload_part(self, presigned_url, data_bytes, content_type="video/mp4"):
        headers = {"Content-Type": content_type}
        try:
            status, resp_headers, _ = self._send("PUT", presigned_url, headers, data_bytes, UPLOAD_TIMEOUT)
        except EarnonApiError as exc:
            raise EarnonApiError(exc.message, code="network", retryable=True) from None

        if status != 200:
            raise EarnonApiError(
                f"Storage rejected part upload (HTTP {status}).",
                status=status,
                code="storage_upload",
                retryable=True,
            )
        etag = resp_headers.get("ETag") or resp_headers.get("etag")
        if not etag:
            raise EarnonApiError("Part upload response is missing an ETag header.", code="storage_upload", retryable=True)
        # Earnon strips quotes before completeMultipartUpload — match that exactly.
        return str(etag).replace('"', "").strip()

    def complete_multipart(self, upload_id, key, parts):
        body = self._request(
            "POST",
            "/v1/s3/multipart/complete",
            json_body={"uploadId": upload_id, "key": key, "parts": parts},
            use_auth=True,
            timeout=COMPLETE_TIMEOUT,
        )
        if not isinstance(body, dict) or body.get("success") is False:
            msg = body.get("message") if isinstance(body, dict) else None
            raise EarnonApiError(
                msg or "Multipart completion failed.",
                code="upstream",
                retryable=True,
            )
        data = body.get("data") if isinstance(body.get("data"), dict) else body
        att_id = data.get("attachmentID") if isinstance(data, dict) else None
        if not att_id:
            raise EarnonApiError("Multipart completion did not return attachmentID.", code="upstream", retryable=True)
        return str(att_id)

    def upload_thumbnail(self, attachment_id, jpeg_bytes):
        """Attach a JPEG thumbnail to an uploaded video. Safe to repeat."""
        target = f"{quote(str(attachment_id), safe='')}/thumbnail"
        # Earnon looks the image up as thumbnails/<attachmentID>.jpg next to the video.
        init = self._request(
            "POST",
            f"/v1/s3/multipart/init-video-preview-or-thumbnail/{target}",
            json_body={"name": f"{attachment_id}.jpg", "type": "image/jpeg"},
            use_auth=True,
        )
        upload_id = init.get("uploadId") if isinstance(init, dict) else None
        key = init.get("key") if isinstance(init, dict) else None
        if not upload_id or not key:
            raise EarnonApiError("Thumbnail upload could not be started.", code="upstream", retryable=True)

        etag = self.upload_part(self.presign_part(upload_id, key, 1), jpeg_bytes, content_type="image/jpeg")
        done = self._request(
            "POST",
            f"/v1/s3/multipart/complete-video-preview-or-thumbnail/{target}",
            json_body={"uploadId": upload_id, "key": key, "parts": [{"ETag": etag, "PartNumber": 1}]},
            use_auth=True,
            timeout=COMPLETE_TIMEOUT,
        )
        if not isinstance(done, dict) or done.get("success") is not True:
            raise EarnonApiError("Earnon did not confirm the thumbnail upload.", code="upstream", retryable=True)
        return str(key)

    def _store_request(self, path, payload):
        body = self._request("POST", path, json_body=payload, use_auth=True, timeout=STORE_TIMEOUT)
        post = body.get("data") if isinstance(body, dict) and isinstance(body.get("data"), dict) else None
        post_id = post.get("id") if post else None

        # Laravel's story/show-off services can return HTTP 200 with success:false.
        if not isinstance(body, dict) or body.get("success") is not True or not post_id:
            msg = body.get("message") if isinstance(body, dict) else None
            raise EarnonApiError(
                msg or "Earnon did not confirm post creation.",
                status=200,
                code="post_unconfirmed",
                retryable=True,
            )
        return int(post_id), post.get("status")

    def store_feed(self, payload):
        return self._store_request("/v1/posts/store/post", payload)

    def store_showoff(self, payload):
        return self._store_request("/v1/posts/store/show-off", payload)

    def create_story(self, payload):
        return self._store_request("/v1/create-story", payload)

    def find_post_with_attachment(self, username, attachment_id, destination):
        """Best-effort lookup to avoid duplicate posts after an ambiguous timeout."""
        if not username or not attachment_id:
            return None
        clean_user = quote(str(username).lstrip("@"), safe="")
        params = {"per_page": 20}
        if destination == "show-off":
            params["media_type"] = "reels"
        try:
            body = self._request("GET", f"/users/{clean_user}/posts?{urlencode(params)}", use_auth=True)
        except EarnonApiError:
            return None

        items = body.get("data") if isinstance(body, dict) else []
        if isinstance(items, dict) and isinstance(items.get("data"), list):
            items = items["data"]
        if not isinstance(items, list):
            return None

        target = str(attachment_id)
        for item in items:
            if not isinstance(item, dict):
                continue
            for att in item.get("attachments") or []:
                if not isinstance(att, dict):
                    continue
                aid = att.get("id") if att.get("id") is not None else att.get("attachment_id")
                if str(aid) == target and item.get("id"):
                    return int(item["id"])
        return None

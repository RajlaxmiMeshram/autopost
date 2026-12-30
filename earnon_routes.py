"""
Flask routes for Earnon settings, user mappings, manual posting and job queue.

Registered from main.py via register_earnon_routes(app, deps...).
No stored password or token is ever included in an API response or log.
"""

import math
import sqlite3

from flask import jsonify, request

from earnon_client import EarnonApiError, EarnonClient
from earnon_crypto import decrypt_password, encrypt_password
from earnon_store import (
    ACTIVE_JOB_STATUSES,
    DESTINATIONS,
    apply_user_snapshot,
    cancel_job,
    get_account_row,
    get_jobs_for_downloads,
    get_raw_settings,
    list_accounts,
    now_iso,
    public_settings,
    resolve_earnon_base_url,
    retry_job,
    save_settings,
    serialize_account,
    serialize_job,
    enqueue_job,
)


def _earnon_error_status(exc):
    if isinstance(exc, EarnonApiError):
        if exc.status and 400 <= exc.status < 500:
            return 422
        return 502
    return 400


def _parse_bool(value, field_name):
    if isinstance(value, bool):
        return value
    if value in (1, "1", "true", "True", "yes"):
        return True
    if value in (0, "0", "false", "False", "no"):
        return False
    raise ValueError(f"{field_name} must be true or false.")


def _parse_channel_id(value):
    if value is None or value == "" or str(value).strip().lower() in ("none", "null"):
        return None
    cid = int(value)
    if cid <= 0:
        raise ValueError("channel_id must be a positive integer.")
    return cid


def _parse_price(value):
    if value is None or value == "":
        return 0.0
    p = float(value)
    if math.isnan(p) or math.isinf(p) or p < 0 or p > 1000000:
        raise ValueError("price must be a number between 0 and 1000000.")
    return round(p, 2)


def _validate_destination(value, default="feed"):
    dest = str(value or default).strip().lower()
    if dest not in DESTINATIONS:
        raise ValueError("Destination must be 'feed', 'show-off', or 'story'.")
    return dest


def _snapshot_from_client(client, password):
    """Fetch user + eligibility using explicit credentials. Returns snapshot dict or raises."""
    client.signin_explicit(client.email, password)
    user = client.get_me()
    eligibility = None
    elig_error = None
    try:
        eligibility = client.create_post_check()
    except EarnonApiError as exc:
        if exc.code == "requires_2fa":
            raise
        elig_error = exc.message

    def _b(v):
        return None if v is None else (1 if v else 0)

    enable_2fa = user.get("enable_2fa")
    two_factor = None
    if isinstance(enable_2fa, bool):
        two_factor = enable_2fa
    elif enable_2fa is not None:
        try:
            two_factor = int(enable_2fa) != 0
        except (TypeError, ValueError):
            two_factor = str(enable_2fa).strip().lower() in ("true", "yes")

    fields = {
        "earnon_user_id": user.get("id"),
        "earnon_username": user.get("username"),
        "earnon_name": user.get("name"),
        "earnon_avatar": user.get("avatar"),
        "email_verified": _b(user.get("email_verified_at") is not None),
        "two_factor_enabled": _b(two_factor),
        "last_verified_at": now_iso(),
        "last_error": elig_error[:500] if elig_error else None,
    }

    if eligibility is not None:
        remaining = eligibility.get("posts_remaining_today")
        if remaining is None and eligibility.get("max_posts_per_day") is not None and eligibility.get("posts_created_today") is not None:
            try:
                remaining = max(0, int(eligibility["max_posts_per_day"]) - int(eligibility["posts_created_today"]))
            except (TypeError, ValueError):
                remaining = None
        reason = eligibility.get("reason")
        note = eligibility.get("message") or ""
        if reason and reason not in str(note):
            note = f"{note} ({reason})".strip() if note else str(reason)
        fields.update({
            "is_creator": _b(eligibility.get("is_creator")),
            "can_post": _b(eligibility.get("can_post")),
            "posts_remaining_today": remaining,
            "eligibility_note": str(note)[:500] if note else None,
        })

    return fields, user, eligibility


def _serialize_by_id(db, earnon_account_id):
    with db() as c:
        r = c.execute("""
            SELECT ea.*, a.handle AS yt_handle
            FROM earnon_accounts ea
            LEFT JOIN accounts a ON a.id = ea.account_id
            WHERE ea.id = ?
        """, (earnon_account_id,)).fetchone()
        if not r:
            return None
        d = dict(r)
        return serialize_account(d, youtube_handle=d.get("yt_handle"))


def register_earnon_routes(app, db, parse_pagination, pagination_meta, clean_filter, log_activity, kick_worker=None,
                           start_channel_check=None):
    def _kick():
        if kick_worker is not None:
            try:
                kick_worker()
            except Exception:
                pass

    def _log(event_type, status, message, account_id=None, download_id=None, metadata=None):
        try:
            log_activity(event_type, status, message, account_id=account_id, download_id=download_id, metadata=metadata)
        except Exception:
            pass

    def _start_autopost(account_id):
        """Linking a channel to an Earnon user starts auto-posting for it."""
        if not public_settings().get("enabled"):
            save_settings({"enabled": True})
            _log("earnon_autopost_toggled", "success", "Earnon auto-posting enabled")
        if start_channel_check is not None:
            start_channel_check(account_id)

    # ------------------------------------------------------------------
    # Settings
    # ------------------------------------------------------------------

    def _settings_stats():
        with db() as c:
            row = c.execute("""
                SELECT
                    COUNT(*) AS total_jobs,
                    SUM(CASE WHEN status = 'queued' THEN 1 ELSE 0 END) AS queued,
                    SUM(CASE WHEN status = 'uploading' THEN 1 ELSE 0 END) AS uploading,
                    SUM(CASE WHEN status = 'retry' THEN 1 ELSE 0 END) AS retry,
                    SUM(CASE WHEN status = 'posted' THEN 1 ELSE 0 END) AS posted,
                    SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS failed,
                    SUM(CASE WHEN status IN ('queued', 'uploading', 'retry') THEN 1 ELSE 0 END) AS active_jobs
                FROM earnon_jobs
            """).fetchone()
            acct_count = c.execute("SELECT COUNT(*) AS c FROM earnon_accounts").fetchone()["c"]
        d = dict(row) if row else {}
        return {
            "accounts_count": acct_count,
            "total_jobs": int(d.get("total_jobs") or 0),
            "queued": int(d.get("queued") or 0),
            "uploading": int(d.get("uploading") or 0),
            "retry": int(d.get("retry") or 0),
            "active_jobs": int(d.get("active_jobs") or 0),
            "posted": int(d.get("posted") or 0),
            "failed": int(d.get("failed") or 0),
        }

    @app.route("/earnon/settings", methods=["GET"])
    def earnon_get_settings():
        return jsonify({
            "success": True,
            "settings": public_settings(),
            "stats": _settings_stats(),
        })

    @app.route("/earnon/settings", methods=["POST"])
    def earnon_post_settings():
        try:
            data = request.get_json(silent=True) or {}
            was_enabled = public_settings().get("enabled")
            settings = save_settings(data)
            if "enabled" in data:
                enabled_now = settings["enabled"]
                if bool(was_enabled) != bool(enabled_now):
                    _log(
                        "earnon_autopost_toggled",
                        "success",
                        f"Earnon auto-posting {'enabled' if enabled_now else 'disabled'}",
                    )
            return jsonify({
                "success": True,
                "settings": settings,
                "stats": _settings_stats(),
                "message": "Earnon settings saved.",
            })
        except ValueError as exc:
            return jsonify({"success": False, "error": str(exc)}), 400
        except Exception as exc:
            return jsonify({"success": False, "error": str(exc)[:500]}), 500

    # ------------------------------------------------------------------
    # Earnon user mappings ("Saved Earnon users")
    # ------------------------------------------------------------------

    @app.route("/earnon/accounts", methods=["GET"])
    def earnon_list_accounts():
        items = list_accounts()
        return jsonify({"success": True, "accounts": items, "count": len(items)})

    @app.route("/earnon/accounts", methods=["POST"])
    def earnon_create_account():
        try:
            data = request.get_json(silent=True) or {}
            if data.get("saved_user_id"):
                # Reuse the login of an already saved Earnon user for another channel.
                saved = get_account_row(int(data["saved_user_id"]))
                if not saved:
                    return jsonify({"success": False, "error": "Saved Earnon user was not found."}), 404
                email = saved["email"]
                password = decrypt_password(saved["password_enc"])
            else:
                email = str(data.get("email") or "").strip()
                password = data.get("password") or ""
            if not email or "@" not in email:
                raise ValueError("Enter a valid Earnon account email.")
            if not password or not str(password).strip():
                raise ValueError("Enter the Earnon account password.")

            account_id = None
            if data.get("account_id") is not None and str(data.get("account_id")).strip() != "":
                account_id = int(data.get("account_id"))

            dest = _validate_destination(data.get("destination"), default="feed")
            channel_id = _parse_channel_id(data.get("channel_id"))
            price = _parse_price(data.get("price"))
            is_adult = _parse_bool(data.get("is_adult", False), "is_adult")
            active = _parse_bool(data.get("active", True), "active")
            label = str(data.get("label") or "").strip()[:120] or None

            with db() as c:
                if account_id is not None:
                    yt = c.execute("SELECT id FROM accounts WHERE id = ?", (account_id,)).fetchone()
                    if not yt:
                        return jsonify({"success": False, "error": "Selected YouTube channel was not found."}), 400
                    existing = c.execute(
                        "SELECT id FROM earnon_accounts WHERE account_id = ? ORDER BY id DESC LIMIT 1",
                        (account_id,),
                    ).fetchone()
                    if existing:
                        return jsonify({
                            "success": False,
                            "error": "This YouTube channel already has an Earnon mapping. Open it with 'Configure' instead.",
                            "code": "mapping_exists",
                            "existing_id": existing["id"],
                        }), 409

            # Verify with Earnon BEFORE saving password.
            try:
                base_url = resolve_earnon_base_url()
                client = EarnonClient(base_url, email=email, password=str(password))
                snap, user, _elig = _snapshot_from_client(client, str(password))
            except (ValueError, EarnonApiError) as exc:
                if isinstance(exc, ValueError):
                    return jsonify({"success": False, "error": str(exc)}), 400
                return jsonify({
                    "success": False,
                    "error": exc.message,
                    "code": exc.code,
                }), _earnon_error_status(exc)

            ts = now_iso()
            row_data = {
                "account_id": account_id,
                "label": label,
                "email": email,
                "password_enc": encrypt_password(str(password)),
                "destination": dest,
                "channel_id": channel_id,
                "price": price,
                "is_adult": 1 if is_adult else 0,
                "active": 1 if active else 0,
                "created_at": ts,
                "updated_at": ts,
            }
            row_data.update(snap)

            try:
                with db() as c:
                    cols = ", ".join(row_data.keys())
                    qmarks = ", ".join("?" for _ in row_data)
                    cur = c.execute(
                        f"INSERT INTO earnon_accounts ({cols}) VALUES ({qmarks})",
                        tuple(row_data.values()),
                    )
                    new_id = cur.lastrowid
                    c.commit()
            except sqlite3.IntegrityError:
                return jsonify({
                    "success": False,
                    "error": "This YouTube channel is already linked to an Earnon user.",
                    "code": "mapping_exists",
                }), 409

            item = _serialize_by_id(db, new_id)
            uname = item.get("earnon_username") or email
            _log(
                "earnon_account_saved",
                "success",
                f"Connected Earnon user @{uname} ({dest})",
                account_id=account_id,
                metadata={"earnon_account_id": new_id, "destination": dest, "source_account_id": account_id},
            )
            autopost = account_id is not None and active
            if autopost:
                _start_autopost(account_id)
            return jsonify({
                "success": True,
                "account": item,
                "message": f"Earnon user @{uname} verified and saved."
                           + (" Auto-posting is on for this channel." if autopost else ""),
            })

        except ValueError as exc:
            return jsonify({"success": False, "error": str(exc)}), 400
        except Exception as exc:
            return jsonify({"success": False, "error": str(exc)[:500]}), 500

    @app.route("/earnon/accounts/<int:earnon_account_id>", methods=["POST", "PUT"])
    def earnon_update_account(earnon_account_id):
        try:
            data = request.get_json(silent=True) or {}
            existing = get_account_row(earnon_account_id)
            if not existing:
                return jsonify({"success": False, "error": "Earnon mapping not found."}), 404
            existing = dict(existing)

            email = str(data["email"]).strip() if "email" in data else existing["email"]
            if not email or "@" not in email:
                raise ValueError("Enter a valid Earnon account email.")

            new_password = data.get("password")
            has_new_password = isinstance(new_password, str) and new_password != ""

            if email.lower() != existing["email"].lower() and not has_new_password:
                raise ValueError("Enter the password for the new Earnon email address.")

            if has_new_password:
                password_plain = new_password
            else:
                try:
                    password_plain = decrypt_password(existing["password_enc"])
                except ValueError as exc:
                    return jsonify({"success": False, "error": str(exc)}), 422

            if "account_id" in data:
                raw_aid = data.get("account_id")
                account_id = None if raw_aid in (None, "", "none") else int(raw_aid)
            else:
                account_id = existing["account_id"]

            dest = _validate_destination(
                data["destination"] if "destination" in data else existing["destination"]
            )
            channel_id = _parse_channel_id(data["channel_id"]) if "channel_id" in data else existing["channel_id"]
            price = _parse_price(data["price"]) if "price" in data else float(existing["price"] or 0)
            is_adult = _parse_bool(data["is_adult"], "is_adult") if "is_adult" in data else bool(existing["is_adult"])
            active = _parse_bool(data["active"], "active") if "active" in data else bool(existing["active"])
            label = (str(data.get("label") or "").strip()[:120] or None) if "label" in data else existing["label"]

            with db() as c:
                if account_id is not None:
                    yt = c.execute("SELECT id FROM accounts WHERE id = ?", (account_id,)).fetchone()
                    if not yt:
                        return jsonify({"success": False, "error": "Selected YouTube channel was not found."}), 400
                    clash = c.execute(
                        "SELECT id FROM earnon_accounts WHERE account_id = ? AND id != ? LIMIT 1",
                        (account_id, earnon_account_id),
                    ).fetchone()
                    if clash:
                        return jsonify({
                            "success": False,
                            "error": "Another Earnon mapping is already linked to this YouTube channel.",
                            "code": "mapping_exists",
                            "existing_id": clash["id"],
                        }), 409

            # Verify credentials first: on failure nothing in the DB is changed (old password preserved).
            try:
                base_url = resolve_earnon_base_url()
                client = EarnonClient(base_url, email=email, password=str(password_plain))
                snap, user, _elig = _snapshot_from_client(client, str(password_plain))
            except (ValueError, EarnonApiError) as exc:
                if isinstance(exc, ValueError):
                    return jsonify({"success": False, "error": str(exc)}), 400
                return jsonify({
                    "success": False,
                    "error": exc.message,
                    "code": exc.code,
                }), _earnon_error_status(exc)

            password_enc = encrypt_password(str(password_plain)) if has_new_password else existing["password_enc"]

            fields = {
                "account_id": account_id,
                "label": label,
                "email": email,
                "password_enc": password_enc,
                "destination": dest,
                "channel_id": channel_id,
                "price": price,
                "is_adult": 1 if is_adult else 0,
                "active": 1 if active else 0,
                "updated_at": now_iso(),
            }
            fields.update(snap)

            with db() as c:
                assignments = ", ".join(f"{k} = ?" for k in fields)
                c.execute(
                    f"UPDATE earnon_accounts SET {assignments} WHERE id = ?",
                    (*fields.values(), earnon_account_id),
                )
                c.commit()

            item = _serialize_by_id(db, earnon_account_id)
            uname = item.get("earnon_username") or email
            _log(
                "earnon_account_updated",
                "success",
                f"Updated Earnon user mapping @{uname} ({dest})",
                account_id=account_id,
                metadata={"earnon_account_id": earnon_account_id, "destination": dest},
            )
            # Only when newly linked or re-enabled, so editing other fields never
            # overrides a main switch that was turned off on purpose.
            newly_on = account_id is not None and active and not (
                existing["active"] and existing["account_id"] == account_id
            )
            if newly_on:
                _start_autopost(account_id)
            return jsonify({
                "success": True,
                "account": item,
                "message": f"Earnon user @{uname} verified and updated."
                           + (" Auto-posting is on for this channel." if newly_on else ""),
            })

        except ValueError as exc:
            return jsonify({"success": False, "error": str(exc)}), 400
        except Exception as exc:
            return jsonify({"success": False, "error": str(exc)[:500]}), 500

    @app.route("/earnon/accounts/<int:earnon_account_id>/verify", methods=["POST"])
    def earnon_verify_account(earnon_account_id):
        row = get_account_row(earnon_account_id)
        if not row:
            return jsonify({"success": False, "error": "Earnon mapping not found."}), 404
        try:
            password = decrypt_password(row["password_enc"])
        except ValueError as exc:
            record_error = str(exc)
            from earnon_store import record_account_error
            record_account_error(earnon_account_id, record_error)
            return jsonify({"success": False, "error": record_error, "account": _serialize_by_id(db, earnon_account_id)}), 422

        try:
            base_url = resolve_earnon_base_url()
            client = EarnonClient(base_url, email=row["email"], password=password)
            _snap, user, eligibility = _snapshot_from_client(client, password)
            apply_user_snapshot(earnon_account_id, user, eligibility, error_text=None)
            return jsonify({
                "success": True,
                "account": _serialize_by_id(db, earnon_account_id),
                "message": "Connection OK — Earnon user info refreshed.",
            })
        except EarnonApiError as exc:
            from earnon_store import record_account_error
            record_account_error(earnon_account_id, exc.message)
            return jsonify({
                "success": False,
                "error": exc.message,
                "code": exc.code,
                "account": _serialize_by_id(db, earnon_account_id),
            }), _earnon_error_status(exc)
        except ValueError as exc:
            return jsonify({"success": False, "error": str(exc)}), 400

    @app.route("/earnon/accounts/<int:earnon_account_id>", methods=["DELETE"])
    def earnon_delete_account(earnon_account_id):
        row = get_account_row(earnon_account_id)
        if not row:
            return jsonify({"success": False, "error": "Earnon mapping not found."}), 404

        with db() as c:
            placeholders = ",".join("?" for _ in ACTIVE_JOB_STATUSES)
            active_count = c.execute(
                f"SELECT COUNT(*) AS c FROM earnon_jobs WHERE earnon_account_id = ? AND status IN ({placeholders})",
                (earnon_account_id, *ACTIVE_JOB_STATUSES),
            ).fetchone()["c"]
            if active_count:
                return jsonify({
                    "success": False,
                    "error": f"Cannot remove this Earnon user while {active_count} job(s) are active for it. Cancel them in Earnon queue first.",
                }), 409

            c.execute("UPDATE earnon_jobs SET earnon_account_id = NULL WHERE earnon_account_id = ?", (earnon_account_id,))
            c.execute("DELETE FROM earnon_accounts WHERE id = ?", (earnon_account_id,))
            c.commit()

        _log(
            "earnon_account_removed",
            "success",
            f"Removed Earnon user mapping (@{row['earnon_username'] or row['email']})",
            account_id=row["account_id"],
            metadata={"earnon_account_id": earnon_account_id},
        )
        return jsonify({"success": True})

    @app.route("/earnon/accounts/<int:earnon_account_id>/channels", methods=["GET"])
    def earnon_account_channels(earnon_account_id):
        row = get_account_row(earnon_account_id)
        if not row:
            return jsonify({"success": False, "error": "Earnon mapping not found."}), 404
        try:
            password = decrypt_password(row["password_enc"])
            client = EarnonClient(resolve_earnon_base_url(), email=row["email"], password=password)
            channels = client.list_channels()
            return jsonify({"success": True, "channels": channels})
        except EarnonApiError as exc:
            return jsonify({"success": False, "error": exc.message, "code": exc.code}), _earnon_error_status(exc)
        except ValueError as exc:
            return jsonify({"success": False, "error": str(exc)}), 400

    # ------------------------------------------------------------------
    # Posting & job queue actions
    # ------------------------------------------------------------------

    @app.route("/earnon/downloads/<int:download_id>/post", methods=["POST"])
    def earnon_post_download(download_id):
        try:
            data = request.get_json(silent=True) or {}
            raw_ea = data.get("earnon_account_id")
            if raw_ea in (None, "", "none"):
                raise ValueError("Choose an Earnon account to post to.")
            earnon_account_id = int(raw_ea)
            dest = _validate_destination(data.get("destination"), default="feed") if data.get("destination") else None
            force = bool(data.get("force", False))

            with db() as c:
                dl = c.execute("SELECT id, status, account_id FROM downloads WHERE id = ?", (download_id,)).fetchone()
            if not dl:
                return jsonify({"success": False, "error": "Download not found."}), 404

            job, outcome = enqueue_job(
                download_id,
                earnon_account_id,
                destination=dest,
                source="manual",
                force=force,
            )
            if outcome == "already_queued":
                return jsonify({
                    "success": True,
                    "already_queued": True,
                    "job": job,
                    "message": "Already queued for this Earnon user and destination.",
                })
            if outcome == "already_posted":
                return jsonify({
                    "success": False,
                    "already_posted": True,
                    "code": "already_posted",
                    "job": job,
                    "error": "This video was already posted to that Earnon user and destination.",
                }), 409

            _kick()
            return jsonify({
                "success": True,
                "job": job,
                "message": f"Queued for Earnon {job['destination']}.",
            })
        except ValueError as exc:
            return jsonify({"success": False, "error": str(exc)}), 400
        except Exception as exc:
            return jsonify({"success": False, "error": str(exc)[:500]}), 500

    @app.route("/earnon/jobs/<int:job_id>/retry", methods=["POST"])
    def earnon_retry_job(job_id):
        try:
            job = retry_job(job_id)
            _kick()
            return jsonify({"success": True, "job": job, "message": "Job queued for retry."})
        except ValueError as exc:
            code = 404 if "not found" in str(exc).lower() else 409
            return jsonify({"success": False, "error": str(exc)}), code

    @app.route("/earnon/jobs/<int:job_id>/cancel", methods=["POST"])
    def earnon_cancel_job(job_id):
        try:
            job = cancel_job(job_id)
            return jsonify({"success": True, "job": job, "message": "Job cancelled."})
        except ValueError as exc:
            code = 404 if "not found" in str(exc).lower() else 409
            return jsonify({"success": False, "error": str(exc)}), code

    @app.route("/earnon/status", methods=["GET"])
    def earnon_status():
        raw_ids = request.args.get("download_ids", "")
        ids = []
        for part in raw_ids.split(","):
            part = part.strip()
            if not part:
                continue
            try:
                iv = int(part)
                if iv > 0:
                    ids.append(iv)
            except ValueError:
                continue

        by_download = get_jobs_for_downloads(ids) if ids else {}

        summary = {"queued": 0, "uploading": 0, "retry": 0, "active_jobs": 0}
        with db() as c:
            rows = c.execute("""
                SELECT status, COUNT(*) AS c FROM earnon_jobs
                WHERE status IN ('queued', 'uploading', 'retry')
                GROUP BY status
            """).fetchall()
            for r in rows:
                summary[r["status"]] = int(r["c"])
                summary["active_jobs"] += int(r["c"])

        return jsonify({
            "success": True,
            "by_download": by_download,
            "summary": summary,
        })

    @app.route("/earnon/jobs", methods=["GET"])
    def earnon_list_jobs():
        page, per_page, offset = parse_pagination(default_per_page=20)
        where = []
        params = []

        status = clean_filter(request.args.get("status"), 30)
        if status == "active":
            placeholders = ",".join("?" for _ in ACTIVE_JOB_STATUSES)
            where.append(f"j.status IN ({placeholders})")
            params.extend(ACTIVE_JOB_STATUSES)
        elif status:
            where.append("j.status = ?")
            params.append(status)

        destination = clean_filter(request.args.get("destination"), 20)
        if destination in DESTINATIONS:
            where.append("j.destination = ?")
            params.append(destination)

        download_id = request.args.get("download_id", type=int)
        if download_id is not None:
            where.append("j.download_id = ?")
            params.append(download_id)

        earnon_account_id = request.args.get("earnon_account_id", type=int)
        if earnon_account_id is not None:
            where.append("j.earnon_account_id = ?")
            params.append(earnon_account_id)

        q = clean_filter(request.args.get("q"), 100)
        if q:
            pattern = f"%{q}%"
            where.append("(j.caption LIKE ? OR j.earnon_username LIKE ? OR d.title LIKE ?)")
            params.extend([pattern, pattern, pattern])

        where_sql = f"WHERE {' AND '.join(where)}" if where else ""
        with db() as c:
            total = c.execute(
                f"SELECT COUNT(*) AS c FROM earnon_jobs j "
                f"LEFT JOIN downloads d ON d.id = j.download_id {where_sql}",
                params,
            ).fetchone()["c"]
            rows = c.execute(f"""
                SELECT j.*,
                       d.title AS download_title,
                       a.handle AS yt_handle
                FROM earnon_jobs j
                LEFT JOIN downloads d ON d.id = j.download_id
                LEFT JOIN accounts a ON a.id = d.account_id
                {where_sql}
                ORDER BY j.id DESC
                LIMIT ? OFFSET ?
            """, (*params, per_page, offset)).fetchall()

        items = []
        for r in rows:
            d = dict(r)
            sj = serialize_job(d)
            sj["download_title"] = d.get("download_title")
            sj["youtube_handle"] = d.get("yt_handle")
            items.append(sj)

        return jsonify({
            "success": True,
            "jobs": items,
            "pagination": pagination_meta(page, per_page, total, len(items)),
        })

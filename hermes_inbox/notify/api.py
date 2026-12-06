"""Additive JSON API routes for hermes_inbox.notify (GET/HEAD/POST only)."""
from __future__ import annotations

import json
import re
import sqlite3
import time

from . import (
    DEFAULT_GLOBAL_CONFIG,
    EXPLICIT_MODES,
    SILENT_MODES,
    SOURCE_MODES,
    catalog,
    devices,
    engine,
    lanes,
    sse,
    webpush,
    windows,
)

VALID_SOURCES = ("scheduler", "delegation", "process", "kanban", "artifact", "note", "delivery", "source_health")


def _bump_rules_version(conn: sqlite3.Connection, app=None) -> int:
    row = conn.execute("SELECT v FROM meta WHERE k='notify.rules_version'").fetchone()
    ver = (int(json.loads(row["v"])) if row else 1) + 1
    conn.execute(
        "INSERT INTO meta(k, v) VALUES('notify.rules_version', ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
        (json.dumps(ver),),
    )
    if app is not None and hasattr(app, "sse_broker"):
        app.sse_broker.notify(rules_version=ver)
    return ver


def _is_master(auth_info: dict | None) -> bool:
    return bool(auth_info and auth_info.get("kind") in ("master", "cookie"))


def _can_manage_device(auth_info: dict | None, device_id: str) -> bool:
    if _is_master(auth_info):
        return True
    return bool(auth_info and auth_info.get("kind") == "device" and auth_info.get("device_id") == device_id)


def enriched_jobs(conn: sqlite3.Connection, params: dict) -> dict:
    """N+1-free enriched /api/jobs combining job_catalog, job_rules, and single-query item stats."""
    global_cfg = engine.get_global_config(conn)
    now = time.time()
    since_24h = now - 86400.0
    since_7d = now - 7 * 86400.0
    since_30d = now - 30 * 86400.0

    # Single GROUP BY aggregation across items (eliminates old N+1 loop).
    item_stats: dict[tuple[str, str], dict] = {}
    for r in conn.execute(
        """SELECT profile, group_key,
                  COUNT(*) AS runs,
                  SUM(CASE WHEN read=0 AND noise=0 AND archived=0 THEN 1 ELSE 0 END) AS unread,
                  SUM(CASE WHEN ts >= ? THEN 1 ELSE 0 END) AS runs_24h,
                  SUM(CASE WHEN ts >= ? AND status='failed' THEN 1 ELSE 0 END) AS failed_24h,
                  SUM(CASE WHEN ts >= ? AND status='failed' THEN 1 ELSE 0 END) AS failed_7d,
                  COALESCE(SUM(CASE WHEN ts >= ? THEN cost_usd ELSE 0 END), 0.0) AS cost_30d_usd,
                  MAX(id) AS last_item_id
           FROM items
           WHERE source='cron'
           GROUP BY profile, group_key""",
        (since_24h, since_24h, since_7d, since_30d),
    ):
        item_stats[(r["profile"], r["group_key"])] = dict(r)

    event_stats: dict[tuple[str, str], dict] = {}
    for r in conn.execute(
        """SELECT profile, job_id,
                  SUM(CASE WHEN decision='push' THEN 1 ELSE 0 END) AS pushed,
                  SUM(CASE WHEN decision IN ('held_quiet','held_digest') THEN 1 ELSE 0 END) AS held
           FROM notification_events
           WHERE job_id IS NOT NULL AND created_at >= ?
           GROUP BY profile, job_id""",
        (since_24h,),
    ):
        event_stats[(r["profile"], r["job_id"])] = dict(r)

    rules_map = {
        (r["profile"], r["job_id"]): dict(r)
        for r in conn.execute("SELECT * FROM job_rules")
    }

    cls_filter = params.get("class")
    prof_filter = params.get("profile")
    mode_filter = params.get("mode")
    q_filter = (params.get("q") or "").strip().lower()
    include_removed = params.get("include_removed") == "1"

    jobs_out: list[dict] = []
    for cat in conn.execute("SELECT * FROM job_catalog ORDER BY removed_at IS NOT NULL, name COLLATE NOCASE"):
        if cat["removed_at"] is not None and not include_removed:
            continue
        key = (cat["profile"], cat["job_id"])
        rule = rules_map.get(key)
        pol = catalog.effective_job_policy(cat, rule, global_cfg)

        if cls_filter and pol["class"] != cls_filter:
            continue
        if prof_filter and cat["profile"] != prof_filter:
            continue
        if mode_filter and pol["mode"] != mode_filter:
            continue
        if q_filter and q_filter not in (cat["name"] or "").lower() and q_filter not in (cat["job_id"] or "").lower():
            continue

        ist = item_stats.get(key) or {}
        est = event_stats.get(key) or {}
        try:
            also_delivers = json.loads(cat["also_delivers_to"] or "[]")
        except ValueError:
            also_delivers = []

        jobs_out.append({
            "id": cat["job_id"],
            "profile": cat["profile"],
            "name": cat["name"],
            "in_jobs_json": cat["removed_at"] is None,
            "enabled": bool(cat["enabled"]),
            "state": cat["state"],
            "paused_at": cat["paused_at"],
            "paused_reason": cat["paused_reason"],
            "schedule": cat["schedule_display"],
            "schedule_kind": cat["schedule_kind"],
            "interval_minutes": cat["interval_minutes"],
            "tz": cat["tz"],
            "next_run_at": cat["next_run_at"],
            "last_run_at": cat["last_run_at"],
            "last_status": cat["last_status"],
            "last_error": cat["last_error"],
            "last_delivery_error": cat["last_delivery_error"],
            "deliver": cat["deliver"],
            "failure_deliver": cat["failure_deliver"],
            "failure_lane": cat["failure_lane"],
            "failure_streak": int(cat["failure_streak"] or 0),
            "model": cat["model"],
            "provider": cat["provider"],
            "no_agent": bool(cat["no_agent"]),
            "has_script": bool(cat["has_script"]),
            "script_name": cat["script_name"],
            "runs": int(ist.get("runs") or 0),
            "unread": int(ist.get("unread") or 0),
            "class": pol["class"],
            "inferred_class": cat["inferred_class"],
            "class_source": pol["class_source"],
            "class_reason": pol["class_reason"],
            "class_confidence": pol["class_confidence"],
            "mode": pol["mode"],
            "mode_source": pol["mode_source"],
            "suggested_mode": cat["suggested_mode"],
            "priority": pol["priority"],
            "mute_until": pol["mute_until"],
            "push_content": pol["push_content"],
            "digest_slot_id": pol["digest_slot_id"],
            "always_push_failures": None if pol["always_push_failures"] is None else bool(pol["always_push_failures"]),
            "collapse_repeat_alerts": bool(pol["collapse_repeat_alerts"]),
            "exclude_noise": bool(pol["exclude_noise"]),
            "also_delivers_to": also_delivers,
            "delivers_to_inbox": bool(cat["delivers_to_inbox"]),
            "also_pushed_by_herald": bool(cat["also_pushed_by_herald"]),
            "coverage_gap": cat["failure_lane"] == "none",
            "stats_24h": {
                "runs": int(ist.get("runs_24h") or 0),
                "failed": int(ist.get("failed_24h") or 0),
                "pushed": int(est.get("pushed") or 0),
                "held": int(est.get("held") or 0),
            },
            "stats": {
                "runs": int(ist.get("runs") or 0),
                "unread": int(ist.get("unread") or 0),
                "failed_7d": int(ist.get("failed_7d") or 0),
                "cost_30d_usd": round(float(ist.get("cost_30d_usd") or 0.0), 6),
                "last_item_id": ist.get("last_item_id"),
            },
        })

    return {"jobs": jobs_out}


def notify_summary(conn: sqlite3.Connection) -> dict:
    """Return compact notify status block merged into /api/summary."""
    t_now = time.time()
    cfg = engine.get_global_config(conn)
    schedules = engine.list_schedules(conn)
    dnd = engine._get_meta(conn, "notify.dnd") or {"until": None, "hard": False}
    dnd_active = bool(dnd.get("until") is not None and float(dnd["until"]) > t_now)
    mute_all = engine._get_meta(conn, "notify.mute_all_until")
    muted_all = bool(mute_all is not None and float(mute_all) > t_now)
    quiet_active, quiet_rel, _ = windows.active_quiet_release(schedules, t_now)
    digest_next, _ = windows.next_digest_release(schedules, t_now)
    held_quiet = conn.execute(
        "SELECT COUNT(*) FROM notification_events WHERE decision='held_quiet' AND batch_id IS NULL"
    ).fetchone()[0]
    held_digest = conn.execute(
        "SELECT COUNT(*) FROM notification_events WHERE decision='held_digest' AND batch_id IS NULL"
    ).fetchone()[0]
    return {
        "enabled": bool(cfg.get("enabled", True)),
        "dnd_active": dnd_active,
        "dnd_hard": bool(dnd.get("hard")) if dnd_active else False,
        "muted_all": muted_all,
        "mute_all_until": mute_all if muted_all else None,
        "quiet_active": quiet_active,
        "quiet_release_at": quiet_rel,
        "held": int(held_quiet + held_digest),
        "held_quiet": int(held_quiet),
        "held_digest": int(held_digest),
        "digest_next_at": digest_next,
        "push_crypto": webpush.active_crypto_mode(),
    }


def _digest_queue_preview(conn: sqlite3.Connection, schedules: list[dict], t_now: float) -> dict:
    next_at, next_sched = windows.next_digest_release(schedules, t_now)
    rows = conn.execute(
        """SELECT COALESCE(job_id, source) AS grp, COUNT(*) AS n, MAX(title) AS sample_title
           FROM notification_events
           WHERE decision='held_digest' AND batch_id IS NULL
           GROUP BY grp ORDER BY n DESC LIMIT 10"""
    ).fetchall()
    total = sum(int(r["n"]) for r in rows)
    return {
        "next_at": next_at,
        "schedule_name": next_sched["name"] if next_sched else None,
        "count": total,
        "groups": [{"key": r["grp"], "count": int(r["n"]), "sample": r["sample_title"]} for r in rows],
    }


def _rules_payload(conn: sqlite3.Connection) -> dict:
    t_now = time.time()
    cfg = engine.get_global_config(conn)
    schedules = engine.list_schedules(conn)
    tz_degraded = False
    for s in schedules:
        try:
            _, deg = windows.load_tz(s["tz"])
            if deg:
                tz_degraded = True
        except ValueError:
            tz_degraded = True

    stored_sources = {
        (r["source"], r["kind"]): r["mode"]
        for r in conn.execute("SELECT source, kind, mode FROM source_rules")
    }
    sources_out = []
    seen_sk = set()
    for (src, kind), default_mode in engine.SOURCE_DEFAULTS.items():
        seen_sk.add((src, kind))
        override = stored_sources.get((src, kind))
        sources_out.append({
            "source": src,
            "kind": kind,
            "mode": override or default_mode,
            "is_default": override is None,
        })
    for (src, kind), mode in sorted(stored_sources.items()):
        if (src, kind) not in seen_sk:
            sources_out.append({"source": src, "kind": kind, "mode": mode, "is_default": False})

    jobs_rules = []
    for r in conn.execute("SELECT * FROM job_rules ORDER BY profile, job_id"):
        jr = dict(r)
        jr["always_push_failures"] = None if jr["always_push_failures"] is None else bool(jr["always_push_failures"])
        jr["collapse_repeat_alerts"] = bool(jr["collapse_repeat_alerts"])
        jr["exclude_noise"] = bool(jr["exclude_noise"])
        jobs_rules.append(jr)
    ver = engine._get_meta(conn, "notify.rules_version", 1)
    return {
        "version": int(ver),
        "global": cfg,
        "schedules": schedules,
        "sources": sources_out,
        "jobs": jobs_rules,
        "mute_all_until": engine._get_meta(conn, "notify.mute_all_until"),
        "dnd": engine._get_meta(conn, "notify.dnd") or {"until": None, "hard": False},
        "tz_degraded": tz_degraded,
        "digest_preview": _digest_queue_preview(conn, schedules, t_now),
    }


def route(app, handler, method: str, path: str, params: dict, data: dict | None, auth_info: dict | None) -> bool:
    """Dispatch /api/devices*, /api/jobs*, /api/rules*, /api/notifications*, /api/sync, /api/events.

    Returns True if the request was handled, False to let server.py handle it.
    """
    db = app.db()

    # ── Pairing endpoint (allows unauthenticated pair_code exchange) ──────
    if method == "POST" and path == "/api/devices/pair":
        pair_code = (data or {}).get("pair_code")
        did = str((data or {}).get("id") or "").strip() or None
        name = str((data or {}).get("name") or "").strip()
        if not name:
            handler._json({"error": "name required"}, 400)
            return True
        if pair_code:
            # Verify pair_code atomically.
            temp_id = did or "pending"
            if not devices.consume_pair_code(db, str(pair_code), temp_id):
                db.rollback()
                time.sleep(0.25)
                handler._json({"error": "invalid or expired pair_code"}, 401)
                return True
        elif not _is_master(auth_info):
            handler._json({"error": "unauthorized"}, 401)
            return True
        try:
            reg = devices.register_device(
                db,
                device_id=did,
                name=name,
                platform=str((data or {}).get("platform") or "android"),
                app_version=(data or {}).get("app_version"),
                tz=(data or {}).get("tz"),
            )
            if pair_code:
                db.execute(
                    "UPDATE pair_codes SET device_id=? WHERE code_hash=?",
                    (reg["id"], devices._hash_pair_code(str(pair_code))),
                )
            db.commit()
        except ValueError as exc:
            handler._json({"error": str(exc)}, 400)
            return True
        latest_rev = int(db.execute("SELECT COALESCE(MAX(rev), 0) FROM items").fetchone()[0])
        handler._json({
            **reg,
            "push_crypto": webpush.active_crypto_mode(),
            "latest_rev": latest_rev,
        }, 201)
        return True

    # Everything below requires valid auth.
    if auth_info is None:
        return False

    # ── Devices ───────────────────────────────────────────────────────────
    if method == "POST" and path == "/api/devices/pair-code":
        if not _is_master(auth_info):
            handler._json({"error": "forbidden"}, 403)
            return True
        ttl = int((data or {}).get("ttl_s") or devices.PAIR_CODE_TTL_S)
        res = devices.create_pair_code(db, ttl_s=ttl)
        db.commit()
        handler._json(res, 201)
        return True

    if method == "GET" and path == "/api/devices":
        if not _is_master(auth_info):
            handler._json({"error": "forbidden"}, 403)
            return True
        handler._json({"devices": devices.list_devices(db)})
        return True

    if method == "POST" and path == "/api/devices":
        if not _is_master(auth_info):
            handler._json({"error": "forbidden"}, 403)
            return True
        try:
            reg = devices.register_device(
                db,
                device_id=(data or {}).get("id"),
                name=str((data or {}).get("name") or ""),
                platform=str((data or {}).get("platform") or "android"),
                app_version=(data or {}).get("app_version"),
                tz=(data or {}).get("tz"),
            )
            db.commit()
        except ValueError as exc:
            handler._json({"error": str(exc)}, 400)
            return True
        handler._json(reg, 201)
        return True

    m = re.fullmatch(r"/api/devices/([^/]+)/revoke", path)
    if method == "POST" and m:
        did = m.group(1)
        if not _can_manage_device(auth_info, did):
            handler._json({"error": "forbidden"}, 403)
            return True
        revoked_at = devices.revoke_device(db, did)
        if revoked_at is None:
            handler._json({"error": "device not found"}, 404)
            return True
        db.commit()
        handler._json({"ok": True, "revoked_at": revoked_at})
        return True

    m = re.fullmatch(r"/api/devices/([^/]+)", path)
    if method == "POST" and m:
        did = m.group(1)
        if not _can_manage_device(auth_info, did):
            handler._json({"error": "forbidden"}, 403)
            return True
        try:
            ok = devices.update_device(db, did, data or {})
        except ValueError as exc:
            handler._json({"error": str(exc)}, 400)
            return True
        if not ok:
            handler._json({"error": "device not found"}, 404)
            return True
        db.commit()
        handler._json({"ok": True})
        return True

    # ── Enriched Jobs ─────────────────────────────────────────────────────
    if method == "GET" and path == "/api/jobs":
        handler._json(enriched_jobs(db, params))
        return True

    m = re.fullmatch(r"/api/jobs/([^/]+)/([^/]+)", path)
    if method == "GET" and m:
        prof, jid = m.group(1), m.group(2)
        all_j = enriched_jobs(db, {"profile": prof, "include_removed": "1"})["jobs"]
        match = next((j for j in all_j if j["id"] == jid), None)
        if not match:
            handler._json({"error": "job not found"}, 404)
            return True
        evs = [
            sse.format_event_row(r)
            for r in db.execute(
                "SELECT * FROM notification_events WHERE profile=? AND job_id=? ORDER BY id DESC LIMIT 20",
                (prof, jid),
            )
        ]
        handler._json({**match, "recent_events": evs})
        return True

    # ── Rules & Schedules ─────────────────────────────────────────────────
    if method == "GET" and path == "/api/rules":
        handler._json(_rules_payload(db))
        return True

    if method == "POST" and path == "/api/rules/global":
        cur = engine.get_global_config(db)
        inc = data or {}
        if "enabled" in inc:
            cur["enabled"] = bool(inc["enabled"])
        if "quiet_breakthrough" in inc:
            qb = str(inc["quiet_breakthrough"])
            if qb not in ("critical", "failure", "none"):
                handler._json({"error": "quiet_breakthrough must be critical|failure|none"}, 400)
                return True
            cur["quiet_breakthrough"] = qb
        if "digest_failures_immediate" in inc:
            cur["digest_failures_immediate"] = bool(inc["digest_failures_immediate"])
        if "rate_limit_per_hour" in inc:
            rl = int(inc["rate_limit_per_hour"])
            if rl < 1 or rl > 500:
                handler._json({"error": "rate_limit_per_hour must be 1..500"}, 400)
                return True
            cur["rate_limit_per_hour"] = rl
        if "notify_recovery" in inc:
            cur["notify_recovery"] = bool(inc["notify_recovery"])
        if "snooze_return_push" in inc:
            cur["snooze_return_push"] = bool(inc["snooze_return_push"])
        if "push_content" in inc:
            pc = str(inc["push_content"])
            if pc not in ("full", "title_only", "generic"):
                handler._json({"error": "push_content must be full|title_only|generic"}, 400)
                return True
            cur["push_content"] = pc
        if "default_mode" in inc and isinstance(inc["default_mode"], dict):
            dm = dict(cur["default_mode"])
            if "silent" in inc["default_mode"]:
                if inc["default_mode"]["silent"] not in SILENT_MODES:
                    handler._json({"error": "invalid default_mode.silent"}, 400)
                    return True
                dm["silent"] = inc["default_mode"]["silent"]
            if "explicit" in inc["default_mode"]:
                if inc["default_mode"]["explicit"] not in EXPLICIT_MODES:
                    handler._json({"error": "invalid default_mode.explicit"}, 400)
                    return True
                dm["explicit"] = inc["default_mode"]["explicit"]
            cur["default_mode"] = dm
        engine._set_meta(db, "notify.global", cur)
        ver = _bump_rules_version(db, app)
        db.commit()
        handler._json({"ok": True, "version": ver, "global": cur})
        return True

    m = re.fullmatch(r"/api/rules/jobs/([^/]+)/([^/]+)", path)
    if method == "POST" and m:
        prof, jid = m.group(1), m.group(2)
        cat = db.execute("SELECT * FROM job_catalog WHERE profile=? AND job_id=?", (prof, jid)).fetchone()
        if cat is None:
            handler._json({"error": "job not found"}, 404)
            return True
        inc = data or {}
        if inc.get("reset"):
            db.execute("DELETE FROM job_rules WHERE profile=? AND job_id=?", (prof, jid))
            ver = _bump_rules_version(db, app)
            db.commit()
            eff = catalog.effective_job_policy(cat, None, engine.get_global_config(db))
            handler._json({"ok": True, "effective": eff, "version": ver})
            return True

        existing = db.execute("SELECT * FROM job_rules WHERE profile=? AND job_id=?", (prof, jid)).fetchone()
        cur = dict(existing) if existing else {
            "class_override": None,
            "mode": None,
            "priority": "normal",
            "mute_until": None,
            "push_content": None,
            "digest_slot_id": None,
            "always_push_failures": None,
            "collapse_repeat_alerts": 1,
            "exclude_noise": 1,
        }

        if "class_override" in inc:
            co = inc["class_override"]
            if co is not None and co not in ("explicit", "silent"):
                handler._json({"error": "class_override must be explicit|silent|null"}, 400)
                return True
            cur["class_override"] = co

        resolved_class = cur["class_override"] or cat["inferred_class"]
        if "mode" in inc:
            md = inc["mode"]
            if md is not None:
                valid = SILENT_MODES if resolved_class == "silent" else EXPLICIT_MODES
                if md not in valid:
                    handler._json({"error": f"mode '{md}' is not valid for class {resolved_class}"}, 400)
                    return True
            cur["mode"] = md
        elif cur["mode"] is not None:
            # If class_override flipped and old mode is now invalid for the new class, clear mode to class default.
            valid = SILENT_MODES if resolved_class == "silent" else EXPLICIT_MODES
            if cur["mode"] not in valid:
                cur["mode"] = None

        if "priority" in inc:
            if inc["priority"] not in ("normal", "high"):
                handler._json({"error": "priority must be normal|high"}, 400)
                return True
            cur["priority"] = inc["priority"]

        t_now = time.time()
        if "mute_for" in inc:
            mf = inc["mute_for"]
            if mf in (None, 0, False):
                cur["mute_until"] = None
            else:
                try:
                    sec = float(mf)
                except (TypeError, ValueError):
                    handler._json({"error": "mute_for must be positive seconds"}, 400)
                    return True
                if sec <= 0:
                    handler._json({"error": "mute_for must be positive"}, 400)
                    return True
                cur["mute_until"] = t_now + sec
        elif "mute_until" in inc:
            mu = inc["mute_until"]
            if mu in (None, 0, False, ""):
                cur["mute_until"] = None
            else:
                try:
                    until = float(mu)
                except (TypeError, ValueError):
                    handler._json({"error": "mute_until must be an epoch timestamp"}, 400)
                    return True
                if until <= t_now:
                    handler._json({"error": "mute_until must be in the future"}, 400)
                    return True
                cur["mute_until"] = until

        if "push_content" in inc:
            pc = inc["push_content"]
            if pc is not None and pc not in ("full", "title_only", "generic"):
                handler._json({"error": "push_content must be full|title_only|generic|null"}, 400)
                return True
            cur["push_content"] = pc
        if "digest_slot_id" in inc:
            cur["digest_slot_id"] = int(inc["digest_slot_id"]) if inc["digest_slot_id"] is not None else None
        if "always_push_failures" in inc:
            apf = inc["always_push_failures"]
            cur["always_push_failures"] = None if apf is None else int(bool(apf))
        if "collapse_repeat_alerts" in inc:
            cur["collapse_repeat_alerts"] = int(bool(inc["collapse_repeat_alerts"]))
        if "exclude_noise" in inc:
            cur["exclude_noise"] = int(bool(inc["exclude_noise"]))

        db.execute(
            """INSERT INTO job_rules (
                   profile, job_id, class_override, mode, priority, mute_until,
                   push_content, digest_slot_id, always_push_failures,
                   collapse_repeat_alerts, exclude_noise, updated_at
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(profile, job_id) DO UPDATE SET
                   class_override=excluded.class_override,
                   mode=excluded.mode,
                   priority=excluded.priority,
                   mute_until=excluded.mute_until,
                   push_content=excluded.push_content,
                   digest_slot_id=excluded.digest_slot_id,
                   always_push_failures=excluded.always_push_failures,
                   collapse_repeat_alerts=excluded.collapse_repeat_alerts,
                   exclude_noise=excluded.exclude_noise,
                   updated_at=excluded.updated_at""",
            (
                prof, jid, cur["class_override"], cur["mode"], cur["priority"], cur["mute_until"],
                cur["push_content"], cur["digest_slot_id"], cur["always_push_failures"],
                cur["collapse_repeat_alerts"], cur["exclude_noise"], t_now,
            ),
        )
        ver = _bump_rules_version(db, app)
        db.commit()
        eff = catalog.effective_job_policy(cat, cur, engine.get_global_config(db))
        handler._json({"ok": True, "effective": eff, "version": ver})
        return True

    m = re.fullmatch(r"/api/rules/sources/([^/]+)", path)
    if method == "POST" and m:
        src = m.group(1)
        if src not in VALID_SOURCES:
            handler._json({"error": f"unknown source: {src}"}, 400)
            return True
        inc = data or {}
        kind = str(inc.get("kind") or "*").strip()
        if inc.get("reset"):
            db.execute("DELETE FROM source_rules WHERE source=? AND kind=?", (src, kind))
            ver = _bump_rules_version(db, app)
            db.commit()
            handler._json({"ok": True, "version": ver})
            return True
        md = str(inc.get("mode") or "")
        if md not in SOURCE_MODES:
            handler._json({"error": "mode must be immediate|digest|inbox_only|quiet"}, 400)
            return True
        db.execute(
            """INSERT INTO source_rules(source, kind, mode, updated_at) VALUES (?, ?, ?, ?)
               ON CONFLICT(source, kind) DO UPDATE SET mode=excluded.mode, updated_at=excluded.updated_at""",
            (src, kind, md, time.time()),
        )
        ver = _bump_rules_version(db, app)
        db.commit()
        handler._json({"ok": True, "version": ver})
        return True

    if method == "POST" and path == "/api/rules/schedules":
        inc = data or {}
        stype = str(inc.get("type") or "")
        name = str(inc.get("name") or stype.title()).strip()[:64]
        tz = str(inc.get("tz") or "UTC")
        days = inc.get("days", 127)
        start_min = inc.get("start_min")
        end_min = inc.get("end_min")
        enabled = int(bool(inc.get("enabled", True)))
        options = inc.get("options") if isinstance(inc.get("options"), dict) else {}
        try:
            windows.validate_schedule_fields(stype, tz, days, start_min, end_min)
        except ValueError as exc:
            handler._json({"error": str(exc)}, 400)
            return True
        cur = db.execute(
            """INSERT INTO schedules(type, name, enabled, tz, days, start_min, end_min, options, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (stype, name, enabled, tz, days, start_min, end_min, json.dumps(options), time.time()),
        )
        sid = cur.lastrowid
        ver = _bump_rules_version(db, app)
        db.commit()
        handler._json({"id": sid, "version": ver}, 201)
        return True

    m = re.fullmatch(r"/api/rules/schedules/(\d+)", path)
    if method == "POST" and m:
        sid = int(m.group(1))
        row = db.execute("SELECT * FROM schedules WHERE id=?", (sid,)).fetchone()
        if row is None:
            handler._json({"error": "schedule not found"}, 404)
            return True
        inc = data or {}
        if inc.get("delete"):
            db.execute("DELETE FROM schedules WHERE id=?", (sid,))
            ver = _bump_rules_version(db, app)
            db.commit()
            handler._json({"ok": True, "version": ver})
            return True
        stype = str(inc.get("type", row["type"]))
        name = str(inc.get("name", row["name"])).strip()[:64]
        tz = str(inc.get("tz", row["tz"]))
        days = inc.get("days", row["days"])
        start_min = inc.get("start_min", row["start_min"])
        end_min = inc.get("end_min", row["end_min"])
        enabled = int(bool(inc.get("enabled", row["enabled"])))
        options = inc.get("options") if isinstance(inc.get("options"), dict) else json.loads(row["options"] or "{}")
        try:
            windows.validate_schedule_fields(stype, tz, days, start_min, end_min)
        except ValueError as exc:
            handler._json({"error": str(exc)}, 400)
            return True
        db.execute(
            """UPDATE schedules SET type=?, name=?, enabled=?, tz=?, days=?, start_min=?, end_min=?,
               options=?, updated_at=? WHERE id=?""",
            (stype, name, enabled, tz, days, start_min, end_min, json.dumps(options), time.time(), sid),
        )
        ver = _bump_rules_version(db, app)
        db.commit()
        handler._json({"ok": True, "version": ver})
        return True

    if method == "POST" and path == "/api/rules/dnd":
        inc = data or {}
        raw_until = inc.get("until")
        hard = bool(inc.get("hard", False))
        t_now = time.time()
        if raw_until in (None, 0, False, ""):
            dnd_val = {"until": None, "hard": False}
        else:
            try:
                until = float(raw_until)
            except (TypeError, ValueError):
                handler._json({"error": "until must be epoch seconds or null"}, 400)
                return True
            if until <= t_now:
                handler._json({"error": "until must be in the future"}, 400)
                return True
            dnd_val = {"until": until, "hard": hard}
        engine._set_meta(db, "notify.dnd", dnd_val)
        ver = _bump_rules_version(db, app)
        db.commit()
        handler._json({"ok": True, "dnd": dnd_val, "version": ver})
        return True

    if method == "POST" and path == "/api/rules/mute-all":
        inc = data or {}
        t_now = time.time()
        if "for" in inc:
            raw_for = inc["for"]
            if raw_for in (None, 0, False):
                until = None
            else:
                try:
                    sec = float(raw_for)
                except (TypeError, ValueError):
                    handler._json({"error": "for must be positive seconds"}, 400)
                    return True
                if sec <= 0:
                    handler._json({"error": "for must be positive"}, 400)
                    return True
                until = t_now + sec
        else:
            raw_u = inc.get("until")
            if raw_u in (None, 0, False, ""):
                until = None
            else:
                try:
                    until = float(raw_u)
                except (TypeError, ValueError):
                    handler._json({"error": "until must be epoch seconds or null"}, 400)
                    return True
                if until <= t_now:
                    handler._json({"error": "until must be in the future"}, 400)
                    return True
        engine._set_meta(db, "notify.mute_all_until", until)
        ver = _bump_rules_version(db, app)
        db.commit()
        handler._json({"ok": True, "mute_all_until": until, "version": ver})
        return True

    if method == "POST" and path == "/api/rules/digest/flush":
        flushed = engine.flush_digest_now(db, manual=True)
        db.commit()
        if flushed and hasattr(app, "sse_broker"):
            app.sse_broker.notify()
        handler._json({"ok": True, "flushed": flushed})
        return True

    if method == "POST" and path == "/api/rules/simulate":
        inc = data or {}
        prof = str(inc.get("profile") or "default")
        jid = str(inc.get("job_id") or "")
        outcome = str(inc.get("outcome") or "ok")
        if not jid:
            handler._json({"error": "job_id required"}, 400)
            return True
        res = engine.simulate_event(
            db,
            profile=prof,
            job_id=jid,
            outcome=outcome,
            at=inc.get("at"),
            streak=inc.get("streak"),
        )
        handler._json(res)
        return True

    # ── Notifications Audit Log & Ack ─────────────────────────────────────
    if method == "GET" and path == "/api/notifications":
        since = int(params.get("since", 0))
        limit = max(1, min(int(params.get("limit", 100)), 500))
        dev_id = params.get("device") or (auth_info.get("device_id") if auth_info.get("kind") == "device" else None)
        decision = params.get("decision")

        where = ["e.id > ?"]
        args: list = [since]
        if decision:
            where.append("e.decision = ?")
            args.append(decision)
        if dev_id and since == 0:
            dev_row = db.execute("SELECT created_at FROM devices WHERE id=?", (dev_id,)).fetchone()
            if dev_row:
                where.append("e.created_at >= ?")
                args.append(float(dev_row["created_at"]))

        rows = db.execute(
            f"SELECT e.* FROM notification_events e WHERE {' AND '.join(where)} ORDER BY e.id ASC LIMIT ?",
            (*args, limit),
        ).fetchall()
        events_out = []
        next_cursor = since
        for r in rows:
            ev = sse.format_event_row(r)
            next_cursor = max(next_cursor, int(r["id"]))
            if dev_id:
                drow = db.execute(
                    "SELECT state, transport, attempts, sent_at, acked_at FROM notification_deliveries "
                    "WHERE event_id=? AND device_id=?",
                    (r["id"], dev_id),
                ).fetchone()
                ev["delivery"] = dict(drow) if drow else None
            events_out.append(ev)
        handler._json({"events": events_out, "next_cursor": next_cursor, "now": time.time()})
        return True

    m = re.fullmatch(r"/api/notifications/(\d+)", path)
    if method == "GET" and m:
        eid = int(m.group(1))
        row = db.execute("SELECT * FROM notification_events WHERE id=?", (eid,)).fetchone()
        if row is None:
            handler._json({"error": "not found"}, 404)
            return True
        ev = sse.format_event_row(row)
        members = [
            int(r[0]) for r in db.execute(
                "SELECT DISTINCT item_id FROM notification_events WHERE batch_id=? AND item_id IS NOT NULL ORDER BY id",
                (eid,),
            )
        ]
        ev["members"] = members
        handler._json(ev)
        return True

    if method == "POST" and path == "/api/notifications/ack":
        inc = data or {}
        dev_id = inc.get("device_id") or auth_info.get("device_id")
        if not dev_id:
            handler._json({"error": "device_id required"}, 400)
            return True
        if not _can_manage_device(auth_info, str(dev_id)):
            handler._json({"error": "forbidden"}, 403)
            return True
        t_now = time.time()
        acked = 0
        if "upto" in inc and inc["upto"] is not None:
            cur = db.execute(
                "UPDATE notification_deliveries SET state='acked', acked_at=? "
                "WHERE device_id=? AND event_id <= ? AND acked_at IS NULL",
                (t_now, dev_id, int(inc["upto"])),
            )
            acked = cur.rowcount
        elif isinstance(inc.get("ids"), list) and inc["ids"]:
            ids = [int(i) for i in inc["ids"]][:500]
            ph = ",".join("?" for _ in ids)
            cur = db.execute(
                f"UPDATE notification_deliveries SET state='acked', acked_at=? "
                f"WHERE device_id=? AND event_id IN ({ph}) AND acked_at IS NULL",
                (t_now, dev_id, *ids),
            )
            acked = cur.rowcount
        db.execute("UPDATE devices SET last_ack_at=? WHERE id=?", (t_now, dev_id))
        db.commit()
        handler._json({"ok": True, "acked": acked})
        return True

    # ── Delta Sync ────────────────────────────────────────────────────────
    if method == "GET" and path == "/api/sync":
        since_rev = int(params.get("since_rev", 0))
        limit = max(1, min(int(params.get("limit", 200)), 500))
        lane_sql = lanes.lane_expr_sql(db, alias="items")
        if since_rev <= 0:
            # Initial device hydration: return the newest `limit` items (ordered ascending by rev)
            # so freshly paired phones immediately see today's latest runs instead of months-old history.
            rows = list(reversed(db.execute(
                f"SELECT items.*, {lane_sql} AS lane FROM items ORDER BY rev DESC LIMIT ?",
                (limit,),
            ).fetchall()))
            more = False
            page = rows
        else:
            rows = db.execute(
                f"SELECT items.*, {lane_sql} AS lane FROM items WHERE rev > ? ORDER BY rev ASC LIMIT ?",
                (since_rev, limit + 1),
            ).fetchall()
            more = len(rows) > limit
            page = rows[:limit]
        from ..server import row_to_list
        items_out = []
        next_rev = since_rev
        for r in page:
            d = row_to_list(r)
            d["rev"] = int(r["rev"] or 0)
            d["lane"] = r["lane"]
            d["touch_at"] = r["touch_at"]
            items_out.append(d)
            next_rev = max(next_rev, d["rev"])
        gone = [
            int(r[0]) for r in db.execute(
                "SELECT item_id FROM tombstones WHERE item_id IS NOT NULL ORDER BY pruned_at DESC LIMIT 1000"
            )
        ]
        rules_ver = int(engine._get_meta(db, "notify.rules_version", 1))
        handler._json({
            "items": items_out,
            "gone": gone,
            "next_rev": next_rev,
            "more": more,
            "rules_version": rules_ver,
            "now": time.time(),
        })
        return True

    # ── SSE Live Stream ───────────────────────────────────────────────────
    if method == "GET" and path == "/api/events":
        hdr = handler.headers.get("Last-Event-ID") or params.get("after")
        last_id = None
        if hdr is not None and str(hdr).strip().isdigit():
            last_id = int(str(hdr).strip())
        sse.stream_events(app, handler, last_event_id=last_id)
        return True

    return False

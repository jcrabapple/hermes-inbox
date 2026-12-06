"""Layered job-class resolver (R0-R4) and read-only catalog sync.

Reads jobs.json (already loaded read-only by sources.read_jobs) plus optional
read-only provenance hints from hermes-ops-pack and herald-push. Never writes
anything under ~/.hermes.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import time
from pathlib import Path

EMAIL_HINT_RE = re.compile(r"\b(agentmail|send_email|smtp|sendmail)\b", re.I)
LOW_CONF_NAME_RE = re.compile(r"\b(digest|report|summary|alert|notify|reminder|email)\b", re.I)


def flatten_deliver_tokens(raw) -> tuple[list[str], bool]:
    """Flatten Hermes deliver/failure_deliver into normalized lowercase tokens.

    Returns (tokens, unknown_shape). Falsy input normalizes to (['local'], False).
    Dict or unexpected shapes return ([], True) so the resolver fails loud.
    """
    if raw is None or raw == "" or raw == []:
        return ["local"], False
    if isinstance(raw, str):
        toks = [t.strip() for t in raw.split(",") if t.strip()]
        return (toks or ["local"]), False
    if isinstance(raw, (list, tuple)):
        out: list[str] = []
        for item in raw:
            if isinstance(item, str):
                out.extend(t.strip() for t in item.split(",") if t.strip())
            else:
                return [], True
        return (out or ["local"]), False
    return [], True


def _token_kind(token: str) -> str:
    low = token.strip().lower()
    if low == "local":
        return "local"
    if low in ("origin", "all", "inbox"):
        return low
    if low in ("hermes_inbox", "hermes-inbox") or low.startswith(("hermes_inbox:", "hermes-inbox:")):
        return "hermes_inbox"
    if low == "bot-chat" or low.startswith("bot-chat:"):
        return "bot-chat"
    if ":" in low:
        return low.split(":", 1)[0].strip() or low
    return low


def summarize_deliver_channels(raw) -> tuple[list[str], bool, bool]:
    """Return (external_channel_kinds, delivers_to_inbox, unknown_shape).

    Room IDs / channel targets are stripped so list responses only show kinds
    like ['matrix'], ['slack'], ['discord'], etc.
    """
    tokens, unknown = flatten_deliver_tokens(raw)
    if unknown:
        return [], False, True
    channels: list[str] = []
    delivers_to_inbox = False
    for tok in tokens:
        kind = _token_kind(tok)
        if kind == "local":
            continue
        if kind == "inbox":
            delivers_to_inbox = True
            continue
        if kind not in channels:
            channels.append(kind)
    return channels, delivers_to_inbox, False


def resolve_failure_lane(deliver_raw, failure_deliver_raw) -> str:
    """Resolve Hermes core failure_lane: 'external' | 'local' | 'none'.

    Per Hermes core scheduler_delivery.py:
    - non-empty failure_deliver replaces deliver for failure notices;
      failure_deliver='local' is structural opt-out ('local').
    - absent/empty failure_deliver falls back to deliver: if deliver has a
      non-local token -> 'external', else -> 'none' (failures reach nobody).
    """
    if failure_deliver_raw not in (None, "", []):
        tokens, unknown = flatten_deliver_tokens(failure_deliver_raw)
        if unknown:
            return "external"
        non_local = [t for t in tokens if _token_kind(t) != "local"]
        return "external" if non_local else "local"
    tokens, unknown = flatten_deliver_tokens(deliver_raw)
    if unknown:
        return "external"
    non_local = [t for t in tokens if _token_kind(t) != "local"]
    return "external" if non_local else "none"


def read_ops_pack_rollback(home: Path) -> dict[str, dict]:
    """Read-only parse of <home>/plugin-data/hermes-ops-pack/notify-rollback.json."""
    path = home / "plugin-data" / "hermes-ops-pack" / "notify-rollback.json"
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k): v for k, v in data.items() if isinstance(v, dict)}


def read_ops_pack_modes(home: Path) -> dict[str, str]:
    """Read-only stdlib parser for simple `jobs:` map in ops-pack notifications.yaml."""
    path = home / "plugin-data" / "hermes-ops-pack" / "notifications.yaml"
    if not path.is_file():
        return {}
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        return {}
    modes: dict[str, str] = {}
    in_jobs = False
    for raw in lines:
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if not raw[0].isspace():
            in_jobs = stripped == "jobs:"
            continue
        if in_jobs and ":" in stripped:
            k, _, v = stripped.partition(":")
            key = k.strip().strip("'\"")
            val = v.split("#", 1)[0].strip().strip("'\"").lower()
            if key and val:
                modes[key] = val
    return modes


def read_herald_followed_jobs(home: Path) -> set[str]:
    """Read-only parse of <home>/plugin-data/herald-push/cron.json.

    Returns job IDs explicitly set to 'notify' on any Herald device.
    """
    path = home / "plugin-data" / "herald-push" / "cron.json"
    if not path.is_file():
        return set()
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return set()
    if not isinstance(data, dict):
        return set()
    followed: set[str] = set()
    for dev in data.values():
        if not isinstance(dev, dict):
            continue
        jobs_map = dev.get("jobs")
        if isinstance(jobs_map, dict):
            for jid, mode in jobs_map.items():
                if str(mode).lower() == "notify":
                    followed.add(str(jid))
    return followed


def _interval_minutes(job: dict) -> int | None:
    sched = job.get("schedule") or {}
    if isinstance(sched, dict) and sched.get("kind") == "interval":
        m = sched.get("minutes")
        if isinstance(m, (int, float)) and m > 0:
            return int(m)
    return None


def classify_job(
    job_id: str,
    job: dict,
    *,
    ops_rollback: dict[str, dict] | None = None,
    ops_modes: dict[str, str] | None = None,
) -> dict:
    """Run layered R1-R4 auto classification (R0 override is applied from job_rules).

    Returns dict with keys: inferred_class, class_reason, class_confidence,
    suggested_mode, deliver_norm, also_delivers_to, delivers_to_inbox, failure_lane.
    """
    deliver_raw = job.get("deliver")
    tokens, unknown_shape = flatten_deliver_tokens(deliver_raw)
    also_delivers_to, delivers_to_inbox, _ = summarize_deliver_channels(deliver_raw)
    failure_lane = resolve_failure_lane(deliver_raw, job.get("failure_deliver"))
    deliver_norm = ",".join(tokens) if not unknown_shape else "unknown"
    interval_min = _interval_minutes(job)

    if unknown_shape:
        return {
            "inferred_class": "explicit",
            "class_reason": "deliver_unknown",
            "class_confidence": "low",
            "suggested_mode": None,
            "deliver_norm": deliver_norm,
            "also_delivers_to": also_delivers_to,
            "delivers_to_inbox": delivers_to_inbox,
            "failure_lane": failure_lane,
        }

    non_local_tokens = [t for t in tokens if _token_kind(t) != "local"]
    is_local_only = len(non_local_tokens) == 0

    # R1: hermes-ops-pack demotion provenance (only when current deliver is local).
    if is_local_only and ops_rollback and job_id in ops_rollback:
        saved = ops_rollback[job_id]
        saved_tokens, saved_unknown = flatten_deliver_tokens(saved.get("deliver"))
        saved_non_local = saved_unknown or any(_token_kind(t) != "local" for t in saved_tokens)
        if saved_non_local:
            ops_mode = (ops_modes or {}).get(job_id, "digest")
            if ops_mode in ("quiet", "off"):
                return {
                    "inferred_class": "silent",
                    "class_reason": "ops_pack_demoted",
                    "class_confidence": "medium",
                    "suggested_mode": "quiet",
                    "deliver_norm": deliver_norm,
                    "also_delivers_to": also_delivers_to,
                    "delivers_to_inbox": delivers_to_inbox,
                    "failure_lane": failure_lane,
                }
            return {
                "inferred_class": "explicit",
                "class_reason": "ops_pack_demoted",
                "class_confidence": "medium",
                "suggested_mode": "digest",
                "deliver_norm": deliver_norm,
                "also_delivers_to": also_delivers_to,
                "delivers_to_inbox": delivers_to_inbox,
                "failure_lane": failure_lane,
            }

    # R2: Current deliver has any non-local token.
    if not is_local_only:
        kinds = [_token_kind(t) for t in non_local_tokens]
        other_external = [k for k in kinds if k not in ("inbox", "bot-chat", "origin", "all", "hermes_inbox")]
        if "hermes_inbox" in kinds and not other_external:
            # Delivered directly to Hermes Inbox as source='delivery': keep the raw source='cron'
            # run transcript in failures-only mode so it never double-notifies on success.
            return {
                "inferred_class": "explicit",
                "class_reason": "deliver_hermes_inbox",
                "class_confidence": "high",
                "suggested_mode": "failures",
                "deliver_norm": deliver_norm,
                "also_delivers_to": also_delivers_to,
                "delivers_to_inbox": delivers_to_inbox,
                "failure_lane": failure_lane,
            }
        if other_external:
            reason = "deliver_external"
        elif "bot-chat" in kinds:
            reason = "deliver_bot_chat"
        elif "origin" in kinds or "all" in kinds:
            reason = "deliver_origin"
        else:
            reason = "deliver_inbox"
        suggested = "failures" if (interval_min is not None and interval_min <= 15) else None
        return {
            "inferred_class": "explicit",
            "class_reason": reason,
            "class_confidence": "high",
            "suggested_mode": suggested,
            "deliver_norm": deliver_norm,
            "also_delivers_to": also_delivers_to,
            "delivers_to_inbox": delivers_to_inbox,
            "failure_lane": failure_lane,
        }

    # R3: Side-channel email detector (deliver is local, skills or prompt mention email).
    skills = job.get("skills") or []
    if isinstance(skills, str):
        skills_text = skills
    elif isinstance(skills, list):
        skills_text = " ".join(str(s) for s in skills)
    else:
        skills_text = ""
    prompt_text = str(job.get("prompt") or "")
    if EMAIL_HINT_RE.search(skills_text) or EMAIL_HINT_RE.search(prompt_text):
        return {
            "inferred_class": "explicit",
            "class_reason": "side_channel_email",
            "class_confidence": "medium",
            "suggested_mode": None,
            "deliver_norm": deliver_norm,
            "also_delivers_to": also_delivers_to,
            "delivers_to_inbox": delivers_to_inbox,
            "failure_lane": failure_lane,
        }

    # R4: Default silent (low confidence if no_agent/script name suggests a report/digest/alert).
    no_agent = bool(job.get("no_agent"))
    has_script = bool(job.get("script"))
    name = str(job.get("name") or job_id)
    confidence = "low" if ((no_agent or has_script) and LOW_CONF_NAME_RE.search(name)) else "high"
    return {
        "inferred_class": "silent",
        "class_reason": "deliver_local",
        "class_confidence": confidence,
        "suggested_mode": None,
        "deliver_norm": deliver_norm,
        "also_delivers_to": also_delivers_to,
        "delivers_to_inbox": delivers_to_inbox,
        "failure_lane": failure_lane,
    }


def sync_job_catalog(
    conn: sqlite3.Connection,
    profile: str,
    home: Path,
    jobs: dict[str, dict],
    *,
    now: float | None = None,
) -> int:
    """Update job_catalog rows for *profile* from read-only jobs.json.

    Deleted jobs are NOT removed: their removed_at timestamp is stamped so
    historical items remain in their last known lane without pushing.
    """
    now = time.time() if now is None else now
    ops_rollback = read_ops_pack_rollback(home)
    ops_modes = read_ops_pack_modes(home)
    herald_jobs = read_herald_followed_jobs(home)

    existing = {
        r["job_id"]: r["first_seen"]
        for r in conn.execute("SELECT job_id, first_seen FROM job_catalog WHERE profile=?", (profile,))
    }
    seen: set[str] = set()
    for job_id, job in jobs.items():
        seen.add(job_id)
        cls = classify_job(job_id, job, ops_rollback=ops_rollback, ops_modes=ops_modes)
        sched = job.get("schedule") or {}
        sched_kind = sched.get("kind") if isinstance(sched, dict) else None
        sched_display = (sched.get("display") if isinstance(sched, dict) else None) or job.get("schedule_display")
        script_val = job.get("script")
        script_name = os.path.basename(str(script_val)) if isinstance(script_val, str) and script_val else None
        last_delivery_err = job.get("last_delivery_error")
        has_delivery_err = int(bool(last_delivery_err) or job.get("last_status") == "delivery_failed")
        f_deliv = job.get("failure_deliver")
        if f_deliv in (None, "", []):
            f_deliv_str = None
        else:
            ftoks, funk = flatten_deliver_tokens(f_deliv)
            f_deliv_str = ",".join(ftoks) if not funk else str(f_deliv)

        conn.execute(
            """INSERT INTO job_catalog (
                profile, job_id, name, deliver, failure_deliver, failure_lane,
                also_delivers_to, delivers_to_inbox, also_pushed_by_herald,
                no_agent, has_script, script_name, model, provider,
                enabled, state, paused_at, paused_reason,
                schedule_kind, schedule_display, interval_minutes, tz,
                next_run_at, last_run_at, failure_streak, last_status,
                last_error, last_delivery_error, has_delivery_err,
                inferred_class, class_reason, class_confidence, suggested_mode,
                first_seen, last_seen, removed_at
            ) VALUES (
                ?, ?, ?, ?, ?, ?,
                ?, ?, ?,
                ?, ?, ?, ?, ?,
                ?, ?, ?, ?,
                ?, ?, ?, ?,
                ?, ?, ?, ?,
                ?, ?, ?,
                ?, ?, ?, ?,
                ?, ?, NULL
            )
            ON CONFLICT(profile, job_id) DO UPDATE SET
                name=excluded.name,
                deliver=excluded.deliver,
                failure_deliver=excluded.failure_deliver,
                failure_lane=excluded.failure_lane,
                also_delivers_to=excluded.also_delivers_to,
                delivers_to_inbox=excluded.delivers_to_inbox,
                also_pushed_by_herald=excluded.also_pushed_by_herald,
                no_agent=excluded.no_agent,
                has_script=excluded.has_script,
                script_name=excluded.script_name,
                model=excluded.model,
                provider=excluded.provider,
                enabled=excluded.enabled,
                state=excluded.state,
                paused_at=excluded.paused_at,
                paused_reason=excluded.paused_reason,
                schedule_kind=excluded.schedule_kind,
                schedule_display=excluded.schedule_display,
                interval_minutes=excluded.interval_minutes,
                tz=excluded.tz,
                next_run_at=excluded.next_run_at,
                last_run_at=excluded.last_run_at,
                failure_streak=excluded.failure_streak,
                last_status=excluded.last_status,
                last_error=excluded.last_error,
                last_delivery_error=excluded.last_delivery_error,
                has_delivery_err=excluded.has_delivery_err,
                inferred_class=excluded.inferred_class,
                class_reason=excluded.class_reason,
                class_confidence=excluded.class_confidence,
                suggested_mode=excluded.suggested_mode,
                last_seen=excluded.last_seen,
                removed_at=NULL""",
            (
                profile,
                job_id,
                str(job.get("name") or job_id),
                cls["deliver_norm"],
                f_deliv_str,
                cls["failure_lane"],
                json.dumps(cls["also_delivers_to"]),
                int(cls["delivers_to_inbox"]),
                int(job_id in herald_jobs),
                int(bool(job.get("no_agent"))),
                int(bool(script_val)),
                script_name,
                job.get("model"),
                job.get("provider"),
                int(bool(job.get("enabled", True))),
                job.get("state"),
                job.get("paused_at") if isinstance(job.get("paused_at"), str) else None,
                str(job.get("paused_reason") or "").strip() or None,
                sched_kind,
                sched_display,
                _interval_minutes(job),
                job.get("timezone") or (sched.get("timezone") if isinstance(sched, dict) else None),
                job.get("next_run_at") if isinstance(job.get("next_run_at"), str) else None,
                job.get("last_run_at") if isinstance(job.get("last_run_at"), str) else None,
                int(job.get("failure_streak") or 0),
                job.get("last_status"),
                job.get("last_error"),
                last_delivery_err if isinstance(last_delivery_err, str) else None,
                has_delivery_err,
                cls["inferred_class"],
                cls["class_reason"],
                cls["class_confidence"],
                cls["suggested_mode"],
                existing.get(job_id, now),
                now,
            ),
        )

    # Mark jobs that disappeared from jobs.json as removed without deleting their catalog row.
    for old_id in existing:
        if old_id not in seen:
            conn.execute(
                "UPDATE job_catalog SET removed_at = COALESCE(removed_at, ?) WHERE profile=? AND job_id=?",
                (now, profile, old_id),
            )
    return len(seen)


def effective_job_policy(
    cat_row: sqlite3.Row | dict | None,
    rule_row: sqlite3.Row | dict | None,
    global_cfg: dict,
) -> dict:
    """Resolve effective (class, class_source, mode, mode_source, ...) for a job."""
    cat = dict(cat_row) if cat_row is not None else {}
    rule = dict(rule_row) if rule_row is not None else {}

    inferred_class = cat.get("inferred_class") or "silent"
    class_override = rule.get("class_override")
    if class_override in ("explicit", "silent"):
        eff_class = class_override
        class_source = "override"
        class_reason = "override"
        class_confidence = "high"
    else:
        eff_class = inferred_class
        class_source = "auto"
        class_reason = cat.get("class_reason") or "deliver_local"
        class_confidence = cat.get("class_confidence") or "high"

    defaults = global_cfg.get("default_mode") or {}
    default_silent = defaults.get("silent") or "failures"
    default_explicit = defaults.get("explicit") or "immediate"

    rule_mode = rule.get("mode")
    if rule_mode:
        eff_mode = rule_mode
        mode_source = "rule"
    elif class_source == "auto" and cat.get("class_reason") in ("ops_pack_demoted", "deliver_hermes_inbox") and cat.get("suggested_mode"):
        eff_mode = cat["suggested_mode"]
        mode_source = "hermes_inbox" if cat.get("class_reason") == "deliver_hermes_inbox" else "ops_pack"
    else:
        eff_mode = default_explicit if eff_class == "explicit" else default_silent
        mode_source = "default"

    return {
        "class": eff_class,
        "class_source": class_source,
        "class_reason": class_reason,
        "class_confidence": class_confidence,
        "mode": eff_mode,
        "mode_source": mode_source,
        "priority": rule.get("priority") or "normal",
        "mute_until": rule.get("mute_until"),
        "push_content": rule.get("push_content"),
        "digest_slot_id": rule.get("digest_slot_id"),
        "always_push_failures": rule.get("always_push_failures"),
        "collapse_repeat_alerts": int(rule.get("collapse_repeat_alerts", 1)),
        "exclude_noise": int(rule.get("exclude_noise", 1)),
    }

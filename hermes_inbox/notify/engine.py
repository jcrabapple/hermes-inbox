"""Deterministic 8-gate notification policy engine for hermes-inbox (v2.7.0).

Fixed reconciled gate order:
  1. Baseline & stale filter (+ catch-up coalescing > catchup_coalesce_over)
  2. Mode gate (Class A / Class B / Source rules; recovery checked before noise drop)
  3. Item snooze gate (+ snooze_return alert on expiry)
  4. Job & global mute gate (zero catch-up storm on expiry)
  5. Streak deduplication & Failure-#2 coalescing (+ recovery emit)
  6. Digest gate BEFORE Quiet Hours
  7. Quiet Hours / DND gate (IANA ZoneInfo + midnight wrap + breakthrough policy)
  8. Rate limit & per-device fan-out across 5 canonical channels
"""
from __future__ import annotations

import json
import math
import re
import sqlite3
import time
from typing import Any

from . import DEFAULT_GLOBAL_CONFIG, SEVERITY_ORDER, catalog, windows

SECRET_SCRUB_RE = re.compile(
    r"(?i)(Bearer\s+[A-Za-z0-9._\-~+/]+=*|"
    r"(?:token|api[_-]?key|secret|password|passwd|auth)\s*[=:]\s*['\"]?[^\s'\",;&]+['\"]?)"
)

SOURCE_DEFAULTS = {
    ("scheduler", "job_failing"): "immediate",
    ("scheduler", "job_overdue"): "immediate",
    ("scheduler", "delivery_failed"): "immediate",
    ("scheduler", "job_paused"): "inbox_only",
    ("delegation", "delegation_lost"): "immediate",
    ("process", "process_orphaned"): "inbox_only",
    ("kanban", "kanban_blocked"): "immediate",
    ("kanban", "kanban_gave_up"): "immediate",
    ("kanban", "kanban_spawn_failed"): "immediate",
    ("kanban", "kanban_review"): "inbox_only",
    ("kanban", "kanban_completed"): "inbox_only",
    ("artifact", "artifact"): "inbox_only",
    ("note", "note_error"): "immediate",
    ("note", "note_warning"): "immediate",
    ("note", "note_info"): "inbox_only",
    ("delivery", "delivery_digest"): "immediate",
    ("delivery", "delivery_report"): "immediate",
    ("delivery", "delivery_alert"): "immediate",
    ("delivery", "delivery_item"): "immediate",
    ("source_health", "source_unreadable"): "immediate",
}


def now() -> float:
    """Wall-clock hook so tests can patch notify.engine.now without tripping settle checks."""
    return time.time()


def scrub_text(text: str, limit: int) -> str:
    cleaned = SECRET_SCRUB_RE.sub("[redacted]", text or "")
    cleaned = " ".join(cleaned.split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(1, limit - 1)].rstrip() + "…"


def _get_meta(conn: sqlite3.Connection, key: str, default=None):
    row = conn.execute("SELECT v FROM meta WHERE k=?", (key,)).fetchone()
    return json.loads(row["v"]) if row else default


def _set_meta(conn: sqlite3.Connection, key: str, value) -> None:
    conn.execute(
        "INSERT INTO meta(k, v) VALUES(?, ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
        (key, json.dumps(value)),
    )


def get_global_config(conn: sqlite3.Connection) -> dict:
    raw = _get_meta(conn, "notify.global") or {}
    merged = dict(DEFAULT_GLOBAL_CONFIG)
    merged.update(raw)
    dm = dict(DEFAULT_GLOBAL_CONFIG["default_mode"])
    dm.update(raw.get("default_mode") or {})
    merged["default_mode"] = dm
    st = dict(DEFAULT_GLOBAL_CONFIG["stale_after_s"])
    st.update(raw.get("stale_after_s") or {})
    merged["stale_after_s"] = st
    return merged


def list_schedules(conn: sqlite3.Connection) -> list[dict]:
    out = []
    for r in conn.execute("SELECT * FROM schedules ORDER BY id"):
        d = dict(r)
        try:
            d["options"] = json.loads(d.get("options") or "{}")
        except ValueError:
            d["options"] = {}
        d["enabled"] = bool(d["enabled"])
        out.append(d)
    return out


def _source_mode(conn: sqlite3.Connection, source: str, kind: str, board: str | None = None) -> str:
    if source == "kanban" and board:
        row = conn.execute(
            "SELECT mode FROM source_rules WHERE source='kanban' AND kind=?",
            (f"board:{board}",),
        ).fetchone()
        if row:
            return row["mode"]
    row = conn.execute(
        "SELECT mode FROM source_rules WHERE source=? AND kind=?",
        (source, kind),
    ).fetchone()
    if row:
        return row["mode"]
    row = conn.execute(
        "SELECT mode FROM source_rules WHERE source=? AND kind='*'",
        (source,),
    ).fetchone()
    if row:
        return row["mode"]
    return SOURCE_DEFAULTS.get((source, kind), "inbox_only")


def classify_item_outcome(item: dict, job_priority: str = "normal") -> tuple[str, str, str]:
    """Return (kind, severity, channel) for an indexed item row."""
    src = item["source"]
    status = item.get("status") or ""
    attention = bool(item.get("attention"))
    noise = bool(item.get("noise"))
    extra = item.get("extra")
    if isinstance(extra, str):
        try:
            extra = json.loads(extra or "{}")
        except ValueError:
            extra = {}
    extra = extra or {}

    if src == "cron":
        if status == "failed":
            sev = "critical" if job_priority == "high" else "failure"
            return "run_failed", sev, "alerts_failures"
        if noise:
            return "noise", "info", "cron_results"
        if attention:
            return "ok_attention", "attention", "alerts_failures"
        return "ok", "info", "cron_results"

    if src == "scheduler":
        if status == "failing":
            return "job_failing", "critical", "alerts_failures"
        if status == "overdue":
            return "job_overdue", "critical", "alerts_failures"
        if status == "delivery_failed":
            return "delivery_failed", "critical", "alerts_failures"
        if status == "paused":
            return "job_paused", ("attention" if attention else "info"), "alerts_failures"
        return "resolved", "info", "alerts_failures"

    if src == "delegation":
        if status == "resolved":
            return "resolved", "info", "alerts_failures"
        return "delegation_lost", "critical", "alerts_failures"

    if src == "process":
        if status == "resolved":
            return "resolved", "info", "alerts_failures"
        return "process_orphaned", "attention", "alerts_failures"

    if src == "kanban":
        if status in ("blocked", "gave_up", "spawn_failed"):
            return f"kanban_{status}", "attention", "alerts_failures"
        if status == "review_requested":
            return "kanban_review", "info", "cron_results"
        return "kanban_completed", "info", "cron_results"

    if src == "artifact":
        return "artifact", "info", "artifacts_files"

    if src == "note":
        level = str(extra.get("level") or status or "info").lower()
        if level == "error":
            return "note_error", "critical", "alerts_failures"
        if level in ("warning", "attention"):
            return "note_warning", "attention", "alerts_failures"
        return "note_info", "info", "cron_results"

    if src == "delivery":
        cat = str(extra.get("category") or status or "report").lower()
        if cat == "alert" or attention:
            return "delivery_alert", "attention", "alerts_failures"
        if cat == "digest":
            return "delivery_digest", "info", "digests"
        if cat in ("report", "briefing"):
            return "delivery_report", "info", "cron_results"
        return "delivery_item", "info", "cron_results"

    return status or "info", "info", "cron_results"


def _apply_push_content(policy_level: str, title: str, text: str, kind: str, channel: str) -> tuple[str, str]:
    if policy_level == "generic":
        label = "alert" if channel == "alerts_failures" else ("digest" if channel == "digests" else "result")
        return f"Hermes Inbox: 1 new {label}", ""
    if policy_level == "title_only":
        return scrub_text(title, 140), ""
    return scrub_text(title, 140), scrub_text(text, 300)


def _streak_should_push(
    streak: int,
    last_push_at: float | None,
    t_now: float,
    global_cfg: dict,
) -> bool:
    steps = global_cfg.get("streak_steps") or [1, 2, 5, 10, 25]
    repeat_every = int(global_cfg.get("streak_repeat_every") or 50)
    renotify_s = float(global_cfg.get("renotify_after_hours") or 24) * 3600.0
    if streak in steps:
        return True
    if repeat_every > 0 and streak > max(steps) and (streak % repeat_every == 0):
        return True
    if last_push_at is not None and (t_now - last_push_at) >= renotify_s:
        return True
    return False


def _breaks_through_quiet(severity: str, breakthrough: str) -> bool:
    if breakthrough == "none":
        return False
    if breakthrough == "critical":
        return SEVERITY_ORDER.get(severity, 0) >= SEVERITY_ORDER["critical"]
    if breakthrough == "failure":
        return SEVERITY_ORDER.get(severity, 0) >= SEVERITY_ORDER["failure"]
    return False


def _ensure_baseline(conn: sqlite3.Connection, t_now: float) -> float:
    baseline = _get_meta(conn, "notify.baseline")
    if baseline is None:
        max_touch = conn.execute("SELECT COALESCE(MAX(touch_at), 0) FROM items").fetchone()[0]
        baseline = max(float(t_now), float(max_touch or 0.0))
        _set_meta(conn, "notify.baseline", baseline)
        _set_meta(conn, "notify.cursor", baseline)
    return float(baseline)


def _fanout_deliveries(
    conn: sqlite3.Connection,
    event_id: int,
    item_id: int | None,
    severity: str,
    channel: str,
    created_at: float,
    *,
    is_reopened: bool = False,
) -> int:
    """Create pending notification_deliveries for active eligible devices."""
    devices = conn.execute(
        "SELECT * FROM devices WHERE revoked_at IS NULL"
    ).fetchall()
    count = 0
    for dev in devices:
        # Respect device baseline so freshly paired devices don't get historical pushes.
        if item_id is not None and not is_reopened and item_id <= int(dev["baseline_item_id"] or 0):
            continue
        if created_at < float(dev["created_at"] or 0.0) - 1.0:
            continue
        try:
            settings = json.loads(dev["settings"] or "{}")
        except ValueError:
            settings = {}
        if not settings.get("push_enabled", True):
            continue
        channels_off = settings.get("channels_off") or []
        if channel in channels_off:
            continue
        min_sev = settings.get("min_severity") or "info"
        if SEVERITY_ORDER.get(severity, 0) < SEVERITY_ORDER.get(min_sev, 0):
            continue

        has_up = bool(
            dev["push_transport"] == "unifiedpush"
            and dev["push_endpoint"]
            and dev["push_state"] != "gone"
        )
        transport = "unifiedpush" if has_up else "poll"
        cur = conn.execute(
            """INSERT OR IGNORE INTO notification_deliveries
               (event_id, device_id, transport, state, attempts, next_attempt_at)
               VALUES (?, ?, ?, 'pending', 0, ?)""",
            (event_id, dev["id"], transport, created_at),
        )
        if cur.rowcount:
            count += 1
    return count


def _record_event(
    conn: sqlite3.Connection,
    *,
    item_id: int | None,
    touch_at: float,
    profile: str | None,
    job_id: str | None,
    source: str,
    kind: str,
    severity: str,
    klass: str | None,
    mode: str | None,
    channel: str,
    title: str,
    text: str,
    decision: str,
    reason: str,
    trace: list[dict],
    release_at: float | None,
    created_at: float,
    batch_id: int | None = None,
) -> int | None:
    cur = conn.execute(
        """INSERT OR IGNORE INTO notification_events
           (item_id, touch_at, profile, job_id, source, kind, severity, klass, mode,
            channel, title, text, decision, reason, trace, release_at, batch_id, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            item_id,
            touch_at,
            profile,
            job_id,
            source,
            kind,
            severity,
            klass,
            mode,
            channel,
            title,
            text,
            decision,
            reason,
            json.dumps(trace),
            release_at,
            batch_id,
            created_at,
        ),
    )
    return cur.lastrowid if cur.rowcount else None


def evaluate_candidate(
    conn: sqlite3.Connection,
    item: dict,
    *,
    t_now: float | None = None,
    simulate: bool = False,
    pushed_failures_this_pass: set[tuple[str, str]] | None = None,
    streak_override: int | None = None,
    is_reopened: bool = False,
) -> dict[str, Any]:
    """Run one candidate item through the reconciled 8-gate pipeline.

    When simulate=True, writes ZERO rows to notification_events,
    notification_deliveries, or notify_state.
    """
    t_now = now() if t_now is None else t_now
    global_cfg = get_global_config(conn)
    schedules = list_schedules(conn)
    trace: list[dict[str, Any]] = []

    source = item["source"]
    profile = item.get("profile") or "default"
    item_id = item.get("id")
    touch_at = float(item.get("touch_at") if item.get("touch_at") is not None else t_now)
    extra = item.get("extra")
    if isinstance(extra, str):
        try:
            extra = json.loads(extra or "{}")
        except ValueError:
            extra = {}
    extra = extra or {}

    job_id = item.get("group_key") if source in ("cron", "scheduler") else None
    if source == "delivery" and extra.get("job_id"):
        job_id = str(extra["job_id"]).strip() or None

    cat_row = None
    rule_row = None
    policy: dict[str, Any] = {}
    if source in ("cron", "scheduler", "delivery") and job_id:
        cat_row = conn.execute(
            "SELECT * FROM job_catalog WHERE profile=? AND job_id=?",
            (profile, job_id),
        ).fetchone()
        rule_row = conn.execute(
            "SELECT * FROM job_rules WHERE profile=? AND job_id=?",
            (profile, job_id),
        ).fetchone()
        policy = catalog.effective_job_policy(cat_row, rule_row, global_cfg)

    job_priority = policy.get("priority", "normal")
    kind, severity, channel = classify_item_outcome(item, job_priority=job_priority)

    # Resolved incidents never generate a new alert event.
    if kind == "resolved":
        return {
            "decision": "suppressed",
            "reason": "resolved",
            "release_at": None,
            "channel": channel,
            "kind": kind,
            "severity": severity,
            "klass": policy.get("class") or "system",
            "mode": policy.get("mode"),
            "trace": [{"gate": "outcome", "result": "resolved"}],
            "event_id": None,
        }

    # Build display title/text respecting push_content policy.
    push_content = policy.get("push_content") or global_cfg.get("push_content") or "full"
    raw_title = item.get("title") or item.get("group_label") or "Hermes Inbox"
    if source == "cron" and item.get("group_label") and not raw_title.startswith(item["group_label"]):
        if kind == "run_failed":
            streak_disp = streak_override if streak_override is not None else int((cat_row["failure_streak"] if cat_row else 0) or 1)
            raw_title = f"FAILED: {item['group_label']}" + (f" (streak {streak_disp})" if streak_disp >= 2 else "")
        else:
            raw_title = f"{item['group_label']}: {raw_title}"
    raw_text = item.get("summary") or ""
    disp_title, disp_text = _apply_push_content(push_content, raw_title, raw_text, kind, channel)

    klass = policy.get("class") if source == "cron" else "system"
    eff_mode = policy.get("mode") if source == "cron" else None

    def finish(decision: str, reason: str, release_at: float | None = None, *, extra_event_id: int | None = None) -> dict:
        ev_id = extra_event_id
        if not simulate and ev_id is None:
            ev_id = _record_event(
                conn,
                item_id=item_id,
                touch_at=touch_at,
                profile=profile,
                job_id=job_id,
                source=source,
                kind=kind,
                severity=severity,
                klass=klass,
                mode=eff_mode,
                channel=channel,
                title=disp_title,
                text=disp_text,
                decision=decision,
                reason=reason,
                trace=trace,
                release_at=release_at,
                created_at=t_now,
            )
            if ev_id is not None and decision == "push":
                _fanout_deliveries(
                    conn,
                    ev_id,
                    item_id,
                    severity,
                    channel,
                    t_now,
                    is_reopened=is_reopened,
                )
        return {
            "decision": decision,
            "reason": reason,
            "release_at": release_at,
            "channel": channel,
            "kind": kind,
            "severity": severity,
            "klass": klass,
            "mode": eff_mode,
            "title": disp_title,
            "text": disp_text,
            "trace": trace,
            "event_id": ev_id,
        }

    # Global kill-switch.
    if not global_cfg.get("enabled", True):
        trace.append({"gate": "global", "result": "disabled"})
        return finish("suppressed", "disabled")

    # ── Gate 1: Baseline & Stale Guard ────────────────────────────────────
    if not simulate:
        baseline = _ensure_baseline(conn, t_now)
        if touch_at <= baseline and not is_reopened:
            trace.append({"gate": "baseline", "result": "before_baseline"})
            return {
                "decision": "suppressed",
                "reason": "baseline",
                "release_at": None,
                "channel": channel,
                "kind": kind,
                "severity": severity,
                "klass": klass,
                "mode": eff_mode,
                "trace": trace,
                "event_id": None,
            }

    stale_map = global_cfg.get("stale_after_s") or DEFAULT_GLOBAL_CONFIG["stale_after_s"]
    stale_limit = stale_map.get("failure", 43200) if severity in ("failure", "critical") else stale_map.get(severity, 1800)
    age = t_now - touch_at
    if age > stale_limit:
        trace.append({"gate": "stale", "result": f"age={int(age)}s>{stale_limit}s"})
        return finish("suppressed", "stale")
    trace.append({"gate": "baseline_stale", "result": "pass"})

    # ── Gate 2: Mode Gate (+ Recovery check before noise=1 drop) ──────────
    # Check notify_recovery BEFORE dropping noise=1 ('unchanged') when a job recovers
    # from a previously pushed run_failed (never treating unchanged after ok_attention as recovery).
    if not simulate and source == "cron" and job_id and item.get("status") in ("ok", "unchanged"):
        st_row = conn.execute(
            "SELECT * FROM notify_state WHERE profile=? AND job_id=? AND kind='run_failed' AND active=1",
            (profile, job_id),
        ).fetchone()
        if st_row:
            conn.execute(
                "UPDATE notify_state SET active=0, last_streak=0 WHERE profile=? AND job_id=? AND kind='run_failed'",
                (profile, job_id),
            )
            if global_cfg.get("notify_recovery", True) and policy.get("mode") != "quiet":
                rec_title = f"RECOVERED: {item.get('group_label') or job_id}"
                rec_text = "Job succeeded after previous failure."
                r_title, r_text = _apply_push_content(push_content, rec_title, rec_text, "recovered", "alerts_failures")
                rec_id = _record_event(
                    conn,
                    item_id=item_id,
                    touch_at=touch_at,
                    profile=profile,
                    job_id=job_id,
                    source=source,
                    kind="recovered",
                    severity="info",
                    klass=klass,
                    mode=eff_mode,
                    channel="alerts_failures",
                    title=r_title,
                    text=r_text,
                    decision="push",
                    reason="recovered",
                    trace=[{"gate": "recovery", "result": "recovered_from_run_failed"}],
                    release_at=None,
                    created_at=t_now,
                )
                if rec_id is not None:
                    _fanout_deliveries(conn, rec_id, item_id, "info", "alerts_failures", t_now)

    # Deleted jobs (removed_at set in catalog) never push.
    if source == "cron" and cat_row is not None and cat_row["removed_at"] is not None:
        trace.append({"gate": "mode", "result": "removed_job"})
        return finish("suppressed", "removed_job")

    want = "none"
    if source == "cron":
        eff_mode = policy["mode"]
        if kind == "noise":
            raw_status = item.get("status") or ""
            # [SILENT] and empty NEVER push in any mode; skipped/unchanged only push if mode=='all' and exclude_noise==0
            if eff_mode == "all" and not policy.get("exclude_noise", 1) and raw_status in ("skipped", "unchanged"):
                want = "push"
            else:
                trace.append({"gate": "mode", "result": "noise"})
                return finish("suppressed", "noise")
        elif eff_mode == "quiet":
            trace.append({"gate": "mode", "result": "mode=quiet"})
            return finish("suppressed", "mode")
        elif eff_mode == "inbox_only":
            if kind in ("run_failed", "ok_attention") and policy.get("always_push_failures") == 1:
                want = "push"
            else:
                trace.append({"gate": "mode", "result": "mode=inbox_only"})
                return finish("inbox_only", "mode")
        elif eff_mode == "failures":
            if kind in ("run_failed", "ok_attention"):
                want = "push"
            else:
                trace.append({"gate": "mode", "result": "mode=failures_routine_ok"})
                return finish("suppressed", "mode")
        elif eff_mode in ("all", "immediate"):
            want = "push"
        elif eff_mode == "digest":
            if kind in ("run_failed", "ok_attention"):
                apf = policy.get("always_push_failures")
                push_fail = (apf == 1) if apf is not None else bool(global_cfg.get("digest_failures_immediate", True))
                want = "push" if push_fail else "digest"
            else:
                want = "digest"
    elif source == "scheduler":
        job_mode = policy.get("mode") if policy else None
        if job_mode == "quiet":
            eff_mode = "quiet"
            trace.append({"gate": "mode", "result": "job_mode=quiet"})
            return finish("suppressed", "mode")
        if job_mode == "inbox_only" and policy.get("always_push_failures") != 1 and kind != "job_paused":
            eff_mode = "inbox_only"
            trace.append({"gate": "mode", "result": "job_mode=inbox_only"})
            return finish("inbox_only", "mode")
        eff_mode = _source_mode(conn, "scheduler", kind)
        if eff_mode == "quiet":
            trace.append({"gate": "mode", "result": "source_mode=quiet"})
            return finish("suppressed", "mode")
        if eff_mode == "inbox_only":
            trace.append({"gate": "mode", "result": "source_mode=inbox_only"})
            return finish("inbox_only", "mode")
        want = "digest" if eff_mode == "digest" else "push"
    else:
        board = extra.get("board") if source == "kanban" else None
        eff_mode = _source_mode(conn, source, kind, board=board)
        if eff_mode == "quiet":
            trace.append({"gate": "mode", "result": "source_mode=quiet"})
            return finish("suppressed", "mode")
        if eff_mode == "inbox_only":
            trace.append({"gate": "mode", "result": "source_mode=inbox_only"})
            return finish("inbox_only", "mode")
        want = "digest" if eff_mode == "digest" else "push"

    trace.append({"gate": "mode", "result": f"want={want}"})

    # ── Gate 3: Item Snooze Gate ──────────────────────────────────────────
    snoozed_until = item.get("snoozed_until")
    if snoozed_until is not None and float(snoozed_until) > t_now:
        trace.append({"gate": "snooze", "result": f"until={snoozed_until}"})
        return finish("suppressed", "snoozed")
    trace.append({"gate": "snooze", "result": "pass"})

    # ── Gate 4: Job & Global Mute Gate ────────────────────────────────────
    mute_all = _get_meta(conn, "notify.mute_all_until")
    if mute_all is not None and float(mute_all) > t_now:
        trace.append({"gate": "mute", "result": "global_muted"})
        return finish("suppressed", "muted")
    job_mute = policy.get("mute_until")
    if job_mute is not None and float(job_mute) > t_now:
        trace.append({"gate": "mute", "result": "job_muted"})
        return finish("suppressed", "muted")
    trace.append({"gate": "mute", "result": "pass"})

    # ── Gate 5: Streak Deduplication & Failure-#2 Coalescing ──────────────
    if kind == "job_failing" and job_id and pushed_failures_this_pass is not None:
        if (profile, job_id) in pushed_failures_this_pass:
            trace.append({"gate": "streak", "result": "coalesced_with_run_failed"})
            return finish("suppressed", "coalesced_failure")

    # Coalesce duplicate notifications emitted for the same cron run (delivery_* + cron ok_attention/run_failed).
    _alert_dedup_window_s = 180.0
    if kind == "ok_attention" and job_id:
        dup = conn.execute(
            """SELECT id, kind FROM notification_events
               WHERE profile=? AND job_id=? AND source='delivery'
                 AND kind IN ('delivery_alert', 'delivery_report', 'delivery_digest', 'delivery_item')
                 AND decision='push' AND created_at >= ?
               LIMIT 1""",
            (profile, job_id, t_now - _alert_dedup_window_s),
        ).fetchone()
        if dup:
            trace.append({"gate": "streak", "result": f"coalesced_with_{dup['kind']}"})
            reason = "coalesced_delivery_alert" if dup["kind"] == "delivery_alert" else "coalesced_delivery"
            return finish("suppressed", reason)

    if kind in ("delivery_alert", "delivery_report", "delivery_digest", "delivery_item") and job_id:
        dup = conn.execute(
            """SELECT id FROM notification_events
               WHERE profile=? AND job_id=? AND source='cron' AND kind IN ('ok_attention', 'run_failed')
                 AND decision='push' AND created_at >= ?
               LIMIT 1""",
            (profile, job_id, t_now - _alert_dedup_window_s),
        ).fetchone()
        if dup:
            trace.append({"gate": "streak", "result": "coalesced_with_cron_alert"})
            return finish("suppressed", "coalesced_cron_alert")

    if kind in ("run_failed", "job_failing") and job_id:
        collapse = bool(policy.get("collapse_repeat_alerts", 1))
        st_row = conn.execute(
            "SELECT * FROM notify_state WHERE profile=? AND job_id=? AND kind='run_failed'",
            (profile, job_id),
        ).fetchone()
        prev_streak = int(st_row["last_streak"]) if (st_row and st_row["active"]) else 0
        last_push_at = float(st_row["last_push_at"]) if (st_row and st_row["last_push_at"] is not None) else None
        if streak_override is not None:
            cur_streak = int(streak_override)
        elif cat_row is not None and int(cat_row["failure_streak"] or 0) > 0:
            cur_streak = max(int(cat_row["failure_streak"]), prev_streak + 1 if kind == "run_failed" else int(cat_row["failure_streak"]))
        else:
            cur_streak = prev_streak + 1

        if collapse and not _streak_should_push(cur_streak, last_push_at, t_now, global_cfg):
            if not simulate:
                conn.execute(
                    """INSERT INTO notify_state(profile, job_id, kind, last_streak, last_push_at, active)
                       VALUES (?, ?, 'run_failed', ?, ?, 1)
                       ON CONFLICT(profile, job_id, kind) DO UPDATE SET
                           last_streak=excluded.last_streak, active=1""",
                    (profile, job_id, cur_streak, last_push_at),
                )
            trace.append({"gate": "streak", "result": f"suppressed_streak={cur_streak}"})
            return finish("suppressed", "streak")

        if not simulate:
            conn.execute(
                """INSERT INTO notify_state(profile, job_id, kind, last_streak, last_push_at, active)
                   VALUES (?, ?, 'run_failed', ?, ?, 1)
                   ON CONFLICT(profile, job_id, kind) DO UPDATE SET
                       last_streak=excluded.last_streak,
                       last_push_at=excluded.last_push_at,
                       active=1""",
                (profile, job_id, cur_streak, t_now),
            )
        if pushed_failures_this_pass is not None and kind == "run_failed":
            pushed_failures_this_pass.add((profile, job_id))
        if kind == "run_failed":
            dup = conn.execute(
                """SELECT id FROM notification_events
                   WHERE profile=? AND job_id=? AND source='delivery' AND kind='delivery_alert'
                     AND decision='push' AND created_at >= ?
                   LIMIT 1""",
                (profile, job_id, t_now - _alert_dedup_window_s),
            ).fetchone()
            if dup:
                trace.append({"gate": "streak", "result": "coalesced_with_delivery_alert"})
                return finish("suppressed", "coalesced_delivery_alert")
        trace.append({"gate": "streak", "result": f"pass_streak={cur_streak}"})
    else:
        trace.append({"gate": "streak", "result": "pass"})

    # ── Gate 6: Digest Gate (BEFORE Quiet Hours) ──────────────────────────
    if want == "digest":
        rel, _sched = windows.next_digest_release(schedules, t_now, slot_id=policy.get("digest_slot_id"))
        trace.append({"gate": "digest", "result": f"held_until={rel}"})
        return finish("held_digest", "digest", release_at=rel)
    trace.append({"gate": "digest", "result": "pass"})

    # ── Gate 7: Quiet Hours / Manual DND Gate ─────────────────────────────
    dnd = _get_meta(conn, "notify.dnd") or {"until": None, "hard": False}
    dnd_until = dnd.get("until")
    dnd_active = dnd_until is not None and float(dnd_until) > t_now
    quiet_active, quiet_rel, _qsched = windows.active_quiet_release(schedules, t_now)
    breakthrough = global_cfg.get("quiet_breakthrough") or "critical"

    if dnd_active:
        if dnd.get("hard"):
            trace.append({"gate": "quiet_hours", "result": "dnd_hard"})
            return finish("held_quiet", "dnd_hard", release_at=float(dnd_until))
        if not _breaks_through_quiet(severity, breakthrough):
            trace.append({"gate": "quiet_hours", "result": "dnd_soft"})
            return finish("held_quiet", "dnd", release_at=float(dnd_until))
        trace.append({"gate": "quiet_hours", "result": f"dnd_breakthrough={severity}"})
    elif quiet_active:
        if not _breaks_through_quiet(severity, breakthrough):
            trace.append({"gate": "quiet_hours", "result": f"held_until={quiet_rel}"})
            return finish("held_quiet", "quiet_hours", release_at=quiet_rel)
        trace.append({"gate": "quiet_hours", "result": f"breakthrough={severity}"})
    else:
        trace.append({"gate": "quiet_hours", "result": "pass"})

    # ── Gate 8: Rate Limit & Fan-Out ──────────────────────────────────────
    if severity != "critical":
        limit = int(global_cfg.get("rate_limit_per_hour") or 12)
        sent_1h = conn.execute(
            """SELECT COUNT(*) FROM notification_events
               WHERE decision='push' AND severity != 'critical' AND created_at >= ?""",
            (t_now - 3600.0,),
        ).fetchone()[0]
        if sent_1h >= limit:
            next_min = math.ceil(t_now / 60.0) * 60.0
            trace.append({"gate": "rate_limit", "result": f"exceeded={sent_1h}/{limit}"})
            return finish("held_quiet", "rate_limit", release_at=next_min)
    trace.append({"gate": "rate_limit", "result": "pass"})

    return finish("push", f"mode={eff_mode}")


def expire_resolved_held(conn: sqlite3.Connection, item_ids: list[int], reason: str = "resolved_before_delivery") -> int:
    """Expire any unsent held_quiet / held_digest events for resolved incidents."""
    if not item_ids:
        return 0
    placeholders = ",".join("?" for _ in item_ids)
    cur = conn.execute(
        f"""UPDATE notification_events
            SET decision='expired', reason=?, release_at=NULL
            WHERE item_id IN ({placeholders})
              AND decision IN ('held_quiet', 'held_digest')
              AND batch_id IS NULL""",
        (reason, *item_ids),
    )
    return cur.rowcount


def evaluate_pending(
    conn: sqlite3.Connection,
    *,
    t_now: float | None = None,
    reopened_ids: set[int] | None = None,
    resolved_ids: list[int] | None = None,
) -> dict[str, int]:
    """Evaluate all items with touch_at > notify.cursor, plus catch-up coalescing."""
    t_now = now() if t_now is None else t_now
    baseline = _ensure_baseline(conn, t_now)
    cursor = float(_get_meta(conn, "notify.cursor", baseline))
    reopened_ids = reopened_ids or set()

    expired = expire_resolved_held(conn, resolved_ids or [])
    rows = conn.execute(
        "SELECT * FROM items WHERE touch_at > ? ORDER BY touch_at ASC, id ASC",
        (cursor,),
    ).fetchall()

    # Also evaluate scheduler incidents that were resolved (for notify_state recovery).
    for rid in (resolved_ids or []):
        rrow = conn.execute("SELECT profile, group_key, group_label, source FROM items WHERE id=?", (rid,)).fetchone()
        if rrow and rrow["source"] == "scheduler":
            st = conn.execute(
                "SELECT * FROM notify_state WHERE profile=? AND job_id=? AND kind='run_failed' AND active=1",
                (rrow["profile"], rrow["group_key"]),
            ).fetchone()
            if st:
                conn.execute(
                    "UPDATE notify_state SET active=0, last_streak=0 WHERE profile=? AND job_id=? AND kind='run_failed'",
                    (rrow["profile"], rrow["group_key"]),
                )

    if not rows:
        return {"evaluated": 0, "pushed": 0, "held": 0, "suppressed": 0, "expired": expired}

    global_cfg = get_global_config(conn)
    coalesce_over = int(global_cfg.get("catchup_coalesce_over") or 5)

    pushed_failures: set[tuple[str, str]] = set()
    # Evaluate cron items before scheduler incidents in the same tick so Failure #2 coalesces cleanly.
    ordered = sorted(rows, key=lambda r: (0 if r["source"] == "cron" else 1, r["touch_at"], r["id"]))

    pushed_events: list[dict] = []
    stats = {"evaluated": 0, "pushed": 0, "held": 0, "suppressed": 0, "expired": expired}
    max_touch = cursor

    for r in ordered:
        item = dict(r)
        max_touch = max(max_touch, float(item["touch_at"]))
        res = evaluate_candidate(
            conn,
            item,
            t_now=t_now,
            simulate=False,
            pushed_failures_this_pass=pushed_failures,
            is_reopened=(item["id"] in reopened_ids),
        )
        stats["evaluated"] += 1
        dec = res["decision"]
        if dec == "push":
            stats["pushed"] += 1
            if res.get("event_id") is not None:
                pushed_events.append({**res, "item_id": item["id"]})
        elif dec in ("held_quiet", "held_digest"):
            stats["held"] += 1
        else:
            stats["suppressed"] += 1

    # Catch-up coalescing: if > catchup_coalesce_over immediate pushes fired in one pass,
    # replace their pending deliveries with ONE summary event.
    if len(pushed_events) > coalesce_over:
        ev_ids = [e["event_id"] for e in pushed_events]
        fail_n = sum(1 for e in pushed_events if e["severity"] in ("failure", "critical"))
        res_n = len(pushed_events) - fail_n
        parts = []
        if res_n:
            parts.append(f"{res_n} result{'s' if res_n != 1 else ''}")
        if fail_n:
            parts.append(f"{fail_n} failure{'s' if fail_n != 1 else ''}")
        summary_title = f"While away: {', '.join(parts)}"
        summary_text = "; ".join(e["title"] for e in pushed_events[:4])
        sev = "failure" if fail_n else "info"
        ch = "alerts_failures" if fail_n else "digests"
        sum_id = _record_event(
            conn,
            item_id=None,
            touch_at=t_now,
            profile="default",
            job_id=None,
            source="system",
            kind="summary",
            severity=sev,
            klass="system",
            mode="coalesced",
            channel=ch,
            title=scrub_text(summary_title, 140),
            text=scrub_text(summary_text, 300),
            decision="push",
            reason="catchup_coalesced",
            trace=[{"gate": "catchup", "result": f"coalesced={len(pushed_events)}"}],
            release_at=None,
            created_at=t_now,
        )
        if sum_id is not None:
            ph = ",".join("?" for _ in ev_ids)
            conn.execute(
                f"UPDATE notification_events SET decision='suppressed', reason='catchup_coalesced', batch_id=? WHERE id IN ({ph})",
                (sum_id, *ev_ids),
            )
            conn.execute(f"DELETE FROM notification_deliveries WHERE event_id IN ({ph})", ev_ids)
            _fanout_deliveries(conn, sum_id, None, sev, ch, t_now)
            stats["pushed"] = 1

    _set_meta(conn, "notify.cursor", max_touch)
    return stats


def _live_unhandled_members(conn: sqlite3.Connection, events: list[sqlite3.Row], t_now: float) -> list[sqlite3.Row]:
    """Filter held events to items that are still unread, unarchived, unsnoozed, and unresolved."""
    kept: list[sqlite3.Row] = []
    for ev in events:
        iid = ev["item_id"]
        if iid is None:
            kept.append(ev)
            continue
        row = conn.execute(
            "SELECT read, archived, snoozed_until, status FROM items WHERE id=?",
            (iid,),
        ).fetchone()
        if not row:
            continue
        if row["read"] or row["archived"] or row["status"] == "resolved":
            continue
        if row["snoozed_until"] is not None and float(row["snoozed_until"]) > t_now:
            continue
        kept.append(ev)
    return kept


def flush_quiet_held(conn: sqlite3.Connection, *, t_now: float | None = None) -> int:
    """Release due held_quiet events respecting flush policy (bundle | individual | silent)."""
    t_now = now() if t_now is None else t_now
    schedules = list_schedules(conn)

    # Don't flush while manual DND or quiet hours is still active.
    dnd = _get_meta(conn, "notify.dnd") or {"until": None, "hard": False}
    if dnd.get("until") is not None and float(dnd["until"]) > t_now:
        return 0
    quiet_active, _, _ = windows.active_quiet_release(schedules, t_now)
    if quiet_active:
        return 0

    due = conn.execute(
        """SELECT * FROM notification_events
           WHERE decision='held_quiet' AND batch_id IS NULL
             AND release_at IS NOT NULL AND release_at <= ?
           ORDER BY created_at ASC""",
        (t_now,),
    ).fetchall()
    if not due:
        return 0

    # Determine flush policy from first enabled quiet schedule (default 'bundle').
    flush_policy = "bundle"
    for s in schedules:
        if s.get("type") == "quiet" and s.get("enabled"):
            flush_policy = (s.get("options") or {}).get("flush") or "bundle"
            break

    live = _live_unhandled_members(conn, due, t_now)
    live_ids = {r["id"] for r in live}
    dropped_ids = [r["id"] for r in due if r["id"] not in live_ids]
    if dropped_ids:
        ph = ",".join("?" for _ in dropped_ids)
        conn.execute(
            f"UPDATE notification_events SET decision='expired', reason='handled_before_release', release_at=NULL WHERE id IN ({ph})",
            dropped_ids,
        )

    if not live:
        return 0

    if flush_policy == "silent":
        ph = ",".join("?" for _ in live)
        conn.execute(
            f"UPDATE notification_events SET decision='inbox_only', reason='quiet_flush_silent', release_at=NULL WHERE id IN ({ph})",
            [r["id"] for r in live],
        )
        return 0

    if flush_policy == "individual":
        emitted = 0
        for r in live:
            conn.execute(
                "UPDATE notification_events SET decision='push', reason='quiet_released', release_at=NULL WHERE id=?",
                (r["id"],),
            )
            _fanout_deliveries(conn, r["id"], r["item_id"], r["severity"], r["channel"], t_now)
            emitted += 1
        return emitted

    # Default 'bundle': emit one summary event referencing all live held items.
    fail_n = sum(1 for r in live if r["severity"] in ("failure", "critical"))
    res_n = len(live) - fail_n
    parts = []
    if res_n:
        parts.append(f"{res_n} result{'s' if res_n != 1 else ''}")
    if fail_n:
        parts.append(f"{fail_n} failure{'s' if fail_n != 1 else ''}")
    title = f"Overnight: {', '.join(parts)}"
    text = "; ".join(r["title"] for r in live[:4])
    sev = "failure" if fail_n else "info"
    sum_id = _record_event(
        conn,
        item_id=None,
        touch_at=t_now,
        profile="default",
        job_id=None,
        source="system",
        kind="summary",
        severity=sev,
        klass="system",
        mode="bundle",
        channel="digests",
        title=scrub_text(title, 140),
        text=scrub_text(text, 300),
        decision="push",
        reason="quiet_bundle",
        trace=[{"gate": "quiet_flush", "result": f"bundled={len(live)}"}],
        release_at=None,
        created_at=t_now,
    )
    if sum_id is None:
        return 0
    ph = ",".join("?" for _ in live)
    conn.execute(
        f"UPDATE notification_events SET decision='expired', reason='bundled_in_summary', batch_id=?, release_at=NULL WHERE id IN ({ph})",
        (sum_id, *[r["id"] for r in live]),
    )
    _fanout_deliveries(conn, sum_id, None, sev, "digests", t_now)
    return 1


def flush_digest_now(
    conn: sqlite3.Connection,
    *,
    t_now: float | None = None,
    sched: dict | None = None,
    slot_key: str | None = None,
    manual: bool = False,
) -> int:
    """Bundle currently held_digest events into one digest push (or hold in quiet hours if scheduled inside quiet)."""
    t_now = now() if t_now is None else t_now
    held = conn.execute(
        """SELECT * FROM notification_events
           WHERE decision='held_digest' AND batch_id IS NULL
           ORDER BY created_at ASC"""
    ).fetchall()

    live = _live_unhandled_members(conn, held, t_now)
    live_ids = {r["id"] for r in live}
    dropped_ids = [r["id"] for r in held if r["id"] not in live_ids]
    if dropped_ids:
        ph = ",".join("?" for _ in dropped_ids)
        conn.execute(
            f"UPDATE notification_events SET decision='expired', reason='handled_before_digest', release_at=NULL WHERE id IN ({ph})",
            dropped_ids,
        )

    skip_empty = True
    if sched is not None:
        skip_empty = bool((sched.get("options") or {}).get("skip_empty", True))
        if slot_key:
            conn.execute("UPDATE schedules SET last_fired_slot=? WHERE id=?", (slot_key, sched["id"]))

    if not live and skip_empty:
        return 0

    label = (sched.get("name") if sched else None) or "Digest"
    if not live:
        title = f"Hermes {label} · No new updates"
        text = ""
    else:
        title = f"Hermes {label} · {len(live)} update{'s' if len(live) != 1 else ''}"
        text = "; ".join(r["title"] for r in live[:4])

    # If a scheduled (non-manual) digest slot falls inside active Quiet Hours, hold the digest itself
    # until Quiet Hours end so a 06:00 digest never wakes the user during 22:30-07:30 Quiet Hours.
    decision = "push"
    reason = "digest_manual_flush" if manual else "digest_slot"
    release_at = None
    if not manual:
        schedules = list_schedules(conn)
        dnd = _get_meta(conn, "notify.dnd") or {"until": None, "hard": False}
        dnd_until = dnd.get("until")
        if dnd_until is not None and float(dnd_until) > t_now:
            decision = "held_quiet"
            reason = "dnd_hard" if dnd.get("hard") else "dnd"
            release_at = float(dnd_until)
        else:
            q_active, q_rel, _ = windows.active_quiet_release(schedules, t_now)
            if q_active:
                decision = "held_quiet"
                reason = "quiet_hours"
                release_at = q_rel

    ev_id = _record_event(
        conn,
        item_id=None,
        touch_at=t_now,
        profile="default",
        job_id=None,
        source="system",
        kind="digest",
        severity="info",
        klass="system",
        mode="digest",
        channel="digests",
        title=scrub_text(title, 140),
        text=scrub_text(text, 300),
        decision=decision,
        reason=reason,
        trace=[{"gate": "digest_flush", "result": f"members={len(live)},manual={manual}"}],
        release_at=release_at,
        created_at=t_now,
    )
    if ev_id is None:
        return 0

    if live:
        ph = ",".join("?" for _ in live)
        conn.execute(
            f"UPDATE notification_events SET decision='expired', reason='bundled_in_digest', batch_id=?, release_at=NULL WHERE id IN ({ph})",
            (ev_id, *[r["id"] for r in live]),
        )
    if decision == "push":
        _fanout_deliveries(conn, ev_id, None, "info", "digests", t_now)
    return len(live) if live else 1


def flush_due_digests(conn: sqlite3.Connection, *, t_now: float | None = None) -> int:
    """Check all enabled digest slots and flush any slot due at *t_now*."""
    t_now = now() if t_now is None else t_now
    total = 0
    for sched in list_schedules(conn):
        if sched.get("type") != "digest" or not sched.get("enabled"):
            continue
        skey = windows.due_digest_slot(sched, t_now)
        if skey is not None:
            total += flush_digest_now(conn, t_now=t_now, sched=sched, slot_key=skey, manual=False)
    return total


def check_snooze_returns(conn: sqlite3.Connection, *, t_now: float | None = None) -> int:
    """Emit one snooze_return alert per expired snoozed item that is still unread & unarchived.

    Idempotent via UNIQUE(item_id, touch_at, kind) keyed with touch_at = snoozed_until,
    so re-snoozing an item to a later timestamp can return again cleanly.
    """
    t_now = now() if t_now is None else t_now
    global_cfg = get_global_config(conn)
    if not global_cfg.get("enabled", True) or not global_cfg.get("snooze_return_push", True):
        return 0

    rows = conn.execute(
        """SELECT * FROM items
           WHERE snoozed_until IS NOT NULL AND snoozed_until <= ?
             AND read = 0 AND archived = 0""",
        (t_now,),
    ).fetchall()
    emitted = 0
    for r in rows:
        snooze_ts = float(r["snoozed_until"])
        ev_id = _record_event(
            conn,
            item_id=r["id"],
            touch_at=snooze_ts,
            profile=r["profile"],
            job_id=r["group_key"] if r["source"] in ("cron", "scheduler") else None,
            source=r["source"],
            kind="snooze_return",
            severity="info",
            klass="system",
            mode="snooze_return",
            channel="cron_results",
            title=scrub_text(f"Snooze ended: {r['title']}", 140),
            text=scrub_text(r["summary"] or "", 300),
            decision="push",
            reason="snooze_return",
            trace=[{"gate": "snooze", "result": f"expired_at={snooze_ts}"}],
            release_at=None,
            created_at=t_now,
        )
        if ev_id is not None:
            _fanout_deliveries(conn, ev_id, r["id"], "info", "cron_results", t_now, is_reopened=True)
            emitted += 1
        # Clear snoozed_until once handled so it doesn't keep scanning forever.
        conn.execute("UPDATE items SET snoozed_until=NULL WHERE id=?", (r["id"],))
    return emitted


def simulate_event(
    conn: sqlite3.Connection,
    *,
    profile: str,
    job_id: str,
    outcome: str,
    at: float | None = None,
    streak: int | None = None,
) -> dict[str, Any]:
    """Dry-run oracle for POST /api/rules/simulate; writes zero DB rows."""
    t_now = now() if at is None else float(at)
    cat = conn.execute(
        "SELECT * FROM job_catalog WHERE profile=? AND job_id=?",
        (profile, job_id),
    ).fetchone()
    name = cat["name"] if cat else job_id

    if outcome in ("job_failing", "job_overdue", "delivery_failed", "job_paused"):
        status_map = {
            "job_failing": "failing",
            "job_overdue": "overdue",
            "delivery_failed": "delivery_failed",
            "job_paused": "paused",
        }
        fake_item = {
            "id": None,
            "source": "scheduler",
            "profile": profile,
            "group_key": job_id,
            "group_label": name,
            "title": f"Simulated {outcome}",
            "summary": "",
            "status": status_map[outcome],
            "attention": 1,
            "noise": 0,
            "touch_at": t_now,
            "snoozed_until": None,
            "extra": {},
        }
    else:
        status = "failed" if outcome == "failed" else ("unchanged" if outcome == "noise" else "ok")
        fake_item = {
            "id": None,
            "source": "cron",
            "profile": profile,
            "group_key": job_id,
            "group_label": name,
            "title": f"Simulated {outcome}",
            "summary": "",
            "status": status,
            "attention": 1 if outcome in ("failed", "ok_attention") else 0,
            "noise": 1 if outcome == "noise" else 0,
            "touch_at": t_now,
            "snoozed_until": None,
            "extra": {},
        }

    return evaluate_candidate(
        conn,
        fake_item,
        t_now=t_now,
        simulate=True,
        streak_override=streak,
    )

"""Query-time lane classification ('results' vs 'activity') for dual-lane UX.

Existing views (inbox, unread, attention, starred, snoozed, archive, all) remain
100% untouched. New additive views 'results' and 'activity' evaluate against
job_catalog + job_rules + global default modes dynamically at query time.
"""
from __future__ import annotations

import json
import sqlite3

from . import DEFAULT_GLOBAL_CONFIG


def _load_global_defaults(conn: sqlite3.Connection | None) -> tuple[str, str]:
    default_silent = DEFAULT_GLOBAL_CONFIG["default_mode"]["silent"]
    default_explicit = DEFAULT_GLOBAL_CONFIG["default_mode"]["explicit"]
    if conn is None:
        return default_silent, default_explicit
    try:
        row = conn.execute("SELECT v FROM meta WHERE k='notify.global'").fetchone()
        if row:
            cfg = json.loads(row[0])
            dm = cfg.get("default_mode") or {}
            default_silent = dm.get("silent") or default_silent
            default_explicit = dm.get("explicit") or default_explicit
    except (sqlite3.Error, ValueError, TypeError):
        pass
    return default_silent, default_explicit


def lane_expr_sql(conn: sqlite3.Connection | None = None, alias: str = "items") -> str:
    """Return a SQL CASE expression yielding 'results' or 'activity' for an item row.

    Matches the reconciled Class A / Class B / System Source lane rules:
    - noise=1 (skipped, [SILENT], empty, unchanged) -> 'activity'
      (unless Class A mode='all' with exclude_noise=0 and status in ('skipped', 'unchanged'))
    - process -> 'activity' (unless promoted via source_rules to 'immediate'/'digest')
    - scheduler -> 'activity' if job's effective mode is 'quiet' or status='resolved', else 'results'
    - delegation / kanban / artifact / note -> 'results' (unless resolved/quiet)
    - cron -> effective mode & attention/failed determine 'results' vs 'activity':
        * mode = 'quiet': always 'activity'
        * mode = 'failures': 'results' iff attention=1 or status='failed', else 'activity'
        * mode in ('all', 'immediate', 'digest', 'inbox_only'): 'results'
    """
    default_silent, default_explicit = _load_global_defaults(conn)
    # Safe SQL literal escaping (constrained to known valid mode strings).
    if default_silent not in ("quiet", "failures", "all"):
        default_silent = "failures"
    if default_explicit not in ("immediate", "digest", "failures", "inbox_only", "quiet"):
        default_explicit = "immediate"

    eff_class = (
        f"COALESCE("
        f"(SELECT jr.class_override FROM job_rules jr WHERE jr.profile={alias}.profile AND jr.job_id={alias}.group_key), "
        f"(SELECT jc.inferred_class FROM job_catalog jc WHERE jc.profile={alias}.profile AND jc.job_id={alias}.group_key), "
        f"'silent')"
    )
    eff_mode = (
        f"COALESCE("
        f"(SELECT jr.mode FROM job_rules jr WHERE jr.profile={alias}.profile AND jr.job_id={alias}.group_key), "
        f"(SELECT CASE WHEN jc.class_reason IN ('ops_pack_demoted', 'deliver_hermes_inbox') AND jc.suggested_mode IS NOT NULL "
        f"AND (SELECT jr2.class_override FROM job_rules jr2 WHERE jr2.profile={alias}.profile AND jr2.job_id={alias}.group_key) IS NULL "
        f"THEN jc.suggested_mode ELSE NULL END "
        f"FROM job_catalog jc WHERE jc.profile={alias}.profile AND jc.job_id={alias}.group_key), "
        f"CASE WHEN ({eff_class}) = 'explicit' THEN '{default_explicit}' ELSE '{default_silent}' END)"
    )
    exclude_noise = (
        f"COALESCE("
        f"(SELECT jr.exclude_noise FROM job_rules jr WHERE jr.profile={alias}.profile AND jr.job_id={alias}.group_key), "
        f"1)"
    )
    process_mode = (
        f"COALESCE("
        f"(SELECT sr.mode FROM source_rules sr WHERE sr.source='process' AND sr.kind='process_orphaned'), "
        f"(SELECT sr.mode FROM source_rules sr WHERE sr.source='process' AND sr.kind='*'), "
        f"'inbox_only')"
    )

    return f"""(CASE
        WHEN {alias}.source = 'process' THEN
            CASE WHEN {alias}.status = 'resolved' THEN 'activity'
                 WHEN ({process_mode}) IN ('immediate', 'digest') THEN 'results'
                 ELSE 'activity' END
        WHEN {alias}.source = 'scheduler' THEN
            CASE WHEN {alias}.status = 'resolved' THEN 'activity'
                 WHEN ({eff_mode}) = 'quiet' THEN 'activity'
                 ELSE 'results' END
        WHEN {alias}.source IN ('delegation', 'kanban', 'artifact', 'note', 'delivery') THEN
            CASE WHEN {alias}.status = 'resolved' THEN 'activity'
                 WHEN {alias}.noise = 1 THEN 'activity'
                 ELSE 'results' END
        WHEN {alias}.source = 'cron' THEN
            CASE
                WHEN {alias}.noise = 1 THEN
                    CASE WHEN ({eff_mode}) = 'all' AND ({exclude_noise}) = 0
                              AND {alias}.status IN ('skipped', 'unchanged')
                         THEN 'results'
                         ELSE 'activity' END
                WHEN ({eff_mode}) = 'quiet' THEN 'activity'
                WHEN ({eff_mode}) = 'failures' THEN
                    CASE WHEN {alias}.attention = 1 OR {alias}.status = 'failed'
                         THEN 'results'
                         ELSE 'activity' END
                ELSE 'results'
            END
        ELSE 'results'
    END)"""


def item_lane(conn: sqlite3.Connection, item_id: int) -> str:
    """Compute the current lane ('results' | 'activity') for a single item."""
    expr = lane_expr_sql(conn)
    row = conn.execute(f"SELECT {expr} FROM items WHERE id=?", (item_id,)).fetchone()
    return row[0] if row else "results"

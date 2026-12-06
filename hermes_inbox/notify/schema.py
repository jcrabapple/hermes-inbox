"""Additive SQLite schema and migrations for hermes_inbox.notify (v2.7.0).

All policy, catalog, schedule, device, and delivery audit tables live solely in
inbox.db; ~/.hermes remains strictly read-only. No FOREIGN KEY constraints are
declared (connect() does not enable PRAGMA foreign_keys); retention.prune()
performs explicit cleanup.
"""
from __future__ import annotations

import json
import sqlite3
import time

from . import DEFAULT_GLOBAL_CONFIG

NOTIFY_SCHEMA = """
-- Monotonic sequence counter for /api/sync so retention.prune() can never regress rev.
CREATE TABLE IF NOT EXISTS sync_seq (
    id  INTEGER PRIMARY KEY CHECK (id = 1),
    val INTEGER NOT NULL DEFAULT 0
);
INSERT OR IGNORE INTO sync_seq(id, val) VALUES (1, 0);

-- Rebuilt every index pass from read-only jobs.json + optional ops-pack/herald hints.
CREATE TABLE IF NOT EXISTS job_catalog (
    profile             TEXT NOT NULL,
    job_id              TEXT NOT NULL,
    name                TEXT NOT NULL,
    deliver             TEXT,                       -- flattened, comma-joined tokens ('local' when empty)
    failure_deliver     TEXT,                       -- NULL = absent/empty (failures follow deliver)
    failure_lane        TEXT NOT NULL,              -- 'external' | 'local' | 'none'
    also_delivers_to    TEXT NOT NULL DEFAULT '[]', -- JSON list of redacted channel kinds: ["matrix"], ...
    delivers_to_inbox   INTEGER NOT NULL DEFAULT 0, -- 1 when Hermes core native 'inbox' token present
    also_pushed_by_herald INTEGER NOT NULL DEFAULT 0,
    no_agent            INTEGER NOT NULL DEFAULT 0,
    has_script          INTEGER NOT NULL DEFAULT 0,
    script_name         TEXT,
    model               TEXT,
    provider            TEXT,
    enabled             INTEGER NOT NULL DEFAULT 1,
    state               TEXT,                       -- scheduled | paused | disabled | ...
    paused_at           TEXT,
    paused_reason       TEXT,
    schedule_kind       TEXT,                       -- cron | interval | once
    schedule_display    TEXT,
    interval_minutes    INTEGER,
    tz                  TEXT,
    next_run_at         TEXT,
    last_run_at         TEXT,
    failure_streak      INTEGER NOT NULL DEFAULT 0,
    last_status         TEXT,
    last_error          TEXT,
    last_delivery_error TEXT,
    has_delivery_err    INTEGER NOT NULL DEFAULT 0,
    inferred_class      TEXT NOT NULL CHECK (inferred_class IN ('explicit', 'silent')),
    class_reason        TEXT NOT NULL,
    class_confidence    TEXT NOT NULL CHECK (class_confidence IN ('high', 'medium', 'low')),
    suggested_mode      TEXT,
    first_seen          REAL NOT NULL,
    last_seen           REAL NOT NULL,
    removed_at          REAL,
    PRIMARY KEY (profile, job_id)
);

-- User-owned per-job rules (never overwritten by indexer).
CREATE TABLE IF NOT EXISTS job_rules (
    profile                 TEXT NOT NULL,
    job_id                  TEXT NOT NULL,
    class_override          TEXT CHECK (class_override IN ('explicit', 'silent')),
    mode                    TEXT CHECK (mode IN ('quiet', 'failures', 'all', 'immediate', 'digest', 'inbox_only')),
    priority                TEXT NOT NULL DEFAULT 'normal' CHECK (priority IN ('normal', 'high')),
    mute_until              REAL,
    push_content            TEXT CHECK (push_content IN ('full', 'title_only', 'generic')),
    digest_slot_id          INTEGER,
    always_push_failures    INTEGER,                -- NULL = inherit, 1 = always push failures, 0 = do not
    collapse_repeat_alerts  INTEGER NOT NULL DEFAULT 1,
    exclude_noise           INTEGER NOT NULL DEFAULT 1,
    updated_at              REAL NOT NULL,
    PRIMARY KEY (profile, job_id)
);

-- Per (source, kind) overrides for system sources (also supports kanban 'board:<slug>').
CREATE TABLE IF NOT EXISTS source_rules (
    source     TEXT NOT NULL,
    kind       TEXT NOT NULL DEFAULT '*',
    mode       TEXT NOT NULL CHECK (mode IN ('immediate', 'digest', 'inbox_only', 'quiet')),
    updated_at REAL NOT NULL,
    PRIMARY KEY (source, kind)
);

-- Quiet windows and digest slots.
CREATE TABLE IF NOT EXISTS schedules (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    type       TEXT NOT NULL CHECK (type IN ('quiet', 'digest')),
    name       TEXT NOT NULL,
    enabled    INTEGER NOT NULL DEFAULT 1,
    tz         TEXT NOT NULL,
    days       INTEGER NOT NULL DEFAULT 127,        -- bit0=Mon .. bit6=Sun
    start_min  INTEGER NOT NULL CHECK (start_min BETWEEN 0 AND 1439),
    end_min    INTEGER CHECK (end_min BETWEEN 0 AND 1439),
    options    TEXT NOT NULL DEFAULT '{}',
    last_fired_slot TEXT,
    updated_at REAL NOT NULL
);

-- Paired devices (scoped per-device revocable credentials + push registration).
CREATE TABLE IF NOT EXISTS devices (
    id               TEXT PRIMARY KEY,
    name             TEXT NOT NULL,
    platform         TEXT NOT NULL DEFAULT 'android',
    app_version      TEXT,
    tz               TEXT,
    token_salt       TEXT NOT NULL,
    token_hash       TEXT NOT NULL,
    baseline_item_id INTEGER NOT NULL DEFAULT 0,
    created_at       REAL NOT NULL,
    last_seen_at     REAL,
    revoked_at       REAL,
    push_transport   TEXT CHECK (push_transport IN ('unifiedpush')),
    push_endpoint    TEXT,
    push_p256dh      TEXT,
    push_auth        TEXT,
    push_state       TEXT,                          -- ok | gone | failing | unavailable | disabled
    last_push_at     REAL,
    last_ack_at      REAL,
    settings         TEXT NOT NULL DEFAULT '{}'
);

-- Short-lived (5-minute) single-use pairing codes (replaces putting master token in QR).
CREATE TABLE IF NOT EXISTS pair_codes (
    code_hash   TEXT PRIMARY KEY,
    created_at  REAL NOT NULL,
    expires_at  REAL NOT NULL,
    consumed_at REAL,
    device_id   TEXT
);

-- Notification decision & audit log (also the SSE cursor).
CREATE TABLE IF NOT EXISTS notification_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id     INTEGER,
    touch_at    REAL NOT NULL,
    profile     TEXT,
    job_id      TEXT,
    source      TEXT NOT NULL,
    kind        TEXT NOT NULL,
    severity    TEXT NOT NULL CHECK (severity IN ('info', 'attention', 'failure', 'critical')),
    klass       TEXT,
    mode        TEXT,
    channel     TEXT NOT NULL,
    title       TEXT NOT NULL,
    text        TEXT NOT NULL DEFAULT '',
    decision    TEXT NOT NULL CHECK (decision IN ('push', 'held_quiet', 'held_digest', 'inbox_only', 'suppressed', 'expired')),
    reason      TEXT NOT NULL,
    trace       TEXT NOT NULL DEFAULT '[]',
    release_at  REAL,
    batch_id    INTEGER,
    created_at  REAL NOT NULL,
    UNIQUE (item_id, touch_at, kind)
);
CREATE INDEX IF NOT EXISTS idx_notif_release ON notification_events(release_at) WHERE release_at IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_notif_batch   ON notification_events(batch_id)   WHERE batch_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_notif_created ON notification_events(created_at DESC);

CREATE TABLE IF NOT EXISTS notification_deliveries (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id        INTEGER NOT NULL,
    device_id       TEXT NOT NULL,
    transport       TEXT NOT NULL CHECK (transport IN ('unifiedpush', 'sse', 'poll')),
    state           TEXT NOT NULL CHECK (state IN ('pending', 'sent', 'acked', 'failed', 'expired')),
    attempts        INTEGER NOT NULL DEFAULT 0,
    next_attempt_at REAL,
    last_error      TEXT,
    sent_at         REAL,
    acked_at        REAL,
    UNIQUE (event_id, device_id)
);
CREATE INDEX IF NOT EXISTS idx_deliveries_due
    ON notification_deliveries(state, next_attempt_at)
    WHERE state IN ('pending', 'failed');
CREATE INDEX IF NOT EXISTS idx_deliveries_device
    ON notification_deliveries(device_id, event_id);

-- Failure streak / recovery state per (profile, job_id, kind).
CREATE TABLE IF NOT EXISTS notify_state (
    profile       TEXT NOT NULL,
    job_id        TEXT NOT NULL,
    kind          TEXT NOT NULL,
    last_streak   INTEGER NOT NULL DEFAULT 0,
    last_push_at  REAL,
    active        INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (profile, job_id, kind)
);
"""

ITEMS_MIGRATIONS = (
    ("touch_at", "REAL"),
    ("rev", "INTEGER"),
)

TOMBSTONES_MIGRATIONS = (
    ("item_id", "INTEGER"),
)

NOTIFY_POST_MIGRATION = """
CREATE INDEX IF NOT EXISTS idx_items_touch ON items(touch_at) WHERE touch_at IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_items_rev   ON items(rev);
CREATE INDEX IF NOT EXISTS idx_tombstones_item_id ON tombstones(item_id) WHERE item_id IS NOT NULL;

CREATE TRIGGER IF NOT EXISTS items_rev_ai AFTER INSERT ON items BEGIN
    UPDATE sync_seq SET val = val + 1 WHERE id = 1;
    UPDATE items SET rev = (SELECT val FROM sync_seq WHERE id = 1) WHERE id = new.id;
END;

CREATE TRIGGER IF NOT EXISTS items_rev_au AFTER UPDATE ON items WHEN new.rev IS old.rev BEGIN
    UPDATE sync_seq SET val = val + 1 WHERE id = 1;
    UPDATE items SET rev = (SELECT val FROM sync_seq WHERE id = 1) WHERE id = new.id;
END;
"""


def _get_meta(conn: sqlite3.Connection, key: str, default=None):
    row = conn.execute("SELECT v FROM meta WHERE k=?", (key,)).fetchone()
    return json.loads(row["v"]) if row else default


def _set_meta(conn: sqlite3.Connection, key: str, value) -> None:
    conn.execute(
        "INSERT INTO meta(k, v) VALUES(?, ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
        (key, json.dumps(value)),
    )


def migrate_notify(conn: sqlite3.Connection) -> None:
    """Apply notify schema, column migrations, monotonic triggers, and safe backfills."""
    conn.executescript(NOTIFY_SCHEMA)

    tomb_have = {r["name"] for r in conn.execute("PRAGMA table_info(tombstones)")}
    for name, ddl in TOMBSTONES_MIGRATIONS:
        if name not in tomb_have:
            conn.execute(f"ALTER TABLE tombstones ADD COLUMN {name} {ddl}")

    # Backfill touch_at BEFORE creating rev triggers so we don't churn rev for historical rows unnecessarily,
    # then backfill rev monotonically for any rows missing rev.
    now = time.time()
    conn.execute(
        "UPDATE items SET touch_at = CASE WHEN ts < ? THEN ts ELSE ? END WHERE touch_at IS NULL",
        (now, now),
    )

    # Ensure sync_seq >= MAX(rev) and backfill any NULL rev rows in id order.
    max_rev = conn.execute("SELECT COALESCE(MAX(rev), 0) FROM items").fetchone()[0]
    cur_seq = conn.execute("SELECT val FROM sync_seq WHERE id = 1").fetchone()[0]
    seq = max(max_rev, cur_seq)
    null_ids = [r[0] for r in conn.execute("SELECT id FROM items WHERE rev IS NULL ORDER BY id")]
    for iid in null_ids:
        seq += 1
        conn.execute("UPDATE items SET rev = ? WHERE id = ?", (seq, iid))
    conn.execute("UPDATE sync_seq SET val = ? WHERE id = 1", (seq,))

    conn.executescript(NOTIFY_POST_MIGRATION)

    if _get_meta(conn, "notify.global") is None:
        _set_meta(conn, "notify.global", dict(DEFAULT_GLOBAL_CONFIG))
    if _get_meta(conn, "notify.rules_version") is None:
        _set_meta(conn, "notify.rules_version", 1)
    if _get_meta(conn, "notify.dnd") is None:
        _set_meta(conn, "notify.dnd", {"until": None, "hard": False})
    if _get_meta(conn, "notify.mute_all_until") is None:
        _set_meta(conn, "notify.mute_all_until", None)

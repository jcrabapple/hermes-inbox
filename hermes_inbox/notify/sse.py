"""Authenticated Server-Sent Events (SSE) broker for GET /api/events.

Runs inside ThreadingHTTPServer threads with a hard cap of MAX_STREAMS concurrent
streams (503 beyond), 25-second `: ping` keepalives for Cloudflare HTTP/2 tunnels,
and clean shutdown wake-up via Condition.notify_all().
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time

MAX_STREAMS = 8
KEEPALIVE_SECONDS = 25.0


class EventBroker:
    def __init__(self, max_streams: int = MAX_STREAMS):
        self.max_streams = max_streams
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._stop = False
        self._active = 0
        self._seq = 0
        self._last_sync_rev = 0
        self._last_rules_version = 0

    def try_acquire(self) -> bool:
        with self._lock:
            if self._stop or self._active >= self.max_streams:
                return False
            self._active += 1
            return True

    def release(self) -> None:
        with self._lock:
            self._active = max(0, self._active - 1)

    def notify(self, *, sync_rev: int | None = None, rules_version: int | None = None) -> None:
        with self._cond:
            self._seq += 1
            if sync_rev is not None:
                self._last_sync_rev = max(self._last_sync_rev, int(sync_rev))
            if rules_version is not None:
                self._last_rules_version = max(self._last_rules_version, int(rules_version))
            self._cond.notify_all()

    def shutdown(self) -> None:
        with self._cond:
            self._stop = True
            self._cond.notify_all()

    def wait_for_change(self, seen_seq: int, timeout: float = KEEPALIVE_SECONDS) -> tuple[bool, int]:
        with self._cond:
            if self._stop:
                return True, self._seq
            if self._seq == seen_seq:
                self._cond.wait(timeout=timeout)
            return self._stop, self._seq

    @property
    def active_count(self) -> int:
        with self._lock:
            return self._active


def _write_sse(handler, chunk: str) -> bool:
    try:
        handler.wfile.write(chunk.encode("utf-8"))
        handler.wfile.flush()
        return True
    except (BrokenPipeError, ConnectionResetError, OSError):
        return False


def format_event_row(row: sqlite3.Row) -> dict:
    try:
        trace = json.loads(row["trace"] or "[]")
    except ValueError:
        trace = []
    return {
        "id": row["id"],
        "item_id": row["item_id"],
        "profile": row["profile"],
        "job_id": row["job_id"],
        "source": row["source"],
        "kind": row["kind"],
        "severity": row["severity"],
        "class": row["klass"],
        "mode": row["mode"],
        "channel": row["channel"],
        "title": row["title"],
        "text": row["text"],
        "decision": row["decision"],
        "reason": row["reason"],
        "trace": trace,
        "release_at": row["release_at"],
        "batch_id": row["batch_id"],
        "created_at": row["created_at"],
    }


def stream_events(app, handler, last_event_id: int | None = None, *, max_ticks: int | None = None) -> None:
    """Handle GET /api/events SSE stream. Uses short-lived DB reads so no idle locks are held."""
    broker: EventBroker = app.sse_broker
    if not broker.try_acquire():
        handler._json({"error": "too many event streams"}, 503)
        return
    try:
        handler.send_response(200)
        handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
        handler.send_header("Cache-Control", "no-store")
        handler.send_header("X-Accel-Buffering", "no")
        handler.send_header("X-Content-Type-Options", "nosniff")
        handler.send_header("Connection", "keep-alive")
        handler.end_headers()

        def read_state(since_id: int):
            conn = app.open_db()
            try:
                rv_row = conn.execute("SELECT v FROM meta WHERE k='notify.rules_version'").fetchone()
                rules_ver = json.loads(rv_row["v"]) if rv_row else 1
                max_rev = conn.execute("SELECT COALESCE(MAX(rev), 0) FROM items").fetchone()[0]
                max_ev = conn.execute("SELECT COALESCE(MAX(id), 0) FROM notification_events").fetchone()[0]
                rows = conn.execute(
                    """SELECT * FROM notification_events
                       WHERE id > ? AND decision IN ('push', 'held_quiet', 'held_digest')
                       ORDER BY id ASC LIMIT 100""",
                    (since_id,),
                ).fetchall()
                return rules_ver, int(max_rev), int(max_ev), [format_event_row(r) for r in rows]
            finally:
                conn.close()

        rules_ver, last_rev, max_ev, _ = read_state(last_event_id if last_event_id is not None else 0)
        cursor = last_event_id if last_event_id is not None else max_ev
        hello = json.dumps({"now": time.time(), "rules_version": rules_ver, "cursor": cursor, "rev": last_rev})
        if not _write_sse(handler, f"event: hello\ndata: {hello}\n\n"):
            return

        # Replay missed events if client supplied Last-Event-ID.
        if last_event_id is not None:
            _, _, _, missed = read_state(last_event_id)
            for ev in missed:
                cursor = max(cursor, int(ev["id"]))
                if not _write_sse(handler, f"event: notification\nid: {ev['id']}\ndata: {json.dumps(ev)}\n\n"):
                    return

        seen_seq = broker._seq
        ticks = 0
        while True:
            if max_ticks is not None and ticks >= max_ticks:
                break
            stopped, new_seq = broker.wait_for_change(seen_seq, timeout=KEEPALIVE_SECONDS)
            ticks += 1
            if stopped:
                break
            if new_seq == seen_seq:
                if not _write_sse(handler, ": ping\n\n"):
                    break
                continue
            seen_seq = new_seq
            new_rv, new_rev, _, events = read_state(cursor)
            for ev in events:
                cursor = max(cursor, int(ev["id"]))
                if not _write_sse(handler, f"event: notification\nid: {ev['id']}\ndata: {json.dumps(ev)}\n\n"):
                    return
            if new_rev > last_rev:
                last_rev = new_rev
                if not _write_sse(handler, f"event: sync\ndata: {json.dumps({'rev': last_rev})}\n\n"):
                    return
            if new_rv > rules_ver:
                rules_ver = new_rv
                if not _write_sse(handler, f"event: rules\ndata: {json.dumps({'version': rules_ver})}\n\n"):
                    return
    finally:
        broker.release()

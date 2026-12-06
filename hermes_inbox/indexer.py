"""Incremental indexer: pulls new items from every Hermes source into the inbox DB."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import time
from pathlib import Path

from . import sources, store, usage
from .notify import catalog as notify_catalog

log = logging.getLogger("hermes_inbox.indexer")

# On the very first index, everything older than this is filed as already read
# so the inbox opens on recent activity instead of months of backlog.
BACKFILL_UNREAD_WINDOW = 48 * 3600
# Hermes prunes cron sessions after about a week; older runs cannot be priced.
USAGE_LOOKBACK = 8 * 86400
USAGE_MAX_TRIES = 5
_usage_tries: dict[int, int] = {}  # item id -> failed lookups this process (session not finalized yet)


def hermes_root() -> Path:
    return Path(os.environ.get("HERMES_HOME") or os.path.expanduser("~/.hermes"))


def fingerprint(root: Path) -> str:
    """Cheap mtime signature of everything the indexer reads.

    The web UI polls this every few seconds; a full index pass only runs when
    some watched file actually changed.
    """
    parts = []
    for profile, home in sources.hermes_homes(root):
        for p in (home / "cron" / "jobs.json", home / "state.db", home / "processes.json"):
            try:
                parts.append(f"{profile}:j:{p.name}:{p.stat().st_mtime_ns}")
            except OSError:
                pass
        outdir = home / "cron" / "output"
        if outdir.is_dir():
            for jobdir in sorted(outdir.iterdir()):
                if not jobdir.is_dir():
                    continue
                try:
                    parts.append(f"{profile}:d:{jobdir.name}:{jobdir.stat().st_mtime_ns}")
                except OSError:
                    continue
                for f in jobdir.glob("*.md"):
                    try:
                        st = f.stat()
                        parts.append(f"{profile}:f:{jobdir.name}/{f.name}:{st.st_mtime_ns}:{st.st_size}")
                    except OSError:
                        pass
        for _, db, _ in sources.kanban_dbs(home):
            try:
                parts.append(f"{profile}:k:{db.stat().st_mtime_ns}")
            except OSError:
                pass
    return hashlib.sha1("|".join(parts).encode()).hexdigest()


class Indexer:
    def __init__(self, conn: sqlite3.Connection, root: Path | None = None):
        self.conn = conn
        self.root = root or hermes_root()
        self.events: list[dict] = []

    def _initial_read(self, ts: float) -> bool:
        cutoff = store.get_meta(self.conn, "backfill_cutoff")
        return cutoff is not None and ts < cutoff

    def run(self) -> dict:
        started = time.time()
        if store.get_meta(self.conn, "backfill_cutoff") is None:
            store.set_meta(self.conn, "backfill_cutoff", started - BACKFILL_UNREAD_WINDOW)
            self.conn.commit()
        counts = {"cron": 0, "artifact": 0, "kanban": 0, "scheduler": 0, "delegation": 0,
                  "process": 0}
        # How each store read this pass: read / absent / unreadable (why). The UI shows
        # the unreadable ones so a broken store cannot look like a quiet day.
        self.health: dict[str, dict[str, str]] = {}
        self.events = []
        priced = 0
        for profile, home in sources.hermes_homes(self.root):
            jobs, job_status = sources.read_jobs(home)
            self._mark(profile, "jobs.json", job_status)
            if job_status == "read":
                notify_catalog.sync_job_catalog(self.conn, profile, home, jobs, now=started)
            counts["cron"] += self._index_cron(profile, home, jobs)
            counts["artifact"] += self._index_artifacts(profile, home)
            counts["kanban"] += self._index_kanban(profile, home)
            counts["scheduler"] += self._index_scheduler(profile, jobs)
            counts["delegation"] += self._index_delegations(profile, home)
            counts["process"] += self._index_processes(profile, home)
            priced += self._index_usage(profile, home)
        store.set_meta(self.conn, "last_index", {"at": time.time(), "took": round(time.time() - started, 2),
                                                 "new": counts, "priced": priced,
                                                 "sources": self.health})
        self.conn.commit()
        return counts

    def _mark(self, profile: str, store_name: str, status: str) -> None:
        cur = self.health.setdefault(profile, {}).get(store_name, "")
        if cur.startswith("unreadable") and status == "read":
            return  # one reader failing this pass is the honest answer
        self.health[profile][store_name] = status

    # cron ────────────────────────────────────────────────────────────
    def _last_hash(self, profile: str, job_id: str) -> str | None:
        row = self.conn.execute(
            "SELECT extra FROM items WHERE source='cron' AND profile=? AND group_key=? "
            "AND status IN ('ok','unchanged') ORDER BY ts DESC LIMIT 1",
            (profile, job_id),
        ).fetchone()
        return json.loads(row["extra"]).get("hash") if row else None

    def _index_cron(self, profile: str, home: Path, jobs: dict) -> int:
        known = store.known_refs(self.conn, "cron")
        added = 0
        for job_dir, files in sources.iter_cron_files(home):
            new = [f for f in files if f"{profile}:{job_dir}/{f.name}" not in known]
            if not new:
                continue
            prev = None
            for f in new:
                try:
                    item = sources.cron_item(f, profile, jobs, prev or self._last_hash(profile, job_dir))
                except OSError as exc:
                    log.warning("cron file unreadable %s: %s", f, exc)
                    continue
                if item["status"] in ("ok", "unchanged"):
                    prev = item["extra"]["hash"]
                new_id = store.insert_item(self.conn, item, read=self._initial_read(item["ts"]))
                if new_id:
                    added += 1
                    self.events.append({"tag": "created", "item_id": new_id, "source": "cron"})
            self.conn.commit()
        return added

    def _sync_incidents(self, source: str, profile: str, incidents: list[dict], resolved: str,
                        backfill: bool = True) -> int:
        """Upsert one durable item per incident and resolve the ones that cleared.

        Refs are stable per problem, so an ongoing incident keeps its original start time
        instead of jumping to the top of the list every pass. A resolved item that comes
        back reopens as unread. backfill=False keeps old incidents unread: a lost result
        is a discrete failure, not the routine volume the 48-hour rule exists to absorb.
        """
        existing = {r["source_ref"]: r for r in self.conn.execute(
            "SELECT id, source_ref, ts, status FROM items WHERE source=? AND profile=?",
            (source, profile))}
        added, seen = 0, set()
        for item in incidents:
            seen.add(item["source_ref"])
            old = existing.get(item["source_ref"])
            reopened = bool(old and old["status"] == "resolved")
            if old and not reopened:
                item["ts"] = old["ts"]  # ongoing incident: keep when it started
            if old is None or reopened:
                added += 1
            row_id = store.upsert_item(self.conn, item, read=backfill and self._initial_read(item["ts"]),
                                       reopen=reopened)
            if old is None:
                self.events.append({"tag": "created", "item_id": row_id, "source": source})
            elif reopened:
                self.events.append({"tag": "reopened", "item_id": row_id, "source": source})
        for ref, old in existing.items():
            if ref in seen or old["status"] == "resolved":
                continue
            self.conn.execute(
                "UPDATE items SET status='resolved', attention=0, archived=1, snoozed_until=NULL, summary=?, "
                "body=body || ? WHERE id=?",
                (resolved, f"\n\n---\n\n**Resolved** {time.strftime('%a %d %b %H:%M')}: {resolved}",
                 old["id"]))
            self.events.append({"tag": "resolved", "item_id": old["id"], "source": source})
        self.conn.commit()
        return added

    def _index_scheduler(self, profile: str, jobs: dict) -> int:
        """Job health: one durable item per broken or paused job."""
        incidents = sources.scheduler_incidents(profile, jobs)
        return self._sync_incidents(
            "scheduler", profile, incidents,
            "No longer a problem: the job is running again, was disabled, or was removed.")

    def _index_delegations(self, profile: str, home: Path) -> int:
        """Results that never reached their conversation.

        A missing state.db or table means the profile never used delegation; an
        unreadable one must not resolve existing items, or a transient lock would tidy
        away real losses.
        """
        try:
            incidents = sources.delegation_incidents(profile, home)
        except sqlite3.Error as exc:
            self._mark(profile, "state.db", f"unreadable ({str(exc)[:120]})")
            log.warning("delegations unreadable for %s: %s", profile, exc)
            return 0
        if incidents is None:
            self._mark(profile, "state.db",
                       "read" if (home / "state.db").exists() else "absent")
            return 0
        self._mark(profile, "state.db", "read")
        return self._sync_incidents(
            "delegation", profile, incidents,
            "Delivered: the result reached its conversation, or the record was pruned.",
            backfill=False)

    def _index_processes(self, profile: str, home: Path) -> int:
        """Registry entries whose process is gone.

        Absent means Hermes has never checkpointed a process here; unreadable means the
        file exists but could not be parsed, and either way existing items are left alone.
        """
        entries, status = sources.read_processes(home)
        self._mark(profile, "processes.json", status)
        if status != "read":
            return 0
        incidents = sources.process_incidents(profile, entries)
        return self._sync_incidents(
            "process", profile, incidents,
            "No longer a problem: the registry entry is gone, or the process is running again.",
            backfill=False)

    def retitle_cron(self) -> int:
        """Recompute cron subjects/previews from stored bodies after the subject rules change."""
        changed = 0
        for r in self.conn.execute("SELECT id, title, summary, body, group_label FROM items "
                                   "WHERE source='cron' AND status IN ('ok','unchanged')").fetchall():
            subject, preview = sources.cron_subject(r["body"], r["group_label"])
            if (subject, preview) != (r["title"], r["summary"]):
                self.conn.execute("UPDATE items SET title=?, summary=? WHERE id=?", (subject, preview, r["id"]))
                changed += 1
        self.conn.commit()
        return changed

    # usage ───────────────────────────────────────────────────────────
    def _index_usage(self, profile: str, home: Path) -> int:
        """Attach model, tokens and cost to recent cron runs from their Hermes sessions."""
        db = home / "state.db"
        if not db.exists():
            return 0
        pending = [r for r in self.conn.execute(
            """SELECT id, ts, group_key, group_label, extra FROM items
               WHERE source='cron' AND profile=? AND model IS NULL AND ts > ?
                 AND json_extract(extra, '$.kind') IN ('agent', 'error')""",
            (profile, time.time() - USAGE_LOOKBACK)) if _usage_tries.get(r["id"], 0) < USAGE_MAX_TRIES]
        if not pending:
            return 0
        taken = {r[0] for r in self.conn.execute(
            "SELECT json_extract(extra, '$.usage.session_id') FROM items "
            "WHERE source='cron' AND profile=? AND model IS NOT NULL", (profile,)) if r[0]}
        priced = 0
        try:
            hconn = sources.ro_connect(db)
        except sqlite3.Error as exc:
            log.warning("state.db unavailable for usage (%s): %s", profile, exc)
            return 0
        try:
            for r in pending:
                try:
                    sid = usage.find_cron_session(hconn, r["group_label"], r["group_key"], r["ts"], taken)
                    u = usage.session_usage(hconn, sid) if sid else None
                except sqlite3.Error as exc:
                    log.warning("usage lookup failed for item %s: %s", r["id"], exc)
                    u = None
                if not u:
                    _usage_tries[r["id"]] = _usage_tries.get(r["id"], 0) + 1
                    continue
                taken.add(u["session_id"])
                extra = json.loads(r["extra"])
                extra["usage"] = u
                self.conn.execute(
                    "UPDATE items SET model=?, cost_usd=?, tokens_in=?, tokens_out=?, extra=? WHERE id=?",
                    (u["model"] or "", u["cost_usd"], u["input"] + u["cache_read"] + u["cache_write"],
                     u["output"], json.dumps(extra), r["id"]))
                priced += 1
        finally:
            hconn.close()
        self.conn.commit()
        return priced

    # artifacts ───────────────────────────────────────────────────────
    def _existing_extra(self, source: str, ref: str) -> dict | None:
        row = self.conn.execute(
            "SELECT extra FROM items WHERE source=? AND source_ref=?", (source, ref)).fetchone()
        return json.loads(row["extra"]) if row else None

    def _index_artifacts(self, profile: str, home: Path) -> int:
        if not (home / "state.db").exists():
            self._mark(profile, "state.db", "absent")
            return 0
        key = f"cursor:messages:{profile}"
        cursor = store.get_meta(self.conn, key, 0)
        added, last = 0, cursor
        try:
            # state.db ids can go backwards only if the DB was rebuilt; restart then.
            if cursor > sources.max_message_id(home):
                cursor = 0
            mentions = list(sources.iter_artifact_mentions(home, cursor))
        except sqlite3.Error as exc:
            if sources.is_missing_table(exc):
                self._mark(profile, "state.db", "read")  # opened fine, just nothing in it
                return 0
            self._mark(profile, "state.db", f"unreadable ({str(exc)[:120]})")
            log.warning("state.db read failed for %s: %s", profile, exc)
            return 0
        self._mark(profile, "state.db", "read")
        for msg_id, mention in mentions:
            existing = self._existing_extra("artifact", mention["path"])
            item, reopen = sources.artifact_item(mention, profile, existing)
            if existing is None:
                added += 1
            row_id = store.upsert_item(self.conn, item, read=self._initial_read(item["ts"]), reopen=reopen)
            if existing is None:
                self.events.append({"tag": "created", "item_id": row_id, "source": "artifact"})
            elif reopen:
                self.events.append({"tag": "reopened", "item_id": row_id, "source": "artifact"})
            last = max(last, msg_id)
        if mentions:
            store.set_meta(self.conn, key, last)
        self.conn.commit()
        return added

    def refresh_artifact_facts(self) -> None:
        """Re-stat artifact files so missing/changed files show correctly."""
        rows = self.conn.execute("SELECT id, extra, status FROM items WHERE source='artifact'").fetchall()
        for r in rows:
            extra = json.loads(r["extra"])
            facts = sources.file_facts(extra.get("path", ""))
            status = "file" if facts["exists"] else "missing"
            if facts["mtime"] != extra.get("mtime") or status != r["status"]:
                changed = bool(extra.get("mtime") and facts["mtime"] and facts["mtime"] > extra["mtime"] + 1
                               and not sources.is_volatile(extra.get("path", "")))
                extra.update(facts)
                self.conn.execute(
                    "UPDATE items SET extra=?, status=?" + (", read=0, ts=?" if changed else "") + " WHERE id=?",
                    (json.dumps(extra), status, *( [facts["mtime"]] if changed else []), r["id"]))
        self.conn.commit()

    # kanban ──────────────────────────────────────────────────────────
    def _index_kanban(self, profile: str, home: Path) -> int:
        added = 0
        boards = list(sources.kanban_dbs(home))
        if not boards:
            self._mark(profile, "kanban", "absent")
            return 0
        bad: str | None = None
        for board, db, label in boards:
            key = f"cursor:kanban:{profile}:{board}"
            cursor = store.get_meta(self.conn, key, 0)
            last = cursor
            try:
                runs = list(sources.iter_kanban_runs(board, db, cursor, label))
            except sqlite3.Error as exc:
                if not sources.is_missing_table(exc):
                    bad = bad or str(exc)
                log.warning("kanban read failed %s/%s: %s", profile, board, exc)
                continue
            for run_id, item, artifacts, attachments in runs:
                item["profile"] = profile
                new_id = store.insert_item(self.conn, item, read=self._initial_read(item["ts"]))
                if new_id:
                    added += 1
                    self.events.append({"tag": "created", "item_id": new_id, "source": "kanban"})
                for path in artifacts:
                    self._kanban_artifact(profile, board, item, os.path.realpath(os.path.expanduser(path)))
                for att in attachments:
                    self._kanban_artifact(profile, board, item, att["stored_path"], att["filename"])
                last = max(last, run_id)
            if runs:
                store.set_meta(self.conn, key, last)
            self.conn.commit()
        self._mark(profile, "kanban", f"unreadable ({bad[:120]})" if bad else "read")
        return added

    def _kanban_artifact(self, profile, board, run_item, path, name=None):
        existing = self._existing_extra("artifact", path)
        if existing is not None:
            return
        facts = sources.file_facts(path)
        store.insert_item(self.conn, {
            "source": "artifact",
            "source_ref": path,
            "title": name or os.path.basename(path),
            "summary": f"From kanban task: {run_item['title']}",
            "body": run_item["body"],
            "status": "file" if facts["exists"] else "missing",
            "group_key": f"kanban:{board}",
            "group_label": run_item["group_label"],
            "profile": profile,
            "ts": run_item["ts"],
            "extra": {"path": path, **facts, "origin": "kanban", "board": board,
                      "task_id": run_item["extra"]["task_id"], "sessions": []},
        }, read=self._initial_read(run_item["ts"]))

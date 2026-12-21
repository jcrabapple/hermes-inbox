"""In-app "Chat About This" runner backed by ``hermes chat --format stream-json``.

Each inbox item has at most one persistent chat thread stored in SQLite
(``item_chats`` + ``item_chat_messages``). The first message seeds Hermes with
the item's title, metadata, body, and diff; subsequent turns pass ``--resume
<session_id>`` so Hermes keeps full conversation state, tools, and skills.
"""
from __future__ import annotations

import json
import logging
import os
import shlex
import shutil
import sqlite3
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger("hermes_inbox.chat")

CONTEXT_BODY_CAP = 24_000
MAX_MESSAGE_LEN = 16_000
MAX_TOOLS_RECORDED = 80
DEFAULT_TIMEOUT_S = int(os.environ.get("HERMES_INBOX_CHAT_TIMEOUT", "600"))


class ChatError(Exception):
    """Base error for chat endpoints."""


class ChatBusyError(ChatError):
    """A turn is already running for this item."""


class ChatNotConfiguredError(ChatError):
    """The ``hermes`` CLI binary could not be located."""


@dataclass
class ActiveRun:
    item_id: int
    started_at: float
    streaming_text: str = ""
    tools: list[dict] = field(default_factory=list)
    proc: subprocess.Popen | None = None
    cancelled: bool = False


def resolve_hermes_bin() -> str | None:
    """Locate the ``hermes`` CLI binary without assuming shell PATH."""
    override = os.environ.get("HERMES_INBOX_HERMES_BIN", "").strip()
    if override:
        p = Path(override).expanduser()
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)
        found = shutil.which(override)
        if found:
            return found
        return None

    found = shutil.which("hermes")
    if found:
        return found

    home = Path.home()
    candidates = (
        home / ".local" / "bin" / "hermes",
        home / ".hermes" / "hermes-agent" / ".hermes" / "bin" / "hermes",
    )
    for cand in candidates:
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
    return None


def _format_ts(ts: float | None) -> str:
    if not ts:
        return ""
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S %Z", time.localtime(float(ts)))
    except (OSError, ValueError, TypeError):
        return ""


def _format_diff_context(diff: dict | None) -> str:
    if not diff or not (diff.get("added_n") or diff.get("removed_n")):
        return ""
    lines = [f"Changes since previous run (+{diff.get('added_n', 0)} / -{diff.get('removed_n', 0)}):"]
    for h in (diff.get("hunks") or [])[:6]:
        for ln in h.get("removed") or []:
            lines.append(f"- {ln}")
        for ln in h.get("added") or []:
            lines.append(f"+ {ln}")
    return "\n".join(lines)


def build_initial_prompt(item: dict, user_message: str, diff: dict | None = None) -> str:
    """Build the first-turn prompt embedding the inbox item's full context."""
    body = str(item.get("body") or item.get("summary") or "").strip()
    truncated = False
    if len(body) > CONTEXT_BODY_CAP:
        body = body[:CONTEXT_BODY_CAP]
        truncated = True

    meta_lines = [
        f"Title: {item.get('title') or '(untitled)'}",
        f"Source: {item.get('source') or 'unknown'}",
    ]
    if item.get("group_label"):
        meta_lines.append(f"Group: {item['group_label']}")
    if item.get("status"):
        meta_lines.append(f"Status: {item['status']}")
    if item.get("profile") and item["profile"] != "default":
        meta_lines.append(f"Profile: {item['profile']}")
    ts_str = _format_ts(item.get("ts"))
    if ts_str:
        meta_lines.append(f"Time: {ts_str}")

    parts = [
        "The user opened 'Chat About This' from Hermes Inbox on the following notification/item. "
        "Use this context directly to answer or act on their request.",
        "",
        "--- INBOX ITEM ---",
        "\n".join(meta_lines),
        "",
        body or "(no body content)",
    ]
    if truncated:
        parts.append("\n[... item body truncated for length ...]")

    diff_block = _format_diff_context(diff)
    if diff_block:
        parts.extend(["", diff_block])

    parts.extend([
        "--- END INBOX ITEM ---",
        "",
        f"User request:\n{user_message}",
    ])
    return "\n".join(parts)


def count_messages(conn: sqlite3.Connection, item_id: int) -> int:
    row = conn.execute("SELECT COUNT(*) FROM item_chat_messages WHERE item_id=?", (item_id,)).fetchone()
    return int(row[0]) if row else 0


class ChatManager:
    """Manages per-item Hermes chat threads and background subprocess runs."""

    def __init__(self, open_db, root: Path, notify_cb=None):
        self._open_db = open_db
        self._root = Path(root)
        self._notify_cb = notify_cb
        self._lock = threading.Lock()
        self._active: dict[int, ActiveRun] = {}

    def recover_stale(self) -> int:
        """Reset any threads left in 'running' state by a previous process crash/restart."""
        conn = self._open_db()
        try:
            cur = conn.execute(
                "UPDATE item_chats SET status='error', error=?, updated_at=? WHERE status='running'",
                ("Interrupted by server restart", time.time()),
            )
            conn.commit()
            return cur.rowcount
        finally:
            conn.close()

    def shutdown(self) -> None:
        with self._lock:
            runs = list(self._active.values())
        for run in runs:
            run.cancelled = True
            proc = run.proc
            if proc and proc.poll() is None:
                try:
                    proc.terminate()
                except OSError:
                    pass

    def get_thread(self, conn: sqlite3.Connection, item_id: int) -> dict:
        row = conn.execute("SELECT * FROM item_chats WHERE item_id=?", (item_id,)).fetchone()
        msg_rows = conn.execute(
            """SELECT id, role, content, tools_json, duration_ms, tokens_in, tokens_out, created_at
               FROM item_chat_messages WHERE item_id=? ORDER BY id ASC""",
            (item_id,),
        ).fetchall()
        messages = []
        for r in msg_rows:
            try:
                tools = json.loads(r["tools_json"] or "[]")
            except ValueError:
                tools = []
            messages.append({
                "id": r["id"],
                "role": r["role"],
                "content": r["content"],
                "tools": tools,
                "duration_ms": r["duration_ms"],
                "tokens_in": r["tokens_in"],
                "tokens_out": r["tokens_out"],
                "created_at": r["created_at"],
            })

        with self._lock:
            active = self._active.get(item_id)
            live = None
            if active is not None:
                live = {
                    "streaming_text": active.streaming_text,
                    "tools": [dict(t) for t in active.tools],
                    "started_at": active.started_at,
                }

        status = row["status"] if row else "idle"
        if active is not None:
            status = "running"
        elif status == "running":
            # Stale row without an in-memory run.
            status = "idle"

        return {
            "item_id": item_id,
            "session_id": row["session_id"] if row else "",
            "profile": row["profile"] if row else "default",
            "status": status,
            "error": row["error"] if row else "",
            "messages": messages,
            "live": live,
        }

    def send_message(self, item_id: int, message: str, *, item: dict, diff: dict | None = None) -> dict:
        text = str(message or "").strip()
        if not text:
            raise ValueError("message required")
        if len(text) > MAX_MESSAGE_LEN:
            raise ValueError(f"message too long (max {MAX_MESSAGE_LEN} chars)")

        hermes_bin = resolve_hermes_bin()
        if not hermes_bin:
            raise ChatNotConfiguredError("hermes CLI not found; set HERMES_INBOX_HERMES_BIN or add hermes to PATH")

        now = time.time()
        with self._lock:
            if item_id in self._active:
                raise ChatBusyError("a response is already in progress for this item")
            run = ActiveRun(item_id=item_id, started_at=now)
            self._active[item_id] = run

        try:
            conn = self._open_db()
            try:
                existing = conn.execute("SELECT * FROM item_chats WHERE item_id=?", (item_id,)).fetchone()
                session_id = existing["session_id"] if existing else ""
                profile = (existing["profile"] if existing else None) or item.get("profile") or "default"
                if existing is None:
                    conn.execute(
                        """INSERT INTO item_chats(item_id, session_id, profile, status, error, created_at, updated_at)
                           VALUES(?, '', ?, 'running', '', ?, ?)""",
                        (item_id, profile, now, now),
                    )
                else:
                    conn.execute(
                        "UPDATE item_chats SET status='running', error='', updated_at=? WHERE item_id=?",
                        (now, item_id),
                    )
                conn.execute(
                    """INSERT INTO item_chat_messages(item_id, role, content, tools_json, created_at)
                       VALUES(?, 'user', ?, '[]', ?)""",
                    (item_id, text, now),
                )
                conn.commit()
                snapshot = self.get_thread(conn, item_id)
            finally:
                conn.close()
        except Exception:
            with self._lock:
                self._active.pop(item_id, None)
            raise

        prompt = text if session_id else build_initial_prompt(item, text, diff=diff)
        t = threading.Thread(
            target=self._run_worker,
            args=(run, hermes_bin, profile, session_id, prompt),
            daemon=True,
            name=f"inbox-chat-{item_id}",
        )
        t.start()
        return snapshot

    def cancel(self, item_id: int) -> bool:
        with self._lock:
            run = self._active.get(item_id)
            if run is None:
                return False
            run.cancelled = True
            proc = run.proc
        if proc and proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass
        return True

    def reset(self, conn: sqlite3.Connection, item_id: int) -> bool:
        with self._lock:
            if item_id in self._active:
                raise ChatBusyError("cannot reset while a response is in progress")
        conn.execute("DELETE FROM item_chat_messages WHERE item_id=?", (item_id,))
        conn.execute("DELETE FROM item_chats WHERE item_id=?", (item_id,))
        conn.commit()
        return True

    def _build_cmd(self, hermes_bin: str, profile: str, session_id: str) -> list[str]:
        cmd = [hermes_bin]
        if profile and profile != "default":
            cmd.extend(["-p", profile])
        cmd.extend([
            "chat",
            "--query-file", "-",
            "--oneshot",
            "--format", "stream-json",
            "--accept-hooks",
        ])
        if session_id:
            cmd.extend(["--resume", session_id])
        extra = os.environ.get("HERMES_INBOX_CHAT_ARGS", "").strip()
        if extra:
            cmd.extend(shlex.split(extra))
        return cmd

    def _build_env(self, profile: str) -> dict[str, str]:
        env = dict(os.environ)
        env.pop("PYTHONPATH", None)
        if not profile or profile == "default":
            env["HERMES_HOME"] = str(self._root)
        return env

    def _run_worker(self, run: ActiveRun, hermes_bin: str, profile: str, session_id: str, prompt: str) -> None:
        item_id = run.item_id
        new_session_id = session_id
        final_text = ""
        error_msg = ""
        duration_ms: int | None = None
        tokens_in: int | None = None
        tokens_out: int | None = None
        stderr_chunks: list[str] = []

        def _read_stderr(pipe):
            try:
                for line in pipe:
                    stderr_chunks.append(line)
                    if len(stderr_chunks) > 80:
                        stderr_chunks.pop(0)
            except OSError:
                pass

        try:
            cmd = self._build_cmd(hermes_bin, profile, session_id)
            env = self._build_env(profile)
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
            )
            with self._lock:
                run.proc = proc
                if run.cancelled:
                    proc.terminate()

            err_thread = threading.Thread(target=_read_stderr, args=(proc.stderr,), daemon=True)
            err_thread.start()

            try:
                assert proc.stdin is not None
                proc.stdin.write(prompt)
                proc.stdin.close()
            except OSError:
                pass

            timer = threading.Timer(DEFAULT_TIMEOUT_S, lambda: proc.terminate() if proc.poll() is None else None)
            timer.daemon = True
            timer.start()
            try:
                assert proc.stdout is not None
                for raw_line in proc.stdout:
                    line = raw_line.strip()
                    if not line:
                        continue
                    try:
                        ev = json.loads(line)
                    except ValueError:
                        continue
                    etype = ev.get("type")
                    if etype == "system" and ev.get("session_id"):
                        new_session_id = str(ev["session_id"])
                    elif etype == "text":
                        chunk = str(ev.get("text") or "")
                        if chunk:
                            with self._lock:
                                run.streaming_text += chunk
                    elif etype == "tool_use":
                        name = str(ev.get("name") or "tool")
                        call_id = str(ev.get("tool_call_id") or "")
                        with self._lock:
                            if len(run.tools) < MAX_TOOLS_RECORDED:
                                run.tools.append({
                                    "name": name,
                                    "tool_call_id": call_id,
                                    "status": "running",
                                })
                    elif etype == "tool_result":
                        name = str(ev.get("name") or "tool")
                        call_id = str(ev.get("tool_call_id") or "")
                        is_err = bool(ev.get("is_error"))
                        dur = ev.get("duration_ms")
                        with self._lock:
                            matched = None
                            for t in reversed(run.tools):
                                if call_id and t.get("tool_call_id") == call_id:
                                    matched = t
                                    break
                                if not call_id and t.get("name") == name and t.get("status") == "running":
                                    matched = t
                                    break
                            if matched is not None:
                                matched["status"] = "error" if is_err else "done"
                                if dur is not None:
                                    matched["duration_ms"] = int(dur)
                    elif etype == "result":
                        if ev.get("session_id"):
                            new_session_id = str(ev["session_id"])
                        if ev.get("text"):
                            final_text = str(ev["text"])
                        if ev.get("duration_ms") is not None:
                            duration_ms = int(ev["duration_ms"])
                        toks = ev.get("tokens") or {}
                        if isinstance(toks, dict):
                            tin = (toks.get("input") or 0) + (toks.get("cache_read") or 0) + (toks.get("cache_write") or 0)
                            tout = toks.get("output") or 0
                            if tin or tout:
                                tokens_in = int(tin)
                                tokens_out = int(tout)
                        if ev.get("error"):
                            error_msg = str(ev["error"])
                rc = proc.wait(timeout=10)
            finally:
                timer.cancel()
                err_thread.join(timeout=2)
                for pipe in (proc.stdout, proc.stderr):
                    if pipe:
                        try:
                            pipe.close()
                        except OSError:
                            pass

            if run.cancelled:
                error_msg = "Cancelled"
            elif rc != 0 and not final_text and not error_msg:
                tail = "".join(stderr_chunks[-10:]).strip()
                error_msg = tail or f"hermes exited with code {rc}"
        except Exception as exc:
            log.exception("chat worker failed for item %d", item_id)
            error_msg = str(exc)

        with self._lock:
            streamed = run.streaming_text
            tools_snapshot = [
                {k: v for k, v in t.items() if k != "tool_call_id"}
                for t in run.tools
            ]
            for t in tools_snapshot:
                if t.get("status") == "running":
                    t["status"] = "error" if error_msg else "done"

        reply_text = (final_text or streamed).strip()
        if duration_ms is None:
            duration_ms = int((time.time() - run.started_at) * 1000)

        now = time.time()
        conn = self._open_db()
        try:
            if reply_text:
                conn.execute(
                    """INSERT INTO item_chat_messages
                       (item_id, role, content, tools_json, duration_ms, tokens_in, tokens_out, created_at)
                       VALUES(?, 'assistant', ?, ?, ?, ?, ?, ?)""",
                    (item_id, reply_text, json.dumps(tools_snapshot), duration_ms, tokens_in, tokens_out, now),
                )
            elif error_msg:
                conn.execute(
                    """INSERT INTO item_chat_messages
                       (item_id, role, content, tools_json, duration_ms, created_at)
                       VALUES(?, 'error', ?, ?, ?, ?)""",
                    (item_id, error_msg, json.dumps(tools_snapshot), duration_ms, now),
                )
            new_status = "error" if (error_msg and not reply_text) else "idle"
            conn.execute(
                """UPDATE item_chats
                   SET session_id=?, status=?, error=?, updated_at=?
                   WHERE item_id=?""",
                (new_session_id, new_status, error_msg if new_status == "error" else "", now, item_id),
            )
            conn.commit()
        finally:
            conn.close()
            with self._lock:
                self._active.pop(item_id, None)

        if self._notify_cb:
            try:
                self._notify_cb()
            except Exception:
                pass

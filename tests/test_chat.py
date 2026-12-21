"""Tests for per-item 'Chat About This' backend (hermes_inbox.chat + /api/items/<id>/chat)."""
import json
import os
import stat
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hermes_inbox import chat, server, store  # noqa: E402
from hermes_inbox.notify import devices as notify_devices  # noqa: E402


FAKE_HERMES = """#!/usr/bin/env python3
import json, os, sys, time

args = sys.argv[1:]
prompt = sys.stdin.read()
log_path = os.environ.get("FAKE_HERMES_LOG")
if log_path:
    with open(log_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"args": args, "prompt": prompt}) + "\\n")

delay = float(os.environ.get("FAKE_HERMES_DELAY", "0"))
if delay:
    time.sleep(delay)

resume_sid = ""
if "--resume" in args:
    idx = args.index("--resume")
    if idx + 1 < len(args):
        resume_sid = args[idx + 1]

sid = resume_sid or "local-test-session-123"
print(json.dumps({"type": "system", "subtype": "init", "model": "test-model", "session_id": sid}), flush=True)
print(json.dumps({"type": "tool_use", "name": "read_file", "tool_call_id": "tc1", "input": {"path": "feeds.json"}}), flush=True)
print(json.dumps({"type": "tool_result", "name": "read_file", "tool_call_id": "tc1", "output": "ok", "duration_ms": 42, "is_error": False}), flush=True)
reply = f"Resumed({sid}): {prompt.splitlines()[-1]}" if resume_sid else f"Handled: {prompt.splitlines()[-1]}"
print(json.dumps({"type": "text", "text": reply}), flush=True)
print(json.dumps({
    "type": "result",
    "session_id": sid,
    "exit_code": 0,
    "text": reply,
    "tokens": {"input": 120, "output": 25, "total": 145, "cache_read": 10, "cache_write": 0},
    "duration_ms": 150,
}), flush=True)
"""


class ChatApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "hermes"
        self.root.mkdir(parents=True)
        self.db_path = Path(self.tmp.name) / "inbox.db"
        self.log_path = Path(self.tmp.name) / "hermes_calls.jsonl"
        self.fake_bin = Path(self.tmp.name) / "fake-hermes"
        self.fake_bin.write_text(FAKE_HERMES, encoding="utf-8")
        self.fake_bin.chmod(self.fake_bin.stat().st_mode | stat.S_IXUSR)

        self._orig_env = {k: os.environ.get(k) for k in (
            "HERMES_INBOX_TOKEN", "HERMES_INBOX_HERMES_BIN", "FAKE_HERMES_LOG", "FAKE_HERMES_DELAY"
        )}
        os.environ["HERMES_INBOX_TOKEN"] = "master-secret"
        os.environ["HERMES_INBOX_HERMES_BIN"] = str(self.fake_bin)
        os.environ["FAKE_HERMES_LOG"] = str(self.log_path)
        os.environ.pop("FAKE_HERMES_DELAY", None)

        conn = store.connect(self.db_path)
        self.item_id = store.insert_item(conn, {
            "source": "cron",
            "source_ref": "default/rss-check/2026-12-10.md",
            "title": "RSS Universe Issue Check",
            "summary": "2 new feed requests",
            "body": "Issue #42: Add https://example.com/feed.xml\nIssue #43: Add https://blog.example.org/rss",
            "status": "ok",
            "attention": True,
            "group_key": "rss-check",
            "group_label": "RSS Universe Issue Check",
            "profile": "default",
            "ts": time.time(),
        })
        paired = notify_devices.register_device(conn, device_id="test-phone", name="Test Phone")
        self.device_token = paired["device_token"]
        conn.commit()
        conn.close()

        self.app = server.App(self.db_path, self.root)
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(self.app))
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.app.chat.shutdown()
        self.app.sse_broker.shutdown()
        self.httpd.shutdown()
        self.httpd.server_close()
        for k, v in self._orig_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def _req(self, path, method="GET", body=None, token="master-secret"):
        headers = {}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read().decode("utf-8"))

    def _wait_idle(self, item_id, token="master-secret", timeout=5.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            st, data = self._req(f"/api/items/{item_id}/chat", token=token)
            self.assertEqual(st, 200)
            if data["status"] != "running":
                return data
            time.sleep(0.05)
        self.fail("chat thread did not finish in time")

    def test_multi_turn_chat_and_device_token(self):
        # Unauthenticated is rejected.
        st, _ = self._req(f"/api/items/{self.item_id}/chat", token=None)
        self.assertEqual(st, 401)

        # Device token can read empty thread.
        st, data = self._req(f"/api/items/{self.item_id}/chat", token=self.device_token)
        self.assertEqual(st, 200)
        self.assertEqual(data["status"], "idle")
        self.assertEqual(data["messages"], [])

        # First turn via device token.
        st, data = self._req(
            f"/api/items/{self.item_id}/chat",
            method="POST",
            body={"message": "Add Issue #42 to RSS Universe"},
            token=self.device_token,
        )
        self.assertEqual(st, 202)
        self.assertEqual(len(data["messages"]), 1)
        self.assertEqual(data["messages"][0]["role"], "user")

        done = self._wait_idle(self.item_id, token=self.device_token)
        self.assertEqual(done["status"], "idle")
        self.assertEqual(done["session_id"], "local-test-session-123")
        self.assertEqual(len(done["messages"]), 2)
        asst = done["messages"][1]
        self.assertEqual(asst["role"], "assistant")
        self.assertEqual(asst["content"], "Handled: Add Issue #42 to RSS Universe")
        self.assertEqual(asst["tools"], [{"name": "read_file", "status": "done", "duration_ms": 42}])
        self.assertEqual(asst["tokens_in"], 130)
        self.assertEqual(asst["tokens_out"], 25)

        # Item detail exposes chat_count.
        st, item_detail = self._req(f"/api/items/{self.item_id}", token=self.device_token)
        self.assertEqual(st, 200)
        self.assertEqual(item_detail["chat_count"], 2)

        # Second turn resumes session and does not re-inject item body.
        st, _ = self._req(
            f"/api/items/{self.item_id}/chat",
            method="POST",
            body={"message": "Also add Issue #43"},
            token=self.device_token,
        )
        self.assertEqual(st, 202)
        done2 = self._wait_idle(self.item_id, token=self.device_token)
        self.assertEqual(len(done2["messages"]), 4)
        self.assertEqual(done2["messages"][3]["content"], "Resumed(local-test-session-123): Also add Issue #43")

        calls = [json.loads(line) for line in self.log_path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(calls), 2)
        self.assertIn("--- INBOX ITEM ---", calls[0]["prompt"])
        self.assertIn("Issue #42", calls[0]["prompt"])
        self.assertNotIn("--resume", calls[0]["args"])
        self.assertIn("--resume", calls[1]["args"])
        self.assertEqual(calls[1]["prompt"], "Also add Issue #43")

        # Reset clears thread.
        st, res = self._req(f"/api/items/{self.item_id}/chat/reset", method="POST", body={}, token=self.device_token)
        self.assertEqual(st, 200)
        self.assertTrue(res["ok"])
        st, after_reset = self._req(f"/api/items/{self.item_id}/chat", token=self.device_token)
        self.assertEqual(after_reset["messages"], [])
        self.assertEqual(after_reset["session_id"], "")

    def test_busy_and_cancel(self):
        os.environ["FAKE_HERMES_DELAY"] = "3.0"
        st, _ = self._req(f"/api/items/{self.item_id}/chat", method="POST", body={"message": "Slow task"})
        self.assertEqual(st, 202)

        # Second message while running returns 409.
        st, err = self._req(f"/api/items/{self.item_id}/chat", method="POST", body={"message": "Another"})
        self.assertEqual(st, 409)
        self.assertIn("in progress", err["error"])

        # Cancel stops it promptly.
        st, res = self._req(f"/api/items/{self.item_id}/chat/cancel", method="POST", body={})
        self.assertEqual(st, 200)
        self.assertTrue(res["cancelled"])

        done = self._wait_idle(self.item_id, timeout=3.0)
        self.assertEqual(done["status"], "error")
        self.assertEqual(done["error"], "Cancelled")

    def test_empty_message_rejected(self):
        st, _ = self._req(f"/api/items/{self.item_id}/chat", method="POST", body={"message": "   "})
        self.assertEqual(st, 400)


if __name__ == "__main__":
    unittest.main()

"""Wave 1B tests: HTTP API contract, scoped device auth, SSE, delta sync, CLI, and golden JSON export."""
from __future__ import annotations

import base64
import json
import os
import secrets
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from hermes_inbox import server

GOLDEN_DIR = Path(__file__).resolve().parent / "golden"


def _req(base: str, path: str, *, method: str = "GET", token: str | None = None,
         body: dict | None = None, content_type: str = "application/json") -> tuple[int, dict]:
    headers = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    raw = None
    if body is not None:
        raw = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = content_type
    r = urllib.request.Request(base + path, data=raw, method=method, headers=headers)
    try:
        with urllib.request.urlopen(r, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


class NotifyApiContractTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.root = Path(self.td.name) / "hermes"
        self.db_path = Path(self.td.name) / "inbox.db"
        (self.root / "cron").mkdir(parents=True)
        (self.root / "cron" / "jobs.json").write_text(json.dumps({"jobs": [
            {
                "id": "job-local-clean",
                "name": "Weekly Session Cleanup",
                "deliver": "local",
                "failure_deliver": None,
                "enabled": True,
                "state": "scheduled",
                "schedule": {"kind": "cron", "expr": "0 10 * * 0", "display": "0 10 * * 0"},
                "no_agent": True,
            },
            {
                "id": "job-matrix-news",
                "name": "Tech News Digest",
                "deliver": "matrix:!room123:example.org",
                "enabled": True,
                "state": "scheduled",
                "schedule": {"kind": "cron", "expr": "0 8 * * *", "display": "0 8 * * *"},
                "last_status": "ok",
            },
            {
                "id": "job-email-report",
                "name": "Weekly Energy Snapshot",
                "deliver": "local",
                "skills": ["agentmail"],
                "enabled": True,
                "state": "scheduled",
                "schedule": {"kind": "cron", "expr": "0 9 * * 1", "display": "0 9 * * 1"},
            },
        ]}))
        for jid, title, body in [
            ("job-local-clean", "Weekly Session Cleanup", "Cleaned 12 old sessions."),
            ("job-matrix-news", "Tech News Digest", "# Morning Tech\n\n- Kernel 6.18 released\n- Compose 2024.12 stable"),
            ("job-email-report", "Weekly Energy Snapshot", "Usage down 8% week over week."),
        ]:
            d = self.root / "cron" / "output" / jid
            d.mkdir(parents=True, exist_ok=True)
            p = d / "2026-12-06_08-00-00.md"
            p.write_text(f"# Cron Job: {title}\n**Job ID:** {jid}\n**Run Time:** 2026-12-06 08:00:00\n\n## Response\n{body}\n")
            old = time.time() - 60
            os.utime(p, (old, old))

        self.prev_tok = os.environ.get("HERMES_INBOX_TOKEN")
        os.environ["HERMES_INBOX_TOKEN"] = "master-test-token-12345"
        self.app = server.App(self.db_path, self.root)
        self.app.reindex()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(self.app))
        self.port = self.httpd.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.app.sse_broker.shutdown()
        self.httpd.shutdown()
        self.httpd.server_close()
        if self.prev_tok is None:
            os.environ.pop("HERMES_INBOX_TOKEN", None)
        else:
            os.environ["HERMES_INBOX_TOKEN"] = self.prev_tok
        self.td.cleanup()

    def test_pairing_scoped_device_auth_redaction_and_revoke(self):
        master = "master-test-token-12345"
        # Master mints single-use 5-min pair code
        st, pc = _req(self.base, "/api/devices/pair-code", method="POST", token=master, body={})
        self.assertEqual(st, 201)
        code = pc["pair_code"]

        # Phone exchanges pair_code WITHOUT sending master token
        st, paired = _req(self.base, "/api/devices/pair", method="POST", body={
            "id": "pixel-9-test",
            "name": "Pixel 9",
            "app_version": "0.1.0",
            "tz": "America/New_York",
            "pair_code": code,
        })
        self.assertEqual(st, 201)
        dev_tok = paired["device_token"]
        self.assertTrue(dev_tok.startswith("hi_pixel-9-test_"))

        # Reusing the single-use pair_code MUST fail with 401
        st, _ = _req(self.base, "/api/devices/pair", method="POST", body={"name": "Replay", "pair_code": code})
        self.assertEqual(st, 401)

        # Register push endpoint on own device
        fake_pub = base64.urlsafe_b64encode(b"\x04" + secrets.token_bytes(64)).rstrip(b"=").decode()
        fake_auth = base64.urlsafe_b64encode(secrets.token_bytes(16)).rstrip(b"=").decode()
        st, upd = _req(self.base, "/api/devices/pixel-9-test", method="POST", token=dev_tok, body={
            "push": {
                "transport": "unifiedpush",
                "endpoint": "https://ntfy.example.com/up_secret_topic",
                "p256dh": fake_pub,
                "auth": fake_auth,
            },
            "settings": {"push_enabled": True, "min_severity": "info", "channels_off": []},
        })
        self.assertEqual(st, 200)

        # Reject non-https push endpoint
        st, _ = _req(self.base, "/api/devices/pixel-9-test", method="POST", token=dev_tok, body={
            "push": {"transport": "unifiedpush", "endpoint": "http://ntfy.example.com/x", "p256dh": fake_pub, "auth": fake_auth}
        })
        self.assertEqual(st, 400)

        # GET /api/devices (master only) NEVER exposes push_endpoint, push_p256dh, push_auth
        st, _ = _req(self.base, "/api/devices", token=dev_tok)
        self.assertEqual(st, 403)
        st, devs = _req(self.base, "/api/devices", token=master)
        self.assertEqual(st, 200)
        dev_obj = devs["devices"][0]
        self.assertNotIn("push_endpoint", dev_obj)
        self.assertNotIn("push_p256dh", dev_obj)
        self.assertNotIn("push_auth", dev_obj)
        self.assertTrue(dev_obj["push_registered"])

        # Scoped device token blocked on /api/prune, /api/reindex, /api/export, /api/devices/pair-code
        for method, path in [
            ("POST", "/api/prune"),
            ("POST", "/api/reindex"),
            ("GET", "/api/export"),
            ("POST", "/api/devices/pair-code"),
        ]:
            st, _ = _req(self.base, path, method=method, token=dev_tok, body={} if method == "POST" else None)
            self.assertEqual(st, 403, f"expected 403 for {method} {path}")

        # In-app disable push (push: null) works
        st, _ = _req(self.base, "/api/devices/pixel-9-test", method="POST", token=dev_tok, body={"push": None})
        self.assertEqual(st, 200)

        # Revoke immediately invalidates device token
        st, rev = _req(self.base, "/api/devices/pixel-9-test/revoke", method="POST", token=dev_tok, body={})
        self.assertEqual(st, 200)
        self.assertIsNotNone(rev["revoked_at"])
        st, _ = _req(self.base, "/api/sync?since_rev=0", token=dev_tok)
        self.assertEqual(st, 401)

    def test_rules_jobs_sync_notifications_sse_and_golden_fixtures(self):
        master = "master-test-token-12345"
        st, paired = _req(self.base, "/api/devices/pair", method="POST", token=master, body={
            "id": "golden-dev", "name": "Golden Phone", "tz": "America/New_York",
        })
        self.assertEqual(st, 201)
        dev_tok = paired["device_token"]

        # Create a Quiet Hours schedule and a Digest schedule
        st, q_sched = _req(self.base, "/api/rules/schedules", method="POST", token=dev_tok, body={
            "type": "quiet", "name": "Night", "tz": "America/New_York",
            "days": 127, "start_min": 1350, "end_min": 450, "options": {"flush": "bundle"},
        })
        self.assertEqual(st, 201)
        st, d_sched = _req(self.base, "/api/rules/schedules", method="POST", token=dev_tok, body={
            "type": "digest", "name": "Evening", "tz": "America/New_York",
            "days": 127, "start_min": 1110, "options": {"skip_empty": True},
        })
        self.assertEqual(st, 201)

        # Invalid class/mode combos rejected with 400
        st, _ = _req(self.base, "/api/rules/jobs/default/job-local-clean", method="POST", token=dev_tok,
                     body={"mode": "digest"})
        self.assertEqual(st, 400)
        st, _ = _req(self.base, "/api/rules/jobs/default/job-matrix-news", method="POST", token=dev_tok,
                     body={"mode": "all"})
        self.assertEqual(st, 400)

        # Valid per-job rule update (Digest + always_push_failures + mute_for)
        st, rj = _req(self.base, "/api/rules/jobs/default/job-matrix-news", method="POST", token=dev_tok, body={
            "mode": "digest", "always_push_failures": True, "collapse_repeat_alerts": True,
        })
        self.assertEqual(st, 200)
        self.assertEqual(rj["effective"]["mode"], "digest")

        # Per-board Kanban rule
        st, _ = _req(self.base, "/api/rules/sources/kanban", method="POST", token=dev_tok, body={
            "kind": "board:hermes-inbox-android", "mode": "immediate",
        })
        self.assertEqual(st, 200)

        # Post a high-priority note via API -> triggers watch_tick + notification_event immediately
        st, note = _req(self.base, "/api/notes", method="POST", token=dev_tok, body={
            "title": "Backup verification failed", "body": "Checksum mismatch on snapshot", "level": "error",
        })
        self.assertEqual(st, 201)

        # Verify /api/summary, /api/jobs, /api/rules, /api/sync, /api/notifications, /api/items?view=results|activity
        st, summary = _req(self.base, "/api/summary", token=dev_tok)
        self.assertEqual(st, 200)
        self.assertIn("results", summary["views"])
        self.assertIn("activity", summary["views"])
        self.assertIn("notify", summary)

        st, jobs = _req(self.base, "/api/jobs", token=dev_tok)
        self.assertEqual(st, 200)
        self.assertEqual(len(jobs["jobs"]), 3)
        by_id = {j["id"]: j for j in jobs["jobs"]}
        self.assertTrue(by_id["job-local-clean"]["coverage_gap"])
        self.assertEqual(by_id["job-matrix-news"]["also_delivers_to"], ["matrix"])
        self.assertEqual(by_id["job-email-report"]["class_reason"], "side_channel_email")

        st, rules = _req(self.base, "/api/rules", token=dev_tok)
        self.assertEqual(st, 200)
        self.assertIn("digest_preview", rules)

        st, sync = _req(self.base, "/api/sync?since_rev=0", token=dev_tok)
        self.assertEqual(st, 200)
        self.assertGreaterEqual(len(sync["items"]), 4)
        self.assertTrue(all("lane" in it and "rev" in it for it in sync["items"]))

        st, notifs = _req(self.base, "/api/notifications?since=0", token=dev_tok)
        self.assertEqual(st, 200)
        self.assertGreaterEqual(len(notifs["events"]), 1)

        st, results_view = _req(self.base, "/api/items?view=results", token=dev_tok)
        self.assertEqual(st, 200)
        st, activity_view = _req(self.base, "/api/items?view=activity", token=dev_tok)
        self.assertEqual(st, 200)
        self.assertGreaterEqual(len(results_view["items"]), 2)
        self.assertGreaterEqual(len(activity_view["items"]), 1)

        st, sim = _req(self.base, "/api/rules/simulate", method="POST", token=dev_tok, body={
            "profile": "default", "job_id": "job-matrix-news", "outcome": "ok",
        })
        self.assertEqual(st, 200)
        self.assertEqual(sim["decision"], "held_digest")

        # SSE /api/events smoke test: receives event: hello and shuts down cleanly on broker notify
        sse_req = urllib.request.Request(
            self.base + "/api/events",
            headers={"Authorization": f"Bearer {dev_tok}", "Accept": "text/event-stream"},
        )
        with urllib.request.urlopen(sse_req, timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            self.assertIn("text/event-stream", resp.headers.get("Content-Type", ""))
            line1 = resp.readline().decode("utf-8")
            line2 = resp.readline().decode("utf-8")
            self.assertEqual(line1.strip(), "event: hello")
            self.assertTrue(line2.startswith("data: "))

        # Export sanitized golden fixtures when explicitly requested (tests stay read-only safe by default)
        if os.environ.get("HERMES_INBOX_WRITE_GOLDEN") == "1":
            out_dir = Path(os.environ.get("HERMES_INBOX_GOLDEN_DIR") or GOLDEN_DIR)
            out_dir.mkdir(parents=True, exist_ok=True)
            for fname, payload in [
                ("summary.json", summary),
                ("jobs.json", jobs),
                ("rules.json", rules),
                ("sync.json", sync),
                ("notifications.json", notifs),
                ("items_results.json", results_view),
                ("items_activity.json", activity_view),
                ("simulate.json", sim),
            ]:
                (out_dir / fname).write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")

    def test_out_of_process_cli_post_detected_by_watch_tick(self):
        # PRE-09: CLI `hermes-inbox post` runs in a separate subprocess -> watch_tick picks it up immediately
        env = dict(os.environ)
        env["HERMES_INBOX_DATA"] = str(self.db_path.parent)
        env["HERMES_HOME"] = str(self.root)
        env.pop("PYTHONPATH", None)
        proc = subprocess.run(
            [sys.executable, "-m", "hermes_inbox.cli", "post", "Disk alert", "-b", "Volume 95% full", "--level", "error"],
            cwd=str(Path(__file__).resolve().parent.parent),
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        out = json.loads(proc.stdout)
        self.assertTrue(out["ok"])
        self.assertTrue(self.app.watch_tick())
        conn = self.app.open_db()
        try:
            ev = conn.execute("SELECT decision, channel FROM notification_events WHERE item_id=?", (out["id"],)).fetchone()
            self.assertIsNotNone(ev)
            self.assertEqual((ev["decision"], ev["channel"]), ("push", "alerts_failures"))
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()

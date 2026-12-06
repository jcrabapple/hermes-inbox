"""Tests for first-class report/digest deliveries (source='delivery') and CLI/API ingress."""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from hermes_inbox import cli, deliveries, server, store
from hermes_inbox.notify import catalog, engine, lanes


class TestDeliveries(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db_path = self.root / "inbox.db"
        self.hermes = self.root / "hermes"
        (self.hermes / "cron").mkdir(parents=True)
        os.environ["HERMES_INBOX_DATA"] = str(self.root)
        os.environ["HERMES_INBOX_CONFIG"] = str(self.root / "cfg")
        os.environ["HERMES_INBOX_TOKEN"] = "test-master-token"

    def tearDown(self):
        for k in ("HERMES_INBOX_DATA", "HERMES_INBOX_CONFIG", "HERMES_INBOX_TOKEN"):
            os.environ.pop(k, None)
        self.tmp.cleanup()

    def test_unwrap_cron_response(self):
        wrapped = (
            "Cronjob Response: Weekly HN Report\n"
            "(job_id: 2af28ea3596d)\n"
            "-------------\n\n"
            "<h1>Weekly HN Digest</h1><p>Top 10 stories</p>\n\n"
            'To stop or manage this job, send me a new message (e.g. "stop reminder Weekly HN Report").'
        )
        name, jid, body = deliveries.unwrap_cron_response(wrapped)
        self.assertEqual(name, "Weekly HN Report")
        self.assertEqual(jid, "2af28ea3596d")
        self.assertEqual(body, "<h1>Weekly HN Digest</h1><p>Top 10 stories</p>")

    def test_html_ingest_extracts_clean_title_and_summary(self):
        conn = store.connect(self.db_path)
        try:
            html_doc = (
                "<!DOCTYPE html><html><head><title>Weekly HN Report — Dec 6</title>"
                "<style>body{color:#111;}</style></head>"
                "<body><h1>Weekly HN Report — Dec 6</h1>"
                "<p>1. Show HN: Local-first sync engine with 400 points.</p></body></html>"
            )
            res = deliveries.ingest_delivery(conn, {
                "html": html_doc,
                "category": "digest",
                "group": "Weekly HN Report",
                "job_id": "2af28ea3596d",
                "via": "hermes_cron",
            })
            conn.commit()
            row = conn.execute("SELECT * FROM items WHERE id=?", (res["id"],)).fetchone()
            self.assertEqual(row["source"], "delivery")
            self.assertEqual(row["status"], "digest")
            self.assertEqual(row["title"], "Weekly HN Report — Dec 6")
            self.assertIn("Local-first sync engine", row["summary"])
            self.assertNotIn("<style>", row["summary"])
            self.assertNotIn("<body>", row["summary"])
            extra = json.loads(row["extra"])
            self.assertEqual(extra["mime"], "text/html")
            self.assertEqual(extra["category"], "digest")
            self.assertEqual(extra["job_id"], "2af28ea3596d")
            self.assertEqual(lanes.item_lane(conn, res["id"]), "results")
            kind, sev, chan = engine.classify_item_outcome(dict(row))
            self.assertEqual((kind, sev, chan), ("delivery_digest", "info", "digests"))
        finally:
            conn.close()

    def test_catalog_hermes_inbox_target_avoids_cron_double_notify(self):
        cls = catalog.classify_job("hn1", {
            "name": "Weekly HN Report",
            "deliver": "hermes_inbox:digest",
            "schedule": {"kind": "cron", "expr": "0 8 * * 0"},
        })
        self.assertEqual(cls["inferred_class"], "explicit")
        self.assertEqual(cls["class_reason"], "deliver_hermes_inbox")
        self.assertEqual(cls["suggested_mode"], "failures")
        self.assertIn("hermes_inbox", cls["also_delivers_to"])

        pol = catalog.effective_job_policy(cls, None, {"default_mode": {"silent": "failures", "explicit": "immediate"}})
        self.assertEqual(pol["mode"], "failures")
        self.assertEqual(pol["mode_source"], "hermes_inbox")

    def test_http_api_deliveries_and_sync(self):
        app = server.App(self.db_path, self.hermes)
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(app))
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        try:
            body = json.dumps({
                "title": "Weekly New Music Digest",
                "markdown": "# New Albums\n\n- Album A\n- Album B",
                "category": "digest",
                "group": "Weekly New Music Digest",
                "via": "hermes_cron",
            }).encode("utf-8")
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/deliveries",
                data=body,
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "Authorization": "Bearer test-master-token",
                },
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                self.assertEqual(resp.status, 201)
                created = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(created["ok"])
            self.assertEqual(created["source"], "delivery")
            self.assertEqual(created["category"], "digest")

            # Verify /api/sync includes the delivery with category + mime metadata
            sreq = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/sync?since_rev=0&limit=50",
                headers={"Authorization": "Bearer test-master-token"},
            )
            with urllib.request.urlopen(sreq, timeout=10) as resp:
                synced = json.loads(resp.read().decode("utf-8"))
            matching = [i for i in synced["items"] if i["id"] == created["id"]]
            self.assertEqual(len(matching), 1)
            self.assertEqual(matching[0]["source"], "delivery")
            self.assertEqual(matching[0]["extra"]["category"], "digest")
            self.assertEqual(matching[0]["extra"]["mime"], "text/markdown")

            # Verify /api/summary counts deliveries separately
            sum_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/summary",
                headers={"Authorization": "Bearer test-master-token"},
            )
            with urllib.request.urlopen(sum_req, timeout=10) as resp:
                summary = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(summary["views"]["deliveries"], 1)
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_cli_deliver_html_file(self):
        html_file = self.root / "digest.html"
        html_file.write_text("<html><body><h1>Energy Snapshot</h1><p>Usage down 12%</p></body></html>", encoding="utf-8")
        cli.main(["deliver", "--file", str(html_file), "--category", "report", "--group", "Weekly Energy Snapshot"])
        conn = store.connect(self.db_path)
        try:
            row = conn.execute("SELECT * FROM items WHERE source='delivery'").fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row["title"], "Energy Snapshot")
            self.assertEqual(row["status"], "report")
            self.assertEqual(row["group_label"], "Weekly Energy Snapshot")
            extra = json.loads(row["extra"])
            self.assertEqual(extra["mime"], "text/html")
            self.assertEqual(extra["via"], "cli")
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()

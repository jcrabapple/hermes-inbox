"""Wave 1A tests: job class resolver (R0-R4), dual-lane SQL, and read-only invariant."""
from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from pathlib import Path

from hermes_inbox import indexer, retention, store
from hermes_inbox.notify import catalog, lanes


def _write_cron_run(home: Path, job_id: str, stamp: str, name: str, body: str, *, failed: bool = False) -> Path:
    d = home / "cron" / "output" / job_id
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{stamp}.md"
    if failed:
        text = f"# Cron Job: {name} (FAILED)\n**Job ID:** {job_id}\n**Run Time:** {stamp}\n\n## Error\n{body}\n"
    else:
        text = f"# Cron Job: {name}\n**Job ID:** {job_id}\n**Run Time:** {stamp}\n\n## Response\n{body}\n"
    p.write_text(text)
    old = time.time() - 60
    os.utime(p, (old, old))
    return p


class CatalogResolverTests(unittest.TestCase):
    def test_sep01_to_sep11_classification_rules(self):
        ops_rollback = {
            "j_ops_digest": {"deliver": "discord:123", "failure_deliver": None},
            "j_ops_quiet": {"deliver": "matrix:!abc", "failure_deliver": None},
            "j_ops_local_orig": {"deliver": "local", "failure_deliver": "discord"},
        }
        ops_modes = {
            "j_ops_digest": "digest",
            "j_ops_quiet": "quiet",
            "j_ops_local_orig": "digest",
        }

        # SEP-01: plain local -> silent/deliver_local/high
        c = catalog.classify_job("j_local", {"name": "Spend Refresh", "deliver": "local"})
        self.assertEqual((c["inferred_class"], c["class_reason"], c["class_confidence"]),
                         ("silent", "deliver_local", "high"))
        self.assertEqual(c["failure_lane"], "none")

        # SEP-02: falsy deliver (None, "", []) -> local
        for raw in (None, "", []):
            c = catalog.classify_job("j_falsy", {"name": "Cleanup", "deliver": raw})
            self.assertEqual((c["inferred_class"], c["deliver_norm"]), ("silent", "local"))

        # SEP-03: ops-pack demoted (digest) -> explicit/ops_pack_demoted/medium + suggested_mode=digest
        c = catalog.classify_job("j_ops_digest", {"name": "Backup", "deliver": "local"},
                                 ops_rollback=ops_rollback, ops_modes=ops_modes)
        self.assertEqual((c["inferred_class"], c["class_reason"], c["class_confidence"], c["suggested_mode"]),
                         ("explicit", "ops_pack_demoted", "medium", "digest"))

        # R1 refinement: ops-pack demoted with notifications.yaml mode=quiet stays silent/quiet
        c = catalog.classify_job("j_ops_quiet", {"name": "QuietJob", "deliver": "local"},
                                 ops_rollback=ops_rollback, ops_modes=ops_modes)
        self.assertEqual((c["inferred_class"], c["suggested_mode"]), ("silent", "quiet"))

        # R1: rollback entry whose saved deliver was already 'local' does not falsely promote
        c = catalog.classify_job("j_ops_local_orig", {"name": "WasLocal", "deliver": "local"},
                                 ops_rollback=ops_rollback, ops_modes=ops_modes)
        self.assertEqual(c["inferred_class"], "silent")

        # SEP-05: side-channel email detector (skills or prompt)
        c1 = catalog.classify_job("j_mail1", {"name": "Music", "deliver": "local", "skills": ["agentmail"]})
        c2 = catalog.classify_job("j_mail2", {"name": "HN", "deliver": "local", "prompt": "Use send_email tool"})
        self.assertEqual((c1["inferred_class"], c1["class_reason"], c1["class_confidence"]),
                         ("explicit", "side_channel_email", "medium"))
        self.assertEqual((c2["inferred_class"], c2["class_reason"]), ("explicit", "side_channel_email"))

        # SEP-06: no_agent/script with digest/report/summary name -> silent/low
        c = catalog.classify_job("j_script", {"name": "Weekly Energy Digest", "deliver": "local", "no_agent": True})
        self.assertEqual((c["inferred_class"], c["class_reason"], c["class_confidence"]),
                         ("silent", "deliver_local", "low"))

        # SEP-07: matrix/slack list or string -> explicit/deliver_external/high, room ID redacted
        c = catalog.classify_job("j_mat", {"name": "Alerts", "deliver": ["matrix:!secretroom:example.org", "slack:#ops"]})
        self.assertEqual((c["inferred_class"], c["class_reason"], c["class_confidence"]),
                         ("explicit", "deliver_external", "high"))
        self.assertEqual(c["also_delivers_to"], ["matrix", "slack"])
        self.assertFalse(c["delivers_to_inbox"])

        # SEP-08: matrix + Hermes core native inbox
        c = catalog.classify_job("j_mix", {"name": "HolyArrs", "deliver": "matrix:!room:example.org,inbox"})
        self.assertEqual((c["inferred_class"], c["class_reason"], c["also_delivers_to"], c["delivers_to_inbox"]),
                         ("explicit", "deliver_external", ["matrix"], True))

        # SEP-09: inbox only
        c = catalog.classify_job("j_inb", {"name": "NativeInbox", "deliver": "inbox"})
        self.assertEqual((c["inferred_class"], c["class_reason"], c["delivers_to_inbox"]),
                         ("explicit", "deliver_inbox", True))

        # SEP-10: origin / all / bot-chat
        self.assertEqual(catalog.classify_job("a", {"deliver": "origin"})["class_reason"], "deliver_origin")
        self.assertEqual(catalog.classify_job("b", {"deliver": "all"})["class_reason"], "deliver_origin")
        self.assertEqual(catalog.classify_job("c", {"deliver": "bot-chat:qa"})["class_reason"], "deliver_bot_chat")

        # SEP-11: unknown dict shape fails loud
        c = catalog.classify_job("j_bad", {"name": "Weird", "deliver": {"nested": 1}})
        self.assertEqual((c["inferred_class"], c["class_reason"], c["class_confidence"]),
                         ("explicit", "deliver_unknown", "low"))

        # SEP-19: failure_lane resolution
        self.assertEqual(catalog.resolve_failure_lane("local", "matrix:!ops"), "external")
        self.assertEqual(catalog.resolve_failure_lane("local", "local"), "local")
        self.assertEqual(catalog.resolve_failure_lane("local", None), "none")
        self.assertEqual(catalog.resolve_failure_lane("matrix:!room", None), "external")

    def test_sep04_corrupt_rollback_fail_soft_and_herald_annotation(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            ops_dir = home / "plugin-data" / "hermes-ops-pack"
            ops_dir.mkdir(parents=True)
            (ops_dir / "notify-rollback.json").write_text("{corrupt json")
            self.assertEqual(catalog.read_ops_pack_rollback(home), {})

            herald_dir = home / "plugin-data" / "herald-push"
            herald_dir.mkdir(parents=True)
            (herald_dir / "cron.json").write_text(json.dumps({
                "dev1": {"jobs": {"j1": "notify", "j2": "quiet"}, "default": "off"}
            }))
            self.assertEqual(catalog.read_herald_followed_jobs(home), {"j1"})

    def test_deleted_job_preserved_and_multi_profile_isolation_and_readonly(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "hermes"
            (root / "cron").mkdir(parents=True)
            (root / "profiles" / "voice" / "cron").mkdir(parents=True)

            (root / "cron" / "jobs.json").write_text(json.dumps({"jobs": [
                {"id": "job1", "name": "Local One", "deliver": "local", "enabled": True},
                {"id": "job_exp", "name": "Matrix One", "deliver": "matrix:!r:example.org", "enabled": True},
            ]}))
            (root / "profiles" / "voice" / "cron" / "jobs.json").write_text(json.dumps({"jobs": [
                {"id": "job1", "name": "Voice Matrix", "deliver": "matrix:!v:example.org", "enabled": True},
            ]}))
            _write_cron_run(root, "job1", "2026-12-06_08-00-00", "Local One", "Routine ok")
            _write_cron_run(root, "job_exp", "2026-12-06_08-05-00", "Matrix One", "Important report")
            _write_cron_run(root / "profiles" / "voice", "job1", "2026-12-06_08-10-00", "Voice Matrix", "Voice report")

            def snap(tree: Path) -> dict[str, tuple[int, int, int]]:
                out = {}
                for p in sorted(tree.rglob("*")):
                    st = p.stat()
                    out[str(p.relative_to(tree))] = (st.st_mtime_ns, st.st_ino, st.st_size)
                return out

            before = snap(root)
            conn = store.connect(Path(td) / "inbox.db")
            try:
                idx = indexer.Indexer(conn, root)
                counts = idx.run()
                self.assertEqual(set(counts.keys()), {"cron", "artifact", "kanban", "scheduler", "delegation", "process"})
                self.assertEqual(counts["cron"], 3)

                # Read-only guarantee on ~/.hermes
                self.assertEqual(before, snap(root))

                # Multi-profile isolation (SEP-25)
                rows = {
                    (r["profile"], r["group_key"]): lanes.item_lane(conn, r["id"])
                    for r in conn.execute("SELECT id, profile, group_key FROM items WHERE source='cron'")
                }
                self.assertEqual(rows[("default", "job1")], "activity")
                self.assertEqual(rows[("voice", "job1")], "results")
                self.assertEqual(rows[("default", "job_exp")], "results")

                # Remove job_exp from jobs.json -> removed_at set, historical item stays in results!
                (root / "cron" / "jobs.json").write_text(json.dumps({"jobs": [
                    {"id": "job1", "name": "Local One", "deliver": "local", "enabled": True},
                ]}))
                idx.run()
                cat = conn.execute("SELECT removed_at, inferred_class FROM job_catalog WHERE profile='default' AND job_id='job_exp'").fetchone()
                self.assertIsNotNone(cat["removed_at"])
                self.assertEqual(cat["inferred_class"], "explicit")
                exp_id = conn.execute("SELECT id FROM items WHERE profile='default' AND group_key='job_exp'").fetchone()[0]
                self.assertEqual(lanes.item_lane(conn, exp_id), "results")

                # User class override dynamically moves lane (SEP-24)
                j1_id = conn.execute("SELECT id FROM items WHERE profile='default' AND group_key='job1'").fetchone()[0]
                conn.execute(
                    "INSERT INTO job_rules(profile, job_id, class_override, mode, updated_at) VALUES('default','job1','explicit',NULL,?)",
                    (time.time(),),
                )
                conn.commit()
                self.assertEqual(lanes.item_lane(conn, j1_id), "results")
            finally:
                conn.close()

    def test_monotonic_rev_survives_retention_prune(self):
        with tempfile.TemporaryDirectory() as td:
            conn = store.connect(Path(td) / "inbox.db")
            try:
                old_ts = time.time() - 60 * 86400
                ids = []
                for i in range(5):
                    iid = store.insert_item(conn, {
                        "source": "cron", "source_ref": f"default:j/{i}",
                        "title": f"t{i}", "noise": True, "ts": old_ts,
                    })
                    ids.append(iid)
                conn.commit()
                max_rev_before = conn.execute("SELECT MAX(rev) FROM items").fetchone()[0]
                res = retention.prune(conn, quiet_days=30, keep_days=0)
                self.assertEqual(res["deleted"], 5)
                # Tombstones recorded item_id
                gone = {r[0] for r in conn.execute("SELECT item_id FROM tombstones")}
                self.assertEqual(gone, set(ids))
                # Inserting a new item after pruning highest-rev row MUST still get rev > max_rev_before
                new_id = store.insert_item(conn, {
                    "source": "note", "source_ref": "n1", "title": "After prune", "ts": time.time(),
                })
                conn.commit()
                new_rev = conn.execute("SELECT rev FROM items WHERE id=?", (new_id,)).fetchone()[0]
                self.assertGreater(new_rev, max_rev_before)
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()

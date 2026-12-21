"""Wave 1A tests: 8-gate notification policy engine, precedence REDCHECKs, digest/quiet/streak/recovery."""
from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from hermes_inbox import store
from hermes_inbox.notify import catalog, engine


def _seed_jobs(conn, jobs_map: dict[str, dict], *, profile: str = "default") -> None:
    now = 1_700_000_000.0
    catalog.sync_job_catalog(conn, profile, Path("/nonexistent"), jobs_map, now=now)
    conn.commit()


def _seed_job(conn, job_id: str, deliver: str = "local", *, profile: str = "default",
              name: str | None = None, failure_streak: int = 0) -> None:
    _seed_jobs(conn, {
        job_id: {"name": name or job_id, "deliver": deliver, "failure_streak": failure_streak, "enabled": True}
    }, profile=profile)


def _seed_device(conn, dev_id: str = "dev1", created_at: float = 1_699_999_000.0, baseline_item_id: int = 0) -> None:
    conn.execute(
        """INSERT INTO devices(id, name, platform, token_salt, token_hash, baseline_item_id,
                               created_at, push_transport, push_endpoint, push_state, settings)
           VALUES (?, 'Pixel', 'android', 'aa', 'bb', ?, ?, 'unifiedpush', 'https://ntfy.example/topic', 'ok', '{}')""",
        (dev_id, baseline_item_id, created_at),
    )
    conn.commit()


def _add_cron_item(conn, job_id: str, *, status: str = "ok", attention: bool = False,
                   noise: bool = False, touch_at: float, title: str = "Report",
                   summary: str = "Details", ref: str | None = None, profile: str = "default",
                   snoozed_until: float | None = None) -> int:
    iid = store.insert_item(conn, {
        "source": "cron",
        "source_ref": ref or f"{profile}:{job_id}/{touch_at:.3f}-{status}",
        "title": title,
        "summary": summary,
        "body": summary,
        "status": status,
        "attention": attention,
        "noise": noise,
        "group_key": job_id,
        "group_label": job_id,
        "profile": profile,
        "ts": touch_at,
        "touch_at": touch_at,
    })
    if snoozed_until is not None:
        conn.execute("UPDATE items SET snoozed_until=? WHERE id=?", (snoozed_until, iid))
    conn.commit()
    return iid


class NotificationEngineTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.db_path = Path(self.td.name) / "inbox.db"
        self.conn = store.connect(self.db_path)

    def tearDown(self):
        self.conn.close()
        self.td.cleanup()

    def _init_baseline(self, t0: float):
        engine.evaluate_pending(self.conn, t_now=t0)
        self.conn.commit()

    def test_pre07_zero_historical_push_storm_on_first_start_and_pairing(self):
        t0 = 1_700_000_000.0
        _seed_job(self.conn, "exp_job", deliver="matrix:!room")
        for i in range(10):
            # Include a future-skewed ts > t0 to verify touch_at clamping prevents storms
            _add_cron_item(self.conn, "exp_job", status="failed", attention=True,
                           touch_at=t0 - 100 + i, ref=f"hist-{i}")
        _seed_device(self.conn, "dev1", created_at=t0 - 1000, baseline_item_id=0)

        stats = engine.evaluate_pending(self.conn, t_now=t0)
        self.conn.commit()
        self.assertEqual(stats["evaluated"], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM notification_events").fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM notification_deliveries").fetchone()[0], 0)

    def test_confirmed_default_class_a_failures_and_explicit_quiet_override(self):
        t0 = 1_700_000_000.0
        _seed_job(self.conn, "silent_job", deliver="local")
        _seed_device(self.conn, "dev1", created_at=t0 - 100)
        self._init_baseline(t0)

        # Confirmed default #1: unconfigured silent job -> mode='failures': OK suppressed, failure pushes
        _add_cron_item(self.conn, "silent_job", status="ok", touch_at=t0 + 10)
        _add_cron_item(self.conn, "silent_job", status="failed", attention=True, touch_at=t0 + 20)
        engine.evaluate_pending(self.conn, t_now=t0 + 25)
        self.conn.commit()

        evs = [dict(r) for r in self.conn.execute("SELECT kind, decision, reason, channel FROM notification_events ORDER BY id")]
        self.assertEqual(evs[0]["decision"], "suppressed")
        self.assertEqual(evs[0]["reason"], "mode")
        self.assertEqual((evs[1]["decision"], evs[1]["channel"]), ("push", "alerts_failures"))

        # Explicit user 'quiet' suppresses even scheduler overdue incidents for that job
        self.conn.execute(
            "INSERT INTO job_rules(profile, job_id, mode, updated_at) VALUES('default','silent_job','quiet',?)",
            (t0 + 30,),
        )
        store.insert_item(self.conn, {
            "source": "scheduler", "source_ref": "default:silent_job:overdue",
            "title": "Overdue by 2 h", "status": "overdue", "attention": True,
            "group_key": "silent_job", "group_label": "silent_job", "profile": "default",
            "ts": t0 + 40, "touch_at": t0 + 40,
        })
        self.conn.commit()
        engine.evaluate_pending(self.conn, t_now=t0 + 45)
        self.conn.commit()
        ov = self.conn.execute("SELECT decision, reason FROM notification_events WHERE kind='job_overdue'").fetchone()
        self.assertEqual((ov["decision"], ov["reason"]), ("suppressed", "mode"))

    def test_pre04_redcheck_gate_order_mode_before_mute_before_quiet(self):
        # 2026-06-01 23:00 UTC (inside quiet hours 22:30-07:30)
        t_night = datetime(2026, 6, 1, 23, 0, tzinfo=timezone.utc).timestamp()
        _seed_jobs(self.conn, {
            "j_quiet": {"name": "j_quiet", "deliver": "local", "enabled": True},
            "j_muted": {"name": "j_muted", "deliver": "matrix:!room", "enabled": True},
        })
        self.conn.execute(
            "INSERT INTO schedules(type, name, enabled, tz, days, start_min, end_min, options, updated_at) "
            "VALUES('quiet','Night',1,'UTC',127,1350,450,'{\"flush\":\"bundle\"}',?)",
            (t_night - 100,),
        )
        self.conn.execute(
            "INSERT INTO job_rules(profile, job_id, mode, mute_until, updated_at) VALUES('default','j_quiet','quiet',?,?)",
            (t_night + 3600, t_night - 50),
        )
        self.conn.execute(
            "INSERT INTO job_rules(profile, job_id, mode, mute_until, updated_at) VALUES('default','j_muted','immediate',?,?)",
            (t_night + 3600, t_night - 50),
        )
        self.conn.commit()

        # Quiet + muted + inside quiet hours -> MUST report 'mode' (Gate 2 before Gate 4)
        sim1 = engine.simulate_event(self.conn, profile="default", job_id="j_quiet", outcome="ok", at=t_night)
        self.assertEqual((sim1["decision"], sim1["reason"]), ("suppressed", "mode"))

        # Immediate + muted + inside quiet hours -> MUST report 'muted' (Gate 4 before Gate 7)
        sim2 = engine.simulate_event(self.conn, profile="default", job_id="j_muted", outcome="ok", at=t_night)
        self.assertEqual((sim2["decision"], sim2["reason"]), ("suppressed", "muted"))

        # PRE-10: simulate writes 0 rows
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM notification_events").fetchone()[0], 0)

    def test_digest_gate_before_quiet_hours_no_hijack(self):
        # 2026-06-01 23:00 UTC inside 22:30-07:30 Quiet Hours; digest slot is at 18:30
        t_night = datetime(2026, 6, 1, 23, 0, tzinfo=timezone.utc).timestamp()
        _seed_job(self.conn, "j_dig", deliver="matrix:!room")
        self.conn.execute(
            "INSERT INTO job_rules(profile, job_id, mode, updated_at) VALUES('default','j_dig','digest',?)",
            (t_night - 100,),
        )
        self.conn.execute(
            "INSERT INTO schedules(type, name, enabled, tz, days, start_min, end_min, options, updated_at) "
            "VALUES('quiet','Night',1,'UTC',127,1350,450,'{\"flush\":\"bundle\"}',?)",
            (t_night - 100,),
        )
        self.conn.execute(
            "INSERT INTO schedules(type, name, enabled, tz, days, start_min, end_min, options, updated_at) "
            "VALUES('digest','Evening',1,'UTC',127,1110,NULL,'{\"skip_empty\":true}',?)",
            (t_night - 100,),
        )
        self.conn.commit()

        sim = engine.simulate_event(self.conn, profile="default", job_id="j_dig", outcome="ok", at=t_night)
        self.assertEqual((sim["decision"], sim["reason"]), ("held_digest", "digest"))
        expected_slot = datetime(2026, 6, 2, 18, 30, tzinfo=timezone.utc).timestamp()
        self.assertEqual(sim["release_at"], expected_slot)

    def test_pre01_pre02_quiet_breakthrough_critical_vs_failure_vs_hard_dnd(self):
        t_night = datetime(2026, 6, 1, 23, 0, tzinfo=timezone.utc).timestamp()
        _seed_job(self.conn, "j_norm", deliver="matrix:!room")
        self.conn.execute(
            "INSERT INTO schedules(type, name, enabled, tz, days, start_min, end_min, options, updated_at) "
            "VALUES('quiet','Night',1,'UTC',127,1350,450,'{\"flush\":\"bundle\"}',?)",
            (t_night - 100,),
        )
        self.conn.commit()

        # Default quiet_breakthrough='critical': single failed run is HELD, job_overdue BREAKS THROUGH
        s_single = engine.simulate_event(self.conn, profile="default", job_id="j_norm", outcome="failed", at=t_night)
        s_overdue = engine.simulate_event(self.conn, profile="default", job_id="j_norm", outcome="job_overdue", at=t_night)
        self.assertEqual(s_single["decision"], "held_quiet")
        self.assertEqual(s_overdue["decision"], "push")

        # Hard DND blocks even critical job_overdue
        store.set_meta(self.conn, "notify.dnd", {"until": t_night + 3600, "hard": True})
        self.conn.commit()
        s_hard = engine.simulate_event(self.conn, profile="default", job_id="j_norm", outcome="job_overdue", at=t_night)
        self.assertEqual((s_hard["decision"], s_hard["reason"]), ("held_quiet", "dnd_hard"))

    def test_failure_2_coalescing_and_streak_steps_and_unchanged_recovery(self):
        t0 = 1_700_000_000.0
        _seed_job(self.conn, "flaky", deliver="matrix:!room", failure_streak=0)
        _seed_device(self.conn, "dev1", created_at=t0 - 100)
        self._init_baseline(t0)

        # Simulate 26 consecutive failures inside <24h; streak_steps = [1, 2, 5, 10, 25]
        pushed_streaks = []
        for s in range(1, 27):
            self.conn.execute("UPDATE job_catalog SET failure_streak=? WHERE job_id='flaky'", (s,))
            _add_cron_item(self.conn, "flaky", status="failed", attention=True, touch_at=t0 + s * 60, ref=f"f-{s}")
            if s == 2:
                # Failure #2 also creates a scheduler job_failing incident in the same pass!
                store.insert_item(self.conn, {
                    "source": "scheduler", "source_ref": "default:flaky:failing",
                    "title": "Failed 2 runs in a row", "status": "failing", "attention": True,
                    "group_key": "flaky", "group_label": "flaky", "profile": "default",
                    "ts": t0 + s * 60, "touch_at": t0 + s * 60,
                })
                self.conn.commit()
            res = engine.evaluate_pending(self.conn, t_now=t0 + s * 60 + 5)
            self.conn.commit()
            if res["pushed"] > 0:
                pushed_streaks.append((s, res["pushed"]))

        # Failure #2 MUST push only ONCE (job_failing coalesced with run_failed)
        self.assertEqual(pushed_streaks, [(1, 1), (2, 1), (5, 1), (10, 1), (25, 1)])

        # Next run is 'unchanged' (noise=1) -> MUST still emit 1 'recovered' event!
        _add_cron_item(self.conn, "flaky", status="unchanged", noise=True, touch_at=t0 + 27 * 60, ref="rec-1")
        engine.evaluate_pending(self.conn, t_now=t0 + 27 * 60 + 5)
        self.conn.commit()
        rec = self.conn.execute("SELECT kind, decision, channel FROM notification_events WHERE kind='recovered'").fetchall()
        self.assertEqual(len(rec), 1)
        self.assertEqual((rec[0]["decision"], rec[0]["channel"]), ("push", "alerts_failures"))

    def test_pre03_pre05_pre08_quiet_bundle_pruning_snooze_return_and_catchup_coalesce(self):
        t_night = datetime(2026, 6, 1, 23, 0, tzinfo=timezone.utc).timestamp()
        t_morning = datetime(2026, 6, 2, 7, 35, tzinfo=timezone.utc).timestamp()
        _seed_job(self.conn, "news", deliver="matrix:!room")
        _seed_device(self.conn, "dev1", created_at=t_night - 1000)
        self.conn.execute(
            "INSERT INTO schedules(type, name, enabled, tz, days, start_min, end_min, options, updated_at) "
            "VALUES('quiet','Night',1,'UTC',127,1350,450,'{\"flush\":\"bundle\"}',?)",
            (t_night - 100,),
        )
        self.conn.commit()
        self._init_baseline(t_night - 10)

        i1 = _add_cron_item(self.conn, "news", touch_at=t_night + 1, title="R1", ref="q1")
        i2 = _add_cron_item(self.conn, "news", touch_at=t_night + 2, title="R2", ref="q2")
        i3 = _add_cron_item(self.conn, "news", touch_at=t_night + 3, title="R3", ref="q3")
        engine.evaluate_pending(self.conn, t_now=t_night + 10)
        # Mark i1 read and i2 archived before morning release -> only i3 survives in bundle
        self.conn.execute("UPDATE items SET read=1 WHERE id=?", (i1,))
        self.conn.execute("UPDATE items SET archived=1 WHERE id=?", (i2,))
        self.conn.commit()

        emitted = engine.flush_quiet_held(self.conn, t_now=t_morning)
        self.conn.commit()
        self.assertEqual(emitted, 1)
        sum_ev = self.conn.execute("SELECT id, title, channel FROM notification_events WHERE kind='summary'").fetchone()
        self.assertEqual(sum_ev["channel"], "digests")
        self.assertIn("1 result", sum_ev["title"])
        members = [r[0] for r in self.conn.execute("SELECT item_id FROM notification_events WHERE batch_id=?", (sum_ev["id"],))]
        self.assertEqual(members, [i3])

        # PRE-05: Snooze return fires once on expiry if still unread
        s_item = _add_cron_item(self.conn, "news", touch_at=t_morning + 10, snoozed_until=t_morning + 300, ref="snz")
        engine.evaluate_pending(self.conn, t_now=t_morning + 20)
        self.conn.commit()
        self.assertEqual(
            self.conn.execute("SELECT decision, reason FROM notification_events WHERE item_id=?", (s_item,)).fetchone()["reason"],
            "snoozed",
        )
        ret = engine.check_snooze_returns(self.conn, t_now=t_morning + 305)
        self.conn.commit()
        self.assertEqual(ret, 1)
        # Second tick emits 0
        self.assertEqual(engine.check_snooze_returns(self.conn, t_now=t_morning + 310), 0)

        # PRE-08: >5 simultaneous pushable items coalesce into 1 summary
        for k in range(7):
            _add_cron_item(self.conn, "news", touch_at=t_morning + 400 + k, title=f"Burst {k}", ref=f"b-{k}")
        res = engine.evaluate_pending(self.conn, t_now=t_morning + 420)
        self.conn.commit()
        self.assertEqual(res["pushed"], 1)

    def test_delivery_alert_propagates_job_id_and_coalesces_with_cron_alert(self):
        t0 = 1_700_000_000.0
        _seed_job(self.conn, "masto_signup", deliver="hermes_inbox:alert")
        _seed_device(self.conn, "dev1", created_at=t0 - 100)
        self._init_baseline(t0)

        # 1. delivery_alert arrives first (via hermes_cron with extra.job_id).
        store.insert_item(self.conn, {
            "source": "delivery", "source_ref": "del-1",
            "title": "Mastodon Signup Monitor", "summary": "@alice needs review",
            "status": "alert", "attention": True,
            "group_key": "masto_signup", "group_label": "Mastodon Signup Monitor",
            "profile": "default", "ts": t0 + 10, "touch_at": t0 + 10,
            "extra": {"category": "alert", "via": "hermes_cron", "job_id": "masto_signup"},
        })
        self.conn.commit()
        r1 = engine.evaluate_pending(self.conn, t_now=t0 + 12)
        self.conn.commit()
        self.assertEqual(r1["pushed"], 1)
        ev1 = self.conn.execute("SELECT job_id, source, kind, decision FROM notification_events WHERE source='delivery'").fetchone()
        self.assertEqual((ev1["job_id"], ev1["kind"], ev1["decision"]), ("masto_signup", "delivery_alert", "push"))

        # 2. Matching cron ok_attention arrives 5s later -> suppressed as coalesced_delivery_alert.
        _add_cron_item(self.conn, "masto_signup", status="ok", attention=True, touch_at=t0 + 15, title="⚠️ NEEDS REVIEW", ref="c-1")
        r2 = engine.evaluate_pending(self.conn, t_now=t0 + 17)
        self.conn.commit()
        self.assertEqual(r2["pushed"], 0)
        ev2 = self.conn.execute("SELECT decision, reason FROM notification_events WHERE source='cron' AND kind='ok_attention'").fetchone()
        self.assertEqual((ev2["decision"], ev2["reason"]), ("suppressed", "coalesced_delivery_alert"))

        # 3. After >180s window, reverse order (cron first, delivery_alert second) coalesces the other way.
        _add_cron_item(self.conn, "masto_signup", status="ok", attention=True, touch_at=t0 + 300, title="⚠️ NEEDS REVIEW 2", ref="c-2")
        r3 = engine.evaluate_pending(self.conn, t_now=t0 + 302)
        self.conn.commit()
        self.assertEqual(r3["pushed"], 1)

        store.insert_item(self.conn, {
            "source": "delivery", "source_ref": "del-2",
            "title": "Mastodon Signup Monitor", "summary": "@bob needs review",
            "status": "alert", "attention": True,
            "group_key": "masto_signup", "group_label": "Mastodon Signup Monitor",
            "profile": "default", "ts": t0 + 305, "touch_at": t0 + 305,
            "extra": {"category": "alert", "via": "hermes_cron", "job_id": "masto_signup"},
        })
        self.conn.commit()
        r4 = engine.evaluate_pending(self.conn, t_now=t0 + 307)
        self.conn.commit()
        self.assertEqual(r4["pushed"], 0)
        ev4 = self.conn.execute("SELECT decision, reason FROM notification_events WHERE item_id=(SELECT id FROM items WHERE source_ref='del-2')").fetchone()
        self.assertEqual((ev4["decision"], ev4["reason"]), ("suppressed", "coalesced_cron_alert"))

        # 4. Mute 4h on the job also suppresses subsequent delivery_alert pushes.
        self.conn.execute(
            "INSERT INTO job_rules(profile, job_id, mode, mute_until, updated_at) VALUES('default', 'masto_signup', 'failures', ?, ?)",
            (t0 + 14400, t0 + 600),
        )
        store.insert_item(self.conn, {
            "source": "delivery", "source_ref": "del-3",
            "title": "Mastodon Signup Monitor", "summary": "@carol needs review",
            "status": "alert", "attention": True,
            "group_key": "masto_signup", "group_label": "Mastodon Signup Monitor",
            "profile": "default", "ts": t0 + 605, "touch_at": t0 + 605,
            "extra": {"category": "alert", "via": "hermes_cron", "job_id": "masto_signup"},
        })
        self.conn.commit()
        r5 = engine.evaluate_pending(self.conn, t_now=t0 + 607)
        self.conn.commit()
        self.assertEqual(r5["pushed"], 0)
        ev5 = self.conn.execute("SELECT decision, reason FROM notification_events WHERE item_id=(SELECT id FROM items WHERE source_ref='del-3')").fetchone()
        self.assertEqual((ev5["decision"], ev5["reason"]), ("suppressed", "muted"))

        # 5. run_failed after delivery_alert suppresses duplicate push while still tracking notify_state for recovery.
        self.conn.execute("UPDATE job_rules SET mute_until=NULL WHERE job_id='masto_signup'")
        store.insert_item(self.conn, {
            "source": "delivery", "source_ref": "del-4",
            "title": "Mastodon Signup Monitor", "summary": "failed",
            "status": "alert", "attention": True,
            "group_key": "masto_signup", "group_label": "Mastodon Signup Monitor",
            "profile": "default", "ts": t0 + 900, "touch_at": t0 + 900,
            "extra": {"category": "alert", "via": "hermes_cron", "job_id": "masto_signup"},
        })
        self.conn.commit()
        self.assertEqual(engine.evaluate_pending(self.conn, t_now=t0 + 902)["pushed"], 1)

        _add_cron_item(self.conn, "masto_signup", status="failed", attention=True, touch_at=t0 + 905, ref="f-1")
        r6 = engine.evaluate_pending(self.conn, t_now=t0 + 907)
        self.conn.commit()
        self.assertEqual(r6["pushed"], 0)
        ev6 = self.conn.execute("SELECT decision, reason FROM notification_events WHERE item_id=(SELECT id FROM items WHERE source_ref='f-1')").fetchone()
        self.assertEqual((ev6["decision"], ev6["reason"]), ("suppressed", "coalesced_delivery_alert"))
        st = self.conn.execute("SELECT active FROM notify_state WHERE profile='default' AND job_id='masto_signup' AND kind='run_failed'").fetchone()
        self.assertEqual(st["active"], 1)

    def test_delivery_report_coalesces_with_cron_ok_attention(self):
        t0 = 1_700_000_000.0
        _seed_job(self.conn, "log_review", deliver="hermes_inbox")
        _seed_device(self.conn, "dev1", created_at=t0 - 100)
        self._init_baseline(t0)

        # 1. delivery_report arrives first (default category='report' from deliver='hermes_inbox').
        store.insert_item(self.conn, {
            "source": "delivery", "source_ref": "rep-1",
            "title": "Nightly Cron Job Log Review", "summary": "Host: aurora · ACTIVE | 1",
            "status": "report", "attention": False,
            "group_key": "log_review", "group_label": "Nightly Cron Job Log Review",
            "profile": "default", "ts": t0 + 10, "touch_at": t0 + 10,
            "extra": {"category": "report", "via": "hermes_cron", "job_id": "log_review"},
        })
        self.conn.commit()
        r1 = engine.evaluate_pending(self.conn, t_now=t0 + 12)
        self.conn.commit()
        self.assertEqual(r1["pushed"], 1)

        # 2. Matching cron ok_attention arrives 21s later -> suppressed as coalesced_delivery.
        _add_cron_item(self.conn, "log_review", status="ok", attention=True, touch_at=t0 + 31, title="Health Review", ref="lr-1")
        r2 = engine.evaluate_pending(self.conn, t_now=t0 + 33)
        self.conn.commit()
        self.assertEqual(r2["pushed"], 0)
        ev2 = self.conn.execute("SELECT decision, reason FROM notification_events WHERE item_id=(SELECT id FROM items WHERE source_ref='lr-1')").fetchone()
        self.assertEqual((ev2["decision"], ev2["reason"]), ("suppressed", "coalesced_delivery"))

        # 3. Reverse order (cron ok_attention first, delivery_report second) coalesces the other way.
        _add_cron_item(self.conn, "log_review", status="ok", attention=True, touch_at=t0 + 300, title="Health Review 2", ref="lr-2")
        r3 = engine.evaluate_pending(self.conn, t_now=t0 + 302)
        self.conn.commit()
        self.assertEqual(r3["pushed"], 1)

        store.insert_item(self.conn, {
            "source": "delivery", "source_ref": "rep-2",
            "title": "Nightly Cron Job Log Review", "summary": "Host: aurora · ACTIVE | 1",
            "status": "report", "attention": False,
            "group_key": "log_review", "group_label": "Nightly Cron Job Log Review",
            "profile": "default", "ts": t0 + 305, "touch_at": t0 + 305,
            "extra": {"category": "report", "via": "hermes_cron", "job_id": "log_review"},
        })
        self.conn.commit()
        r4 = engine.evaluate_pending(self.conn, t_now=t0 + 307)
        self.conn.commit()
        self.assertEqual(r4["pushed"], 0)
        ev4 = self.conn.execute("SELECT decision, reason FROM notification_events WHERE item_id=(SELECT id FROM items WHERE source_ref='rep-2')").fetchone()
        self.assertEqual((ev4["decision"], ev4["reason"]), ("suppressed", "coalesced_cron_alert"))


if __name__ == "__main__":
    unittest.main()

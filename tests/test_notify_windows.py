"""Wave 1A tests: 1440-minute x 7-day quiet/digest sweeps, midnight wrap, and DST transitions."""
from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from hermes_inbox.notify import windows


class ScheduleWindowsTests(unittest.TestCase):
    def test_daytime_1440min_7day_sweep(self):
        sched = {
            "id": 1, "type": "quiet", "name": "Work", "enabled": True,
            "tz": "UTC", "days": 127, "start_min": 540, "end_min": 1020,
        }
        # Start Monday 2026-01-05 00:00 UTC
        base = datetime(2026, 1, 5, 0, 0, tzinfo=timezone.utc)
        for day in range(7):
            for m in range(1440):
                dt = base + timedelta(days=day, minutes=m)
                active, rel = windows.quiet_window_state(sched, dt.timestamp())
                expected = 540 <= m < 1020
                self.assertEqual(active, expected, f"day={day} min={m}")
                if active:
                    exp_rel = (base + timedelta(days=day, minutes=1020)).timestamp()
                    self.assertEqual(rel, exp_rel)

    def test_midnight_wrap_1440min_7day_sweep_and_weekday_rollover(self):
        # Mon-Fri (bits 0..4 = 0b0011111 = 31) 22:30 -> 07:30
        sched = {
            "id": 2, "type": "quiet", "name": "Weeknights", "enabled": True,
            "tz": "UTC", "days": 0b0011111, "start_min": 1350, "end_min": 450,
        }
        base = datetime(2026, 1, 5, 0, 0, tzinfo=timezone.utc)  # Monday
        for day in range(7):
            today_bit = 1 << day
            yday_bit = 1 << ((day - 1) % 7)
            for m in range(1440):
                dt = base + timedelta(days=day, minutes=m)
                active, rel = windows.quiet_window_state(sched, dt.timestamp())
                expected = bool(((31 & today_bit) and m >= 1350) or ((31 & yday_bit) and m < 450))
                self.assertEqual(active, expected, f"day={day} min={m}")
                if active:
                    exp_day = day + 1 if m >= 1350 else day
                    exp_rel = (base + timedelta(days=exp_day, minutes=450)).timestamp()
                    self.assertEqual(rel, exp_rel)

        # Spot-check Saturday 03:00 (active: Friday's wrap) vs Saturday 23:00 (inactive) vs Sunday 03:00 (inactive)
        sat_0300 = datetime(2026, 1, 10, 3, 0, tzinfo=timezone.utc)
        sat_2300 = datetime(2026, 1, 10, 23, 0, tzinfo=timezone.utc)
        sun_0300 = datetime(2026, 1, 11, 3, 0, tzinfo=timezone.utc)
        self.assertTrue(windows.quiet_window_state(sched, sat_0300.timestamp())[0])
        self.assertFalse(windows.quiet_window_state(sched, sat_2300.timestamp())[0])
        self.assertFalse(windows.quiet_window_state(sched, sun_0300.timestamp())[0])

    def test_dst_spring_forward_and_fall_back_america_new_york(self):
        ny = ZoneInfo("America/New_York")
        quiet = {
            "id": 3, "type": "quiet", "name": "Night", "enabled": True,
            "tz": "America/New_York", "days": 127, "start_min": 1350, "end_min": 450,
        }
        # Spring forward: 2026-03-08 02:00 jumps to 03:00 EDT (-04:00)
        start_sf = datetime(2026, 3, 7, 22, 30, tzinfo=ny)
        active, rel = windows.quiet_window_state(quiet, start_sf.timestamp())
        self.assertTrue(active)
        expected_end_sf = datetime(2026, 3, 8, 7, 30, tzinfo=ny)
        self.assertEqual(rel, expected_end_sf.timestamp())
        self.assertEqual(rel - start_sf.timestamp(), 8 * 3600)  # 8 real hours, not 9

        # Nonexistent gap digest slot at 02:30 on 2026-03-08 resolves cleanly post-gap without crash/loop
        gap_digest = {
            "id": 4, "type": "digest", "name": "Gap", "enabled": True,
            "tz": "America/New_York", "days": 127, "start_min": 150, "end_min": None, "last_fired_slot": None,
        }
        rel_gap, _ = windows.next_digest_release([gap_digest], datetime(2026, 3, 8, 1, 0, tzinfo=ny).timestamp())
        self.assertIsNotNone(rel_gap)
        gap_dt = datetime.fromtimestamp(rel_gap, ny)
        self.assertEqual((gap_dt.year, gap_dt.month, gap_dt.day, gap_dt.hour), (2026, 3, 8, 3))

        # Fall back: 2026-11-01 01:00..01:59 occurs twice; quiet window is 10 real hours
        start_fb = datetime(2026, 10, 31, 22, 30, tzinfo=ny)
        active_fb, rel_fb = windows.quiet_window_state(quiet, start_fb.timestamp())
        self.assertTrue(active_fb)
        expected_end_fb = datetime(2026, 11, 1, 7, 30, tzinfo=ny)
        self.assertEqual(rel_fb, expected_end_fb.timestamp())
        self.assertEqual(rel_fb - start_fb.timestamp(), 10 * 3600)

        # Fall-back digest slot at 01:30 fires once on fold=0 and not again on fold=1 once last_fired_slot set
        fb_digest = {
            "id": 5, "type": "digest", "name": "Early", "enabled": True,
            "tz": "America/New_York", "days": 127, "start_min": 90, "end_min": None, "last_fired_slot": None,
        }
        fold0 = datetime(2026, 11, 1, 1, 31, tzinfo=ny, fold=0)
        fold1 = datetime(2026, 11, 1, 1, 31, tzinfo=ny, fold=1)
        skey = windows.due_digest_slot(fb_digest, fold0.timestamp())
        self.assertEqual(skey, "2026-11-01T01:30")
        fb_digest["last_fired_slot"] = skey
        self.assertIsNone(windows.due_digest_slot(fb_digest, fold0.timestamp() + 30))
        self.assertIsNone(windows.due_digest_slot(fb_digest, fold1.timestamp()))

    def test_multi_timezone_and_fixed_offset_and_validation(self):
        for tz_name in ("UTC", "America/New_York", "Europe/Berlin", "Asia/Tokyo", "Pacific/Auckland"):
            tz, degraded = windows.load_tz(tz_name)
            self.assertFalse(degraded)
            self.assertIsNotNone(tz)

        tz_off, degraded = windows.load_tz("-05:00")
        self.assertTrue(degraded)
        self.assertIsNotNone(tz_off)

        with self.assertRaises(ValueError):
            windows.load_tz("Mars/Olympus")
        with self.assertRaises(ValueError):
            windows.validate_schedule_fields("quiet", "UTC", 127, 600, 600)
        with self.assertRaises(ValueError):
            windows.validate_schedule_fields("quiet", "UTC", 127, -1, 600)
        with self.assertRaises(ValueError):
            windows.validate_schedule_fields("quiet", "UTC", 127, 0, 1440)

    def test_two_digest_slots_1440min_sweep(self):
        slots = [
            {"id": 10, "type": "digest", "name": "AM", "enabled": True, "tz": "UTC", "days": 127, "start_min": 480, "end_min": None},
            {"id": 11, "type": "digest", "name": "PM", "enabled": True, "tz": "UTC", "days": 127, "start_min": 1110, "end_min": None},
        ]
        base = datetime(2026, 6, 1, 0, 0, tzinfo=timezone.utc)
        for m in range(1440):
            t = (base + timedelta(minutes=m)).timestamp()
            rel, sched = windows.next_digest_release(slots, t)
            self.assertIsNotNone(rel)
            if m < 480:
                self.assertEqual(rel, (base + timedelta(minutes=480)).timestamp())
                self.assertEqual(sched["id"], 10)
            elif m < 1110:
                self.assertEqual(rel, (base + timedelta(minutes=1110)).timestamp())
                self.assertEqual(sched["id"], 11)
            else:
                self.assertEqual(rel, (base + timedelta(days=1, minutes=480)).timestamp())
                self.assertEqual(sched["id"], 10)


if __name__ == "__main__":
    unittest.main()

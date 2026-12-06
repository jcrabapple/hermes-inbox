"""Timezone-aware Quiet Hours and Digest delivery window evaluation.

Supports:
- Half-open local minute intervals [start_min, end_min)
- Midnight wrapping (start_min > end_min) with yesterday_bit weekday rollover
- IANA ZoneInfo with fold=0 DST gap/fold handling
- Fixed-offset fallback (+HH:MM / -HH:MM) with tz_degraded indicator
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

OFFSET_RE = re.compile(r"^([+-])(\d{2}):(\d{2})$")


def load_tz(tz_name: str) -> tuple[tzinfo, bool]:
    """Return (tzinfo, degraded). Raises ValueError on invalid tz string."""
    if not isinstance(tz_name, str) or not tz_name.strip():
        raise ValueError("timezone is required")
    name = tz_name.strip()
    if name.upper() == "UTC":
        return timezone.utc, False
    m = OFFSET_RE.fullmatch(name)
    if m:
        sign = 1 if m.group(1) == "+" else -1
        hh, mm = int(m.group(2)), int(m.group(3))
        if hh > 14 or mm >= 60:
            raise ValueError(f"invalid fixed offset: {name!r}")
        return timezone(timedelta(minutes=sign * (hh * 60 + mm))), True
    try:
        return ZoneInfo(name), False
    except ZoneInfoNotFoundError as exc:
        raise ValueError(f"unknown timezone: {name!r}") from exc


def validate_schedule_fields(
    sched_type: str,
    tz_name: str,
    days: int,
    start_min: int,
    end_min: int | None,
) -> tuple[tzinfo, bool]:
    """Validate schedule payload fields; raise ValueError on invalid values."""
    if sched_type not in ("quiet", "digest"):
        raise ValueError("schedule type must be 'quiet' or 'digest'")
    tz, degraded = load_tz(tz_name)
    if not isinstance(days, int) or isinstance(days, bool) or days < 0 or days > 127:
        raise ValueError("days must be an integer bitmask 0..127")
    if not isinstance(start_min, int) or isinstance(start_min, bool) or not (0 <= start_min <= 1439):
        raise ValueError("start_min must be an integer 0..1439")
    if sched_type == "quiet":
        if not isinstance(end_min, int) or isinstance(end_min, bool) or not (0 <= end_min <= 1439):
            raise ValueError("end_min must be an integer 0..1439 for quiet schedules")
        if start_min == end_min:
            raise ValueError("start_min and end_min must differ for quiet schedules")
    else:
        if end_min is not None:
            if not isinstance(end_min, int) or isinstance(end_min, bool) or not (0 <= end_min <= 1439):
                raise ValueError("end_min must be null or 0..1439")
    return tz, degraded


def _local_wall_to_epoch(year: int, month: int, day: int, minute: int, tz: tzinfo) -> float:
    """Convert a local (date, minute-of-day) to UTC epoch with DST gap/fold determinism.

    - Repeated times (fall-back fold): picks fold=0 (first occurrence).
    - Nonexistent times (spring-forward gap, e.g. 02:30 -> 03:30 EDT): detects the
      round-trip jump and advances to the exact valid post-gap instant.
    """
    hh, mm = divmod(minute, 60)
    naive = datetime(year, month, day, hh, mm, 0, tzinfo=tz, fold=0)
    utc_dt = naive.astimezone(timezone.utc)
    rt = utc_dt.astimezone(tz)
    if (rt.year, rt.month, rt.day, rt.hour, rt.minute) != (year, month, day, hh, mm):
        # Nonexistent DST spring-forward gap: find the exact post-gap minute where
        # the wall clock first exists >= requested (year, month, day, hh, mm).
        # Step forward from utc_dt - 2h in 1-minute increments (at most 180 steps)
        # to locate the exact transition instant safely.
        probe = utc_dt - timedelta(hours=2)
        target = (year, month, day, hh, mm)
        for _ in range(240):
            local_p = probe.astimezone(tz)
            if (local_p.year, local_p.month, local_p.day, local_p.hour, local_p.minute) >= target:
                return probe.timestamp()
            probe += timedelta(minutes=1)
    return utc_dt.timestamp()


def quiet_window_state(sched: dict, now: float) -> tuple[bool, float | None]:
    """Evaluate one quiet schedule at *now*.

    Returns (is_active, release_at_epoch_if_active).
    """
    if not sched.get("enabled", True) or sched.get("type") != "quiet":
        return False, None
    days = int(sched.get("days", 127))
    if days == 0:
        return False, None
    start_min = int(sched["start_min"])
    end_min = int(sched["end_min"])
    if start_min == end_min:
        return False, None

    tz, _ = load_tz(sched["tz"])
    local_dt = datetime.fromtimestamp(now, tz)
    cur_min = local_dt.hour * 60 + local_dt.minute
    today_bit = 1 << local_dt.weekday()
    yesterday_bit = 1 << ((local_dt.weekday() - 1) % 7)

    if start_min < end_min:
        # Same-day window [start_min, end_min)
        if (days & today_bit) and start_min <= cur_min < end_min:
            rel = _local_wall_to_epoch(local_dt.year, local_dt.month, local_dt.day, end_min, tz)
            return True, rel
        return False, None

    # Midnight-wrapping window: [start_min, 1440) on today_bit OR [0, end_min) on yesterday_bit
    if (days & today_bit) and cur_min >= start_min:
        nxt = local_dt.date() + timedelta(days=1)
        rel = _local_wall_to_epoch(nxt.year, nxt.month, nxt.day, end_min, tz)
        return True, rel
    if (days & yesterday_bit) and cur_min < end_min:
        d = local_dt.date()
        rel = _local_wall_to_epoch(d.year, d.month, d.day, end_min, tz)
        return True, rel
    return False, None


def active_quiet_release(schedules: list[dict], now: float) -> tuple[bool, float | None, dict | None]:
    """Check all enabled quiet schedules; if active, return (True, latest_release_at, winning_sched)."""
    best_rel: float | None = None
    best_sched: dict | None = None
    for s in schedules:
        if s.get("type") != "quiet" or not s.get("enabled", True):
            continue
        active, rel = quiet_window_state(s, now)
        if active and rel is not None:
            if best_rel is None or rel > best_rel:
                best_rel = rel
                best_sched = s
    if best_rel is None:
        return False, None, None
    return True, best_rel, best_sched


def slot_key_for_date(date_obj, start_min: int) -> str:
    hh, mm = divmod(start_min, 60)
    return f"{date_obj.year:04d}-{date_obj.month:02d}-{date_obj.day:02d}T{hh:02d}:{mm:02d}"


def next_digest_release(
    schedules: list[dict],
    now: float,
    *,
    slot_id: int | None = None,
) -> tuple[float | None, dict | None]:
    """Return (next_release_epoch, schedule) strictly after *now* across enabled digest slots."""
    best_epoch: float | None = None
    best_sched: dict | None = None
    for s in schedules:
        if s.get("type") != "digest" or not s.get("enabled", True):
            continue
        if slot_id is not None and s.get("id") != slot_id:
            continue
        days = int(s.get("days", 127))
        if days == 0:
            continue
        start_min = int(s["start_min"])
        tz, _ = load_tz(s["tz"])
        local_dt = datetime.fromtimestamp(now, tz)
        base_date = local_dt.date()
        for offset in range(8):
            cand_date = base_date + timedelta(days=offset)
            if not (days & (1 << cand_date.weekday())):
                continue
            cand_epoch = _local_wall_to_epoch(cand_date.year, cand_date.month, cand_date.day, start_min, tz)
            if cand_epoch > now:
                if best_epoch is None or cand_epoch < best_epoch:
                    best_epoch = cand_epoch
                    best_sched = s
                break
    return best_epoch, best_sched


def due_digest_slot(sched: dict, now: float) -> str | None:
    """Return the slot key ('YYYY-MM-DDTHH:MM') if this digest slot is due at *now* and unfired.

    Fires once per calendar slot (fold=0) as long as `now >= slot_epoch` and within
    a 15-minute catch-up window after the slot time, and `sched['last_fired_slot'] != slot_key`.
    """
    if not sched.get("enabled", True) or sched.get("type") != "digest":
        return None
    days = int(sched.get("days", 127))
    if days == 0:
        return None
    start_min = int(sched["start_min"])
    tz, _ = load_tz(sched["tz"])
    local_dt = datetime.fromtimestamp(now, tz)
    last_fired = sched.get("last_fired_slot")

    # Check today and yesterday (in case a slot at 23:55 is checked at 00:02).
    for offset in (0, -1):
        cand_date = local_dt.date() + timedelta(days=offset)
        if not (days & (1 << cand_date.weekday())):
            continue
        slot_epoch = _local_wall_to_epoch(cand_date.year, cand_date.month, cand_date.day, start_min, tz)
        if slot_epoch <= now < slot_epoch + 900:
            skey = slot_key_for_date(cand_date, start_min)
            if skey != last_fired:
                return skey
    return None

"""Notification rules, job catalog, schedule windows, SSE, devices, and optional WebPush."""
from __future__ import annotations

CHANNELS = (
    "alerts_failures",
    "cron_results",
    "digests",
    "artifacts_files",
    "sync_health",
)

SILENT_MODES = ("quiet", "failures", "all")
EXPLICIT_MODES = ("immediate", "digest", "failures", "inbox_only", "quiet")
SOURCE_MODES = ("immediate", "digest", "inbox_only", "quiet")

SEVERITY_ORDER = {
    "info": 0,
    "attention": 1,
    "failure": 2,
    "critical": 3,
}

DEFAULT_GLOBAL_CONFIG = {
    "enabled": True,
    "quiet_breakthrough": "critical",
    "digest_failures_immediate": True,
    "rate_limit_per_hour": 12,
    "streak_steps": [1, 2, 5, 10, 25],
    "streak_repeat_every": 50,
    "renotify_after_hours": 24,
    "stale_after_s": {"info": 1800, "attention": 3600, "failure": 43200},
    "catchup_coalesce_over": 5,
    "notify_recovery": True,
    "snooze_return_push": True,
    "push_content": "full",
    "default_mode": {"silent": "failures", "explicit": "immediate"},
}

# Changelog

All notable changes to Hermes Inbox. Versions follow [Semantic Versioning](https://semver.org).

## 2.7.0 (2026-12-06)

### Added
- **Notification rules, dual lanes, mobile device pairing, SSE, delta sync, and optional UnifiedPush (`hermes_inbox/notify/`).**
  - Strictly preserves read-only access to `~/.hermes` and `dependencies = []` in `pyproject.toml`; adds optional `[push]` extra (`cryptography>=42`) for RFC 8291 (`aes128gcm`) encrypted UnifiedPush payloads with automatic 49-byte stdlib HMAC wake-tickle fallback (never plaintext).
  - Layered job-class resolver (`R0` user override > `R1` `hermes-ops-pack` rollback/mode hint > `R2` external `deliver` tokens > `R3` email side-channel detector > `R4` silent local default) into `job_catalog`, plus query-time `results` and `activity` lanes alongside all existing web views.
  - Deterministic 8-gate notification engine (baseline/stale + catch-up coalescing, mode + recovery-before-noise, item snooze + `snooze_return`, job/global mute, failure streak dedup + Failure #2 coalescing, Digest before Quiet Hours, IANA `ZoneInfo` midnight-wrapping Quiet Hours + DST-safe `fold=0` + `critical` breakthrough / hard DND, rate limit + 5-channel device fan-out).
  - Single-use 5-minute pairing codes (`POST /api/devices/pair`, `hermes-inbox pair-qr`) minting scoped revocable device tokens (`hi_<id>_<secret>`), enriched N+1-free `/api/jobs`, `/api/rules*`, `/api/notifications*`, monotonic-rev `/api/sync`, and 25s-keepalive `/api/events` SSE.
  - Scope Guard amended to permit one internal subpackage `hermes_inbox/notify/` and optional `[push]` extra with no new web nav destinations.

## 2.6.0 (2026-11-09)

### Added
- **Orphaned background processes, a sixth source.** `processes.json` checkpoints the
  processes that had not exited when it was written; a crashed owner stops rewriting it, so
  entries can outlive their PIDs. Any host entry whose PID is gone, or whose PID has been
  recycled (kernel start time no longer matches `host_start_time`), becomes an item with the
  command, working directory, age, output log and whether completion notification was on.
  Sandboxed PIDs, entries with a recorded `.exit` marker and processes started less than two
  minutes ago are left alone. Items resolve when the registry entry disappears. Absent or
  unreadable `processes.json` leaves existing items untouched.
- **Source health in the footer.** Each index pass records `read` / `absent` /
  `unreadable (why)` per store per profile, stored in `last_index.sources` and exposed by
  `/api/summary`. The sidebar shows "Couldn't read …" in the warning colour when any store
  failed, with profile, store and reason in the tooltip. A store that opened but has no table
  yet now counts as empty rather than unreadable, so a fresh profile does not raise a false
  alarm. A corrupt `state.db` no longer aborts the index pass either: the artifact reader
  reports it and the rest of the pass finishes.
- `tests/test_v7.py` covers the PID probe (gone / recycled / running / sandboxed), the grace
  and exit-marker rules, index lifecycle, and the health map (88 tests total).

## 2.5.0 (2026-11-09)

### Added
- **Paused jobs, the third job-health incident.** `hermes cron pause` writes
  `enabled=False, state='paused', paused_at, paused_reason`, so a paused job used to look
  exactly like one deliberately disabled and never appeared anywhere. Job health now opens
  one item per paused job: the reason is the subject ("Paused: waiting on the API key") and
  the item is flagged for attention, while a pause with no recorded reason still appears in
  the inbox but stays out of Needs attention. The body shows when it was paused, the
  schedule, the last run and status, and any failure streak from before the pause. Resuming
  the job resolves and archives the item; pausing it again reopens it unread.
- Paused jobs are excluded from the overdue and failing checks: a job that will not run
  cannot be late, and its old failure streak is history rather than a live problem.
- Demo fixture gains one paused job; `tests/test_v6.py` covers the reader and index
  lifecycle (71 tests total).

## 2.4.0 (2026-11-09)

### Added
- **Lost delegation results, a fifth source.** Async delegations can finish and still have
  their result never reach the conversation that asked for them. `async_delegations` in
  every profile's `state.db` is now read for terminal delegations whose result was dropped
  after failed deliveries, or that are still pending ten minutes after the child exited.
  The item carries the goal and the child's own summary, so the answer is readable without
  re-running the work, plus delivery attempts, the origin session and transcript paths.
  Items resolve and archive themselves when delivery lands or the record is pruned, and a
  later loss reopens them unread. An absent `state.db` or a missing table means the profile
  never delegated; an unreadable one is skipped without resolving anything, so a transient
  lock cannot tidy away a real loss.
- Undelivered results are exempt from the 48-hour first-index backfill: a lost result is a
  discrete failure, not the routine volume that rule exists to absorb, so an old one still
  starts unread.
- `_index_scheduler` and the new source share one `_sync_incidents` upsert/resolve path.
- The demo fixture gains one dropped delegation, and `tests/test_v5.py` covers the reader
  and the index lifecycle (63 tests total).

## 2.3.0 (2026-11-09)

### Added
- **Job health, a fourth source.** The inbox only sees runs that wrote an output file, so
  a job that never fired was invisible. `cron/jobs.json` is now read for the scheduler's
  own view: `next_run_at` more than an hour past (three intervals for fast interval jobs),
  or `failure_streak` of two or more, opens one item per broken job. The ref is stable per
  (job, problem), so an ongoing incident stays one item that keeps its original start time
  rather than one per index pass; when the job recovers, is disabled or removed, the item
  archives itself with a `Resolved` note, and a later outage reopens it as unread.
  Disabled and paused jobs are ignored, and unparseable timestamps are skipped.
- **Snooze.** A third triage state beside read and archive: postpone an item for an hour,
  until tomorrow 9am or a week (`b`, or the clock button in the reader). Snoozed items drop
  out of the inbox, attention and starred views and out of every badge, appear under a new
  Snoozed view, and return on their own when the time passes. `POST /api/items/<id>` takes
  `snoozed_until` (epoch seconds, or `null` to bring an item back); a past time is rejected.
  The reader offers "Bring back now" and every snooze has an Undo.

## 2.2.0 (2026-11-02)

### Added
- **Profile filter.** Once more than one profile has cron activity, a chip row at the top
  of the list scopes any view (and its exports and bulk actions) to one profile. The row
  stays hidden while only the default profile has cron jobs. Demo data now includes a
  second profile so the feature is visible in screenshots.

## 2.1.0 (2026-11-02)

### Added
- **What changed since the last run.** The reader can show a line diff of a run against
  the previous run of the same job (context lines, added/removed highlighted), computed
  server-side by `GET /api/items/<id>`. Runs with no changes show nothing new.
- **Live refresh.** `GET /api/pulse` fingerprints every watched source (mtime/size of
  cron output, `jobs.json`, `state.db`, kanban databases) and the web UI polls it every
  5 seconds while visible; a full index pass runs only when something changed, so new
  items appear within seconds. The 60-second background pass remains as a backstop.
- **Profiles.** Cron jobs, artifacts and kanban data from every Hermes profile
  (`~/.hermes/profiles/*`) are indexed alongside the default home, tagged with the
  profile name in the UI and filterable with the existing `profile` parameter.
  Retired (`profiles/.deleted`) and duplicate (`profiles/default`) directories are skipped.
- **`hermes-inbox doctor`** checks the Hermes home, every profile's cron and state
  databases, the inbox database (with an integrity check), token file permissions and
  environment variables, and exits 1 on failure.

### Fixed
- Alert emoji (⚠ 🚨 ❌ 🔴) now count as an attention signal only when one leads one of the
  first six lines of a report. Reports *about* other jobs that quote ⚠/🔴 deep in their
  bodies (log reviews, health digests) no longer get flagged.
- The reader no longer prints the subject twice when the agent wrapped the title into a
  longer first body line ("Title — more text").

## 2.0.0 (2026-11-02)

### Added
- **Model and cost per run.** Scheduled runs are matched to their Hermes cron session (by
  job title and finish time, following compression continuations). Each run gets its model,
  provider, tokens (input, cached, output, reasoning), API calls, duration and cost,
  including auxiliary models such as compression. Costs are marked as estimated or
  billed, depending on what Hermes recorded.
- **Usage & storage page** (`#/usage`, sidebar and the phone's More menu): total spend,
  cost per day, per job and per model for 7, 30, 90 days or all time, plus database size,
  item counts and the retention policy.
- **Cost line on job views:** what a job has cost across its priced runs, and the models
  it used.
- **Retention.** An hourly cleanup deletes quiet runs older than
  `HERMES_INBOX_KEEP_QUIET_DAYS` (default 30) and, optionally, every unstarred item older
  than `HERMES_INBOX_KEEP_DAYS`. Starred items are never deleted. Pruned runs are
  tombstoned so the indexer doesn't bring them back from cron output still on disk.
- **Export** of any view as JSON (full items) or CSV (one row per item, with model and
  cost columns), from a menu in the list header, the Usage page, `hermes-inbox export`
  or `GET /api/export`.
- CLI: `hermes-inbox usage`, `hermes-inbox prune`, `hermes-inbox export`.
- API: `GET /api/usage`, `GET /api/export`, `POST /api/prune`. List items carry `model`
  and `cost_usd`, and job lists return `group_usage`.
- Demo data includes cron session costs.

### Changed
- **Quiet runs older than 30 days are now deleted by default.** Set
  `HERMES_INBOX_KEEP_QUIET_DAYS=0` to keep the 1.x behaviour of keeping everything.
- The database gains `model`, `cost_usd`, `tokens_in` and `tokens_out` columns and a
  `tombstones` table. The migration runs automatically on first start and is additive.

## 1.0.0 (2026-11-02)

First stable release.

### Sources
- **Scheduled runs** from `cron/output/<job>/*.md` in the Hermes home and every profile.
  Recognises agent runs, `no_agent` script jobs, script-gate skips and failures (both the
  `## Error` section and the `(FAILED)` title).
- **Artifacts** from `MEDIA:` and `::preview{file=…}` lines in assistant messages across
  every profile's `state.db`, plus kanban run artifacts and task attachments. One item per
  file; re-shares merge, and a real edit brings it back as unread. Scratch and temp paths
  never resurface just because something overwrote them.
- **Kanban** worker runs from `kanban.db` and every board under `kanban/boards/`, labelled
  with the board's display name.
- **Notes** posted with `hermes-inbox post` or `POST /api/notes`.

### Triage
- Inbox, Needs attention, Starred, Everything and Archive views. The sidebar lists jobs
  with unread or flagged items first, then kanban boards.
- Skipped, `[SILENT]` and unchanged runs stay out of the inbox. Runs count as unchanged
  when the output matches the previous run with digits ignored.
- Flags failures, blocked or abandoned kanban tasks, and reports that open with
  DEGRADED / FAILED / "action needed" / "needs your decision" or warning emoji. Negations
  don't count, and repeats of the same alert go quiet.
- Full-text search (SQLite FTS5), bulk mark-read, star, archive with Undo.

### Interface
- Three-pane desktop layout with keyboard shortcuts.
- Phone layout with a bottom tab bar, a bottom action bar in the reader, swipe to
  read/archive, 44px touch targets, safe-area insets and scroll restore. Installable as
  a home-screen app.
- Dark theme by default, light theme on demand, both checked to WCAG AA (body text AAA)
  by `tools/contrast.py`.
- Inline previews for Markdown, images, PDFs, sandboxed HTML, audio, video, text and code.

### Operations
- Python standard library only. Installs with pipx or runs from a clone.
- Token login with an HMAC session cookie. File serving is allowlisted by the database,
  HTML/SVG are served sandboxed, and the database and token are owner-only.
- XDG data and config paths, environment overrides, a systemd user unit, and a demo data
  generator (`tools/demo_home.py`).

<div align="center">

<img src="hermes_inbox/static/icon.svg" alt="" width="72">

# Hermes Inbox

**One inbox for everything your [Hermes Agent](https://github.com/NousResearch/hermes-agent) does.**

Cron results, files the agent hands you in chat, kanban hand-offs and your own notes, in a fast mail-style web app that works just as well on your phone. It also shows what each scheduled job costs you.

[![Tests](https://github.com/jcrabapple/hermes-inbox/actions/workflows/tests.yml/badge.svg)](https://github.com/jcrabapple/hermes-inbox/actions/workflows/tests.yml)
![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-3776AB?logo=python&logoColor=white)
![No dependencies](https://img.shields.io/badge/dependencies-none-2f4a8a)
![License: MIT](https://img.shields.io/badge/license-MIT-lightgrey)

</div>

![Desktop, dark theme](docs/screenshots/desktop-dark.png)

<p align="center">
  <img src="docs/screenshots/phone-usage-dark.png" alt="Usage page on a phone: cost per day and per job" width="260">
  <img src="docs/screenshots/phone-list-dark.png" alt="Phone inbox, dark theme" width="260">
  <img src="docs/screenshots/phone-item-dark.png" alt="Phone reading view with bottom actions" width="260">
  <img src="docs/screenshots/phone-list-light.png" alt="Phone, light theme" width="260">
</p>

<sub>Screenshots use the bundled demo data (`tools/demo_home.py`); nothing in them is real.</sub>

## Why

A busy Hermes setup produces a lot: dozens of scheduled jobs, reports, alerts, files
shared across Telegram, Discord, the desktop app and the CLI, plus kanban workers handing
tasks back and forth. That output ends up scattered across chat channels and
`~/.hermes/cron/output`, and Hermes rotates both. Hermes Inbox gathers all of it in one
place, keeps its own copy, and lets you triage it like email: read, star, archive, search.

## What lands in it

| Source | Read from | One item per |
|---|---|---|
| **Scheduled runs** | `cron/output/<job>/*.md` in your Hermes home and every profile | run |
| **Artifacts** | `MEDIA:<path>` and `::preview{file=…}` in assistant messages (`state.db`, every profile), kanban artifacts and task attachments | file (re-shares merge; an edited file comes back unread) |
| **Kanban** | finished `task_runs` across `kanban.db` and `kanban/boards/*/kanban.db` | worker run |
| **Job health** | `cron/jobs.json` in every profile: `next_run_at`, `failure_streak`, `paused_at`, `paused_reason` | broken or paused job, not broken run |
| **Delegations** | `async_delegations` in every profile's `state.db` | result that never reached its chat |
| **Processes** | `processes.json` in every profile | background process left in the registry after it died |
| **Notes** | `hermes-inbox post …` or `POST /api/notes` from any script | note |
| **Deliveries** | `hermes-inbox deliver …`, `POST /api/deliveries`, or the bundled `hermes-inbox-delivery` Hermes Agent plugin | delivered HTML/Markdown digest or report |

Hermes databases are opened **read-only**. Nothing under your Hermes home is ever written.

## Features

- **Noise control.** Runs skipped by a script gate, `[SILENT]` runs, and runs whose output
  matches the previous run (ignoring timestamps and counters) stay out of the inbox. They're
  still visible inside each job.
- **What changed since the last run.** Every run can show a line diff against the previous
  run of the same job, so a monitoring report that grew one line shows you that line.
- **Job health.** The inbox only sees runs that wrote a file, so a job that stopped firing
  is invisible. Job health reads `jobs.json` and opens one item per broken job: overdue
  (`next_run_at` an hour past, or three intervals for fast jobs), two or more failures in a
  row, or paused. A pause sets `enabled=False`, so it would otherwise look like a deliberate
  disable: the pause reason becomes the subject and is flagged for attention, while a pause
  with no reason stays quiet in the inbox. The item keeps its original start time instead of
  piling up a copy per index pass, and archives itself with a "Resolved" note when the job
  recovers, is resumed, disabled, or deleted. For jobs with no recorded run, this is the
  only way the inbox learns they exist.
- **Snooze.** Postpone an item for an hour, until tomorrow morning or a week, and it leaves
  every view until then (there is a Snoozed view, and items come back on their own). Unlike
  archive, a snooze changes nothing about the item; unlike read, it does not pretend you
  looked at it.
- **Lost delegation results.** An async delegation can finish and still have its result
  never reach the conversation that asked for it, either because delivery was dropped after
  repeated attempts or because it is still pending long after the child exited. Those items
  carry the goal and the child's own summary, so the answer is readable without re-running
  the work. They resolve and archive themselves if delivery lands later, and an unreadable
  `state.db` never resolves one: a transient lock must not tidy away a real loss. Unlike
  every other source, an old undelivered result is not filed as read on first index, since
  the 48-hour backfill rule exists to absorb routine volume, not discrete failures.
- **Orphaned background processes.** `processes.json` is a checkpoint of processes that had
  not exited when it was written, and a crashed owner stops rewriting it. Any entry whose
  host PID is gone, or whose PID has since been recycled by another process, becomes an
  item with the command, working directory, age and output log. Sandboxed PIDs (which mean
  nothing outside their environment), entries with a recorded exit marker, and processes
  that started seconds ago are left alone, and the item clears itself when the registry is
  rewritten.
- **It says when it could not look.** Every index pass records how each store read
  (`jobs.json`, `state.db`, `kanban.db`, `processes.json`), and the sidebar footer names any
  that failed, with the reason in the tooltip. A corrupt database or an unreadable job queue
  otherwise looks exactly like a quiet day. A store that opened fine but has no table yet
  counts as empty, not broken.
- **Every profile, one inbox.** Cron jobs, artifacts and state from all Hermes profiles
  (`~/.hermes/profiles/*`) are indexed alongside the default home and tagged with the
  profile name. Once a second profile has cron activity, a filter row appears at the top
  of the inbox to scope the feed to one profile.
- **Needs attention.** Failed runs, blocked or abandoned kanban tasks, and reports that open
  with DEGRADED, FAILED, "action needed", "needs your decision" or a leading warning emoji
  are flagged. Negations like "no action needed" aren't. In a streak of identical alerts only
  the first one is flagged.
- **Rich previews.** Markdown rendered, images, PDFs, HTML (sandboxed), audio/video,
  text and code, with Open and Download.
- **Model and cost per run.** Each scheduled run shows the model, tokens (in, cached, out,
  reasoning), duration and cost, including auxiliary calls like compression, read from
  Hermes' own session records. The **Usage** page totals cost per job, per model and per
  day for 7, 30 or 90 days, and each job's view shows what it has cost so far.
- **Retention and export.** Quiet runs are deleted after 30 days by default and starred
  items never are. Both windows are configurable. Export any view as JSON or CSV from the
  web app, the CLI or the API.
- **Live refresh.** The browser fingerprints the sources every few seconds and the server
  re-indexes only when one actually changed, so new items appear within seconds without
  busy-polling.
- **Full-text search** (SQLite FTS5) over everything, including runs whose output files
  Hermes has since deleted.
- **Phone-first UI.** Bottom tab bar, bottom action bar in the reader, swipe right to toggle
  read, swipe left to archive (with Undo), 44px touch targets, safe-area aware. Installable
  to the home screen.
- **Dark by default, light on demand.** Every text/surface pair in both themes passes WCAG
  AA (body text passes AAA), checked by `tools/contrast.py` in CI.
- **Keyboard on desktop.** `j`/`k` move, `e` archive, `s` star, `u` unread, `/` search,
  `Shift+I` mark the view read.
- **Zero dependencies.** Python standard library on the server, vanilla JS in the browser
  (marked and DOMPurify vendored).

## Quick start

Requires Python 3.10+ with SQLite FTS5 (standard in python.org builds and every major
Linux distro) on the machine where Hermes runs.

```bash
pipx install git+https://github.com/jcrabapple/hermes-inbox.git
hermes-inbox serve            # http://127.0.0.1:8941
hermes-inbox token --show     # the login token (generated on first run)
```

Or straight from a clone, no install:

```bash
git clone https://github.com/jcrabapple/hermes-inbox.git && cd hermes-inbox
python3 -m hermes_inbox serve
```

The first index pass takes a few seconds. Anything older than 48 hours is filed as read
so you start with recent activity, not months of backlog. After that it checks for new
items every 60 seconds.

### Try it with demo data

```bash
python3 tools/demo_home.py /tmp/hermes-demo
HERMES_INBOX_DATA=/tmp/hermes-demo/inbox HERMES_INBOX_TOKEN=demo \
  python3 -m hermes_inbox --hermes-home /tmp/hermes-demo serve --port 8950
# open http://127.0.0.1:8950 and sign in with "demo"
```

## Configuration

Everything is optional.

| Variable / flag | Default | Purpose |
|---|---|---|
| `--hermes-home`, `HERMES_HOME` | `~/.hermes` | Hermes home to index (profiles under `profiles/` are picked up automatically) |
| `--host`, `HERMES_INBOX_HOST` | `127.0.0.1` | Bind address |
| `--port`, `HERMES_INBOX_PORT` | `8941` | Port |
| `HERMES_INBOX_DATA` | `$XDG_DATA_HOME/hermes-inbox` | Where `inbox.db` lives (mode 600) |
| `HERMES_INBOX_CONFIG` | `$XDG_CONFIG_HOME/hermes-inbox` | Where the `token` file lives (mode 600) |
| `HERMES_INBOX_TOKEN` | *(token file)* | Use this token instead of the file |
| `HERMES_INBOX_INTERVAL` | `60` | Seconds between index passes |
| `HERMES_INBOX_KEEP_QUIET_DAYS` | `30` | Delete quiet runs (skipped, silent, unchanged) older than this. `0` keeps them forever |
| `HERMES_INBOX_KEEP_DAYS` | `0` | Delete every unstarred item older than this. `0` keeps them forever |

## Running it as a service

`deploy/hermes-inbox.service` is a systemd **user** unit:

```bash
cp deploy/hermes-inbox.service ~/.config/systemd/user/
# edit WorkingDirectory/ExecStart to match how you installed it
systemctl --user daemon-reload && systemctl --user enable --now hermes-inbox
```

### Reaching it from your phone

The inbox holds copies of your agent's reports and the files it shared with you, so keep
it private. In order of preference:

1. **A private network** (Tailscale, WireGuard): leave it bound to `127.0.0.1` and use
   `tailscale serve`, or bind to the tailnet address.
2. **A tunnel with an access layer** (Cloudflare Tunnel plus Cloudflare Access, or any
   reverse proxy with SSO in front).
3. **A plain HTTPS reverse proxy or tunnel.** The app's own token login is the only
   lock then. The token is 256 bits of randomness, so guessing it isn't practical, but
   don't skip TLS.

Example Cloudflare Tunnel ingress:

```yaml
ingress:
  - hostname: inbox.example.com
    service: http://127.0.0.1:8941
  - service: http_status:404
```

## Posting your own notes

Anything without a better home (script alerts, deploy notices, reminders) can go into the
inbox:

```bash
hermes-inbox post "Disk almost full" -b "/var at 91%" --level attention --group "Disk watch"
echo "**v1.4** is live" | hermes-inbox post "Deploy finished" - --link https://example.com/releases
```

Or over HTTP with the token:

```bash
curl -H "Authorization: Bearer $(hermes-inbox token --show)" \
     -H 'Content-Type: application/json' \
     -d '{"title":"Deploy finished","body":"**v1.4** is live","level":"info","group":"Deploys"}' \
     http://127.0.0.1:8941/api/notes
```

`level` is `info`, `attention`, `warning` or `error`; anything other than `info` shows
under Needs attention.

## Android App & Direct Hermes Cron Delivery

For native Android notifications, Quiet Hours, Digest windows, per-job rules, and a dedicated **Digests** reading tab, pair the standalone FOSS Android client **[hermes-inbox-android](https://github.com/jcrabapple/hermes-inbox-android)** with this server (`v2.7.0+`).

1. **Optional E2EE push extra:** Install with `pipx install "hermes-inbox[push] @ git+https://github.com/jcrabapple/hermes-inbox.git"` (adds `cryptography>=42` for RFC 8291 `aes128gcm` UnifiedPush payloads; without it, push falls back to stdlib HMAC wake-tickles).
2. **Pair your phone:** Mint a 5-minute single-use pairing code (your master token never enters the phone):
   ```bash
   hermes-inbox pair-qr --url https://inbox.example.com
   ```
3. **Deliver full HTML/Markdown digests directly from Hermes Agent (optional):**
   The bundled [`plugin/`](plugin/) directory provides a Hermes Agent platform adapter (`hermes_inbox`) and agent tool (`hermes_inbox_deliver`) so cron jobs can deliver full reports into the dedicated **Digests** section instead of only logging delivery confirmations:
   ```bash
   ln -sfn /path/to/hermes-inbox/plugin ~/.hermes/plugins/hermes-inbox-delivery
   hermes plugins enable hermes-inbox-delivery
   printf '\nHERMES_INBOX_URL=http://127.0.0.1:8941\nHERMES_INBOX_HOME_CHANNEL=report\n' >> ~/.hermes/.env
   ```
   The plugin auto-reads `~/.config/hermes-inbox/token` if `HERMES_INBOX_TOKEN` is unset. Then route any cron job or script directly:
   ```bash
   hermes cron edit <job_id> --deliver hermes_inbox:digest
   # Or from any script:
   hermes-inbox deliver "Weekly HN Report" --file ./digest.html --html --category digest --group "Weekly HN Report"
   ```

## HTTP API

Authenticate with `Authorization: Bearer <token>` or the session cookie. Writes need a
JSON body.

| Method | Path | |
|---|---|---|
| `GET` | `/api/summary` | Counts per view, source and job; the last index pass, including how each store read |
| `GET` | `/api/items?view=&source=&group=&profile=&q=&ftype=&noise=1&before=` | Paged list. `view`: `inbox`, `attention`, `starred`, `snoozed`, `all`, `archive` |
| `GET` | `/api/items/<id>` | One item with its full body |
| `GET` | `/api/items/<id>/file[?download=1]` | An artifact's file (only paths the agent published) |
| `POST` | `/api/items/<id>` | `{"read": bool, "starred": bool, "archived": bool, "snoozed_until": epoch}`. `snoozed_until: null` brings it back; a past time is rejected |
| `POST` | `/api/bulk` | `{"action": "read"\|"unread"\|"archive"\|"unarchive", "ids": [...] \| "filter": {...}}` |
| `POST` | `/api/notes` | Create a note |
| `POST` | `/api/deliveries` | Ingest a rich HTML/Markdown digest or report (`source=delivery`) |
| `POST` | `/api/devices/pair` | Exchange a single-use `pair_code` for a scoped mobile device token |
| `GET` | `/api/sync?since_rev=0&limit=200` | Monotonic delta sync for mobile clients |
| `GET` | `/api/events` | Server-Sent Events (SSE) live update stream |
| `GET`/`POST` | `/api/rules`, `/api/rules/jobs/<profile>/<id>`, `/api/rules/mute` | Inspect or update Quiet Hours, Digests, global mute, and per-job notification rules |
| `POST` | `/api/reindex` | Index now |
| `GET` | `/api/jobs` | Cron jobs from every profile's `jobs.json` |
| `GET` | `/api/usage?days=30` | Cost and tokens per job, model and day, plus storage and retention status (`days=0` for all time) |
| `GET` | `/api/export?format=json\|csv&view=&source=&group=&q=` | Download items matching the same filters as `/api/items`. CSV leaves out bodies unless `body=1` |
| `POST` | `/api/prune` | Apply the retention policy now (`{"dry_run": true}` to preview) |

## CLI

```
hermes-inbox [--hermes-home DIR] serve [--host H] [--port P]
hermes-inbox index          one index pass, prints how many new items it found
hermes-inbox post TITLE [-b BODY | -] [--level L] [--group NAME] [--link URL]
hermes-inbox deliver [TITLE] [-b BODY | -f FILE | -] [--html|--markdown] [--category digest|report|briefing|alert] [--group NAME]
hermes-inbox pair-qr [--url https://your-host]       mint a 5-minute single-use mobile pairing code
hermes-inbox devices list | revoke DEVICE_ID         manage paired mobile devices
hermes-inbox rules show | set-job | mute-all | flush-digest
hermes-inbox stats          item counts per source
hermes-inbox doctor         check sources, database and config; exit 1 on failure
hermes-inbox retitle        recompute run subjects after changing the subject rules
hermes-inbox token [--show] where the login token lives, or the token itself
hermes-inbox usage [--days 30]                       cost and models per scheduled job
hermes-inbox prune [--dry-run] [--quiet-days N] [--keep-days N]
hermes-inbox export [--format json|csv] [--view all] [--source cron] [--group JOB] [--since 30d] [-o FILE]
```

## Cost data: what to expect

![Usage page: cost per day, per job and per model](docs/screenshots/desktop-usage-dark.png)

Hermes records token counts and an estimated cost (or the provider's actual bill, when it
reports one) on each cron session, and prunes cron sessions after about a week. Hermes
Inbox matches each run to its session as soon as the run lands and keeps the numbers, so
**costs build up from the day you install it**. Runs that were already older than
Hermes' session retention show as having no cost data. Script-only jobs and runs skipped
by a script gate never call a model, so they have no cost.

## Security

- **Login.** One random token per install. The session cookie is an HMAC of it (HttpOnly,
  SameSite=Lax, Secure behind HTTPS). To rotate, delete the token file and restart; every
  session is signed out.
- **File access.** Files are allowlisted by the database. Only paths the agent itself
  published (assistant `MEDIA:` lines, kanban artifacts) can be served. Paths users paste
  into chat are not.
- **Untrusted content.** HTML and SVG artifacts are served with
  `Content-Security-Policy: sandbox`, so they run in an opaque origin and can't call the
  API with your cookie. Markdown is sanitized with DOMPurify.
- **CSRF.** Cookie-authenticated writes must be `application/json`, which a cross-site form
  can't send without a preflight.
- **Storage.** The inbox database and token file are created owner-only (600, in 700
  directories). Exports are only available to an authenticated session and are
  served as downloads, never cached. CSV cells that start with `=`, `+`, `-` or `@` are
  prefixed with `'` so spreadsheets don't run them as formulas.

## How it works

```
~/.hermes ──read-only──▶ indexer (every 60s, per-source cursors)
  cron/output/*/*.md            │
  cron/jobs.json (job health)   │
  state.db (files, cost, delegations)
  processes.json (orphans)      │
  kanban/**/kanban.db           │
                                ▼
                     inbox.db (SQLite + FTS5, read/star/archive/snooze state)
                                │
                                ▼
                     stdlib HTTP server ──▶ single-page app (vanilla JS)
```

```
hermes_inbox/
  cli.py        CLI entry point
  server.py     HTTP server, auth, JSON API, file serving
  indexer.py    incremental indexing with per-source cursors
  sources.py    readers for cron output, jobs.json, state.db and kanban
  usage.py      matches cron runs to Hermes sessions for model, tokens and cost
  retention.py  pruning policy and storage stats
  export.py     JSON and CSV export
  store.py      schema, migrations, FTS5, upserts
  static/       the web app (HTML, CSS, JS, icons, vendored libraries)
tools/
  contrast.py   WCAG contrast check for both themes
  demo_home.py  fake Hermes home for demos and screenshots
tests/          python3 -m unittest discover -s tests
```

## Development

```bash
python3 -m unittest discover -s tests   # behaviour tests against a temp Hermes home
python3 tools/contrast.py               # fails if a colour change breaks contrast
```

To add a source, write a reader in `sources.py` that yields item dicts, add a cursor-based
`_index_<source>` to `indexer.py`, register it in `SOURCE_META` in `static/app.js`, and
cover it in `tests/test_inbox.py`.

## Scope guard

Hermes Inbox is deliberately small. Each release may add **no new runtime dependencies,
no new top-level source module, and no new top-level navigation destination**. A feature
that can't fit inside that budget is a signal to say no, not to relax the rule.

**v2.7.0 amendment:** Hermes Inbox adds one internal subpackage, `hermes_inbox/notify/`,
for notification rules, the job catalog, schedule windows, paired mobile devices, SSE,
delta sync, and optional UnifiedPush dispatch. Core `dependencies` remain `[]`; RFC 8291
payload encryption is an optional `[push]` extra (`cryptography>=42`) with a stdlib HMAC
wake-tickle fallback. No new web navigation destination is added; notification rules are
edited from the Android app, CLI (`hermes-inbox pair-qr|devices|rules`), and JSON API.
`~/.hermes` remains strictly read-only.

Hermes Inbox reads Hermes Agent's on-disk formats, which are not a stable public API. If
an update to Hermes changes them, please open an issue with a sample.

## License

MIT. See [LICENSE](LICENSE) and [NOTICE.md](NOTICE.md) for vendored code and icons.
Hermes Inbox is an independent project and is not affiliated with Nous Research.

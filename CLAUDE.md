# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

---

## Development Commands

### Backend (Python/FastAPI)
```bash
# Set up environment (from repo root)
python -m venv venv
source venv/bin/activate
pip install -r backend/requirements.in   # loose input; requirements.txt is the hash-locked output (`make lock`)

# Run backend dev server
export SSH_PRIVATE_KEY="$(cat ~/.ssh/id_rsa)"
export DATABASE_PATH="./data/dev.db"
export PYTHONPATH=$(pwd)
uvicorn backend.main:app --reload --port 8000

# CLI tool (inside container or with venv active)
python -m backend.cli reset-password --username admin --password newpass
python -m backend.cli create-user --username zac --password mypass
python -m backend.cli list-users
```

### Frontend (React/TypeScript)
```bash
cd frontend
npm ci              # use npm ci (not npm install) — package-lock.json is committed
npm run dev         # Vite dev server on :5173, proxies /api/* to :8000
npm run build       # tsc type-check + vite build → dist/
```

There is no test framework configured. Testing is manual.

### Local CI runner
```bash
make ci          # Python syntax + import check + frontend build (mirrors GitHub Actions)
make venv        # Create ./venv and install backend/requirements.in
make lock        # Regenerate hash-locked backend/requirements.txt (needs Docker)
make help        # List all targets
```
`make ci` auto-detects a venv at `./venv` or `./.venv`; falls back to system `python3` and skips the import check if FastAPI isn't installed.

### Docker
```bash
./build-run.sh                    # build + start + tail logs
docker compose up --build -d      # detached
docker compose logs -f
docker compose exec apt-ui python -m backend.cli reset-password
```

### Docker with Tailscale (production overlay)
```bash
# Requires TS_AUTHKEY (and optionally TS_HOSTNAME) in .env
docker compose -f docker-compose.yml -f docker-compose.tailscale.yml up --build -d

# Local dev with Tailscale (git-ignored overlay)
./build-run-local.sh   # uses docker-compose.local.yml
```

---

## Database Migrations

**No Alembic.** Schema changes are a hand-maintained list of `ALTER TABLE` statements in `backend/database.py` inside `init_db()`. Errors are silently swallowed, so the same list is safe for both fresh and existing databases.

**Rule: every new column in `backend/models.py` requires a matching entry in the migrations list in `backend/database.py`.** Skipping this causes `OperationalError: no such column` against existing databases.

```python
# Pattern (in backend/database.py — migrations list inside init_db())
"ALTER TABLE <table> ADD COLUMN <column> <TYPE> DEFAULT <value>",
```

- Nullable columns with no default: use bare type (`TEXT`, `INTEGER`) with no `DEFAULT` clause — SQLite fills existing rows with `NULL`.
- New **tables** do NOT need a migration entry — `Base.metadata.create_all()` handles them on startup. Only new columns on existing tables need entries.

---

## Architecture

See [ARCHITECTURE.md](ARCHITECTURE.md) for a full diagram and detailed breakdown. High-level:

- **Single Docker container**: FastAPI serves both the REST/WebSocket API and the React SPA as static files from `static/`.
- **24 backend routers** in `backend/routers/` — REST + 17 WebSocket streams. The newest is `api_v1.py` (inbound `/api/v1` automation API).
- **SQLite** at `/data/apt-ui.db` (Docker volume). Async SQLAlchemy throughout the API; sync SQLAlchemy in the CLI only.
- **APScheduler** (`AsyncIOScheduler`) for cron-based checks, auto-upgrades, log purge, and daily summary. Reconfigured live from the DB without restart.
- **asyncssh**: fresh connection per command, no pool. `known_hosts=None` (trusted LAN). Auth priority: per-server encrypted key → SSH agent → global `SSH_PRIVATE_KEY`.
- **Per-server SSH keys**: Fernet-encrypted in DB (`backend/crypto.py`). Key derived from `ENCRYPTION_KEY` env var, falling back to `JWT_SECRET`, then to a random key generated on first start and persisted in `app_config` (issue #77 — it used to be *ephemeral* in that case, so stored keys and TOTP secrets became unreadable after every restart). `seed_defaults()` in `backend/main.py` resolves it and calls `crypto.init_encryption_key()`.
- **Auth**: HS256 JWT in httpOnly cookie `apt_ui_token` (24h). All `/api/*` except `/api/auth/login` and `/health` require `get_current_user` dependency. WebSocket auth via `get_current_user_ws`; closes with code 1008 on failure.
- **Frontend path alias**: `@/` → `frontend/src/` (configured in both `vite.config.ts` and `tsconfig.json`).
- **State**: Zustand stores in `frontend/src/hooks/useAuth.ts` (auth) and `frontend/src/hooks/useJobStore.ts` (background job bell).
- **TypeScript types**: `frontend/src/types/index.ts` — all interfaces matching backend Pydantic schemas live here.

### Key non-obvious decisions

- `upgrade_manager.py` uses an in-memory `dict[int, asyncio.Lock]` (`_upgrade_locks`) to prevent concurrent upgrades on the same server. Resets on container restart — intentional.
- `run_command_stream` in `ssh_manager.py` merges stderr into stdout (`stderr=asyncssh.STDOUT`) for clean terminal-style output.
- Log output is capped at 1 MB per upgrade session before DB storage; the WebSocket stream is unbounded.
- Server groups are many-to-many via `server_group_memberships` junction table. The legacy `servers.group_id` FK is kept for backward compat.
- `PackageInstallModal` and `RebootButton` are rendered via `createPortal` to avoid click-event bubbling from server cards.
- Proxmox VE detection uses `pveversion`, else an installed (`ii`) `pve-manager` package — not `/etc/pve/pve-release` (doesn't exist on modern PVE) and **never the `-pve` kernel suffix**: LXC containers share the host kernel, so that fallback labelled every container on a PVE host as Proxmox VE (issue #101). "Is this a PVE node?" is `eol_data.is_proxmox_ve()` everywhere (UI flag and the `pveupgrade` gate); don't reintroduce `os_info.startswith("Proxmox VE")`.
- **Auto OS / virt tags replace themselves.** `server_tags.auto_kind` (`os`/`virt`, NULL = assigned by a person) marks auto-tagger rows; `_auto_tag_server()` keeps one per kind and drops the rest. Legacy NULL rows are only removed when they match `_LEGACY_AUTO_TAG_RE`. `_set_server_tags()` (manual edit) recreates rows with NULL — the next check re-adopts the current auto tags.
- Dashboard sort order persists to `localStorage` key `dashboard:sortBy`. Theme persists to `localStorage` key `apt:theme`.
- **The "Custom" dashboard order is shared, not per-browser** (issue #110): `servers.sort_order`, written only by admin `PUT /api/servers/order` (declared before `PUT /{server_id}`). Servers the request leaves out keep their relative order after the listed ones; ties (every pre-existing row starts at 0) fall back to the name.
- **The server page's Commands tab is built from the real command builders** (issue #110): `check_commands()` in `update_checker.py`, `_build_upgrade_command` / `build_selective_command` / `build_autoremove_command` in `upgrade_manager.py`. When you change a command apt-ui runs, change it in the builder, not inline, or the preview will drift. The tab is read-only by design. Editable commands would bypass the `fullmatch` validation gates.
- **Dashboard layout is per-browser and cosmetic** (issue #105). `frontend/src/hooks/useDashboardPrefs.ts` (localStorage key `dashboard:layout`) holds section order/visibility, hidden buttons and hidden nav links; the dashboard builds its sections as a keyed map and renders them in that order. Adding a section or a hideable button means adding it to `SECTIONS` / `BUTTONS` there. It is never access control — keep `require_admin` / `user.is_admin` checks regardless.
- **`/settings` is fleet configuration; `/account` is the signed-in user's own** (password, 2FA, API tokens, display preferences). `AccountTab` is still defined in `Settings.tsx` (it shares the password helpers with the Users tab) and is exported to `pages/Account.tsx`.
- **Root-level static files are served from an allowlist built at startup** (`_root_static_files` in `backend/main.py`), so the request path is only a dict key. Before that the SPA fallback answered `/favicon.svg` with `index.html`. Anything added to `frontend/public/` is picked up automatically.
- 401 responses anywhere in `api/client.ts` redirect to `/login?expired=1`.
- `reachability_ttl_minutes` in `schedule_config`: servers that fail to connect during check-all are skipped for subsequent runs until the TTL expires, preventing SSH timeouts from slowing the whole fleet.
- API token hashing uses `hashlib.scrypt` with a fixed salt (`b"apt-ui-api-token"`) for deterministic, memory-hard hashing. SHA-256 / HMAC-SHA256 are rejected by CodeQL as "insufficient" for credential storage.
- The iCal feed at `/api/calendar.ics` authenticates via a `?token=` query parameter, not the cookie or `Authorization` header — calendar clients (Apple Calendar, Google Calendar, Thunderbird) can't carry custom headers when subscribing. Reuses the existing API token system.
- EOL data lives in `backend/eol_data.py` as a hardcoded `{os_id: {version_id: ISO-date}}` table — no external API. Proxmox VE / Backup Server / Mail Gateway are tracked as separate keys (`proxmox-ve` / `proxmox-pbs` / `proxmox-pmg`) because they share the `-pve` kernel suffix but have distinct version cycles. The os_info detection in `backend/update_checker.py` probes `proxmox-backup-manager` and `pmgversion` before the kernel-fallback branch so PBS/PMG hosts are correctly labeled.
- **Ring grouping now lives in exactly one place**: `group_servers_by_ring()` in `backend/rollout.py`. Servers are grouped by their `ring:*` tag (alphabetical, `ring:default` for untagged). It used to be inlined in both `ws_reboot_all` and `_job_auto_upgrade` with a "keep them in sync" warning; `backend/routers/upgrades.py` is now a thin wrapper over the shared helper. Do not re-inline it.
- Slack notifications use an incoming-webhook URL (not a bot token); single channel pinned by the webhook URL itself. Block Kit messages built in `_send_slack` mirror `_send_telegram` shape so adding Mattermost/Discord later can share the abstraction.
- The release workflow (`.github/workflows/release.yml`) tags GHCR images using `type=ref,event=tag`, **not** `type=semver`. The date-based version scheme (`YYYY.MM.DD-NN`) is not strict SemVer, so `type=semver` rules silently produce no tags. The workflow also has a `workflow_dispatch` input so any existing git tag can be rebuilt manually (`gh workflow run release.yml -f tag=2026.05.01-02`).
- **Every outbound timestamp must carry an explicit timezone.** The DB stores *naive UTC* (`func.now()` is SQLite's `CURRENT_TIMESTAMP`, and the checker uses `datetime.utcnow()`). Serializing that bare yields an offset-less string like `2026-08-31T14:00:00`, which **JavaScript parses as local time** — every rendered timestamp silently shifts by the viewer's UTC offset ("just now" for hours, literal negative ages, stale warnings firing hours late). Use `backend.timeutil.utc_iso()` for datetimes in hand-built dict responses, and the `UtcDateTime` alias from `backend/schemas.py` for Pydantic response-model fields — **`response_model` is not automatic protection**, several endpoints hand-build dicts (`_user_dict`, the token/hook/maintenance/audit lists) and bypass it entirely. The matching client-side helpers are in `frontend/src/utils/datetime.ts` (`parseServerDate`/`relativeTime`/`isStale`/`formatDateTime`), which defensively treat an offset-less string as UTC. **Exception:** timestamps parsed out of a *remote host's* logs (`/var/log/dpkg.log`) are that host's local wall clock, not UTC — never stamp those.
- "Current time in the configured `TZ`" should always come from `backend.config.now_local()` — never `datetime.now(tz=TZ)` directly. `TZ` is a string (e.g. `"America/Montreal"`) and `datetime.now()` requires a `tzinfo` subclass; the helper wraps it in `ZoneInfo` once at module load. Three separate runtime crashes traced back to this pattern before the helper was added.
- `check_server` runs `apt-get dist-upgrade --dry-run` in parallel alongside `apt list --upgradable`. This is necessary because new dependency packages (e.g. a new kernel version pulled in when upgrading `linux-generic`) do not appear in `apt list --upgradable` at all — they are only visible via dist-upgrade. The dry-run also detects "kept back" packages (upgradable but blocked by plain `apt-get upgrade`). Results stored as `is_new`, `is_kernel`, and `needs_dist_upgrade` flags in `packages_json`.
- **Actor attribution** flows through a `ContextVar` in `backend/actor.py` (`set_actor` / `get_actor`), not a parameter threaded through every call. HTTP requests set it from the JWT; WebSocket handlers set it after auth; scheduled jobs call `set_actor("scheduled")`. `run_command` / `upgrade_manager` read it so `UpdateHistory.initiated_by` and the `AuthEventLog` / `ssh_audit_log` are accurate. New background entry points must `set_actor(...)` or they'll log a stale/empty actor.
- **The latest-row N+1 is gone** — never loop `select(latest UpdateCheck/ServerStats).where(server_id==...)` per server. Use `backend/query_helpers.py`: `latest_checks_by_server(db)` / `latest_stats_by_server(db)` return `{server_id: row}` in one windowed query. `/stats/overview`, `/status.json`, `reports/*`, `/metrics`, and `list_servers` all rely on these.
- **Client IP is only trusted from proxy headers when `TRUST_PROXY_HEADERS` is set.** `_client_ip` (used by the auth-event log and brute-force lockout) ignores `X-Forwarded-For` / `X-Real-IP` by default and uses the socket peer, so a non-proxied deployment can't be spoofed into poisoning the audit log or lockout counters. Set the env var only when apt-ui actually sits behind a trusted reverse proxy.
- **Snapshot/rollback + canary** reuse data already collected. Pre-upgrade snapshots are taken only on hosts whose `snapshot_capability` is `btrfs`/`zfs`; the snapshot name is written to `UpdateHistory.snapshot_name`, and rollback is restricted to snapshots recorded *for that server*. The canary health check captures a **baseline of failed systemd units before** the upgrade and aborts only on *newly*-failed units (not pre-existing ones).
- **`FleetSnapshot`** rows (fleet trend history, written by `_job_check_all` via `record_fleet_snapshot`) are intentionally **excluded from the log-purge job** — they're the long-term time series behind `/api/stats/trend`, unlike the raw `UpdateCheck` rows which are purged.
- **Config-drift detection** (`backend/update_checker.py` `drift` command) emits the **true (uncapped) count on line 1** and then up to 200 sorted conffile paths; the parser reads the count from line 1 and the list from the rest. `server_stats.drift_files` stores the JSON list; parse it defensively (`try/except`, validate it's a list) — see `routers/servers.py`.
- **`/api/v1`** (`backend/routers/api_v1.py`) wraps the WebSocket-only ops as pollable REST jobs. Token `scopes` are enforced per endpoint (read / check / upgrade / calendar) and the upgrade action is allowlisted to `upgrade` / `dist-upgrade`. The safe fleet command runner lives here too — raw mode is admin-gated and every command is audited.
- **Remote commands run under `LC_ALL=C`** (issue #108). `run_command` / `run_command_stream` prepend `ssh_manager.C_LOCALE_PREFIX` (`export LC_ALL=C; `) because apt/dpkg output is translated and apt-ui parses it — a `de_DE` host printed `[aktualisierbar von: …]` and every check reported no updates. LC_* survive sudo's `env_reset` via its built-in `env_check` list, so no SETENV is needed. Pass `c_locale=False` only for a person's own command whose output isn't parsed (hooks, the fleet command runner). Code that opens its own `asyncssh` connection doesn't get the prefix — add it if you parse translated output there.
- **Never hand-roll the sudo / `DEBIAN_FRONTEND` prefix** — use `sudo_prefix(server)` / `apt_prefix(server)` from `backend/ssh_manager.py`. `sudo VAR=value cmd` is rejected unless the sudoers rule carries the `SETENV` tag (implied by `ALL`, absent from the narrow `NOPASSWD: /usr/bin/apt-get` rule the README documents — issue #74), and moving the assignment *before* sudo doesn't help either: `env_reset` strips it, so the variable silently never reaches apt. `apt_prefix` probes sudo with the target binary and drops the variable when it's refused; apt still runs unattended via `-y` + `--force-conf*`.
- **Every apt-get call that can install/upgrade carries the conffile policy** — use `conffile_opts(action)` (or `dpkg_conffile_opts()` for raw `dpkg -i`) from `backend/ssh_manager.py`. It used to be applied only to the full upgrade, so selective upgrades, installs and templates stopped at dpkg's "modified config file" prompt and hung (issue #83). `run_command` / `run_command_stream` also open stdin as `DEVNULL`, so any prompt that still slips through gets EOF and fails at once instead of hanging for the whole timeout; `upgrade_manager` turns dpkg's "end of file on stdin at conffile prompt" into a readable error. **Which** policy an upgrade uses comes from `resolve_conffile_action()` in `upgrade_manager.py`: an explicit valid value wins, otherwise the configured `schedule_config.conffile_action`. `upgrade_server` / `upgrade_packages_selective` default to `None` and resolve it themselves. Before that, the manual buttons, Upgrade All and `/api/v1` silently used `confdef_confold` while scheduled runs used the setting. Don't reintroduce a hard-coded default at a call site.
- **Background work is persisted, not fire-and-forget.** `backend/task_queue.py` owns the `Task` control plane (create/start/progress/append-log/finish, bounded by `upgrade_concurrency`, cooperative cancel via `Task.cancel_requested`). `reconcile_interrupted_tasks()` runs at startup and marks anything left `running`/`queued` as `interrupted`, because that work died with the previous process — never report it as success. Per-server locking still belongs to `_upgrade_locks` in `upgrade_manager.py`; the queue does not replace it.
- **Staged rollouts are durable.** `backend/rollout.py` persists a `Rollout` plus one `RolloutStep` per ring and drives each step with an APScheduler `DateTrigger`, replacing an in-process `await asyncio.sleep(24h)` that silently dropped every pending ring on restart. `reconcile_rollouts()` runs at startup (after the scheduler starts, since it registers jobs on it) to re-arm future steps and handle ones that came due while the process was down.
- **CVE severity does not come from the USN feed.** `https://usn.ubuntu.com/usn-db/database.json` carries only a flat list of CVE *ids* — no severity — so severity is fetched separately from Ubuntu's security API and cached at `CVE_SEVERITY_CACHE_PATH` (on the data volume). That API is rate-limit-prone, so fetches are batched by package, bounded per cycle, and backed off; `severity_for_cve()` is a pure in-memory read that degrades to `"unknown"`. Never fetch it per-CVE in a request path — the feed itself is also a ~344 MB download.
- **Maintenance windows are enforced**, not advisory: the shared upgrade/reboot/template entry points call the window check and an audited admin `override_window` bypasses it. Every caller goes through `window_block_reason()` in `backend/routers/maintenance.py` — put new enforcement there rather than re-deriving it. `MaintenanceWindow.mode` is `'deny'` (default: blocked *inside* the window) or `'allow'` (inverted: permitted *only* inside, blocked at all other times). **A deny window always wins over an overlapping allow window**, so an emergency freeze can't be defeated by an allow period, and per-server windows *replace* the global set rather than merging with it. Window-skipped servers send a `type:'skipped'` WS message (modals must handle the non-error skipped state). *(The allow-only mode was documented here long before it existed — it was actually implemented in the #62 completion work.)*

- **Read-only accounts must not change a managed host — on any transport.** REST mutations use `require_admin`; WebSockets authenticate through `ws_authenticate(websocket, db, admin=...)` in `backend/auth.py`, never `get_current_user_ws` directly. That helper also rejects cross-origin handshakes (`Origin` must match `Host` / `X-Forwarded-Host` / `WS_ALLOWED_ORIGINS`), since WebSockets ride the session cookie and aren't covered by the same-origin policy. Only `dry-run`, `apt-update` and `apt-repos-test` pass `admin=False`. A 2026-11 audit found 14 sockets and several REST routes that let a read-only user upgrade, reboot or write apt sources — new entry points must pick a side explicitly.
- **Anything interpolated into a remote command is validated at the choke point, with `fullmatch`.** `validate_upgrade_action()` / `_validate_package_names()` in `backend/upgrade_manager.py` are the gates; never `re.match(r'^…$')` — `$` matches before a trailing newline, which let `"vim\n"` through and split the command line. Values parsed from a *host's own output* (package names in `update_checker.py`) are `shlex.quote`d before reuse.
- **Scoped API tokens are confined** by `_enforce_token_confinement()` in `get_current_user`: `/api/v1/*` (where `require_scope` checks the scope), plus GETs elsewhere for the `read` scope — never `/api/auth` or `/api/config`. Scopes used to be checked only on `/api/v1`, so a `calendar` token from a feed URL worked as a full credential.
- **Sessions are revocable**: JWTs carry `tv` (`User.token_version`), bumped on every password change/reset. Bump it anywhere else a user's sessions should die.
- **The USN feed is never loaded whole** (issue #92). `cve_matcher.fetch_and_index()` spools the ~344 MB download to disk and `_iter_top_level_items()` parses one entry at a time in a worker thread. `resp.json()` on it peaked at ~2 GiB RSS daily and glibc kept most of it — that was the "leak". `MALLOC_ARENA_MAX=2` in the Dockerfile is a secondary mitigation only; it did not fix this on its own (measured).
- **Security headers + CSP are set by one middleware in `backend/main.py`**; the CSP hashes whatever inline `<script>` the built `index.html` contains, so don't add `'unsafe-inline'` for scripts. `/docs`, `/redoc` and `/openapi.json` are disabled.

- **There is no default password.** `seed_defaults()` creates `admin` with `ADMIN_PASSWORD`, or with a discarded random password (never logged — the operator runs `backend.cli reset-password`; CodeQL rejects logging it), and writes `password_min_length=8` for *new* databases only (existing ones keep the fallback of 4). Accounts still on the old `admin` password are flagged `User.must_change_password` at startup; `auth.enforce_password_change()` (called from `get_current_user`'s cookie path and `ws_authenticate`) 403s everything except `/api/auth/me`, `PUT /api/auth/password` and the password-policy GET. API-token requests are deliberately not confined. Any code path that sets a password must clear the flag (and `_reject_default_password()` refuses `admin` as a new password).
- **The container is non-root via the entrypoint, not a `USER` instruction.** `docker-entrypoint.sh` starts as root only to chown a root-owned `/data` (pre-2026.11 volumes) to uid 10001, then `setpriv`s down with no-new-privs; started as non-root (k8s `runAsUser`) it just checks writability and execs. The root filesystem is read-only in the shipped compose/k8s files — **anything the app writes must go to the data dir (`dirname(DATABASE_PATH)`) or `/tmp`**. `backend/cli.py` drops from root to the DB owner on import so `docker exec` can't leave root-owned SQLite files behind.
- **Dependencies are locked.** Edit `backend/requirements.in`, run `make lock`, commit both. The image installs `requirements.txt` with `--require-hashes`; base images are digest-pinned and workflow actions SHA-pinned (Dependabot updates all three — `.github/dependabot.yml`).
- **HTTP hooks resolve before they connect.** `_resolve_hook_target()` in `upgrade_manager.py` vets every resolved address with `hook_ip_block_reason()` (link-local + cloud metadata are refused; RFC 1918 and loopback are *allowed* on purpose — hooks exist to poke LAN services) and the request is pinned to the vetted IP with the original name as `Host`/SNI, so a second DNS answer can't redirect it.

- **Read-only / overlay roots are refused, not attempted** (issue #86). The `root_fs_mode` probe in `_gather_stats` stores `rw`/`ro`/`overlay` on `server_stats`; `root_fs_block_reason()` in `backend/fs_guard.py` is the single gate — call it from any new package-changing entry point, the same way `window_block_reason()` is called for maintenance windows. An overlay root (Pi overlay FS, `overlayroot`) is always blocked because writes land in tmpfs and a "successful" upgrade reverts at reboot; a plain `ro` root is blocked unless the admin sets `Server.allow_readonly_root` (they remount rw via hooks). Docker/podman containers run on an overlay root too but their writable layer persists, so the probe excludes them. `upgrade_manager` re-checks as a last line (records `status='skipped'`, not `'error'`, so rollout rings don't abort and failure notifications don't fire every run). Separately, a failed `apt-get update` during a check no longer passes silently: the check still succeeds but carries `UpdateCheck.warning_message` (shown as "⚠ stale").

### Router → file mapping

| Concern | File |
|---|---|
| Auth + TOTP + API tokens | `backend/routers/auth.py` |
| Server CRUD + SSH test + reboot + hold/unhold | `backend/routers/servers.py` |
| Groups | `backend/routers/groups.py` |
| Tags | `backend/routers/tags.py` |
| Update checks | `backend/routers/updates.py` |
| Upgrade WebSockets (17 streams, incl. pveupgrade + autoremove-all + reboot-all) | `backend/routers/upgrades.py` |
| Fleet stats + history | `backend/routers/stats.py` |
| Schedule config | `backend/routers/scheduler.py` |
| Notification config + test + history log | `backend/routers/notifications.py` |
| JSON/CSV import-export | `backend/routers/config_io.py` |
| Package templates | `backend/routers/templates.py` |
| apt-cacher-ng monitoring | `backend/routers/aptcache.py` |
| Tailscale status (Unix socket) | `backend/routers/tailscale.py` |
| dpkg log history | `backend/routers/dpkg_log.py` |
| Apt source file management | `backend/routers/apt_repos.py` |
| Maintenance windows (CRUD) | `backend/routers/maintenance.py` |
| Pre/post-upgrade hooks (CRUD) | `backend/routers/hooks.py` |
| Prometheus /metrics endpoint | `backend/routers/metrics.py` |
| Public /status.json endpoint | `backend/routers/status_page.py` |
| GitHub release check (6h cache) | `backend/routers/release_check.py` |
| Upgrade activity reports + CSV | `backend/routers/reports.py` |
| iCal feed for maintenance windows | `backend/routers/calendar.py` |
| Fleet-wide CVE inventory aggregation | `backend/routers/security.py` |
| Inbound automation API (`/api/v1`) + scoped tokens + safe fleet command runner | `backend/routers/api_v1.py` |

### Frontend pages

| Page | File |
|---|---|
| Dashboard | `frontend/src/pages/Dashboard.tsx` |
| Server detail (Packages / Upgrade / Health / Apt Repos / dpkg Log / History / Stats / Commands / Shell) | `frontend/src/pages/ServerDetail.tsx` |
| Fleet-wide history (Upgrade History / Notification History / SSH Audit Log / Auth Events sub-tabs) | `frontend/src/pages/History.tsx` |
| Fleet-wide CVE inventory (CVE → servers / Server → CVEs views) | `frontend/src/pages/Security.tsx` |
| Settings (Schedule / Hooks / Maintenance / Notifications / Users / Servers) | `frontend/src/pages/Settings.tsx` |
| Package templates | `frontend/src/pages/Templates.tsx` |
| Multi-server package comparison | `frontend/src/pages/Compare.tsx` |
| Login (+ 2FA code input) | `frontend/src/pages/Login.tsx` |
| Account (Account / Display tabs — personal settings) | `frontend/src/pages/Account.tsx` |
| Fleet-wide package search | `frontend/src/pages/Search.tsx` |
| Upgrade activity reports + change records | `frontend/src/pages/Reports.tsx` |
| Safe fleet command runner (admin) | `frontend/src/pages/Run.tsx` |

---

## Known Issues / Planned Work

See [TODO.md](TODO.md) for the backlog.

---

## Environment Variables

| Variable | Required | Description |
|---|---|---|
| `SSH_PRIVATE_KEY` | Yes* | PEM-encoded SSH private key (full content, not a path). Required unless `SSH_AUTH_SOCK` is set. |
| `SSH_AUTH_SOCK` | No | SSH agent socket — alternative to `SSH_PRIVATE_KEY`. |
| `ENCRYPTION_KEY` | No | Master key for Fernet-encrypting per-server SSH keys and TOTP secrets. Falls back to `JWT_SECRET`, then to a key auto-generated and persisted in the DB. |
| `ADMIN_PASSWORD` | No | Initial `admin` password, read on first start only (empty DB). Unset: no usable password until `backend.cli reset-password` is run. |
| `APT_UI_UID` / `APT_UI_GID` | No | uid/gid the entrypoint drops to (default `10001`). Entrypoint-only — not read by Python. |
| `JWT_SECRET` | No | JWT signing secret. If unset, a random secret is generated on first start and persisted in the DB. |
| `DATABASE_PATH` | No | Default: `/data/apt-ui.db` |
| `TZ` | No | Timezone for scheduled jobs. Default: `America/Montreal` |
| `ENABLE_TERMINAL` | No | Set `true` to enable the interactive SSH shell tab. Default: `false`. Only enable for trusted users. |
| `METRICS_TOKEN` | No | Optional bearer token to protect the `/metrics` endpoint. If unset, the endpoint is unauthenticated. |
| `STATUS_PAGE_PUBLIC` | No | Set `true` to enable the unauthenticated `/status.json` fleet health endpoint. Default: `false`. |
| `STATUS_PAGE_SHOW_NAMES` | No | Include server names (not hostnames) in `/status.json`. Default: `false`. |
| `STATUS_PAGE_TITLE` | No | Custom title for `/status.json`. Default: `apt-ui Fleet Status`. |
| `WS_ALLOWED_ORIGINS` | No | Comma-separated extra origins allowed to open WebSockets. Only needed behind a reverse proxy that rewrites `Host` without sending `X-Forwarded-Host` (see `auth._origin_allowed`). |
| `TRUST_PROXY_HEADERS` | No | Set `true` only when apt-ui sits behind a trusted reverse proxy, so client-IP attribution (auth-event log, brute-force lockout) trusts `X-Forwarded-For` / `X-Real-IP`. Default: `false` (uses the socket peer; prevents IP spoofing). |
| `OIDC_ENABLED` | No | Enable OIDC/OAuth2 SSO. Inert unless this **and** `OIDC_ISSUER`/`OIDC_CLIENT_ID`/`OIDC_CLIENT_SECRET`/`OIDC_REDIRECT_URL` are all set. Local password login always keeps working as break-glass. |
| `OIDC_ISSUER` / `OIDC_CLIENT_ID` / `OIDC_CLIENT_SECRET` / `OIDC_REDIRECT_URL` | No | Provider config; endpoints discovered from the issuer's `/.well-known/openid-configuration`. |
| `OIDC_SCOPES` / `OIDC_GROUPS_CLAIM` / `OIDC_ADMIN_GROUP` | No | Default `openid profile email` / `groups` / unset. Group→role mapping is re-evaluated on every login. |
| `OIDC_LINK_EXISTING_USERS` | No | Default `false`. Allows an SSO login to adopt a same-named **local** account — off by default because username-only linking is an account-takeover vector. |
| `CVE_SEVERITY_CACHE_PATH` | No | Default `/data/cve_severity_cache.json`. CVE severity is fetched from Ubuntu's security API (the USN feed carries none) and cached on the data volume; that API is rate-limit-prone, so fetches are bounded per cycle and a stale cache is preferred over hammering it. |

Notification settings, schedule config, and user accounts are managed entirely through the UI and stored in the DB — not environment variables.

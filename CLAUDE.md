# KM Tracker — Claude Context

## Project Overview

KM Tracker is a tracker and tooling suite for Kario Mart game nights. It records sessions, tracks stats, and provides utilities to assist with running the game. The project has persistent storage (SQLite or similar file-based DB).

This is a public GitHub repo — keep all committed content professional and general.

## Dev Workflow

- **Git:** Use conventional commits (`feat:`, `fix:`, `chore:`, etc.) with meaningful messages
- **Branches:** `feature/<name>`, `fix/<name>`, `chore/<name>`
- **Git operations are allowed** — branching, committing, pushing, and opening PRs
- **CI:** GitHub Actions runs pytest (unit + e2e) on every push to main and on PRs. The `test` and `docker-e2e` jobs each have `timeout-minutes: 15` (runs take ~4-5 min) and the Playwright browser install step has 5, so a stalled download fails fast instead of holding a runner for GitHub's 360-minute default (#84)
- **Workflow actions are SHA-pinned:** every `uses:` is `owner/action@<commit SHA> # vX.Y.Z` (#109), never a floating tag like `@v4`, so Dependabot's github-actions group can offer minor/patch bumps and a repointed tag can't change what runs. See the comment in `.github/dependabot.yml`

## Tech Stack

- **Backend:** Python + Flask (server-rendered HTML via Jinja templates)
- **Database:** SQLite (via Python stdlib) — DB path is configured via `DB_PATH` in `.env` (defaults to `db/km_tracker.db`). Run with `--staging` flag to use a separate sandbox DB (`STAGING_DB_PATH`)
  - **Concurrency (issue #42):** every connection from `db.get_connection()` runs in **WAL mode** (`journal_mode=WAL`, so readers don't block writers) with a `busy_timeout=5000` (writers queue instead of instantly raising "database is locked"). A scoped Flask `errorhandler(sqlite3.OperationalError)` in `app.py` maps only lock-timeout errors to a controlled response (503 JSON for fetch/XHR, flash+redirect for page navs); any other `OperationalError` is re-raised so real bugs still 500. WAL leaves `-wal`/`-shm` sidecars next to the DB — `backup.sh` (online `.backup()`) and `seed_staging.py` already handle these.
  - **Migrations:** fresh DBs come from `schema.sql`; changes to existing tables go in `db.run_migrations()`, which `init_db()` calls on every startup. Each step is guarded by a `PRAGMA table_info` check so it's idempotent/safe on the populated prod DB (the box rebuilds from `main` and the entrypoint runs `init_db`). Keep `schema.sql` and the migration in sync — new fresh DBs must match a fully-migrated one.
- **Testing:** pytest (Flask test client for unit/integration, Playwright for e2e)
- **Port:** 8080 (5000 conflicts with macOS AirPlay Receiver)
- **Network access:** Binds to `0.0.0.0` so other devices on the local network can reach it
- **Deployment:** Docker container with gunicorn (see `Dockerfile`, `docker-compose.yml`). The `app` container runs as a **non-root user (UID 10001)** and publishes **no host port** — the `cloudflared` connector reaches it over the compose network at `http://app:8080`. Because `./data` is bind-mounted, the host dir must be `chown`'d to UID 10001 before first launch (see `DEPLOY.md`). Local dev still uses `python app.py` directly (debug off by default; set `FLASK_DEBUG=1` to enable). Can be self-hosted on a headless Linux box via Docker + a Cloudflare named tunnel (`cloudflared` service in compose, image pinned to a released tag), gated behind Cloudflare Access. `SECRET_KEY` and `TUNNEL_TOKEN` come from a gitignored `.env` (`cloudflared` reads `TUNNEL_TOKEN` from env, not the command line; see `.env.example`). Full runbook in `DEPLOY.md`
- **Dependencies:** `requirements.txt` = prod (flask, python-dotenv, gunicorn, PyJWT, anthropic); `requirements-dev.txt` = prod + test deps (pytest, pytest-playwright, playwright, requests). **All of them are pinned exactly (`==`) — see "Dependency pinning" below before changing that.**


### Dependency pinning — exact `==`, never a bounded range

`requirements.txt` / `requirements-dev.txt` pin **every** direct dependency to an
exact version. This is a deliberate convention (adopted 2026-09-27, matching
baby-pool); do not "tidy" it back into `>=`/`<` ranges. Two reasons:

1. **Reproducibility.** The Dockerfile runs `pip install -r requirements.txt`, so
   a `>=` floor installs whatever is newest at *image-build* time — the deployed
   versions are decided by the clock, not by the repo. Under the old ranges this
   file said `flask>=3.0,<4.0` / `anthropic>=0.116,<1.0` while prod ran Flask
   3.1.3 and anthropic 0.125.0, so "what is deployed?" could not be answered
   from the repo at all. An upper bound is *not* an adequate substitute: it
   prevents a surprise major but still leaves every minor/patch floating.
2. **Dependabot classifies exact pins correctly and bounded ranges incorrectly.**
   `dependabot/fetch-metadata` misparses a two-sided range. `flask>=3.0,<4.0`
   produced the PR title `Update flask requirement from <4.0,>=3.0 to
   >=3.1.3,<4.0` and `update-type: version-update:semver-major` for what was a
   **minor** bump, so `ci.yml`'s auto-merge gate (correctly) refused it and the
   PR stuck forever. The correlation was exact: every bounded entry misparsed,
   every exact-pinned entry parsed fine. With `==` the title is `Bump X from A to
   B` and minor/patch bumps auto-merge on green CI as intended.

Rules when touching these files:

- Pin to the version **actually deployed**, verified rather than recalled:
  `ssh graham@100.101.1.28 'docker exec km-tracker-app-1 python3 -m pip freeze'`.
  Never let a pin land *below* what prod runs — that is a silent downgrade on the
  next deploy.
- Let a Dependabot PR do the upgrading. Don't fold a version bump into an
  unrelated change; a correctly-titled bump now auto-merges on its own.
- **Transitive** deps (Werkzeug, cryptography, ...) are intentionally left to the
  resolver — pin one only for a specific reason, stated in a comment next to it
  (baby-pool's `Werkzeug>=3.0.6  # CVE-...` floor is the model). Same for a floor
  that exists for a CVE: keep the explanatory comment, pin at or above the floor.
- **The pinned set requires Python >= 3.10** (`python-dotenv` 1.2.2+ and
  `gunicorn` 25+ both dropped 3.9). The Dockerfile and CI are on 3.12; the Mac's
  system `python3` is 3.9, so a `.venv` built from it cannot install
  `requirements-dev.txt` — build the dev venv on 3.12
  (`uv venv --python 3.12 .venv`) or the install fails with a confusing
  "no matching distribution" for a version that definitely exists.

### Dependabot auto-merge — what merges itself, what stops for Graham

`ci.yml` has a `dependabot-auto-merge` job. **Merges itself**, with no review,
only when ALL of these hold:

1. The PR author is `dependabot[bot]`, and `dependabot/fetch-metadata` confirms
   the head commit was authored by Dependabot **and carries a verified
   signature**. Nobody can hand-craft a PR into this path.
2. **Every other job in the same workflow run succeeded** — that is literally
   the `needs:` list, which names every sibling job.
3. The update is **semver-minor**, **semver-patch**, or a **Docker digest
   refresh** (same image tag, rebuilt digest).

**Always stops for Graham:**

- Any **major** version bump — *including a security update*. A security fix
  that crosses a major still waits for him.
- Any PR where no semver level could be derived and it is not a digest refresh.
  An unknown update type is an absence of signal, never a pass.
- Anything whose tests failed, errored, or did not run. **A run with no checks
  can never merge**, because the merge step is unreachable unless the jobs it
  needs actually reported success.

**The gate is `needs:`, not branch protection — do not "simplify" it to
`gh pr merge --auto`.** GitHub's native auto-merge only waits for checks that
branch protection marks as *required*, and none of these repos define required
status checks (baby-pool is private, where the plan offers no branch protection
or rulesets at all). On such a repo `--auto` silently degrades to "merge now",
which would merge a PR whose tests never ran. Depending on the sibling jobs
behaves identically on every repo, protected or not. For the same reason
`allow_auto_merge` is deliberately left **off** — the design does not use it.

The trigger is `pull_request`, **not** `pull_request_target`. The auto-merge
job checks out nothing and runs no PR code; the only job that runs repository
code is `test`, which holds a read-only token. A `pull_request` run from a fork
gets a read-only token regardless of the `permissions:` block, so the write
scopes are unreachable from a fork.

Each run writes its decision and reasoning to the job summary, so the reason a
particular PR did or did not merge is always on the run page.

**Known false negative (safe):** for a bounded requirement range —
`Update X requirement from <4.0,>=3.0 to >=3.1.3,<4.0` — `fetch-metadata`'s
regex reads the bounds as the versions and reports **semver-major**, so these
stop for Graham even though they are minor floor bumps. That is the fail-closed
direction, and it is left alone on purpose: overriding a "major" verdict with
home-grown parsing would turn a safe stop into a possible unsafe merge.

## Self-Hosted Deployment & Backups

The app is self-hosted on a headless Ubuntu Server box ("personalserver"), running
via Docker Compose. The box **tracks `main`**.

### Deploy procedure (box)

Until the Cloudflare tunnel is fully set up, deploy = pull + rebuild + restart with
the CI override (which publishes the host port so the box is reachable on the LAN):

```bash
cd /home/<user>/km-tracker
git pull
docker compose -f docker-compose.yml -f docker-compose.ci.yml up -d --build app
```

(Once the tunnel is live, drop the `docker-compose.ci.yml` override — the tunnel
reaches the app over the internal network and no host port should be published.)

> **DEPLOY-SAFETY RULE — never restart/redeploy while a cup is in progress.**
> A live cup session is mid-write state (`cups.status = 'in_progress'`). Restarting
> the container mid-cup can lose or corrupt that session's progress. **Before any
> restart/redeploy, check that zero cups are in progress and only proceed when the
> count is 0:**
>
> ```bash
> sqlite3 data/km_tracker.db \
>   "SELECT COUNT(*) FROM cups WHERE status='in_progress' AND deleted_at IS NULL;"
> ```
>
> If it returns anything other than `0`, do **not** restart — wait until the cup is
> finished (or coordinate with whoever's running game night).

### Backups

Automated by `scripts/backup.sh` (orchestrated on the **host**, but the snapshot
itself runs **inside the app container**), driven by the
`deploy/km-backup.{service,timer}` systemd units:

- **The snapshot runs INSIDE the container (UID 10001), not host-side.** The live
  DB is WAL-mode and its `-wal`/`-shm` sidecars are container-owned; SQLite's
  online backup API must write them to take its read lock, so a host-side backup
  fails `sqlite3.OperationalError: attempt to write a readonly database`. The
  script runs the `.backup()` via `docker exec` in `BACKUP_CONTAINER` (default
  `km-tracker-app-1`) against `CONTAINER_DB_PATH` (default `/data/km_tracker.db`),
  then `docker cp`s the finished snapshot out to the host. The backup user must be
  able to run `docker` (in the `docker` group). *(This was the root cause of a long silent backup
  outage. The host-side online-backup did NOT fail deterministically — it
  **flapped**, which is why it went unnoticed. A **rolling** 30-day journal query
  (`journalctl --since "30 days ago"`) run on 2026-08-10 counted 7,834 timer
  starts: 7,799 `attempt to write a readonly database` failures and just 35
  successes. Treat those as a snapshot of a moving window, not exact totals —
  re-running the same query minutes later shifts them, and a fixed
  2026-07-11→2026-08-10 window reads 7,835 starts / 7,823 failures / 12
  successes. The shape is the point: near-total failure either way. And the
  successes overstate the good news — only **3** of the 35 wrote a new snapshot
  file (`saved local snapshot`); the other 32 got past the backup step but
  produced a DB identical to the previous one and deduped it away (`no change`).
  Correspondingly only three snapshots reached Drive *in that window*
  (`20260729T193843Z`, `20260810T073719Z`, `20260810T233609Z`) — the first
  landing 23 days after the last pre-outage push (`20260706T221310Z`, one of 8
  pushed on 2026-07-06 before the outage began), then 12 days apart. It succeeds
  only when SQLite doesn't need to create or write the container-owned `-shm` —
  i.e. when the WAL is empty or a reusable read-mark already exists — so an idle
  app can make it look healthy. Fixed by this container-side approach,
  2026-08-10; nothing landed on 2026-07-28.)*
- **Local snapshots:** consistent SQLite online-backup snapshots into
  `~/km-backups/snapshots/` (default `LOCAL_BACKUP_DIR`; **outside** the
  container-owned `data/` bind-mount so the host backup process can write it —
  issue #19), deduplicated by sha256, pruned to the newest `LOCAL_RETENTION`
  (default 100). The timer fires every 5 minutes.
- **Off-box copies:** pushed to Google Drive via `rclone` on a throttled cadence
  (only when the DB changed and ≥ `DRIVE_PUSH_INTERVAL_MIN` minutes — default 15 —
  since the last push), pruned to the newest `DRIVE_RETENTION` (default 50).
- The local half always runs even if the Drive push can't (rclone not installed,
  `RCLONE_DEST` unset, or the remote missing from the rclone config → warns and
  **exits 0**, so the unit isn't marked failed every 5 minutes during setup; only
  a *configured* remote that actually errors exits non-zero, and even then the
  local snapshot is kept).
- **Empty-DB guard:** `entrypoint.sh` runs `init_db()` on EVERY container start, so
  a `/data` remounted empty makes the app recreate a schema-only DB — valid,
  `integrity_check`-clean, full table count, **zero rows**. The script refuses a
  snapshot with no rows in any user table when the previous kept snapshot had data
  (rows, not file size, so a `VACUUM` or deleting old cups can't false-positive);
  a first-ever run with no previous snapshot is still allowed, and
  `ALLOW_EMPTY_SNAPSHOT=1` overrides it deliberately.
- Config: gitignored `.env.backup` (template: `.env.backup.example`). **No secrets in
  the repo** — the rclone OAuth token lives only in `~/.config/rclone/rclone.conf`.
- **Restoring is NOT `cp snapshot data/km_tracker.db`.** The live DB is WAL-mode, so
  a stale `km_tracker.db-wal` sits next to it; copy only the main file and SQLite
  **replays that orphaned WAL over the restored image** — no error, the app serves
  the PRE-restore data, and the next checkpoint bakes the stale pages permanently
  into the file (two DB images merged = corruption). Ownership matters too: the
  restored file must end up owned by UID 10001 or the app fails every write with
  `attempt to write a readonly database` (a `sudo cp` **over the existing** file
  keeps its 10001 ownership; copying into an emptied/fresh `data/` lands as root —
  so always `chown`). Correct sequence: park the backup timer → stop the container
  → `rm -f data/km_tracker.db-{wal,shm}` → copy the snapshot → `chown 10001:10001`
  → start → **verify** (compare a known count in the snapshot against what the
  running container reads; the failure mode is silent) → restart the timer.

Full setup/runbook (rclone headless auth, systemd install, and the full verified
restore procedure) is in `DEPLOY.md` → "Automated backups" / "Restore from a
snapshot".

### Staging environment

A hosted **staging** playground runs at **`staging-km.graham-williams.com`** — a safe
place to try changes/UI with **fake data only** (no real game-night data). It's a
**second `app` container** (`staging-app`) on the same box, behind the **same
Cloudflare tunnel**, but isolated from prod by design:

- **Separate DB:** `data/km_tracker.staging.db` (prod's `km_tracker.db` is never
  touched). Same `./data` volume; driven purely by the `DB_PATH` env var.
- **Environment awareness (`APP_ENV`):** the app reads `APP_ENV` once at startup
  (`app.py`). Unset/unrecognized → `production` (safe default — prod needs no
  config). `docker-compose.staging.yml` sets `APP_ENV=staging` on `staging-app`
  (and `docker-compose.yml` sets `APP_ENV=production` explicitly on prod). A
  context processor exposes `app_env` and `is_staging` to **all** templates for
  environment-specific tweaks. Current uses (both in `base.html`, so they apply
  to every page): the browser tab title is prefixed `[STG] ` on staging (outside
  the `title` block); prod title is unchanged (`KM Tracker`). And the **favicon
  is environment-specific** — staging serves Baby Peach icons, prod/default
  serves the winged blue Spiny Shell. Two parallel icon sets live in `static/`:
  the defaults (`favicon.ico` multi-size 16/32/48, `favicon-32x32.png`,
  `android-chrome-192x192.png`, `apple-touch-icon.png` — 180px composited on
  the violet accent `#7c3aed` since iOS blackens transparency) and `-staging`
  suffixed twins; `base.html` picks via a Jinja `icon_suffix` variable
  (`'-staging' if is_staging else ''`). All PNGs are metadata-free (pixel data
  only). The prod `.ico`/32px use a tighter crop on the shell body (full winged
  artwork is illegible at 16px); the large prod icons use the full artwork.
- **Sign-in: the shared app-password gate (`APP_PASSWORD`), same as prod.**
  Staging's own Cloudflare Access application (email PIN) was **retired
  2026-08-05** and the edge app deleted, so `STAGING_CF_ACCESS_AUD` is blank and
  app-side JWT verification is off on staging. Staging inherits prod's
  `APP_PASSWORD` unless `STAGING_APP_PASSWORD` is set. (Retiring the PIN also
  means an agent can reach staging's public URL, which an email PIN made
  impossible.) If staging is ever re-gated with Access, it needs its **own**
  AUD — **never reuse the prod `CF_ACCESS_AUD`.**
- Compose override: `docker-compose.staging.yml` (layers on `docker-compose.yml` +
  `docker-compose.access.yml`). No host port published — reachable only via the tunnel.

Deploy prod + staging together:

```bash
docker compose -f docker-compose.yml -f docker-compose.access.yml \
  -f docker-compose.staging.yml up -d --build
```

**Reseed staging on demand** (wipes + repopulates fake data; deterministic set of
6 obviously-fake players + 12 cups incl. one in-progress):

```bash
docker compose -f docker-compose.yml -f docker-compose.access.yml \
  -f docker-compose.staging.yml exec staging-app \
  python scripts/seed_staging.py --reset
```

`scripts/seed_staging.py` has a **hard safety rail**: it refuses to run unless the
target DB's basename contains `"staging"` (override only with `--force`), so it can
never wipe the prod DB. The **never-redeploy-mid-cup** rule still applies to the
prod container. Full runbook (Cloudflare dashboard steps, first bring-up) is in
`DEPLOY.md` → "Staging environment".

> Note: `docker-compose.access.yml` also wires the prod Access env vars
> (`APP_HOST`, `CF_ACCESS_TEAM_DOMAIN`, `CF_ACCESS_AUD`) onto the base `app`
> service, so the prod deploy command is now
> `docker compose -f docker-compose.yml -f docker-compose.access.yml up -d --build`.

## Security Hardening (public access)

The app is exposed publicly at `km.graham-williams.com` behind a Cloudflare
tunnel + Cloudflare Access. Four `before_request` hooks in `app.py` handle
transport + access control (full operator docs in `DEPLOY.md` → "Public access
hardening" and "Sign-in"):

- **HTTPS enforcement (`https_redirect` + the `hsts_header` `after_request`
  hook) — issue #85.** Registered **first**, so it runs before CSRF, Access and
  the password gate; a plain-http visitor is never handed the login page in the
  clear. **307**s to `https://{APP_HOST}{path?query}` — with `Cache-Control:
  no-store` + `Vary: X-Forwarded-Proto`, and deliberately **not** a 301, which is
  heuristically cacheable *indefinitely* (a wrong `APP_HOST` would then be burned
  permanently into every browser) and would downgrade a plain-http POST to a
  bodiless GET. Every response carries
  `Strict-Transport-Security: max-age=31536000` (no `includeSubDomains`, no
  `preload` — each host under `graham-williams.com` owns its own policy; matches
  the apex landing page's `snippets/security-headers.conf`). **`Vary:
  X-Forwarded-Proto` goes on EVERY response, not just the 307** (issue #95, B2):
  the 200s/302s the redirect gates are equally scheme-dependent, so a shared
  cache could otherwise store an https-served 200 and later hand it to a
  plain-http request. It is stamped in `hsts_header` with **`response.vary.add()`,
  never `headers["Vary"] = …`** — Flask appends `Cookie` to `Vary` itself when
  the session is touched, and assignment would silently clobber it. `.vary.add()`
  is idempotent, so the 307 (which sets it too) is not doubled. Three rules that
  future changes must not break:
  - **⚠️ Redirect ONLY when `X-Forwarded-Proto` is present and, *lowercased*,
    exactly `http`.** Schemes are case-insensitive (RFC 9110) — an exact
    `!= "http"` comparison served `X-Forwarded-Proto: HTTP` as plain http,
    silently. The multi-hop `http, https` must still NOT match. An **absent**
    header must pass straight through. cloudflared
    always sets it, so every real visitor is covered — while the in-network
    health probe (`docker exec … urlopen('http://localhost:8080/healthz')`), the
    CI `docker-e2e` job, the `break-staging` QA container, local dev and the
    test suite send no such header and keep working. **The header rule IS the
    exemption — do not add per-path exemptions on top of it.**
  - **Never build the target from the request's `Host`/URL** — that would be an
    open redirect. It comes from the `APP_HOST` pin only, and when `APP_HOST` is
    blank the hook **fails open** (no redirect; an empty host would emit a broken
    `https:///…` loop). So `APP_HOST` is load-bearing in prod — it is defaulted in
    `docker-compose.access.yml` (prod) and `docker-compose.staging.yml` (staging),
    not required in the box `.env`. It is **validated as a bare hostname**
    (`_validated_redirect_host()`, `\A…\Z` + `fullmatch` — *not* `^…$`, which in
    Python also matches before a trailing newline) before it can reach a
    `Location`: `host@evil.com`, `https://host`, a port, a path or any whitespace
    all collapse to blank → fail open. **It must also contain at least one DOT,
    and its final label may not be all-digits** (issue #95, B1) — a public origin
    pin always has a dot, and without that rule `APP_HOST=localhost` (or a bare
    IPv4 literal, or the compose service name `app`) *validated*, so every
    plain-http visitor was handed a live `Location: https://localhost/…`: broken
    for everyone, and silent precisely BECAUSE the value passed validation, so
    the loud fail-open branch never fired. Those values now fail open + warn,
    which is the diagnosable outcome. Strictly a tightening — every real host
    (`km.` / `staging-km.graham-williams.com`, the apex, the 253-char boundary)
    still passes. Fail-open **logs a startup warning**; an
    external `curl -I` can't detect it, because HSTS is still sent either way.
    The two fail-open cases warn under **different** conditions on purpose: an
    *invalid* `APP_HOST` warns **unconditionally** (a typo is always worth
    shouting about), while a *blank* one warns only when `APP_ENV` is
    **explicitly** set to `production` (`_APP_ENV_IS_EXPLICITLY_PRODUCTION`,
    which reads the raw env var — `APP_ENV` itself *defaults* to `production`,
    so testing it would fire the warning on every local `import app`, pytest run
    and dev-server start, where it is meaningless noise). Both compose files set
    `APP_ENV` explicitly, so prod and staging are unaffected.
  - **Path + query survive byte-for-byte.** `request.path`/`full_path` are
    already percent-**decoded**, so building the target from them mangles `%20`,
    `%3F`, a literal `%`, etc. `_forwarded_request_target()` instead reads the
    raw request line (`RAW_URI`/`REQUEST_URI` — gunicorn and werkzeug both set
    it), validating it is origin-form (`/…`) and control-char-free, and falls
    back to re-quoting `SCRIPT_NAME + PATH_INFO` + `QUERY_STRING`.
- **CSRF — Origin/Referer host check (`csrf_origin_check`).** On every
  `POST`/`PUT`/`PATCH`/`DELETE`, rejects (403) requests whose `Origin` (else
  `Referer`) host ≠ the app's own host. Requests with neither header (curl, the
  Flask **test client**, non-browser callers) are allowed; safe methods are never
  checked. This covers both the HTML `<form>` POSTs and the JSON/`fetch`
  endpoints (`spin`, `voto`, `half-veto`, `next-race`) without touching templates
  or JS. Expected host = `APP_HOST` / `APP_ORIGIN` env if set, else the request
  `Host` (Cloudflare forwards the real hostname, so no config needed). **On by
  default;** set `CSRF_PROTECTION=0` to disable for local dev. Playwright e2e
  issues same-origin requests, so it passes unchanged.
- **Cloudflare Access JWT verification (`cloudflare_access_check`).** Enforced
  **only when both `CF_ACCESS_TEAM_DOMAIN` and `CF_ACCESS_AUD` are set** (unset →
  skipped, so dev/tailnet keep working). Requires + validates the RS256 Access
  token from the `Cf-Access-Jwt-Assertion` header (fallback: `CF_Authorization`
  cookie): signature checked against the team JWKS
  (`https://<TEAM_DOMAIN>/cdn-cgi/access/certs`, fetched with stdlib `urllib`,
  cached in-process, auto-refreshed on unknown `kid`), plus `aud`/issuer/expiry.
  Missing/invalid → 403. `/static/*` and `/healthz` are exempt.
- **App-level shared-password login gate (`password_gate_check` + `/login`,
  `/logout`).** The intended **replacement** for the Cloudflare Access emailed-PIN
  flow: hand friends **one shared password**; entering it once grants a **30-day
  signed-cookie** session. **Env-gated on `APP_PASSWORD`** — set → gate ACTIVE
  (unauthenticated requests 302 → `/login?next=<path>`); blank/unset → gate OFF
  (app behaves as before). This lets it ship **dormant** behind Access, then
  activate at cutover by setting `APP_PASSWORD`. `POST /login` does a
  **constant-time** compare (`hmac.compare_digest`), sets a session cookie holding
  only a signed `kmauth` marker (**never** the password; signed with `SECRET_KEY`
  via Flask/itsdangerous), flagged **HttpOnly + Secure + SameSite=Lax**. `next` is
  **open-redirect-safe** (local paths only). Failures are **rate-limited per IP**
  (10/15 min → 429, keyed off `CF-Connecting-IP`; in-memory, per-process).
  **Exempt from the gate:** `/static/*`, `/login`, `/logout`, `/healthz`.
  `SESSION_SECRET` is an optional alias for the cookie-signing key (blank → reuse
  `SECRET_KEY`); `SESSION_COOKIE_SECURE` defaults ON (set `0` only for plain-HTTP
  local dev / tests). New unauthenticated **`GET /healthz`** liveness route is
  exempt from **both** gates. The two mechanisms are independent hooks meant to
  run one-at-a-time; nothing breaks if both are briefly on (Access gates first).
  Compose passes `APP_PASSWORD`/`SESSION_SECRET` (empty-safe) to prod + staging;
  staging can use `STAGING_APP_PASSWORD` to activate independently.

Dependency added for JWT verification: **`PyJWT[crypto]`** (in `requirements.txt`,
so it ships in the Docker image). Config env vars are documented in `.env.example`.
The password gate adds **no new dependencies** (uses stdlib `hmac` + Flask's
built-in signed session).

### Hardening test coverage

Every hook has dedicated offline unit tests (no network; a real RS256 keypair
is generated in-process and the JWKS fetch is monkeypatched):

- `tests/test_https_enforcement.py` — the http→https redirect (307 + `no-store`
  + `Vary`, query + percent-encoding preserved, no `Host` reflection,
  absolute-form/control-char `RAW_URI` rejected, POST redirected before the CSRF
  hook and keeping its method, redirect beats the password gate), the
  case-insensitive `X-Forwarded-Proto` match and the multi-hop non-match, the
  `APP_HOST` hostname validation (incl. `@`-userinfo, scheme prefix and trailing
  newline) plus its import-time warnings (asserted in a subprocess, since the
  value resolves at import), the non-redirect cases (`https`, **no header at
  all**, `APP_HOST` blank/invalid), the HSTS header on normal/redirect/404
  responses, and the session-cookie flags — including that the
  `SESSION_COOKIE_SECURE` default actually *reaches* `app.config` (a mutation to
  a hard-coded `False` used to leave the whole suite green).
- `tests/test_cf_access.py` — CF Access JWT verification: valid/expired/wrong-aud/
  wrong-issuer/bad-signature/malformed/kid-less/HS256-confusion tokens, static
  exemption, JWKS caching + unknown-`kid` throttling + key rotation + fail-closed.
- `tests/test_csrf.py` — Origin/Referer pinning: matching vs. cross-origin,
  `null` Origin, port mismatch, `APP_HOST`/`APP_ORIGIN` pinning, safe methods,
  JSON endpoints, kill switch.
- `tests/test_password_gate.py` — the shared-password gate: gate off by default,
  unauth protected route → 302 `/login`, correct password grants access, wrong/
  empty rejected (401), logout clears session, static + `/healthz` stay open with
  the gate on, open-redirect `next` rejected (absolute/`//`/`/\`/`javascript:`),
  rate-limit trips at 10 fails (429, per-IP, cleared on success), cookie flags
  (HttpOnly/Secure/SameSite=Lax), password never in the cookie, forged/unsigned
  session cookie rejected.
- `tests/test_hostile_input.py` — malformed/hostile input on the main POST
  endpoints. Bad input must return a 4xx / flash+redirect, never a 500, and
  never persist bad state. **The input-validation bugs it documents (BUG-1 …
  BUG-10, listed in the module docstring) are now FIXED** — all cases pass as
  ordinary tests (no `xfail` remaining). The hardening in `app.py`:
  - `parse_int_field()` + the `InvalidInput` exception centralize "parse a form
    field to a valid int or reject cleanly." It calls `int()` (catches
    non-numeric) and range-checks against SQLite's signed 64-bit INTEGER
    (`SQLITE_MIN_INT`/`SQLITE_MAX_INT`) so an oversized value is rejected with a
    400/flash instead of raising `OverflowError` mid-transaction.
  - `parse_scores_from_form()` raises `InvalidInput` on a bad `player_ids[]` /
    `scores[]`; `create_cup`, `update_cup`, and `cup_session_submit` catch it
    (closing their conn first where one is open) and flash+redirect.
  - `create_score` / `update_score` / `update_player` validate ids/scores/line
    via `parse_int_field` before binding, and always close the connection on the
    error path.
  - `cup_session_create` validates `player_ids[]` **before** the cup INSERT and
    wraps the write in `try/finally: conn.close()`, so a bad id can no longer
    leak an open write transaction (the old "database is locked" bug).
  - JSON endpoints type-check scalars: `half-veto` rejects a non-scalar
    `player_id` (list/dict) with 400; `next-race` requires `map` to be a
    non-empty string. Both previously raised `sqlite3.InterfaceError` → 500.
  - **Round 2 (security-review follow-ups, F1–F4 in the module docstring):**
    - **F1** `half-veto` also RANGE-checks `player_id` via `parse_int_field`
      (type-only guard let an out-of-range int reach the bind → `OverflowError`
      500) and now wraps all DB work in `try/finally: conn.close()`.
    - **F2** `checked_line_score(score, line)` validates the SUM (`line_score`)
      against `SQLITE_MIN/MAX_INT`. Two in-range operands can still overflow;
      it's called in `parse_scores_from_form` and `create_score`/`update_score`
      so the sum can no longer 500 at bind time.
    - **F3** `update_cup` (empty/invalid date), `update_player` (empty name),
      and `update_score` (empty score) error paths now close their connection.
    - **F4** `app.config["MAX_CONTENT_LENGTH"]` caps request bodies (→ 413;
      1 MB since the photo feature), and `parse_scores_from_form` rejects lists
      longer than `MAX_SCORE_ROWS` (50) — oversized-input DoS flank.
  - **JSON bodies (#128, #88):** every fetch() endpoint (`half-veto`,
    `next-race`, `/cups/<id>/photo/<block>`, `/extract-scores`) parses its body
    with `json_object_body()`, which returns a 400 `{"error": "JSON body
    required"}` for a wrong content type, malformed JSON, a non-object body
    (`"x"`, `5`, `true`, `[1]`, `null`) and a deeply nested body that makes the
    stdlib parser raise `RecursionError`. New JSON endpoints should use it.
  - **Player names (#87):** `clean_player_name()` (player create and edit)
    turns each run of control characters and U+2028/U+2029 into one space
    (keeping format characters, so emoji ZWJ sequences survive), trims, and
    rejects an empty result or one over `MAX_PLAYER_NAME_LENGTH` (30, matching
    the forms' `maxlength`) with a flash. The cap skips an unchanged name on
    edit, so a legacy long name doesn't block editing that player's line. The cup forms embed names in inline JS as `{{ p.name|tojson }}`,
    never `"{{ p.name }}"` (HTML escaping doesn't stop a newline or U+2028
    ending the string), and the "Add a player" rows set the name with
    `textContent`, never `innerHTML`: with `tojson` the JS string holds the
    raw name. Covered by `test_player_name_with_line_breaks_keeps_the_inline_js_valid`
    and the e2e `test_hostile_player_name_keeps_the_cup_forms_working`.
  - **Line bounds + the overflow handler (#89):** a line is bounded to
    ±`MAX_LINE` (999) on `POST /players/<id>/edit` and in `lines[]`
    (`parse_scores_from_form` raises `InvalidInput(LINE_RANGE_MSG)`; a
    non-numeric `lines[]` value is still leniently read as 0), so the ±3 line
    adjustment can't overflow; `apply_line_adjustments` clamps the adjusted
    line to the same bound. `handle_overflow` RETURNS a 404 response:
    `abort()` inside an errorhandler isn't re-dispatched and became a 500.
- `tests/test_session_flow_abuse.py` — out-of-order/double-submit session
  flows: double score submit (no duplicate scores / double line adjustments),
  acting on completed/cancelled cups, veto/race counters never exceed limits,
  duplicate race-number conflict, skipped steps.
- `tests/test_data_integrity.py` — regression tests for the data-integrity
  batch (issues #36/#39/#40/#41/#45); see "Data-integrity guards" below.

### Data-integrity guards (issues #36, #39, #40, #41, #45, #63, #71, #78, #79, #91, #97, #116, #120, #129)

Stat-corrupting / crash holes found by `break-staging`, now guarded. These are
validation/atomicity fixes only — no data migration. Contracts a future agent
must not regress:

- **Standalone `POST /scores` (#40):** `create_score` writes ONLY to a cup that
  is `status='in_progress'` and not soft-deleted. A completed/cancelled/deleted/
  nonexistent target is rejected with a flash + redirect (no 500, nothing
  persisted) — a raw insert into a finalized cup would corrupt its standings
  (placements/lines are computed at completion, not on ad-hoc inserts). Note the
  standalone score form/tests therefore target an in-progress cup
  (`helpers.start_inprogress_cup`).
- **Raw score edit/delete (#63):** `POST /scores/<id>/edit` and
  `/scores/<id>/delete` apply the same guard (`cup_accepts_score_writes`, plus
  the `_CUP_IN_PROGRESS_SQL` EXISTS inside the UPDATE/DELETE itself) and flash
  "Scores can only be modified on a cup that is currently in progress." A
  finished cup's scores change only through `/cups/<id>/edit`. `/scores`
  renders Edit/Delete only on rows whose cup is live (`editable` in its SELECT).
- **Cup edit on a live cup (#120):** `POST /cups/<id>/edit` refuses an
  `in_progress` cup (flash + redirect to its session page, nothing written).
  A live cup's scores are written once, by the completion form. Any other
  non-`completed` cup (cancelled) is a 404 on both GET and POST, and the
  date/notes UPDATE carries `status = 'completed'` with the scores written only
  when it hit the row, so a cancelled cup never gains scores (#129).
- **Soft delete vs. a live cup (#71):** `POST /cups/<id>/delete` refuses an
  `in_progress` cup (flash; the status test is in the UPDATE). Every cup-session
  lookup also filters `deleted_at IS NULL`: `get_in_progress_cup`,
  `_get_cup_session`, spin/voto/half-veto/next-race, both completion routes
  (GET and POST, including the conditional completing UPDATE) and the
  `NOT EXISTS` slot guard in `cup_session_create`. A deleted row left
  `in_progress` by the old route is unplayable (404) and no longer holds the
  in-progress slot. New session lookups must keep both filters.
- **Cancel clears scores (#129):** `POST /cup-session/<id>/cancel` deletes the
  cup's `scores` rows in the same transaction as the `in_progress → cancelled`
  UPDATE (only when that UPDATE hit a row). Only completed cups and the live
  cup carry scores. A cancelled cup keeps its `cup_players` roster rows.
- **`has_line` is authoritative on write (#79):** `create_cup`, `update_cup`
  and `cup_session_submit` call `zero_lines_for_lineless_players` next to
  `zero_lines_if_lineless`, so a submitted `lines[]` value for a player whose
  `players.has_line` is 0 is stored as 0 (the forms only render line inputs for
  `has_line` players).
- **No negative scores (#91):** `parse_scores_from_form` (cup totals) and
  `parse_block_scores_from_form` (mixed-cup halves) raise `InvalidInput`
  (`NEGATIVE_SCORE_MSG`) on a value below 0, so `POST /cups`, `/cups/<id>/edit`
  and the completion form flash + redirect and write nothing. There is
  deliberately no upper bound (it depends on races played; a product decision
  still open). Standalone `POST /scores` and `/scores/<id>/edit` reject a
  negative score the same way.
- **No repeat courses, per console (#97):** `cup_session_next_race` rejects
  (400 JSON) a course already in `played_maps_for_edition` for this race's
  console, the same filter the wheel uses in `cup_session_spin`, so the write
  door matches what the wheel offers. The race page's Next Race / Complete Cup
  button (no confirmation step) disables itself and Half Veto while its POST
  is in flight, so a double tap posts once (re-enabled on failure and on every
  `pageshow`, for bfcache/Back), and its
  manual-override dropdown lists only the courses not yet in `played_maps` for
  this race's console (option values stay the `COURSES` index), so the UI never
  offers what the server refuses. The completion form's `race_N` overrides are
  not checked for repeats.
- **Cup dates keep their time across DST (#118):** `cup_edit.html`,
  `cup_new.html` and `cup_session_complete.html` each submit
  `tz_offset` computed from the entered datetime-local value
  (`new Date(value).getTimezoneOffset()`, refreshed on submit), the same offset
  it used to display the stored UTC date, so an unchanged save round-trips.
  Covered by `tests/e2e/test_cup_edit.py::test_edit_cup_round_trip_preserves_date_across_dst`
  and `test_entered_date_is_stored_with_its_own_dst_offset` (both other
  forms), each in a New York browser context with a January and a July date.
- **Course validation, BOTH write paths (#41):** the submitted `map` must be in
  `courses_for(cup.game_edition)`. (1) `cup_session_next_race` → 400, no race
  recorded on a bad name. (2) `cup_session_submit` (completion form) also
  re-writes race maps via `race_N` fields — each submitted (non-empty) override
  is validated the same way and rejected with flash+redirect (no write, cup
  stays in_progress) if off-edition/arbitrary. Both doors keep history/stats
  clean. (Placeholder map names in tests must be real courses now — e.g.
  "Coconut Mall", not "A".)
- **Atomic cup completion (#39):** `cup_session_submit` transitions status with a
  conditional `UPDATE cups SET status='completed' WHERE id=? AND status='in_progress'`
  and applies scores/line adjustments ONLY if `rowcount == 1`. Concurrent
  completers: only one wins (the loser gets 409, applies nothing) — lines can't
  shift twice, `line_changes` can't duplicate.
- **Atomic veto/voto counters (#36):** increments go through `increment_voto()` /
  `increment_half_veto()`, each a single cap-guarded conditional UPDATE
  (`... WHERE ... AND count < CAP`) that returns the new count or `None` when
  rejected. The cap check lives in the WHERE clause so concurrent requests can't
  exceed `MAX_VOTOES` / `MAX_HALF_VETOES`. Routes use these helpers.
- **Player/score pairing (#45):** `parse_scores_from_form` rejects a request
  where `len(player_ids[]) != len(scores[])` (ambiguous positional pairing that
  would misattribute scores). Client side, both `cup_new.html` and
  `cup_edit.html` (#116) disable ALL of a removed row's inputs together
  (`player_ids[]` + `lines[]` + score inputs), so a removed player submits
  nothing and the arrays stay aligned; re-adding that player re-enables them
  all. Covered end to end by `tests/e2e/test_cup_edit.py`.
- **Empty cup edit (#78):** `save_scores` DELETEs every row before re-inserting,
  so `update_cup` rejects a submission with no scores (every score box cleared)
  with the same flash as `create_cup`, writing nothing (not even date/notes/bets).
  The guard applies only when the cup currently has score rows, so an
  already-scoreless cup can still take a date/notes/bets-only edit — and that edit
  skips `save_scores` entirely, so its DELETE can't wipe scores a concurrent
  request saved after the guard's check.

## UI / Design System

As of the `feature/ui-makeover` work, the app has a shared design system instead of per-template inline `<style>` blocks.

- **`static/css/app.css`** — the single shared design system. CSS-custom-property based: all colors/spacing/radii/shadows are defined as variables in `:root` (light) and overridden in a `@media (prefers-color-scheme: dark)` block, so **light + dark mode are automatic**. Mobile-first, centered content column (`--content-width`, ~520px). Flask serves it from `/static`.
- **`templates/base.html`** — the shared layout **every template should `{% extends "base.html" %}`**. It sets doctype/viewport/`color-scheme` meta, links `app.css` via `{{ url_for('static', filename='css/app.css') }}`, and renders flash messages (uses `get_flashed_messages(with_categories=true)`: `success`→`.flash-success`, `info`→`.flash-info`, everything else incl. uncategorized→`.flash-error`).
- **No JS framework** — vanilla only; the design system is pure CSS (plus a tiny vanilla-JS theme picker).
- **`static/js/sfx.js`** — race-page sound effects, fully synthesized with the Web Audio API (no audio assets, no CDN). Exposes `SFX.tick()` (prize-wheel click, fired from the wheel's `animate()` loop on slice-boundary crossings, throttled ≥30ms), `SFX.whoosh()`/`SFX.success()`/`SFX.fail()` (half-veto coin flip — the result sound fires with the ~1100ms visual swap, never at fetch-response time), and `SFX.muted`/`SFX.toggleMute()` (persisted in localStorage `km-muted`, same pattern as `km-theme`). The AudioContext is created lazily on first play (autoplay-policy safe) and everything degrades to silent no-ops if Web Audio is unavailable. `cup_session_race.html` starts its inline script with a no-op `var SFX = window.SFX || {…}` fallback so a failed sfx.js load can never break the spin/veto handlers — keep that stub in sync if the SFX API grows. Mute button `#mute-btn` lives in the race page's secondary controls row, next to the **skip-animations toggle** `#skip-anim-btn` (instant mode: wheel snaps to the result with no spin/ticks, coin flip reveals immediately with no whoosh — but the win/fail jingle still plays; persisted in localStorage `km-skip-anim`, same pattern as `km-muted`).
- **Race page action buttons** (`cup_session_race.html`, `#race-actions`): two states, driven by the JS `currentMap`. Before a course lands, one big full-width **Spin**; `#half-veto-btn` and `#next-race-btn` (`#complete-btn` on the last race) are `hidden`, not just disabled. When a course lands (spin or manual override, via `finalizeSpinResult`/`showLandedState`), Spin is hidden and **Half Veto** (secondary) + **Next Race** (primary) sit side by side, 50/50, under a `#race-landed` line naming the course (`currentLabel()`, set with `textContent`; it wraps anywhere rather than widening the bar). With no confirmation step that line is what says what Next Race will record, since on a phone the wheel and `#wheel-label` can be below the fold; it is hidden in the Spin state and while the wheel turns (a manual override from the landed state also hides `#wheel-label` until it re-lands). A voto or a successful half veto (`resetForRespin`/`showSpinState`) goes back to Spin; while the wheel turns, a disabled Spin is the only button shown. **Next Race and Complete Cup post immediately, with no confirmation modal** (Graham's call: one tap per race at game night); the voto keeps its confirmation. Two guards keep a tap from recording the wrong thing: Next Race ignores taps, and shows disabled, for `LANDED_GRACE_MS` (600ms) after it appears (`landedAt`) and again whenever any modal on the page closes (`closeModal` calls `armNextRaceGrace`), because in instant mode it replaces Spin under the finger as soon as `/spin` answers, and on a small phone a modal's Cancel/OK can sit over it, so the second tap of a double tap used to record the race; and it stays locked while a voto, half veto or next-race request is in flight (`requestInFlight`), re-enabling on an error reply or a failed request. The page's modals are capped at the viewport height (`100dvh`, `100vh` fallback) and scroll inside, so six half-veto rows on a landscape phone stay reachable. The spin, voto and half-veto fetches each have a `.catch` that re-enables the page and alerts, so a 500 HTML page or a dropped connection never leaves a button dead. The big buttons are at least 64px tall with 1.25rem text; at 600px and narrower `#race-actions` is a full-bleed `position: sticky; bottom: 0` bar (safe-area padding, page background) so they're under the thumb on first load, and because it is sticky rather than fixed it settles back into place at the end of the page and never covers what follows it. Desktop: the same buttons inline under the wheel. Below them, quieter, `.race-secondary` holds Voto, mute, skip-animations and `#manual-override` (1rem, every control at least 44px tall). `tests/e2e/test_race_buttons.py` pins the states and the one-POST double tap; `tests/e2e/test_phone_layout.py` (`test_race_buttons_*`) measures the sizes, the sticky bar and the no-cover rule at 320/360/390px (wide font included) and 1280px.

### Accent theming (user-selectable)
The **accent** color is themeable independently of the rest of the palette; **destructive styling never changes** (`--color-danger` and `.btn-danger` are fixed red regardless of theme).

- **Mechanism:** a `data-theme` attribute on `<html>` overrides only the accent variables (`--color-accent`, `--color-accent-hover`, `--color-accent-soft`, `--color-accent-gradient`; `--color-accent-contrast` stays near-white). Each theme is a `[data-theme="name"]` block in `:root`-level (light) CSS **and** a mirrored block inside the `@media (prefers-color-scheme: dark)` query, so every theme works in both modes. The **default is `violet`** — its values are also the base `:root`/dark `:root` accent values, so no attribute = violet.
- **`--color-accent-gradient`:** the primary-button background. Defaults to `var(--color-accent)` (solid). The two gradient themes (`aurora`, `sunset`) set it to a `linear-gradient(...)`, giving multi-color buttons while links/badges/focus rings still use the solid `--color-accent`. `.btn-primary` uses `background: var(--color-accent-gradient)` and hovers via `filter: brightness(1.07)` (works for solid + gradient).
- **Themes shipped (8):** `violet` (default), `indigo`, `ocean`, `teal`, `emerald`, `rose`, `aurora` (gradient violet→cyan), `sunset` (gradient orange→pink).
- **Persistence:** stored in `localStorage` under key **`km-theme`**. An inline no-FOUC `<script>` at the **top of `<head>`** (before the CSS link) reads it and sets `data-theme` before first paint — no flash of the wrong theme. The picker logic is a separate vanilla `<script>` near the end of `<body>`.
- **Picker UI:** a fixed circular "palette" trigger (`.theme-picker`/`.theme-trigger`, top-right, shows current accent) opens a popover (`.theme-menu`) of swatch buttons (`.theme-option`/`.theme-swatch`). Active theme marked via `aria-pressed="true"`. Closes on outside-click / Escape. All styled with design-system variables.
- **To add a theme:** (1) add a `[data-theme="name"]` block in the light themes section of `app.css` and a mirrored one inside the dark `@media` block (set accent/hover/soft, and gradient if it's a gradient theme); (2) add a `.theme-option` button with a hardcoded swatch color in `base.html`'s `.theme-options`. No JS changes needed — the picker reads all `.theme-option`s generically.

### base.html blocks
- `{% block title %}` — `<title>` text (default "KM Tracker"). On staging
  (`APP_ENV=staging`) base.html prefixes `[STG] ` outside the block, so every
  page's tab title gets it automatically — don't add it per-page.
- `{% block back %}` — optional back-link; put `<a class="back-link" href="/">← Home</a>` here.
- `{% block header %}` — whole header region (override only for a custom header). By default renders `<h1 class="page-title">{% block heading %}{% endblock %}</h1>` + `{% block subtitle %}{% endblock %}`.
  - `{% block heading %}` — page H1 text.
  - `{% block subtitle %}` — optional; supply `<p class="page-subtitle">…</p>`.
- `{% block styles %}` — optional `<head>` slot for rare page-specific CSS (e.g. the wheel animation on the race page). Prefer app.css classes; only use this for genuinely page-unique styling.
- `{% block content %}` — main page body.

### Refactor recipe (canonical skeleton)
```jinja
{% extends "base.html" %}
{% block title %}Cups — KM Tracker{% endblock %}
{% block back %}<a class="back-link" href="/">← Home</a>{% endblock %}
{% block heading %}Cups{% endblock %}
{% block subtitle %}<p class="page-subtitle">Optional subtitle</p>{% endblock %}
{% block content %}
  <!-- design-system markup here -->
{% endblock %}
```
Remove the old `<!DOCTYPE>`, `<html>`, `<head>`, inline `<style>`, the manual flash `{% with %}` loop, and the hand-rolled back-link — base.html provides all of them. **Preserve every `url_for`, form `action`/`method`, input `name`/`id`/`value`, `maxlength`/`required`, checkbox names, Jinja control flow, and custom filters (`|format_line`) exactly** — only markup/styling changes.

### Component-class vocabulary (use these; no need to read app.css)
- **Layout:** `.page` (provided by base.html), `.stack` (vertical full-width stack with gap).
- **Header:** `.page-header`, `.page-title`, `.page-subtitle`, `.back-link`, `.section-heading` (small uppercase divider label).
- **Buttons:** `.btn` (base) + one variant: `.btn-primary` (accent), `.btn-secondary` (outlined surface), `.btn-danger` (outlined red), `.btn-ghost` (subtle). Modifiers: `.btn-sm` (small inline action), `.btn-block` (full-width large CTA).
- **Cards:** `.card` (rounded surface w/ shadow). Forms styled as a card: `class="form card"`.
- **Lists / rows:** `.list` (rounded surface container, `<ul>`), `.list-item` (row, left content + right actions, hover state), `.list-content` (left column), `.list-title`, `.list-meta` (secondary line), `.list-actions` (right-aligned action group).
- **Badges/pills:** `.badge` (default neutral) + `.badge-line`, `.badge-status` (success-tinted), `.badge-info`.
- **Forms:** `.form` (vertical flex), `.field` (labeled field column), `.field-row` (horizontal row, children flex equally), `.check` (inline checkbox+label). Native `input`/`select`/`textarea` are styled globally (incl. focus ring + checkbox accent) — no class needed.
- **Flash:** `.flash` + `.flash-error` / `.flash-success` / `.flash-info`, wrapped in `.flashes` (base.html handles this automatically).
- **Empty state:** `.empty` (dashed centered placeholder).
- **Table:** `.table` (standings/score grids); `th.num`/`td.num` for right-aligned tabular numbers.
- **Utilities:** `.muted`, `.text-faint`, `.mt-4`, `.mb-4`.

### CSS variable names (app.css tokens)
Colors: `--color-bg`, `--color-surface`, `--color-surface-2`, `--color-border`, `--color-border-strong`, `--color-text`, `--color-muted`, `--color-faint`, `--color-accent`, `--color-accent-hover`, `--color-accent-contrast`, `--color-accent-soft`, `--color-accent-gradient` (primary-button bg; solid by default, gradient for `aurora`/`sunset` — see Accent theming), `--color-danger`(+`-soft`), `--color-success`(+`-soft`), `--color-info`(+`-soft`).
Other: `--font-sans`; spacing `--space-1`…`--space-7`; radius `--radius-sm|md|lg|pill`; `--shadow-sm`, `--shadow-md`; `--content-width`; `--transition`.

## Code Style & Conventions

- Keep it simple — don't over-engineer
- Prefer patterns already established in the codebase over introducing new ones
- Don't add abstractions for one-off use cases
- Don't add error handling for scenarios that can't happen

## Collaboration Style

Graham is a senior software engineer with ~10 years of experience. Don't simplify explanations or skip over technical details — he wants to understand decisions and tradeoffs. Ask questions before diving into non-trivial work.

## Documentation

Significant design decisions belong in the README, not buried in code comments or local notes. If a decision is worth remembering, it's worth putting where anyone reading the repo can find it.

## Claude Code Skills

Reusable agent skills live in `.claude/skills/` and **are committed** (a `.gitignore` negation re-includes that path while the rest of `.claude/` stays personal/local). They're shared tooling any session can invoke.

### `break-staging` — adversarial exploratory QA (staging only)

`.claude/skills/break-staging/SKILL.md` — an on-demand red-team sweep that tries to break the **staging** instance before changes reach prod. It's the exploratory-QA step of the autonomous coding pipeline: run it **after a staging deploy / feature preview** to hammer the app, then feed its findings back as regression tests.

- **What it does:** fans out parallel subagents across every endpoint — hostile/malformed input, out-of-order & double-submit session flows (spin/veto/voto/next-race/complete against the state machine), concurrent request pairs against the same in-progress cup (racing the non-atomic counter guards), plus a direct **staging-DB invariant audit** (counter caps, score/line-change consistency, referential integrity). Reports each finding with severity, a concrete repro, observed-vs-expected, and a **proposed pytest regression test** (using the `client` fixture + `tests/helpers.py`).
- **Change-awareness / focus-fire:** before the broad sweep it diffs what's deployed on staging against prod/`main` (deployed-commit and `git diff origin/main...HEAD`), maps the changed routes/columns/migrations/UI, and runs a **dedicated heavier attack pass on that currently-deployed-but-unmerged feature** (new enum values, migration backfill gaps, validation bypasses, broken old invariants) on top of the broad sweep — findings for the changed surface get their own report heading so it's obvious whether the new work is safe.
- **Staging-only guardrails (non-negotiable):** proves the target is staging (DB basename contains `staging`, `APP_ENV=staging`/`[STG]` title, `staging-app` service) before touching anything; before its first reseed it **fingerprints the staging DB against the deterministic seed baseline** (the seed leaves one in-progress fake cup, so a bare in-progress count can't be used) and **aborts only if the state looks like a *real* human session** — extra/real cups or non-seed player names — never stomping an active session; never touches the prod `app` container, `km_tracker.db`, or `km.graham-williams.com`; **reseeds `scripts/seed_staging.py --reset` before and after** so staging is left clean.
- **Access path:** the public `staging-km.graham-williams.com` is behind the shared app-password gate (`APP_PASSWORD`; the old Cloudflare Access email PIN was retired 2026-08-05), so the skill reaches staging **on the box** over Tailscale SSH (box SSH target + repo path are **not committed** — the executing agent gets them from local memory / private DEPLOY notes) by launching a **throwaway one-off container** from the `staging-app` service with `CSRF_PROTECTION=0` + `APP_PASSWORD=` + `CF_ACCESS_*` unset (blanking `APP_PASSWORD` is required, or every request 302s to `/login`), publishing loopback `127.0.0.1:18080`, sharing the `./data` volume so it hits the real staging DB — without rebuilding/restarting the live `staging-app` or prod. Optional `ssh -L` port-forward lets an agent drive it (incl. Playwright) from its own machine.
- **It informs only** — it does not fix bugs or open PRs; a follow-up session turns accepted findings into tests + fixes.

## UI Testing

After any UI change, run autonomous visual testing before asking for manual verification. Use Playwright in headless mode to take screenshots at these viewport sizes:

| Device | Width x Height |
|--------|---------------|
| Desktop | 1440 x 900 |
| Tablet (iPad) | 820 x 1180 |
| Phone (iPhone 16 Pro) | 393 x 852 |
| Phone (Pixel 9 Pro) | 412 x 915 |

Save screenshots outside the repo, in the session's scratch directory (e.g. `desktop_index.png`, `iphone_cup_session.png`). Include all screenshots in the PR description when opening the PR.

## Game Editions

The app supports multiple Mario Kart editions per cup session — **Wii**, **Switch (mk8dx)**, and a **mixed "Wii + Switch"** cup. The track list differs between editions, and **lines are Wii-only**; the other house rules are identical (`MAX_RACES=4`, `MAX_HALF_VETOES=3`, `MAX_VOTOES=4`, all in `app.py`).

- **`maps.py`** — `TRACK_SETS = {"wii": [...32...], "mk8dx": [...96...]}` (MK8DX = 48 base + 48 Booster Course Pass, 24 cups). **`TRACK_SETS` means "editions you can play a RACE on"** — `"mixed"` is deliberately NOT a member. `BASE_EDITIONS = ("wii", "mk8dx")` is the playable pair; `MIXED_EDITION = "mixed"`; `VALID_CUP_EDITIONS = frozenset(TRACK_SETS) | {MIXED_EDITION}` is the create-form whitelist. `EDITION_LABELS` maps the stored string to a display label (incl. `"mixed" → "Wii + Switch"`, which is what puts the third `<option>` in the picker). Helpers: `courses_for(edition)` (**raises `ValueError` for `"mixed"`** — see below), `edition_label(edition)`, `other_edition(edition)`, and `edition_order_label(cup_edition, first_edition)` → `"Wii → Switch"` for mixed, the plain label otherwise. `COURSES` remains a flat alias of the Wii list for backward compatibility.
- **Storage:** `cups.game_edition TEXT NOT NULL DEFAULT 'wii'` **plus `cups.first_edition TEXT` (nullable)** — the mixed cup's coin-flip winner; NULL for every pure cup. Chosen on the new-session screen (`cup_session_new.html` `<select name="game_edition">`), validated against `VALID_CUP_EDITIONS` in `cup_session_create`, and read back in the session/spin/complete routes to pick the right track set. **Every route that SELECTs a cup row for edition purposes must include `first_edition`**, and `row_value(row, key)` in `app.py` **enforces that loudly**: omitting the `default` argument means the column is REQUIRED and a missing one raises `KeyError`. It used to return `None` silently, which was the wrong trade — `None` → `edition_for_race` → `DEFAULT_EDITION` means a **Switch-first mixed cup renders and validates as Wii-first with no error anywhere**. Pass an explicit `default` only where absence is genuinely expected.
- **Display:** two Jinja filters, and picking the wrong one is how a mixed cup gets mislabeled.
  - **`cup_edition_label`** takes the **cup ROW** (`{{ cup|cup_edition_label }}`) and is what you want for a *cup*: it renders `"Wii"`, `"Switch"`, or a mixed cup's console order `"Wii → Switch"`. Used on `/cups` history and the cup edit page; the race/complete screens get the same string as a `cup_edition_label` context var. **The row must have `first_edition` in its SELECT** — `row_value` raises if it doesn't, deliberately, so a short SELECT is a loud 500 rather than a Switch-first cup silently labeled Wii-first.
  - **`edition_label`** takes a plain **edition string** (`{{ 'wii'|edition_label }}` → `"Wii"`) and is for a single *race* or console — e.g. the per-race console badges on the race page. It has no notion of a cup, so passing it `cup.game_edition` on a mixed cup yields the bare `"Wii + Switch"` with no order.
- **Spin wheel** (`cup_session_race.html`): slice colors are generated programmatically from `NUM_SLICES` (evenly-spaced HSL hues, alternating lightness) and label font size scales to the slice count — so any edition/size renders. Do **not** reintroduce a hardcoded per-track color array.
- **Course numbers:** each course shows its **1-based position** in the edition's `TRACK_SETS` list as `Name (N)` on the wheel, result label, and both override dropdowns — a quick "find it by number" reference (players count courses off the cup-select screen left-to-right, top-to-bottom, 4 per cup). The number is **display-only**: it's computed client-side from the slice index (`cup_session_race.html`) or `loop.index` (Jinja), and is **never stored or submitted** — `races.map`, the spin response `map`, and played-map matching all use the raw name. Because of this, **`maps.py` list order must match the on-screen cup-select grid.** Wii is 4 cups/row (nitro then retro). MK8DX is 6 cups/row and the DLC cups are **interleaved into rows 1–2, not appended**: row 1 = Mushroom, Flower, Star, Special, **Egg, Crossing**; row 2 = Shell, Banana, Leaf, Lightning, **Triforce, Bell**; then the 12 Booster cups in wave order (rows 3–4). Anchor tests in `tests/test_cup_session.py` (`test_*_courses_match_onscreen_cup_order`) pin the cup boundaries — reorder the list and they fail on purpose. Reordering the list is safe for history (names, not positions, are persisted).
- **Lines are Wii-only:** the line handicap (`-3/0/+3` deltas, `line_changes`, `players.line`) applies **only to Wii cups**. Switch (`mk8dx`) cups are lineless. **Three** authoritative server-side guards, all keyed on `cup_uses_lines(conn, cup_id)` (True iff `game_edition == 'wii'`): (1) `apply_line_adjustments()` returns early for non-Wii cups → no `line_changes`, no `players.line` change; (2) `zero_lines_if_lineless()` runs before validation/`save_scores` in `cup_session_submit` **and** `update_cup`, forcing `line=0`/`line_score=score` — so even a crafted POST carrying non-zero `lines[]` on a Switch cup can't persist a handicap; (3) the **raw score routes** `create_score` (`POST /scores`) and `update_score` (`POST /scores/<id>/edit`) zero `player_line` before computing `line_score`. **(3) is easy to miss and was a real hole** (found by the `break-staging` invariant audit, fixed 2026-08): those two routes stamp `players.line` onto the row unconditionally and never went through `zero_lines_if_lineless`, so `POST /scores` on a lineless cup persisted `line=5` / `line_score=score+5`. Any NEW path that writes `scores.line` must consult `cup_uses_lines` — the completion form is not the only door. **Mixed ("Wii + Switch") cups are lineless too** — by house rule, the line on a mixed cup is worked out manually. That falls out of the same `== 'wii'` test with **no extra branch**; don't add one. The line-entry UI is hidden per-edition in `cup_session_complete.html` and `cup_edit.html` via a **route-supplied `lines_on` context var** (`cup_uses_lines(conn, cup_id)`, passed by `cup_session_complete` and `edit_cup`) — the templates no longer re-derive it from a `game_edition == 'wii'` string test, so there is one server-side source of truth. Each row's `show_line = player.has_line and lines_on`; `data-has-line` reflects the gated value so the raw/line-score sync JS treats lineless rows as plain-points, and `cup_edit.html`'s add-player JS gates on `var linesOn = {{ lines_on|int }}` (**missing that one silently re-enables line inputs on newly added rows**). History line badges (`cups.html`) need no gate — mk8dx cups simply have no `line_changes` rows. Direct `/cups` cups have no edition picker so default to `wii` (lines apply). Tests: `test_mk8dx_cup_stays_lineless` (submits hostile non-zero lines), `test_mk8dx_edit_ignores_submitted_lines`, `test_wii_cup_still_applies_lines`, `test_*_complete_page_*_line_inputs`, and `test_{create,update}_score_route_stays_lineless` / `..._still_stamps_the_line_on_a_wii_cup` (guard 3, mixed + pure Switch, with a Wii control). **Note:** `POST /scores/<id>/edit` and `POST /scores/<id>/delete` also lack the completed-cup guard that `create_score` already has (added in #40/#52 — a friendly status/`deleted_at` SELECT plus a conditional INSERT) — that is **issue #63**, a separate concern, deliberately left open.
- **Mixed cups ("Wii + Switch", `game_edition = 'mixed'`)** — 4 races in **BLOCKS**: races 1–`RACES_PER_BLOCK` (=2) on the console a **server-side coin flip picked at cup creation**, then 2 on the other. Exactly one console swap.
  - **The per-race edition is DERIVED, never stored per race.** `edition_for_race(cup_edition, first_edition, n)` in `app.py` (pure cup → the cup's edition; mixed → `first_edition` for n ≤ 2, `other_edition` after). Why not a `races.game_edition` column? `races` rows are only INSERTed **as races are played**, so such a column could never answer "which console is the NEXT race on?" — and the wheel must be drawn before that row exists. Deriving makes the function total over n = 1..`MAX_RACES` and makes the 2-2 split structurally unbreakable. A hand-edited `'mixed'` row with a NULL/garbage `first_edition` falls back deterministically to `DEFAULT_EDITION` — never re-flips, never 500s.
  - **The flip happens exactly ONCE**, in `cup_session_create` via `flip_first_console()` (a named helper so tests monkeypatch it rather than `random.choice`), carried in the existing atomic conditional INSERT. Nothing else ever writes `first_edition`. The `#console-flip-modal` on the race page is **pure theater** — it animates a value already in the DB and rendered into the page; a `sessionStorage` key (`km-console-flip-<cup id>`) only suppresses a *replay* on refresh, so clearing it can at worst replay the animation, never re-roll the console.
  - **Row helpers** (`app.py`): `race_edition(cup, n)`, `courses_for_race(cup, n)`, `race_editions_map(cup)`, `played_maps_for_edition(cup, races, edition)`, `is_mixed_cup(cup)`.
  - **`courses_for("mixed")` RAISES `ValueError`.** It used to silently fall back to the Wii list for unknown editions — which would have let a Switch race record a Wii course. Every call site now passes a *race* edition, so the raise is unreachable in prod and fails loudly in tests if a call site is missed.
  - **Per-race course validation on BOTH write doors**, so a crafted POST can't record a Wii course on a Switch race: `cup_session_next_race` (note the **check order** — count/cap first, THEN the course check, because the race NUMBER determines the console) and the completion-form override loop in `cup_session_submit` (`courses_for_race(cup, i)` per race).
  - **Played maps are excluded PER CONSOLE** (`played_maps_for_edition`). **7 course names exist in both track lists** (Rainbow Road, Bowser's Castle, Mario Circuit, DS Peach Gardens, GCN DK Mountain, GCN Waluigi Stadium, SNES Mario Circuit 3) — a cup-wide exclusion would have removed the *other* console's same-named course from the second half's pool and greyed the wrong slice.
  - **Stale page across the swap** (two devices on one cup): the spin JSON returns `"edition"` and the client reloads on mismatch with the page's `RACE_EDITION`, rather than indexing a result into the wrong wheel. The **Manual override** path can't use that echo — it picks straight out of the page's own (possibly stale) `COURSES` — so the `next-race` handler **reloads on any error response**; without that the server's correct 400 would leave the page dead-ended, failing forever.
  - **Mixed cups are LINELESS** (house rule — the line is worked out manually). This needs **no new branch**: `cup_uses_lines` stays `game_edition == 'wii'`, so `zero_lines_if_lineless()` and `apply_line_adjustments()` already cover mixed. **Do not special-case `'mixed'` there.**
  - **Score entry is PER CONSOLE BLOCK** (issue #70, 2026-08). Each console's results screen starts from zero, so a mixed cup has TWO screens whose points must be added. The completion form collects them separately — `block1_scores[]` + `block2_scores[]`, labelled with the **real console names in played order** (`block_labels` from `block_edition(cup, n)`) — and the `scores[]` **total is CALCULATED**, computed from the halves (by `cup_finish.js` before the submit, and always again by the server) and marked **`readonly`**. It must be `readonly` and **never `disabled`**: a disabled input isn't submitted, so `player_ids[]`/`scores[]` counts would diverge and the issue-#45 misalignment guard would refuse the whole form.
    - **Schema:** `scores.block1_score` / `block2_score` (nullable) alongside the untouched `scores.score` (the cup TOTAL). Columns live on `scores`, **not a side table**, because `save_scores` is DELETE + re-INSERT — so every write path that doesn't know about blocks (manual `/cups`, `/cups/<id>/edit`) writes NULL automatically and `score == block1 + block2` holds **by construction**. A side table would survive those rewrites and silently disagree. `update_score` (`/scores/<id>/edit`) explicitly sets both to NULL: that form only knows the total, and a breakdown that lies about the number beside it is worse than none.
    - **Server is authoritative on the sum.** `parse_block_scores_from_form(form, scores_data)` (called from `cup_session_submit` **before** `zero_lines_if_lineless`/`validate_scores`, so ties are checked against the real total): both halves blank → row untouched; both present → set them **and overwrite the submitted total with their sum** (a stale/crafted total must never win); **exactly one present → `InvalidInput`** — that shape can't satisfy the invariant, and guessing the missing half is the exact failure class this feature exists to prevent. It reads the **RAW form arrays**, not the filtered `scores_data`, because `parse_scores_from_form` SKIPS rows with an empty `scores[]` — which is precisely what a no-JS blocks-only row looks like; those rows are INSERTed in form order via a cursor walked in lockstep (not keyed on `player_id`, which a duplicate-id submit would make ambiguous). `clear_blocks_if_not_mixed(cup, scores_data)` mirrors `zero_lines_if_lineless` as the authoritative guard: a **pure cup stores NULL blocks no matter what was posted**, and the route only *calls* the parser for mixed cups, so a pure cup's submit is byte-identical to before.
    - **A player with one half filled can't be confirmed.** The guided page keeps Next disabled until both halves are whole numbers and shows `app.BLOCK_HALF_MISSING_MSG` (injected as `halfRowMsg`, so the two wordings can't drift). It says **"use 0 if they scored nothing on that console"**; the realistic case is a player who joined mid-cup. **The server stays authoritative — don't weaken it.**
    - **An unchanged total KEEPS its breakdown (`preserve_block_scores`, exploratory-QA fix).** "A rewrite NULLs the blocks" was too broad: `/cups/<id>/edit` renders no block inputs and always resubmits the totals it displayed, so a **notes-only** edit silently destroyed a mixed cup's entire breakdown. `update_cup` now calls `preserve_block_scores(conn, cup_id, scores_data)` before `save_scores`: for each row the caller hasn't already resolved, it re-attaches the row's **own** stored halves **only when `block1 + block2` still equals the total being written**. So the invariant is what's enforced, not the mechanism — a row whose total actually moved still goes NULL, sibling rows are independent, pure cups (no stored halves) are unaffected, and `/scores/<id>/edit` still NULLs its own row only (since #63 it only edits an in-progress cup's rows, which carry no breakdown). **Don't "simplify" this back to an unconditional wipe.**
    - **The client's total math must match what the server will ACCEPT.** `parseInt` truncates (`"1e3"` → 1, `"2.5"` → 2) and would show a confident total for input the server rejects, so `cup_finish.js` reads every score and line through `wholeNumber()` (digits only); anything else counts as not filled in.
    - **Mixed cups are still LINELESS** — no line handling was added, and none should be.
    - **Layout of the cup forms (`/cups/new`, `/cups/<id>/edit`, #83, #119).** A line player's row on these two forms holds three number boxes plus name, placement, TB and remove: about 400px before the name, against ~318px of card at a 390px viewport (the page scrolled sideways) and ~448px at desktop (the name got ~60px and broke mid-word). So a `.score-row[data-has-line="1"]` **always** wraps onto two lines, at every width, with **no media query**: name + placement, then boxes, TB and remove. The name owns the first line; the boxes sit 4px apart and flex between a 3.5rem floor and 4.5rem; inputs keep the 1rem font and line-row boxes have no spin buttons (they reserved ~15px, enough to clip "-12" under a wider font). A lineless row keeps one line. **Tap targets:** remove clears a score, so on both row kinds the remove button and the TB label are each at least 24x24px, at least 12px apart, and remove sits at the row's right edge (`margin-left: auto` on a line row). `.score-name` is `min-width: 0; overflow-wrap: anywhere` so a long unbroken name wraps inside its box. The rules are a duplicated inline block that must stay identical in `cup_new.html` and `cup_edit.html`; both the server-rendered rows and the rows built by "Add a player" rely on `data-has-line`. The same name-wrapping rule covers the start-session player list, the race page's roster and half-veto line, and the photo mapping panel and the photo notes that echo player names (`app.css`). `tests/e2e/test_phone_layout.py` measures all of this in a real browser: on both forms at 360, 375, 390, 414, 430, 520, 768 and 1280px, `scrollWidth <= innerWidth`, text controls at 16px or more, filled boxes not clipping their value, the two-line shape and the tap-target sizes and gap; 11- and 12-letter names on one line and no mid-word break at 390 and 1280px; the mapping panel at 390px; and no sideways scroll on every other seeded GET page at 390 and 1280px. **Fonts:** the Mac's system font is narrower than the Linux and Android fallbacks, so a layout that fits by a few pixels locally can overflow in CI (the two nowrap photo buttons on `/cups/new` did at 320px, and now wrap). The suite therefore repeats the form checks at 320, 360 and 390px with a deliberately wider font injected (`WIDE_FONT_CSS`); keep new fit tests font-independent the same way. Known gap it does not assert: at **320px** the forms fit but a line row's remove button drops to a third line. The race page's `#manual-override` select is now 1rem and its controls are measured too (`test_race_buttons_*`).
  - **Two photos, one per console** (issue #70). `cup_photos.block` (nullable INTEGER) tags which block a photo belongs to; **NULL = "the cup's photo"** (every pure cup, every pre-feature row — no backfill). Tagged by **ORDINAL, never an edition string**: the console is derived via `block_edition(cup, block)` = `race_edition(cup, (block-1)*RACES_PER_BLOCK + 1)`, exactly like races, so a photo row can never disagree with `first_edition`.
    - **`POST /cups/<id>/photo/<block>`** (JSON `{image, mime_type}` → `{ok, block, edition, label}`) persists one block's photo on **its own request**, rejecting `block ∉ (1,2)` (400) and any non-mixed / cancelled / deleted / missing cup via a `create_score`-style conditional `INSERT … WHERE EXISTS` (rowcount 0 → 404). **Why per-photo POSTs and not a form field:** `MAX_CONTENT_LENGTH` is 1 MB and two downscaled photos are ~0.55–1.1 MB of base64, so one form would intermittently **413 with a flash-less error page** — the silent-drop class this repo already fought. **Do not raise `MAX_CONTENT_LENGTH`.** It also lets the swap photo be taken during race 2 (long before the completion form exists) and means **the mixed completion form carries no `photo_data` at all**, removing the async attach/submit race for mixed cups (a test asserts the field is absent).
    - **A mixed completion POST never stores a photo.** The mixed form carries no `photo_data`, but the completion route parsed it unconditionally, so a **crafted** POST could leave a mixed cup a `block = NULL` row: shadowed by the per-block thumbnails **and** unprunable (the retention `DELETE` compares `block = ?`, which never matches NULL), riding every Drive backup forever. `cup_session_submit` now short-circuits to `photo = None` on a mixed cup — a malformed smuggled payload can't bounce a valid submit either. The pure-cup form photo path is unchanged.
    - **`GET /cups/<id>/photo/<block>`** serves the newest photo for that block (same ETag/Cache-Control/304 as `cup_photo`). **`GET /cups/<id>/photo` is deliberately unchanged** — newest of ANY block; the `/cups` thumbnail and `test_newest_photo_wins_when_multiple` pin that. Replacing = another INSERT and newest-row-per-block wins, so a wrong-block upload is fixed by re-uploading rather than deleting. **RETENTION (added at the security gate): the block-upload route keeps exactly ONE row per `(cup_id, block)` — the newest — pruning the rest in the SAME transaction as the INSERT.** "Replace photo" is an ordinary action (blurry shot, wrong screen) and nothing ever serves an older row, so an append-only table would grow forever — and `scripts/backup.sh` snapshots the **whole DB** and pushes the **whole file** to Drive on every change, so each dead ~700 KB retake would be re-uploaded for the rest of time. The `DELETE` is scoped `cup_id = ? AND block = ?`, and `block = ?` is a non-NULL comparison, so **legacy blockless (whole-cup) rows can never be pruned** and other blocks/cups are untouched. (The pure-cup completion-form path is unchanged and still appends.) The response's `edition`/`label` come from a cup row **re-read if the pre-INSERT read missed** — otherwise the narrow interleaving "SELECT misses, conditional INSERT hits" turned a committed photo into a 500.
    - **Capture at the swap:** the race page renders a `#photo-block-1` panel when `show_block_photo_button` (mixed **and** `current_race` is `RACES_PER_BLOCK` or `+1` — race 2, where the screen is actually up, and race 3, where the reminder modal fires and needs the panel's hidden file inputs). It's labelled `finishing_console_label` — the console **actually finishing**, not the one coming up. `#swap-reminder-modal` carries the same control (its buttons are wired because `initBlockPhoto` queries them **document-wide by this block's input ids**), its dismiss button now reads **"Skip for now"**, taking a photo from inside it also dismisses it, and it keeps its `sessionStorage` one-shot. Skipping is always fine — that half just gets typed in.
    - **History/edit:** `/cups` and `/cups/<id>/edit` render **one thumbnail per block** for mixed cups, labelled with the real console (`block_photo_labels`); pure cups keep the single whole-cup thumbnail via the legacy route.
  - **Photo extraction is PER BLOCK, and each photo resolves exactly ONE base edition — its own console.** `_players_for_extraction(data, block)`: mixed + `block ∈ (1,2)` → `edition = block_edition(cup, block)` and **`partial_half = False`** (this photo IS the whole of that block, so it fills that block's field, not a cup total); mixed + **no** block → unchanged legacy behavior (`race_edition(cup, MAX_RACES)`, `partial_half = True`, `scores: {}`, `raw_rows` still returned so the read-only reference panel works); a `block` on a pure cup or the manual path → 400. `/extract-scores` also accepts `{cup_id, block}` with **no `image`** — it loads the newest stored photo for that block and base64s it server-side, which is how a swap photo becomes block-1 scores on the completion page (404 if none). The response gained `"block": n | null`.
    - **THE correctness rule of this feature.** `likely_characters(conn, ids, edition)` **RAISES outside `BASE_EDITIONS`** (same posture as `courses_for('mixed')`) and only ever looks at matches made on that one console. Measured on a real photo: a player's Wii character was a CPU on the Switch screen, and the matcher was only right because it never considered it. **If any code path ever uses one console's characters against the other's photo, that trap returns and would hand a player a CPU's score.** Worse on Switch specifically: the mk8dx prompt forces `is_highlighted=false` on every row, so nothing marks a CPU wearing somebody's character. The mitigations are that every row and score stays editable and look-alikes are never guessed: **never make a score read-only, never auto-submit.** (Switch highlight detection is **issue #65** — a separate tradeoff, deliberately not solved here.)
    - **Extraction cannot detect a STALE photo.** Also measured: a real photo taken one race early read **perfectly** while being 10 and 15 points short of the truth. So "extraction succeeded" must never be presented as "these are the final scores" — the **visible per-block breakdown** (two numbers and their sum, each named for its console) is the guard. Digit reading itself is reliable (36/36 rows across 3 photos × 3 runs, including ties) — trust the values, distrust the framing. And **`position` can duplicate** (one run returned two rows numbered 8) — never key anything on it.
    - **Client:** at the swap, `initBlockPhoto(opts)` in `static/js/photo_score.js` (race page only) uploads the first console's photo and shows a **server-confirmed** "<Console> photo saved ✓"; it never reads scores. The completion page's guided flow (`cup_finish.js`) uploads whichever photos are still missing, reads each stored photo with `{cup_id, block}`, and fills only that console's half.
    - **Privacy tradeoff, accepted deliberately:** a mixed cup sends **TWO photos to the Anthropic API — one per console — instead of one**, so twice as much living-room imagery leaves the box per cup. That is inherent to the feature (each console's screen has to be read on its own; reading one screen for both halves is the silently-wrong-number failure this exists to prevent). Photos are downscaled to ≤1200px JPEG before leaving the browser, extraction is optional (skip it and type the halves), and the whole thing is off without `ANTHROPIC_API_KEY`. Graham knows and accepts this.
    - **A pure cup is the same flow with one screen and no block number**: no block inputs anywhere, and its photo rides the form in `photo_data`.
  - **Both mixed-cup modals are one-shot per browser session** via `sessionStorage` (`km-console-flip-<id>`, `km-swap-reminder-<id>`) — their server-side gates are stateless (`no races yet` / `exactly 2 races`), so every refresh of that page would otherwise re-block the controls. The keys only suppress the *replay*; the outcome always comes from the DB, so clearing them can at worst re-show a modal, never change anything. The persistent `#second-console-banner` carries the swap message for the rest of the cup.
  - **Display:** per-race console badges on the race page, `Race N (Wii)` / `Race N (Switch)` labels + per-console dropdowns under the completion page's details, and a `cup_edition_label` Jinja filter (takes the cup **row**, not a string) rendering `"Wii → Switch"` in `/cups` history and on the edit page.
  - **Staging seed** (`scripts/seed_staging.py`) includes completed mixed cups in **both** console orders and parks the in-progress cup **exactly at the console swap**, so `break-staging` always has mixed data to hammer. Seeded mixed cups also carry a **per-block breakdown that adds up** (`split_blocks`) and a photo per block; the in-progress cup gets block 1's only (it's parked at the swap). Those photos are a **synthetic 1×1 JPEG** — this repo is public and a real standings photo is a picture of somebody's living room, so **never commit one** (tests and seeds use generated bytes). `.gitignore` now backs that up: **`*.jpg`/`*.jpeg`/`*.heic`/`*.heif` are ignored outright** (developing this feature means real photos sitting in the working tree as fixtures, two per cup, and a stray `git add .` in a public repo is a live risk — no JPEG has ever been tracked and the committed icons are `.png`/`.ico`). The `.env` rules were tightened the same way: **`.env*` with negations for `.env.example` and `.env.backup.example`**, so `.env.staging`/`.env.production` can't slip through a hand-maintained allowlist.
  - Tests: `tests/test_mixed_cups.py`, `tests/test_mixed_cup_block_photos.py`, `tests/e2e/test_mixed_cups.py`.
- **Adding an edition:** **this is now two different jobs.**
  - **A new *playable* edition** (a third console with its own track list): add the track list (in on-screen cup order — see Course numbers) + an `EDITION_LABELS` entry in `maps.py`; the select, routes, wheel, and display pick it up automatically. No schema change needed. Note editions default to Wii-style lines unless you extend the `apply_line_adjustments()`/template `lines_on` gate. Adding one to `BASE_EDITIONS` also makes `other_edition()` ambiguous — mixed cups assume a **pair**, so that would need a real redesign.
  - **A new *cup shape*** (like `mixed`) is NOT just a track list + label: it is **not** in `TRACK_SETS`, it needs its own storage (mixed added `cups.first_edition`), a derived per-race edition, per-race validation on both write doors, and its own handling in every place that assumes one track list per cup.

**Cup date / same-minute creates (issue #32, fixed):** `cups.date` is `DATETIME NOT NULL UNIQUE`. Auto-dated creates (`create_cup` default + `cup_session_create`) now stamp **second** precision (`%H:%M:%S`, not the old `%H:%M:00`), so starting/cancelling/restarting cups within the same minute no longer collides on the UNIQUE constraint. User-entered dates (`datetime-local`, minute resolution) still collide by design — that's the intended "a cup already exists at that time" guard for manual cups. Residual edge: two auto-creates in the same *second* still collide (not human-reachable; a `created_at`-column schema change would be the bulletproof fix if ever needed).

## Cup Session Rules (vetoes)

Per-cup mechanics for skipping a spun course, edition-agnostic (apply to Wii and Switch alike):
- **Half-veto** — per-player (`cup_players.half_veto_count`, cap `MAX_HALF_VETOES=3`), a **coin-flip** (50/50) attempt to skip the course; `POST /cup-session/<id>/half-veto`.
- **Voto** — shared per-cup pool (`cups.voto_count`, cap `MAX_VOTOES=4`), a **guaranteed** skip; `POST /cup-session/<id>/voto`.
- **Stale veto forfeit ("use it or lose it"):** a **one-time** check when **entering race `STALE_VETO_CHECK_RACE = 3`**. `apply_stale_veto_forfeit()` runs inside `cup_session_next_race` right after race 2 is recorded (recording race N−1 = entering race N): every player still holding **all** their half-vetoes (`half_veto_count == 0`) forfeits one (→ count 1, 2 left). Players who've used any are untouched; votoes are never affected. Idempotent (only `count == 0` rows bump, so re-running can't forfeit twice). A `flash(..., "info")` names who forfeited; it renders on the page reload the race-page JS does after `next-race`. Tests: `test_stale_veto_forfeit_*` in `tests/test_cup_session.py`.

### New-cup roster default (the last cup's players)

Both new-cup forms (`GET /cup-session/new` and the manual `GET /cups/new`) preselect **the roster of the last cup**, via one helper, `default_roster_players(conn)` in `app.py`. Everyone else stays in the "Add a player" select (built client-side from `all_players`).

- **Last cup** = the most recent cup with `deleted_at IS NULL AND status != 'cancelled'`, `ORDER BY date DESC, id DESC LIMIT 1`. "Last" is by `date`, not by id: a backdated manual cup does not become "last", and a cup entered with a future date holds the default until its date is corrected. `cups.date` is always a UTC `YYYY-MM-DD HH:MM:SS` string, so the text sort is chronological; it is also UNIQUE, so the `id DESC` is purely defensive. An in-progress cup counts, which only `/cups/new` can observe (`/cup-session/new` redirects to the live cup).
- **Its roster depends on the cup's state:**
  - **In progress** → its `cup_players` rows only (kept current by mid-cup roster editing). A standalone `POST /scores` for someone outside the roster does not add them.
  - **Finished** → the players with a `scores` row. That is the only record a manually entered cup (`POST /cups`) writes, and the one that later changes keep current: editing a finished session cup (`POST /cups/<id>/edit`) or deleting a score rewrites `scores` but leaves `cup_players` as it was, so `cup_players` is read only when the cup has no scores at all.
- **Cup dates are written through `format_cup_date(dt)`**, which zero-pads the year. `cups.date` sorts as text and glibc's `strftime('%Y')` does not pad, so a mistyped year such as `0026` used to be stored as `26-…` and sort after every real date, which would have made that cup the "last cup". The test for this only fails on Linux (macOS pads `%Y`). Since #90 the cup forms also refuse such dates outright: `local_date_to_utc()` (used by `create_cup`, `update_cup` and `cup_session_submit`) bounds `tz_offset` to ±1440 minutes through `parse_tz_offset()` and rejects a resulting UTC year outside 2000–2100, each with a flash. The completion form now rejects a bad date or offset (flash + redirect) instead of silently keeping the old date.
- **Fallback:** no such cup (fresh DB, or every cup cancelled/deleted), or one with nobody on it (e.g. a manual cup whose only score was deleted) → every player is preselected.
- **`players.default_cup` is a legacy, unused column.** The per-player "Default on new cups" checkbox and the `(default)` badge are gone and nothing reads or writes the column; it stays in `schema.sql` (`NOT NULL DEFAULT 1`, so inserts that omit it work) and in existing DBs, with no migration. A stale page that still posts `default_cup` is ignored.
- Tests: `tests/test_default_roster.py` (both forms, parametrized), the "Retired flag" block in `tests/test_players.py`, and the e2e `test_new_cup_shows_the_last_cups_players` / `test_new_cup_session_checks_the_last_cups_players`. E2E assertions go by player **name**: the e2e DB reset keeps the AUTOINCREMENT counters, so ids are not 1, 2, … in a full run.

### Mid-cup roster editing (add/remove players on an in-progress cup)

A cup's roster is set at creation but can be edited **while the cup is in progress** — the session flow writes no scores mid-cup (only at completion; a standalone `POST /scores` can add one to an in-progress cup, and the roster routes leave it alone), so only the `cup_players` join table changes; there's nothing to reconcile. UI: a compact `<details>` **"Edit players"** control in the race-page dashboard card (`cup_session_race.html`) — a ✕ per current player and an "Add a player…" `<select>` of players not yet in the cup (`available_players`, computed in `_get_cup_session`). Both are plain form POSTs that redirect back to the race page, so the reload always shows the live roster.

- **Routes** (both mirror the `create_score` / PR #58 guard style — the `status='in_progress' AND deleted_at IS NULL` check is **folded into the write** to close the TOCTOU, so a completed/cancelled/deleted/nonexistent cup is a friendly flash + redirect, never a 500; `<int:cup_id>` uses the bounded converter so an oversized id 404s):
  - `POST /cup-session/<int:cup_id>/players/add` — `cup_session_add_player`; form `player_id`. Conditional `INSERT ... SELECT ... WHERE EXISTS(in-progress cup)` with `half_veto_count=0`; `UNIQUE(cup_id, player_id)` makes a duplicate a friendly reject; a nonexistent player is rejected before the write.
  - `POST /cup-session/<int:cup_id>/players/remove` — `cup_session_remove_player`; form `player_id`. Conditional `DELETE` whose `WHERE` also carries `(SELECT COUNT(*) ...) > MIN_ROSTER_SIZE`, so the min-roster guard is atomic (two concurrent removes can't both drop below the floor). Rejects removing a player not in the cup.
- **`MIN_ROSTER_SIZE = 1`** — mirrors cup creation (`cup_session_create` requires "at least one player"); a cup can never be emptied of players.
- **Two invariants (verified + tested):**
  - **Late-add is NOT stale-veto-forfeited.** The forfeit is a one-time event in `cup_session_next_race` over the roster present when entering race 3; a player added afterwards keeps `half_veto_count=0` (all vetoes intact) — it simply wasn't there for that event. Not re-run on later races.
  - **Completion uses the LIVE roster + a freshness guard.** `cup_session_complete` renders players from `cup_players`, and `apply_line_adjustments` keys off the submitted scores (`len(scores_data)`), not any cached count. Because the roster is now mutable mid-cup, a **stale completion form** (rendered before an add/remove) would otherwise drive `save_scores`/`apply_line_adjustments` off the OLD roster — writing a score + `line_changes` row and shifting a **persistent `players.line`** for a player no longer in the cup (stale-remove), or skipping the now-applicable Wii 3-player handicap (stale-add). `cup_session_submit` therefore re-reads the live `cup_players` set and requires the submitted `player_ids[]` set to **exactly** match it (order- and duplicate-robust) before any write; a mismatch → flash "The player roster changed since this page loaded…" + redirect to the fresh `/complete` page, **nothing written, cup stays `in_progress`**. (parse_scores_from_form's #45 guard only catches unequal `player_ids[]`/`scores[]` *lengths*, not a roster mismatch.)
- Tests: `tests/test_roster_editing.py` (add/remove happy paths, all rejects incl. duplicate/below-min/not-in-cup/garbage-id/oversized-id/non-in-progress, 3→2 & 2→3 completion, late-add-not-forfeited, **stale-form 3→2 / 2→3 / duplicate-id rejected with nothing written + a matching-form positive control**).

### Guided cup finish (`cup_session_complete.html` + `static/js/cup_finish.js`)

Phone first: the last race leads straight to a big **Take photo**, then one screen per player, then a review with **Save cup**.

- **One plain form underneath.** The template renders an ordinary form (scores, lines, tiebreakers, courses, date, bets, notes) that works on its own. `CupFinish.start()` hides the score rows, shows the steps, keeps all state in one object `S`, and writes it into the form's own fields only in `syncForm()`, right before the submit. So the POST contract has one shape, and if the script fails to load or throws, `showPlainForm()` (or simply the untouched markup) leaves a usable form. `.finish-loading` hides the page until a step is chosen; the inline script at the end always lifts it. A cup that is already completed gets the plain form with its saved scores and a link to its edit page, and no script.
- **Steps:** *photo* (take, choose from library, skip; on a mixed cup the console still on screen first, then the other unless it was saved at the swap) → *reading* (spinner, "Type them instead") → *player n of N* in roster order → *review*. A failed, empty or hung read (the page waits 35 s, longer than the server's own limit) falls through to typing with the reason shown and the photo kept. Photo uploads and decodes have limits too, and Skip and Back work throughout. Skipping calls the upload off. **The last photo taken is the one stored and read:** the server keeps the last to arrive, so if an earlier upload was cut off without an answer (`unanswered`, kept in the draft), the next one is sent twice; if only the second send fails, the photo counts as saved and is read. When such an upload was skipped and no photo is known to be stored, review says it "may not have been saved" rather than "No … photo". A mixed cup's two photos are read one after the other: each read holds one of the two gunicorn workers for seconds. "Type them instead" drops the read under way and never starts the second. **A replaced photo changes nothing already entered until its read succeeds** (`stale` on the console): if it fails or is abandoned, the new photo is kept with the old picks and scores. With no API key the photo is attached and the scores are typed.
- **The guess rule is one pure function, `guessRows(rows, players)`**, re-run after every pick and every Next, and it only touches players nobody has settled: (1) exactly one free row wears their likely character and no other undecided player shares it (if the photo highlights any row, only highlighted rows count); (2) two or more look-alike rows free → **no pre-selection, never a gamble**; (3) as many highlighted rows as players and exactly one of each left → that one; (4) otherwise nothing. Its reasons are `app.PRESELECT_REASONS`; `test_guess_rule` pins each case.
- **A scoreboard row is the identity, never a character name** (Miis, custom names and Switch duplicates repeat). Rows of EARLIER players are disabled and name their holder; later players' guesses block nothing. When editing from review, taking a later player's row un-confirms them, guesses again and sends the user to them; Back cancels the whole edit; its snapshot goes through the same merge as a draft, so a line changed since can't come back.
- **Typing a score over a row:** over a row the page only GUESSED, it means the guess was wrong, so once the score is finished (leaving the box, Next or Back, never per keystroke) the row is released: free for others, not recorded. Typing its points again takes it back, if nobody has settled on it since. A guess still released when the cup is saved is posted with the trace (`row_index` null) and only noted on the read (`typed_over_json`, below). Over a row the person TAPPED, it means the digits were misread, so the row stays, and the read log shows both numbers. Tapping the selected row again changes nothing.
- **A score or line that can't be used** (a lone "-", out of range) counts as invalid, never as 0, and says why right above Next. A player without a valid score is never treated as confirmed.
- **Short list:** the highlighted rows, or on a photo with none, rows wearing any player's likely character; everything when nothing in it is free, and always behind **See all characters**.
- **Review:** places follow the same rule as history. Each tie gets its own question whose buttons stay in **roster order** and never move; only the results above re-sort. **An answer belongs to one exact tie** (`S.ties`, keyed by the tied players' ids and their total). If either changes, through a score, a line or the roster, the tie is asked again: a carried-over answer would move lines nobody decided on.
- **Names and characters are untrusted text:** `textContent` only.
- **The draft lives in `sessionStorage`** (`km-finish-<cup id>`, plus `-photo` for a pure cup's photo, stored separately so a full quota costs only the photo). A rejected submit is a redirect to a fresh page, and a locked phone may reload, so without it everything typed would be lost. On load the server's page wins on roster, names, lines and saved photos; the draft wins on what was entered. A new player becomes the next one to do. Blocked or full storage, or a broken draft, is ignored. `/cups` removes the drafts of the finished cups it lists; an unfinished cup or a rejected save keeps its draft. The home page, where a cancel lands, does the same for cancelled cups; tapping Cancel removes nothing itself, because the request can fail and leave the cup live.
- **Double taps:** whatever a tap brings up can sit under the finger (Next, Review and Save share a spot; scoreboard rows appear under **See all characters** and review rows), so `settle()` makes the whole form ignore taps for 350 ms after a step change, after the list expands, and after a pick that moved the rows. An ordinary pick moves nothing, so a quick Next counts. The status line above the rows keeps its height while a score is typed (`holdHeight()`), or finishing the score would move the rows under the tap that ended it. In e2e tests a Playwright click waits this out by itself; a key press or a raw mouse click doesn't. Save posts once, and if `syncForm()` throws nothing is sent.
- **Every player needs a score (issue #73).** `cup_session_submit` rejects a submit in which any rostered player's score is blank: the live roster is exactly who played, so a blank is a mistake. The check runs after the roster-freshness guard, names the missing players in form order ("Enter a score for Alice and Bob."), writes nothing and leaves the cup `in_progress`. The prefix is one constant, `app.MISSING_SCORES_MSG_PREFIX`, which the page uses too. **The manual history forms (`/cups/new`, `/cups/<id>/edit`) deliberately differ**: there a blank row means "no score for that player".
- Tests: `tests/e2e/test_cup_finish.py` (the flow, guess rule, ties, editing, failed and hung photos, double taps, reload and rejection, mixed cups, plain form, fit at 360px with a wide font); `tests/e2e/finish.py` has the shared "type everything" walk; server side in `tests/test_cup_session.py` and `tests/test_photo_matches.py`.

### Cup bets (`cups.bets`)

Optional free text for the bets made on a cup, stored apart from `notes` in a nullable `cups.bets TEXT` column (`schema.sql` plus a guarded `ALTER TABLE` in `db.run_migrations`, no backfill). There is no structure and no settlement logic: it is a note with its own label.

- **The "Any bets?" step:** bets are not on the setup screen. `cup_session_create` creates the cup without them and redirects to `GET /cup-session/<id>/bets` (`cup_session_bets`, `cup_session_bets.html`), a reminder to get bets in before the first race: a prefilled textarea, a primary **Save bets** and a secondary skip link (**No bets — start racing**, or **Back to racing** once bets exist) that is a plain link to the race page and writes nothing. Both actions are full-width and at least 64px tall. It is a reminder, not a gate: there is no schema flag and the race page never redirects to it. `POST /cup-session/<id>/bets` (`cup_session_save_bets`) writes the bets with one guarded UPDATE (`status = 'in_progress' AND deleted_at IS NULL`); a completed, cancelled, deleted or nonexistent cup gets a flash and a redirect to `/cups` with nothing written (rowcount 0), and the GET is a 404 for them. The global `csrf_origin_check` covers the POST. The race page's Bets card has an **Edit** link back to this page to change bets mid-cup; with no bets the race page shows a quiet **Add bets** link (`#add-bets-link`) in the card's place, so skipping the step never strands a cup.
- **Written** exactly like notes (stripped; empty or whitespace-only is NULL) by four doors: the bets step (`cup_session_save_bets`), the completion form (`cup_session_submit`, in both branches of the conditional completing UPDATE), manual Add Cup (`create_cup`) and Edit Cup (`update_cup`). Each guard that writes nothing on a rejected request writes no bets either (bets step on a cup that is not live, #78 empty edit, #120 live cup, every completion reject). On the completion form and Edit Cup, a request with **no `bets` key keeps the stored bets** (`bets = CASE WHEN ? THEN ? ELSE bets END`, inside the same guarded UPDATE), while a present field replaces them and a blank one clears them to NULL; notes keep their old rule, where a missing key means none.
- **Read** by the bets step (prefilled), the race page (`_get_cup_session`; a read-only `#cup-bets` card with an Edit link, below the race controls, so a long entry never pushes the wheel or the action buttons down; replaced by an Add bets link when NULL), the completion form (prefilled `#cup-bets` textarea next to Notes), the edit form, and `/cups` history (its own `.list-meta` line labelled "Bets:", after notes). Every display is Jinja-escaped, keeps line breaks (`white-space: pre-wrap`) and wraps a long unbroken string (`overflow-wrap: anywhere`).
- **Staging seed** puts `SEED_BETS` on every fourth completed cup and on the in-progress cup. The break-staging fingerprint keys on counts, names and the live cup's shape, so bets do not affect it.
- Tests: `tests/test_cup_bets.py` (the redirect, the bets step's GET/POST and guards, every other write door, blank to NULL, escaping, CSRF), `tests/test_db.py::test_migration_adds_bets_to_existing_db`, and `tests/e2e/test_cup_bets.py` (Start Cup → bets step → race page → Edit → completion → history, the skip path, the bets page's big buttons and fit, 16px boxes, long bets wrapping at 320/390/1280px). `tests/e2e/test_phone_layout.py` seeds `LONG_BETS` on every cup and lists the bets page in `OTHER_PAGES`. E2e tests that start a cup through the UI now skip the bets step (`#skip-bets-link`) to reach the wheel.

## Photo Score Entry

Photograph the end-of-cup standings screen and pre-fill the score form (shipped from `feature/photo-score-entry`). Extraction uses the Claude API; the photo itself is always saved with the cup.

- **Optional feature, gated on `ANTHROPIC_API_KEY`.** `extraction.py:extraction_enabled()` checks the env var; a context processor exposes `photo_extraction_enabled` to all templates. **No key → graceful degradation:** `/extract-scores` returns 503, the score forms show attach-only photo controls, manual entry is untouched. The key is wired through `docker-compose.yml` **and** `docker-compose.staging.yml` (`${ANTHROPIC_API_KEY:-}`, optional) from the box `.env`; documented in `.env.example` and `DEPLOY.md`.
- **`extraction.py`** owns the Claude call — model `claude-sonnet-4-6`, `client.messages.parse()` with a Pydantic `Standings(rows: [{position, character, points, is_highlighted}])` schema, one image block (base64) + prompt. **Time limit:** a read gets `EXTRACTION_TIMEOUT_S` (25) in all, SDK retries and the waits between them included, then becomes an ordinary logged `ExtractionError`; gunicorn would kill the worker at 30 s, unlogged. The SDK's `timeout` only covers one attempt, so the call runs in a thread with a deadline. An abandoned thread is told so by a flag, checked in an httpx request hook before each attempt, so it never pays for a retry nobody waits for. It closes its own client: closing it from the waiting thread would free a socket still in use. **Unusable replies** (cut off at `max_tokens`, prose, not JSON) make the SDK raise plain `ValueError`s; they become an `ExtractionError` too, with the raw reply, stop reason and token counts copied from the HTTP response into `meta` for the log. **Edition-aware + highlight-as-hint (revised 2026-07 after real-photo validation):** `extract_standings(image_b64, media_type, edition=None, meta=None)` builds the prompt (the optional `meta` dict is filled with the model, prompt and response/error metadata for the read log below) via `build_extraction_prompt(edition)`, and the route threads the cup's edition through. The model always returns ALL rows; `is_highlighted` marks HUMAN rows. **Wii** prompt describes the ONE real cue that holds across BOTH Wii results layouts (single vertical 12-row list *and* the two-column trophy/credits screen — positions 1–6 left, 7–12 right): a **human row is a SOLID/OPAQUE colored bar**, a **CPU row is SEMI-TRANSPARENT/TRANSLUCENT** (track shows through). The layouts differ only in shape, not in the cue (the earlier "white outline box" idea was dropped). **Switch (`mk8dx`)** has **no reliable human-vs-CPU cue**, so its prompt does NO highlight detection — it just reads position/character/points and leaves `is_highlighted=false` for every row (the "P1/P2 badge" idea was wrong and removed). `is_highlighted` defaults `False` so absent flags don't break parsing. All anthropic/API failures are wrapped in `ExtractionError`. Dev script `scripts/validate_extraction.py <photo>` calls the **real** API to sanity-check phone photos (one API call; never run by tests). **Real-photo findings that drove this:** the highlight signal is real but the model misses it under dark/glare photos and across the two Wii screens, and it's one non-deterministic read — so highlight is a **safe hint for auto-fill, and the human's own pick is the guarantee**, never a hard filter.
- **Route `POST /extract-scores`** (JSON): `{image: <base64>, mime_type: image/jpeg|png}` plus either `cup_id` (live session — players/edition come from the cup) or `edition` + `player_ids` (manual `/cups/new` form). Response `{scores: {player_id: points}, ambiguous: [names], unmatched_players: [names], raw_rows: [{position, character, points, is_highlighted}, ...], likely_characters: {player_id: character|null}, read_id}`. `read_id` is the logged read (null if logging failed; also on the 502 body). The live page guesses from `raw_rows` + `likely_characters`; `/cups/new` uses `scores`. Hostile-input posture matches the rest of the app: bad base64/mime/oversize/ids → 4xx JSON, no key → 503, upstream API failure → 502, never a 500 (`tests/test_photo_extraction.py`).
  - **Per-IP throttle on the PAID call (added at the security gate — `EXTRACT_RATE_LIMIT_MAX` = 10 per `EXTRACT_RATE_LIMIT_WINDOW` = 5 min).** Every extraction is billed to Graham's Anthropic key and the app sits behind **one shared house password friends have**; there was previously **no limit of any kind** on this route (only the login gate and the JWKS refetch are limited). The stored-photo path removed even the natural brake of having to upload an image — a 22-byte `{"cup_id":1,"block":1}` makes the server ship ~1 MB to Anthropic, and the caller chose that photo's size (measured: 50 requests → 50 paid calls in 0.26 s). `_extract_rate_limited(_client_ip())` is the same lock+dict sliding window as the login limiter, **including the same caveats**: per-process, so N gunicorn workers means N× the ceiling (accepted — it converts an unbounded loop into a small constant), and `CF-Connecting-IP` is trusted only because the app is reachable solely through the tunnel. The check sits **immediately before `extract_standings`**, so a malformed request costs nothing and can't spend a real user's quota; a mixed cup (two photos + retries) is nowhere near the limit. Trip → **JSON 429** with an `error` sentence, which both score pages show verbatim next to their type-by-hand fallback. **The bucket is module state shared by every test client, so `tests/conftest.py` and `tests/e2e/conftest.py` clear `_extract_calls` per test** — don't remove that or unrelated tests will start 429ing. **Be honest about the real ceiling:** `entrypoint.sh` runs gunicorn with `--max-requests 1000 --max-requests-jitter 50`, so a worker recycle *drops the bucket entirely*. Against a determined authenticated caller the bound is therefore closer to "10 paid calls per ~1000 requests per worker" (~1% of requests billable) than a hard 10-per-5-minutes — a ~100× improvement on unbounded, not a real quota. This is the **same defect class as issue #68** (the login limiter is resettable the same way); fixing either properly needs shared state this app deliberately doesn't have. Don't quote the 10/5min figure as if it were a guarantee.
- **Likely characters** (`likely_characters(conn, player_ids, edition)` in `app.py`): the character a player is expected to be is the one on the scoreboard row they were **last matched to on that console**, if that cup is completed, not deleted, and was saved within `LIKELY_CHARACTER_HOURS` (24, by `photo_matches.created_at` in server UTC, never the editable cup date). Otherwise none, with a reason (`never_matched`, `last_match_too_old`). There is no setting to maintain. `players.default_character_wii` / `default_character_switch` are legacy columns that nothing reads or writes.
- **Confirmed matches** (`photo_matches`): one row per player per console screen: cup, player, edition, block, the read and row index, the row's character/position/points, what was pre-selected and why (`PRESELECT_REASONS`), and whether the person changed it. The completion form posts them in a hidden `photo_matches` JSON field that carries **ids and row indexes only**; `record_photo_matches()` takes the character and points from the logged read, and checks that the read is of this cup and block. It runs in the completing transaction, inside a savepoint. **A bad or missing trace is ignored and never blocks saving**, and a value SQLite can't store costs only that player's row. The one exception: a disk-level SQLite error can roll back the whole transaction, scores included, so `record_photo_matches()` re-raises when the transaction is gone, rather than let the route report an unsaved cup as saved. A player whose score was only typed has no row; if they typed it over a guess, the guess goes into the read's `typed_over_json` instead, where likely characters never look. The manual form records nothing. No foreign keys, so history never pins a player.
- **Server-side matching, highlight-as-safe-hint** (`match_standings_to_players` in `app.py`; fills `scores` for the manual form and is what the log explains): rows are matched to players by **likely character**. Per player (casefold+strip compare): exactly ONE **highlighted** row wears it → **auto-fill**; 2+ highlighted → `ambiguous`. If NO highlighted row matches but **some** row in the photo is highlighted → the character only appears on CPU rows, so leave the player **`unmatched`** (they probably switched characters, and must NOT get the CPU's points). **Zero-highlight fallback:** if no row is highlighted anywhere (detection miss, or **Switch — which by design never highlights**), use character-only matching (unique fills; 2+ → ambiguous; 0 → unmatched). A character shared by 2+ players is `ambiguous`; a player with no likely character is `unmatched`.
- **Mix-and-match review UI** on the manual form (`static/js/photo_score.js` + the `#photo-score`/`.photo-mapping` block in `cup_new.html`): after extraction, a panel renders one `<select>` per roster player listing **ALL** extracted rows — **highlighted (human) rows first, each marked ★** under a "Human players ★" optgroup, the remaining (CPU) rows selectable under an "Other rows" optgroup — so the user can always hand-pick the right row even when highlight detection missed it. Each dropdown is pre-selected to the server's auto-fill (reconstructed client-side from the already-filled score inputs, preferring highlighted rows) or "— leave blank —". A row chosen by one player is disabled in every other dropdown (live, across all rows). Selecting fills that player's `.score-input` and dispatches the existing `input` event (line-sync + placement recalc run as when typed); blank clears it. **Score inputs are never disabled and a hand-typed value is never clobbered by the panel** — the dropdown is a convenience, manual entry always wins. A **count-mismatch warning** (`# highlighted rows ≠ roster size`) and an **unassigned-highlighted-row callout** show as banners, both keyed off the HIGHLIGHTED set and suppressed when zero rows are highlighted (Switch / detection miss). Panel styles in `app.css` (`.photo-mapping*`, `.photo-map-*`). Still **never auto-submits**. Covered by `tests/e2e/test_photo_attach.py::test_mapping_panel_mix_and_match`. (Mid-cup roster add/remove from the panel is a deliberate future follow-up, NOT built here.)
- **Manual form frontend** (`static/js/photo_score.js`, initialized by `cup_new.html`; the live cup's page shares only its `downscalePhoto()`): Take photo (`capture="environment"`) / Upload photo buttons, canvas downscale to ≤1200px JPEG (~0.8 quality), preview, fills `.score-row[data-player-id]` inputs and dispatches `input` events so line-sync/placement JS runs. **Never auto-submits** on its own — the human always reviews. The base64 lands in a hidden `photo_data` field so the photo is saved on submit.
- **Silent-drop guards** (the attach is async, so a submit could otherwise race it or follow a failed decode unnoticed): (1) a prominent `.photo-attach-status` indicator — success-tinted "Photo attached ✓" / danger-tinted decode-error message (styles in `app.css`; a failed decode also clears `photo_data` + the preview; the muted `.photo-status` line is extraction progress only); (2) a **submit guard** on the manual form — submit while a downscale is pending is blocked and auto-resumed via `form.requestSubmit()` when it settles, and submit after a failed attach requires `confirm("Your photo didn't attach — submit without it?")`; (3) the photo buttons **ship `disabled`** (`data-photo-input` attributes, no inline onclick) and are enabled + wired by photo_score.js — if the script never loads, the picker can't open, so no pick happens unguarded. The guided finish needs none of this: it only moves on once the photo is ready, and review says whether each photo is saved. When a photo is persisted, both submit paths flash **"Cup recorded — photo saved."** (`success`).
- **Extraction busy UX (manual form):** while the `/extract-scores` fetch is in flight, a pure-CSS spinner (`.photo-extract-spinner` in `app.css`, static ring under `prefers-reduced-motion`) shows beside the `.photo-status` line and the form's submit button gets the `disabled` attribute (visual `.btn:disabled` style) — cleared on completion, error/502/network failure, or a superseding new pick. UX only: the submit guard above remains the safety backstop, and attach-only mode (no API key) never engages it. Covered by `tests/e2e/test_photo_attach.py`.
- **Photo persistence:** `cup_photos (id, cup_id, image BLOB, mime_type, created_at, block)` — stored as a BLOB **deliberately** so photos ride along with the existing rclone→Drive DB backups (no separate volume/backup story; photos are downscaled so growth is modest). Saved inside the same transaction as the scores in `create_cup` and `cup_session_submit`; saving never requires extraction to have run. A **malformed** `photo_data`/`photo_mime` rejects the whole submit with a flash. `GET /cups/<id>/photo` serves the newest blob with its stored mime (404 if none); `/cups` shows a thumbnail linking to it, and the **cup edit page** shows the photo full-width (linked to full-size; `edit_cup` passes `has_photo`). `MAX_CONTENT_LENGTH` was raised 256KB → **1MB** for the photo payloads — **do not raise it further**; the second photo a mixed cup needs gets its own request precisely so the body stays under it (see the mixed-cup section).
  - **`block` is NULL for everything described in this section** — it tags a MIXED cup's per-console photo (1/2) and NULL means "the cup's photo". A mixed cup uses a different flow entirely: **two photos, one per console**, each POSTed on its own to `/cups/<id>/photo/<block>`, extracted against **its own** console's edition, filling **its own** half — see **Mixed cups** above. The `partial_half` suppression documented there now applies only to a **blockless** mixed request (the legacy path); a request naming a block auto-fills normally, because the field it fills is that block's score, not the cup total.

### Photo read log (`photo_match_failures`, debug only)

`/extract-scores` writes one row for **every** photo read that got as far as the model, so a wrong guess can be debugged later. The table keeps its original name. The app itself only reads it back to check a completed cup's matches.

- **Outcomes:** `matched` (everyone filled), `no_history` (the only blanks are players with no recent character: routine), `unmatched` (any other blank) and `extraction_error`. A 4xx, a 429 or a 503 writes nothing.
- **What a row holds:** outcome, request kind (`cup` | `block` | `manual`), cup id and block, where the photo came from (`upload`, or `stored` plus the `cup_photos.id`), the cup's `game_edition`/`first_edition`, the one edition used, `partial_half`, **every player's likely character at that moment with the cup and time it came from, or why there was none** (`players_json`; rows from before likely characters hold the old default columns instead, and stay readable), every extracted row, what the matcher filled (with the row index) and each blank player's **reason**, the response body, the model, the exact prompt, the API response id/request id/stop reason/token counts/raw text, the error message, and the photo (bytes, mime, sha256, size). Matching is logged **before** the `partial_half` suppression. Schema comments in `schema.sql`.
- **Reasons come from the matcher itself:** `match_standings_to_players(..., diagnostics=None)` records each player's outcome at the branch that decides it (`PHOTO_MATCH_REASONS` in `app.py`: `matched_highlighted_row`, `matched_unique_row`, `no_recent_character`, `character_shared_by_players`, `multiple_highlighted_rows`, `character_only_on_cpu_rows`, `character_not_on_screen`, `multiple_rows_no_highlight`), so they can't drift from the real logic. Its return value is the same either way. What the page itself pre-selected, and what people chose, is in `photo_matches` (by `read_id`).
- **It never gets in the way:** the write uses its own connection and **never raises** (`_record_photo_read` catches everything, logs via `app.logger.exception` and returns None), so a logging problem only costs the `read_id`.
- **Retention:** only `unmatched` and `extraction_error` rows keep `image`, and only the newest `PHOTO_MATCH_LOG_KEEP_IMAGES` (15) of those, because every change pushes the whole DB to Drive. Routine reads never store one, so they can't push a useful photo out. Rows keep sha256, size and all metadata. The table keeps its newest `PHOTO_READ_LOG_KEEP_ROWS` (1000) rows plus any that `photo_matches` refers to. No foreign keys: rows survive player deletion. Both tables are created on existing DBs by `CREATE TABLE IF NOT EXISTS` at startup; `typed_over_json` came later, so `run_migrations` adds it, and any future column goes there too.
- **Privacy:** these are the same photos already kept in `cup_photos`; the log adds at most 15 copies. Tests use synthetic bytes, and a real photo must never be committed.
- **Reading it:** `scripts/photo_match_failures.py` (read-only; uses `DB_PATH` from the env/`.env`). No args lists the newest reads worth a look: each blank player's reason, and any read whose pre-selection somebody **corrected**, or where the saved score differs from the points of the row they were matched to (misread digits) or, for a player saved without a row, a guess that was typed over (the page's own from `typed_over_json`, else the matcher's if the points differ), even if the matcher had filled everyone. A read whose photo was taken again says `replaced by read #N` instead, since its guesses were never saved; `--all` adds routine reads. `--show <id>` prints one entry as JSON with pre-selected vs final row per player, the row's points next to the saved score, and the cup's **final recorded scores** (the block's score for a block read, block 2's for a `partial_half` read, else the total). `--image <id> <outpath>` writes the photo, from the cup's own copy if the log didn't keep one. It exits non-zero if the DB file doesn't exist rather than creating an empty one, and also reads backups that predate `photo_matches` or `typed_over_json`. On the box run it in the container: `docker exec km-tracker-app-1 python scripts/photo_match_failures.py`. Covered by `tests/test_photo_match_failures.py` and `tests/test_photo_matches.py`.

## Line Finder (`/line-finder`)

A **read-only** analysis page answering one question for one hard-wired pair of players: *how many points should the second player get at the start of a cup so that it is a coin flip?* — per format (Wii cup, Switch cup, mixed 2 + 2), with the evidence behind the number (chart, per-line tables, margin trend, backtest, line history, the cups). No write path, no new dependencies, vanilla JS + inline SVG.

- **Routes:** `GET /line-finder` (page, `templates/line_finder.html`) and `GET /line-finder/data` (JSON the page renders from). Both responses carry `Cache-Control: no-store`. Query params: `half_life` (int 14…365, or `none`/`all` = unweighted; default 90), `two_player` (`0`/`1`, default 0 — keep only cups where `n_players == 2`), plus view-only `actual`/`fitted` (`0`/`1`, default 1) so a shared URL opens the same way. Empty values fall back to the default; anything else is a **400** (`parse_line_finder_params` raises `InvalidInput`), never a 500. Both routes are GET-only and sit behind the password gate like every page (not in `GATE_EXEMPT_PATHS`). Home has a "Line Finder" link.
- **Players:** `line_finder.DEFAULT_PLAYERS = ("Naked Graham", "EVDV")` — first = the favourite, second = who *receives* the line. Override with **`LINE_FINDER_PLAYERS="Name A,Name B"`** (read at request time; malformed → default). It exists only so **staging** can point at two seeded players — `docker-compose.staging.yml` sets `Test Toad,Dummy Diddy`, and `seed_staging.py` gives that pair cups on every console plus three head-to-head ones (`TWO_PLAYER_CUP_INDEXES`; seeded completed cups now also write `cup_players`). Prod needs no variable. If either name has no `players` row, the page shows a friendly empty state and the JSON returns `{"available": false, …}`.
- **Data (`line_finder.load_pair`):** cups with `status='completed' AND deleted_at IS NULL` where **both** players have a `scores` row. Margin = favourite's raw `scores.score` − receiver's raw `scores.score` (**never** `line_score`). `n_players` = `cup_players` count, falling back to the `scores` count for hand-entered cups (`POST /cups` writes no `cup_players`). Also reads both players' `scores.line` per cup (the receiver's is "the line actually used"; the backtest scores "used" as the **net** `b_line − a_line`, because the app decides winners on `line_score`), the receiver's `line_changes` **restricted to the pair's own completed cups** (a change from a cup the favourite wasn't in is never serialised), and `players.line` (stored line today). The JSON carries only what the page renders (cup ids only on `cups[]`, which links each row to `/cups/<id>/edit`).
- **Math (`line_finder.py`, pure, unit-tested):** cup weight `w = 0.5 ** (age_days / half_life)` (`None` → 1). Per edition, the recency-weighted **per-race edge** `mu = Σ w·m / Σ w·r` and unweighted per-race sd `sqrt(Σ (m − r·mu)² / Σ r)` are pooled over *samples*: a pure cup is `(margin, r=4)`, and each block of a **mixed cup with a per-console breakdown** is `(block margin, r=2)` credited to **its own console** (block 1 = `first_edition`, block 2 = the other; a mixed cup with NULL blocks still counts for the mixed actual curve but adds nothing here). Format models: Wii ~ N(4mu_w, (2sd_w)²), Switch likewise, Mixed ~ N(2mu_w + 2mu_s, 2sd_w² + 2sd_s²); fitted win % at line L = 1 − Φ((L − mean)/sd); sd needs ≥ 2 samples per edition, else "not enough cups". **Recommended line = model mean rounded half away from zero** (`recommend()` — deliberately NOT Python's banker's `round()`, which turns 12.5 into 12 and would read as a bug; don't "fix" it back) **— always the point estimate, even inside the noise** (Graham's call 2026-09-19, replacing an earlier rule that zeroed it and quietly favoured the stronger player on thin data; `recommend_line()` also returns a `within_noise` flag when `|mean| < SE`, which the tile shows as "inside the noise" plus a note that even the sign is uncertain — it never changes the line; a negative line renders on the tile as "<favourite> +N"). SE is the standard error of the cup-level mean (`sd_cup/√n`, the two-console analogue for mixed), shown beside the line together with, outside the noise, the nearest half-point ("use +8½ to rule out ties"). The raw fitted mean and SE stay in the JSON as they are; the one rule feeds the tiles, chart markers, shaded table rows and the backtest walk alike. **Actual win %** at L counts real cups of that format (a tie at L = half a win). **Pairs-proxy rule:** the mixed actual curve uses real mixed cups when ≥ 1 exists; otherwise every Wii cup × every Switch cup (`m = w/2 + s/2`), labelled "from Wii×Switch pairs" wherever it appears, with the proxy count mentioned in a note when real cups exist. Lines grid −10…35 in half steps (tables show the integers). **Backtest:** chronological walk, each cup recommended from only the cups before it (≥ 12 prior *races* — three cups' worth — of each console involved, counted in races so mixed blocks don't satisfy it three-for-three; else "not enough history"), tallied under the backtested line vs the net line actually used. Weights in the backtest are relative to each cup's own date (the weighted mean is scale-invariant, so this equals using today). A `cups.date` without a 4-digit year (a mangled row from the old unbounded `tz_offset`) is skipped and counted in `skipped_unparseable_dates`, never raised.
- **Sanity numbers** (the seeded staging pair, `Test Toad` vs `Dummy Diddy`, "all cups equal" — date-independent): Wii n=6, fitted +2.4 ± 7.2 → **even** (inside the noise); Switch n=2, +25.3 ± 9.3 → +25; Mixed n=2 real cups, +13.9 ± 5.9 → +14. Verified against prod data on 2026-09-18 (real figures deliberately not recorded here — this repo is public). The sd is the spec's population-style spread around the weighted mean, so it reads slightly tighter than a sample sd.
- **Page (`static/js/line_finder.js`, `.lf-*` styles in `app.css`):** controls (2-player, show actual/fitted, half-life slider whose far-right stop is "all cups equal") mirror the query string via `history.replaceState` and re-fetch the JSON (slider debounced 150 ms; actual/fitted toggles are client-side only). Everything is built with `createElement`/`textContent` — player names come from the DB. Series colors are the fixed `--lf-wii`/`--lf-switch`/`--lf-mixed` tokens (light + dark), deliberately not accent-themed. Tables scroll inside `.lf-table-wrap`; the page never scrolls sideways at 393 px (checked with Playwright). Static assets are referenced with plain `url_for('static', …)` like the rest of the app (no cache-busting scheme exists in this repo).
- **Tests:** `tests/test_line_finder.py` — weights, per-race pooling incl. mixed blocks, actual curve with ties, pairs proxy vs real-mixed switch-over, rounding incl. "even", not-enough-cups paths, backtest walk, 2-player filter, the DB loader's exclusions, route/JSON shape, param validation, empty state, gate, and a check that the seeded staging pair has cups on every console.

## Planned Features

Running list of features under consideration. Not commitments — ideas to pull from when planning new work.

- **Group cups by session** — a "session" is a game night containing multiple cups played back-to-back. Add a parent Session entity so the UI can show "Game Night 2026-04-12: 4 cups" rather than a flat list.
- **Bet tracking** — players typically bet on cups or sessions. Record who bet what, who won, and settlement status. Schema TBD.
- **Record cup completion time, not start time** — live cup sessions currently stamp `cups.date` when the session starts (`status = 'in_progress'`). For accurate session history the timestamp should reflect when the cup finishes. Options: update `date` at completion, or add a separate `completed_at` column and keep `date` as start. Note the `UNIQUE` constraint on `date` — a schema change may be needed.
- **Soft-delete everywhere** — extend the `deleted_at` pattern (already on `cups`) to all tables so nothing is truly deleted. Helpful for debugging.
- **Visual refresh (mobile-first)** — clean, minimal, flat design. Mobile-first. Explore wheel animation library during this refactor.
- **Friendly URL** — custom domain or hostname instead of raw IP on local network.
- **Stats & Leaderboards** — standings, wins, trends across cups. Referenced in README but not yet implemented.
- **Overtime support** — ties sometimes trigger a 2-race overtime cup. Currently manual; could be formalized in the cup-session flow.

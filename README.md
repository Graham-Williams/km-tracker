# KM Tracker

A tracker and suite of tools for Kario Mart game nights.

## Features

- **Player Management** — add, edit, and remove players
- **Cup & Score Tracking** — record cups with per-player scores, placements, and tiebreaker results
- **Last Roster Carried Forward** — a new cup starts with the players of the last cup already selected (everyone, before the first cup); add or drop players from there
- **Lines (Handicaps)** — optional per-player handicap that adjusts scores and auto-adjusts after 3-player cups based on placement
- **Cup Sessions** — guided race-by-race cup flow with a spinning wheel course picker, half-veto/voto mechanics, and score entry at the end
- **Game Editions** — choose **Mario Kart Wii** (32 tracks), **Mario Kart 8 Deluxe** (96 tracks: 48 base + 48 Booster Course Pass), or a mixed **Wii + Switch** cup per session. On a pure cup only the track list differs — all house rules (race count, vetoes, votoes, line deltas) are identical across editions
- **Mixed Cups (Wii + Switch)** — a 4-race cup split across both consoles in blocks: a coin flip at cup creation picks which console goes first, then it's 2 races there and 2 on the other. The wheel, the course validation, and the "already played" list all follow the current race's console. Because each console's scoreboard starts from zero, a mixed cup is scored **per console**: photograph the first console's results before you switch (there's a button on the last race of the first block, and a skippable reminder at the swap), photograph the second at the end, and each photo fills in **its own half** — the cup total adds itself up. Either half can be typed by hand instead; photos are always optional, and a saved photo can be replaced later. Mixed cups are lineless
- **Cup Bets** — after Start Cup, an "Any bets?" step reminds everyone to get their bets in before the first race (save them as free text, or skip straight to the wheel). The bets show on the race page with an Edit link (or an Add bets link if the step was skipped), can be changed again when the cup is completed or edited later, and appear on their own line in cup history; a manual Add Cup takes them too. They are kept separate from notes; there is no settlement logic
- **Stats & Leaderboards** — track standings, wins, and trends across cups
- **Game Night Utilities** — tools to assist with running sessions smoothly

## Getting Started

### Setup

```bash
# Python 3.12, NOT the Mac's system python3 (3.9) — the pinned dependency set
# requires >= 3.10, and a 3.9 venv fails the install with a confusing
# "no matching distribution" for versions that definitely exist.
uv venv --python 3.12 .venv
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/playwright install chromium   # for the e2e suite
```

### Running the App

```bash
.venv/bin/python app.py
```

The server starts on port 8080 with debug mode enabled (auto-reloads on code changes).

### Accessing the App

| From | URL |
|------|-----|
| Laptop (browser) | `http://localhost:8080` |
| Phone or other device | `http://<laptop-ip>:8080` |

To find your laptop's local IP, check the Flask startup output — it prints both `127.0.0.1` and your network IP. You can also run:

```bash
ifconfig | grep "inet " | grep -v 127.0.0.1
```

Your phone must be on the same WiFi network as your laptop.

### Database

The app uses SQLite. By default the database file is created at `db/km_tracker.db` in the project root. To store it elsewhere (e.g., a synced folder like Google Drive), create a `.env` file:

```
DB_PATH=/path/to/your/km_tracker.db
```

A timestamped backup (UTC) is created in a `backups/` directory alongside the database each time the app starts, organized by date:

```
backups/
  2026-03-21/
    km_tracker_20260321T031522456Z.db
    km_tracker_20260321T194837012Z.db
```

### Schema Migrations

Fresh databases are created from `schema.sql`. For changes to **existing** tables (which `CREATE TABLE IF NOT EXISTS` can't apply), `db.run_migrations()` runs on every startup (called from `init_db()`, which the Docker entrypoint invokes before serving). Each migration is guarded by a `PRAGMA table_info` check so it is idempotent and safe to run repeatedly against a populated production DB. Example: the `cups.game_edition` column (multi-edition support) is added via `ALTER TABLE ... ADD COLUMN game_edition TEXT NOT NULL DEFAULT 'wii'`, which backfills existing cups to Wii; `cups.first_edition` (mixed cups' coin-flip winner) follows the same pattern as a nullable column, so pure cups need no backfill. To add a new migration, append another guarded step to `run_migrations()` and mirror the final shape in `schema.sql` — `tests/test_db.py::test_fresh_db_matches_migrated_db` compares a fresh DB against a migrated one and fails if you update only one.

### Staging Database

To run the app against a separate sandbox database (useful for testing new features without touching real data), add a second path to your `.env`:

```
STAGING_DB_PATH=/path/to/your/km_tracker.staging.db
```

Then run with the `--staging` flag:

```bash
.venv/bin/python app.py --staging
```

The startup log prints which database is active (`[STAGING]` or `[prod]`). The staging DB is auto-created on first run from `schema.sql`, and gets the same timestamped backups as prod (in a `backups/` directory next to the staging file).

### Running Tests

```bash
# Unit and integration tests (fast)
.venv/bin/pytest tests/ --ignore=tests/e2e -v

# End-to-end browser tests (requires Playwright)
.venv/bin/pytest tests/e2e/ -v

# All tests
.venv/bin/pytest -v
```

#### Playwright Setup

E2e tests use [Playwright](https://playwright.dev/python/) to drive a real browser. Install the browser binary once after setting up the venv:

```bash
.venv/bin/playwright install chromium
```

## Running with Docker

Build and start the container:

```bash
docker compose up --build
```

The SQLite database is persisted to a `data/` directory via a volume mount.

`SECRET_KEY` is **required** — compose will refuse to start without it. Put it
(and `TUNNEL_TOKEN` for the tunnel) in a gitignored `.env` file rather than passing
secrets inline on the command line (which leaks them into your shell history). Copy
`.env.example` to `.env` and fill in the values; see [DEPLOY.md](DEPLOY.md) for how
to generate them. `.env` is gitignored — never commit it.

To stop:

```bash
docker compose down
```

### Hosting / Deployment

To self-host on a headless Linux box and expose it to the internet via a Cloudflare
named tunnel (gated behind Cloudflare Access), see [DEPLOY.md](DEPLOY.md). The compose
file includes a `cloudflared` service for this; secrets come from a gitignored `.env`.

## License

MIT

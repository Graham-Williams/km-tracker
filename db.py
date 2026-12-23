import os
import shutil
import sqlite3
from datetime import datetime, timezone

SCHEMA_PATH = os.path.join(os.path.dirname(__file__), "schema.sql")
DEFAULT_DB_PATH = os.path.join(os.path.dirname(__file__), "db", "km_tracker.db")


def get_db_path():
    return os.environ.get("DB_PATH", DEFAULT_DB_PATH)


def get_connection(db_path=None):
    if db_path is None:
        db_path = get_db_path()
    db_path = os.path.abspath(db_path)
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA foreign_keys = ON")
    # Lock-contention hardening (issue #42). Under concurrent writes SQLite
    # raises "database is locked" if it can't grab the lock instantly; these
    # PRAGMAs make writers queue and let readers proceed while a writer holds
    # the lock, so contention no longer surfaces as HTTP 500s.
    #   - busy_timeout: wait up to 5s for the lock instead of failing at once.
    #     Per-connection, so it must be set every time.
    #   - journal_mode=WAL: readers don't block on a writer. This is a
    #     persistent DB-level setting; re-issuing it per connection is a cheap
    #     idempotent no-op. On a :memory: DB WAL is unavailable and the PRAGMA
    #     silently reports "memory" — harmless, we never assert WAL there.
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.row_factory = sqlite3.Row
    return conn


def backup_db(db_path=None):
    if db_path is None:
        db_path = get_db_path()
    db_path = os.path.abspath(db_path)
    if not os.path.exists(db_path):
        return
    now = datetime.now(timezone.utc)
    date_str = now.strftime("%Y-%m-%d")
    time_str = now.strftime("%Y%m%dT%H%M%S") + f"{now.microsecond // 1000:03d}Z"
    directory = os.path.dirname(db_path)
    name = os.path.splitext(os.path.basename(db_path))[0]
    backup_dir = os.path.join(directory, "backups", date_str)
    os.makedirs(backup_dir, exist_ok=True)
    backup_path = os.path.join(backup_dir, f"{name}_{time_str}.db")
    shutil.copy2(db_path, backup_path)


def run_migrations(conn):
    """Apply schema changes that CREATE TABLE IF NOT EXISTS can't make on an
    already-populated DB. Each step is guarded so it is safe to run on every
    startup (idempotent)."""
    # Add cups.game_edition for DBs created before multi-edition support.
    # Existing rows backfill to 'wii' via the column DEFAULT.
    cup_columns = {row["name"] for row in conn.execute("PRAGMA table_info(cups)")}
    if "game_edition" not in cup_columns:
        conn.execute(
            "ALTER TABLE cups ADD COLUMN game_edition TEXT NOT NULL DEFAULT 'wii'"
        )

    # Add cups.first_edition for DBs created before mixed-edition cups. Holds
    # the coin-flip winner ('wii'|'mk8dx') for a game_edition='mixed' cup and is
    # NULL for every pure cup — so existing rows need no backfill. The per-race
    # edition of a mixed cup is DERIVED from this column (races 1..2 on it, 3..4
    # on the other console), never stored per race.
    if "first_edition" not in cup_columns:
        conn.execute("ALTER TABLE cups ADD COLUMN first_edition TEXT")

    # Add cups.bets for DBs created before cup bets. Free text, kept apart from
    # notes, nullable: an existing cup simply has no bets, so no backfill.
    if "bets" not in cup_columns:
        conn.execute("ALTER TABLE cups ADD COLUMN bets TEXT")

    # Legacy, unused since photo_matches (like default_cup). Still added so an
    # old DB ends up with the same columns as a fresh one.
    player_columns = {row["name"] for row in conn.execute("PRAGMA table_info(players)")}
    if "default_character_wii" not in player_columns:
        conn.execute("ALTER TABLE players ADD COLUMN default_character_wii TEXT")
    if "default_character_switch" not in player_columns:
        conn.execute("ALTER TABLE players ADD COLUMN default_character_switch TEXT")

    # Add cup_photos.block for DBs created before per-block (mixed-cup) photos.
    # NULL means "the cup's photo" — which is exactly what every existing row
    # is, and what every pure cup keeps writing — so no backfill is needed.
    # The table itself comes from schema.sql (CREATE TABLE IF NOT EXISTS), which
    # init_db always runs before this; only the new column needs a step.
    photo_columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(cup_photos)")
    }
    if "block" not in photo_columns:
        conn.execute("ALTER TABLE cup_photos ADD COLUMN block INTEGER")

    # Add scores.block1_score / block2_score for DBs created before mixed-cup
    # per-block score capture. Nullable, no backfill: an existing row has no
    # block breakdown and `score` already holds the (correct) cup total.
    score_columns = {row["name"] for row in conn.execute("PRAGMA table_info(scores)")}
    if "block1_score" not in score_columns:
        conn.execute("ALTER TABLE scores ADD COLUMN block1_score INTEGER")
    if "block2_score" not in score_columns:
        conn.execute("ALTER TABLE scores ADD COLUMN block2_score INTEGER")

    # photo_match_failures (the /extract-scores read log) and photo_matches are
    # created by schema.sql's CREATE TABLE IF NOT EXISTS, which init_db always
    # runs before this. Repeating their DDL here would only give the two copies a
    # way to drift; only a column added later needs a step.
    read_columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(photo_match_failures)")
    }
    if "typed_over_json" not in read_columns:
        conn.execute("ALTER TABLE photo_match_failures ADD COLUMN typed_over_json TEXT")


def init_db(db_path=None):
    if db_path is None:
        db_path = get_db_path()
    db_path = os.path.abspath(db_path)
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    backup_db(db_path)
    conn = get_connection(db_path)
    with open(SCHEMA_PATH) as f:
        conn.executescript(f.read())
    run_migrations(conn)
    conn.commit()
    conn.close()

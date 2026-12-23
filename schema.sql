CREATE TABLE IF NOT EXISTS players (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    default_cup BOOLEAN NOT NULL DEFAULT 1,  -- legacy, unused: new cups preselect the last cup's roster
    line INTEGER NOT NULL DEFAULT 0,
    has_line BOOLEAN NOT NULL DEFAULT 0,
    default_character_wii TEXT,     -- legacy, unused: photo matching uses photo_matches
    default_character_switch TEXT   -- legacy, unused: photo matching uses photo_matches
);

CREATE TABLE IF NOT EXISTS cups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    date DATETIME NOT NULL UNIQUE,
    notes TEXT,
    deleted_at DATETIME,
    status TEXT NOT NULL DEFAULT 'completed',
    voto_count INTEGER NOT NULL DEFAULT 0,
    game_edition TEXT NOT NULL DEFAULT 'wii',
    first_edition TEXT,             -- mixed cups only: coin-flip winner ('wii'|'mk8dx'); NULL for pure cups
    bets TEXT                       -- free-text bets for the cup, kept apart from notes; NULL when none
);

CREATE TABLE IF NOT EXISTS cup_players (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cup_id INTEGER NOT NULL,
    player_id INTEGER NOT NULL,
    half_veto_count INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY (cup_id) REFERENCES cups(id),
    FOREIGN KEY (player_id) REFERENCES players(id),
    UNIQUE(cup_id, player_id)
);

CREATE TABLE IF NOT EXISTS races (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cup_id INTEGER NOT NULL,
    race_number INTEGER NOT NULL,
    map TEXT NOT NULL,
    FOREIGN KEY (cup_id) REFERENCES cups(id),
    UNIQUE(cup_id, race_number)
);

CREATE TABLE IF NOT EXISTS line_changes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cup_id INTEGER NOT NULL,
    player_id INTEGER NOT NULL,
    line_before INTEGER NOT NULL,
    line_after INTEGER NOT NULL,
    FOREIGN KEY (cup_id) REFERENCES cups(id),
    FOREIGN KEY (player_id) REFERENCES players(id),
    UNIQUE(cup_id, player_id)
);

CREATE TABLE IF NOT EXISTS cup_photos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cup_id INTEGER NOT NULL,
    image BLOB NOT NULL,
    mime_type TEXT NOT NULL,
    created_at DATETIME NOT NULL,
    block INTEGER,          -- mixed cups: which BLOCK (1 = first console, 2 = second) this
                            -- screen belongs to. NULL = "the cup's photo" (every pure cup,
                            -- and every row written before per-block photos existed).
                            -- Tagged by ORDINAL, never an edition string: the console is
                            -- derived from (game_edition, first_edition, block) so a photo
                            -- row can never disagree with the cup's coin flip.
    FOREIGN KEY (cup_id) REFERENCES cups(id)
);

CREATE TABLE IF NOT EXISTS scores (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cup_id INTEGER NOT NULL,
    player_id INTEGER NOT NULL,
    score INTEGER NOT NULL,
    line INTEGER NOT NULL DEFAULT 0,
    line_score INTEGER NOT NULL,
    won_tiebreaker BOOLEAN,  -- nullable: ties are allowed and don't always need to be broken
    block1_score INTEGER,    -- mixed cups only: this player's points on the FIRST console.
    block2_score INTEGER,    -- mixed cups only: their points on the SECOND console.
                             -- Both NULL for pure cups (and for a mixed cup entered as a
                             -- plain total). `score` always holds the cup TOTAL; when the
                             -- blocks are set, score == block1_score + block2_score by
                             -- construction — save_scores DELETEs + re-INSERTs every row,
                             -- so any write path that doesn't know about blocks writes NULL
                             -- rather than leaving a stale half behind.
    FOREIGN KEY (cup_id) REFERENCES cups(id),
    FOREIGN KEY (player_id) REFERENCES players(id),
    UNIQUE(cup_id, player_id)
);

-- Which scoreboard row each player was matched to when a cup was completed: at
-- most one row per player per console screen, written in the completion
-- transaction (app.record_photo_matches). A player whose score was only typed
-- has no row. Two readers: the next cup's guesses (app.likely_characters: the
-- last character on that console within 24 hours) and the read log script,
-- which compares the page's guess with what the person chose. character /
-- position / points are copied from the logged read, never from the browser.
-- No foreign keys on purpose: this is history, and must not block deleting a
-- player.
CREATE TABLE IF NOT EXISTS photo_matches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at DATETIME NOT NULL,   -- UTC 'YYYY-MM-DD HH:MM:SS' the cup was saved (not cups.date)
    cup_id INTEGER NOT NULL,
    player_id INTEGER NOT NULL,
    edition TEXT NOT NULL,          -- the console of this screen: 'wii' | 'mk8dx', never 'mixed'
    block INTEGER,                  -- 1|2 on a mixed cup, else NULL
    read_id INTEGER NOT NULL,       -- photo_match_failures.id of the read the row came from
    row_index INTEGER NOT NULL,     -- index into that read's raw_rows_json (the row's identity)
    character TEXT NOT NULL,
    position INTEGER NOT NULL,
    points INTEGER NOT NULL,        -- as read; the saved score may have been corrected by hand
    preselected_row_index INTEGER,  -- what the page guessed, NULL = no guess
    preselect_reason TEXT,          -- app.PRESELECT_REASONS: why it guessed, or why it didn't
    changed BOOLEAN NOT NULL        -- 1 = the page guessed and the person chose another row
);
CREATE INDEX IF NOT EXISTS idx_photo_matches_player
    ON photo_matches (player_id, edition, created_at);

-- Debug log for photo score extraction (POST /extract-scores). One row for
-- EVERY photo read, good or bad (the name predates that), holding everything
-- needed to replay the decision later: the players' likely characters AT THAT
-- MOMENT and where they came from, every row the model read, what the matcher
-- filled and why each other player was left blank, the prompt, the API response
-- metadata and, for the reads worth looking at, the photo itself. Its id goes
-- to the browser as read_id, and record_photo_matches reads raw_rows_json back
-- when the cup is saved; otherwise only scripts/photo_match_failures.py reads
-- it. Write-once, never updated except to NULL `image` beyond the newest
-- PHOTO_MATCH_LOG_KEEP_IMAGES rows that hold one, and deleted beyond the newest
-- PHOTO_READ_LOG_KEEP_ROWS unless photo_matches refers to the read. No foreign keys on purpose:
-- the log must survive player deletion and outlive whatever it describes.
CREATE TABLE IF NOT EXISTS photo_match_failures (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at DATETIME NOT NULL,   -- UTC 'YYYY-MM-DD HH:MM:SS'
    outcome TEXT NOT NULL,          -- 'matched' | 'no_history' (blank only for lack of a recent character)
                                    -- | 'unmatched' (>=1 other blank player) | 'extraction_error'
    request_kind TEXT NOT NULL,     -- 'cup' | 'block' (mixed-cup console block) | 'manual' (/cups/new)
    cup_id INTEGER,                 -- NULL for 'manual'
    block INTEGER,                  -- 1|2 for 'block', else NULL
    photo_source TEXT NOT NULL,     -- 'upload' (in the request) | 'stored' (read from cup_photos)
    stored_photo_id INTEGER,        -- the cup_photos.id read when photo_source = 'stored'
    cup_game_edition TEXT,          -- snapshot of cups.game_edition (NULL for 'manual')
    cup_first_edition TEXT,         -- snapshot of cups.first_edition (NULL for 'manual'/pure cups)
    edition_used TEXT NOT NULL,     -- the ONE base edition the prompt and the matcher used
    partial_half BOOLEAN NOT NULL DEFAULT 0,  -- blockless mixed request: response auto-fill suppressed
    players_json TEXT NOT NULL,     -- [{player_id, name, likely_character, likely_cup_id, likely_matched_at,
                                    -- likely_none_reason}]; rows from before likely characters hold
                                    -- [{player_id, name, default_character_wii, default_character_switch, character_used}]
    raw_rows_json TEXT,             -- [{position, character, points, is_highlighted}] as the model returned them
    any_highlighted BOOLEAN,
    matched_json TEXT,              -- {player_id: {name, character, points, row_index, position, is_highlighted, reason}} BEFORE partial_half suppression
    ambiguous_json TEXT,            -- [{player_id, name, character, reason}] BEFORE suppression
    unmatched_json TEXT,            -- [{player_id, name, character, reason}] BEFORE suppression
    response_json TEXT,             -- the JSON body returned to the browser (minus read_id, which is this row's id)
    model TEXT,
    prompt_text TEXT,               -- the exact prompt sent with the photo
    response_id TEXT,               -- Anthropic message id
    request_id TEXT,                -- Anthropic request id (success or API error)
    stop_reason TEXT,
    input_tokens INTEGER,
    output_tokens INTEGER,
    response_text TEXT,             -- the model's literal text output
    error_text TEXT,                -- 'extraction_error' only: the exception message
    image BLOB,                     -- the exact photo read: 'unmatched' and 'extraction_error' only, newest N
    mime_type TEXT NOT NULL,
    image_sha256 TEXT NOT NULL,     -- kept after `image` is NULLed, so the photo can still be
    image_bytes INTEGER NOT NULL,   -- matched against cup_photos / a backup
    typed_over_json TEXT            -- {player_id: {row_index, character, points, reason}}: the page's guesses that
                                    -- somebody typed another score over. Set when the cup is saved; NULL when none
);

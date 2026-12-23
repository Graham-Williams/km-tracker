from datetime import datetime, timedelta, timezone

from db import get_connection


def create_player(client, name, has_line=False):
    data = {"name": name}
    if has_line:
        data["has_line"] = "on"
    return client.post("/players", data=data, follow_redirects=True)


def create_cup(client, date="", notes="", tz_offset="", player_id="1", score="50"):
    """Create a cup with one score (required). Ensure a player exists first."""
    return client.post(
        "/cups",
        data={
            "date": date,
            "notes": notes,
            "tz_offset": tz_offset,
            "player_ids[]": [player_id],
            "scores[]": [score],
            "lines[]": ["0"],
        },
        follow_redirects=True,
    )


def create_cup_with_scores(client, date, player_scores, lines=None, tiebreaker_ids=None):
    """Create a cup with multiple players and scores.

    player_scores: list of (player_id, score) tuples.
    lines: optional list of line values per player. If None, fetches from DB.
    tiebreaker_ids: optional list of player_ids who won tiebreakers.
    """
    player_ids = [str(pid) for pid, _ in player_scores]
    if lines is None:
        conn = get_connection()
        lines = []
        for pid, _ in player_scores:
            row = conn.execute("SELECT line FROM players WHERE id = ?", (pid,)).fetchone()
            lines.append(str(row["line"]) if row else "0")
        conn.close()
    else:
        lines = [str(l) for l in lines]
    data = {
        "date": date,
        "notes": "",
        "tz_offset": "",
        "player_ids[]": player_ids,
        "scores[]": [str(score) for _, score in player_scores],
        "lines[]": lines,
    }
    if tiebreaker_ids:
        data["tiebreakers[]"] = [str(pid) for pid in tiebreaker_ids]
    return client.post("/cups", data=data, follow_redirects=True)


def start_inprogress_cup(client, player_ids=("1", "2")):
    """Start a live cup session (status='in_progress') and return its id.

    Standalone scores (POST /scores) can only be written to an in-progress cup
    (issue #40), so tests that exercise that endpoint need a live cup as target.
    """
    client.post("/cup-session/new", data={"player_ids[]": list(player_ids)})
    conn = get_connection()
    row = conn.execute(
        "SELECT id FROM cups WHERE status = 'in_progress' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    conn.close()
    return row["id"]


def create_score(client, cup_id=1, player_id=2, score=100, won_tiebreaker=False):
    data = {
        "cup_id": str(cup_id),
        "player_id": str(player_id),
        "score": str(score),
    }
    if won_tiebreaker:
        data["won_tiebreaker"] = "on"
    return client.post("/scores", data=data, follow_redirects=True)


def seed_match(player_id, character, edition="wii", hours_ago=1.0, cup_status="completed",
               deleted=False):
    """Record that a player was last matched to `character` on one console, as a
    completed cup's saved photo match would. Returns the cup id."""
    now = datetime.now(timezone.utc)
    conn = get_connection()
    n = conn.execute("SELECT COUNT(*) FROM cups WHERE id < 0").fetchone()[0]
    # A negative id, so a test's own cups still count up from 1. Back-dated:
    # cups.date is unique, and the likely character must never come from it.
    cup_id = -1 - n
    conn.execute(
        "INSERT INTO cups (id, date, status, game_edition, deleted_at) VALUES (?, ?, ?, ?, ?)",
        (cup_id, f"2001-01-01 00:{n // 60:02d}:{n % 60:02d}", cup_status, edition,
         "2001-01-02 00:00:00" if deleted else None),
    )
    conn.execute(
        "INSERT INTO photo_matches (created_at, cup_id, player_id, edition, read_id, "
        "row_index, character, position, points, changed) "
        "VALUES (?, ?, ?, ?, 0, 0, ?, 1, 60, 0)",
        ((now - timedelta(hours=hours_ago)).strftime("%Y-%m-%d %H:%M:%S"), cup_id,
         player_id, edition, character),
    )
    conn.commit()
    conn.close()
    return cup_id


def players_with_characters(client, players):
    """Create players matched to a character on each console earlier tonight.
    players: (name, wii_character, switch_character); None means no match there.
    Returns their ids in order (1.. in a fresh DB)."""
    ids = []
    for name, wii, switch in players:
        create_player(client, name)
        conn = get_connection()
        player_id = conn.execute("SELECT id FROM players WHERE name = ?", (name,)).fetchone()["id"]
        conn.close()
        if wii:
            seed_match(player_id, wii, "wii")
        if switch:
            seed_match(player_id, switch, "mk8dx")
        ids.append(player_id)
    return ids

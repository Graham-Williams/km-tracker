#!/usr/bin/env python3
"""Read the photo read log (the photo_match_failures table).

/extract-scores writes a row there for every standings photo it reads, and
saving the cup records which row each player ended up with (photo_matches). By
default this lists the reads worth a look: the matcher left someone blank for a
reason other than having no recent character, the model call failed, or a person
changed what the page had pre-selected or the score that came with it. A read
whose photo was taken again says which read replaced it. This script is
read-only.

Usage:
    python scripts/photo_match_failures.py               # newest 20 worth a look
    python scripts/photo_match_failures.py --all         # routine reads too
    python scripts/photo_match_failures.py --limit 100
    python scripts/photo_match_failures.py --show <id>   # one entry in full, with the
                                                         # guess and the final row per
                                                         # player, and the final scores
    python scripts/photo_match_failures.py --image <id> <outpath>

Reads DB_PATH from the environment or the repo's .env, like the app. On the box
run it inside the app container (the DB is owned by the container user):
    docker exec km-tracker-app-1 python scripts/photo_match_failures.py --show 3
"""

import argparse
import hashlib
import json
import os
import sys

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)

from dotenv import load_dotenv  # noqa: E402

from db import get_connection, get_db_path  # noqa: E402

JSON_COLUMNS = (
    "players_json", "raw_rows_json", "matched_json", "ambiguous_json",
    "unmatched_json", "response_json", "typed_over_json",
)


# The saved score to hold against a matched row's points: that console's half on
# a mixed cup, else the cup score.
SAVED_SCORE_SQL = (
    "CASE m.block WHEN 1 THEN s.block1_score WHEN 2 THEN s.block2_score ELSE s.score END"
)
MATCHES_WITH_SCORES_SQL = (
    "FROM photo_matches m LEFT JOIN scores s "
    "ON s.cup_id = m.cup_id AND s.player_id = m.player_id"
)


# Reads where the matcher's own guess for somebody isn't the score they were
# saved with. typed_over_json holds the PAGE's guesses that were typed over;
# this also covers cups saved without it.
GUESS_NOT_SAVED_SQL = (
    "SELECT f.id FROM photo_match_failures f, json_each(f.matched_json) g "
    "JOIN scores s ON s.cup_id = f.cup_id AND s.player_id = CAST(g.key AS INTEGER) "
    "WHERE json_extract(g.value, '$.points') <> "
    "CASE WHEN f.block = 1 THEN s.block1_score "
    "WHEN f.block = 2 OR f.partial_half THEN s.block2_score ELSE s.score END"
)


def _loads(value):
    return None if value is None else json.loads(value)


def _printable(value):
    """Names and characters are free text (a photo can say anything); keep
    control characters out of the terminal."""
    return "".join(c if c.isprintable() else "?" for c in str(value))


def _has_matches_table(conn):
    """A backup from before photo_matches existed is still readable."""
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'photo_matches'"
    ).fetchone() is not None


def _has_typed_over(conn):
    """Nor does a backup need the newest column."""
    return any(
        c["name"] == "typed_over_json"
        for c in conn.execute("PRAGMA table_info(photo_match_failures)")
    )


def replaced_by(conn, row, matches):
    """The id of the later read of the same screen this one was replaced by
    (somebody took the photo again), or None. Its guesses were dropped with
    it, so the saved scores say nothing about them."""
    if row["cup_id"] is None or matches or row["typed_over_json"]:
        return None
    return conn.execute(
        "SELECT MAX(id) FROM photo_match_failures WHERE cup_id = ? AND block IS ? "
        "AND id > ? AND raw_rows_json IS NOT NULL",
        (row["cup_id"], row["block"], row["id"]),
    ).fetchone()[0]


def confirmed_matches(conn, row):
    """What the page pre-selected for each player next to the row they ended up
    with, for one read. Empty when the cup wasn't saved from this read (never
    finished, scores typed, a newer photo, or a manual /cups/new read)."""
    if not _has_matches_table(conn):
        return []
    raw_rows = _loads(row["raw_rows_json"]) or []
    names = {p["player_id"]: p["name"] for p in _loads(row["players_json"])}

    def character(index):
        if index is None or not 0 <= index < len(raw_rows):
            return None
        return raw_rows[index]["character"]

    return [
        {
            "player_id": m["player_id"],
            "name": names.get(m["player_id"], f"player {m['player_id']}"),
            "preselected_row_index": m["preselected_row_index"],
            "preselected_character": character(m["preselected_row_index"]),
            "preselect_reason": m["preselect_reason"],
            "final_row_index": m["row_index"],
            "final_character": m["character"],
            "final_points": m["points"],
            # What was saved for that screen; differs when the photo's digits
            # were misread and the person typed the right ones.
            "saved_score": m["saved_score"],
            "corrected": bool(m["changed"]),
        }
        for m in conn.execute(
            f"SELECT m.*, {SAVED_SCORE_SQL} AS saved_score {MATCHES_WITH_SCORES_SQL} "
            "WHERE m.read_id = ? ORDER BY m.id", (row["id"],)
        ).fetchall()
    ]


def _match_summary(match):
    guess = (
        "no guess"
        if match["preselected_row_index"] is None
        else f"{match['preselected_character']} (row {match['preselected_row_index']})"
    )
    final = f"{match['final_character']} (row {match['final_row_index']})"
    summary = f"{match['name']}: {guess} -> {final}"
    if _score_differs(match):
        summary += f", photo {match['final_points']}, saved {match['saved_score']}"
    return summary


def _typed_over(conn, row, matched_ids):
    """'Name: guess -> typed, photo 60, saved 50' for each player without a row
    whose guess was typed over: the page's (noted when the cup was saved), else
    the matcher's if they were saved with another score."""
    finals = final_scores(conn, row, _loads(row["players_json"]))
    noted = _loads(row["typed_over_json"]) or {}
    guesses = {**(_loads(row["matched_json"]) or {}), **noted}
    out = []
    for p in finals["players"] if finals else []:
        pid = str(p["player_id"])
        if p["player_id"] in matched_ids or pid not in guesses or p["final"] is None:
            continue
        guess = guesses[pid]
        if pid in noted or guess["points"] != p["final"]:
            out.append(
                f"{p['name']}: {guess['character']} -> typed, "
                f"photo {guess['points']}, saved {p['final']}"
            )
    return out


def _score_differs(match):
    return match["saved_score"] not in (None, match["final_points"])


def _cup_label(row):
    if row["cup_id"] is None:
        return "manual"
    if row["block"] is not None:
        return f"cup {row['cup_id']} block {row['block']}"
    return f"cup {row['cup_id']}"


def _blank_players(row):
    """'Name (reason)' for each unmatched/ambiguous player."""
    entries = (_loads(row["unmatched_json"]) or []) + (_loads(row["ambiguous_json"]) or [])
    return ", ".join(f"{e['name']} ({e['reason']})" for e in entries)


def list_reads(conn, limit, include_routine=False):
    where = ""
    typed_over = "typed_over_json" if _has_typed_over(conn) else "NULL"
    if not include_routine:
        where = (
            "WHERE outcome IN ('unmatched', 'extraction_error') "
            f"OR id IN ({GUESS_NOT_SAVED_SQL}) OR {typed_over} IS NOT NULL "
        )
        if _has_matches_table(conn):
            where += (
                f"OR id IN (SELECT m.read_id {MATCHES_WITH_SCORES_SQL} "
                f"WHERE m.changed = 1 OR m.points <> {SAVED_SCORE_SQL}) "
            )
    rows = conn.execute(
        "SELECT id, created_at, cup_id, block, outcome, players_json, raw_rows_json, "
        "partial_half, matched_json, unmatched_json, ambiguous_json, error_text, "
        f"{typed_over} AS typed_over_json FROM photo_match_failures "
        f"{where}ORDER BY id DESC LIMIT ?",
        (limit,),
    ).fetchall()
    if not rows:
        print("No photo reads logged." if include_routine
              else "No photo match failures logged.")
        return 0
    for row in rows:
        details = [
            row["error_text"] if row["outcome"] == "extraction_error"
            else _blank_players(row)
        ]
        matches = confirmed_matches(conn, row)
        replaced = replaced_by(conn, row, matches)
        corrected = [] if replaced else [
            _match_summary(m) for m in matches if m["corrected"] or _score_differs(m)
        ] + _typed_over(conn, row, {m["player_id"] for m in matches})
        if replaced:
            details.append(f"replaced by read #{replaced}")
        elif corrected:
            details.append("corrected " + ", ".join(corrected))
        elif matches:
            details.append("no corrections")
        detail = "; ".join(d for d in details if d)
        print(
            f"#{row['id']:<4} {row['created_at']}  {_cup_label(row):<18} "
            f"{row['outcome']:<17} {_printable(detail)}"
        )
    return 0


def final_scores(conn, row, players):
    """The cup's recorded scores for the players in this entry — the right
    answer to compare against what the matcher guessed. For a block request the
    relevant number is that block's score; for a partial_half read (a blockless
    mixed-cup photo, which shows the SECOND console's screen) it is block 2's;
    otherwise the cup total."""
    if row["cup_id"] is None:
        return None
    cup = conn.execute(
        "SELECT status, deleted_at FROM cups WHERE id = ?", (row["cup_id"],)
    ).fetchone()
    if row["block"] in (1, 2):
        field = f"block{row['block']}_score"
    elif row["partial_half"]:
        field = "block2_score"
    else:
        field = "score"
    matched = _loads(row["matched_json"]) or {}
    out = {
        "cup_status": cup["status"] if cup else None,
        "cup_deleted_at": cup["deleted_at"] if cup else None,
        "compared_field": field,
        "players": [],
    }
    for p in players:
        score = conn.execute(
            "SELECT score, block1_score, block2_score FROM scores "
            "WHERE cup_id = ? AND player_id = ?",
            (row["cup_id"], p["player_id"]),
        ).fetchone()
        guess = matched.get(str(p["player_id"]))
        out["players"].append(
            {
                "player_id": p["player_id"],
                "name": p["name"],
                # Rows from before likely characters logged the default used.
                "likely_character": p.get("likely_character", p.get("character_used")),
                "matcher_points": guess["points"] if guess else None,
                "final": score[field] if score else None,
                "final_score": score["score"] if score else None,
                "final_block1_score": score["block1_score"] if score else None,
                "final_block2_score": score["block2_score"] if score else None,
            }
        )
    return out


def show_read(conn, failure_id):
    row = conn.execute(
        "SELECT * FROM photo_match_failures WHERE id = ?", (failure_id,)
    ).fetchone()
    if row is None:
        print(f"No photo read #{failure_id}.", file=sys.stderr)
        return 1
    entry = {}
    for key in row.keys():
        if key == "image":
            entry["image_retained"] = row["image"] is not None
        elif key in JSON_COLUMNS:
            entry[key[: -len("_json")]] = _loads(row[key])
        else:
            entry[key] = row[key]
    entry["matches"] = confirmed_matches(conn, row)
    entry["final_scores"] = final_scores(conn, row, entry["players"])
    print(json.dumps(entry, indent=2, sort_keys=True))
    return 0


def write_image(conn, failure_id, outpath):
    row = conn.execute(
        "SELECT image, image_sha256, cup_id FROM photo_match_failures WHERE id = ?",
        (failure_id,),
    ).fetchone()
    if row is None:
        print(f"No photo read #{failure_id}.", file=sys.stderr)
        return 1
    image = row["image"]
    if image is None:
        # Routine reads never keep one and older rows drop theirs, but the cup
        # it was saved with usually still has the same photo.
        for photo in conn.execute(
            "SELECT image FROM cup_photos WHERE cup_id = ?", (row["cup_id"],)
        ):
            if hashlib.sha256(photo["image"]).hexdigest() == row["image_sha256"]:
                image = photo["image"]
    if image is None:
        print(
            f"Read #{failure_id} keeps no image (sha256 {row['image_sha256']}) and "
            "its cup no longer has that photo; look in a backup.",
            file=sys.stderr,
        )
        return 1
    with open(outpath, "wb") as f:
        f.write(image)
    print(f"Wrote {len(image)} bytes to {outpath}")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--show", type=int, metavar="ID")
    group.add_argument("--image", nargs=2, metavar=("ID", "OUTPATH"))
    parser.add_argument("--all", action="store_true", help="list routine reads too")
    parser.add_argument("--limit", type=int, default=20)
    args = parser.parse_args(argv)

    load_dotenv(os.path.join(ROOT, ".env"))
    db_path = get_db_path()
    if not os.path.exists(db_path):
        # get_connection would silently create an empty DB here.
        print(f"No database at {db_path} (set DB_PATH).", file=sys.stderr)
        return 2
    conn = get_connection(db_path)
    try:
        if args.show is not None:
            return show_read(conn, args.show)
        if args.image:
            return write_image(conn, int(args.image[0]), args.image[1])
        return list_reads(conn, args.limit, args.all)
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())

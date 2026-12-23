#!/usr/bin/env python3
"""Read the photo-match failure log (the photo_match_failures table).

/extract-scores writes a row there whenever a standings photo couldn't be
matched to every player, or the model call failed. This script is read-only.

Usage:
    python scripts/photo_match_failures.py               # newest 20 failures
    python scripts/photo_match_failures.py --limit 100
    python scripts/photo_match_failures.py --show <id>   # one entry in full, next
                                                         # to the cup's final scores
    python scripts/photo_match_failures.py --image <id> <outpath>

Reads DB_PATH from the environment or the repo's .env, like the app. On the box
run it inside the app container (the DB is owned by the container user):
    docker exec km-tracker-app-1 python scripts/photo_match_failures.py --show 3
"""

import argparse
import json
import os
import sys

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)

from dotenv import load_dotenv  # noqa: E402

from db import get_connection, get_db_path  # noqa: E402

JSON_COLUMNS = (
    "players_json", "raw_rows_json", "matched_json", "ambiguous_json",
    "unmatched_json", "response_json",
)


def _loads(value):
    return None if value is None else json.loads(value)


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


def list_failures(conn, limit):
    rows = conn.execute(
        "SELECT id, created_at, cup_id, block, outcome, unmatched_json, "
        "ambiguous_json, error_text FROM photo_match_failures "
        "ORDER BY id DESC LIMIT ?",
        (limit,),
    ).fetchall()
    if not rows:
        print("No photo match failures logged.")
        return 0
    for row in rows:
        detail = row["error_text"] if row["outcome"] == "extraction_error" else _blank_players(row)
        print(
            f"#{row['id']:<4} {row['created_at']}  {_cup_label(row):<18} "
            f"{row['outcome']:<17} {detail}"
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
                "character_used": p["character_used"],
                "matcher_points": guess["points"] if guess else None,
                "final": score[field] if score else None,
                "final_score": score["score"] if score else None,
                "final_block1_score": score["block1_score"] if score else None,
                "final_block2_score": score["block2_score"] if score else None,
            }
        )
    return out


def show_failure(conn, failure_id):
    row = conn.execute(
        "SELECT * FROM photo_match_failures WHERE id = ?", (failure_id,)
    ).fetchone()
    if row is None:
        print(f"No photo match failure #{failure_id}.", file=sys.stderr)
        return 1
    entry = {}
    for key in row.keys():
        if key == "image":
            entry["image_retained"] = row["image"] is not None
        elif key in JSON_COLUMNS:
            entry[key[: -len("_json")]] = _loads(row[key])
        else:
            entry[key] = row[key]
    entry["final_scores"] = final_scores(conn, row, entry["players"])
    print(json.dumps(entry, indent=2, sort_keys=True))
    return 0


def write_image(conn, failure_id, outpath):
    row = conn.execute(
        "SELECT image, image_sha256 FROM photo_match_failures WHERE id = ?",
        (failure_id,),
    ).fetchone()
    if row is None:
        print(f"No photo match failure #{failure_id}.", file=sys.stderr)
        return 1
    if row["image"] is None:
        print(
            f"Failure #{failure_id} no longer keeps its image (sha256 "
            f"{row['image_sha256']}; look for it in cup_photos or a backup).",
            file=sys.stderr,
        )
        return 1
    with open(outpath, "wb") as f:
        f.write(row["image"])
    print(f"Wrote {len(row['image'])} bytes to {outpath}")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--show", type=int, metavar="ID")
    group.add_argument("--image", nargs=2, metavar=("ID", "OUTPATH"))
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
            return show_failure(conn, args.show)
        if args.image:
            return write_image(conn, int(args.image[0]), args.image[1])
        return list_failures(conn, args.limit)
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())

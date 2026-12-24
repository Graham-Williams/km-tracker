"""Confirmed photo matches (photo_matches) and the likely characters they feed.

Saving a cup records which scoreboard row each player ended up with. The next
cup's guesses come from there: a player's likely character on a console is the
one they were last matched to on that console, within 24 hours. The browser is
only trusted for which row it picked, and none of this may ever block a save.

The Claude API is never called: app.extract_standings is monkeypatched.
"""

import base64
import json
import sqlite3

import pytest

import app as app_module
from db import get_connection, init_db
from extraction import Standings, StandingsRow
from helpers import create_player, players_with_characters, seed_match
from maps import MIXED_EDITION
from test_cup_session import _create_session, _play_four_races
from test_mixed_cups import _fix_flip
from test_photo_match_failures import _script

PHOTO_B64 = base64.b64encode(b"\xff\xd8\xff\xe0synthetic").decode("ascii")


@pytest.fixture(autouse=True)
def api_key(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")


def _likely(player_id=1, edition="wii"):
    conn = get_connection()
    try:
        return app_module.likely_characters(conn, [player_id], edition)[player_id]
    finally:
        conn.close()


def _matches():
    conn = get_connection()
    rows = [dict(r) for r in conn.execute(
        "SELECT * FROM photo_matches WHERE cup_id > 0 ORDER BY id")]
    conn.close()
    return rows


def _live_cup_id():
    conn = get_connection()
    cup_id = conn.execute(
        "SELECT id FROM cups WHERE status = 'in_progress' ORDER BY id DESC"
    ).fetchone()["id"]
    conn.close()
    return cup_id


def _start(client, names=("Alice", "Bob"), edition="wii"):
    """A live cup with all four races played."""
    conn = get_connection()
    known = {r["name"]: r["id"] for r in conn.execute("SELECT id, name FROM players")}
    conn.close()
    for name in names:
        if name not in known:
            create_player(client, name)
    conn = get_connection()
    ids = [
        conn.execute("SELECT id FROM players WHERE name = ?", (n,)).fetchone()["id"]
        for n in names
    ]
    # cups.date is unique to the second: move earlier cups out of the way.
    conn.execute("UPDATE cups SET date = '1999-01-01 00:00:' || (id + 10) WHERE id > 0")
    conn.commit()
    conn.close()
    _create_session(client, [str(i) for i in ids], edition=edition)
    cup_id = _live_cup_id()
    if edition == "wii":
        _play_four_races(client, cup_id)
    return cup_id


def _read(client, monkeypatch, *rows, **payload):
    """rows: (character, points, is_highlighted). Returns the JSON body."""
    standings = Standings(rows=[
        StandingsRow(position=i, character=c, points=p, is_highlighted=h)
        for i, (c, p, h) in enumerate(rows, start=1)
    ])
    monkeypatch.setattr(
        app_module, "extract_standings",
        lambda image_b64, media_type, edition=None, meta=None: standings,
    )
    body = {"image": PHOTO_B64, "mime_type": "image/jpeg", **payload}
    response = client.post("/extract-scores", json=body)
    assert response.status_code == 200, response.get_json()
    return response.get_json()


def _entry(player_id, read_id, row_index, block=None, guess=None, reason=None):
    return {"player_id": player_id, "read_id": read_id, "row_index": row_index,
            "block": block, "preselected_row_index": guess, "preselect_reason": reason}


def _save(client, cup_id, matches, scores=(60, 50), blocks=None, ids=("1", "2")):
    data = {
        "notes": "", "tz_offset": "", "player_ids[]": list(ids),
        "scores[]": [str(s) for s in scores], "lines[]": ["0"] * len(ids),
    }
    if blocks:
        data["block1_scores[]"] = [str(b[0]) for b in blocks]
        data["block2_scores[]"] = [str(b[1]) for b in blocks]
    if matches is not None:
        data["photo_matches"] = matches if isinstance(matches, str) else json.dumps(matches)
    client.post(f"/cup-session/{cup_id}/complete", data=data)
    conn = get_connection()
    cup = conn.execute("SELECT status FROM cups WHERE id = ?", (cup_id,)).fetchone()
    saved = {r["player_id"]: r["score"] for r in conn.execute(
        "SELECT player_id, score FROM scores WHERE cup_id = ?", (cup_id,))}
    conn.close()
    return cup["status"], saved


ROWS = [("Funky Kong", 60, True), ("Toad", 50, True), ("Mario", 40, False)]
SAVED = ("completed", {1: 60, 2: 50})


# --- the likely character ----------------------------------------------------


@pytest.mark.parametrize("hours_ago, expected", [
    (0, "Toad"), (23.98, "Toad"), (24.02, None), (500, None),
])
def test_a_match_counts_for_24_hours(client, hours_ago, expected):
    create_player(client, "Alice")
    seed_match(1, "Toad", hours_ago=hours_ago)
    likely = _likely()
    assert likely["character"] == expected
    assert likely["none_reason"] == (None if expected else "last_match_too_old")


def test_the_latest_match_wins(client):
    create_player(client, "Alice")
    seed_match(1, "Yoshi", hours_ago=1)
    seed_match(1, "Toad", hours_ago=5)  # inserted later, but older
    assert _likely()["character"] == "Yoshi"


def test_consoles_never_mix(client):
    create_player(client, "Alice")
    seed_match(1, "Toad", edition="wii")
    assert _likely(edition="wii")["character"] == "Toad"
    other = _likely(edition="mk8dx")
    assert (other["character"], other["none_reason"]) == (None, "never_matched")


def test_a_deleted_cup_is_ignored_and_the_one_before_it_counts(client):
    create_player(client, "Alice")
    seed_match(1, "Toad", hours_ago=3)
    seed_match(1, "Yoshi", hours_ago=1, deleted=True)
    seed_match(1, "Wario", hours_ago=1, cup_status="cancelled")
    assert _likely()["character"] == "Toad"


def test_deleting_the_cup_through_the_app_forgets_its_match(client, monkeypatch):
    cup_id = _start(client)
    read = _read(client, monkeypatch, *ROWS, cup_id=cup_id)
    _save(client, cup_id, [_entry(1, read["read_id"], 0)])
    assert _likely()["character"] == "Funky Kong"
    client.post(f"/cups/{cup_id}/delete")
    assert _likely()["none_reason"] == "never_matched"


def test_the_clock_is_when_the_cup_was_saved_not_its_date(client, monkeypatch):
    """Back-dating a cup must not make tonight's match look old."""
    cup_id = _start(client)
    read = _read(client, monkeypatch, *ROWS, cup_id=cup_id)
    _save(client, cup_id, [_entry(1, read["read_id"], 0)])
    conn = get_connection()
    conn.execute("UPDATE cups SET date = '2020-01-01 00:00:00' WHERE id = ?", (cup_id,))
    conn.commit()
    conn.close()
    assert _likely()["character"] == "Funky Kong"


def test_tonights_match_fills_the_next_photo(client, monkeypatch):
    """The whole loop: confirm a row in one cup, get it guessed in the next."""
    first = _start(client)
    read = _read(client, monkeypatch, *ROWS, cup_id=first)
    assert read["scores"] == {}
    assert read["likely_characters"] == {"1": None, "2": None}
    assert _save(client, first, [
        _entry(1, read["read_id"], 0), _entry(2, read["read_id"], 1)]) == SAVED

    second = _start(client)
    read = _read(client, monkeypatch, ("Toad", 55, True), ("Funky Kong", 45, True), cup_id=second)
    assert read["scores"] == {"1": 45, "2": 55}
    assert read["likely_characters"] == {"1": "Funky Kong", "2": "Toad"}


def test_manual_cups_use_the_same_lookup_but_record_nothing(client, monkeypatch):
    players_with_characters(client, [("Alice", "Toad", None), ("Bob", None, None)])
    read = _read(client, monkeypatch, *ROWS, edition="wii", player_ids=[1, 2])
    assert read["scores"] == {"1": 50}
    client.post("/cups", data={
        "date": "", "notes": "", "tz_offset": "", "player_ids[]": ["1", "2"],
        "scores[]": ["50", "60"], "lines[]": ["0", "0"],
        "photo_matches": json.dumps([_entry(2, read["read_id"], 0)]),
    })
    conn = get_connection()
    assert conn.execute("SELECT COUNT(*) FROM cups WHERE id > 0").fetchone()[0] == 1
    conn.close()
    assert _matches() == []


# --- recording ---------------------------------------------------------------


def test_the_row_comes_from_the_logged_read_not_the_browser(client, monkeypatch):
    cup_id = _start(client)
    read = _read(client, monkeypatch, *ROWS, cup_id=cup_id)
    lying = {**_entry(1, read["read_id"], 2, guess=0, reason="last_one_left"),
             "character": "Rosalina", "points": 999, "position": 9, "changed": False}
    assert _save(client, cup_id, [lying]) == SAVED
    (match,) = _matches()
    assert (match["character"], match["position"], match["points"]) == ("Mario", 3, 40)
    assert (match["cup_id"], match["player_id"], match["edition"], match["block"]) == (
        cup_id, 1, "wii", None)
    assert (match["read_id"], match["row_index"]) == (read["read_id"], 2)
    assert (match["preselected_row_index"], match["preselect_reason"]) == (0, "last_one_left")
    assert match["changed"] == 1
    assert match["created_at"]


@pytest.mark.parametrize("guess, changed", [(0, 0), (1, 1), (None, 0)])
def test_changed_means_the_page_guessed_a_different_row(client, monkeypatch, guess, changed):
    cup_id = _start(client)
    read = _read(client, monkeypatch, *ROWS, cup_id=cup_id)
    _save(client, cup_id, [_entry(1, read["read_id"], 0, guess=guess)])
    (match,) = _matches()
    assert (match["preselected_row_index"], match["changed"]) == (guess, changed)


def test_a_typed_only_player_has_no_match(client, monkeypatch):
    cup_id = _start(client)
    read = _read(client, monkeypatch, *ROWS, cup_id=cup_id)
    assert _save(client, cup_id, [_entry(1, read["read_id"], 0)]) == SAVED
    assert [m["player_id"] for m in _matches()] == [1]


def test_a_cup_saved_without_the_field_works_as_before(client):
    cup_id = _start(client)
    assert _save(client, cup_id, None) == SAVED
    assert _matches() == []


@pytest.mark.parametrize("raw", [
    "", "not json", "{}", "null", "7", '"x"', "[1, null, \"x\", []]", "[[[[", "[" * 60000,
    "[" + ",".join(["{}"] * 500) + "]", "x" * 70000,
])
def test_a_malformed_trace_never_blocks_the_cup(client, raw):
    cup_id = _start(client)
    assert _save(client, cup_id, raw) == SAVED
    assert _matches() == []


@pytest.mark.parametrize("change", [
    {"read_id": 10**6}, {"read_id": None}, {"read_id": "1"}, {"read_id": True},
    {"read_id": 10**30}, {"read_id": [1]}, {"row_index": 3}, {"row_index": -1},
    {"row_index": "0"}, {"row_index": 0.5}, {"row_index": None},
    {"player_id": 3}, {"player_id": 99}, {"player_id": {}}, {"block": 1}, {"block": "x"},
])
def test_a_forged_entry_is_ignored_and_the_others_kept(client, monkeypatch, change):
    create_player(client, "Alice")
    create_player(client, "Bob")
    create_player(client, "Carol")  # id 3: exists, but isn't in this cup
    cup_id = _start(client)
    read = _read(client, monkeypatch, *ROWS, cup_id=cup_id)
    forged = {**_entry(1, read["read_id"], 0), **change}
    assert _save(client, cup_id, [forged, _entry(2, read["read_id"], 1)]) == SAVED
    assert [m["player_id"] for m in _matches()] == [2]


@pytest.mark.parametrize("change, kept", [
    ({"preselected_row_index": 99}, (None, "likely_character")),
    ({"preselected_row_index": "0"}, (None, "likely_character")),
    ({"preselect_reason": "<script>"}, (0, None)),
    ({"preselect_reason": ["likely_character"]}, (0, None)),
])
def test_a_bad_guess_is_dropped_but_the_match_stands(client, monkeypatch, change, kept):
    cup_id = _start(client)
    read = _read(client, monkeypatch, *ROWS, cup_id=cup_id)
    entry = {**_entry(1, read["read_id"], 0, guess=0, reason="likely_character"), **change}
    assert _save(client, cup_id, [entry]) == SAVED
    (match,) = _matches()
    assert (match["preselected_row_index"], match["preselect_reason"]) == kept


def test_another_cups_read_is_refused(client, monkeypatch):
    first = _start(client)
    read = _read(client, monkeypatch, *ROWS, cup_id=first)
    _save(client, first, [])
    second = _start(client)
    assert _save(client, second, [_entry(1, read["read_id"], 0)]) == SAVED
    assert _matches() == []


def test_a_manual_read_or_a_failed_read_is_refused(client, monkeypatch):
    cup_id = _start(client)
    manual = _read(client, monkeypatch, *ROWS, edition="wii", player_ids=[1, 2])

    def boom(*args, **kwargs):
        raise app_module.ExtractionError("down")

    monkeypatch.setattr(app_module, "extract_standings", boom)
    failed = client.post("/extract-scores", json={
        "image": PHOTO_B64, "mime_type": "image/jpeg", "cup_id": cup_id}).get_json()
    assert _save(client, cup_id, [
        _entry(1, manual["read_id"], 0), _entry(2, failed["read_id"], 1)]) == SAVED
    assert _matches() == []


def test_one_row_per_player_and_one_player_per_row(client, monkeypatch):
    cup_id = _start(client)
    read = _read(client, monkeypatch, *ROWS, cup_id=cup_id)
    r = read["read_id"]
    _save(client, cup_id, [_entry(1, r, 0), _entry(1, r, 2), _entry(2, r, 0)])
    assert [(m["player_id"], m["row_index"]) for m in _matches()] == [(1, 0)]


def test_a_rejected_submit_records_nothing(client, monkeypatch):
    cup_id = _start(client)
    read = _read(client, monkeypatch, *ROWS, cup_id=cup_id)
    status, _ = _save(client, cup_id, [_entry(1, read["read_id"], 0)], scores=(60, ""))
    assert status == "in_progress"
    assert _matches() == []
    # And a second submit of a finished cup adds no second copy.
    _save(client, cup_id, [_entry(1, read["read_id"], 0)])
    _save(client, cup_id, [_entry(1, read["read_id"], 0)])
    assert len(_matches()) == 1


def test_a_write_problem_rolls_back_the_trace_only(client, monkeypatch):
    cup_id = _start(client)
    read = _read(client, monkeypatch, *ROWS, cup_id=cup_id)
    conn = get_connection()
    conn.execute(
        "CREATE TRIGGER boom BEFORE INSERT ON photo_matches WHEN NEW.player_id = 2 "
        "BEGIN SELECT RAISE(ABORT, 'disk trouble'); END")
    conn.commit()
    conn.close()
    assert _save(client, cup_id, [
        _entry(1, read["read_id"], 0), _entry(2, read["read_id"], 1)]) == SAVED
    assert _matches() == []


def test_a_disk_error_that_undoes_the_cup_is_not_reported_as_saved(client, monkeypatch):
    """SQLite answers a full disk by rolling back the whole transaction, the
    scores with it, not just the savepoint."""
    cup_id = _start(client)
    read = _read(client, monkeypatch, *ROWS, cup_id=cup_id)

    def disk_full(conn, *args):
        pages = conn.execute("PRAGMA page_count").fetchone()[0]
        conn.execute(f"PRAGMA max_page_count = {pages}")
        conn.execute("UPDATE cups SET notes = ?", ("z" * 500_000,))

    monkeypatch.setattr(app_module, "_insert_photo_matches", disk_full)
    with pytest.raises(sqlite3.OperationalError):
        _save(client, cup_id, [_entry(1, read["read_id"], 0)])
    conn = get_connection()
    assert conn.execute("SELECT status FROM cups WHERE id = ?", (cup_id,)).fetchone()[0] == "in_progress"
    assert conn.execute("SELECT COUNT(*) FROM scores WHERE cup_id = ?", (cup_id,)).fetchone()[0] == 0
    conn.close()


@pytest.mark.parametrize("bad", [("Toad", 2**70, True), ("\ud800", 50, True)])
def test_a_row_the_db_cannot_hold_costs_only_that_match(client, monkeypatch, bad):
    cup_id = _start(client)
    read = _read(client, monkeypatch, bad, ROWS[0], cup_id=cup_id)
    assert _save(client, cup_id, [
        _entry(1, read["read_id"], 0), _entry(2, read["read_id"], 1)]) == SAVED
    assert [(m["player_id"], m["character"]) for m in _matches()] == [(2, "Funky Kong")]


def test_the_read_log_keeps_the_newest_and_the_ones_cups_refer_to(client, monkeypatch):
    monkeypatch.setattr(app_module, "PHOTO_READ_LOG_KEEP_ROWS", 2)
    cup_id = _start(client)
    used = _read(client, monkeypatch, *ROWS, cup_id=cup_id)["read_id"]
    _save(client, cup_id, [_entry(1, used, 0)])
    later = [_read(client, monkeypatch, *ROWS, edition="wii", player_ids=[1, 2])["read_id"]
             for _ in range(4)]
    conn = get_connection()
    kept = [r["id"] for r in conn.execute("SELECT id FROM photo_match_failures ORDER BY id")]
    conn.close()
    assert kept == [used] + later[-2:]


def test_a_matched_player_can_still_be_deleted(client, monkeypatch):
    """photo_matches has no foreign keys: history must not pin a player."""
    create_player(client, "Alice")
    seed_match(1, "Toad")
    client.post("/players/1/delete")
    conn = get_connection()
    assert conn.execute("SELECT COUNT(*) FROM players").fetchone()[0] == 0
    conn.close()


# --- mixed cups --------------------------------------------------------------


def _mixed_with_reads(client, monkeypatch):
    _fix_flip(monkeypatch, "wii")
    cup_id = _start(client, edition=MIXED_EDITION)
    reads = {}
    for block, rows in ((1, ROWS), (2, [("Yoshi", 30, False), ("Yoshi", 20, False)])):
        reads[block] = _read(client, monkeypatch, *rows, cup_id=cup_id, block=block)["read_id"]
    return cup_id, reads


def test_a_mixed_cup_records_one_match_per_console(client, monkeypatch):
    cup_id, reads = _mixed_with_reads(client, monkeypatch)
    status, _ = _save(client, cup_id, [
        _entry(1, reads[1], 0, block=1), _entry(1, reads[2], 1, block=2),
        _entry(2, reads[2], 0, block=2),
    ], scores=(80, 80), blocks=[(60, 20), (50, 30)])
    assert status == "completed"
    assert [(m["player_id"], m["block"], m["edition"], m["character"], m["points"])
            for m in _matches()] == [
        (1, 1, "wii", "Funky Kong", 60), (1, 2, "mk8dx", "Yoshi", 20),
        (2, 2, "mk8dx", "Yoshi", 30)]
    # Each half predicts only its own console.
    assert _likely(1, "wii")["character"] == "Funky Kong"
    assert _likely(1, "mk8dx")["character"] == "Yoshi"
    assert _likely(2, "wii")["character"] is None


def test_a_read_cannot_be_claimed_for_the_other_block(client, monkeypatch):
    cup_id, reads = _mixed_with_reads(client, monkeypatch)
    status, _ = _save(client, cup_id, [
        _entry(1, reads[2], 0, block=1), _entry(2, reads[1], 0, block=2),
        _entry(2, reads[1], 1, block=None), _entry(1, reads[1], 1, block=3),
    ], scores=(80, 80), blocks=[(60, 20), (50, 30)])
    assert status == "completed"
    assert _matches() == []


# --- the script --------------------------------------------------------------


def test_the_script_shows_guess_against_final_and_lists_corrections(client, monkeypatch, capsys):
    """A read the matcher filled completely is routine — until somebody changes
    what it pre-selected."""
    players_with_characters(client, [("Alice", "Toad", None), ("Bob", "Funky Kong", None)])
    routine_cup = _start(client)
    routine = _read(client, monkeypatch, *ROWS, cup_id=routine_cup)["read_id"]
    _save(client, routine_cup, [
        _entry(1, routine, 1, guess=1, reason="likely_character"),
        _entry(2, routine, 0, guess=0, reason="likely_character")], scores=(50, 60))
    wrong_cup = _start(client)
    wrong = _read(client, monkeypatch, *ROWS, cup_id=wrong_cup)["read_id"]
    _save(client, wrong_cup, [
        _entry(1, wrong, 0, guess=1, reason="likely_character"),
        _entry(2, wrong, 1)])

    assert _script() == 0
    listed = capsys.readouterr().out
    assert f"#{wrong} " in listed and f"#{routine} " not in listed
    assert "corrected Alice: Toad (row 1) -> Funky Kong (row 0)" in listed
    assert "Bob" not in listed

    assert _script("--all") == 0
    listed = capsys.readouterr().out
    assert f"#{wrong} " in listed and f"#{routine} " in listed
    assert "no corrections" in listed

    assert _script("--show", str(wrong)) == 0
    entry = json.loads(capsys.readouterr().out)
    alice, bob = entry["matches"]
    assert alice == {
        "player_id": 1, "name": "Alice", "preselected_row_index": 1,
        "preselected_character": "Toad", "preselect_reason": "likely_character",
        "final_row_index": 0, "final_character": "Funky Kong", "final_points": 60,
        "saved_score": 60, "corrected": True}
    assert (bob["preselected_row_index"], bob["final_character"], bob["corrected"]) == (
        None, "Toad", False)


def test_the_script_shows_a_typed_score_next_to_the_rows_points(client, monkeypatch, capsys):
    """Right row, misread digits: the read is worth a look."""
    players_with_characters(client, [("Alice", "Funky Kong", None), ("Bob", "Toad", None)])
    cup_id = _start(client)
    read = _read(client, monkeypatch, *ROWS, cup_id=cup_id)["read_id"]
    _save(client, cup_id, [_entry(1, read, 0, guess=0), _entry(2, read, 1, guess=1)], scores=(58, 50))
    assert _script() == 0
    listed = capsys.readouterr().out
    assert "Alice: Funky Kong (row 0) -> Funky Kong (row 0), photo 60, saved 58" in listed
    assert "Bob" not in listed
    assert _script("--show", str(read)) == 0
    alice, bob = json.loads(capsys.readouterr().out)["matches"]
    assert (alice["final_points"], alice["saved_score"], alice["corrected"]) == (60, 58, False)
    assert (bob["final_points"], bob["saved_score"]) == (50, 50)


def test_the_script_lists_a_guess_that_was_typed_over(client, monkeypatch, capsys):
    """Everyone was filled and nobody has a row: only the scores tell."""
    players_with_characters(client, [("Alice", "Funky Kong", None), ("Bob", "Toad", None)])
    right_cup = _start(client)
    right = _read(client, monkeypatch, *ROWS, cup_id=right_cup)["read_id"]
    _save(client, right_cup, [], scores=(60, 50))
    wrong_cup = _start(client)
    wrong = _read(client, monkeypatch, *ROWS, cup_id=wrong_cup)["read_id"]
    _save(client, wrong_cup, [_entry(2, wrong, 1, guess=1)], scores=(44, 50))
    assert _script() == 0
    listed = capsys.readouterr().out
    assert f"#{wrong} " in listed and f"#{right} " not in listed
    assert "corrected Alice: Funky Kong -> typed, photo 60, saved 44" in listed
    assert "Bob" not in listed


def test_the_script_holds_a_typed_over_guess_against_its_own_half(client, monkeypatch, capsys):
    players_with_characters(client, [("Alice", "Funky Kong", None), ("Bob", "Toad", None)])
    cup_id, reads = _mixed_with_reads(client, monkeypatch)
    # The Wii halves are as read; only the total differs from the read's points.
    _save(client, cup_id, [], scores=(80, 80), blocks=[(60, 20), (50, 30)])
    assert _script() == 0
    assert f"#{reads[1]} " not in capsys.readouterr().out
    conn = get_connection()
    conn.execute("UPDATE scores SET block1_score = 41 WHERE player_id = 1")
    conn.commit()
    conn.close()
    assert _script() == 0
    assert "Alice: Funky Kong -> typed, photo 60, saved 41" in capsys.readouterr().out


def _typed_over_json(read_id):
    conn = get_connection()
    value = conn.execute(
        "SELECT typed_over_json FROM photo_match_failures WHERE id = ?", (read_id,)
    ).fetchone()[0]
    conn.close()
    return value and json.loads(value)


def test_a_typed_over_page_guess_is_noted_but_is_no_match(client, monkeypatch, capsys):
    """Only the page guesses by elimination, so the matcher's log can't tell."""
    players_with_characters(client, [("Alice", "Funky Kong", None)])
    cup_id = _start(client)
    read_id = _read(client, monkeypatch, *ROWS, cup_id=cup_id)["read_id"]
    _save(client, cup_id, [
        _entry(2, read_id, None, guess=1, reason="last_one_left"),
        # Somebody else may well be on that very row.
        _entry(1, read_id, 1, guess=0, reason="likely_character"),
    ], scores=(50, 33))
    assert _typed_over_json(read_id) == {"2": {
        "row_index": 1, "character": "Toad", "points": 50, "reason": "last_one_left"}}
    assert [(m["player_id"], m["row_index"]) for m in _matches()] == [(1, 1)]
    assert _likely(2)["character"] is None
    assert _script() == 0
    assert "Bob: Toad -> typed, photo 50, saved 33" in capsys.readouterr().out
    assert _script("--show", str(read_id)) == 0
    assert json.loads(capsys.readouterr().out)["typed_over"]["2"]["character"] == "Toad"


@pytest.mark.parametrize("change", [
    {"player_id": 99}, {"read_id": 99}, {"preselected_row_index": 40},
    {"preselected_row_index": None}, {"preselected_row_index": "1"}, {"block": 1},
])
def test_a_forged_typed_over_guess_is_ignored(client, monkeypatch, change):
    cup_id = _start(client)
    read_id = _read(client, monkeypatch, *ROWS, cup_id=cup_id)["read_id"]
    _save(client, cup_id, [{**_entry(2, read_id, None, guess=1), **change},
                           _entry(1, read_id, 0)])
    assert _typed_over_json(read_id) is None
    assert [m["player_id"] for m in _matches()] == [1]


def test_the_script_says_which_read_replaced_an_earlier_one(client, monkeypatch, capsys):
    players_with_characters(client, [("Alice", "Funky Kong", None), ("Bob", "Toad", None)])
    cup_id = _start(client)
    first = _read(client, monkeypatch, ("Funky Kong", 40, True), ("Toad", 30, True),
                  cup_id=cup_id)["read_id"]
    second = _read(client, monkeypatch, *ROWS, cup_id=cup_id)["read_id"]
    _save(client, cup_id, [_entry(1, second, 0, guess=0), _entry(2, second, 1, guess=1)])
    assert _script() == 0
    listed = capsys.readouterr().out
    assert f"replaced by read #{second}" in listed and "typed" not in listed
    assert f"#{second} " not in listed.replace(f"read #{second}", "")
    assert first != second


def test_the_read_a_cup_was_saved_from_is_not_called_replaced(client, monkeypatch, capsys):
    """A second read nobody waited for, and one of the other block."""
    players_with_characters(client, [("Alice", "Funky Kong", None), ("Bob", "Toad", None)])
    cup_id = _start(client)
    used = _read(client, monkeypatch, *ROWS, cup_id=cup_id)["read_id"]
    _read(client, monkeypatch, *ROWS, cup_id=cup_id)
    _save(client, cup_id, [_entry(1, used, 1, guess=0)], scores=(50, 60))
    mixed, reads = _mixed_with_reads(client, monkeypatch)
    _save(client, mixed, [], scores=(80, 80), blocks=[(41, 39), (50, 30)])
    assert _script("--all") == 0
    lines = {l.split()[0]: l for l in capsys.readouterr().out.splitlines()}
    assert "corrected Alice" in lines[f"#{used}"] and "replaced" not in lines[f"#{used}"]
    assert "replaced" not in lines[f"#{reads[1]}"]


def test_the_script_compares_each_half_of_a_mixed_cup(client, monkeypatch, capsys):
    cup_id, reads = _mixed_with_reads(client, monkeypatch)
    _save(client, cup_id, [
        _entry(1, reads[1], 0, block=1), _entry(1, reads[2], 1, block=2)],
        scores=(79, 80), blocks=[(60, 19), (50, 30)])
    for block, saved in ((1, 60), (2, 19)):
        assert _script("--show", str(reads[block])) == 0
        (match,) = json.loads(capsys.readouterr().out)["matches"]
        assert match["saved_score"] == saved


def test_the_script_keeps_control_characters_out_of_the_terminal(client, monkeypatch, capsys):
    cup_id = _start(client)
    read = _read(client, monkeypatch, ("\x1b[31mToad\n", 60, True), ("Mario", 50, True),
                 cup_id=cup_id)["read_id"]
    _save(client, cup_id, [_entry(1, read, 0, guess=1)])
    assert _script() == 0
    out = capsys.readouterr().out
    assert "\x1b" not in out and len(out.strip().splitlines()) == 1


# --- schema ------------------------------------------------------------------


def test_init_db_adds_photo_matches_to_an_existing_db(tmp_path):
    path = str(tmp_path / "old.db")
    init_db(path)
    conn = get_connection(path)
    conn.execute("DROP TABLE photo_matches")
    conn.execute("INSERT INTO players (name, default_character_wii) VALUES ('Alice', 'Toad')")
    conn.commit()
    conn.close()
    init_db(path)
    init_db(path)
    conn = get_connection(path)
    assert conn.execute("SELECT COUNT(*) FROM photo_matches").fetchone()[0] == 0
    # The legacy column and its data are left alone.
    assert conn.execute("SELECT default_character_wii FROM players").fetchone()[0] == "Toad"
    conn.close()

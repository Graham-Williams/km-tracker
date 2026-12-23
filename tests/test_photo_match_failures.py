"""The /extract-scores failure log (photo_match_failures) and its read script.

Whenever a photo can't be matched to every player — or the model call fails —
the request is recorded with everything needed to debug it later. Nothing the
browser sees may change, and a problem writing the log must never surface.

The Claude API is never called: app.extract_standings is monkeypatched. Every
image is a synthetic byte string — standings photos are pictures of someone's
living room and never enter this public repo.
"""

import base64
import hashlib
import json
import os
import sqlite3
import subprocess
import sys

import pytest

import app as app_module
from db import get_connection, init_db
from extraction import EXTRACTION_MODEL, ExtractionError, Standings, StandingsRow
from maps import MIXED_EDITION
from test_cup_session import _create_session, _play_four_races
from test_mixed_cups import _fix_flip

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PHOTO_BYTES = b"\xff\xd8\xff\xe0synthetic-standings"
PHOTO_B64 = base64.b64encode(PHOTO_BYTES).decode("ascii")


@pytest.fixture
def api_key(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")


def _fake(monkeypatch, *rows, meta_fill=None):
    """rows: (position, character, points, is_highlighted)."""
    standings = Standings(
        rows=[
            StandingsRow(position=p, character=c, points=pts, is_highlighted=hl)
            for p, c, pts, hl in rows
        ]
    )

    def fake_extract(image_b64, media_type, edition=None, meta=None):
        if meta is not None and meta_fill:
            meta.update(meta_fill)
        return standings

    monkeypatch.setattr(app_module, "extract_standings", fake_extract)


def _players(client, players):
    """players: (name, wii_char, switch_char). Ids are 1.. in order."""
    for name, wii, switch in players:
        data = {"name": name}
        if wii:
            data["default_character_wii"] = wii
        if switch:
            data["default_character_switch"] = switch
        client.post("/players", data=data)


def _session(client, ids, edition="wii"):
    _create_session(client, [str(i) for i in ids], edition=edition)
    conn = get_connection()
    cup_id = conn.execute(
        "SELECT id FROM cups WHERE status = 'in_progress' ORDER BY id DESC"
    ).fetchone()["id"]
    conn.close()
    return cup_id


def _extract(client, **payload):
    body = {"image": PHOTO_B64, "mime_type": "image/jpeg"}
    body.update(payload)
    return client.post("/extract-scores", json=body)


def _log_rows():
    conn = get_connection()
    rows = [dict(r) for r in conn.execute("SELECT * FROM photo_match_failures ORDER BY id")]
    conn.close()
    return rows


def _j(row, key):
    return json.loads(row[key]) if row[key] is not None else None


# --- what gets written ------------------------------------------------------


def test_unmatched_player_writes_one_full_row(client, api_key, monkeypatch):
    _players(client, [("Alice", "Funky Kong", "Yoshi"), ("Bob", "Toad", "Mario")])
    cup_id = _session(client, [1, 2])
    _fake(
        monkeypatch,
        (1, "Funky Kong", 60, True),
        (2, "Daisy", 50, False),
        meta_fill={"response_id": "msg_123", "stop_reason": "end_turn",
                   "input_tokens": 1500, "output_tokens": 210},
    )
    response = _extract(client, cup_id=cup_id)

    # The response is exactly what it always was.
    assert response.status_code == 200
    assert response.get_json() == {
        "scores": {"1": 60},
        "ambiguous": [],
        "unmatched_players": ["Bob"],
        "partial_half": False,
        "block": None,
        "raw_rows": [
            {"position": 1, "character": "Funky Kong", "points": 60, "is_highlighted": True},
            {"position": 2, "character": "Daisy", "points": 50, "is_highlighted": False},
        ],
    }

    rows = _log_rows()
    assert len(rows) == 1
    row = rows[0]
    assert row["outcome"] == "unmatched"
    assert row["request_kind"] == "cup"
    assert row["cup_id"] == cup_id
    assert row["block"] is None
    assert row["photo_source"] == "upload"
    assert row["stored_photo_id"] is None
    assert row["cup_game_edition"] == "wii"
    assert row["cup_first_edition"] is None
    assert row["edition_used"] == "wii"
    assert row["partial_half"] == 0
    assert _j(row, "players_json") == [
        {"player_id": 1, "name": "Alice", "default_character_wii": "Funky Kong",
         "default_character_switch": "Yoshi", "character_used": "Funky Kong"},
        {"player_id": 2, "name": "Bob", "default_character_wii": "Toad",
         "default_character_switch": "Mario", "character_used": "Toad"},
    ]
    assert _j(row, "raw_rows_json") == response.get_json()["raw_rows"]
    assert row["any_highlighted"] == 1
    assert _j(row, "matched_json") == {
        "1": {"name": "Alice", "character": "Funky Kong", "row_index": 0,
              "position": 1, "points": 60, "is_highlighted": True,
              "reason": "matched_highlighted_row"},
    }
    assert _j(row, "ambiguous_json") == []
    assert _j(row, "unmatched_json") == [
        {"player_id": 2, "name": "Bob", "character": "Toad",
         "reason": "character_not_on_screen"},
    ]
    assert _j(row, "response_json") == response.get_json()
    assert row["model"] == EXTRACTION_MODEL
    assert "Mario Kart Wii" in row["prompt_text"]
    assert (row["response_id"], row["stop_reason"]) == ("msg_123", "end_turn")
    assert (row["input_tokens"], row["output_tokens"]) == (1500, 210)
    assert row["error_text"] is None
    assert bytes(row["image"]) == PHOTO_BYTES
    assert row["mime_type"] == "image/jpeg"
    assert row["image_sha256"] == hashlib.sha256(PHOTO_BYTES).hexdigest()
    assert row["image_bytes"] == len(PHOTO_BYTES)
    assert row["created_at"]


def test_no_default_character_reason(client, api_key, monkeypatch):
    _players(client, [("Alice", "Funky Kong", None), ("Bob", None, None)])
    cup_id = _session(client, [1, 2])
    _fake(monkeypatch, (1, "Funky Kong", 60, True))
    _extract(client, cup_id=cup_id)
    (row,) = _log_rows()
    assert _j(row, "unmatched_json") == [
        {"player_id": 2, "name": "Bob", "character": None, "reason": "no_default_character"}
    ]


def test_shared_character_is_logged_as_ambiguous(client, api_key, monkeypatch):
    _players(client, [("Alice", "Yoshi", None), ("Bob", "Yoshi", None)])
    cup_id = _session(client, [1, 2])
    _fake(monkeypatch, (1, "Yoshi", 60, True), (2, "Yoshi", 50, True))
    response = _extract(client, cup_id=cup_id)
    assert response.get_json()["ambiguous"] == ["Alice", "Bob"]
    (row,) = _log_rows()
    assert _j(row, "matched_json") == {}
    assert {(e["name"], e["reason"]) for e in _j(row, "ambiguous_json")} == {
        ("Alice", "character_shared_by_players"),
        ("Bob", "character_shared_by_players"),
    }


def test_character_only_on_cpu_rows_reason(client, api_key, monkeypatch):
    _players(client, [("Alice", "Funky Kong", None), ("Bob", "Toad", None)])
    cup_id = _session(client, [1, 2])
    # Toad is on screen, but only as a CPU (translucent) row.
    _fake(monkeypatch, (1, "Funky Kong", 60, True), (2, "Dry Bowser", 55, True),
          (3, "Toad", 40, False))
    _extract(client, cup_id=cup_id)
    (row,) = _log_rows()
    assert _j(row, "unmatched_json") == [
        {"player_id": 2, "name": "Bob", "character": "Toad",
         "reason": "character_only_on_cpu_rows"}
    ]


@pytest.mark.parametrize(
    "rows, reason, bucket",
    [
        ([(1, "Toad", 60, True), (2, "Toad", 50, True)], "multiple_highlighted_rows", "ambiguous_json"),
        ([(1, "Toad", 60, False), (2, "Toad", 50, False)], "multiple_rows_no_highlight", "ambiguous_json"),
        ([(1, "Mario", 60, False)], "character_not_on_screen", "unmatched_json"),
    ],
)
def test_other_reasons(client, api_key, monkeypatch, rows, reason, bucket):
    _players(client, [("Bob", "Toad", None)])
    cup_id = _session(client, [1])
    _fake(monkeypatch, *rows)
    _extract(client, cup_id=cup_id)
    (row,) = _log_rows()
    assert [e["reason"] for e in _j(row, bucket)] == [reason]


def test_full_match_writes_nothing(client, api_key, monkeypatch):
    _players(client, [("Alice", "Funky Kong", None), ("Bob", "Toad", None)])
    cup_id = _session(client, [1, 2])
    _fake(monkeypatch, (1, "Funky Kong", 60, True), (2, "Toad", 50, True))
    response = _extract(client, cup_id=cup_id)
    assert response.get_json()["scores"] == {"1": 60, "2": 50}
    assert _log_rows() == []


def test_extraction_error_is_logged_and_502_unchanged(client, api_key, monkeypatch):
    _players(client, [("Alice", "Funky Kong", None)])
    cup_id = _session(client, [1])

    def boom(image_b64, media_type, edition=None, meta=None):
        meta.update({"model": EXTRACTION_MODEL, "prompt_text": "the prompt",
                     "request_id": "req_9"})
        raise ExtractionError("Claude API call failed: overloaded")

    monkeypatch.setattr(app_module, "extract_standings", boom)
    response = _extract(client, cup_id=cup_id)
    assert response.status_code == 502
    assert response.get_json() == {
        "error": "Could not read the photo. Try another shot or enter scores manually."
    }
    (row,) = _log_rows()
    assert row["outcome"] == "extraction_error"
    assert row["error_text"] == "Claude API call failed: overloaded"
    assert row["request_id"] == "req_9"
    assert row["prompt_text"] == "the prompt"
    assert row["raw_rows_json"] is None and row["matched_json"] is None
    assert _j(row, "players_json")[0]["name"] == "Alice"
    assert bytes(row["image"]) == PHOTO_BYTES


def test_manual_request_kind(client, api_key, monkeypatch):
    _players(client, [("Alice", None, "Yoshi"), ("Bob", None, "Mario")])
    _fake(monkeypatch, (1, "Yoshi", 60, False))
    _extract(client, edition="mk8dx", player_ids=[1, 2])
    (row,) = _log_rows()
    assert row["request_kind"] == "manual"
    assert row["cup_id"] is None and row["cup_game_edition"] is None
    assert row["edition_used"] == "mk8dx"
    assert _j(row, "players_json")[1]["character_used"] == "Mario"


def test_stored_block_photo_is_logged_with_its_photo_id(client, api_key, monkeypatch):
    _fix_flip(monkeypatch, "wii")
    _players(client, [("Alice", "Baby Peach", "Daisy"), ("Bob", "Funky Kong", "Mario")])
    cup_id = _session(client, [1, 2], edition=MIXED_EDITION)
    upload = client.post(
        f"/cups/{cup_id}/photo/1", json={"image": PHOTO_B64, "mime_type": "image/jpeg"}
    )
    assert upload.status_code == 200
    conn = get_connection()
    photo_id = conn.execute("SELECT MAX(id) AS id FROM cup_photos").fetchone()["id"]
    conn.close()

    _fake(monkeypatch, (1, "Baby Peach", 40, True))
    response = client.post("/extract-scores", json={"cup_id": cup_id, "block": 1})
    assert response.status_code == 200
    (row,) = _log_rows()
    assert row["request_kind"] == "block"
    assert row["block"] == 1
    assert row["photo_source"] == "stored"
    assert row["stored_photo_id"] == photo_id
    assert (row["cup_game_edition"], row["cup_first_edition"]) == (MIXED_EDITION, "wii")
    assert row["edition_used"] == "wii"
    assert bytes(row["image"]) == PHOTO_BYTES
    assert [e["name"] for e in _j(row, "unmatched_json")] == ["Bob"]


def test_partial_half_logs_what_the_response_suppresses(client, api_key, monkeypatch):
    _fix_flip(monkeypatch, "wii")
    _players(client, [("Alice", "Funky Kong", "Yoshi"), ("Bob", "Yoshi", "Mario")])
    cup_id = _session(client, [1, 2], edition=MIXED_EDITION)
    # Blockless mixed request -> the second console's (mk8dx) screen.
    _fake(monkeypatch, (1, "Yoshi", 42, False))
    response = _extract(client, cup_id=cup_id)
    body = response.get_json()
    assert (body["scores"], body["ambiguous"], body["unmatched_players"]) == ({}, [], [])
    assert body["partial_half"] is True

    (row,) = _log_rows()
    assert row["partial_half"] == 1
    assert row["edition_used"] == "mk8dx"
    assert list(_j(row, "matched_json")) == ["1"]
    assert _j(row, "matched_json")["1"]["points"] == 42
    assert _j(row, "unmatched_json") == [
        {"player_id": 2, "name": "Bob", "character": "Mario",
         "reason": "character_not_on_screen"}
    ]
    assert _j(row, "response_json") == body


def test_player_defaults_are_a_snapshot(client, api_key, monkeypatch):
    _players(client, [("Alice", "Toad", None)])
    cup_id = _session(client, [1])
    _fake(monkeypatch, (1, "Funky Kong", 60, True))
    _extract(client, cup_id=cup_id)

    client.post("/players/1/edit", data={"name": "Alice", "default_character_wii": "Funky Kong"})
    conn = get_connection()
    now = conn.execute("SELECT default_character_wii FROM players WHERE id = 1").fetchone()[0]
    conn.close()
    assert now == "Funky Kong"  # the edit really happened

    (row,) = _log_rows()
    assert _j(row, "players_json")[0]["default_character_wii"] == "Toad"
    assert _j(row, "players_json")[0]["character_used"] == "Toad"


def test_a_logging_failure_never_changes_the_response(client, api_key, monkeypatch):
    _players(client, [("Alice", "Funky Kong", None), ("Bob", "Toad", None)])
    cup_id = _session(client, [1, 2])
    _fake(monkeypatch, (1, "Funky Kong", 60, True))
    expected = _extract(client, cup_id=cup_id).get_json()
    assert len(_log_rows()) == 1

    def explode(conn, record):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(app_module, "_insert_photo_match_failure", explode)
    response = _extract(client, cup_id=cup_id)
    assert response.status_code == 200
    assert response.get_json() == expected
    assert len(_log_rows()) == 1


def test_a_logging_failure_never_changes_the_502(client, api_key, monkeypatch):
    _players(client, [("Alice", "Funky Kong", None)])
    cup_id = _session(client, [1])

    def boom(image_b64, media_type, edition=None, meta=None):
        raise ExtractionError("down")

    def explode(conn, record):
        raise RuntimeError("nope")

    monkeypatch.setattr(app_module, "extract_standings", boom)
    monkeypatch.setattr(app_module, "_insert_photo_match_failure", explode)
    response = _extract(client, cup_id=cup_id)
    assert response.status_code == 502
    assert "error" in response.get_json()


def test_only_the_newest_rows_keep_their_image(client, api_key, monkeypatch):
    monkeypatch.setattr(app_module, "PHOTO_MATCH_LOG_KEEP_IMAGES", 3)
    _players(client, [("Bob", "Toad", None)])
    cup_id = _session(client, [1])
    _fake(monkeypatch, (1, "Mario", 60, True))
    for _ in range(4):
        _extract(client, cup_id=cup_id)
    rows = _log_rows()
    assert [r["image"] is not None for r in rows] == [False, True, True, True]
    # The dropped image's identity survives.
    assert rows[0]["image_sha256"] == hashlib.sha256(PHOTO_BYTES).hexdigest()
    assert rows[0]["image_bytes"] == len(PHOTO_BYTES)


def test_retention_default_is_fifteen(client, api_key, monkeypatch):
    # Every DB change is snapshotted to Drive whole, so the cap stays small.
    assert app_module.PHOTO_MATCH_LOG_KEEP_IMAGES == 15
    _players(client, [("Bob", "Toad", None)])
    cup_id = _session(client, [1])
    _fake(monkeypatch, (1, "Mario", 60, True))
    # The real route would 429 after 10; the throttle isn't under test here.
    monkeypatch.setattr(app_module, "_extract_rate_limited", lambda ip: False)
    for _ in range(16):
        _extract(client, cup_id=cup_id)
    rows = _log_rows()
    assert len(rows) == 16
    assert rows[0]["image"] is None
    assert all(r["image"] is not None for r in rows[1:])


def test_bad_requests_and_throttled_requests_write_nothing(client, api_key, monkeypatch):
    _players(client, [("Bob", "Toad", None)])
    cup_id = _session(client, [1])
    _fake(monkeypatch, (1, "Mario", 60, True))
    assert _extract(client, cup_id=cup_id, mime_type="image/gif").status_code == 400
    assert _extract(client, cup_id=9999).status_code == 404
    assert _extract(client, cup_id=cup_id, block=1).status_code == 400  # pure cup
    monkeypatch.setattr(app_module, "_extract_rate_limited", lambda ip: True)
    assert _extract(client, cup_id=cup_id).status_code == 429
    assert _log_rows() == []


def test_no_api_key_writes_nothing(client, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    _players(client, [("Bob", "Toad", None)])
    cup_id = _session(client, [1])
    assert _extract(client, cup_id=cup_id).status_code == 503
    assert _log_rows() == []


# --- the matcher's diagnostics can't change its answer ----------------------


def test_diagnostics_do_not_change_the_matcher_result():
    rows = Standings(rows=[
        StandingsRow(position=1, character="Toad", points=60, is_highlighted=True),
        StandingsRow(position=2, character="Yoshi", points=50, is_highlighted=False),
    ]).rows
    players = [
        {"player_id": 1, "name": "A", "default_character_wii": "Toad",
         "default_character_switch": None},
        {"player_id": 2, "name": "B", "default_character_wii": "Yoshi",
         "default_character_switch": None},
        {"player_id": 3, "name": "C", "default_character_wii": None,
         "default_character_switch": None},
    ]
    diagnostics = {}
    plain = app_module.match_standings_to_players(rows, players, "wii")
    noted = app_module.match_standings_to_players(rows, players, "wii", diagnostics=diagnostics)
    assert plain == noted == ({1: 60}, [], ["B", "C"])
    assert {pid: d["reason"] for pid, d in diagnostics.items()} == {
        1: "matched_highlighted_row",
        2: "character_only_on_cpu_rows",
        3: "no_default_character",
    }
    assert all(d["reason"] in app_module.PHOTO_MATCH_REASONS for d in diagnostics.values())


# --- schema / migration -----------------------------------------------------


def test_init_db_adds_the_table_to_an_existing_db(tmp_path):
    path = str(tmp_path / "old.db")
    init_db(path)
    conn = get_connection(path)
    conn.execute("DROP TABLE photo_match_failures")
    conn.commit()
    conn.close()

    init_db(path)
    init_db(path)  # idempotent
    conn = get_connection(path)
    cols = [r["name"] for r in conn.execute("PRAGMA table_info(photo_match_failures)")]
    conn.close()
    assert "image_sha256" in cols and "players_json" in cols
    assert set(app_module._PHOTO_MATCH_LOG_COLUMNS) | {"id"} == set(cols)


# --- the read script --------------------------------------------------------


def _script(*args):
    import importlib

    sys.path.insert(0, os.path.join(REPO_ROOT, "scripts"))
    try:
        module = importlib.import_module("photo_match_failures")
    finally:
        sys.path.pop(0)
    return module.main(list(args))


def _seed_failure_on_completed_cup(client, monkeypatch):
    """A live cup whose photo left Bob unmatched, then completed by hand with
    the real scores (Alice 88, Bob 61) — the normal way a failure happens."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    _players(client, [("Alice", "Funky Kong", None), ("Bob", "Toad", None)])
    cup_id = _session(client, [1, 2])
    _fake(monkeypatch, (1, "Funky Kong", 88, True), (2, "Dry Bowser", 61, True))
    assert _extract(client, cup_id=cup_id).status_code == 200
    _play_four_races(client, cup_id)
    client.post(
        f"/cup-session/{cup_id}/complete",
        data={"notes": "", "tz_offset": "", "player_ids[]": ["1", "2"],
              "scores[]": ["88", "61"], "lines[]": ["0", "0"]},
    )
    conn = get_connection()
    status = conn.execute("SELECT status FROM cups WHERE id = ?", (cup_id,)).fetchone()[0]
    conn.close()
    assert status == "completed"
    (row,) = _log_rows()
    return row["id"]


def test_script_show_puts_final_scores_next_to_the_guess(client, monkeypatch, capsys):
    failure_id = _seed_failure_on_completed_cup(client, monkeypatch)
    assert _script("--show", str(failure_id)) == 0
    entry = json.loads(capsys.readouterr().out)
    assert entry["unmatched"][0]["reason"] == "character_not_on_screen"
    assert entry["image_retained"] is True
    assert "image" not in entry
    finals = {p["name"]: p for p in entry["final_scores"]["players"]}
    assert finals["Alice"]["matcher_points"] == 88 and finals["Alice"]["final"] == 88
    assert finals["Bob"]["matcher_points"] is None and finals["Bob"]["final"] == 61
    assert entry["final_scores"]["compared_field"] == "score"


def test_script_show_compares_a_block_against_that_blocks_score(client, monkeypatch, capsys):
    failure_id = _seed_failure_on_completed_cup(client, monkeypatch)
    conn = get_connection()
    conn.execute("UPDATE photo_match_failures SET block = 2, request_kind = 'block'")
    conn.execute("UPDATE scores SET block1_score = 50, block2_score = 11 WHERE player_id = 2")
    conn.commit()
    conn.close()
    assert _script("--show", str(failure_id)) == 0
    entry = json.loads(capsys.readouterr().out)
    bob = next(p for p in entry["final_scores"]["players"] if p["name"] == "Bob")
    assert entry["final_scores"]["compared_field"] == "block2_score"
    assert bob["final"] == 11 and bob["final_score"] == 61


def test_script_lists_and_writes_the_image(client, monkeypatch, capsys, tmp_path):
    failure_id = _seed_failure_on_completed_cup(client, monkeypatch)
    # Run the real CLI as a subprocess, against the same DB.
    result = subprocess.run(
        [sys.executable, os.path.join(REPO_ROOT, "scripts", "photo_match_failures.py")],
        capture_output=True, text=True, env={**os.environ}, check=True,
    )
    assert f"#{failure_id}" in result.stdout
    assert "cup 1" in result.stdout
    assert "Bob (character_not_on_screen)" in result.stdout

    out = tmp_path / "photo.jpg"
    assert _script("--image", str(failure_id), str(out)) == 0
    assert out.read_bytes() == PHOTO_BYTES

    conn = get_connection()
    conn.execute("UPDATE photo_match_failures SET image = NULL")
    conn.commit()
    conn.close()
    assert _script("--image", str(failure_id), str(tmp_path / "x.jpg")) == 1
    assert "no longer keeps its image" in capsys.readouterr().err


def test_script_show_unknown_id(client, capsys):
    assert _script("--show", "42") == 1


# --- extract_standings fills `meta` from the real SDK call shape -------------


def _fake_client(monkeypatch, parse):
    import extraction

    class FakeMessages:
        def parse(self, **kwargs):
            return parse(**kwargs)

    class FakeClient:
        def __init__(self, *args, **kwargs):
            self.messages = FakeMessages()

    monkeypatch.setattr(extraction.anthropic, "Anthropic", FakeClient)


def test_extract_standings_fills_meta_from_the_response(monkeypatch):
    import types

    import extraction

    standings = Standings(rows=[StandingsRow(position=1, character="Toad", points=60)])
    response = types.SimpleNamespace(
        id="msg_abc", stop_reason="end_turn", _request_id="req_abc",
        usage=types.SimpleNamespace(input_tokens=1234, output_tokens=56),
        content=[types.SimpleNamespace(type="text", text='{"rows": []}')],
        parsed_output=standings,
    )
    sent = {}

    def parse(**kwargs):
        sent.update(kwargs)
        return response

    _fake_client(monkeypatch, parse)
    meta = {}
    assert extraction.extract_standings(PHOTO_B64, "image/jpeg", "wii", meta=meta) is standings
    assert meta == {
        "model": EXTRACTION_MODEL,
        "prompt_text": sent["messages"][0]["content"][1]["text"],
        "response_id": "msg_abc",
        "request_id": "req_abc",
        "stop_reason": "end_turn",
        "input_tokens": 1234,
        "output_tokens": 56,
        "response_text": '{"rows": []}',
    }
    # Still callable without meta, as scripts/validate_extraction.py does.
    assert extraction.extract_standings(PHOTO_B64, "image/jpeg") is standings


def test_extract_standings_fills_meta_when_the_api_fails(monkeypatch):
    import anthropic

    import extraction

    class FakeAPIError(anthropic.APIError):
        def __init__(self):
            Exception.__init__(self, "overloaded")
            self.request_id = "req_fail"
            self.status_code = 529

    def parse(**kwargs):
        raise FakeAPIError()

    _fake_client(monkeypatch, parse)
    meta = {}
    with pytest.raises(ExtractionError):
        extraction.extract_standings(PHOTO_B64, "image/jpeg", "mk8dx", meta=meta)
    assert meta["request_id"] == "req_fail"
    assert meta["status_code"] == 529
    assert "Mario Kart 8 Deluxe" in meta["prompt_text"]


def test_script_show_compares_a_partial_half_read_against_block2(client, monkeypatch, capsys):
    # A blockless mixed read is the SECOND console's screen, so the right answer
    # is the second block's score, not the cup total.
    failure_id = _seed_failure_on_completed_cup(client, monkeypatch)
    conn = get_connection()
    conn.execute("UPDATE photo_match_failures SET partial_half = 1")
    conn.execute("UPDATE scores SET block1_score = 50, block2_score = 11 WHERE player_id = 2")
    conn.commit()
    conn.close()
    assert _script("--show", str(failure_id)) == 0
    entry = json.loads(capsys.readouterr().out)
    bob = next(p for p in entry["final_scores"]["players"] if p["name"] == "Bob")
    assert entry["final_scores"]["compared_field"] == "block2_score"
    assert bob["final"] == 11


def test_script_refuses_a_missing_db(tmp_path, monkeypatch, capsys):
    missing = tmp_path / "nope" / "km_tracker.db"
    (tmp_path / "nope").mkdir()
    monkeypatch.setenv("DB_PATH", str(missing))
    assert _script() != 0
    assert str(missing) in capsys.readouterr().err
    assert not missing.exists()


def test_build_closes_its_cup_connection_when_the_read_fails(monkeypatch):
    closed = []

    class BrokenConnection:
        def execute(self, *args):
            raise sqlite3.OperationalError("database is locked")

        def close(self):
            closed.append(True)

    monkeypatch.setattr(app_module, "get_connection", lambda: BrokenConnection())
    context = {
        "data": {"cup_id": 1}, "block": None, "edition": "wii", "players": [],
        "stored_photo_id": None, "partial_half": False, "image": PHOTO_BYTES,
        "mime_type": "image/jpeg",
    }
    with pytest.raises(sqlite3.OperationalError):
        app_module._build_photo_match_failure(context, {}, "unmatched")
    assert closed == [True]

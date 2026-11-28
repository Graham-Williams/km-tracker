"""Malformed / hostile input against the main POST endpoints.

Contract under test: bad input must produce a 4xx (or a flash+redirect),
never a 500, and must not persist bad state.

Note on mechanics: the client fixture runs with TESTING=True, so an unhandled
exception in a view propagates into the test instead of rendering a 500 page.
A test that dies with ValueError/OverflowError/InterfaceError therefore
corresponds to a 500 Internal Server Error in production.

HARDENING HISTORY: the cases below (BUG-1 .. BUG-10) previously produced a 500
in production and were marked xfail. They have since been fixed in app.py by
defensive parsing (parse_int_field / InvalidInput), SQLite-INTEGER range
checks, JSON scalar/type validation, and always-close connection handling.
These are now ordinary passing tests that assert the hardened behavior.

CASES COVERED HERE (previously -> 500, now handled gracefully):
  BUG-1  POST /cups: non-numeric scores[]
  BUG-2  POST /cups: non-numeric player_ids[]
  BUG-3  POST /cups: score > 2**63-1 (SQLite INTEGER overflow, mid-transaction)
  BUG-4  POST /scores: non-numeric score / cup_id / player_id
  BUG-5  POST /scores/<id>/edit: non-numeric score
  BUG-6  POST /cup-session/new: non-numeric player_ids[] (also used to leak an
         open write transaction -> "database is locked" on later writes)
  BUG-7  POST /cup-session/<id>/complete: non-numeric scores[]
  BUG-8  POST /cup-session/<id>/half-veto: JSON player_id of non-scalar type
  BUG-9  POST /cup-session/<id>/next-race: JSON map of non-string type
  BUG-10 POST /players/<id>/edit: line > 2**63-1 (SQLite INTEGER overflow)

ROUND 2 (security-review follow-ups, see the section at the bottom):
  F1  POST /cup-session/<id>/half-veto: JSON player_id in range-check gap
      (type-checked, not range-checked) -> OverflowError 500 + leaked conn
  F2  score + line SUMS overflow SQLite INTEGER even when both operands are
      in range (POST /cups, /scores, /scores/<id>/edit, session complete)
  F3  residual connection leaks on update_player / update_cup / update_score
      early-return error paths
  F4  no MAX_CONTENT_LENGTH and no list-length cap -> oversized-input DoS flank
"""

import json
import re

import pytest

from db import get_connection
from helpers import create_player

SQLITE_INT_OVERFLOW = str(2**63)  # first value SQLite INTEGER can't hold


def _count(table, where="1=1", params=()):
    conn = get_connection()
    n = conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}", params).fetchone()[0]
    conn.close()
    return n


def _start_session(client, player_ids=("1", "2")):
    create_player(client, "Alice")
    create_player(client, "Bob")
    client.post("/cup-session/new", data={"player_ids[]": list(player_ids)})
    conn = get_connection()
    row = conn.execute("SELECT id FROM cups WHERE status = 'in_progress'").fetchone()
    conn.close()
    return row["id"]


# =============================================================================
# Players
# =============================================================================


def test_player_absurdly_long_name_no_crash(client):
    response = client.post(
        "/players", data={"name": "A" * 100_000}, follow_redirects=True
    )
    assert response.status_code == 200
    # App still functional afterwards.
    assert client.get("/players").status_code == 200


def test_player_weird_unicode_name_roundtrips(client):
    name = "Ünïcödé 🎮 マリオ ٱلْعَرَبِيَّة ‮"
    response = client.post("/players", data={"name": name}, follow_redirects=True)
    assert response.status_code == 200
    conn = get_connection()
    row = conn.execute("SELECT name FROM players").fetchone()
    conn.close()
    assert row["name"] == name.strip()


def test_player_html_name_is_escaped_not_executed(client):
    payload = "<script>alert(1)</script>"
    client.post("/players", data={"name": payload})
    page = client.get("/players")
    assert page.status_code == 200
    assert b"<script>alert(1)</script>" not in page.data  # Jinja autoescape


def test_player_missing_name_field_rejected(client):
    response = client.post("/players", data={}, follow_redirects=True)
    assert response.status_code == 200
    assert b"cannot be empty" in response.data
    assert _count("players") == 0


def test_update_nonexistent_player_404(client):
    assert client.post("/players/424242/edit", data={"name": "x"}).status_code == 404


def test_player_id_non_integer_in_url_404(client):
    # <int:player_id> converter rejects non-numeric ids at routing time.
    assert client.post("/players/abc/edit", data={"name": "x"}).status_code == 404


def test_oversized_path_id_404_not_500(client):
    """An integer path id larger than SQLite's signed 64-bit range must fail to
    match the route -> 404, not raise OverflowError -> 500 (issue #46). The
    bounded int converter caps every <int:...> route."""
    huge = 10**20  # > 2**63-1
    assert client.get(f"/cups/{huge}/photo").status_code == 404
    assert client.get(f"/cup-session/{huge}").status_code == 404
    assert client.get(f"/cups/{huge}/edit").status_code == 404
    assert client.post(f"/cups/{huge}/delete").status_code in (404, 302)


def test_update_player_huge_line_rejected_gracefully(client):
    create_player(client, "Alice")
    response = client.post(
        "/players/1/edit",
        data={"name": "Alice", "has_line": "on", "line": SQLITE_INT_OVERFLOW},
        follow_redirects=True,
    )
    assert response.status_code < 500
    assert _count("players", "line != 0") == 0


# =============================================================================
# Cups (manual create/edit)
# =============================================================================


def test_cup_invalid_date_rejected(client):
    create_player(client, "Alice")
    response = client.post(
        "/cups",
        data={"date": "junk", "player_ids[]": ["1"], "scores[]": ["10"], "lines[]": ["0"]},
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert b"Invalid date" in response.data
    assert _count("cups") == 0


def test_cup_non_numeric_tz_offset_rejected(client):
    create_player(client, "Alice")
    response = client.post(
        "/cups",
        data={
            "date": "2026-03-15T20:00",
            "tz_offset": "abc",
            "player_ids[]": ["1"],
            "scores[]": ["10"],
            "lines[]": ["0"],
        },
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert _count("cups") == 0


def test_cup_astronomical_tz_offset_rejected(client):
    create_player(client, "Alice")
    response = client.post(
        "/cups",
        data={
            "date": "2026-03-15T20:00",
            "tz_offset": str(10**20),  # datetime overflow
            "player_ids[]": ["1"],
            "scores[]": ["10"],
            "lines[]": ["0"],
        },
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert _count("cups") == 0


def test_cup_no_scores_rejected(client):
    create_player(client, "Alice")
    response = client.post(
        "/cups", data={"date": "2026-03-15T20:00"}, follow_redirects=True
    )
    assert response.status_code == 200
    assert b"at least one player" in response.data
    assert _count("cups") == 0


def test_update_nonexistent_cup_404(client):
    assert client.post("/cups/424242/edit", data={"date": "2026-03-15T20:00"}).status_code == 404


def test_cup_non_numeric_score_rejected_gracefully(client):
    create_player(client, "Alice")
    response = client.post(
        "/cups",
        data={"date": "2026-03-15T20:00", "player_ids[]": ["1"], "scores[]": ["abc"], "lines[]": ["0"]},
        follow_redirects=True,
    )
    assert response.status_code < 500
    assert _count("cups") == 0


def test_cup_non_numeric_player_id_rejected_gracefully(client):
    create_player(client, "Alice")
    response = client.post(
        "/cups",
        data={"date": "2026-03-15T20:00", "player_ids[]": ["abc"], "scores[]": ["10"], "lines[]": ["0"]},
        follow_redirects=True,
    )
    assert response.status_code < 500
    assert _count("cups") == 0


def test_cup_score_beyond_sqlite_integer_rejected_gracefully(client):
    create_player(client, "Alice")
    response = client.post(
        "/cups",
        data={
            "date": "2026-03-15T20:00",
            "player_ids[]": ["1"],
            "scores[]": [SQLITE_INT_OVERFLOW],
            "lines[]": ["0"],
        },
        follow_redirects=True,
    )
    assert response.status_code < 500
    assert _count("cups") == 0


# =============================================================================
# Standalone scores
# =============================================================================


def _make_completed_cup(client):
    create_player(client, "Alice")
    create_player(client, "Bob")
    client.post(
        "/cups",
        data={"date": "2026-03-15T20:00", "player_ids[]": ["1"], "scores[]": ["50"], "lines[]": ["0"]},
    )


def test_score_missing_fields_rejected(client):
    _make_completed_cup(client)
    response = client.post("/scores", data={"cup_id": "1"}, follow_redirects=True)
    assert response.status_code == 200
    assert b"required" in response.data
    assert _count("scores") == 1  # only the original score


def test_score_for_nonexistent_cup_not_persisted(client):
    # FK enforcement (PRAGMA foreign_keys=ON) rejects the insert; the app
    # catches IntegrityError and flashes instead of crashing.
    _make_completed_cup(client)
    response = client.post(
        "/scores", data={"cup_id": "999", "player_id": "2", "score": "10"}, follow_redirects=True
    )
    assert response.status_code == 200
    assert _count("scores", "cup_id = 999") == 0


def test_score_for_nonexistent_player_not_persisted(client):
    _make_completed_cup(client)
    response = client.post(
        "/scores", data={"cup_id": "1", "player_id": "999", "score": "10"}, follow_redirects=True
    )
    assert response.status_code == 200
    assert _count("scores", "player_id = 999") == 0


def test_update_nonexistent_score_404(client):
    assert client.post("/scores/424242/edit", data={"score": "5"}).status_code == 404


def test_score_non_numeric_score_rejected_gracefully(client):
    _make_completed_cup(client)
    response = client.post(
        "/scores", data={"cup_id": "1", "player_id": "2", "score": "abc"}, follow_redirects=True
    )
    assert response.status_code < 500
    assert _count("scores") == 1


def test_score_non_numeric_cup_id_rejected_gracefully(client):
    _make_completed_cup(client)
    response = client.post(
        "/scores", data={"cup_id": "abc", "player_id": "2", "score": "10"}, follow_redirects=True
    )
    assert response.status_code < 500
    assert _count("scores") == 1


def test_update_score_non_numeric_rejected_gracefully(client):
    _make_completed_cup(client)
    response = client.post("/scores/1/edit", data={"score": "abc"}, follow_redirects=True)
    assert response.status_code < 500
    conn = get_connection()
    row = conn.execute("SELECT score FROM scores WHERE id = 1").fetchone()
    conn.close()
    assert row["score"] == 50  # untouched


# =============================================================================
# Cup session endpoints
# =============================================================================


def test_session_create_with_nonexistent_player_not_persisted(client):
    # FK violation is caught; no half-created in_progress cup may remain.
    create_player(client, "Alice")
    response = client.post(
        "/cup-session/new", data={"player_ids[]": ["999"]}, follow_redirects=True
    )
    assert response.status_code == 200
    assert _count("cups", "status = 'in_progress'") == 0
    assert _count("cup_players") == 0


def test_session_create_non_numeric_player_id_rejected_gracefully(client):
    create_player(client, "Alice")
    response = client.post(
        "/cup-session/new", data={"player_ids[]": ["abc"]}, follow_redirects=True
    )
    assert response.status_code < 500
    assert _count("cups", "status = 'in_progress'") == 0


def test_session_submit_non_numeric_score_rejected_gracefully(client):
    cup_id = _start_session(client)
    response = client.post(
        f"/cup-session/{cup_id}/complete",
        data={"player_ids[]": ["1"], "scores[]": ["abc"], "lines[]": ["0"]},
        follow_redirects=True,
    )
    assert response.status_code < 500
    assert _count("scores", "cup_id = ?", (cup_id,)) == 0
    assert _count("cups", "id = ? AND status = 'in_progress'", (cup_id,)) == 1


def test_session_submit_with_nonexistent_player_keeps_cup_open(client):
    # FK violation on the score insert rolls everything back: the cup must
    # stay in_progress with no scores.
    cup_id = _start_session(client)
    response = client.post(
        f"/cup-session/{cup_id}/complete",
        data={"player_ids[]": ["999"], "scores[]": ["10"], "lines[]": ["0"]},
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert _count("scores", "cup_id = ?", (cup_id,)) == 0
    assert _count("cups", "id = ? AND status = 'in_progress'", (cup_id,)) == 1


def test_half_veto_unknown_player_id_400(client):
    cup_id = _start_session(client)
    response = client.post(f"/cup-session/{cup_id}/half-veto", json={"player_id": "abc"})
    assert response.status_code == 400


def test_half_veto_non_json_body_is_4xx(client):
    cup_id = _start_session(client)
    response = client.post(f"/cup-session/{cup_id}/half-veto", data={"player_id": "1"})
    assert 400 <= response.status_code < 500  # 415 Unsupported Media Type


def test_next_race_missing_map_400(client):
    cup_id = _start_session(client)
    response = client.post(f"/cup-session/{cup_id}/next-race", json={})
    assert response.status_code == 400
    assert _count("races") == 0


def test_next_race_syntactically_bad_json_is_4xx(client):
    cup_id = _start_session(client)
    response = client.post(
        f"/cup-session/{cup_id}/next-race", data="{not json", content_type="application/json"
    )
    assert 400 <= response.status_code < 500
    assert _count("races") == 0


def test_next_race_absurdly_long_map_name_no_crash(client):
    # Accepted today (no length validation) — the contract is just "no 500".
    cup_id = _start_session(client)
    response = client.post(f"/cup-session/{cup_id}/next-race", json={"map": "X" * 100_000})
    assert response.status_code < 500
    assert client.get(f"/cup-session/{cup_id}").status_code == 200


def test_half_veto_non_scalar_player_id_rejected_gracefully(client):
    cup_id = _start_session(client)
    response = client.post(f"/cup-session/{cup_id}/half-veto", json={"player_id": [1]})
    assert 400 <= response.status_code < 500


def test_next_race_non_string_map_rejected_gracefully(client):
    cup_id = _start_session(client)
    response = client.post(f"/cup-session/{cup_id}/next-race", json={"map": {"nested": "object"}})
    assert 400 <= response.status_code < 500
    assert _count("races") == 0


# =============================================================================
# Hardening round 2 (security-review follow-ups): range checks on JSON ints,
# overflow of derived sums, residual connection leaks, oversized-input DoS.
# =============================================================================


def test_half_veto_out_of_range_player_id_rejected_not_500(client):
    # F1: the half-veto guard was type-only (rejected bool/non-scalar) but did
    # NOT range-check. A JSON player_id past SQLite's INTEGER range slipped
    # through, then raised OverflowError at bind time (a 500) and leaked the
    # open connection. It must now be a clean 4xx...
    cup_id = _start_session(client)
    response = client.post(
        f"/cup-session/{cup_id}/half-veto", json={"player_id": 2**63}
    )
    assert 400 <= response.status_code < 500
    assert _count("cup_players", "half_veto_count != 0") == 0
    # ...and the endpoint must not be wedged: a legit half-veto still succeeds.
    ok = client.post(f"/cup-session/{cup_id}/half-veto", json={"player_id": 1})
    assert ok.status_code == 200


def test_cup_score_plus_line_sum_overflow_rejected(client):
    # F2: both operands fit SQLite's INTEGER range individually, but their SUM
    # (line_score = score + line) overflows ±2**63. The old code bound the sum
    # directly and 500'd; it must now be rejected up front as a clean 4xx.
    create_player(client, "Alice")
    response = client.post(
        "/cups",
        data={
            "date": "2026-03-15T20:00",
            "player_ids[]": ["1"],
            "scores[]": [str(2**63 - 1)],  # max in-range score
            "lines[]": ["1"],              # in-range line; sum = 2**63 -> overflow
        },
        follow_redirects=True,
    )
    assert response.status_code < 500
    assert _count("cups") == 0
    assert _count("scores") == 0


def _set_line_directly(player_id, line):
    """A line the edit form can no longer store (#89), as legacy data might hold."""
    conn = get_connection()
    conn.execute("UPDATE players SET has_line = 1, line = ? WHERE id = ?", (line, player_id))
    conn.commit()
    conn.close()


def test_create_score_line_sum_overflow_rejected(client):
    # F2: same overflow via POST /scores, where the line comes from the player
    # record. Bob carries a max-range line; a tiny score pushes the sum over.
    cup_id = _start_session(client)  # Alice(1), Bob(2), live Wii cup
    _set_line_directly(2, 2**63 - 1)
    response = client.post(
        "/scores",
        data={"cup_id": str(cup_id), "player_id": "2", "score": "1"},
        follow_redirects=True,
    )
    assert response.status_code < 500
    assert b"out of range" in response.data
    assert _count("scores", "player_id = 2") == 0


# =============================================================================
# Line bounds and the OverflowError handler (#89)
# =============================================================================


@pytest.mark.parametrize("line", ["1000", "-1000", str(2**63 - 1)])
def test_update_player_line_out_of_range_is_rejected(client, line):
    create_player(client, "Alice")
    response = client.post(
        "/players/1/edit",
        data={"name": "Alice", "has_line": "on", "line": line},
        follow_redirects=True,
    )
    assert b"between -999 and 999" in response.data
    assert _count("players", "line != 0") == 0


@pytest.mark.parametrize("line", ["999", "-999"])
def test_update_player_line_at_the_bound_is_accepted(client, line):
    create_player(client, "Alice")
    client.post("/players/1/edit", data={"name": "Alice", "has_line": "on", "line": line})
    assert _count("players", "line = ?", (int(line),)) == 1


def test_cup_lines_out_of_range_are_rejected(client):
    create_player(client, "Alice", has_line=True)
    response = client.post(
        "/cups",
        data={
            "date": "2026-03-15T20:00",
            "player_ids[]": ["1"],
            "scores[]": ["50"],
            "lines[]": ["1000"],
        },
        follow_redirects=True,
    )
    assert b"between -999 and 999" in response.data
    assert _count("cups") == 0


def test_overflow_error_handler_returns_404_not_500(client, monkeypatch):
    """An OverflowError that slips past validation must answer 404 (#89): the
    handler used to call abort() inside itself, which Flask turns into a 500.
    (Line clamping closed the known path, so the error is raised directly.)"""
    import app as appmod

    def overflow():
        raise OverflowError("Python int too large to convert to SQLite INTEGER")

    monkeypatch.setattr(appmod, "get_in_progress_cup", overflow)

    assert client.get("/").status_code == 404


def test_update_player_empty_name_does_not_wedge_connection(client):
    # F3: the empty-name error path returned without closing the connection.
    # Hammer it, then confirm a subsequent legit write still succeeds.
    create_player(client, "Alice")
    for _ in range(5):
        bad = client.post("/players/1/edit", data={"name": "   "}, follow_redirects=True)
        assert bad.status_code == 200
    ok = client.post("/players/1/edit", data={"name": "Alicia"}, follow_redirects=True)
    assert ok.status_code == 200
    conn = get_connection()
    row = conn.execute("SELECT name FROM players WHERE id = 1").fetchone()
    conn.close()
    assert row["name"] == "Alicia"


def test_update_cup_bad_date_paths_do_not_wedge_connection(client):
    # F3: update_cup's empty-date and invalid-date error paths both returned
    # without closing the connection. Exercise both, then confirm a legit cup
    # edit (a write) still lands.
    create_player(client, "Alice")
    client.post(
        "/cups",
        data={"date": "2026-03-15T20:00", "player_ids[]": ["1"], "scores[]": ["50"], "lines[]": ["0"]},
    )
    for _ in range(5):
        client.post("/cups/1/edit", data={"date": ""}, follow_redirects=True)
        client.post("/cups/1/edit", data={"date": "junk"}, follow_redirects=True)
    ok = client.post(
        "/cups/1/edit",
        data={"date": "2026-04-01T18:00", "player_ids[]": ["1"], "scores[]": ["77"], "lines[]": ["0"]},
        follow_redirects=True,
    )
    assert ok.status_code == 200
    conn = get_connection()
    row = conn.execute("SELECT score FROM scores WHERE cup_id = 1").fetchone()
    conn.close()
    assert row["score"] == 77


def test_oversized_request_body_rejected(client):
    # F4: MAX_CONTENT_LENGTH caps the body so an oversized POST is a clean 413
    # instead of an unbounded in-memory read.
    big = "A" * (1200 * 1024)  # 1.2 MB > 1 MB cap
    response = client.post("/players", data={"name": big})
    assert response.status_code == 413
    assert _count("players") == 0


def test_absurd_player_list_length_rejected(client):
    # F4: a list far longer than any real cup (> MAX_SCORE_ROWS) is rejected as
    # a clean 4xx and nothing is persisted.
    n = 60  # > MAX_SCORE_ROWS (50)
    response = client.post(
        "/cups",
        data={
            "date": "2026-03-15T20:00",
            "player_ids[]": [str(i) for i in range(1, n + 1)],
            "scores[]": [str(i) for i in range(1, n + 1)],
            "lines[]": ["0"] * n,
        },
        follow_redirects=True,
    )
    assert response.status_code < 500
    assert _count("cups") == 0


# =============================================================================
# JSON endpoints: the body must be an object (#128, #88)
# =============================================================================

NON_OBJECT_BODIES = ['"str"', "5", "true", "[1]", "1.5", "null", "[]"]
# ~100 KB of nesting: well under MAX_CONTENT_LENGTH, deep enough that the
# stdlib parser raises RecursionError (which get_json(silent=True) doesn't catch).
DEEPLY_NESTED = "[" * 100_000


@pytest.mark.parametrize("endpoint", ["half-veto", "next-race"])
@pytest.mark.parametrize("body", NON_OBJECT_BODIES)
def test_session_json_endpoints_reject_non_object_json(client, endpoint, body):
    cup_id = _start_session(client)

    resp = client.post(
        f"/cup-session/{cup_id}/{endpoint}", data=body, content_type="application/json"
    )

    assert resp.status_code == 400
    assert "error" in resp.get_json()
    assert _count("races") == 0
    assert _count("cup_players", "half_veto_count > 0") == 0


def _json_endpoint_url(client, monkeypatch, endpoint):
    if endpoint == "extract-scores":
        monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
        return "/extract-scores"
    cup_id = _start_session(client)
    if endpoint == "photo":
        return f"/cups/{cup_id}/photo/1"
    return f"/cup-session/{cup_id}/{endpoint}"


@pytest.mark.parametrize("endpoint", ["half-veto", "next-race", "photo", "extract-scores"])
def test_json_endpoints_reject_deeply_nested_body(client, monkeypatch, endpoint):
    url = _json_endpoint_url(client, monkeypatch, endpoint)

    resp = client.post(url, data=DEEPLY_NESTED, content_type="application/json")

    assert resp.status_code == 400
    assert "error" in resp.get_json()


@pytest.mark.parametrize("endpoint", ["photo", "extract-scores"])
@pytest.mark.parametrize("body", NON_OBJECT_BODIES)
def test_photo_json_endpoints_reject_non_object_json(client, monkeypatch, endpoint, body):
    url = _json_endpoint_url(client, monkeypatch, endpoint)

    resp = client.post(url, data=body, content_type="application/json")

    assert resp.status_code == 400
    assert "error" in resp.get_json()


# =============================================================================
# tz_offset and date bounds (#90)
# =============================================================================


def _cup_post(date, tz_offset):
    return {
        "date": date,
        "tz_offset": tz_offset,
        "player_ids[]": ["1"],
        "scores[]": ["50"],
        "lines[]": ["0"],
    }


@pytest.mark.parametrize(
    "date, tz_offset, message",
    [
        ("2026-09-18T12:00", "999999999", b"Timezone offset"),
        ("2026-09-18T12:00", "1441", b"Timezone offset"),
        ("2026-09-18T12:00", "-1441", b"Timezone offset"),
        ("0001-01-01T00:00", "", b"between 2000 and 2100"),
        ("1999-12-31T23:59", "0", b"between 2000 and 2100"),
        ("2101-01-01T00:00", "0", b"between 2000 and 2100"),
        # In range locally, pushed past 2100 by the offset.
        ("2100-12-31T23:00", "120", b"between 2000 and 2100"),
    ],
)
def test_create_cup_rejects_out_of_range_tz_offset_or_date(client, date, tz_offset, message):
    create_player(client, "Alice")
    response = client.post("/cups", data=_cup_post(date, tz_offset), follow_redirects=True)
    assert message in response.data
    assert _count("cups") == 0


@pytest.mark.parametrize(
    "date, tz_offset, stored",
    [
        ("2026-09-18T12:00", "1440", "2026-09-19 12:00:00"),
        ("2026-09-18T12:00", "-1440", "2026-09-17 12:00:00"),
        ("2000-01-01T00:00", "0", "2000-01-01 00:00:00"),
        ("2100-12-31T23:59", "", "2100-12-31 23:59:00"),
    ],
)
def test_create_cup_accepts_the_bounds(client, date, tz_offset, stored):
    create_player(client, "Alice")
    client.post("/cups", data=_cup_post(date, tz_offset))
    assert _count("cups", "date = ?", (stored,)) == 1


def test_update_cup_rejects_out_of_range_tz_offset(client):
    create_player(client, "Alice")
    client.post("/cups", data=_cup_post("2026-09-18T12:00", "0"))
    response = client.post(
        "/cups/1/edit", data=_cup_post("2026-09-18T12:00", "999999999"), follow_redirects=True
    )
    assert b"Timezone offset" in response.data
    assert _count("cups", "date = '2026-09-18 12:00:00'") == 1


def test_update_cup_rejects_out_of_range_date(client):
    create_player(client, "Alice")
    client.post("/cups", data=_cup_post("2026-09-18T12:00", "0"))
    response = client.post(
        "/cups/1/edit", data=_cup_post("0001-01-01T00:00", ""), follow_redirects=True
    )
    assert b"between 2000 and 2100" in response.data
    assert _count("cups", "date = '2026-09-18 12:00:00'") == 1


def test_session_completion_rejects_out_of_range_tz_offset(client):
    cup_id = _start_session(client, player_ids=("1",))
    data = _cup_post("2026-09-18T12:00", "999999999")
    response = client.post(f"/cup-session/{cup_id}/complete", data=data, follow_redirects=True)
    assert b"Timezone offset" in response.data
    assert _count("cups", "status = 'in_progress'") == 1
    assert _count("scores") == 0


# =============================================================================
# Player names in inline JS, and the name rules (#87)
# =============================================================================

JS_BREAKING_NAME = "Toad\nJr\r\u2028\u2029 \"q\" </script>"


def _all_players_literal(html):
    return re.search(r"var allPlayers = \[(.*?)\];", html, re.S).group(1)


def _insert_player_directly(name):
    """A name the forms can no longer store, as legacy data might hold."""
    conn = get_connection()
    conn.execute("INSERT INTO players (name) VALUES (?)", (name,))
    conn.commit()
    conn.close()


@pytest.mark.parametrize("path", ["/cups/new", "/cup-session/new", "/cups/1/edit"])
def test_player_name_with_line_breaks_keeps_the_inline_js_valid(client, path):
    _insert_player_directly(JS_BREAKING_NAME)
    client.post(
        "/cups",
        data={"date": "2026-03-15T20:00", "player_ids[]": ["1"], "scores[]": ["5"], "lines[]": ["0"]},
    )
    html = client.get(path).data.decode()
    literal = _all_players_literal(html)

    # No raw line terminator may sit inside the JS string literal...
    for ch in ("\n", "\r", "\u2028", "\u2029"):
        assert ch not in literal.split("name: ", 1)[1].split(", line:", 1)[0]
    # ...the script must not be closed early by the name...
    assert "</script>" not in literal
    # ...and the literal decodes back to the exact name (JSON is valid JS).
    name_literal = re.search(r"name: (.*?), line:", literal).group(1)
    assert json.loads(name_literal) == JS_BREAKING_NAME


def _only_player_name():
    conn = get_connection()
    name = conn.execute("SELECT name FROM players").fetchone()["name"]
    conn.close()
    return name


def test_create_player_turns_control_characters_into_a_space(client):
    client.post("/players", data={"name": "tab\tname\n\x00\u2028"})
    assert _only_player_name() == "tab name"


def test_edit_player_turns_a_line_break_into_one_space(client):
    create_player(client, "Toad")
    client.post("/players/1/edit", data={"name": "Toad\r\nJr"})
    assert _only_player_name() == "Toad Jr"


def test_legacy_long_name_does_not_block_a_line_edit(client):
    """The 30-character cap applies to a new name, not to keeping an old one."""
    legacy = "L" * 40
    _insert_player_directly(legacy)
    client.post("/players/1/edit", data={"name": legacy, "has_line": "on", "line": "4"})
    conn = get_connection()
    row = conn.execute("SELECT name, line, has_line FROM players").fetchone()
    conn.close()
    assert (row["name"], row["line"], row["has_line"]) == (legacy, 4, 1)


def test_renaming_to_another_long_name_is_still_capped(client):
    _insert_player_directly("L" * 40)
    response = client.post("/players/1/edit", data={"name": "M" * 40}, follow_redirects=True)
    assert b"30 characters" in response.data
    assert _only_player_name() == "L" * 40


def test_create_player_rejects_a_name_over_30_characters(client):
    response = client.post("/players", data={"name": "A" * 31}, follow_redirects=True)
    assert b"30 characters" in response.data
    assert _count("players") == 0


def test_edit_player_rejects_a_name_over_30_characters(client):
    create_player(client, "Toad")
    response = client.post("/players/1/edit", data={"name": "B" * 31}, follow_redirects=True)
    assert b"30 characters" in response.data
    assert _count("players", "name = 'Toad'") == 1


def test_a_30_character_name_is_accepted(client):
    client.post("/players", data={"name": "A" * 30})
    assert _count("players", "name = ?", ("A" * 30,)) == 1


def test_a_name_of_only_control_characters_is_empty(client):
    response = client.post("/players", data={"name": "\n\t\x00"}, follow_redirects=True)
    assert b"cannot be empty" in response.data
    assert _count("players") == 0


@pytest.mark.parametrize("start, place_scores, expected", [
    (998, ("40", "50", "60"), 999),    # 3rd place: +3 would make 1001
    (-998, ("60", "50", "40"), -999),  # 1st place: -3 would make -1001
])
def test_line_adjustment_is_clamped_to_the_line_bound(client, start, place_scores, expected):
    """A completed cup can't move a line past ±MAX_LINE, or that player's forms
    would then refuse their own line (#89)."""
    for name in ("Alice", "Bob", "Carol"):
        create_player(client, name, has_line=True)
    client.post("/players/1/edit", data={"name": "Alice", "has_line": "on", "line": str(start)})
    client.post("/cup-session/new", data={"player_ids[]": ["1", "2", "3"]})
    client.post(
        "/cup-session/1/complete",
        data={
            "player_ids[]": ["1", "2", "3"],
            "scores[]": list(place_scores),
            "lines[]": ["0", "0", "0"],
        },
    )
    assert _count("players", "id = 1 AND line = ?", (expected,)) == 1
    assert _count("line_changes", "player_id = 1 AND line_after = ?", (expected,)) == 1

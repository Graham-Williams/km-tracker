"""Cup bets: optional free text entered when a cup starts, kept apart from notes.

Every door that writes cups.notes writes cups.bets the same way (stripped, blank
means NULL), and every guard that writes nothing on a rejected request writes no
bets either.
"""

import app as app_module
from db import get_connection
from helpers import create_player

XSS = '<script>alert("bets")</script>'
XSS_ESCAPED = b"&lt;script&gt;alert(&#34;bets&#34;)&lt;/script&gt;"


def _players(client, names=("Alice", "Bob")):
    for name in names:
        create_player(client, name)


def _start(client, bets=None, player_ids=("1", "2"), follow=False):
    data = {"player_ids[]": list(player_ids)}
    if bets is not None:
        data["bets"] = bets
    return client.post("/cup-session/new", data=data, follow_redirects=follow)


def _cup(cup_id=1):
    conn = get_connection()
    row = conn.execute(
        "SELECT status, notes, bets FROM cups WHERE id = ?", (cup_id,)
    ).fetchone()
    conn.close()
    return row


def _cup_count():
    conn = get_connection()
    n = conn.execute("SELECT COUNT(*) AS n FROM cups").fetchone()["n"]
    conn.close()
    return n


# =============================================================================
# Starting a cup session (POST /cup-session/new)
# =============================================================================


def test_new_session_page_offers_a_bets_box(client):
    _players(client)
    body = client.get("/cup-session/new").get_data(as_text=True)
    assert 'name="bets"' in body and 'id="cup-bets"' in body


def test_start_with_bets_stores_them_stripped(client):
    _players(client)
    _start(client, bets="  Alice beats Bob by 10\nLoser buys pizza  ")
    cup = _cup()
    assert cup["status"] == "in_progress"
    assert cup["bets"] == "Alice beats Bob by 10\nLoser buys pizza"
    assert cup["notes"] is None  # bets never leak into notes


def test_start_without_bets_stores_null(client):
    _players(client)
    _start(client)
    assert _cup()["bets"] is None


def test_start_with_blank_bets_stores_null(client):
    _players(client)
    _start(client, bets=" \n\t ")
    assert _cup()["bets"] is None


def test_start_rejected_for_no_players_creates_nothing(client):
    _players(client)
    response = _start(client, bets="Alice wins", player_ids=(), follow=True)
    assert b"Select at least one player" in response.data
    assert _cup_count() == 0


def test_start_rejected_for_a_bad_player_id_creates_nothing(client):
    _players(client)
    response = _start(client, bets="Alice wins", player_ids=("1", "x"), follow=True)
    assert b"Invalid player selection" in response.data
    assert _cup_count() == 0


def test_second_start_does_not_touch_the_live_cups_bets(client):
    _players(client)
    _start(client, bets="First bets")
    _start(client, bets="Second bets")
    assert _cup_count() == 1
    assert _cup()["bets"] == "First bets"


def test_start_that_loses_the_race_creates_nothing(client, monkeypatch):
    """Both requests pass the friendly in-progress check; the conditional
    INSERT lets only one create a cup, and the loser's bets go nowhere."""
    _players(client)
    _start(client, bets="Winner's bets")
    monkeypatch.setattr(app_module, "get_in_progress_cup", lambda: None)
    response = _start(client, bets="Loser's bets", follow=True)
    assert b"A cup is already in progress" in response.data
    assert _cup_count() == 1
    assert _cup()["bets"] == "Winner's bets"


# =============================================================================
# Race page (GET /cup-session/<id>)
# =============================================================================


def test_race_page_shows_bets(client):
    _players(client)
    _start(client, bets="Alice beats Bob\nLoser buys pizza")
    body = client.get("/cup-session/1").get_data(as_text=True)
    assert 'id="cup-bets"' in body
    assert "Alice beats Bob\nLoser buys pizza" in body


def test_race_page_hides_the_bets_block_without_bets(client):
    _players(client)
    _start(client)
    body = client.get("/cup-session/1").get_data(as_text=True)
    assert 'id="cup-bets"' not in body


def test_race_page_escapes_bets(client):
    _players(client)
    _start(client, bets=XSS)
    data = client.get("/cup-session/1").data
    assert XSS.encode() not in data
    assert XSS_ESCAPED in data


# =============================================================================
# Completion (GET + POST /cup-session/<id>/complete)
# =============================================================================

MAPS = ["Coconut Mall", "Rainbow Road", "Moo Moo Meadows", "Koopa Cape"]


def _play(client, cup_id=1):
    for m in MAPS:
        client.post(f"/cup-session/{cup_id}/next-race", json={"map": m})


def _complete(client, cup_id=1, bets=None, notes="", scores=("100", "80"),
              date="", player_ids=("1", "2"), **extra):
    data = {
        "notes": notes,
        "date": date,
        "tz_offset": "",
        "player_ids[]": list(player_ids),
        "scores[]": list(scores),
        "lines[]": ["0"] * len(player_ids),
    }
    if bets is not None:
        data["bets"] = bets
    data.update(extra)
    return client.post(
        f"/cup-session/{cup_id}/complete", data=data, follow_redirects=True
    )


def test_complete_page_prefills_the_bets(client):
    _players(client)
    _start(client, bets="Alice beats Bob")
    _play(client)
    body = client.get("/cup-session/1/complete").get_data(as_text=True)
    assert (
        '<textarea name="bets" id="cup-bets" placeholder="Bets (optional)" '
        'rows="2">Alice beats Bob</textarea>'
    ) in body


def test_complete_page_bets_box_is_empty_without_bets(client):
    _players(client)
    _start(client)
    _play(client)
    body = client.get("/cup-session/1/complete").get_data(as_text=True)
    assert 'rows="2"></textarea>' in body.split('id="cup-bets"', 1)[1][:80]


def test_complete_page_escapes_bets(client):
    _players(client)
    _start(client, bets=XSS)
    _play(client)
    data = client.get("/cup-session/1/complete").data
    assert XSS.encode() not in data
    assert XSS_ESCAPED in data


def test_completing_keeps_the_submitted_bets(client):
    _players(client)
    _start(client, bets="Alice beats Bob")
    _play(client)
    _complete(client, bets="Alice beats Bob", notes="Fun night")
    cup = _cup()
    assert cup["status"] == "completed"
    assert (cup["notes"], cup["bets"]) == ("Fun night", "Alice beats Bob")


def test_completing_can_edit_the_bets(client):
    _players(client)
    _start(client, bets="Alice beats Bob")
    _play(client)
    _complete(client, bets="  Alice beats Bob (she did)  ")
    assert _cup()["bets"] == "Alice beats Bob (she did)"


def test_completing_with_a_date_writes_bets_too(client):
    """The completing UPDATE has two branches (with and without a date)."""
    _players(client)
    _start(client)
    _play(client)
    _complete(client, bets="Added at the end", date="2026-03-01T20:00", tz_offset="0")
    conn = get_connection()
    row = conn.execute("SELECT date, bets, status FROM cups WHERE id = 1").fetchone()
    conn.close()
    assert row["date"] == "2026-03-01 20:00:00"
    assert (row["bets"], row["status"]) == ("Added at the end", "completed")


def test_completing_with_blank_bets_clears_them(client):
    _players(client)
    _start(client, bets="Alice beats Bob")
    _play(client)
    _complete(client, bets="   ")
    cup = _cup()
    assert cup["status"] == "completed"
    assert cup["bets"] is None


def test_rejected_completion_writes_no_bets(client):
    """A blank score rejects the submit and writes nothing, bets included."""
    _players(client)
    _start(client, bets="Original bets")
    _play(client)
    response = _complete(client, bets="Changed bets", scores=("100", ""))
    assert b"Enter a score for Bob" in response.data
    cup = _cup()
    assert (cup["status"], cup["bets"]) == ("in_progress", "Original bets")


def test_stale_roster_completion_writes_no_bets(client):
    _players(client, ("Alice", "Bob", "Carol"))
    _start(client, bets="Original bets", player_ids=("1", "2", "3"))
    _play(client)
    response = _complete(client, bets="Changed bets")  # Carol missing
    assert b"The player roster changed" in response.data
    cup = _cup()
    assert (cup["status"], cup["bets"]) == ("in_progress", "Original bets")


def test_completion_of_a_finished_cup_writes_no_bets(client):
    _players(client)
    _start(client, bets="Original bets")
    _play(client)
    _complete(client, bets="Original bets")
    response = _complete(client, bets="Second try")
    assert response.status_code == 404
    assert _cup()["bets"] == "Original bets"


# =============================================================================
# Manual Add Cup (POST /cups) and Edit Cup (POST /cups/<id>/edit)
# =============================================================================


def _add_cup(client, bets=None, date="2026-03-15T20:00", scores=("100", "80"),
             notes="Manual notes"):
    data = {
        "date": date,
        "notes": notes,
        "tz_offset": "0",
        "player_ids[]": ["1", "2"],
        "scores[]": list(scores),
        "lines[]": ["0", "0"],
    }
    if bets is not None:
        data["bets"] = bets
    return client.post("/cups", data=data, follow_redirects=True)


def _edit_cup(client, cup_id=1, bets=None, date="2026-03-15T20:00",
              scores=("100", "80"), notes="Manual notes"):
    data = {
        "date": date,
        "notes": notes,
        "tz_offset": "0",
        "player_ids[]": ["1", "2"],
        "scores[]": list(scores),
        "lines[]": ["0", "0"],
    }
    if bets is not None:
        data["bets"] = bets
    return client.post(f"/cups/{cup_id}/edit", data=data, follow_redirects=True)


def test_add_cup_page_offers_a_bets_box(client):
    _players(client)
    body = client.get("/cups/new").get_data(as_text=True)
    assert 'name="bets"' in body and 'id="cup-bets"' in body


def test_add_cup_stores_bets(client):
    _players(client)
    _add_cup(client, bets="  Bob owes Alice a drink  ")
    cup = _cup()
    assert (cup["notes"], cup["bets"]) == ("Manual notes", "Bob owes Alice a drink")


def test_add_cup_with_blank_or_missing_bets_stores_null(client):
    _players(client)
    _add_cup(client, bets="  ", date="2026-03-15T20:00")
    _add_cup(client, date="2026-03-16T20:00")
    assert _cup(1)["bets"] is None
    assert _cup(2)["bets"] is None


def test_rejected_add_cup_creates_nothing(client):
    _players(client)
    response = _add_cup(client, bets="Bets", scores=("", ""))
    assert b"at least one player with a score" in response.data
    assert _cup_count() == 0


def test_edit_page_prefills_and_escapes_bets(client):
    _players(client)
    _add_cup(client, bets=XSS)
    data = client.get("/cups/1/edit").data
    assert XSS.encode() not in data
    assert b'<textarea name="bets" id="cup-bets" rows="3">' + XSS_ESCAPED in data


def test_edit_cup_updates_bets(client):
    _players(client)
    _add_cup(client, bets="Old bets")
    _edit_cup(client, bets="  New bets  ")
    cup = _cup()
    assert (cup["notes"], cup["bets"]) == ("Manual notes", "New bets")


def test_edit_cup_with_blank_bets_clears_them(client):
    _players(client)
    _add_cup(client, bets="Old bets")
    _edit_cup(client, bets="")
    assert _cup()["bets"] is None


def test_rejected_edit_writes_no_bets(client):
    """#78: an edit that would empty the scoreboard writes nothing — not the
    date, not the notes, not the bets."""
    _players(client)
    _add_cup(client, bets="Old bets")
    response = _edit_cup(client, bets="New bets", notes="New notes", scores=("", ""))
    assert b"at least one player with a score" in response.data
    cup = _cup()
    assert (cup["notes"], cup["bets"]) == ("Manual notes", "Old bets")


def test_edit_of_a_live_cup_writes_no_bets(client):
    """#120: a live cup refuses the edit form and writes nothing."""
    _players(client)
    _start(client, bets="Live bets")
    response = _edit_cup(client, bets="Edited bets")
    assert b"still in progress" in response.data
    assert _cup()["bets"] == "Live bets"


def test_edit_of_a_scoreless_cup_can_still_change_bets(client):
    _players(client)
    _add_cup(client, bets="Old bets")
    conn = get_connection()
    conn.execute("DELETE FROM scores WHERE cup_id = 1")
    conn.commit()
    conn.close()
    _edit_cup(client, bets="Fixed bets", scores=("", ""))
    assert _cup()["bets"] == "Fixed bets"


# =============================================================================
# History (GET /cups)
# =============================================================================


def _history_item(body, marker):
    """The <li> of the cup whose row contains `marker`."""
    for chunk in body.split('<li class="list-item"')[1:]:
        if marker in chunk:
            return chunk.split("</li>", 1)[0]
    raise AssertionError(f"{marker!r} not in history")


def test_history_shows_bets_on_their_own_line(client):
    _players(client)
    _add_cup(client, bets="Alice beats Bob", notes="Fun night")
    body = client.get("/cups").get_data(as_text=True)
    item = _history_item(body, "Fun night")
    assert '<span class="list-meta">Fun night</span>' in item
    assert (
        '<span class="list-meta cup-bets-meta"><strong>Bets:</strong> '
        "Alice beats Bob</span>"
    ) in item


def test_history_omits_the_bets_line_without_bets(client):
    _players(client)
    _add_cup(client, notes="No bets tonight")
    item = _history_item(client.get("/cups").get_data(as_text=True), "No bets tonight")
    assert "Bets:" not in item


def test_history_escapes_bets(client):
    _players(client)
    _add_cup(client, bets=XSS)
    data = client.get("/cups").data
    assert XSS.encode() not in data
    assert XSS_ESCAPED in data


def test_session_bets_reach_history(client):
    _players(client)
    _start(client, bets="Alice beats Bob")
    _play(client)
    _complete(client, bets="Alice beats Bob")
    assert b"<strong>Bets:</strong> Alice beats Bob" in client.get("/cups").data


# =============================================================================
# Omitted key vs blank field: only a present `bets` field changes the bets
# =============================================================================


def test_completion_without_a_bets_key_keeps_the_bets(client):
    _players(client)
    _start(client, bets="Alice beats Bob")
    _play(client)
    _complete(client, notes="Fun night")  # no bets key at all
    cup = _cup()
    assert cup["status"] == "completed"
    assert (cup["notes"], cup["bets"]) == ("Fun night", "Alice beats Bob")


def test_dated_completion_without_a_bets_key_keeps_the_bets(client):
    _players(client)
    _start(client, bets="Alice beats Bob")
    _play(client)
    _complete(client, date="2026-03-01T20:00", tz_offset="0")
    conn = get_connection()
    row = conn.execute("SELECT date, bets, status FROM cups WHERE id = 1").fetchone()
    conn.close()
    assert row["date"] == "2026-03-01 20:00:00"
    assert (row["bets"], row["status"]) == ("Alice beats Bob", "completed")


def test_edit_without_a_bets_key_keeps_the_bets(client):
    _players(client)
    _add_cup(client, bets="Old bets")
    _edit_cup(client, notes="New notes")  # no bets key at all
    cup = _cup()
    assert (cup["notes"], cup["bets"]) == ("New notes", "Old bets")


def test_edit_with_a_blank_bets_field_still_clears_them(client):
    _players(client)
    _add_cup(client, bets="Old bets")
    _edit_cup(client, bets="  ")
    assert _cup()["bets"] is None


def test_edit_with_a_bets_value_still_overwrites(client):
    _players(client)
    _add_cup(client, bets="Old bets")
    _edit_cup(client, bets="New bets")
    assert _cup()["bets"] == "New bets"


def test_completion_without_a_bets_key_still_clears_notes(client):
    """Notes keep their old rule: a missing notes key still means none."""
    _players(client)
    _start(client, bets="Alice beats Bob")
    _play(client)
    client.post(
        "/cup-session/1/complete",
        data={"tz_offset": "", "player_ids[]": ["1", "2"],
              "scores[]": ["100", "80"], "lines[]": ["0", "0"]},
    )
    cup = _cup()
    assert (cup["notes"], cup["bets"]) == (None, "Alice beats Bob")

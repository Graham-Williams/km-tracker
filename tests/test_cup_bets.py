"""Cup bets: optional free text kept apart from notes.

A live cup's bets are entered on their own "Any bets?" step, which Start Cup
redirects to before the first race, and which the race page links back to.
Every door that writes cups.bets stores it like notes (stripped, blank means
NULL), and every guard that writes nothing on a rejected request writes no bets
either.
"""

from db import get_connection
from helpers import create_player

XSS = '<script>alert("bets")</script>'
XSS_ESCAPED = b"&lt;script&gt;alert(&#34;bets&#34;)&lt;/script&gt;"


def _players(client, names=("Alice", "Bob")):
    for name in names:
        create_player(client, name)


def _save_bets(client, bets, cup_id=1, follow=False):
    return client.post(
        f"/cup-session/{cup_id}/bets", data={"bets": bets}, follow_redirects=follow
    )


def _start(client, bets=None, player_ids=("1", "2")):
    """Start Cup, then (when `bets` is given) save them on the bets step."""
    response = client.post(
        "/cup-session/new", data={"player_ids[]": list(player_ids)}
    )
    if bets is not None:
        _save_bets(client, bets)
    return response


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


def _set_cup(cup_id=1, **cols):
    conn = get_connection()
    for col, value in cols.items():
        conn.execute(f"UPDATE cups SET {col} = ? WHERE id = ?", (value, cup_id))
    conn.commit()
    conn.close()


# =============================================================================
# Start Cup (POST /cup-session/new) leads to the bets step
# =============================================================================


def test_setup_page_has_no_bets_field(client):
    _players(client)
    body = client.get("/cup-session/new").get_data(as_text=True)
    assert 'name="bets"' not in body


def test_start_redirects_to_the_bets_page(client):
    _players(client)
    response = _start(client)
    assert response.status_code == 302
    assert response.headers["Location"].endswith("/cup-session/1/bets")
    assert _cup()["status"] == "in_progress"


def test_start_ignores_a_posted_bets_field(client):
    """Bets are no longer part of setup; a stale setup form's field is dropped."""
    _players(client)
    client.post("/cup-session/new", data={"player_ids[]": ["1", "2"], "bets": "Old form"})
    assert _cup()["bets"] is None


def test_start_without_bets_stores_null(client):
    _players(client)
    _start(client)
    assert _cup()["bets"] is None


# =============================================================================
# The bets step (GET + POST /cup-session/<id>/bets)
# =============================================================================


def test_bets_page_has_the_form_and_both_actions(client):
    _players(client)
    _start(client)
    response = client.get("/cup-session/1/bets")
    body = response.get_data(as_text=True)
    assert response.status_code == 200
    assert "Any bets?" in body
    assert 'action="/cup-session/1/bets"' in body
    assert 'name="bets"' in body
    assert "Save bets" in body
    assert 'id="skip-bets-link"' in body and 'href="/cup-session/1"' in body


def test_bets_page_prefills_the_current_bets(client):
    _players(client)
    _start(client, bets="Alice beats Bob")
    body = client.get("/cup-session/1/bets").get_data(as_text=True)
    assert ">Alice beats Bob</textarea>" in body


def test_bets_page_escapes_bets(client):
    _players(client)
    _start(client, bets=XSS)
    data = client.get("/cup-session/1/bets").data
    assert XSS.encode() not in data
    assert XSS_ESCAPED in data


def test_saving_bets_stores_them_stripped_and_goes_to_the_race(client):
    _players(client)
    _start(client)
    response = _save_bets(client, "  Alice beats Bob by 10\nLoser buys pizza  ")
    assert response.status_code == 302
    assert response.headers["Location"].endswith("/cup-session/1")
    cup = _cup()
    assert cup["status"] == "in_progress"
    assert cup["bets"] == "Alice beats Bob by 10\nLoser buys pizza"
    assert cup["notes"] is None  # bets never leak into notes


def test_saving_blank_bets_clears_them(client):
    _players(client)
    _start(client, bets="Alice beats Bob")
    _save_bets(client, " \n\t ")
    assert _cup()["bets"] is None


def test_saving_again_overwrites_the_bets(client):
    _players(client)
    _start(client, bets="First bets")
    _save_bets(client, "Second bets")
    assert _cup()["bets"] == "Second bets"


def test_skipping_leaves_bets_null(client):
    """Skip is a plain link to the race page; following it writes nothing."""
    _players(client)
    _start(client)
    assert client.get("/cup-session/1").status_code == 200
    assert _cup()["bets"] is None


def test_bets_page_404s_for_a_cup_that_is_not_live(client):
    _players(client)
    _start(client)
    assert client.get("/cup-session/99/bets").status_code == 404
    for status, deleted_at in (("completed", None), ("cancelled", None),
                               ("in_progress", "2026-01-01 00:00:00")):
        _set_cup(status=status, deleted_at=deleted_at)
        assert client.get("/cup-session/1/bets").status_code == 404


def test_saving_bets_on_a_completed_cup_writes_nothing(client):
    _players(client)
    _start(client, bets="Final bets")
    _set_cup(status="completed")
    response = _save_bets(client, "Sneaky edit", follow=True)
    assert b"while a cup is in progress" in response.data
    assert _cup()["bets"] == "Final bets"


def test_saving_bets_on_a_deleted_cup_writes_nothing(client):
    _players(client)
    _start(client, bets="Original bets")
    _set_cup(deleted_at="2026-01-01 00:00:00")
    response = _save_bets(client, "Sneaky edit", follow=True)
    assert b"while a cup is in progress" in response.data
    assert _cup()["bets"] == "Original bets"


def test_saving_bets_on_a_nonexistent_cup_writes_nothing(client):
    _players(client)
    response = _save_bets(client, "Bets", cup_id=42, follow=True)
    assert b"while a cup is in progress" in response.data
    assert _cup_count() == 0


def test_cross_origin_bets_post_is_blocked(client):
    """The global CSRF check covers this POST like every other."""
    _players(client)
    _start(client, bets="Original bets")
    response = client.post(
        "/cup-session/1/bets", data={"bets": "Forged"},
        headers={"Origin": "https://evil.example"},
    )
    assert response.status_code == 403
    assert _cup()["bets"] == "Original bets"


# =============================================================================
# Race page (GET /cup-session/<id>)
# =============================================================================


def test_race_page_shows_bets_with_an_edit_link(client):
    _players(client)
    _start(client, bets="Alice beats Bob\nLoser buys pizza")
    body = client.get("/cup-session/1").get_data(as_text=True)
    card = body.split('id="cup-bets"', 1)[1].split("</div>\n    </div>", 1)[0]
    assert "Alice beats Bob\nLoser buys pizza" in card
    assert 'href="/cup-session/1/bets"' in card and ">Edit</a>" in card


def test_race_page_without_bets_offers_an_add_link_not_a_card(client):
    # Skipping the bets step must not strand the cup without a way to add bets.
    _players(client)
    _start(client)
    body = client.get("/cup-session/1").get_data(as_text=True)
    assert 'id="cup-bets"' not in body
    link = body.split('id="add-bets-link"', 1)[1][:80]
    assert ">Add bets</a>" in link
    assert 'href="/cup-session/1/bets" class="cup-bets-add" id="add-bets-link"' in body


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

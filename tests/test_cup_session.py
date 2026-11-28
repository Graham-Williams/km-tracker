import html as html_lib
import json
import re

from db import get_connection
from helpers import create_cup, create_player
from maps import courses_for


def _create_session(client, player_ids=None, edition=None):
    """Create a cup session with the given player IDs. Returns redirect response."""
    if player_ids is None:
        player_ids = ["1", "2"]
    data = {"player_ids[]": player_ids}
    if edition is not None:
        data["game_edition"] = edition
    return client.post(
        "/cup-session/new",
        data=data,
        follow_redirects=False,
    )


def _setup_players(client):
    create_player(client, "Alice")
    create_player(client, "Bob")
    create_player(client, "Carol")


def _play_four_races(client, cup_id=1):
    """Record 4 races for a cup session."""
    maps = ["Coconut Mall", "Rainbow Road", "Moo Moo Meadows", "Koopa Cape"]
    for m in maps:
        client.post(f"/cup-session/{cup_id}/next-race", json={"map": m})
    return maps


def _submit_scores(client, cup_id=1, player_ids=None, scores=None, lines=None, notes="", tiebreaker_ids=None):
    """Submit scores for a completed session."""
    if player_ids is None:
        player_ids = ["1", "2"]
    if scores is None:
        scores = ["100", "80"]
    if lines is None:
        lines = ["0"] * len(player_ids)
    data = {
        "notes": notes,
        "tz_offset": "",
        "player_ids[]": player_ids,
        "scores[]": scores,
        "lines[]": lines,
    }
    if tiebreaker_ids:
        data["tiebreakers[]"] = [str(pid) for pid in tiebreaker_ids]
    return client.post(
        f"/cup-session/{cup_id}/complete",
        data=data,
        follow_redirects=True,
    )


# =============================================================================
# Maps data
# =============================================================================


def test_wii_edition_has_32_courses():
    from maps import TRACK_SETS
    assert len(TRACK_SETS["wii"]) == 32


def test_mk8dx_edition_has_96_courses():
    from maps import TRACK_SETS
    assert len(TRACK_SETS["mk8dx"]) == 96


def test_courses_backward_compat_alias():
    # COURSES stays a flat alias of the Wii list for older importers.
    from maps import COURSES, TRACK_SETS
    assert COURSES == TRACK_SETS["wii"]


def test_no_edition_has_duplicate_courses():
    from maps import TRACK_SETS
    for edition, courses in TRACK_SETS.items():
        assert len(courses) == len(set(courses)), f"duplicates in {edition}"


def test_mk8dx_courses_match_onscreen_cup_order():
    # The 1-based list position must equal the number players count off the
    # cup-select screen (6 cups per row). These anchors pin the cup boundaries,
    # especially the interleaved DLC cups: Egg (#17) and Crossing (#21) sit in
    # row 1 before Shell (#25), and Triforce (#41)/Bell (#45) end row 2.
    from maps import TRACK_SETS
    mk8dx = TRACK_SETS["mk8dx"]
    expected = {
        1: "Mario Kart Stadium",   # Mushroom cup, race 1
        5: "Mario Circuit",        # Flower
        9: "Sunshine Airport",     # Star
        13: "Cloudtop Cruise",     # Special
        17: "GCN Yoshi Circuit",   # Egg (interleaved into row 1)
        21: "GCN Baby Park",       # Crossing (interleaved into row 1)
        25: "Wii Moo Moo Meadows",  # Shell (row 2 starts here)
        29: "GCN Dry Dry Desert",  # Banana
        33: "DS Wario Stadium",    # Leaf
        37: "DS Tick-Tock Clock",  # Lightning
        41: "Wii Wario's Gold Mine",  # Triforce (row 2)
        45: "3DS Neo Bowser City",  # Bell (row 2)
        49: "Tour Paris Promenade",  # Golden Dash, first Booster cup
        96: "Wii Rainbow Road",    # Spiny cup, last course
    }
    for number, name in expected.items():
        assert mk8dx[number - 1] == name, f"course #{number} should be {name}"


def test_wii_courses_match_onscreen_cup_order():
    from maps import TRACK_SETS
    wii = TRACK_SETS["wii"]
    expected = {
        1: "Luigi Circuit",      # Mushroom
        5: "Mario Circuit",      # Flower
        9: "Daisy Circuit",      # Star
        13: "Dry Dry Ruins",     # Special
        17: "GCN Peach Beach",   # Shell (row 2)
        32: "N64 Bowser's Castle",  # Lightning cup, last course
    }
    for number, name in expected.items():
        assert wii[number - 1] == name, f"course #{number} should be {name}"


def test_race_page_shows_course_numbers(client):
    # The wheel/override UI shows the on-screen number next to each course, but
    # the raw name must still be available to the JS for storage + played-map
    # matching. Verify both: numbered label in the override dropdown, and the
    # raw (unnumbered) name in the COURSES array fed to the wheel.
    _setup_players(client)
    _create_session(client, edition="mk8dx")
    page = client.get("/cup-session/1").get_data(as_text=True)
    assert "Mario Kart Stadium (1)" in page      # Mushroom race 1
    assert "GCN Yoshi Circuit (17)" in page       # Egg cup, the interleave anchor
    assert '"Mario Kart Stadium"' in page          # raw name still in JS COURSES
    assert '"Mario Kart Stadium (1)"' not in page  # number never in the raw array


def test_new_session_defaults_to_wii(client):
    _setup_players(client)
    _create_session(client)
    conn = get_connection()
    row = conn.execute("SELECT game_edition FROM cups WHERE id = 1").fetchone()
    conn.close()
    assert row["game_edition"] == "wii"


def test_mk8dx_session_stores_edition_and_uses_96_tracks(client):
    from maps import TRACK_SETS
    _setup_players(client)
    _create_session(client, edition="mk8dx")

    conn = get_connection()
    row = conn.execute("SELECT game_edition FROM cups WHERE id = 1").fetchone()
    conn.close()
    assert row["game_edition"] == "mk8dx"

    # The race page should surface the MK8DX track set, not the Wii one.
    # (Tracks with apostrophes are HTML-escaped in the page, so only assert on
    # distinctive apostrophe-free names; the 96-count is covered separately.)
    page = client.get("/cup-session/1").get_data(as_text=True)
    for track in ["Ninja Hideaway", "Sky-High Sundae", "Merry Mountain", "Mount Wario"]:
        assert track in page, f"missing MK8DX track on race page: {track}"
    assert "Luigi Circuit" not in page  # Wii-only track must not appear


def test_invalid_edition_falls_back_to_wii(client):
    _setup_players(client)
    _create_session(client, edition="not-a-real-edition")
    conn = get_connection()
    row = conn.execute("SELECT game_edition FROM cups WHERE id = 1").fetchone()
    conn.close()
    assert row["game_edition"] == "wii"


def test_spin_returns_mk8dx_track_for_mk8dx_session(client):
    from maps import TRACK_SETS
    _setup_players(client)
    _create_session(client, edition="mk8dx")
    resp = client.post("/cup-session/1/spin")
    data = json.loads(resp.get_data(as_text=True))
    assert data["map"] in TRACK_SETS["mk8dx"]
    assert TRACK_SETS["mk8dx"][data["index"]] == data["map"]


# =============================================================================
# Setup page (GET /cup-session/new)
# =============================================================================


def test_cup_session_new_page_loads(client):
    response = client.get("/cup-session/new")
    assert response.status_code == 200
    assert b"Start Cup" in response.data


def test_cup_session_new_shows_default_players(client):
    _setup_players(client)
    response = client.get("/cup-session/new")
    assert b"Alice" in response.data
    assert b"Bob" in response.data


def test_cup_session_new_only_checks_the_last_cups_players(client):
    create_player(client, "Alice")
    create_player(client, "Bob")
    # The last cup had Alice only, so Bob is left for the "Add a player" dropdown.
    create_cup(client, date="2026-03-15T20:00", player_id="1")
    response = client.get("/cup-session/new")
    data = response.data.decode()
    assert 'value="1" checked' in data
    assert 'value="2" checked' not in data


def test_cup_session_new_shows_player_lines(client):
    create_player(client, "Alice", has_line=True)
    # Set Alice's line to +5
    conn = get_connection()
    conn.execute("UPDATE players SET line = 5 WHERE id = 1")
    conn.commit()
    conn.close()
    response = client.get("/cup-session/new")
    assert b"Line: +5" in response.data


def test_cup_session_new_redirects_if_in_progress(client):
    _setup_players(client)
    _create_session(client, ["1", "2"])
    response = client.get("/cup-session/new", follow_redirects=False)
    assert response.status_code == 302
    assert "/cup-session/" in response.headers["Location"]


# =============================================================================
# Create session (POST /cup-session/new)
# =============================================================================


def test_create_session(client):
    _setup_players(client)
    response = _create_session(client, ["1", "2"])
    assert response.status_code == 302
    conn = get_connection()
    cup = conn.execute("SELECT status, voto_count FROM cups WHERE id = 1").fetchone()
    assert cup["status"] == "in_progress"
    assert cup["voto_count"] == 0
    conn.close()


def test_create_session_stores_cup_players(client):
    _setup_players(client)
    _create_session(client, ["1", "2", "3"])
    conn = get_connection()
    players = conn.execute(
        "SELECT player_id, half_veto_count FROM cup_players WHERE cup_id = 1 ORDER BY player_id"
    ).fetchall()
    conn.close()
    assert len(players) == 3
    assert all(p["half_veto_count"] == 0 for p in players)


def test_create_session_sets_date(client):
    _setup_players(client)
    _create_session(client, ["1", "2"])
    conn = get_connection()
    cup = conn.execute("SELECT date FROM cups WHERE id = 1").fetchone()
    conn.close()
    assert cup["date"] is not None


def test_create_session_no_players_rejected(client):
    response = client.post("/cup-session/new", data={}, follow_redirects=True)
    assert b"Select at least one player" in response.data


def test_create_session_blocked_by_existing(client):
    _setup_players(client)
    _create_session(client, ["1", "2"])
    response = _create_session(client, ["1", "2"])
    assert response.status_code == 302
    # Only one cup should exist
    conn = get_connection()
    count = conn.execute("SELECT COUNT(*) as cnt FROM cups").fetchone()["cnt"]
    conn.close()
    assert count == 1


def test_create_session_blocked_redirects_to_race_page(client):
    """Attempting to create a second session redirects to the existing one."""
    _setup_players(client)
    _create_session(client, ["1", "2"])
    response = client.post(
        "/cup-session/new",
        data={"player_ids[]": ["1", "2"]},
        follow_redirects=True,
    )
    # Ends up on the race page for the existing session
    assert b"Cup Session" in response.data
    assert b"Race 1 of 4" in response.data


def test_create_session_with_single_player(client):
    create_player(client, "Alice")
    response = _create_session(client, ["1"])
    assert response.status_code == 302
    conn = get_connection()
    players = conn.execute("SELECT * FROM cup_players WHERE cup_id = 1").fetchall()
    conn.close()
    assert len(players) == 1


# =============================================================================
# Race page (GET /cup-session/<id>)
# =============================================================================


def test_race_page_loads(client):
    _setup_players(client)
    _create_session(client, ["1", "2"])
    response = client.get("/cup-session/1")
    assert response.status_code == 200
    assert b"Race 1 of 4" in response.data


def test_race_page_shows_player_names(client):
    _setup_players(client)
    _create_session(client, ["1", "2"])
    response = client.get("/cup-session/1")
    assert b"Alice" in response.data
    assert b"Bob" in response.data


def test_race_page_shows_veto_status(client):
    _setup_players(client)
    _create_session(client, ["1", "2"])
    response = client.get("/cup-session/1")
    assert b"Votoes remaining" in response.data
    assert b"Half Vetoes" in response.data


def test_race_page_updates_after_race(client):
    _setup_players(client)
    _create_session(client, ["1", "2"])
    client.post("/cup-session/1/next-race", json={"map": "Coconut Mall"})
    response = client.get("/cup-session/1")
    assert b"Race 2 of 4" in response.data
    assert b"Coconut Mall" in response.data


def test_race_page_shows_completed_races(client):
    _setup_players(client)
    _create_session(client, ["1", "2"])
    client.post("/cup-session/1/next-race", json={"map": "Coconut Mall"})
    client.post("/cup-session/1/next-race", json={"map": "Rainbow Road"})
    response = client.get("/cup-session/1")
    data = response.data.decode()
    assert "Coconut Mall" in data
    assert "Rainbow Road" in data
    assert "Race 3 of 4" in data


def test_race_page_after_all_races_shows_enter_scores(client):
    _setup_players(client)
    _create_session(client, ["1", "2"])
    _play_four_races(client)
    response = client.get("/cup-session/1")
    assert b"Enter Scores" in response.data
    assert b"All races complete" in response.data


def test_race_page_404_for_completed_cup(client):
    _setup_players(client)
    _create_session(client, ["1", "2"])
    conn = get_connection()
    conn.execute("UPDATE cups SET status = 'completed' WHERE id = 1")
    conn.commit()
    conn.close()
    response = client.get("/cup-session/1")
    assert response.status_code == 404


def test_race_page_404_for_cancelled_cup(client):
    _setup_players(client)
    _create_session(client, ["1", "2"])
    client.post("/cup-session/1/cancel")
    response = client.get("/cup-session/1")
    assert response.status_code == 404


def test_race_page_404_for_nonexistent_cup(client):
    response = client.get("/cup-session/999")
    assert response.status_code == 404


# =============================================================================
# Spin (POST /cup-session/<id>/spin)
# =============================================================================


def test_spin_returns_valid_map(client):
    _setup_players(client)
    _create_session(client, ["1", "2"])
    response = client.post("/cup-session/1/spin")
    data = json.loads(response.data)
    assert "map" in data
    assert "index" in data
    from maps import COURSES
    assert data["map"] in COURSES


def test_spin_returns_correct_index(client):
    _setup_players(client)
    _create_session(client, ["1", "2"])
    response = client.post("/cup-session/1/spin")
    data = json.loads(response.data)
    from maps import COURSES
    assert COURSES[data["index"]] == data["map"]


def test_spin_excludes_played_maps(client):
    _setup_players(client)
    _create_session(client, ["1", "2"])
    client.post("/cup-session/1/next-race", json={"map": "Coconut Mall"})
    # Spin many times — Coconut Mall should never appear
    for _ in range(50):
        response = client.post("/cup-session/1/spin")
        data = json.loads(response.data)
        assert data["map"] != "Coconut Mall"


def test_spin_does_not_exclude_vetoed_maps(client):
    """Vetoed maps can still be spun — only played maps are excluded."""
    _setup_players(client)
    _create_session(client, ["1", "2"])
    # Use a voto (doesn't play the map, just skips it)
    client.post("/cup-session/1/voto")
    # Spin should still return any of the 32 maps since nothing is played
    seen = set()
    for _ in range(200):
        response = client.post("/cup-session/1/spin")
        data = json.loads(response.data)
        seen.add(data["map"])
    # Should have seen more than 28 unique maps (statistically certain)
    assert len(seen) > 28


def test_spin_after_all_races_rejected(client):
    _setup_players(client)
    _create_session(client, ["1", "2"])
    _play_four_races(client)
    response = client.post("/cup-session/1/spin")
    assert response.status_code == 400
    data = json.loads(response.data)
    assert "All races completed" in data["error"]


def test_spin_404_for_nonexistent_cup(client):
    response = client.post("/cup-session/999/spin")
    assert response.status_code == 404


def test_spin_404_for_completed_cup(client):
    _setup_players(client)
    _create_session(client, ["1", "2"])
    conn = get_connection()
    conn.execute("UPDATE cups SET status = 'completed' WHERE id = 1")
    conn.commit()
    conn.close()
    response = client.post("/cup-session/1/spin")
    assert response.status_code == 404


def test_spin_404_for_cancelled_cup(client):
    _setup_players(client)
    _create_session(client, ["1", "2"])
    client.post("/cup-session/1/cancel")
    response = client.post("/cup-session/1/spin")
    assert response.status_code == 404


# =============================================================================
# Half Veto (POST /cup-session/<id>/half-veto)
# =============================================================================


def test_half_veto_decrements(client):
    _setup_players(client)
    _create_session(client, ["1", "2"])
    response = client.post("/cup-session/1/half-veto", json={"player_id": 1})
    data = json.loads(response.data)
    assert "success" in data
    assert data["remaining"] == 2


def test_half_veto_returns_boolean_success(client):
    _setup_players(client)
    _create_session(client, ["1", "2"])
    response = client.post("/cup-session/1/half-veto", json={"player_id": 1})
    data = json.loads(response.data)
    assert isinstance(data["success"], bool)


def test_half_veto_persists_count(client):
    _setup_players(client)
    _create_session(client, ["1", "2"])
    client.post("/cup-session/1/half-veto", json={"player_id": 1})
    client.post("/cup-session/1/half-veto", json={"player_id": 1})
    conn = get_connection()
    cp = conn.execute(
        "SELECT half_veto_count FROM cup_players WHERE cup_id = 1 AND player_id = 1"
    ).fetchone()
    conn.close()
    assert cp["half_veto_count"] == 2


def test_half_veto_independent_per_player(client):
    _setup_players(client)
    _create_session(client, ["1", "2"])
    # Use all 3 vetoes for player 1
    for _ in range(3):
        client.post("/cup-session/1/half-veto", json={"player_id": 1})
    # Player 2 should still have all 3
    response = client.post("/cup-session/1/half-veto", json={"player_id": 2})
    data = json.loads(response.data)
    assert response.status_code == 200
    assert data["remaining"] == 2


def test_half_veto_limit(client):
    _setup_players(client)
    _create_session(client, ["1", "2"])
    for _ in range(3):
        client.post("/cup-session/1/half-veto", json={"player_id": 1})
    response = client.post("/cup-session/1/half-veto", json={"player_id": 1})
    assert response.status_code == 400
    data = json.loads(response.data)
    assert "No half vetoes remaining" in data["error"]


def test_half_veto_remaining_counts_down(client):
    _setup_players(client)
    _create_session(client, ["1", "2"])
    for expected_remaining in [2, 1, 0]:
        response = client.post("/cup-session/1/half-veto", json={"player_id": 1})
        data = json.loads(response.data)
        assert data["remaining"] == expected_remaining


def test_half_veto_non_player_override(client):
    """Half veto without player_id (non-player override) works and doesn't decrement anyone."""
    _setup_players(client)
    _create_session(client, ["1", "2"])
    response = client.post("/cup-session/1/half-veto", json={})
    data = json.loads(response.data)
    assert "success" in data
    assert data["remaining"] is None
    # No player counts should change
    conn = get_connection()
    counts = conn.execute(
        "SELECT half_veto_count FROM cup_players WHERE cup_id = 1"
    ).fetchall()
    conn.close()
    assert all(c["half_veto_count"] == 0 for c in counts)


def test_half_veto_player_not_in_cup(client):
    _setup_players(client)
    _create_session(client, ["1", "2"])
    # Player 3 (Carol) is not in this cup
    response = client.post("/cup-session/1/half-veto", json={"player_id": 3})
    assert response.status_code == 400
    data = json.loads(response.data)
    assert "Player not in this cup" in data["error"]


def test_half_veto_404_for_nonexistent_cup(client):
    response = client.post("/cup-session/999/half-veto", json={"player_id": 1})
    assert response.status_code == 404


def test_half_veto_404_for_completed_cup(client):
    _setup_players(client)
    _create_session(client, ["1", "2"])
    conn = get_connection()
    conn.execute("UPDATE cups SET status = 'completed' WHERE id = 1")
    conn.commit()
    conn.close()
    response = client.post("/cup-session/1/half-veto", json={"player_id": 1})
    assert response.status_code == 404


def test_half_veto_coin_flip_is_random(client):
    """Over many tries, the coin flip should produce both outcomes."""
    _setup_players(client)
    _create_session(client, ["1", "2", "3"])
    outcomes = set()
    # Use non-player override so we don't hit the 3-veto limit
    for _ in range(20):
        response = client.post("/cup-session/1/half-veto", json={})
        data = json.loads(response.data)
        outcomes.add(data["success"])
        if len(outcomes) == 2:
            break
    assert True in outcomes and False in outcomes


# =============================================================================
# Voto (POST /cup-session/<id>/voto)
# =============================================================================


def test_voto_decrements(client):
    _setup_players(client)
    _create_session(client, ["1", "2"])
    response = client.post("/cup-session/1/voto")
    data = json.loads(response.data)
    assert data["remaining"] == 3


def test_voto_remaining_counts_down(client):
    _setup_players(client)
    _create_session(client, ["1", "2"])
    for expected_remaining in [3, 2, 1, 0]:
        response = client.post("/cup-session/1/voto")
        data = json.loads(response.data)
        assert data["remaining"] == expected_remaining


def test_voto_limit(client):
    _setup_players(client)
    _create_session(client, ["1", "2"])
    for _ in range(4):
        client.post("/cup-session/1/voto")
    response = client.post("/cup-session/1/voto")
    assert response.status_code == 400
    data = json.loads(response.data)
    assert "No votoes remaining" in data["error"]


def test_voto_persists_count(client):
    _setup_players(client)
    _create_session(client, ["1", "2"])
    client.post("/cup-session/1/voto")
    client.post("/cup-session/1/voto")
    conn = get_connection()
    cup = conn.execute("SELECT voto_count FROM cups WHERE id = 1").fetchone()
    conn.close()
    assert cup["voto_count"] == 2


def test_voto_404_for_nonexistent_cup(client):
    response = client.post("/cup-session/999/voto")
    assert response.status_code == 404


def test_voto_404_for_cancelled_cup(client):
    _setup_players(client)
    _create_session(client, ["1", "2"])
    client.post("/cup-session/1/cancel")
    response = client.post("/cup-session/1/voto")
    assert response.status_code == 404


# =============================================================================
# Next Race (POST /cup-session/<id>/next-race)
# =============================================================================


def test_next_race_first(client):
    _setup_players(client)
    _create_session(client, ["1", "2"])
    response = client.post("/cup-session/1/next-race", json={"map": "Coconut Mall"})
    data = json.loads(response.data)
    assert data["race_number"] == 1
    assert data["complete"] is False


def test_next_race_increments(client):
    _setup_players(client)
    _create_session(client, ["1", "2"])
    maps = ["Coconut Mall", "Rainbow Road", "Moo Moo Meadows"]
    for i, m in enumerate(maps):
        response = client.post("/cup-session/1/next-race", json={"map": m})
        data = json.loads(response.data)
        assert data["race_number"] == i + 1


def test_next_race_fourth_signals_complete(client):
    _setup_players(client)
    _create_session(client, ["1", "2"])
    maps = ["Coconut Mall", "Rainbow Road", "Moo Moo Meadows", "Koopa Cape"]
    for m in maps:
        response = client.post("/cup-session/1/next-race", json={"map": m})
    data = json.loads(response.data)
    assert data["race_number"] == 4
    assert data["complete"] is True


def test_next_race_stores_in_db(client):
    _setup_players(client)
    _create_session(client, ["1", "2"])
    client.post("/cup-session/1/next-race", json={"map": "Coconut Mall"})
    conn = get_connection()
    race = conn.execute(
        "SELECT race_number, map FROM races WHERE cup_id = 1"
    ).fetchone()
    conn.close()
    assert race["race_number"] == 1
    assert race["map"] == "Coconut Mall"


def test_next_race_fifth_rejected(client):
    _setup_players(client)
    _create_session(client, ["1", "2"])
    _play_four_races(client)
    response = client.post("/cup-session/1/next-race", json={"map": "DK Summit"})
    assert response.status_code == 400
    data = json.loads(response.data)
    assert "All races completed" in data["error"]


def test_next_race_no_map_rejected(client):
    _setup_players(client)
    _create_session(client, ["1", "2"])
    response = client.post("/cup-session/1/next-race", json={})
    assert response.status_code == 400


def test_next_race_empty_body_rejected(client):
    _setup_players(client)
    _create_session(client, ["1", "2"])
    response = client.post(
        "/cup-session/1/next-race",
        content_type="application/json",
    )
    assert response.status_code == 400


def test_next_race_404_for_nonexistent_cup(client):
    response = client.post("/cup-session/999/next-race", json={"map": "Coconut Mall"})
    assert response.status_code == 404


def test_next_race_404_for_completed_cup(client):
    _setup_players(client)
    _create_session(client, ["1", "2"])
    conn = get_connection()
    conn.execute("UPDATE cups SET status = 'completed' WHERE id = 1")
    conn.commit()
    conn.close()
    response = client.post("/cup-session/1/next-race", json={"map": "Coconut Mall"})
    assert response.status_code == 404


def test_next_race_rejects_duplicate_map_name(client):
    """A course already played on this console can't be recorded again (#97),
    whether it comes from the manual override or a double-click."""
    _setup_players(client)
    _create_session(client, ["1", "2"])
    client.post("/cup-session/1/next-race", json={"map": "Coconut Mall"})
    response = client.post("/cup-session/1/next-race", json={"map": "Coconut Mall"})
    assert response.status_code == 400
    assert "already played" in json.loads(response.data)["error"]


# =============================================================================
# Complete page (GET /cup-session/<id>/complete)
# =============================================================================


def test_complete_page_loads(client):
    _setup_players(client)
    _create_session(client, ["1", "2"])
    _play_four_races(client)
    response = client.get("/cup-session/1/complete")
    assert response.status_code == 200
    assert b"Complete Cup" in response.data


def test_complete_page_shows_races(client):
    _setup_players(client)
    _create_session(client, ["1", "2"])
    maps = _play_four_races(client)
    response = client.get("/cup-session/1/complete")
    for m in maps:
        assert m.encode() in response.data


def test_complete_page_shows_players(client):
    _setup_players(client)
    _create_session(client, ["1", "2"])
    _play_four_races(client)
    response = client.get("/cup-session/1/complete")
    assert b"Alice" in response.data
    assert b"Bob" in response.data


def test_complete_page_404_for_nonexistent_cup(client):
    response = client.get("/cup-session/999/complete")
    assert response.status_code == 404


def test_complete_page_404_for_cancelled_cup(client):
    _setup_players(client)
    _create_session(client, ["1", "2"])
    client.post("/cup-session/1/cancel")
    response = client.get("/cup-session/1/complete")
    assert response.status_code == 404


def test_complete_page_accessible_for_in_progress(client):
    """Complete page is accessible even before 4 races (for edge cases)."""
    _setup_players(client)
    _create_session(client, ["1", "2"])
    response = client.get("/cup-session/1/complete")
    assert response.status_code == 200


# =============================================================================
# Submit cup (POST /cup-session/<id>/complete)
# =============================================================================


def test_submit_cup_creates_scores(client):
    _setup_players(client)
    _create_session(client, ["1", "2"])
    _play_four_races(client)
    _submit_scores(client)
    conn = get_connection()
    scores = conn.execute(
        "SELECT player_id, score FROM scores WHERE cup_id = 1 ORDER BY player_id"
    ).fetchall()
    conn.close()
    assert len(scores) == 2
    assert scores[0]["score"] == 100
    assert scores[1]["score"] == 80


def test_submit_cup_sets_completed(client):
    _setup_players(client)
    _create_session(client, ["1", "2"])
    _play_four_races(client)
    _submit_scores(client)
    conn = get_connection()
    cup = conn.execute("SELECT status FROM cups WHERE id = 1").fetchone()
    conn.close()
    assert cup["status"] == "completed"


def test_submit_cup_with_notes(client):
    _setup_players(client)
    _create_session(client, ["1", "2"])
    _play_four_races(client)
    response = _submit_scores(client, notes="Great game night")
    assert b"Great game night" in response.data


def test_submit_cup_with_date(client):
    _setup_players(client)
    _create_session(client, ["1", "2"])
    _play_four_races(client)
    client.post(
        "/cup-session/1/complete",
        data={
            "date": "2026-04-01T20:00",
            "notes": "",
            "tz_offset": "",
            "player_ids[]": ["1", "2"],
            "scores[]": ["100", "80"],
            "lines[]": ["0", "0"],
        },
        follow_redirects=True,
    )
    conn = get_connection()
    cup = conn.execute("SELECT date FROM cups WHERE id = 1").fetchone()
    conn.close()
    assert "2026-04-01" in cup["date"]


def test_submit_cup_with_date_and_timezone(client):
    _setup_players(client)
    _create_session(client, ["1", "2"])
    _play_four_races(client)
    client.post(
        "/cup-session/1/complete",
        data={
            "date": "2026-04-01T20:00",
            "notes": "",
            "tz_offset": "300",
            "player_ids[]": ["1", "2"],
            "scores[]": ["100", "80"],
            "lines[]": ["0", "0"],
        },
    )
    conn = get_connection()
    cup = conn.execute("SELECT date FROM cups WHERE id = 1").fetchone()
    conn.close()
    assert "2026-04-02 01:00" in cup["date"]


def test_submit_cup_with_line_adjustments(client):
    create_player(client, "Alice", has_line=True)
    create_player(client, "Bob", has_line=True)
    create_player(client, "Carol", has_line=True)
    _create_session(client, ["1", "2", "3"])
    _play_four_races(client)
    _submit_scores(
        client,
        player_ids=["1", "2", "3"],
        scores=["100", "80", "60"],
        lines=["0", "0", "0"],
    )
    conn = get_connection()
    alice = conn.execute("SELECT line FROM players WHERE id = 1").fetchone()
    bob = conn.execute("SELECT line FROM players WHERE id = 2").fetchone()
    carol = conn.execute("SELECT line FROM players WHERE id = 3").fetchone()
    conn.close()
    assert alice["line"] == -3  # 1st place
    assert bob["line"] == 0    # 2nd place
    assert carol["line"] == 3   # 3rd place


def test_submit_cup_line_adjustment_flash(client):
    create_player(client, "Alice", has_line=True)
    create_player(client, "Bob", has_line=True)
    create_player(client, "Carol", has_line=True)
    _create_session(client, ["1", "2", "3"])
    _play_four_races(client)
    response = _submit_scores(
        client,
        player_ids=["1", "2", "3"],
        scores=["100", "80", "60"],
        lines=["0", "0", "0"],
    )
    assert b"Lines adjusted" in response.data


def _cup_status_and_score_count(cup_id=1):
    conn = get_connection()
    status = conn.execute("SELECT status FROM cups WHERE id = ?", (cup_id,)).fetchone()["status"]
    n = conn.execute("SELECT COUNT(*) AS n FROM scores WHERE cup_id = ?", (cup_id,)).fetchone()["n"]
    conn.close()
    return status, n


def test_submit_cup_no_scores_rejected(client):
    _setup_players(client)
    _create_session(client, ["1", "2"])
    _play_four_races(client)
    response = _submit_scores(client, player_ids=["1", "2"], scores=["", ""])
    assert b"Enter a score for Alice and Bob." in response.data
    # Cup should still be in_progress
    assert _cup_status_and_score_count() == ("in_progress", 0)


def test_submit_cup_names_every_player_when_all_scores_blank(client):
    """Issue #73: the rejection says WHOSE score is missing, in form order."""
    _setup_players(client)
    _create_session(client, ["1", "2", "3"])
    _play_four_races(client)
    response = _submit_scores(client, player_ids=["3", "1", "2"], scores=["", "", ""])
    assert b"Enter a score for Carol, Alice and Bob." in response.data
    assert _cup_status_and_score_count() == ("in_progress", 0)


def test_submit_cup_names_only_the_player_whose_score_is_blank(client):
    """A partial submit used to be accepted silently, completing the cup
    without the third player. Now it names exactly the missing one and writes
    nothing — the other two scores are not kept either."""
    _setup_players(client)
    _create_session(client, ["1", "2", "3"])
    _play_four_races(client)
    response = _submit_scores(client, player_ids=["1", "2", "3"], scores=["100", "", "60"])
    page = response.get_data(as_text=True)
    assert "Enter a score for Bob." in page
    assert _cup_status_and_score_count() == ("in_progress", 0)


def test_submit_cup_with_every_score_completes(client):
    """Positive control for the missing-score guard."""
    _setup_players(client)
    _create_session(client, ["1", "2", "3"])
    _play_four_races(client)
    response = _submit_scores(client, player_ids=["1", "2", "3"], scores=["100", "80", "60"])
    assert b"Enter a score for" not in response.data
    assert _cup_status_and_score_count() == ("completed", 3)


def test_missing_scores_message_wording():
    from app import MISSING_SCORES_MSG_PREFIX, missing_scores_message

    assert missing_scores_message(["Alice"]) == "Enter a score for Alice."
    assert missing_scores_message(["Alice", "Bob"]) == "Enter a score for Alice and Bob."
    assert (
        missing_scores_message(["Alice", "Bob", "Carol"])
        == "Enter a score for Alice, Bob and Carol."
    )
    assert missing_scores_message(["Alice"]).startswith(MISSING_SCORES_MSG_PREFIX)


def test_complete_page_injects_the_missing_scores_prefix(client):
    """The client-side guard builds the server's own sentence from this prefix;
    retyping it in the template would let the two wordings drift."""
    _setup_players(client)
    _create_session(client, ["1", "2"])
    _play_four_races(client)
    page = client.get("/cup-session/1/complete").get_data(as_text=True)
    assert json.dumps("Enter a score for ") in page
    assert 'id="submit-warning"' in page


def test_submit_cup_tiebreaker_validation(client):
    _setup_players(client)
    _create_session(client, ["1", "2"])
    _play_four_races(client)
    response = _submit_scores(
        client,
        player_ids=["1", "2"],
        scores=["100", "80"],
        tiebreaker_ids=[1],  # No tie exists
    )
    assert b"share their score" in response.data


def test_submit_cup_with_valid_tiebreaker(client):
    _setup_players(client)
    _create_session(client, ["1", "2"])
    _play_four_races(client)
    _submit_scores(
        client,
        player_ids=["1", "2"],
        scores=["100", "100"],
        tiebreaker_ids=[1],
    )
    conn = get_connection()
    winner = conn.execute(
        "SELECT won_tiebreaker FROM scores WHERE cup_id = 1 AND player_id = 1"
    ).fetchone()
    conn.close()
    assert winner["won_tiebreaker"] == 1


def test_submit_cup_404_for_completed_cup(client):
    _setup_players(client)
    _create_session(client, ["1", "2"])
    _play_four_races(client)
    _submit_scores(client)
    # Try to submit again
    response = client.post(
        "/cup-session/1/complete",
        data={
            "notes": "",
            "tz_offset": "",
            "player_ids[]": ["1", "2"],
            "scores[]": ["200", "150"],
            "lines[]": ["0", "0"],
        },
    )
    assert response.status_code == 404


def test_submit_cup_edits_races(client):
    _setup_players(client)
    _create_session(client, ["1", "2"])
    _play_four_races(client)
    client.post(
        "/cup-session/1/complete",
        data={
            "race_1": "DK Summit",
            "race_2": "Daisy Circuit",
            "notes": "",
            "tz_offset": "",
            "player_ids[]": ["1", "2"],
            "scores[]": ["100", "80"],
            "lines[]": ["0", "0"],
        },
    )
    conn = get_connection()
    races = conn.execute(
        "SELECT race_number, map FROM races WHERE cup_id = 1 ORDER BY race_number"
    ).fetchall()
    conn.close()
    assert races[0]["map"] == "DK Summit"
    assert races[1]["map"] == "Daisy Circuit"
    # Races 3 and 4 should be unchanged
    assert races[2]["map"] == "Moo Moo Meadows"
    assert races[3]["map"] == "Koopa Cape"


def test_submit_cup_appears_in_cups_list(client):
    _setup_players(client)
    _create_session(client, ["1", "2"])
    _play_four_races(client)
    response = _submit_scores(client, notes="Cup from session")
    assert b"Cup from session" in response.data


# =============================================================================
# Cancel (POST /cup-session/<id>/cancel)
# =============================================================================


def test_cancel_cup(client):
    _setup_players(client)
    _create_session(client, ["1", "2"])
    response = client.post("/cup-session/1/cancel", follow_redirects=False)
    assert response.status_code == 302
    conn = get_connection()
    cup = conn.execute("SELECT status FROM cups WHERE id = 1").fetchone()
    assert cup["status"] == "cancelled"
    conn.close()


def test_cancel_redirects_to_index(client):
    _setup_players(client)
    _create_session(client, ["1", "2"])
    response = client.post("/cup-session/1/cancel", follow_redirects=False)
    assert response.headers["Location"].endswith("/")


def test_cancelled_cup_not_in_cups_list(client):
    _setup_players(client)
    _create_session(client, ["1", "2"])
    client.post("/cup-session/1/cancel")
    response = client.get("/cups")
    assert b"No cups yet" in response.data


def test_cancel_nonexistent_cup_is_noop(client):
    """Cancelling a nonexistent cup is a no-op — just redirects."""
    response = client.post("/cup-session/999/cancel", follow_redirects=False)
    assert response.status_code == 302


def test_cancel_already_completed_cup_is_noop(client):
    _setup_players(client)
    _create_session(client, ["1", "2"])
    _play_four_races(client)
    _submit_scores(client)
    client.post("/cup-session/1/cancel")
    # Status should still be completed
    conn = get_connection()
    cup = conn.execute("SELECT status FROM cups WHERE id = 1").fetchone()
    conn.close()
    assert cup["status"] == "completed"


def test_can_start_new_session_after_cancel(client):
    """After cancelling, the setup page loads (not redirected to old session)."""
    _setup_players(client)
    _create_session(client, ["1", "2"])
    client.post("/cup-session/1/cancel")
    # The setup page should load without redirecting (no in-progress cup)
    response = client.get("/cup-session/new")
    assert response.status_code == 200
    assert b"Start Cup" in response.data


# =============================================================================
# Index page integration
# =============================================================================


def test_index_shows_begin_new_cup(client):
    response = client.get("/")
    assert b"Begin New Cup" in response.data
    assert b"Continue Cup" not in response.data


def test_index_shows_continue_cup(client):
    _setup_players(client)
    _create_session(client, ["1", "2"])
    response = client.get("/")
    assert b"Continue Cup" in response.data
    assert b"Begin New Cup" not in response.data


def test_index_shows_begin_after_cancel(client):
    _setup_players(client)
    _create_session(client, ["1", "2"])
    client.post("/cup-session/1/cancel")
    response = client.get("/")
    assert b"Begin New Cup" in response.data
    assert b"Continue Cup" not in response.data


def test_index_shows_begin_after_complete(client):
    _setup_players(client)
    _create_session(client, ["1", "2"])
    _play_four_races(client)
    _submit_scores(client)
    response = client.get("/")
    assert b"Begin New Cup" in response.data
    assert b"Continue Cup" not in response.data


def test_in_progress_cup_hidden_from_cups_list(client):
    _setup_players(client)
    _create_session(client, ["1", "2"])
    response = client.get("/cups")
    assert b"No cups yet" in response.data


# =============================================================================
# Existing functionality unaffected
# =============================================================================


def test_manual_cup_creation_still_works(client):
    """The existing /cups POST (manual backdoor) still creates completed cups."""
    _setup_players(client)
    response = client.post(
        "/cups",
        data={
            "date": "2026-03-15T20:00",
            "notes": "manual cup",
            "tz_offset": "",
            "player_ids[]": ["1"],
            "scores[]": ["100"],
            "lines[]": ["0"],
        },
        follow_redirects=True,
    )
    assert b"manual cup" in response.data
    conn = get_connection()
    cup = conn.execute("SELECT status FROM cups WHERE id = 1").fetchone()
    conn.close()
    assert cup["status"] == "completed"


def test_session_and_manual_cups_coexist(client):
    """A completed session cup and a manual cup both show in the cups list."""
    _setup_players(client)
    # Manual cup
    client.post(
        "/cups",
        data={
            "date": "2026-03-15T20:00",
            "notes": "manual cup",
            "tz_offset": "",
            "player_ids[]": ["1"],
            "scores[]": ["100"],
            "lines[]": ["0"],
        },
    )
    # Session cup
    _create_session(client, ["1", "2"])
    _play_four_races(client, cup_id=2)
    _submit_scores(client, cup_id=2, notes="session cup")
    response = client.get("/cups")
    data = response.data.decode()
    assert "manual cup" in data
    assert "session cup" in data


# =============================================================================
# Lines are Wii-only; Switch (mk8dx) cups stay lineless
# =============================================================================


def _setup_line_players(client):
    create_player(client, "Alice", has_line=True)
    create_player(client, "Bob", has_line=True)
    create_player(client, "Carol", has_line=True)


def test_mk8dx_cup_stays_lineless(client):
    # A 3-player Switch cup must not create line_changes or adjust players.line,
    # even for players who have a line. And even a crafted submit carrying
    # non-zero lines[] (which the UI hides) must be zeroed server-side, so scores
    # store line=0 / line_score=score.
    _setup_line_players(client)
    _create_session(client, ["1", "2", "3"], edition="mk8dx")
    _submit_scores(
        client, cup_id=1, player_ids=["1", "2", "3"],
        scores=["100", "90", "80"], lines=["50", "30", "10"],  # hostile: non-zero lines
    )
    conn = get_connection()
    lc = conn.execute("SELECT COUNT(*) AS n FROM line_changes WHERE cup_id = 1").fetchone()["n"]
    player_lines = [r["line"] for r in conn.execute("SELECT line FROM players ORDER BY id").fetchall()]
    score_rows = conn.execute("SELECT score, line, line_score FROM scores WHERE cup_id = 1").fetchall()
    conn.close()
    assert lc == 0                       # no line-change records for Switch
    assert player_lines == [0, 0, 0]     # player line balances untouched
    for s in score_rows:
        assert s["line"] == 0 and s["line_score"] == s["score"]  # lines zeroed


def test_mk8dx_edit_ignores_submitted_lines(client):
    # Editing a completed Switch cup with a crafted non-zero lines[] (e.g. via the
    # add-player path) must also stay lineless — the server zeroes it.
    _setup_line_players(client)
    _create_session(client, ["1", "2", "3"], edition="mk8dx")
    _submit_scores(
        client, cup_id=1, player_ids=["1", "2", "3"],
        scores=["100", "90", "80"], lines=["0", "0", "0"],
    )
    client.post(
        "/cups/1/edit",
        data={
            "date": "2030-01-01T12:00",
            "notes": "",
            "tz_offset": "",
            "player_ids[]": ["1", "2", "3"],
            "scores[]": ["100", "90", "80"],
            "lines[]": ["50", "30", "10"],  # hostile: non-zero lines on a Switch cup
        },
        follow_redirects=True,
    )
    conn = get_connection()
    score_rows = conn.execute("SELECT score, line, line_score FROM scores WHERE cup_id = 1").fetchall()
    player_lines = [r["line"] for r in conn.execute("SELECT line FROM players ORDER BY id").fetchall()]
    conn.close()
    assert player_lines == [0, 0, 0]
    for s in score_rows:
        assert s["line"] == 0 and s["line_score"] == s["score"]


def test_wii_cup_still_applies_lines(client):
    # Contrast: the same 3-player cup on Wii DOES record line changes — the
    # edition gate must not over-reach and disable lines for Wii.
    _setup_line_players(client)
    _create_session(client, ["1", "2", "3"], edition="wii")
    _submit_scores(
        client, cup_id=1, player_ids=["1", "2", "3"],
        scores=["100", "90", "80"], lines=["0", "0", "0"],
    )
    conn = get_connection()
    lc = conn.execute("SELECT COUNT(*) AS n FROM line_changes WHERE cup_id = 1").fetchone()["n"]
    conn.close()
    assert lc == 3                       # one record per line player (1st/2nd/3rd)


def test_mk8dx_complete_page_hides_line_inputs(client):
    # The Switch complete page shows no line-entry UI even for has_line players.
    _setup_line_players(client)
    _create_session(client, ["1", "2", "3"], edition="mk8dx")
    page = client.get("/cup-session/1/complete").get_data(as_text=True)
    # Match the rendered input element, not the .line-input CSS rule in <style>.
    assert 'class="line-input"' not in page


def test_wii_complete_page_shows_line_inputs(client):
    # Contrast: the Wii complete page still shows line inputs for has_line players.
    _setup_line_players(client)
    _create_session(client, ["1", "2", "3"], edition="wii")
    page = client.get("/cup-session/1/complete").get_data(as_text=True)
    assert 'class="line-input"' in page


def test_two_sessions_same_minute_after_cancel(client, monkeypatch):
    # Issue #32: start a session, cancel it, and start another within the same
    # clock minute — must not collide on the cups.date UNIQUE constraint.
    import app as appmod
    from datetime import datetime, timedelta, timezone

    class _DT(datetime):
        _n = 0

        @classmethod
        def now(cls, tz=None):
            cls._n += 1
            # Distinct seconds within the same minute on each call.
            return datetime(2030, 1, 1, 12, 0, 0, tzinfo=timezone.utc) + timedelta(seconds=cls._n)

    monkeypatch.setattr(appmod, "datetime", _DT)
    _setup_players(client)
    _create_session(client, ["1", "2"])
    client.post("/cup-session/1/cancel", follow_redirects=True)
    _create_session(client, ["1", "2"])
    conn = get_connection()
    n = conn.execute("SELECT COUNT(*) AS n FROM cups").fetchone()["n"]
    conn.close()
    assert n == 2  # both cups created — no same-minute UNIQUE collision


# =============================================================================
# Stale veto forfeit — "use it or lose it" one-time check entering race 3
# =============================================================================


def _record_race(client, cup_id, map_name):
    return client.post(f"/cup-session/{cup_id}/next-race", json={"map": map_name})


def test_stale_veto_forfeit_applies_entering_race_3(client):
    # A player holding all 3 half-vetoes when entering race 3 forfeits one.
    _setup_players(client)
    _create_session(client, ["1", "2"])
    _record_race(client, 1, "Coconut Mall")  # race 1 recorded — no check yet
    conn = get_connection()
    before = [r["half_veto_count"] for r in conn.execute(
        "SELECT half_veto_count FROM cup_players WHERE cup_id = 1 ORDER BY player_id")]
    conn.close()
    assert before == [0, 0]

    _record_race(client, 1, "Rainbow Road")  # race 2 recorded → entering race 3 → forfeit fires
    conn = get_connection()
    after = [r["half_veto_count"] for r in conn.execute(
        "SELECT half_veto_count FROM cup_players WHERE cup_id = 1 ORDER BY player_id")]
    conn.close()
    assert after == [1, 1]  # each used none → forfeited one (2 half-vetoes left)


def test_stale_veto_forfeit_skips_players_who_used_vetoes(client):
    # A player who already used a half-veto is not forfeited.
    _setup_players(client)
    _create_session(client, ["1", "2"])
    client.post("/cup-session/1/half-veto", json={"player_id": 1})  # player 1 uses two
    client.post("/cup-session/1/half-veto", json={"player_id": 1})
    _record_race(client, 1, "Coconut Mall")
    _record_race(client, 1, "Rainbow Road")  # entering race 3
    conn = get_connection()
    counts = {r["player_id"]: r["half_veto_count"] for r in conn.execute(
        "SELECT player_id, half_veto_count FROM cup_players WHERE cup_id = 1")}
    conn.close()
    assert counts[1] == 2  # already used some → untouched by the forfeit
    assert counts[2] == 1  # used none → forfeited one


def test_stale_veto_forfeit_fires_only_once(client):
    # The check is one-time (entering race 3); playing races 3 and 4 doesn't
    # forfeit again.
    _setup_players(client)
    _create_session(client, ["1", "2"])
    for m in ["Coconut Mall", "Rainbow Road", "Moo Moo Meadows", "Koopa Cape"]:  # all four races
        _record_race(client, 1, m)
    conn = get_connection()
    counts = [r["half_veto_count"] for r in conn.execute(
        "SELECT half_veto_count FROM cup_players WHERE cup_id = 1 ORDER BY player_id")]
    conn.close()
    assert counts == [1, 1]  # exactly one forfeited each, not more


def test_stale_veto_forfeit_flashes_on_race_page(client):
    _setup_players(client)
    _create_session(client, ["1", "2"])
    _record_race(client, 1, "Coconut Mall")
    _record_race(client, 1, "Rainbow Road")  # triggers forfeit + flash
    page = client.get("/cup-session/1").get_data(as_text=True)
    assert "Stale veto forfeit" in page


def _override_options(html):
    """The course names the race page's manual-override dropdown offers."""
    select = re.search(r'<select id="manual-override"[^>]*>(.*?)</select>', html, re.S).group(1)
    return [
        html_lib.unescape(re.sub(r" \(\d+\)$", "", name.strip()))
        for name in re.findall(r'<option value="\d+">(.*?)</option>', select, re.S)
    ]


def test_manual_override_omits_courses_already_played(client):
    """The override offers only what next-race accepts (#97)."""
    _setup_players(client)
    _create_session(client, ["1", "2"])
    before = _override_options(client.get("/cup-session/1").data.decode())
    assert before == courses_for("wii")

    client.post("/cup-session/1/next-race", json={"map": "Coconut Mall"})

    after = _override_options(client.get("/cup-session/1").data.decode())
    assert "Coconut Mall" not in after
    assert len(after) == len(before) - 1


def test_manual_override_keeps_a_shared_name_on_the_other_console(client, monkeypatch):
    """Per console: Wii Rainbow Road played in block 1 leaves MK8DX Rainbow Road on offer."""
    import app as appmod

    monkeypatch.setattr(appmod, "flip_first_console", lambda: "wii")
    _setup_players(client)
    _create_session(client, ["1", "2"], edition="mixed")
    for course in ["Rainbow Road", "Coconut Mall"]:
        client.post("/cup-session/1/next-race", json={"map": course})

    options = _override_options(client.get("/cup-session/1").data.decode())
    assert "Rainbow Road" in options

    client.post("/cup-session/1/next-race", json={"map": "Rainbow Road"})
    options = _override_options(client.get("/cup-session/1").data.decode())
    assert "Rainbow Road" not in options

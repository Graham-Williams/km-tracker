"""Regression tests for write doors that skipped the cup-state guards.

Each test hand-crafts the request a break-staging sweep used, and checks that
the app rejects it cleanly (flash + redirect, or a 4xx) without persisting
anything.
"""

import re
from db import get_connection
from helpers import create_cup_with_scores, create_player


IN_PROGRESS_FLASH = b"in progress"


def _score_row(score_id):
    conn = get_connection()
    row = conn.execute(
        "SELECT score, line_score, won_tiebreaker FROM scores WHERE id = ?", (score_id,)
    ).fetchone()
    conn.close()
    return None if row is None else tuple(row)


def _score_count(cup_id):
    conn = get_connection()
    n = conn.execute(
        "SELECT COUNT(*) AS n FROM scores WHERE cup_id = ?", (cup_id,)
    ).fetchone()["n"]
    conn.close()
    return n


def _setup_completed_cup(client):
    create_player(client, "Alice")
    create_player(client, "Bob")
    # A tie broken by Bob, so a silent edit would visibly clear won_tiebreaker.
    create_cup_with_scores(
        client, "2026-03-15T20:00", [(1, 50), (2, 50)], tiebreaker_ids=[2]
    )
    conn = get_connection()
    score_id = conn.execute(
        "SELECT id FROM scores WHERE cup_id = 1 AND player_id = 2"
    ).fetchone()["id"]
    status = conn.execute("SELECT status FROM cups WHERE id = 1").fetchone()["status"]
    conn.close()
    assert status == "completed"
    return score_id


# --- #63: raw score edit/delete on a finalized cup --------------------------


def test_edit_score_on_completed_cup_is_rejected(client):
    score_id = _setup_completed_cup(client)
    before = _score_row(score_id)

    resp = client.post(
        f"/scores/{score_id}/edit", data={"score": "99999"}, follow_redirects=True
    )

    assert resp.status_code == 200
    assert IN_PROGRESS_FLASH in resp.data
    assert _score_row(score_id) == before


def test_delete_score_on_completed_cup_is_rejected(client):
    score_id = _setup_completed_cup(client)

    resp = client.post(f"/scores/{score_id}/delete", follow_redirects=True)

    assert resp.status_code == 200
    assert IN_PROGRESS_FLASH in resp.data
    assert _score_row(score_id) is not None
    assert _score_count(1) == 2


def test_edit_and_delete_score_on_in_progress_cup_still_work(client):
    create_player(client, "Alice")
    create_player(client, "Bob")
    client.post("/cup-session/new", data={"player_ids[]": ["1", "2"]})
    client.post("/scores", data={"cup_id": "1", "player_id": "1", "score": "8"})
    conn = get_connection()
    score_id = conn.execute("SELECT id FROM scores WHERE cup_id = 1").fetchone()["id"]
    conn.close()

    client.post(f"/scores/{score_id}/edit", data={"score": "12"})
    assert _score_row(score_id)[0] == 12

    client.post(f"/scores/{score_id}/delete")
    assert _score_row(score_id) is None


# --- #120: /cups/<id>/edit on a live cup ------------------------------------


def _cup_state(cup_id):
    conn = get_connection()
    cup = tuple(
        conn.execute(
            "SELECT date, notes, status FROM cups WHERE id = ?", (cup_id,)
        ).fetchone()
    )
    scores = conn.execute(
        "SELECT COUNT(*) AS n FROM scores WHERE cup_id = ?", (cup_id,)
    ).fetchone()["n"]
    conn.close()
    return cup, scores


def test_edit_cup_rejects_scores_on_in_progress_cup(client):
    create_player(client, "Alice")
    create_player(client, "Bob")
    client.post("/cup-session/new", data={"player_ids[]": ["1", "2"]})
    before = _cup_state(1)

    resp = client.post(
        "/cups/1/edit",
        data={
            "date": "2026-03-15T20:00",
            "notes": "sneaky",
            "tz_offset": "",
            "player_ids[]": ["1", "2"],
            "scores[]": ["50", "40"],
            "lines[]": ["0", "0"],
        },
        follow_redirects=True,
    )

    assert resp.status_code == 200
    assert IN_PROGRESS_FLASH in resp.data
    assert _cup_state(1) == before
    assert before[1] == 0


# --- #71: a soft-deleted in-progress cup -------------------------------------


def _start_live_cup(client):
    create_player(client, "Alice")
    create_player(client, "Bob")
    client.post("/cup-session/new", data={"player_ids[]": ["1", "2"]})
    return 1


def _soft_delete_directly(cup_id):
    """The state the old delete route left behind: deleted but still live.
    (The date moves back so a cup started in the same second doesn't collide
    on cups.date UNIQUE.)"""
    conn = get_connection()
    conn.execute(
        "UPDATE cups SET deleted_at = '2026-03-15 20:00:00', date = '2026-03-15 19:00:00' "
        "WHERE id = ?",
        (cup_id,),
    )
    conn.commit()
    conn.close()


def test_delete_in_progress_cup_is_refused(client):
    cup_id = _start_live_cup(client)

    resp = client.post(f"/cups/{cup_id}/delete", follow_redirects=True)

    assert resp.status_code == 200
    assert IN_PROGRESS_FLASH in resp.data
    conn = get_connection()
    row = conn.execute(
        "SELECT status, deleted_at FROM cups WHERE id = ?", (cup_id,)
    ).fetchone()
    conn.close()
    assert row["status"] == "in_progress"
    assert row["deleted_at"] is None


def test_soft_deleted_in_progress_cup_cannot_be_played(client):
    cup_id = _start_live_cup(client)
    _soft_delete_directly(cup_id)

    assert client.get(f"/cup-session/{cup_id}").status_code == 404
    assert client.post(f"/cup-session/{cup_id}/spin").status_code == 404
    assert client.post(f"/cup-session/{cup_id}/voto").status_code == 404
    assert (
        client.post(f"/cup-session/{cup_id}/half-veto", json={"player_id": 1}).status_code
        == 404
    )
    assert (
        client.post(f"/cup-session/{cup_id}/next-race", json={"map": "Coconut Mall"}).status_code
        == 404
    )
    assert client.get(f"/cup-session/{cup_id}/complete").status_code == 404
    resp = client.post(
        f"/cup-session/{cup_id}/complete",
        data={
            "player_ids[]": ["1", "2"],
            "scores[]": ["50", "40"],
            "lines[]": ["0", "0"],
        },
    )
    assert resp.status_code == 404

    conn = get_connection()
    races = conn.execute(
        "SELECT COUNT(*) AS n FROM races WHERE cup_id = ?", (cup_id,)
    ).fetchone()["n"]
    row = conn.execute(
        "SELECT status, voto_count FROM cups WHERE id = ?", (cup_id,)
    ).fetchone()
    vetoes = conn.execute(
        "SELECT SUM(half_veto_count) AS n FROM cup_players WHERE cup_id = ?", (cup_id,)
    ).fetchone()["n"]
    conn.close()
    assert races == 0
    assert row["status"] == "in_progress"
    assert row["voto_count"] == 0
    assert vetoes == 0
    assert _score_count(cup_id) == 0


def test_soft_deleted_in_progress_cup_does_not_wedge_the_slot(client):
    cup_id = _start_live_cup(client)
    _soft_delete_directly(cup_id)

    # The new-session page renders instead of redirecting into the hidden cup.
    assert client.get("/cup-session/new").status_code == 200
    resp = client.post("/cup-session/new", data={"player_ids[]": ["1", "2"]})
    assert resp.status_code == 302
    new_id = int(re.search(r"/cup-session/(\d+)", resp.headers["Location"]).group(1))
    assert new_id != cup_id
    assert client.get(f"/cup-session/{new_id}").status_code == 200


# --- #79: crafted lines[] for a has_line=0 player ----------------------------


def _scores_by_player(cup_id):
    conn = get_connection()
    rows = conn.execute(
        "SELECT player_id, score, line, line_score FROM scores WHERE cup_id = ?",
        (cup_id,),
    ).fetchall()
    conn.close()
    return {r["player_id"]: (r["score"], r["line"], r["line_score"]) for r in rows}


def _cup_form(lines, scores=("10", "20")):
    return {
        "date": "2026-03-15T20:00",
        "notes": "",
        "tz_offset": "",
        "player_ids[]": ["1", "2"],
        "scores[]": list(scores),
        "lines[]": list(lines),
    }


def _lineless_and_lined_players(client):
    create_player(client, "Toad")  # has_line = 0
    create_player(client, "Mario", has_line=True)


def test_create_cup_ignores_a_line_for_a_lineless_player(client):
    _lineless_and_lined_players(client)

    client.post("/cups", data=_cup_form(["777", "5"]))

    rows = _scores_by_player(1)
    assert rows[1] == (10, 0, 10)
    assert rows[2] == (20, 5, 25)  # a has_line player keeps the submitted line


def test_edit_cup_ignores_a_line_for_a_lineless_player(client):
    _lineless_and_lined_players(client)
    client.post("/cups", data=_cup_form(["0", "5"]))

    client.post("/cups/1/edit", data=_cup_form(["777", "5"], scores=("11", "20")))

    rows = _scores_by_player(1)
    assert rows[1] == (11, 0, 11)
    assert rows[2] == (20, 5, 25)


def test_session_completion_ignores_a_line_for_a_lineless_player(client):
    _lineless_and_lined_players(client)
    client.post("/cup-session/new", data={"player_ids[]": ["1", "2"]})

    client.post("/cup-session/1/complete", data=_cup_form(["777", "5"]))

    rows = _scores_by_player(1)
    assert rows[1] == (10, 0, 10)
    assert rows[2] == (20, 5, 25)


# --- #91: negative totals and block scores ------------------------------------

NEGATIVE_FLASH = b"negative"


def _cup_count():
    conn = get_connection()
    n = conn.execute("SELECT COUNT(*) AS n FROM cups").fetchone()["n"]
    conn.close()
    return n


def test_create_cup_rejects_a_negative_total(client):
    create_player(client, "Alice")
    create_player(client, "Bob")

    resp = client.post(
        "/cups", data=_cup_form(["0", "0"], scores=("-50", "20")), follow_redirects=True
    )

    assert NEGATIVE_FLASH in resp.data
    assert _cup_count() == 0


def test_edit_cup_rejects_a_negative_total(client):
    create_player(client, "Alice")
    create_player(client, "Bob")
    client.post("/cups", data=_cup_form(["0", "0"]))

    resp = client.post(
        "/cups/1/edit", data=_cup_form(["0", "0"], scores=("-1", "20")), follow_redirects=True
    )

    assert NEGATIVE_FLASH in resp.data
    assert {pid: row[0] for pid, row in _scores_by_player(1).items()} == {1: 10, 2: 20}


def test_session_completion_rejects_a_negative_total(client):
    create_player(client, "Alice")
    create_player(client, "Bob")
    client.post("/cup-session/new", data={"player_ids[]": ["1", "2"]})

    resp = client.post(
        "/cup-session/1/complete",
        data=_cup_form(["0", "0"], scores=("-5", "20")),
        follow_redirects=True,
    )

    assert NEGATIVE_FLASH in resp.data
    assert _cup_state(1)[0][2] == "in_progress"
    assert _score_count(1) == 0


def test_mixed_completion_rejects_a_negative_block_score(client):
    create_player(client, "Alice")
    create_player(client, "Bob")
    client.post(
        "/cup-session/new", data={"player_ids[]": ["1", "2"], "game_edition": "mixed"}
    )

    resp = client.post(
        "/cup-session/1/complete",
        data={
            "player_ids[]": ["1", "2"],
            "scores[]": ["", ""],
            "lines[]": ["0", "0"],
            "block1_scores[]": ["-10", "30"],
            "block2_scores[]": ["70", "40"],
        },
        follow_redirects=True,
    )

    assert NEGATIVE_FLASH in resp.data
    assert _cup_state(1)[0][2] == "in_progress"
    assert _score_count(1) == 0


def test_zero_is_still_a_valid_score(client):
    create_player(client, "Alice")
    create_player(client, "Bob")

    client.post("/cups", data=_cup_form(["0", "0"], scores=("0", "20")))

    assert _scores_by_player(1)[1][0] == 0


# --- /cups/<id>/edit only edits a completed cup --------------------------------


def _cancelled_cup(client):
    create_player(client, "Alice")
    create_player(client, "Bob")
    client.post("/cup-session/new", data={"player_ids[]": ["1", "2"]})
    client.post("/cup-session/1/cancel")
    assert _cup_state(1)[0][2] == "cancelled"
    return 1


def test_edit_page_404s_for_a_cancelled_cup(client):
    cup_id = _cancelled_cup(client)
    assert client.get(f"/cups/{cup_id}/edit").status_code == 404


def test_edit_cup_writes_nothing_to_a_cancelled_cup(client):
    cup_id = _cancelled_cup(client)
    before = _cup_state(cup_id)

    resp = client.post(f"/cups/{cup_id}/edit", data=_cup_form(["0", "0"], scores=("50", "40")))

    assert resp.status_code == 404
    assert _cup_state(cup_id) == before
    assert before[1] == 0  # still no scores: #129's invariant holds

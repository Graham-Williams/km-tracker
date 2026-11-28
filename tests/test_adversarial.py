"""Regression tests for write doors that skipped the cup-state guards.

Each test hand-crafts the request a break-staging sweep used, and checks that
the app rejects it cleanly (flash + redirect, or a 4xx) without persisting
anything.
"""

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

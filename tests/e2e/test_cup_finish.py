"""End-to-end: the guided cup finish (photo → one screen per player → review).

The Claude API is never called. For the flow tests app.extract_standings is
monkeypatched (the e2e server runs in this process), so everything around it is
real: the read log, the likely characters, the saved matches.
"""

import base64
import json
import re

import pytest
from playwright.sync_api import expect

import app as app_module
from db import get_connection
from extraction import ExtractionError, Standings, StandingsRow
from helpers import seed_match
from maps import courses_for
from tests.e2e.finish import save_cup, type_scores
from tests.e2e.test_photo_attach import TINY_PNG, requires_in_process_server

pytestmark = requires_in_process_server

SHOT = {"name": "standings.png", "mimeType": "image/png", "buffer": TINY_PNG}
OTHER_PNG = base64.b64decode(  # 1x1, another colour
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)
PHONE = {"width": 393, "height": 852}


# --- Set-up -------------------------------------------------------------------


def _cup(db, players, edition="wii", first=None, races=4):
    """A live cup with its races played. players: names, or dicts with name,
    wii / switch (tonight's character there) and line. Returns the cup id."""
    conn = get_connection(db)
    ids = []
    for p in players:
        p = p if isinstance(p, dict) else {"name": p}
        ids.append((conn.execute(
            "INSERT INTO players (name, line, has_line) VALUES (?, ?, ?)",
            (p["name"], p.get("line", 0), int("line" in p)),
        ).lastrowid, p))
    cup_id = conn.execute(
        "INSERT INTO cups (date, status, game_edition, first_edition) "
        "VALUES ('2026-09-01 20:00:00', 'in_progress', ?, ?)", (edition, first),
    ).lastrowid
    for player_id, _ in ids:
        conn.execute("INSERT INTO cup_players (cup_id, player_id) VALUES (?, ?)", (cup_id, player_id))
    second = {"wii": "mk8dx", "mk8dx": "wii"}.get(first)
    for n in range(1, races + 1):
        console = (first if n <= 2 else second) if edition == "mixed" else edition
        conn.execute("INSERT INTO races (cup_id, race_number, map) VALUES (?, ?, ?)",
                     (cup_id, n, courses_for(console)[n]))
    conn.commit()
    conn.close()
    for player_id, p in ids:
        for console, key in (("wii", "wii"), ("mk8dx", "switch")):
            if p.get(key):
                seed_match(player_id, p[key], console)
    return cup_id


@pytest.fixture
def screens(monkeypatch):
    """Turn photo reading on. screens[edition] = rows or an exception;
    a row is (character, points, highlighted)."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "e2e-fake-key")
    shown = {}

    def fake(image_b64, media_type, edition=None, meta=None):
        rows = shown[edition]
        if isinstance(rows, Exception):
            raise rows
        return Standings(rows=[
            StandingsRow(position=i, character=c, points=p, is_highlighted=h)
            for i, (c, p, h) in enumerate(rows, start=1)
        ])

    monkeypatch.setattr(app_module, "extract_standings", fake)
    return shown


def _open(page, base_url, cup_id, viewport=PHONE):
    page.set_viewport_size(viewport)
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto(f"{base_url}/cup-session/{cup_id}/complete")
    return errors


def _snap(page):
    page.set_input_files("#photo-pick", SHOT)


def _title(page, text):
    expect(page.locator(".finish-step:not([hidden]) .finish-title").first).to_have_text(text)


def _row(page, character, console=0):
    return page.locator(f'[data-console="{console}"] .finish-pick', has_text=character)


def _picked(page, console=0):
    """The character selected on this player's screen, or None."""
    row = page.locator(f'[data-console="{console}"] .finish-pick[aria-pressed="true"] .who')
    return row.text_content() if row.count() else None


def _why(page, console=0):
    return page.locator(f'[data-console="{console}"] [data-why]').text_content()


def _next(page):
    page.click("#player-next")


def _results(page):
    """[(place, name, total)] as listed on the review step."""
    return page.evaluate("""() => [...document.querySelectorAll('.finish-result')].map(b => [
        b.querySelector('.place').textContent, b.querySelector('.name').firstChild.textContent,
        b.querySelector('.total').textContent])""")


def _query(db, sql, *args):
    conn = get_connection(db)
    rows = [dict(r) for r in conn.execute(sql, args)]
    conn.close()
    return rows


def _scores(db, cup_id):
    return {r["name"]: r for r in _query(
        db, "SELECT p.name, s.* FROM scores s JOIN players p ON p.id = s.player_id "
            "WHERE s.cup_id = ?", cup_id)}


def _matches(db, cup_id):
    return [(r["name"], r["character"], r["block"], r["changed"]) for r in _query(
        db, "SELECT p.name, m.* FROM photo_matches m JOIN players p ON p.id = m.player_id "
            "WHERE m.cup_id = ? ORDER BY m.id", cup_id)]


@pytest.fixture
def db(_server):
    return _server["db_path"]


TRIO = [
    {"name": "Alice", "wii": "Funky Kong"},
    {"name": "Bob", "wii": "Toad", "line": 5},
    {"name": "Carol", "wii": "Daisy", "line": 12},
]
WII_SCREEN = [
    ("Funky Kong", 54, True), ("Toad", 49, True), ("Daisy", 36, True),
    ("Mario", 31, False), ("Yoshi", 28, False), ("Luigi", 25, False),
]


# --- The guess rule -----------------------------------------------------------
#
# guessRows() is pure, so its rules are pinned directly: rows are written
# "Name*" when highlighted; a player is their likely character, or
# ("taken", row) once settled.


GUESS_CASES = {
    "one row each": (
        ["Toad*", "Yoshi*", "Mario"], ["Toad", "Yoshi"],
        [(0, True, "likely_character"), (1, True, "likely_character")]),
    "case and spaces don't matter": (
        ["  funky KONG*", "Yoshi*"], ["Funky Kong", "Yoshi"],
        [(0, True, "likely_character"), (1, True, "likely_character")]),
    "a highlighted row beats a CPU look-alike, but isn't certain": (
        ["Toad", "Toad*", "Yoshi*"], ["Toad", "Yoshi"],
        [(1, False, "likely_character"), (2, True, "likely_character")]),
    "a CPU row alone is no match when humans are highlighted": (
        ["Toad", "Mario*", "Wario*"], ["Toad", None],
        [(None, False, "not_on_screen"), (None, False, "no_recent_character")]),
    "two look-alikes are never a gamble": (
        ["Yoshi", "Yoshi", "Mario"], ["Yoshi", None],
        [(None, False, "look_alike_rows"), (None, False, "no_recent_character")]),
    "one look-alike left once the other is taken": (
        ["Yoshi", "Yoshi", "Mario"], [("taken", 0), "Yoshi"],
        [None, (1, False, "likely_character")]),
    "two players expecting the same character": (
        ["Yoshi", "Mario"], ["Yoshi", "Yoshi"],
        [(None, False, "shared_character"), (None, False, "shared_character")]),
    "the second of them once the first is settled elsewhere": (
        ["Yoshi", "Mario"], [("taken", 1), "Yoshi"],
        [None, (0, True, "likely_character")]),
    "their row is taken by someone else": (
        ["Toad", "Mario"], [("taken", 0), "Toad"],
        [None, (None, False, "not_on_screen")]),
    "last one left": (
        ["Toad*", "Yoshi*", "Mii*", "Mario"], ["Toad", "Yoshi", None],
        [(0, True, "likely_character"), (1, True, "likely_character"), (2, False, "last_one_left")]),
    "not last one left when a human row is missing": (
        ["Toad*", "Mii*", "Mario"], ["Toad", None, None],
        [(0, True, "likely_character"), (None, False, "no_recent_character"),
         (None, False, "no_recent_character")]),
    "not last one left with fewer players than human rows": (
        ["Toad*", "Mii*", "Mario*"], ["Toad", None],
        [(0, True, "likely_character"), (None, False, "no_recent_character")]),
    "a typed player leaves the count unsure": (
        ["Toad*", "Mii*"], [("taken", None), None],
        [None, (None, False, "no_recent_character")]),
    "never by elimination on Switch": (
        ["Toad", "Mii"], ["Toad", None],
        [(0, True, "likely_character"), (None, False, "no_recent_character")]),
}


@pytest.mark.parametrize("name", GUESS_CASES)
def test_guess_rule(page, base_url, name):
    rows, players, expected = GUESS_CASES[name]
    page.goto(f"{base_url}/")
    page.add_script_tag(url="/static/js/cup_finish.js")
    got = page.evaluate("([rows, players]) => CupFinish.guessRows(rows, players)", [
        [{"character": r.rstrip("*"), "is_highlighted": r.endswith("*")} for r in rows],
        [{"settled": True, "row": p[1], "likely": "Toad"} if isinstance(p, tuple)
         else {"settled": False, "row": None, "likely": p} for p in players],
    ])
    assert [g and (g["row"], g["sure"], g["reason"]) for g in got] == expected


@pytest.mark.parametrize("totals, winners, expected", [
    ([50, 60, 40], [], ["B 1st", "A 2nd", "C 3rd"]),
    ([60, 60, 40], [], ["A T-2nd", "B T-2nd", "C 3rd"]),
    ([60, 60, 40], ["B"], ["B 1st", "A 2nd", "C 3rd"]),
    ([60, 60, 60], ["C"], ["C 1st", "A T-3rd", "B T-3rd"]),
    ([60, 60, 50, 50], ["B", "C"], ["B 1st", "A 2nd", "C 3rd", "D 4th"]),
])
def test_places(page, base_url, totals, winners, expected):
    page.goto(f"{base_url}/")
    page.add_script_tag(url="/static/js/cup_finish.js")
    entries = [{"id": "ABCD"[i], "total": t} for i, t in enumerate(totals)]
    got = page.evaluate("([e, w]) => CupFinish.placesFor(e, w)", [entries, winners])
    assert [f"{g['id']} {g['place']}" for g in got] == expected


# --- The whole flow -----------------------------------------------------------


def test_photo_to_saved_cup(page, base_url, db, screens):
    screens["wii"] = WII_SCREEN
    cup_id = _cup(db, TRIO)
    errors = _open(page, base_url, cup_id)

    # Straight to a giant photo button; none of the old form in sight.
    _title(page, "That’s the cup!")
    snap = page.locator("#photo-take-btn").bounding_box()
    assert snap["width"] > 340 and snap["height"] > 300
    assert page.locator(".score-row").first.is_hidden()
    expect(page.locator("#photo-skip-btn")).to_be_visible()

    _snap(page)
    _title(page, "Alice")
    assert page.locator("#player-count").text_content() == "Player 1 of 3"
    assert (_picked(page), _why(page)) == ("Funky Kong", "Matched from the photo.")
    expect(page.locator("#finish-score-0")).to_have_value("54")
    # No line for Alice, so no line control and no second total.
    assert page.locator("#finish-line").count() == 0
    assert page.locator("#player-total-card").is_hidden()
    assert page.locator("#player-next").text_content() == "Next: Bob"
    _next(page)

    _title(page, "Bob")
    assert page.evaluate("document.activeElement.id") == "player-name"
    assert _picked(page) == "Toad"
    expect(page.locator("#player-total")).to_have_text("54")
    page.click('[aria-label="Raise the line"]')
    expect(page.locator("#player-total")).to_have_text("55")
    page.click('[aria-label="Lower the line"]')
    _next(page)

    _title(page, "Carol")
    assert page.locator("#player-next").text_content() == "Review the cup"
    page.fill("#finish-line", "-3")  # typeable, negatives too
    expect(page.locator("#player-total")).to_have_text("33")
    page.fill("#finish-line", "12")
    _next(page)

    _title(page, "Look right?")
    assert _results(page) == [["T-2nd", "Alice", "54"], ["T-2nd", "Bob", "54"], ["3rd", "Carol", "48"]]
    # Nothing is saved yet on a pure cup, and the page doesn't claim it is.
    assert "The photo will be saved with the cup." in page.locator("#review-photos").text_content()
    save_cup(page)

    assert page.locator(".flash", has_text="photo saved").is_visible()
    scores = _scores(db, cup_id)
    assert {n: (s["score"], s["line"], bool(s["won_tiebreaker"])) for n, s in scores.items()} == {
        "Alice": (54, 0, False), "Bob": (49, 5, False), "Carol": (36, 12, False)}
    assert _matches(db, cup_id) == [
        ("Alice", "Funky Kong", None, 0), ("Bob", "Toad", None, 0), ("Carol", "Daisy", None, 0)]
    assert errors == []


def test_skip_and_type(page, base_url, db):
    cup_id = _cup(db, ["Alice", "Bob"])
    _open(page, base_url, cup_id)
    page.click("#photo-skip-btn")
    _title(page, "Alice")
    # Nothing to choose from, so the score box is ready to type in.
    assert page.locator(".finish-pick").count() == 0
    assert page.evaluate("document.activeElement.id") == "finish-score-0"
    expect(page.locator("#player-next")).to_be_disabled()
    for bad in ("-4", "5.5", "1e3"):
        page.fill("#finish-score-0", bad)
        page.wait_for_timeout(400)
        expect(page.locator("#player-next")).to_be_disabled()
    page.fill("#finish-score-0", "60")
    expect(page.locator("#player-next")).to_be_enabled()
    page.press("#finish-score-0", "Enter")
    _title(page, "Bob")
    page.fill("#finish-score-0", "0")  # a real score
    _next(page)
    assert _results(page) == [["1st", "Alice", "60"], ["2nd", "Bob", "0"]]
    assert "No photo." in page.locator("#review-photos").text_content()
    save_cup(page)
    assert {n: s["score"] for n, s in _scores(db, cup_id).items()} == {"Alice": 60, "Bob": 0}
    assert _matches(db, cup_id) == []


def test_correcting_a_wrong_guess(page, base_url, db, screens):
    """The photo's guesses follow what people pick. Earlier players' rows are
    off limits; later players' guesses block nothing."""
    screens["wii"] = WII_SCREEN
    cup_id = _cup(db, TRIO)
    _open(page, base_url, cup_id)
    _snap(page)
    _title(page, "Alice")
    # Every highlighted row is available to the first player.
    assert page.locator(".finish-pick:not(:disabled)").count() == 3
    _row(page, "Toad").click()
    assert (_picked(page), _why(page)) == ("Toad", "You picked this one.")
    expect(page.locator("#finish-score-0")).to_have_value("49")
    _next(page)

    _title(page, "Bob")
    taken = _row(page, "Toad")
    expect(taken).to_be_disabled()
    assert taken.locator(".holder").text_content() == "Alice"
    # Bob's own row is gone, and with Carol on Daisy one human row is left.
    assert (_picked(page), _why(page)) == ("Funky Kong", "Best guess from the photo. Is it right?")
    # The third human was really the Mario row the photo didn't highlight.
    page.click("text=See all characters")
    assert page.locator(".finish-pick").count() == 6
    assert page.locator("text=See all characters").count() == 0
    _row(page, "Mario").click()
    _next(page)
    _title(page, "Carol")
    assert _picked(page) == "Daisy"
    _next(page)
    save_cup(page)
    assert _matches(db, cup_id) == [
        ("Alice", "Toad", None, 1), ("Bob", "Mario", None, 1), ("Carol", "Daisy", None, 0)]


def test_a_score_typed_over_a_guess_releases_the_row(page, base_url, db, screens):
    screens["wii"] = WII_SCREEN
    cup_id = _cup(db, TRIO)
    _open(page, base_url, cup_id)
    _snap(page)
    _title(page, "Alice")
    # Not while typing: 5 is on the way to 54.
    page.locator("#finish-score-0").press("ControlOrMeta+a")
    page.keyboard.type("5")
    assert _picked(page) == "Funky Kong"
    page.keyboard.type("4")
    page.locator("#finish-score-0").blur()
    assert _picked(page) == "Funky Kong"
    page.fill("#finish-score-0", "40")
    page.locator("#finish-score-0").blur()
    assert _picked(page) is None
    assert _why(page) == "Typed in. Or tap their row."
    # The row was right after all, and only the photo's digits wrong.
    _row(page, "Funky Kong").click()
    assert _picked(page) == "Funky Kong"
    expect(page.locator("#finish-score-0")).to_have_value("40")
    page.reload()
    _title(page, "Alice")
    assert (_picked(page), _why(page)) == ("Funky Kong", "You picked this one.")
    _next(page)

    # Straight to Next, without leaving the box first.
    _title(page, "Bob")
    page.fill("#finish-score-0", "33")
    expect(page.locator("#player-next")).to_be_enabled()
    page.press("#finish-score-0", "Enter")
    _title(page, "Carol")
    _row(page, "Toad").click()  # free again
    _next(page)
    save_cup(page)
    assert {n: s["score"] for n, s in _scores(db, cup_id).items()} == {
        "Alice": 40, "Bob": 33, "Carol": 49}
    assert _matches(db, cup_id) == [("Alice", "Funky Kong", None, 0), ("Carol", "Toad", None, 1)]


def _type_score(page, text):
    page.fill("#finish-score-0", text)
    page.locator("#finish-score-0").blur()


def test_a_typo_does_not_lose_a_right_guess(page, base_url, db, screens):
    screens["wii"] = WII_SCREEN
    cup_id = _cup(db, TRIO)
    _open(page, base_url, cup_id)
    _snap(page)
    _title(page, "Alice")
    _type_score(page, "45")
    assert _picked(page) is None
    _type_score(page, "54")
    assert (_picked(page), _why(page)) == ("Funky Kong", "Matched from the photo.")
    # Still only a guess: another score lets it go again.
    _type_score(page, "45")
    assert _picked(page) is None
    _type_score(page, "54")
    for name in ("Alice", "Bob", "Carol"):
        _title(page, name)
        _next(page)
    save_cup(page)
    assert _matches(db, cup_id)[0] == ("Alice", "Funky Kong", None, 0)


def test_a_wrong_guess_by_elimination_is_noted_when_typed_over(page, base_url, db, screens):
    screens["wii"] = WII_SCREEN
    cup_id = _cup(db, [{"name": "Alice", "wii": "Funky Kong"}, {"name": "Bob", "wii": "Toad"}, "Carol"])
    _open(page, base_url, cup_id)
    _snap(page)
    for name in ("Alice", "Bob"):
        _title(page, name)
        _next(page)
    _title(page, "Carol")
    guessed = _picked(page)
    assert guessed == "Daisy"
    _type_score(page, "7")
    _next(page)
    save_cup(page)
    assert [m[0] for m in _matches(db, cup_id)] == ["Alice", "Bob"]
    (read,) = _query(db, "SELECT typed_over_json FROM photo_match_failures WHERE cup_id = ?", cup_id)
    (noted,) = json.loads(read["typed_over_json"]).values()
    assert (noted["character"], noted["reason"]) == ("Daisy", "last_one_left")


def test_a_released_row_somebody_else_took_stays_theirs(page, base_url, db, screens):
    screens["wii"] = WII_SCREEN
    cup_id = _cup(db, TRIO)
    _open(page, base_url, cup_id)
    _snap(page)
    _title(page, "Alice")
    page.fill("#finish-score-0", "45")
    _next(page)
    _title(page, "Bob")
    _row(page, "Funky Kong").click()
    _next(page)
    _title(page, "Carol")
    _next(page)
    page.locator(".finish-result", has_text="Alice").click()
    _type_score(page, "54")
    assert _picked(page) is None
    _next(page)
    _title(page, "Look right?")
    save_cup(page)
    assert _matches(db, cup_id) == [("Bob", "Funky Kong", None, 1), ("Carol", "Daisy", None, 0)]


def test_next_works_right_after_picking_a_row(page, base_url, db, screens):
    screens["wii"] = WII_SCREEN
    cup_id = _cup(db, TRIO)
    _open(page, base_url, cup_id)
    _snap(page)
    _title(page, "Alice")
    expect(page.locator("#player-next")).to_be_enabled()
    page.evaluate("""() => {
        document.querySelector('[data-row="2"]').click();
        document.getElementById('player-next').click();
    }""")
    _title(page, "Bob")
    expect(page.locator(".holder")).to_have_text("Alice")


def test_a_pick_that_moves_the_list_ignores_the_second_tap(page, base_url, db, screens):
    """A two-line question becomes one line, and the rows move up."""
    screens["wii"] = [("Mii " + "ABCDEFGH"[i], 60 - i, True) for i in range(8)]
    name = "A" + "W" * 29
    cup_id = _cup(db, [name, "Bob"])
    _open(page, base_url, cup_id, {"width": 320, "height": 640})
    _snap(page)
    _title(page, name)
    row = page.locator('[data-row="1"]')
    before = row.bounding_box()["y"]
    expect(page.locator("#cup-form.is-settling")).to_have_count(0)
    y = before + row.bounding_box()["height"] / 2  # where the next row lands
    page.mouse.click(160, y)
    page.wait_for_timeout(100)
    page.mouse.click(160, y)
    assert row.bounding_box()["y"] < before
    expect(row).to_have_attribute("aria-pressed", "true")


@pytest.mark.parametrize("width", [320, 360, 393])
def test_finishing_a_score_does_not_move_the_rows(page, base_url, db, screens, width):
    from tests.e2e.test_phone_layout import WIDE_FONT_CSS
    screens["wii"] = WII_SCREEN
    cup_id = _cup(db, TRIO)
    _open(page, base_url, cup_id, {"width": width, "height": 740})
    page.add_style_tag(content=WIDE_FONT_CSS)
    _snap(page)
    _title(page, "Alice")
    row = _row(page, "Daisy")
    row.scroll_into_view_if_needed()
    before = row.bounding_box()
    page.fill("#finish-score-0", "40")
    expect(page.locator("#cup-form.is-settling")).to_have_count(0)
    page.mouse.click(before["x"] + 60, before["y"] + 4)  # one tap, near the edge
    assert _picked(page) == "Daisy"
    page.fill("#finish-score-0", "")
    assert row.bounding_box() == before


def test_correcting_the_score_of_a_tapped_row_keeps_the_row(page, base_url, db, screens):
    screens["wii"] = WII_SCREEN
    cup_id = _cup(db, TRIO)
    _open(page, base_url, cup_id)
    _snap(page)
    _title(page, "Alice")
    _row(page, "Toad").click()
    page.fill("#finish-score-0", "47")
    page.locator("#finish-score-0").blur()
    assert _picked(page) == "Toad"
    # Tapping it again changes nothing.
    _row(page, "Toad").click()
    expect(page.locator("#finish-score-0")).to_have_value("47")
    _next(page)
    for name in ("Bob", "Carol"):
        _title(page, name)
        _next(page)
    save_cup(page)
    assert _scores(db, cup_id)["Alice"]["score"] == 47
    assert _matches(db, cup_id)[0] == ("Alice", "Toad", None, 1)


@pytest.mark.parametrize("typed", ["-", "1200", "-1000", "1.5"])
def test_an_unusable_line_says_so(page, base_url, db, typed):
    cup_id = _cup(db, [{"name": "Alice", "line": 12}, "Bob"])
    _open(page, base_url, cup_id, {"width": 360, "height": 740})
    page.click("#photo-skip-btn")
    page.fill("#finish-score-0", "60")
    expect(page.locator("#player-problem")).to_be_hidden()
    page.locator("#finish-line").press("ControlOrMeta+a")
    page.keyboard.type(typed)
    expect(page.locator("#player-problem")).to_have_text("Lines are whole numbers from −999 to +999.")
    hint = page.locator("#player-problem").bounding_box()
    assert hint["y"] + hint["height"] < page.locator("#player-next").bounding_box()["y"] < 740
    expect(page.locator("#player-total")).to_have_text("–")
    page.wait_for_timeout(400)
    expect(page.locator("#player-next")).to_be_disabled()
    page.click('[aria-label="Raise the line"]')
    expect(page.locator("#player-problem")).to_be_hidden()
    expect(page.locator("#player-next")).to_be_enabled()


def test_a_player_with_no_history_picks_from_the_list(page, base_url, db, screens):
    screens["wii"] = [("Mii Outfit A", 60, True), ("Mii Outfit A", 50, True), ("Toad", 40, False)]
    cup_id = _cup(db, ["Alice", "Bob"])
    _open(page, base_url, cup_id)
    _snap(page)
    _title(page, "Alice")
    assert (_picked(page), _why(page)) == (None, "Which one is Alice? Tap their row.")
    expect(page.locator("#player-next")).to_be_disabled()
    page.locator('[data-row="1"]').click()  # same name as row 0: the row is the identity
    expect(page.locator("#finish-score-0")).to_have_value("50")
    _next(page)
    # One player and one human row left.
    _title(page, "Bob")
    assert (_picked(page), _why(page)) == ("Mii Outfit A", "Best guess from the photo. Is it right?")
    expect(page.locator("#finish-score-0")).to_have_value("60")
    expect(page.locator('[data-row="1"]')).to_be_disabled()
    _next(page)
    save_cup(page)
    rows = _query(db, "SELECT row_index, preselected_row_index, preselect_reason FROM photo_matches "
                      "WHERE cup_id = ? ORDER BY id", cup_id)
    assert [tuple(r.values()) for r in rows] == [
        (1, None, "no_recent_character"), (0, 0, "last_one_left")]


def test_switch_look_alikes_are_not_guessed(page, base_url, db, screens):
    screens["mk8dx"] = [("Yoshi", 60, False), ("Mario", 50, False), ("Yoshi", 40, False),
                        ("Peach", 30, False)]
    cup_id = _cup(db, [{"name": "Alice", "switch": "Yoshi"}, {"name": "Bob", "switch": "Mario"}],
                  edition="mk8dx")
    _open(page, base_url, cup_id)
    _snap(page)
    _title(page, "Alice")
    assert _picked(page) is None
    # Nobody is highlighted on Switch: the short list is tonight's characters.
    assert page.locator(".finish-pick .who").all_text_contents() == ["Yoshi", "Mario", "Yoshi"]
    page.locator('[data-row="2"]').click()
    _next(page)
    _title(page, "Bob")
    assert _picked(page) == "Mario"
    _next(page)
    save_cup(page)
    assert {n: (s["score"], s["line"]) for n, s in _scores(db, cup_id).items()} == {
        "Alice": (40, 0), "Bob": (50, 0)}


def test_two_players_on_the_same_switch_character(page, base_url, db, screens):
    """Neither is guessed until one of them is settled."""
    screens["mk8dx"] = [("Yoshi", 60, False), ("Yoshi", 40, False), ("Peach", 30, False)]
    cup_id = _cup(db, [{"name": "Alice", "switch": "Yoshi"}, {"name": "Bob", "switch": "Yoshi"}],
                  edition="mk8dx")
    _open(page, base_url, cup_id)
    _snap(page)
    _title(page, "Alice")
    assert _picked(page) is None
    page.locator('[data-row="0"]').click()
    _next(page)
    _title(page, "Bob")
    assert _why(page) == "Best guess from the photo. Is it right?"
    expect(page.locator('[data-row="1"]')).to_have_attribute("aria-pressed", "true")
    _next(page)
    save_cup(page)


def test_all_rows_show_when_the_short_list_is_used_up(page, base_url, db, screens):
    screens["wii"] = [("Toad", 60, True), ("Mario", 50, False), ("Yoshi", 40, False)]
    cup_id = _cup(db, [{"name": "Alice", "wii": "Toad"}, "Bob"])
    _open(page, base_url, cup_id)
    _snap(page)
    _title(page, "Alice")
    assert page.locator(".finish-pick").count() == 1
    _next(page)
    _title(page, "Bob")
    assert page.locator(".finish-pick").count() == 3
    assert page.locator("text=See all characters").count() == 0


# --- Review -------------------------------------------------------------------


def test_tie_buttons_stay_put_and_each_tie_has_its_own_question(page, base_url, db):
    cup_id = _cup(db, ["Alice", "Bob", "Carol", "Dave", "Erin"])
    _open(page, base_url, cup_id)
    type_scores(page, 60, 50, 60, 50, 60)
    ties = page.locator("#review-ties > div")
    assert ties.count() == 2
    assert ties.nth(0).locator("b").text_content() == "Alice, Carol and Erin tied at 60."
    top, low = (ties.nth(i).locator("button") for i in (0, 1))
    order = ["Alice", "Carol", "Erin", "Leave tied"]
    assert top.all_text_contents() == order
    expect(top.nth(3)).to_have_attribute("aria-pressed", "true")
    before = [top.nth(i).bounding_box() for i in range(4)]

    # The middle one: it must not move, though the results above re-sort.
    top.nth(1).click()
    assert _results(page)[0] == ["1st", "Carol", "60"]
    assert top.all_text_contents() == order
    assert [top.nth(i).bounding_box() for i in range(4)] == before
    assert [top.nth(i).get_attribute("aria-pressed") for i in range(4)] == [
        "false", "true", "false", "false"]
    # Changing your mind replaces the winner, and the other tie is untouched.
    top.nth(2).click()
    low.nth(1).click()
    assert _results(page) == [
        ["1st", "Erin", "60"], ["T-3rd", "Alice", "60"], ["T-3rd", "Carol", "60"],
        ["4th", "Dave", "50"], ["5th", "Bob", "50"]]
    low.nth(2).click()
    assert _results(page)[3:] == [["T-5th", "Bob", "50"], ["T-5th", "Dave", "50"]]
    save_cup(page)
    assert [n for n, s in _scores(db, cup_id).items() if s["won_tiebreaker"]] == ["Erin"]


def test_a_tie_winner_is_dropped_when_the_tie_goes(page, base_url, db):
    cup_id = _cup(db, ["Alice", "Bob"])
    _open(page, base_url, cup_id)
    type_scores(page, 60, 60)
    page.click("#review-ties button >> text=Bob")
    page.click(".finish-result >> text=Bob")
    page.fill("#finish-score-0", "50")
    assert page.locator("#player-next").text_content() == "Back to review"
    _next(page)
    assert page.locator("#review-ties > div").count() == 0
    save_cup(page)
    assert all(not s["won_tiebreaker"] for s in _scores(db, cup_id).values())


def _tie_answers(page):
    """{names in the tie: the pressed button} for each question on review."""
    return dict(page.evaluate("""() => [...document.querySelectorAll('#review-ties > div')].map(d => [
        [...d.querySelectorAll('button')].slice(0, -1).map(b => b.textContent).join(),
        [...d.querySelectorAll('[aria-pressed="true"]')].map(b => b.textContent).join()])"""))


def _edit(page, name, score=None, line=None):
    page.locator(".finish-result", has_text=name).click()
    _title(page, name)
    if score is not None:
        page.fill("#finish-score-0", str(score))
    if line is not None:
        page.fill("#finish-line", str(line))
    _next(page)
    _title(page, "Look right?")


@pytest.mark.parametrize("scores, answers, edits, expected", [
    # The winner moves into someone else's tie.
    ((60, 60, 50, 40), ["Alice"], [("Alice", 50, None)], {"Alice,Carol": "Leave tied"}),
    # A third player joins.
    ((60, 60, 50, 40), ["Alice"], [("Carol", 60, None)], {"Alice,Bob,Carol": "Leave tied"}),
    # Two answered ties become one, a player at a time.
    ((60, 60, 50, 50), ["Alice", "Carol"], [("Alice", 50, None)], {"Alice,Carol,Dave": "Leave tied"}),
    ((60, 60, 50, 50), ["Alice", "Carol"], [("Alice", 50, None), ("Bob", 50, None)],
     {"Alice,Bob,Carol,Dave": "Leave tied"}),
    # Same players, another total.
    ((60, 60, 50, 40), ["Alice"], [("Alice", 55, None), ("Bob", 55, None)], {"Alice,Bob": "Leave tied"}),
    # A line does it, not a score.
    ((60, 60, 50, 40), ["Alice"], [("Alice", None, -10)], {"Alice,Carol": "Leave tied"}),
    # The other tie is a different question and keeps its answer.
    ((60, 60, 50, 50), ["Alice", "Carol"], [("Alice", 61, None)], {"Carol,Dave": "Carol"}),
    # Nothing changed, so neither does the answer.
    ((60, 60, 50, 40), ["Alice"], [("Alice", 60, 0)], {"Alice,Bob": "Alice"}),
])
def test_a_tiebreaker_answer_is_for_that_exact_tie(page, base_url, db, scores, answers, edits, expected):
    cup_id = _cup(db, [{"name": "Alice", "line": 0}, "Bob", "Carol", "Dave"])
    _open(page, base_url, cup_id)
    type_scores(page, *scores)
    for name in answers:
        page.locator("#review-ties button", has_text=name).click()
    assert sorted(_tie_answers(page).values())[:len(answers)] == answers
    for edit in edits:
        _edit(page, *edit)
    assert _tie_answers(page) == expected
    save_cup(page)
    assert [n for n, s in _scores(db, cup_id).items() if s["won_tiebreaker"]] == [
        w for w in expected.values() if w != "Leave tied"]


def test_a_new_player_in_a_tie_reopens_it(page, base_url, db):
    cup_id = _cup(db, ["Alice", "Bob"])
    _open(page, base_url, cup_id)
    type_scores(page, 60, 60)
    page.locator("#review-ties button", has_text="Alice").click()
    page.reload()
    assert _tie_answers(page) == {"Alice,Bob": "Alice"}
    conn = get_connection(db)
    carol = conn.execute("INSERT INTO players (name) VALUES ('Carol')").lastrowid
    conn.execute("INSERT INTO cup_players (cup_id, player_id) VALUES (?, ?)", (cup_id, carol))
    conn.commit()
    conn.close()
    page.reload()
    _title(page, "Carol")
    page.fill("#finish-score-0", "60")
    _next(page)
    _title(page, "Look right?")
    assert _tie_answers(page) == {"Alice,Bob,Carol": "Leave tied"}


@pytest.mark.parametrize("change, total", [("line = 9", "66"), ("has_line = 0", "57")])
def test_cancelling_an_edit_does_not_bring_back_an_old_line(page, base_url, db, change, total):
    """Bob's line changes elsewhere and the page reloads mid-edit."""
    cup_id = _cup(db, ["Alice", {"name": "Bob", "line": 3}])
    errors = _open(page, base_url, cup_id)
    type_scores(page, 60, 57)
    page.locator("#review-ties button", has_text="Bob").click()
    page.locator(".finish-result", has_text="Alice").click()
    conn = get_connection(db)
    conn.execute(f"UPDATE players SET {change} WHERE name = 'Bob'")
    conn.commit()
    conn.close()
    page.reload()
    _title(page, "Alice")
    page.click("#finish-back")
    _title(page, "Look right?")
    assert dict(r[1:] for r in _results(page)) == {"Alice": "60", "Bob": total}
    save_cup(page)
    bob = _scores(db, cup_id)["Bob"]
    assert (bob["line_score"], bool(bob["won_tiebreaker"])) == (int(total), False)
    assert errors == []


def test_a_script_error_while_saving_sends_nothing(page, base_url, db):
    cup_id = _cup(db, ["Alice", "Bob"])
    _open(page, base_url, cup_id)
    type_scores(page, 60, 50)
    page.evaluate("document.querySelectorAll('.score-input')[1].remove()")
    page.click("#save-cup-btn")
    expect(page.locator("#review-note")).to_contain_text("nothing was sent")
    assert _query(db, "SELECT status FROM cups WHERE id = ?", cup_id)[0]["status"] == "in_progress"
    page.reload()
    save_cup(page)
    assert {n: s["score"] for n, s in _scores(db, cup_id).items()} == {"Alice": 60, "Bob": 50}


def test_a_cleared_score_is_never_treated_as_confirmed(page, base_url, db):
    cup_id = _cup(db, [{"name": "Alice", "line": 3}, "Bob"])
    _open(page, base_url, cup_id)
    type_scores(page, 60, 50)
    page.click("#finish-back")
    _title(page, "Bob")
    page.click("#finish-back")
    _title(page, "Alice")
    page.fill("#finish-score-0", "")
    page.click("#finish-back")
    _title(page, "That’s the cup!")
    page.click("#photo-skip-btn")
    _title(page, "Alice")
    expect(page.locator("#player-next")).to_be_disabled()


def test_a_saved_cups_draft_is_cleared_and_a_live_ones_kept(page, base_url, db):
    live = _cup(db, ["Dave"])
    conn = get_connection(db)
    conn.execute("UPDATE cups SET date = '2026-08-01 20:00:00' WHERE id = ?", (live,))
    conn.commit()
    conn.close()
    cup_id = _cup(db, ["Alice"])
    _open(page, base_url, cup_id)
    _snap(page)
    _title(page, "Alice")
    page.fill("#finish-score-0", "60")
    _next(page)
    page.evaluate("id => sessionStorage.setItem('km-finish-' + id, 'x')", live)
    assert page.evaluate("sessionStorage.length") == 3
    save_cup(page)
    assert page.evaluate("Object.keys(sessionStorage)") == [f"km-finish-{live}"]


def test_editing_can_take_a_later_players_row(page, base_url, db, screens):
    screens["wii"] = WII_SCREEN
    cup_id = _cup(db, TRIO)
    _open(page, base_url, cup_id)
    _snap(page)
    for name in ("Alice", "Bob", "Carol"):
        _title(page, name)
        _next(page)
    _title(page, "Look right?")
    settled = _results(page)

    page.click(".finish-result >> text=Alice")
    _title(page, "Alice")
    _row(page, "Toad").click()
    assert "Bob had that one, so you’ll check Bob next." in page.locator("#player-consoles").text_content()
    assert page.locator("#player-next").text_content() == "Next: Bob"
    # Back gives up the edit entirely.
    page.click("#finish-back")
    _title(page, "Look right?")
    assert _results(page) == settled

    page.click(".finish-result >> text=Alice")
    _row(page, "Toad").click()
    _next(page)
    _title(page, "Bob")
    # Bob is guessed again, from what's left.
    assert _picked(page) == "Funky Kong"
    _next(page)
    _title(page, "Look right?")
    save_cup(page)
    assert _matches(db, cup_id) == [
        ("Alice", "Toad", None, 1), ("Bob", "Funky Kong", None, 0), ("Carol", "Daisy", None, 0)]


def test_a_double_tap_never_confirms_the_next_step(page, base_url, db, screens):
    screens["wii"] = WII_SCREEN
    cup_id = _cup(db, TRIO)
    _open(page, base_url, cup_id)
    _snap(page)
    double = """second => new Promise(done => {
        document.getElementById('player-next').click();
        setTimeout(() => { document.getElementById(second).click(); done(); }, 150);
    })"""
    for name, following in (("Alice", "Bob"), ("Bob", "Carol")):
        _title(page, name)
        expect(page.locator("#player-next")).to_be_enabled()
        page.evaluate(double, "player-next")
        _title(page, following)
    # The last one lands where Save will be.
    expect(page.locator("#player-next")).to_be_enabled()
    page.evaluate(double, "save-cup-btn")
    page.wait_for_timeout(300)
    _title(page, "Look right?")
    assert _query(db, "SELECT status FROM cups WHERE id = ?", cup_id)[0]["status"] == "in_progress"


def _double_tap(page, locator):
    """Two taps on the same spot, whatever is under it by the second."""
    expect(page.locator("#cup-form.is-settling")).to_have_count(0)
    box = locator.bounding_box()
    x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    page.mouse.click(x, y)
    page.wait_for_timeout(120)
    page.mouse.click(x, y)


def test_a_double_tap_on_a_review_row_picks_nothing(page, base_url, db, screens):
    # Alice is last on review, right where Mario's row appears.
    screens["wii"] = [("Yoshi", 60, True), ("Toad", 50, True), ("Mario", 40, True)]
    cup_id = _cup(db, [{"name": "Alice", "wii": "Yoshi", "line": -25},
                       {"name": "Bob", "wii": "Toad"}, {"name": "Carol", "wii": "Mario"}])
    _open(page, base_url, cup_id)
    _snap(page)
    for name in ("Alice", "Bob", "Carol"):
        _title(page, name)
        _next(page)
    _title(page, "Look right?")
    _double_tap(page, page.locator(".finish-result", has_text="Alice"))
    _title(page, "Alice")
    assert (_picked(page), _why(page)) == ("Yoshi", "You confirmed this one.")
    expect(page.locator("#finish-score-0")).to_have_value("60")


def test_a_double_tap_on_see_all_characters_picks_nothing(page, base_url, db, screens):
    names = "Toad Mario Yoshi Luigi Peach Daisy Wario Link Birdo Roy Iggy Larry".split()
    screens["mk8dx"] = [(c, 60 - 4 * i, False) for i, c in enumerate(names)]
    cup_id = _cup(db, [{"name": "Alice", "switch": "Toad"}, {"name": "Bob", "switch": "Yoshi"}],
                  edition="mk8dx")
    _open(page, base_url, cup_id)
    _snap(page)
    _title(page, "Alice")
    _double_tap(page, page.locator("text=See all characters"))
    assert page.locator(".finish-pick").count() == 12
    assert _picked(page) == "Toad"
    expect(page.locator("#finish-score-0")).to_have_value("60")


def test_a_double_tap_on_skip_skips_one_photo(page, base_url, db):
    cup_id = _cup(db, ["Alice", "Bob"], edition="mixed", first="wii")
    _open(page, base_url, cup_id)
    _double_tap(page, page.locator("#photo-skip-btn"))
    page.wait_for_timeout(100)
    _title(page, "And the Wii screen?")


def test_courses_date_bets_and_notes_are_still_editable(page, base_url, db):
    cup_id = _cup(db, ["Alice"])
    _open(page, base_url, cup_id)
    type_scores(page, 60)
    assert page.locator("#cup-notes").is_hidden()
    page.click("#finish-details summary")
    page.select_option("#race-2", courses_for("wii")[20])
    page.fill("#cup-notes", "Close one")
    page.fill("#cup-bets", "Loser cooks")
    page.reload()
    page.click("#finish-details summary")
    expect(page.locator("#cup-notes")).to_have_value("Close one")
    save_cup(page)
    (cup,) = _query(db, "SELECT * FROM cups WHERE id = ?", cup_id)
    assert (cup["notes"], cup["bets"]) == ("Close one", "Loser cooks")
    races = _query(db, "SELECT map FROM races WHERE cup_id = ? AND race_number = 2", cup_id)
    assert races[0]["map"] == courses_for("wii")[20]


@pytest.mark.parametrize("where", ["complete", "race"])
def test_cancelling_a_cup_forgets_its_draft(page, base_url, db, where):
    cup_id = _cup(db, ["Alice"], races=4 if where == "complete" else 3)
    if where == "complete":
        _open(page, base_url, cup_id)
        _snap(page)
        _title(page, "Alice")
        page.fill("#finish-score-0", "60")
        _next(page)
    else:
        page.goto(f"{base_url}/cup-session/{cup_id}")
        page.evaluate("""id => ['', '-photo'].forEach(
            s => sessionStorage.setItem('km-finish-' + id + s, 'x'))""", cup_id)
    assert page.evaluate("sessionStorage.length") >= 2
    page.evaluate("document.getElementById('cancel-modal').classList.add('active')")
    page.click("#cancel-modal .btn-danger")
    page.wait_for_url(f"{base_url}/")
    assert page.evaluate("Object.keys(sessionStorage).filter(k => k.startsWith('km-finish'))") == []


@pytest.mark.parametrize("where", ["complete", "race"])
def test_a_cancel_that_fails_keeps_the_draft(page, base_url, db, where):
    cup_id = _cup(db, ["Alice"])
    _open(page, base_url, cup_id)
    type_scores(page, 60)
    if where == "race":
        conn = get_connection(db)
        conn.execute("DELETE FROM races WHERE cup_id = ? AND race_number = 4", (cup_id,))
        conn.commit()
        conn.close()
        page.goto(f"{base_url}/cup-session/{cup_id}")
    before = page.evaluate("Object.keys(sessionStorage).sort()")
    assert f"km-finish-{cup_id}" in before
    # The connection drops: the browser stays on the page it was on.
    page.route("**/cancel", lambda route: route.fulfill(status=204))
    page.evaluate("document.getElementById('cancel-modal').classList.add('active')")
    page.click("#cancel-modal .btn-danger")
    page.wait_for_timeout(300)
    assert page.evaluate("Object.keys(sessionStorage).sort()") == before
    # The home page of a cup still being played leaves it alone too.
    page.goto(f"{base_url}/")
    assert page.evaluate("Object.keys(sessionStorage).sort()") == before


def test_cancel_cup_from_review(page, base_url, db):
    cup_id = _cup(db, ["Alice"])
    _open(page, base_url, cup_id)
    type_scores(page, 60)
    page.click("#cancel-cup-btn")
    page.click("#cancel-modal .btn-danger")
    page.wait_for_url(f"{base_url}/")
    assert _query(db, "SELECT status FROM cups WHERE id = ?", cup_id)[0]["status"] == "cancelled"


# --- When the photo doesn't work out ------------------------------------------


@pytest.mark.parametrize("problem, message", [
    (ExtractionError("down"), "Could not read the photo."),
    ([], "Couldn’t find any scores in that photo."),
])
def test_a_failed_read_falls_through_to_typing_and_keeps_the_photo(
    page, base_url, db, screens, problem, message
):
    screens["wii"] = problem
    cup_id = _cup(db, ["Alice"])
    _open(page, base_url, cup_id)
    _snap(page)
    _title(page, "Alice")
    expect(page.locator("#player-note")).to_contain_text(message)
    expect(page.locator("#player-note")).to_contain_text("will still be saved with the cup")
    page.fill("#finish-score-0", "60")
    _next(page)
    save_cup(page)
    assert page.locator(".flash", has_text="photo saved").is_visible()
    assert len(_query(db, "SELECT id FROM cup_photos WHERE cup_id = ?", cup_id)) == 1


def test_type_them_instead_abandons_the_read(page, base_url, db, screens):
    screens["wii"] = WII_SCREEN
    cup_id = _cup(db, TRIO)
    held = []
    page.route("**/extract-scores", lambda route: held.append(route))
    _open(page, base_url, cup_id)
    _snap(page)
    _title(page, "Reading the scores")
    page.click("#reading-type-btn")
    _title(page, "Alice")
    page.fill("#finish-score-0", "11")
    # The answer turns up late and must change nothing.
    held[0].continue_()
    page.wait_for_timeout(500)
    assert page.locator(".finish-pick").count() == 0
    expect(page.locator("#finish-score-0")).to_have_value("11")


def test_an_undecodable_photo_says_so_and_can_be_skipped(page, base_url, db):
    cup_id = _cup(db, ["Alice"])
    _open(page, base_url, cup_id)
    page.set_input_files("#photo-pick", {**SHOT, "buffer": b"not an image"})
    expect(page.locator("#photo-error")).to_contain_text("Couldn’t read that image")
    _title(page, "That’s the cup!")
    type_scores(page, 60)
    assert "No photo." in page.locator("#review-photos").text_content()
    save_cup(page)


def test_without_an_api_key_the_photo_is_attached_and_scores_typed(page, base_url, db, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    cup_id = _cup(db, ["Alice"])
    _open(page, base_url, cup_id)
    _snap(page)
    _title(page, "Alice")
    page.fill("#finish-score-0", "60")
    _next(page)
    save_cup(page)
    assert page.locator(".flash", has_text="photo saved").is_visible()


def test_a_photo_can_be_added_from_review_without_losing_typed_scores(page, base_url, db, screens):
    screens["wii"] = WII_SCREEN
    cup_id = _cup(db, ["Alice", "Bob"])
    _open(page, base_url, cup_id)
    type_scores(page, 60, 50)
    page.click("text=Add photo")
    page.click("#finish-back")
    _title(page, "Look right?")
    page.click("text=Add photo")
    _snap(page)
    _title(page, "Look right?")
    assert "will be saved with the cup" in page.locator("#review-photos").text_content()
    assert _results(page) == [["1st", "Alice", "60"], ["2nd", "Bob", "50"]]


def _confirm_all(page, *names):
    for name in names:
        _title(page, name)
        _next(page)
    _title(page, "Look right?")


@pytest.mark.parametrize("way_out", ["fails", "typed", "back"])
def test_a_retake_that_is_not_read_loses_nothing(page, base_url, db, screens, way_out):
    screens["wii"] = WII_SCREEN
    cup_id = _cup(db, TRIO)
    _open(page, base_url, cup_id)
    _snap(page)
    _title(page, "Alice")
    page.fill("#finish-score-0", "55")
    _confirm_all(page, "Alice", "Bob", "Carol")
    before = _results(page)
    old_photo = page.evaluate("id => sessionStorage['km-finish-' + id + '-photo']", cup_id)

    if way_out == "fails":
        screens["wii"] = ExtractionError("down")
    else:
        page.route("**/extract-scores", lambda r: None)
    page.click("text=Change photo")
    _title(page, "Your photo")
    page.set_input_files("#photo-pick", {**SHOT, "buffer": OTHER_PNG})
    if way_out == "typed":
        page.click("#reading-type-btn")
    elif way_out == "back":
        _title(page, "Reading the scores")
        page.click("#finish-back")
        _title(page, "Your photo")
        page.click("#photo-skip-btn")
    _title(page, "Look right?")
    if way_out == "fails":
        expect(page.locator("#review-note")).to_contain_text("everything you entered is unchanged")
    assert _results(page) == before
    assert page.evaluate("id => sessionStorage['km-finish-' + id + '-photo']", cup_id) != old_photo
    save_cup(page)
    assert _scores(db, cup_id)["Alice"]["score"] == 55
    assert [m[0] for m in _matches(db, cup_id)] == ["Bob", "Carol"]


def test_a_retake_drops_what_the_old_photo_said(page, base_url, db, screens):
    screens["wii"] = WII_SCREEN
    cup_id = _cup(db, TRIO)
    _open(page, base_url, cup_id)
    _snap(page)
    _title(page, "Alice")
    _next(page)
    _title(page, "Bob")
    page.click("#finish-back")
    page.click("#finish-back")
    _title(page, "Your photo")
    page.click("#photo-keep-btn")  # nothing changed, so back to where we were
    _title(page, "Bob")
    page.click("#finish-back")
    page.click("#finish-back")
    screens["wii"] = [("Daisy", 60, True), ("Toad", 50, True), ("Funky Kong", 40, True)]
    _snap(page)
    _title(page, "Alice")
    expect(page.locator("#finish-score-0")).to_have_value("40")


# --- Keeping the draft --------------------------------------------------------


def test_a_reload_picks_up_where_it_left_off(page, base_url, db, screens):
    screens["wii"] = WII_SCREEN
    cup_id = _cup(db, TRIO)
    _open(page, base_url, cup_id)
    _snap(page)
    _title(page, "Alice")
    _row(page, "Daisy").click()
    _next(page)
    _title(page, "Bob")
    page.fill("#finish-line", "7")
    page.reload()
    _title(page, "Bob")
    expect(page.locator("#finish-line")).to_have_value("7")
    assert _picked(page) == "Toad"
    page.click("text=See all characters")
    expect(_row(page, "Daisy")).to_be_disabled()
    _next(page)
    _title(page, "Carol")
    _next(page)
    page.reload()
    _title(page, "Look right?")
    save_cup(page)
    # The photo survived the reloads too, and one read was enough.
    assert page.locator(".flash", has_text="photo saved").is_visible()
    assert len(_query(db, "SELECT id FROM photo_match_failures")) == 1
    assert _scores(db, cup_id)["Bob"]["line"] == 7


def test_a_reload_while_reading_reads_again(page, base_url, db, screens):
    screens["wii"] = WII_SCREEN
    cup_id = _cup(db, TRIO)
    hold = {"on": True}
    page.route("**/extract-scores", lambda r: None if hold["on"] else r.continue_())
    _open(page, base_url, cup_id)
    _snap(page)
    _title(page, "Reading the scores")
    hold["on"] = False
    page.reload()
    _title(page, "Alice")
    assert _picked(page) == "Funky Kong"


def test_a_server_rejection_loses_nothing(page, base_url, db):
    """The rejection is a redirect to a fresh page. Bob joins from another tab
    just before the save."""
    cup_id = _cup(db, ["Alice", "Carol"])
    _open(page, base_url, cup_id)
    type_scores(page, 60, 50)
    conn = get_connection(db)
    bob = conn.execute("INSERT INTO players (name) VALUES ('Bob')").lastrowid
    conn.execute("INSERT INTO cup_players (cup_id, player_id) VALUES (?, ?)", (cup_id, bob))
    conn.commit()
    conn.close()
    page.click("#save-cup-btn")
    expect(page.locator(".flash")).to_be_visible()
    _title(page, "Bob")  # the only one still to do
    page.fill("#finish-score-0", "55")
    _next(page)
    assert [r[1] for r in _results(page)] == ["Alice", "Bob", "Carol"]
    save_cup(page)
    assert {n: s["score"] for n, s in _scores(db, cup_id).items()} == {
        "Alice": 60, "Bob": 55, "Carol": 50}


@pytest.mark.parametrize("storage", [
    # Blocked outright, as in a locked-down browser.
    "Object.defineProperty(window, 'sessionStorage', {get() { throw new Error('blocked'); }})",
    # Full.
    "Storage.prototype.setItem = () => { throw new Error('quota'); }",
])
def test_works_without_storage(page, base_url, db, storage):
    cup_id = _cup(db, ["Alice"])
    page.add_init_script(storage)
    errors = _open(page, base_url, cup_id)
    type_scores(page, 60)
    save_cup(page)
    assert errors == []


@pytest.mark.parametrize("draft", ["{", '{"v": 1}', '{"v": 1, "players": [], "consoles": 7}', '{"v": 99}'])
def test_a_broken_draft_is_ignored(page, base_url, db, draft):
    cup_id = _cup(db, ["Alice"])
    page.goto(f"{base_url}/")
    page.evaluate("([k, v]) => sessionStorage.setItem(k, v)", [f"km-finish-{cup_id}", draft])
    errors = _open(page, base_url, cup_id)
    _title(page, "That’s the cup!")
    type_scores(page, 60)
    assert errors == []


def test_names_and_characters_are_only_ever_text(page, base_url, db, screens):
    nasty = "<img src=x onerror=alert(1)>"
    screens["wii"] = [(nasty, 60, True), ("Toad", 50, True)]
    cup_id = _cup(db, ["<b>Al</b>", "Bob"])
    _open(page, base_url, cup_id)
    _snap(page)
    _title(page, "<b>Al</b>")
    _row(page, "<img").click()
    _next(page)
    _title(page, "Bob")
    assert page.locator(".holder").text_content() == "<b>Al</b>"
    _next(page)
    assert nasty in page.locator(".finish-result").first.text_content()
    page.reload()
    _title(page, "Look right?")
    assert page.locator("#cup-form b img, #cup-form img[src='x'], .name b").count() == 0


# --- Mixed cups ---------------------------------------------------------------


DUO = [{"name": "Alice", "wii": "Toad", "switch": "Yoshi", "line": 4},
       {"name": "Bob", "wii": "Daisy", "switch": "Mario"}]
MIXED_SCREENS = {
    "wii": [("Toad", 30, True), ("Daisy", 20, True), ("Mario", 10, False)],
    "mk8dx": [("Mario", 29, False), ("Yoshi", 21, False), ("Peach", 5, False)],
}


def test_mixed_cup_asks_for_both_photos_and_fills_both_halves(page, base_url, db, screens):
    screens.update(MIXED_SCREENS)
    cup_id = _cup(db, DUO, edition="mixed", first="wii")
    errors = _open(page, base_url, cup_id)
    # The console just played is the one still on screen.
    _title(page, "That’s the cup!")
    assert "Switch" in page.locator("#photo-hint").text_content()
    _snap(page)
    _title(page, "And the Wii screen?")
    _snap(page)
    _title(page, "Alice")
    assert page.locator(".finish-console-name").all_text_contents() == [
        "Wii races 1–2", "Switch races 3–4"]
    assert (_picked(page, 0), _picked(page, 1)) == ("Toad", "Yoshi")
    expect(page.locator("#player-total")).to_have_text("51")
    assert page.locator("#finish-line").count() == 0  # a mixed cup has no lines
    # Changing one console leaves the other alone.
    _row(page, "Daisy", console=0).click()
    expect(page.locator("#finish-score-0")).to_have_value("20")
    expect(page.locator("#finish-score-1")).to_have_value("21")
    _row(page, "Toad", console=0).click()
    # Half a score is no score.
    page.fill("#finish-score-1", "")
    expect(page.locator("#player-next")).to_be_disabled()
    expect(page.locator("#player-total")).to_have_text("–")
    expect(page.locator("#player-hint")).to_have_text(app_module.BLOCK_HALF_MISSING_MSG)
    _row(page, "Yoshi", console=1).click()
    _next(page)
    _title(page, "Bob")
    _next(page)
    save_cup(page)
    assert {n: (s["block1_score"], s["block2_score"], s["score"], s["line"])
            for n, s in _scores(db, cup_id).items()} == {
        "Alice": (30, 21, 51, 0), "Bob": (20, 29, 49, 0)}
    assert sorted(_matches(db, cup_id)) == [
        ("Alice", "Toad", 1, 0), ("Alice", "Yoshi", 2, 0),
        ("Bob", "Daisy", 1, 0), ("Bob", "Mario", 2, 0)]
    assert errors == []


def _save_block_photo(page, base_url, cup_id, block):
    jpeg = base64.b64encode(b"\xff\xd8\xff\xe0synthetic").decode()
    response = page.request.post(
        f"{base_url}/cups/{cup_id}/photo/{block}",
        data=json.dumps({"image": jpeg, "mime_type": "image/jpeg"}),
        headers={"Content-Type": "application/json"})
    assert response.ok


def test_mixed_cup_reads_the_photo_saved_at_the_swap(page, base_url, db, screens):
    screens.update(MIXED_SCREENS)
    cup_id = _cup(db, DUO, edition="mixed", first="wii")
    _save_block_photo(page, base_url, cup_id, 1)
    bodies = []
    page.on("request", lambda r: bodies.append(r.post_data_json) if "extract" in r.url else None)
    _open(page, base_url, cup_id)
    _title(page, "That’s the cup!")
    page.click("#photo-skip-btn")
    # No second photo step: Wii is in already, and gets read.
    _title(page, "Alice")
    assert _picked(page, 0) == "Toad"
    assert page.locator('[data-console="1"] .finish-pick').count() == 0
    # Half filled on arrival is normal, not a problem to cover the page with.
    expect(page.locator("#player-problem")).to_be_hidden()
    # The server holds the photo, so no image goes back up.
    assert bodies == [{"cup_id": cup_id, "block": 1}]
    page.fill("#finish-score-1", "21")
    _next(page)
    page.fill("#finish-score-1", "29")
    _next(page)
    lines = page.locator("#review-photos p").all_text_contents()
    assert lines == ["Wii photo saved ✓", "No Switch photo."]
    # The skipped one can still be added.
    page.click('#review-photos [data-photo="1"]')
    _snap(page)
    _title(page, "Look right?")
    assert len(_query(db, "SELECT id FROM cup_photos WHERE cup_id = ?", cup_id)) == 2


def test_one_failed_mixed_read_leaves_the_other_console_filled(page, base_url, db, screens):
    screens["wii"] = MIXED_SCREENS["wii"]
    screens["mk8dx"] = ExtractionError("down")
    cup_id = _cup(db, DUO, edition="mixed", first="wii")
    _open(page, base_url, cup_id)
    _snap(page)
    _title(page, "And the Wii screen?")
    _snap(page)
    _title(page, "Alice")
    expect(page.locator("#player-note")).to_contain_text("Switch: Could not read the photo.")
    assert _picked(page, 0) == "Toad"
    expect(page.locator("#finish-score-1")).to_have_value("")


def test_a_failed_mixed_upload_stays_on_the_photo_step(page, base_url, db):
    cup_id = _cup(db, DUO, edition="mixed", first="wii")
    page.route("**/photo/*", lambda r: r.abort())
    _open(page, base_url, cup_id)
    _snap(page)
    expect(page.locator("#photo-error")).to_be_visible()
    _title(page, "That’s the cup!")
    expect(page.locator("#photo-skip-btn")).to_be_enabled()


def _stored(db, cup_id, block):
    return [bytes(r["image"]) for r in _query(
        db, "SELECT image FROM cup_photos WHERE cup_id = ? AND block = ?", cup_id, block)]


def _hold_first_post(page, url):
    """Route `url` so its first POST hangs; returns the list it is held in."""
    held = []

    def handle(route):
        if route.request.method == "POST" and not held:
            held.append(route)
        else:
            route.continue_()

    page.route(url, handle)
    return held


def test_a_hung_upload_can_be_skipped_and_is_called_off(page, base_url, db):
    cup_id = _cup(db, ["Alice"], edition="mixed", first="wii")
    held = _hold_first_post(page, "**/photo/2")
    called_off = []
    page.on("requestfailed", lambda r: called_off.append(r.url))
    _open(page, base_url, cup_id)
    _snap(page)
    expect(page.locator("#photo-progress")).to_have_text("Saving the Switch photo…")
    page.click("#photo-skip-btn")
    _title(page, "And the Wii screen?")
    expect(page.locator("#photo-spinner")).to_be_hidden()
    type_scores(page, (30, 20))
    assert len(held) == 1 and [u for u in called_off if u.endswith("/photo/2")]
    # It may have got through all the same, so no flat "No Switch photo."
    assert page.locator("#review-photos p").all_text_contents() == [
        "No Wii photo.", "The Switch photo may not have been saved."]


@pytest.mark.parametrize("reload", [False, True])
def test_the_last_photo_taken_wins_over_one_that_lands_late(page, base_url, db, screens, reload):
    """The first upload is skipped, then reaches the server after the second."""
    screens["mk8dx"] = MIXED_SCREENS["mk8dx"]
    cup_id = _cup(db, [{"name": "Alice", "switch": "Yoshi"}], edition="mixed", first="wii")
    first, uploads = [], []

    def handle(route):
        if route.request.method != "POST":
            return route.continue_()
        body = route.request.post_data_json
        uploads.append(base64.b64decode(body["image"]))
        if len(uploads) == 1:
            first.append(body)
            return None
        response = route.fetch()
        if len(uploads) == 2:
            page.request.post(route.request.url, data=json.dumps(first[0]),
                              headers={"Content-Type": "application/json"})
        return route.fulfill(response=response)

    page.route("**/photo/2", handle)
    _open(page, base_url, cup_id)
    _snap(page)
    expect(page.locator("#photo-progress")).to_have_text("Saving the Switch photo…")
    if reload:
        page.reload()
    else:
        page.click("#photo-skip-btn")
        _title(page, "And the Wii screen?")
        page.click("#finish-back")
    _title(page, "That’s the cup!")
    page.set_input_files("#photo-pick", {**SHOT, "buffer": OTHER_PNG})
    _title(page, "And the Wii screen?")
    assert uploads[0] != uploads[1]
    assert _stored(db, cup_id, 2) == [uploads[1]]
    page.click("#photo-skip-btn")
    _title(page, "Alice")
    assert _picked(page, 1) == "Yoshi"  # and it was read


def test_a_failed_second_send_still_leaves_a_photo_to_read(page, base_url, db, screens):
    """The first copy is saved; only the one that makes sure of it is lost."""
    screens["mk8dx"] = MIXED_SCREENS["mk8dx"]
    cup_id = _cup(db, [{"name": "Alice", "switch": "Yoshi"}], edition="mixed", first="wii")
    posts = []

    def handle(route):
        if route.request.method != "POST":
            return route.continue_()
        posts.append(route)
        if len(posts) == 1:
            return None  # hangs until it is skipped
        return route.continue_() if len(posts) == 2 else route.abort()

    page.route("**/photo/2", handle)
    _open(page, base_url, cup_id)
    _snap(page)
    expect(page.locator("#photo-progress")).to_have_text("Saving the Switch photo…")
    page.click("#photo-skip-btn")
    _title(page, "And the Wii screen?")
    page.click("#finish-back")
    _title(page, "That’s the cup!")
    page.set_input_files("#photo-pick", SHOT)
    _title(page, "And the Wii screen?")
    expect(page.locator("#photo-error")).to_be_hidden()
    assert len(posts) == 3 and len(_stored(db, cup_id, 2)) == 1
    page.click("#photo-skip-btn")
    _title(page, "Alice")
    assert _picked(page, 1) == "Yoshi"


def test_an_ordinary_retake_is_uploaded_once(page, base_url, db):
    cup_id = _cup(db, ["Alice"], edition="mixed", first="wii")
    posts = []
    page.on("request", lambda r: posts.append(r.url) if r.method == "POST" else None)
    _open(page, base_url, cup_id)
    _snap(page)
    _title(page, "And the Wii screen?")
    page.click("#finish-back")
    page.set_input_files("#photo-pick", {**SHOT, "buffer": OTHER_PNG})
    _title(page, "And the Wii screen?")
    assert len(posts) == 2


def test_two_photos_are_read_one_after_the_other(page, base_url, db, screens):
    screens.update(MIXED_SCREENS)
    cup_id = _cup(db, DUO, edition="mixed", first="wii")
    held = _hold_first_post(page, "**/extract-scores")
    asked = []
    page.on("request", lambda r: asked.append(r.post_data_json["block"]) if "extract" in r.url else None)
    _open(page, base_url, cup_id)
    _snap(page)
    _title(page, "And the Wii screen?")
    _snap(page)
    _title(page, "Reading the scores")
    page.wait_for_timeout(400)
    assert asked == [1]
    held[0].continue_()
    _title(page, "Alice")
    assert asked == [1, 2]
    assert (_picked(page, 0), _picked(page, 1)) == ("Toad", "Yoshi")


@pytest.mark.parametrize("edition, url, said", [
    ("mixed", "**/photo/2", "The server took too long to save the photo."),
    ("wii", "**/extract-scores", "The server took too long to read the photo."),
])
def test_a_request_that_never_answers_is_given_up_on(page, base_url, db, screens, edition, url, said):
    cup_id = _cup(db, ["Alice"], edition=edition, first="wii" if edition == "mixed" else None)
    asked = []
    page.route(url, lambda r: asked.append(r))
    page.clock.install()
    _open(page, base_url, cup_id)
    _snap(page)
    expect(page.locator("#photo-spinner" if edition == "mixed" else "#reading-title")).to_be_visible()
    while not asked:
        page.wait_for_timeout(50)
    page.clock.fast_forward(61_000)
    if edition == "mixed":
        expect(page.locator("#photo-error")).to_contain_text(said)
        expect(page.locator("#photo-take-btn")).to_be_enabled()
    else:
        _title(page, "Alice")
        expect(page.locator("#player-note")).to_contain_text(said)


# --- Without the script -------------------------------------------------------


@pytest.mark.parametrize("broken", ["missing", "throws"])
@pytest.mark.parametrize("edition", ["wii", "mixed"])
def test_the_plain_form_works_if_the_script_fails(page, base_url, db, edition, broken):
    cup_id = _cup(db, DUO, edition=edition, first="wii" if edition == "mixed" else None)
    if broken == "missing":
        page.route("**/cup_finish.js*", lambda r: r.abort())
    else:
        page.add_init_script("Object.defineProperty(HTMLFormElement.prototype, 'noValidate', "
                             "{set() { throw new Error('boom'); }})")
    page.set_viewport_size(PHONE)
    page.goto(f"{base_url}/cup-session/{cup_id}/complete")
    expect(page.locator("h1:visible")).to_have_text("Complete Cup")
    assert page.locator("#step-photo").is_hidden()
    if edition == "mixed":
        for block, scores in ((1, (30, 20)), (2, (21, 29))):
            for i, score in enumerate(scores):
                page.locator(f'[name="block{block}_scores[]"]').nth(i).fill(str(score))
    else:
        page.locator('[name="scores[]"]').nth(0).fill("51")
        page.locator('[name="scores[]"]').nth(1).fill("49")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    save_cup(page)
    assert {n: s["score"] for n, s in _scores(db, cup_id).items()} == {"Alice": 51, "Bob": 49}


def test_a_saved_cup_shows_its_scores_and_points_to_the_edit_page(page, base_url, db):
    cup_id = _cup(db, ["Alice"])
    _open(page, base_url, cup_id)
    type_scores(page, 60)
    save_cup(page)
    page.goto(f"{base_url}/cup-session/{cup_id}/complete")
    assert page.locator("#step-photo").count() == 0
    expect(page.locator('[name="scores[]"]')).to_have_value("60")
    page.click("text=Edit it here")
    page.wait_for_url(re.compile(rf"/cups/{cup_id}/edit$"))


def test_the_theme_button_never_covers_a_long_list(page, base_url, db, screens):
    names = ["Link", "Toad", "Mario", "Peach", "Daisy", "Yoshi", "Luigi", "Wario",
             "Bowser", "Rosalina", "Waluigi", "Birdo"]
    screens["mk8dx"] = [(n, 60 - 4 * i, False) for i, n in enumerate(names)]
    cup_id = _cup(db, ["Alice", "Bob"], edition="mk8dx")
    _open(page, base_url, cup_id, {"width": 360, "height": 740})
    _snap(page)
    _title(page, "Alice")
    trigger = page.locator("#themeTrigger")
    expect(trigger).to_be_in_viewport()
    page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
    expect(trigger).not_to_be_in_viewport()


# --- Fit ----------------------------------------------------------------------


CONTROLS_JS = """() => {
    const seen = e => e.offsetParent !== null && !e.closest('.theme-menu');
    const small = [...document.querySelectorAll('button, summary, .btn, .finish-line-value')]
        .filter(e => seen(e) && e.id !== 'themeTrigger')
        .filter(e => e.getBoundingClientRect().height < 44)
        .map(e => e.id || e.className || e.textContent);
    const tiny = [...document.querySelectorAll('input, select, textarea')].filter(seen)
        .filter(e => parseFloat(getComputedStyle(e).fontSize) < 16).map(e => e.id || e.name);
    return {small, tiny, wide: document.documentElement.scrollWidth - innerWidth};
}"""


@pytest.mark.parametrize("edition", ["wii", "mk8dx", "mixed"])
def test_every_step_fits_a_small_phone(page, base_url, db, screens, edition):
    """360px, unbreakable 30-character names, a wide font: no sideways scroll,
    44px targets, 16px inputs, and the main button in view on arrival."""
    long = "Mii " + "W" * 26
    screens["wii"] = [(long, 60, True), ("Toad", 50, True), ("Daisy", 40, False)]
    screens["mk8dx"] = [(long, 60, False), (long, 50, False), ("Daisy", 40, False)]
    players = [{"name": "W" * 30, "line": -12, "wii": "Toad"}, {"name": "M" * 30, "line": 12}]
    cup_id = _cup(db, players, edition=edition, first="mk8dx" if edition == "mixed" else None)
    _open(page, base_url, cup_id, {"width": 360, "height": 740})
    from tests.e2e.test_phone_layout import WIDE_FONT_CSS

    def check(step, button):
        assert page.evaluate(CONTROLS_JS) == {"small": [], "tiny": [], "wide": 0}, step
        box = page.locator(button).bounding_box()
        assert box["y"] >= 0 and box["y"] + box["height"] <= 740.5, (step, box)

    page.add_style_tag(content=WIDE_FONT_CSS)
    check("photo", "#photo-skip-btn")
    _snap(page)
    if edition == "mixed":
        _title(page, "And the Switch screen?")
        check("second photo", "#photo-skip-btn")
        _snap(page)
    for n in range(2):
        _title(page, ("M" if n == 0 else "W") * 30)
        if page.locator("#player-next").is_disabled():
            for k in range(2 if edition == "mixed" else 1):
                page.locator(f'[data-console="{k}"] .finish-pick:not(:disabled)').first.click()
        while page.locator("text=See all characters").count():
            page.locator("text=See all characters").first.click()
        check("player", "#player-next")
        _next(page)
    _title(page, "Look right?")
    page.click("#finish-details summary")
    check("review", "#save-cup-btn")

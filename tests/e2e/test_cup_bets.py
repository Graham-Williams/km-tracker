"""End-to-end: Start Cup leads to the "Any bets?" step; bets saved there follow
the cup to the race page, the completion form and history, and the bets pages
and boxes behave on a phone."""

import pytest

from tests.e2e.test_phone_layout import (
    BREAKABLE_ROSTER,
    LONG_BETS,
    WIDE_FONT_CSS,
    _assert_fits,
    _assert_text_controls_at_least_16px,
    _seed_completed_cup,
    _seed_players,
    _session_page,
)

BETS = "Alice beats Bob by 10+\nLoser buys pizza"


def _create_player(page, base_url, name):
    page.goto(f"{base_url}/players")
    page.fill('input[name="name"]', name)
    page.click('button[type="submit"]')


def _play_to_completion(page):
    for i in range(4):
        page.click("#spin-btn")
        page.locator("#wheel-label.visible").wait_for(timeout=10000)
        page.locator("#next-race-btn, #complete-btn").first.click()
        if i < 3:
            page.locator(f"text=Race {i + 2} of 4").wait_for(timeout=10000)
        else:
            page.wait_for_url("**/complete", timeout=10000)
    page.locator("#cup-form").wait_for(timeout=10000)


def _start_cup(page, base_url):
    """Start Cup from the setup page (which has no bets box) and land on the
    bets step."""
    page.goto(f"{base_url}/cup-session/new")
    assert page.locator('textarea[name="bets"]').count() == 0
    page.click('button[type="submit"]')
    page.wait_for_url("**/cup-session/*/bets")
    assert page.locator("h1").inner_text() == "Any bets?"


def test_bets_follow_the_cup_from_start_to_history(page, base_url):
    page.add_init_script(
        "try { localStorage.setItem('km-skip-anim', '1'); } catch (e) {}"
    )
    _create_player(page, base_url, "Alice")
    _create_player(page, base_url, "Bob")

    _start_cup(page, base_url)
    page.fill("#cup-bets", BETS)
    page.click("#save-bets-btn")
    page.wait_for_url("**/cup-session/*")
    race_url = page.url

    # Race page: read-only, labelled, line breaks kept, with an Edit link.
    block = page.locator("#cup-bets")
    assert block.is_visible()
    assert block.locator(".section-heading").inner_text().strip().lower() == "bets"
    assert page.locator(".cup-bets-text").inner_text() == BETS
    assert page.locator("#cup-bets textarea, #cup-bets input").count() == 0

    # Edit mid-cup: back to the bets page, prefilled, and back to the race.
    page.click("#edit-bets-link")
    page.wait_for_url("**/cup-session/*/bets")
    assert page.locator("#cup-bets").input_value() == BETS
    page.fill("#cup-bets", BETS + "\nCarol joins the pizza bet")
    page.click("#save-bets-btn")
    page.wait_for_url(race_url)
    assert page.locator(".cup-bets-text").inner_text() == BETS + "\nCarol joins the pizza bet"
    page.click("#edit-bets-link")
    page.fill("#cup-bets", BETS)
    page.click("#save-bets-btn")
    page.wait_for_url(race_url)

    _play_to_completion(page)

    # Completion: prefilled and editable.
    box = page.locator("#cup-bets")
    assert box.input_value() == BETS
    box.fill(BETS + "\nAlice did it")
    scores = page.locator('input[name="scores[]"]')
    scores.nth(0).fill("100")
    scores.nth(1).fill("80")
    page.locator('#cup-form button[type="submit"]').click()

    # History: its own labelled line, separate from notes.
    page.wait_for_url("**/cups")
    line = page.locator(".cup-bets-meta")
    assert line.count() == 1
    assert line.inner_text() == "Bets: " + BETS + "\nAlice did it"


def test_skipping_the_bets_step_goes_straight_to_the_wheel(page, base_url):
    _create_player(page, base_url, "Alice")
    _start_cup(page, base_url)
    skip = page.locator("#skip-bets-link")
    assert skip.inner_text() == "No bets — start racing"
    skip.click()
    page.wait_for_url("**/cup-session/*")
    assert page.locator("#spin-btn").is_visible()
    assert page.locator("#cup-bets").count() == 0


# --- Phone layout -------------------------------------------------------------


def _visible_bets_box(page):
    box = page.locator("#cup-bets")
    assert box.is_visible()
    size = page.evaluate(
        "() => parseFloat(getComputedStyle(document.getElementById('cup-bets')).fontSize)"
    )
    assert size >= 16, f"bets box is {size}px (iOS zooms on focus)"


@pytest.mark.parametrize("width", [320, 390])
def test_bets_boxes_on_the_forms_fit_a_phone(page, base_url, _server, width):
    """The bets textarea on every form that has one is at least 16px and the
    form still fits, with long bets typed in."""
    db = _server["db_path"]
    players = _seed_players(db)
    cup_id, _ = _seed_completed_cup(db, players, "wii")
    page.set_viewport_size({"width": width, "height": 844})
    for path in ("/cups/new", f"/cups/{cup_id}/edit"):
        page.goto(f"{base_url}{path}")
        page.add_style_tag(content=WIDE_FONT_CSS)
        _visible_bets_box(page)
        page.fill("#cup-bets", LONG_BETS)
        _assert_text_controls_at_least_16px(page)
        _assert_fits(page, f"{path} with long bets")


BETS_PAGE_JS = """
() => Array.from(document.querySelectorAll('.bets-action')).map(el => {
    const r = el.getBoundingClientRect();
    const form = document.getElementById('bets-form');
    const cs = getComputedStyle(form);
    const inner = form.clientWidth - parseFloat(cs.paddingLeft) - parseFloat(cs.paddingRight);
    return {id: el.id, height: r.height, width: r.width, inner: inner,
            font: parseFloat(getComputedStyle(el).fontSize),
            clipped: el.scrollWidth > el.clientWidth};
})
"""


@pytest.mark.parametrize("width", [320, 390, 1280])
def test_bets_page_fits_with_big_buttons(page, base_url, _server, width):
    """Prefilled with long bets (line breaks plus a long unbroken token): no
    sideways scroll, a 16px box, and two full-width buttons at least 64px tall."""
    path = _session_page("wii", 0)(_server["db_path"]) + "/bets"
    page.set_viewport_size({"width": width, "height": 844})
    page.goto(f"{base_url}{path}")
    page.add_style_tag(content=WIDE_FONT_CSS)
    _visible_bets_box(page)
    assert page.locator("#cup-bets").input_value() == LONG_BETS
    _assert_text_controls_at_least_16px(page)
    _assert_fits(page, "bets page with long bets")
    buttons = page.evaluate(BETS_PAGE_JS)
    assert [b["id"] for b in buttons] == ["save-bets-btn", "skip-bets-link"]
    for b in buttons:
        assert b["height"] >= 64, b
        assert b["font"] >= 20, b
        assert b["width"] >= b["inner"] - 1, b
        assert not b["clipped"], b


# Not 320px: with the wide font, the pure-cup completion page's photo buttons
# already overflow there, with or without bets (a separate, existing gap).
@pytest.mark.parametrize("width", [360, 390])
def test_bets_box_on_the_completion_page_fits_a_phone(page, base_url, _server, width):
    """The completion page is prefilled with the cup's long bets. (Seeded with
    BREAKABLE_ROSTER: a single-word 30-character name is a known, separate
    overflow on the pure-cup completion page, see test_phone_layout.)"""
    path = _session_page("mk8dx", 4, complete=True, roster=BREAKABLE_ROSTER)(
        _server["db_path"]
    )
    page.set_viewport_size({"width": width, "height": 844})
    page.goto(f"{base_url}{path}")
    page.add_style_tag(content=WIDE_FONT_CSS)
    _visible_bets_box(page)
    assert page.locator("#cup-bets").input_value() == LONG_BETS
    _assert_fits(page, "completion page with long bets")


@pytest.mark.parametrize("width", [320, 390, 1280])
def test_long_bets_wrap_on_the_race_page(page, base_url, _server, width):
    path = _session_page("wii", 1)(_server["db_path"])
    page.set_viewport_size({"width": width, "height": 844})
    page.goto(f"{base_url}{path}")
    page.add_style_tag(content=WIDE_FONT_CSS)
    text = page.locator(".cup-bets-text")
    assert text.inner_text() == LONG_BETS
    card = page.evaluate(
        """() => {
            const el = document.querySelector('.cup-bets-text');
            const t = el.getBoundingClientRect();
            const c = document.getElementById('cup-bets').getBoundingClientRect();
            return [el.scrollWidth <= el.clientWidth, t.right <= c.right + 0.5];
        }"""
    )
    assert card == [True, True], "bets text spills out of its card"
    _assert_fits(page, "race page with long bets")


@pytest.mark.parametrize("width", [320, 390, 1280])
def test_long_bets_wrap_in_history(page, base_url, _server, width):
    db = _server["db_path"]
    players = _seed_players(db)
    _seed_completed_cup(db, players, "wii")
    page.set_viewport_size({"width": width, "height": 844})
    page.goto(f"{base_url}/cups")
    page.add_style_tag(content=WIDE_FONT_CSS)
    line = page.locator(".cup-bets-meta")
    assert line.inner_text() == "Bets: " + LONG_BETS
    inside = page.evaluate(
        """() => {
            // The row clips its overflow, so measure the text itself: it must
            // fit its own box, and that box must sit inside the row.
            const el = document.querySelector('.cup-bets-meta');
            const b = el.getBoundingClientRect();
            const li = el.closest('.list-item').getBoundingClientRect();
            return el.scrollWidth <= el.clientWidth && b.right <= li.right + 0.5;
        }"""
    )
    assert inside, "bets line spills out of its history row"
    _assert_fits(page, "/cups with long bets")

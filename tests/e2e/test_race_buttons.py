"""End-to-end: the race page's two big action buttons.

Before a course lands the page offers exactly one thing to press, a big Spin
button; Half Veto and Next Race are not shown. Once a course lands (spin or
manual override) Spin goes away and Half Veto + Next Race take its place.
Anything that throws the course away (a voto, a successful half veto) goes
back to Spin.

Next Race (and Complete Cup on the last race) posts straight away, with no
confirmation step, and only once however fast it is tapped (#97).

Sessions are seeded straight into the DB and instant mode (skip-animations)
is switched on before the page loads, so a landing takes milliseconds rather
than the 4-5.5s spin.
"""

from playwright.sync_api import expect

from db import get_connection
from maps import courses_for

SKIP_ANIM = "try { localStorage.setItem('km-skip-anim', '1'); } catch (e) {}"


def _seed_session(db_path, races=0, edition="wii", players=("Alice", "Bob")):
    """An in-progress cup with `races` distinct courses played."""
    conn = get_connection(db_path)
    cup_id = conn.execute(
        "INSERT INTO cups (date, status, game_edition) "
        "VALUES ('2026-09-02 20:00:00', 'in_progress', ?)",
        (edition,),
    ).lastrowid
    for name in players:
        pid = conn.execute(
            "INSERT INTO players (name, has_line, line) VALUES (?, 0, 0)", (name,)
        ).lastrowid
        conn.execute(
            "INSERT INTO cup_players (cup_id, player_id) VALUES (?, ?)", (cup_id, pid)
        )
    for n, course in enumerate(courses_for(edition)[:races], start=1):
        conn.execute(
            "INSERT INTO races (cup_id, race_number, map) VALUES (?, ?, ?)",
            (cup_id, n, course),
        )
    conn.commit()
    conn.close()
    return cup_id


def _open(page, base_url, _server, races=0):
    cup_id = _seed_session(_server["db_path"], races)
    page.add_init_script(SKIP_ANIM)
    page.goto(f"{base_url}/cup-session/{cup_id}")
    return cup_id


def _land(page):
    page.click("#spin-btn")
    page.locator("#wheel-label.visible").wait_for(timeout=5000)


def _expect_spin_state(page):
    expect(page.locator("#spin-btn")).to_be_visible()
    expect(page.locator("#spin-btn")).to_be_enabled()
    expect(page.locator("#half-veto-btn")).to_be_hidden()
    expect(page.locator("#next-race-btn, #complete-btn")).to_be_hidden()


def _expect_landed_state(page):
    expect(page.locator("#spin-btn")).to_be_hidden()
    expect(page.locator("#half-veto-btn")).to_be_visible()
    expect(page.locator("#half-veto-btn")).to_be_enabled()
    action = page.locator("#next-race-btn, #complete-btn")
    expect(action).to_be_visible()
    expect(action).to_be_enabled()


def test_before_a_course_lands_only_spin_is_offered(page, base_url, _server):
    _open(page, base_url, _server)
    _expect_spin_state(page)


def test_a_landed_course_swaps_spin_for_half_veto_and_next_race(page, base_url, _server):
    _open(page, base_url, _server)
    _land(page)
    _expect_landed_state(page)
    expect(page.locator("#next-race-btn")).to_have_text("Next Race")


def test_manual_override_lands_in_the_two_button_state(page, base_url, _server):
    _open(page, base_url, _server)
    page.select_option("#manual-override", "0")
    page.locator("#wheel-label.visible").wait_for(timeout=5000)
    _expect_landed_state(page)


def test_voto_goes_back_to_spin(page, base_url, _server):
    _open(page, base_url, _server)
    _land(page)
    page.click("#voto-btn")
    page.click("#voto-confirm-btn")
    expect(page.locator("#voto-remaining")).to_have_text("3")
    _expect_spin_state(page)


def test_successful_half_veto_goes_back_to_spin(page, base_url, _server):
    """The coin flip is random server-side, so its answer is fixed here."""
    _open(page, base_url, _server)
    page.route(
        "**/half-veto",
        lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body='{"success": true, "remaining": 1}',
        ),
    )
    _land(page)
    page.click("#half-veto-btn")
    page.locator("#player-picker li").first.click()
    page.click("#coin-ok-btn")
    _expect_spin_state(page)


def test_failed_half_veto_keeps_the_course_and_both_buttons(page, base_url, _server):
    _open(page, base_url, _server)
    page.route(
        "**/half-veto",
        lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body='{"success": false, "remaining": 1}',
        ),
    )
    _land(page)
    page.click("#half-veto-btn")
    page.locator("#player-picker li").first.click()
    page.click("#coin-ok-btn")
    _expect_landed_state(page)


def test_next_race_posts_once_on_a_double_tap_with_no_confirmation(page, base_url, _server):
    """A double tap fires exactly one POST, both buttons lock while it is in
    flight, no modal opens, and the page advances to race 2 (#97)."""
    _open(page, base_url, _server)
    posts = []
    page.on(
        "request",
        lambda r: posts.append(r.url) if r.method == "POST" and r.url.endswith("/next-race") else None,
    )
    held = []
    page.route("**/next-race", lambda route: held.append(route))
    _land(page)

    page.dblclick("#next-race-btn")
    page.wait_for_timeout(300)
    assert len(held) == 1, f"expected one in-flight next-race POST, got {len(held)}"
    expect(page.locator("#next-race-btn")).to_be_disabled()
    expect(page.locator("#half-veto-btn")).to_be_disabled()
    expect(page.locator(".modal-overlay.active")).to_have_count(0)
    expect(page.locator("#next-race-modal")).to_have_count(0)

    held[0].continue_()
    page.locator(".page-subtitle", has_text="Race 2 of 4").wait_for(timeout=10000)
    assert len(posts) == 1


def test_complete_cup_goes_straight_to_score_entry(page, base_url, _server):
    cup_id = _open(page, base_url, _server, races=3)
    expect(page.locator(".page-subtitle")).to_contain_text("Race 4 of 4")
    _land(page)
    expect(page.locator("#complete-btn")).to_have_text("Complete Cup")
    page.click("#complete-btn")
    page.wait_for_url(f"**/cup-session/{cup_id}/complete", timeout=5000)
    page.locator("#cup-form").wait_for(timeout=5000)


def test_next_race_is_re_enabled_when_the_page_is_shown_again(page, base_url, _server):
    """Back/forward cache and Firefox's form-state restore can bring the race
    page back with Next Race still disabled from the POST that navigated away
    (#97). Every pageshow re-enables the landed course's buttons."""
    _open(page, base_url, _server)
    _land(page)
    page.evaluate(
        "document.getElementById('next-race-btn').disabled = true;"
        "document.getElementById('half-veto-btn').disabled = true;"
    )
    page.evaluate("window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted: true}))")
    expect(page.locator("#next-race-btn")).to_be_enabled()
    expect(page.locator("#half-veto-btn")).to_be_enabled()


# --- The landed course's name, inside the action bar ---------------------------
#
# With no confirmation step, the bar itself says what Next Race will record: on
# a phone the wheel can be below the fold, so the name sits right above Half
# Veto / Next Race.

LANDED = "#race-actions #race-landed"


def _expect_landed_name(page, text):
    landed = page.locator(LANDED)
    expect(landed).to_be_visible()
    expect(landed).to_contain_text(text)


def test_the_bar_names_the_course_a_spin_landed_on(page, base_url, _server):
    _open(page, base_url, _server)
    expect(page.locator(LANDED)).to_have_count(1)
    expect(page.locator(LANDED)).to_be_hidden()
    _land(page)
    _expect_landed_name(page, page.locator("#wheel-label").text_content())


def test_the_bar_names_a_manual_override(page, base_url, _server):
    _open(page, base_url, _server)
    page.select_option("#manual-override", "0")
    page.locator("#wheel-label.visible").wait_for(timeout=5000)
    _expect_landed_name(page, courses_for("wii")[0] + " (1)")


def test_the_course_name_leaves_the_bar_after_a_voto(page, base_url, _server):
    _open(page, base_url, _server)
    _land(page)
    page.click("#voto-btn")
    page.click("#voto-confirm-btn")
    expect(page.locator("#voto-remaining")).to_have_text("3")
    expect(page.locator(LANDED)).to_have_count(1)
    expect(page.locator(LANDED)).to_be_hidden()


def test_the_course_name_is_hidden_while_the_wheel_turns(page, base_url, _server):
    """Animated spin (no instant mode): it runs at least 4s, so right after the
    tap the name must not be up, and it appears when the wheel stops."""
    cup_id = _seed_session(_server["db_path"])
    page.goto(f"{base_url}/cup-session/{cup_id}")
    page.click("#spin-btn")
    page.wait_for_timeout(500)
    expect(page.locator(LANDED)).to_have_count(1)
    expect(page.locator(LANDED)).to_be_hidden()
    page.locator("#wheel-label.visible").wait_for(timeout=10000)
    _expect_landed_name(page, page.locator("#wheel-label").text_content())

    # A manual override re-spins the wheel: the old name goes while it turns.
    page.select_option("#manual-override", "0")
    page.wait_for_timeout(500)
    expect(page.locator(LANDED)).to_be_hidden()
    expect(page.locator("#wheel-label.visible")).to_have_count(0)
    expect(page.locator(LANDED)).to_be_visible(timeout=10000)
    _expect_landed_name(page, courses_for("wii")[0] + " (1)")


# --- Taps that land on a button that wasn't there a moment ago ------------------


def _next_race_posts(page):
    posts = []
    page.on(
        "request",
        lambda r: posts.append(r.url) if r.method == "POST" and r.url.endswith("/next-race") else None,
    )
    return posts


def _races_recorded(db_path):
    conn = get_connection(db_path)
    n = conn.execute("SELECT count(*) FROM races").fetchone()[0]
    conn.close()
    return n


def test_a_double_tap_on_spin_never_records_a_race(page, base_url, _server):
    """In instant mode the course lands the moment /spin answers and Next Race
    takes Spin's place under the finger, so the second tap of a double tap
    used to record the race. Next Race ignores taps (and shows disabled) for
    a moment after it appears, then works normally. Phone size: the sticky
    bar grows upward, so Next Race lands right where Spin was."""
    page.set_viewport_size({"width": 375, "height": 667})
    _open(page, base_url, _server)
    posts = _next_race_posts(page)
    held = []
    page.route("**/spin", lambda route: held.append(route))

    box = page.locator("#spin-btn").bounding_box()
    x, y = box["x"] + box["width"] * 0.75, box["y"] + box["height"] / 2
    page.mouse.click(x, y)
    page.wait_for_timeout(100)
    assert len(held) == 1
    held[0].continue_()
    page.locator("#wheel-label.visible").wait_for(timeout=5000)

    # The second tap of the double tap, on the same spot, now over Next Race.
    # (A disabled .btn has pointer-events: none, so check its box, not
    # elementFromPoint.)
    nb = page.locator("#next-race-btn").bounding_box()
    assert nb["x"] <= x <= nb["x"] + nb["width"] and nb["y"] <= y <= nb["y"] + nb["height"]
    expect(page.locator("#next-race-btn")).to_be_disabled()
    page.mouse.click(x, y)
    page.wait_for_timeout(300)
    assert posts == []

    # A deliberate tap a moment later still records the race.
    expect(page.locator("#next-race-btn")).to_be_enabled(timeout=2000)
    page.mouse.click(x, y)
    page.locator(".page-subtitle", has_text="Race 2 of 4").wait_for(timeout=10000)
    assert len(posts) == 1
    assert _races_recorded(_server["db_path"]) == 1


def _hold(page, pattern):
    held = []
    page.route(pattern, lambda route: held.append(route))
    return held


def _wait_held(page, held):
    for _ in range(50):
        if held:
            return held[0]
        page.wait_for_timeout(20)
    raise AssertionError("request never sent")


def _fulfill_json(route, body, status=200):
    route.fulfill(status=status, content_type="application/json", body=body)


def test_next_race_is_locked_while_a_voto_is_in_flight(page, base_url, _server):
    _open(page, base_url, _server)
    page.on("dialog", lambda d: d.accept())
    _land(page)
    expect(page.locator("#next-race-btn")).to_be_enabled()
    held = _hold(page, "**/voto")

    page.click("#voto-btn")
    page.click("#voto-confirm-btn")
    route = _wait_held(page, held)
    expect(page.locator("#next-race-btn")).to_be_disabled()

    # The server refuses: the course still stands, so Next Race comes back.
    _fulfill_json(route, '{"error": "No votoes left"}', status=400)
    expect(page.locator("#next-race-btn")).to_be_enabled()
    expect(page.locator("#next-race-btn")).to_be_visible()


def test_next_race_is_locked_while_a_half_veto_is_in_flight(page, base_url, _server):
    _open(page, base_url, _server)
    page.on("dialog", lambda d: d.accept())
    _land(page)
    held = _hold(page, "**/half-veto")

    # A failed coin flip: locked until the reply, then usable again.
    page.click("#half-veto-btn")
    page.locator("#player-picker li").first.click()
    route = _wait_held(page, held)
    expect(page.locator("#next-race-btn")).to_be_disabled()
    _fulfill_json(route, '{"success": false, "remaining": 1}')
    page.click("#coin-ok-btn")
    expect(page.locator("#next-race-btn")).to_be_enabled()

    # A refused half veto: same.
    held.clear()
    page.click("#half-veto-btn")
    page.locator("#player-picker li").first.click()
    route = _wait_held(page, held)
    expect(page.locator("#next-race-btn")).to_be_disabled()
    _fulfill_json(route, '{"error": "No half vetoes left"}', status=400)
    expect(page.locator("#next-race-btn")).to_be_enabled()


def test_spin_recovers_from_a_failed_request(page, base_url, _server):
    """A 500 HTML page (r.json() rejects) or a dropped connection must not
    leave Spin disabled for good."""
    _open(page, base_url, _server)
    dialogs = []
    page.on("dialog", lambda d: (dialogs.append(d.message), d.accept()))

    page.route(
        "**/spin",
        lambda route: route.fulfill(status=500, content_type="text/html",
                                    body="<html><body>Internal Server Error</body></html>"),
    )
    page.click("#spin-btn")
    expect(page.locator("#spin-btn")).to_be_enabled()
    expect(page.locator("#next-race-btn")).to_be_hidden()
    assert len(dialogs) == 1

    page.unroute("**/spin")
    page.route("**/spin", lambda route: route.abort())
    page.click("#spin-btn")
    expect(page.locator("#spin-btn")).to_be_enabled()
    assert len(dialogs) == 2

    # And it still works once the network does.
    page.unroute("**/spin")
    _land(page)
    _expect_landed_state(page)


# --- Modals closing over Next Race -------------------------------------------------

SIX_PLAYERS = ("Alice", "Bob", "Carol", "Dave", "Eve", "Frank")


def test_a_double_tap_on_a_modal_button_never_records_a_race(browser, base_url, _server):
    """On a small phone the Half Veto modal's Cancel sits over Next Race, so
    the second tap of a double tap on Cancel used to land on Next Race. Every
    modal close re-arms Next Race's short ignore window."""
    ctx = browser.new_context(viewport={"width": 320, "height": 568}, has_touch=True)
    try:
        page = ctx.new_page()
        cup_id = _seed_session(_server["db_path"], players=SIX_PLAYERS)
        page.add_init_script(SKIP_ANIM)
        page.goto(f"{base_url}/cup-session/{cup_id}")
        posts = _next_race_posts(page)
        _land(page)
        # Well past the landing grace, so only the modal close can protect it.
        page.wait_for_timeout(800)
        expect(page.locator("#next-race-btn")).to_be_enabled()

        page.locator("#half-veto-btn").tap()
        cancel = page.locator("#half-veto-modal .modal-buttons .btn-secondary")
        expect(cancel).to_be_visible()
        box = cancel.bounding_box()
        nb = page.locator("#next-race-btn").bounding_box()
        # Tap the middle of where Cancel and Next Race overlap.
        left, right = max(box["x"], nb["x"]), min(box["x"] + box["width"], nb["x"] + nb["width"])
        top, bottom = max(box["y"], nb["y"]), min(box["y"] + box["height"], nb["y"] + nb["height"])
        assert left < right and top < bottom, ("repro needs Cancel over Next Race", box, nb)
        x, y = (left + right) / 2, (top + bottom) / 2

        page.touchscreen.tap(x, y)
        page.wait_for_timeout(150)
        page.touchscreen.tap(x, y)
        page.wait_for_timeout(500)
        assert posts == []
        expect(page.locator("#half-veto-modal.active")).to_have_count(0)
        # And it comes back for a deliberate tap.
        expect(page.locator("#next-race-btn")).to_be_enabled(timeout=2000)
        assert _races_recorded(_server["db_path"]) == 0
    finally:
        ctx.close()


def test_the_half_veto_modal_fits_a_landscape_phone(page, base_url, _server):
    """568x320 with six players: the modal is capped at the viewport and
    scrolls inside, so every player row (and Cancel) can be reached."""
    page.set_viewport_size({"width": 568, "height": 320})
    cup_id = _seed_session(_server["db_path"], players=SIX_PLAYERS)
    page.add_init_script(SKIP_ANIM)
    page.goto(f"{base_url}/cup-session/{cup_id}")
    _land(page)
    page.click("#half-veto-btn")
    expect(page.locator("#half-veto-modal.active")).to_be_visible()

    rect = page.evaluate(
        """() => { const r = document.querySelector('#half-veto-modal .modal').getBoundingClientRect();
                   return {top: r.top, bottom: r.bottom, h: innerHeight}; }"""
    )
    assert rect["top"] >= 0 and rect["bottom"] <= rect["h"], rect

    unreachable = page.evaluate(
        """() => Array.from(document.querySelectorAll(
                '#half-veto-modal .player-picker li, #half-veto-modal .modal-buttons .btn'))
            .filter(el => {
                el.scrollIntoView({block: 'nearest'});
                const r = el.getBoundingClientRect();
                const hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
                return !(hit && (hit === el || el.contains(hit)));
            })
            .map(el => el.textContent.trim())"""
    )
    assert unreachable == [], f"modal rows out of reach: {unreachable}"

from db import get_connection


def _setup_cup_with_player(page, base_url):
    """Create players and a cup via the UI so standalone scores can reference them."""
    page.goto(f"{base_url}/players")
    page.fill('input[name="name"]', "Alice")
    page.click('button[type="submit"]')
    page.fill('input[name="name"]', "Bob")
    page.click('button[type="submit"]')
    page.goto(f"{base_url}/cups/new")
    page.locator('.score-row:not(.removed) input[name="scores[]"]').nth(0).fill("100")
    page.locator('.score-row:not(.removed) input[name="scores[]"]').nth(1).fill("80")
    page.click('button[type="submit"]')


def test_scores_page_empty_state(page, base_url):
    page.goto(f"{base_url}/scores")
    assert page.locator("text=No scores yet").is_visible()


def test_scores_page_shows_scores(page, base_url):
    _setup_cup_with_player(page, base_url)
    page.goto(f"{base_url}/scores")
    assert page.locator("text=Alice").is_visible()
    assert page.locator("text=Bob").is_visible()


def test_create_standalone_score(page, base_url):
    """Add a standalone score to a live (in-progress) cup via the standalone form.

    Standalone scores may only be written to an in-progress cup (issue #40 —
    writing into a completed cup corrupts its finalized standings), so this test
    targets a live cup session rather than a completed direct cup.
    """
    # Create players Alice, Bob and Carol.
    page.goto(f"{base_url}/players")
    page.fill('input[name="name"]', "Alice")
    page.click('button[type="submit"]')
    page.fill('input[name="name"]', "Bob")
    page.click('button[type="submit"]')
    page.fill('input[name="name"]', "Carol")
    page.click('button[type="submit"]')
    # Start a live cup session (with no earlier cup, every player is pre-checked).
    page.goto(f"{base_url}/cup-session/new")
    page.click('button[type="submit"]')
    # Get the in-progress cup_id and Carol's player_id from the DB.
    conn = get_connection()
    cup = conn.execute(
        "SELECT id FROM cups WHERE status = 'in_progress' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    carol = conn.execute("SELECT id FROM players WHERE name = 'Carol'").fetchone()
    conn.close()
    # Create standalone score against the live cup.
    page.goto(f"{base_url}/scores")
    page.fill('input[name="cup_id"]', str(cup["id"]))
    page.fill('input[name="player_id"]', str(carol["id"]))
    page.fill('input[name="score"]', "99")
    page.click('button[type="submit"]')
    assert page.locator(".score-item", has_text="Carol").is_visible()


def _live_cup_with_standalone_score(page, base_url):
    """Alice and Bob in a live cup, with a standalone score of 50 for Alice.

    The raw score editor only changes scores on an in-progress cup (#63); a
    finished cup's scores are edited through /cups/<id>/edit.
    """
    page.goto(f"{base_url}/players")
    page.fill('input[name="name"]', "Alice")
    page.click('button[type="submit"]')
    page.fill('input[name="name"]', "Bob")
    page.click('button[type="submit"]')
    page.goto(f"{base_url}/cup-session/new")
    page.click('button[type="submit"]')
    conn = get_connection()
    cup = conn.execute(
        "SELECT id FROM cups WHERE status = 'in_progress' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    alice = conn.execute("SELECT id FROM players WHERE name = 'Alice'").fetchone()
    conn.close()
    page.goto(f"{base_url}/scores")
    page.fill('input[name="cup_id"]', str(cup["id"]))
    page.fill('input[name="player_id"]', str(alice["id"]))
    page.fill('input[name="score"]', "50")
    page.click('button[type="submit"]')


def test_edit_standalone_score(page, base_url):
    _live_cup_with_standalone_score(page, base_url)
    page.goto(f"{base_url}/scores")
    page.locator(".score-item", has_text="Alice").locator("text=Edit").click()
    assert page.locator("text=Edit Score").is_visible()
    page.fill('input[name="score"]', "200")
    page.click('button[type="submit"]')
    # Should redirect back to scores page with updated value
    assert page.locator("text=200").is_visible()


def test_delete_standalone_score(page, base_url):
    _live_cup_with_standalone_score(page, base_url)
    page.goto(f"{base_url}/scores")
    count_before = page.locator(".score-item").count()
    page.locator(".score-item", has_text="Alice").locator("button.delete").click()
    page.wait_for_load_state()
    assert page.locator(".score-item").count() == count_before - 1


def test_editing_a_completed_cups_score_is_refused(page, base_url):
    _setup_cup_with_player(page, base_url)
    page.goto(f"{base_url}/scores")
    page.locator(".score-item", has_text="Alice").locator("text=Edit").click()
    page.fill('input[name="score"]', "200")
    page.click('button[type="submit"]')
    assert page.locator("text=currently in progress").is_visible()
    assert page.locator(".score-item", has_text="Alice").locator("text=200").count() == 0

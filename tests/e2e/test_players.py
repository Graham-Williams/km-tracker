import pytest

from db import get_connection


def test_players_page_empty_state(page, base_url):
    page.goto(f"{base_url}/players")
    assert page.locator("text=No players yet").is_visible()


def test_create_player(page, base_url):
    page.goto(f"{base_url}/players")
    page.fill('input[name="name"]', "Alice")
    page.click('button[type="submit"]')
    assert page.locator("text=Alice").is_visible()
    assert not page.locator("text=No players yet").is_visible()


def test_create_player_with_line(page, base_url):
    page.goto(f"{base_url}/players")
    page.fill('input[name="name"]', "Alice")
    page.check('input[name="has_line"]')
    page.click('button[type="submit"]')
    # Player created with has_line — line shows as (+0)
    assert page.locator("text=(+0)").is_visible()


def test_player_forms_offer_only_the_line_checkbox(page, base_url):
    """The "Default on new cups" checkbox is retired: new cups copy the last cup's roster."""
    page.goto(f"{base_url}/players")
    assert page.locator('form.card input[type="checkbox"]').evaluate_all(
        "els => els.map(el => el.name)"
    ) == ["has_line"]
    page.fill('input[name="name"]', "Alice")
    page.click('button[type="submit"]')
    assert page.locator(".player-item .badge").count() == 0
    page.click("text=Edit")
    assert page.locator('form.card input[type="checkbox"]').evaluate_all(
        "els => els.map(el => el.name)"
    ) == ["has_line"]


def test_create_duplicate_player_shows_error(page, base_url):
    page.goto(f"{base_url}/players")
    page.fill('input[name="name"]', "Alice")
    page.click('button[type="submit"]')
    page.fill('input[name="name"]', "Alice")
    page.click('button[type="submit"]')
    assert page.locator("text=already exists").is_visible()


def test_edit_player_name(page, base_url):
    page.goto(f"{base_url}/players")
    page.fill('input[name="name"]', "Alice")
    page.click('button[type="submit"]')
    page.click("text=Edit")
    page.fill('input[name="name"]', "Alicia")
    page.click('button[type="submit"]')
    assert page.locator("text=Alicia").is_visible()


def test_edit_player_toggle_has_line(page, base_url):
    page.goto(f"{base_url}/players")
    page.fill('input[name="name"]', "Alice")
    page.click('button[type="submit"]')
    page.click("text=Edit")
    # Enable line
    page.check('input[name="has_line"]')
    page.fill('input[name="line"]', "7")
    page.click('button[type="submit"]')
    assert page.locator("text=(+7)").is_visible()
    # Now disable line
    page.click("text=Edit")
    page.uncheck('input[name="has_line"]')
    page.click('button[type="submit"]')
    assert not page.locator("text=(+7)").is_visible()


def test_delete_player(page, base_url):
    page.goto(f"{base_url}/players")
    page.fill('input[name="name"]', "Alice")
    page.click('button[type="submit"]')
    assert page.locator("text=Alice").is_visible()
    page.click("button.delete")
    assert page.locator("text=No players yet").is_visible()


def test_delete_player_after_cup_deleted(page, base_url):
    """Player can be deleted once all their cups are soft-deleted."""
    page.goto(f"{base_url}/players")
    page.fill('input[name="name"]', "Alice")
    page.click('button[type="submit"]')
    # Create a cup with a score
    page.goto(f"{base_url}/cups/new")
    page.locator('.score-row:not(.removed) input[name="scores[]"]').first.fill("100")
    page.click('button[type="submit"]')
    # Delete the cup
    page.on("dialog", lambda dialog: dialog.accept())
    page.click("button.delete")
    # Now delete the player
    page.goto(f"{base_url}/players")
    page.click("button.delete")
    assert page.locator("text=No players yet").is_visible()


def test_create_multiple_players_sorted(page, base_url):
    page.goto(f"{base_url}/players")
    page.fill('input[name="name"]', "Charlie")
    page.click('button[type="submit"]')
    page.fill('input[name="name"]', "Alice")
    page.click('button[type="submit"]')
    page.fill('input[name="name"]', "Bob")
    page.click('button[type="submit"]')
    # Players should be sorted alphabetically
    names = page.locator(".player-name").all_text_contents()
    assert names == ["Alice", "Bob", "Charlie"]


# --- Player names in the cup forms' inline JS (#87) ---

# Breaks a quoted JS string (newline, U+2028) and would run if the name ever
# reached innerHTML unescaped.
HOSTILE_NAME = 'Toad\nJr <img src=x onerror="window.__xss=1">'


def _seed_cup_with_one_player(db_path, hostile_name):
    """A finished cup holding only Alice, so the hostile player is the one the
    "Add a player" select offers. Returns (cup_id, hostile_player_id)."""
    conn = get_connection(db_path)
    alice = conn.execute("INSERT INTO players (name) VALUES ('Alice')").lastrowid
    hostile = conn.execute("INSERT INTO players (name) VALUES (?)", (hostile_name,)).lastrowid
    cup_id = conn.execute(
        "INSERT INTO cups (date, status, game_edition) VALUES ('2026-09-01 20:00:00', 'completed', 'wii')"
    ).lastrowid
    conn.execute(
        "INSERT INTO scores (cup_id, player_id, score, line, line_score) VALUES (?, ?, 50, 0, 50)",
        (cup_id, alice),
    )
    conn.commit()
    conn.close()
    return cup_id, hostile


@pytest.mark.parametrize("path", ["/cups/new", "/cups/{cup_id}/edit", "/cup-session/new"])
def test_hostile_player_name_keeps_the_cup_forms_working(page, base_url, _server, path):
    cup_id, hostile = _seed_cup_with_one_player(_server["db_path"], HOSTILE_NAME)
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto(base_url + path.format(cup_id=cup_id))

    # The inline script ran: it filled the select with the other player.
    page.select_option("#add-player-select", value=str(hostile))
    page.click("#add-player-btn")

    added = page.locator(f'[data-player-id="{hostile}"]')
    added.wait_for()
    assert errors == []
    assert page.evaluate("window.__xss") is None
    assert added.locator("img").count() == 0
    assert "onerror" in added.inner_text()

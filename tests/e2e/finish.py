"""Walking the guided cup finish without a photo, for tests about other things."""

from playwright.sync_api import expect


def type_scores(page, *scores):
    """From the photo step to the review step, typing one score per player (or
    a tuple per player on a mixed cup, in console order)."""
    while page.locator("#step-photo").is_visible():
        page.click("#photo-skip-btn")
    for score in scores:
        for k, half in enumerate(score if isinstance(score, tuple) else (score,)):
            page.fill(f"#finish-score-{k}", str(half))
        page.click("#player-next")
    expect(page.locator("#review-title")).to_be_visible()
    # Taps are ignored for a moment after a step change.
    expect(page.locator("#save-cup-btn")).to_be_enabled()


def save_cup(page):
    page.click("#save-cup-btn")
    page.wait_for_url("**/cups")

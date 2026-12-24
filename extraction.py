# Photo score extraction — read a Mario Kart final-standings photo via the
# Claude API (vision + structured outputs) and return the rows on screen.
#
# This module owns the model call so the /extract-scores route (app.py) and the
# dev validation script (scripts/validate_extraction.py) share the exact same
# prompt + schema. The feature is optional: with no ANTHROPIC_API_KEY in the
# environment, extraction_enabled() is False and the app hides the UI.

import json
import os
import threading

import anthropic
from pydantic import BaseModel
from typing import List

EXTRACTION_MODEL = "claude-sonnet-4-6"
EXTRACTION_MAX_TOKENS = 2000
# The longest a read may take in all: connecting, the SDK's own retries and the
# waits between them. gunicorn kills a worker (and the request, unlogged) after
# 30 s, so this has to give up first.
EXTRACTION_TIMEOUT_S = 25
# How much of a reply that isn't even an API message the read log keeps.
MAX_RAW_REPLY_LENGTH = 10000

# What ALWAYS gets read, regardless of edition: every row of the screen.
_PROMPT_READ = (
    "This photo shows a Mario Kart results screen (the end-of-cup or "
    "post-race standings). Extract EVERY row of the standings: the finishing "
    "position, the character name exactly as displayed, and that row's total "
    "points. Include ALL rows — human players and CPU racers alike."
)

# Highlight framing — used ONLY for editions where a reliable human-vs-CPU cue
# exists (Wii). Switch has no such cue, so its prompt omits this entirely.
_PROMPT_HIGHLIGHT_INTRO = (
    "Also mark which rows belong to HUMAN players: set is_highlighted=true "
    "ONLY for a human row (never for a CPU), because only the human players' "
    "scores matter. The human marker is the ROW STYLING described below — it "
    "is independent of finishing position (a human can place anywhere)."
)

# Mario Kart Wii human-vs-CPU cue. From real-photo validation: the ONE
# consistent cue across BOTH Wii results layouts is opaque-bar (human) vs
# translucent (CPU). The two layouts differ only in shape, not in the cue.
_PROMPT_CUES_WII = (
    "This is Mario Kart Wii. The human cue is ONE consistent thing: a HUMAN "
    "player's row is a SOLID, OPAQUE colored bar (e.g. pink, cyan, orange — "
    "the color is per-player, not fixed); a CPU row is SEMI-TRANSPARENT / "
    "TRANSLUCENT, so the background track shows through it. Set "
    "is_highlighted=true for the solid opaque (human) rows and false for the "
    "see-through (CPU) rows.\n"
    "There are TWO possible Wii layouts and they differ ONLY in shape — the "
    "opaque-vs-translucent cue is the same in both:\n"
    "1) A single VERTICAL list of 12 rows (positions 1-12, top to bottom).\n"
    "2) A TWO-COLUMN trophy/credits screen (\"You got Nth place!\", a trophy "
    "in the middle) with positions 1-6 in the LEFT column and 7-12 in the "
    "RIGHT column — read BOTH columns; the human bars are simply shorter "
    "because each row is split across two columns."
)

# Mario Kart 8 Deluxe (Switch): NO reliable human-vs-CPU marker exists, so we
# do NOT attempt highlight detection here. Every Switch row is left
# is_highlighted=false, which routes matching through the character-only
# fallback (naive best-effort, same as Wii's pre-highlight behavior). The photo
# is still saved so we can collect Switch data. Switch highlight-aware auto-fill
# is a deliberate FUTURE follow-up once a real cue is identified.
_PROMPT_SWITCH = (
    "This is Mario Kart 8 Deluxe (Switch). This screen has NO reliable "
    "human-vs-CPU visual marker, so DO NOT try to guess which rows are humans "
    "— leave is_highlighted=false for EVERY row. Just read the position, "
    "character and points for all rows."
)

# Unknown edition: fall back to the Wii opaque-vs-translucent cue (the only
# reliable one) and let the screen dictate.
_PROMPT_CUES_UNKNOWN = (
    "The edition is unknown. If this is a Mario Kart Wii screen, a HUMAN row "
    "is a SOLID OPAQUE colored bar and a CPU row is SEMI-TRANSPARENT / "
    "TRANSLUCENT (the track shows through) — in either the single 12-row list "
    "or the two-column trophy screen (positions 1-6 left, 7-12 right; read "
    "both). Set is_highlighted=true for the opaque (human) rows. If the screen "
    "has no such cue, leave is_highlighted=false for every row."
)
_PROMPT_ROBUSTNESS = (
    "The photo may be dark, glare-washed, or shot at an angle — do your best. "
    "If a value is unreadable, make your best guess from what is visible."
)


def build_extraction_prompt(edition=None):
    """Assemble the edition-specific extraction prompt.

    edition: "wii", "mk8dx", or None/unknown.
      - "wii"   → read all rows + detect the opaque-vs-translucent human cue.
      - "mk8dx" → read all rows only; NO highlight detection (no reliable cue),
                  so matching falls through to character-only (best-effort).
      - None    → read all rows + best-effort (Wii) cue if present.
    """
    if edition == "wii":
        parts = (_PROMPT_READ, _PROMPT_HIGHLIGHT_INTRO, _PROMPT_CUES_WII, _PROMPT_ROBUSTNESS)
    elif edition == "mk8dx":
        # No highlight framing at all — Switch is character-only for now.
        parts = (_PROMPT_READ, _PROMPT_SWITCH, _PROMPT_ROBUSTNESS)
    else:
        parts = (_PROMPT_READ, _PROMPT_HIGHLIGHT_INTRO, _PROMPT_CUES_UNKNOWN, _PROMPT_ROBUSTNESS)
    return "\n\n".join(parts)


# Back-compat default (edition-agnostic) — the route passes an explicit edition.
EXTRACTION_PROMPT = build_extraction_prompt(None)


class StandingsRow(BaseModel):
    position: int
    character: str
    points: int
    is_highlighted: bool = False


class Standings(BaseModel):
    rows: List[StandingsRow]


class ExtractionError(Exception):
    """The Claude API call failed or returned nothing usable."""


def extraction_enabled():
    """Photo extraction is available only when an API key is configured."""
    return bool(os.environ.get("ANTHROPIC_API_KEY"))


def _response_text(response):
    """The model's literal text output (the JSON it wrote), or None."""
    parts = [
        getattr(block, "text", None)
        for block in (getattr(response, "content", None) or [])
    ]
    parts = [p for p in parts if isinstance(p, str)]
    return "".join(parts) if parts else None


def _note_reply(meta, response):
    """Copy what the read log keeps of the model's reply into meta."""
    usage = getattr(response, "usage", None)
    meta["response_id"] = getattr(response, "id", None)
    meta["request_id"] = getattr(response, "_request_id", None)
    meta["stop_reason"] = getattr(response, "stop_reason", None)
    meta["input_tokens"] = getattr(usage, "input_tokens", None)
    meta["output_tokens"] = getattr(usage, "output_tokens", None)
    meta["response_text"] = _response_text(response)


def _note_raw_reply(meta, http_response):
    """The same from the HTTP response, for a reply the SDK couldn't parse (cut
    off at max_tokens, or prose instead of JSON) and so never returned."""
    try:
        text = http_response.text
    except Exception:  # its body never fully arrived
        return
    try:
        _note_reply(meta, anthropic.types.Message.construct(**json.loads(text)))
    except Exception:  # not a message at all, such as a proxy's error page
        meta["response_text"] = text[:MAX_RAW_REPLY_LENGTH]
    meta["request_id"] = http_response.headers.get("request-id")


def _within(seconds, call, give_up):
    """call()'s result or exception, or, once `seconds` are up, give_up() and
    ExtractionError. A thread, because nothing in the SDK bounds the total: its
    `timeout` applies to each attempt (and within it to each read), and it may
    sleep up to a minute between attempts if the API says so."""
    outcome = {}

    def run():
        try:
            outcome["value"] = call()
        except BaseException as e:  # handed to the waiting thread
            outcome["error"] = e

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(seconds)
    if thread.is_alive():
        give_up()
        raise ExtractionError(f"Claude API call gave no answer within {seconds} s")
    if "error" in outcome:
        raise outcome["error"]
    return outcome["value"]


def extract_standings(image_b64, media_type, edition=None, meta=None):
    """Extract standings rows from a base64-encoded photo. Returns a Standings.

    edition ("wii" / "mk8dx" / None) selects the prompt's description of the
    human-vs-CPU visual cue so it can be specific to the screen we expect.

    meta: optional dict, filled in for debugging (the /extract-scores failure
    log): model and prompt_text before the call, then response_id, stop_reason,
    input_tokens, output_tokens and response_text from the response, or
    request_id / status_code when the API call fails. Filled even when this
    raises, so a failed call is still diagnosable. Never holds the key or
    headers.

    Raises ExtractionError on any API failure (network, timeout, rate limit,
    unparsable response) so callers can turn it into a clean 502.
    """
    prompt = build_extraction_prompt(edition)
    if meta is None:
        meta = {}
    meta["model"] = EXTRACTION_MODEL
    meta["prompt_text"] = prompt
    given_up = threading.Event()
    replies = []

    def before_attempt(request):
        # Nobody is waiting any more, so don't pay for a retry. The SDK passes
        # its own error type straight through instead of retrying.
        if given_up.is_set():
            raise anthropic.AnthropicError("gave up on this read")

    def ask():
        # Made, used and closed by this one thread, even once it is abandoned.
        client = anthropic.Anthropic(http_client=anthropic.DefaultHttpxClient(
            event_hooks={"request": [before_attempt], "response": [replies.append]}
        ))
        try:
            return client.messages.parse(
                model=EXTRACTION_MODEL,
                max_tokens=EXTRACTION_MAX_TOKENS,
                messages=[
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "image",
                                "source": {
                                    "type": "base64",
                                    "media_type": media_type,
                                    "data": image_b64,
                                },
                            },
                            {"type": "text", "text": prompt},
                        ],
                    }
                ],
                output_format=Standings,
                timeout=EXTRACTION_TIMEOUT_S,
            )
        finally:
            client.close()

    try:
        response = _within(EXTRACTION_TIMEOUT_S, ask, give_up=given_up.set)
    except ExtractionError:
        raise
    except anthropic.APIError as e:
        meta["request_id"] = getattr(e, "request_id", None)
        meta["status_code"] = getattr(e, "status_code", None)
        raise ExtractionError(f"Claude API call failed: {e}") from e
    except Exception as e:
        # The SDK validates the reply itself, and raises plain ValueErrors.
        if replies:
            _note_raw_reply(meta, replies[-1])
        raise ExtractionError(f"could not use the model's reply: {e}") from e
    _note_reply(meta, response)
    standings = response.parsed_output
    if standings is None:
        raise ExtractionError("model response did not match the standings schema")
    return standings

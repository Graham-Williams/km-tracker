import base64
import binascii
import hashlib
import hmac
import json
import os
import random
import re
import secrets
import sqlite3
import sys
import threading
import time
import unicodedata
import urllib.request
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlsplit

from collections import Counter

import jwt
from jwt.algorithms import RSAAlgorithm
from dotenv import load_dotenv
from werkzeug.exceptions import BadRequest, NotFound
from flask import (
    Flask,
    Response,
    abort,
    flash,
    jsonify,
    make_response,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

from werkzeug.routing import IntegerConverter, ValidationError

from db import get_connection, get_db_path, init_db
from extraction import (
    EXTRACTION_MODEL,
    ExtractionError,
    build_extraction_prompt,
    extract_standings,
    extraction_enabled,
)
from line_finder import (
    DEFAULT_HALF_LIFE,
    MAX_HALF_LIFE,
    MIN_HALF_LIFE,
    compute as line_finder_compute,
    line_finder_players,
    load_pair,
)
from maps import (
    BASE_EDITIONS,
    DEFAULT_EDITION,
    EDITION_LABELS,
    MIXED_EDITION,
    TRACK_SETS,
    VALID_CUP_EDITIONS,
    courses_for,
    edition_label,
    edition_order_label,
    other_edition,
)

load_dotenv()

app = Flask(__name__)


def _env_flag(name, default):
    """Read a boolean-ish env var. Absent -> default; '0'/'false'/'no'/'off'/'' -> False."""
    val = os.environ.get(name)
    if val is None:
        return default
    return val.strip().lower() not in ("0", "false", "no", "off", "")


# The session cookie is signed (itsdangerous HMAC) with this key. SECRET_KEY is
# the app's existing signing key and is REUSED for the login-gate session — so
# the shared-password gate needs no new signing secret. SESSION_SECRET is
# accepted only as an explicit alias/override if someone prefers a dedicated
# name; SECRET_KEY wins when both are set. Neither is ever hardcoded, and a
# random per-process key is the last resort (dev only — logins won't survive a
# restart, which is fine locally).
app.secret_key = (
    os.environ.get("SECRET_KEY")
    or os.environ.get("SESSION_SECRET")
    or secrets.token_hex(32)
)

# Session cookie hardening for the shared-password login gate.
#   - HttpOnly: JS can't read the auth cookie (default True, set explicit).
#   - SameSite=Lax: not sent on cross-site POSTs (defense-in-depth w/ CSRF pin).
#   - Secure: only sent over HTTPS. On by default (prod is HTTPS at the edge);
#     read from an env flag so the test suite / plain-HTTP local dev can turn it
#     off and let the cookie round-trip. Never store the password in the cookie
#     — only a signed "authenticated" marker (session["kmauth"]).
#   - Lifetime: 30 days so friends rarely have to re-enter the password.
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
# Secure defaults ON; only an explicit falsey env value ('0'/'false'/'no'/'off'/'')
# turns it off.
app.config["SESSION_COOKIE_SECURE"] = _env_flag("SESSION_COOKIE_SECURE", True)
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=30)


# Werkzeug's default <int:...> converter accepts arbitrarily large integers.
# Binding one that exceeds SQLite's signed 64-bit INTEGER range raises
# OverflowError deep in the query -> uncaught 500 (issue #46). Cap the converter
# so an oversized path id simply fails to match the route -> automatic 404.
# Overriding the "int" converter key makes every existing <int:...> route
# inherit the cap without per-route changes.
class BoundedIntConverter(IntegerConverter):
    def to_python(self, value):
        result = super().to_python(value)
        if not (SQLITE_MIN_INT <= result <= SQLITE_MAX_INT):
            raise ValidationError()
        return result


app.url_map.converters["int"] = BoundedIntConverter

# Cap request body size to blunt memory-exhaustion DoS. The largest legit
# request is a score form / extraction call carrying a client-downscaled
# standings photo as base64 (~200-400 KB); 1 MB leaves comfortable headroom
# while still keeping a flood of oversized bodies from exhausting memory.
# Flask returns 413 Request Entity Too Large automatically when exceeded.
app.config["MAX_CONTENT_LENGTH"] = 1024 * 1024  # 1 MB


# ---------------------------------------------------------------------------
# Environment awareness (staging vs production)
#
# APP_ENV is read once at startup. Unset or unrecognized -> "production", the
# safe default (the prod container doesn't need to set it). The staging
# container sets APP_ENV=staging (docker-compose.staging.yml). Both values are
# exposed to every template so environment-specific tweaks (titles, banners,
# etc.) stay easy.
# ---------------------------------------------------------------------------

APP_ENV = (os.environ.get("APP_ENV") or "production").strip().lower() or "production"
IS_STAGING = APP_ENV == "staging"

# Did an operator actually SAY "production", or did we merely default to it?
# Used only to decide whether a missing APP_HOST is worth warning about: because
# APP_ENV defaults to "production", the blank-APP_HOST warning would otherwise
# fire on every local `import app`, every pytest run and every dev-server start,
# where it means nothing. Noise there trains people to ignore the same warning
# on the box, where it means the http->https redirect is off. The real
# deployments (docker-compose.yml / .staging.yml) set APP_ENV explicitly, so the
# warning still fires exactly where it matters. NOTE this checks the RAW env var
# on purpose — reading APP_ENV above cannot distinguish set-from-defaulted.
_APP_ENV_IS_EXPLICITLY_PRODUCTION = (
    os.environ.get("APP_ENV", "").strip().lower() == "production"
)


@app.context_processor
def inject_app_env():
    """Make the deployment environment available in all templates."""
    return {"app_env": APP_ENV, "is_staging": IS_STAGING}


@app.context_processor
def inject_photo_extraction():
    """Whether photo score extraction is available (ANTHROPIC_API_KEY set).

    When False, templates hide the extraction behavior but the photo-attach
    controls still render — attaching a photo to a cup never needs the API.
    """
    return {"photo_extraction_enabled": extraction_enabled()}


# ---------------------------------------------------------------------------
# Security hardening: CSRF (Origin/Referer) + Cloudflare Access JWT verification
#
# The app is single-origin and sits behind Cloudflare Access. The Access auth
# cookie IS sent on cross-site requests, so a malicious page could otherwise
# forge state-changing requests. These two before_request hooks defend against
# that (CSRF) and add defense-in-depth in case the Access policy is bypassed.
# ---------------------------------------------------------------------------


# --- 1. CSRF protection via Origin/Referer host matching ---

CSRF_PROTECTION = _env_flag("CSRF_PROTECTION", True)  # default ON; set 0 to disable for local dev
APP_HOST = os.environ.get("APP_HOST", "").strip()
APP_ORIGIN = os.environ.get("APP_ORIGIN", "").strip()

STATE_CHANGING_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def _expected_host():
    """The host this app considers 'itself'. Prefer explicit config, else the request Host."""
    if APP_HOST:
        return APP_HOST
    if APP_ORIGIN:
        return urlsplit(APP_ORIGIN).netloc
    return request.host


# --- 0. HTTPS enforcement at the origin (issue #85) ---
#
# Defence in depth. Cloudflare's zone-wide "Always Use HTTPS" already 301s
# http -> https at the edge, but that is one dashboard toggle away from
# regressing, so the app enforces it too and advertises HSTS itself.
#
# ONLY the Cloudflare tunnel reaches this container, and cloudflared forwards
# the visitor's scheme as X-Forwarded-Proto ("http" or "https").
#
# ⚠️ LOAD-BEARING RULE: redirect ONLY when X-Forwarded-Proto is present and
# (case-insensitively) exactly "http". An ABSENT header must never redirect —
# in-network callers (the documented
# `docker exec ... urlopen('http://localhost:8080/healthz')` health probe, the
# CI smoke checks, the break-staging QA container, local dev and the test
# suite) send no X-Forwarded-Proto at all. The header rule IS the exemption; do
# not add per-path exemptions on top of it. Schemes are case-insensitive
# (RFC 9110), so the comparison is lowercased — an exact `!= "http"` check let
# `X-Forwarded-Proto: HTTP` through and served plain http silently.
#
# The redirect target is built from the configured APP_HOST pin, NEVER from the
# request's own Host header or URL — reflecting the Host here would be an open
# redirect. With APP_HOST unset/empty/invalid we fail OPEN (no redirect at all),
# because a redirect to "https://" with an empty host is a broken loop; that is
# also what keeps un-pinned local dev working.
#
# ⚠️ The redirect is 307, NOT 301, and carries `Cache-Control: no-store` +
# `Vary: X-Forwarded-Proto`. A 301 is heuristically cacheable *indefinitely*
# under RFC 9111 with no Cache-Control at all, and a misconfigured deploy (e.g.
# staging inheriting prod's APP_HOST default) would then burn a permanent
# staging -> prod redirect into every visitor's browser, unfixable by any later
# deploy. 307 also preserves the method, so a plain-http POST is re-sent over
# https instead of being silently downgraded to a bodiless GET. HSTS already
# provides the durable client-side upgrade, so permanence buys nothing.
HTTPS_REDIRECT_CODE = 307

# One year. Deliberately NO includeSubDomains and NO preload: each host under
# graham-williams.com owns its own policy (this matches the apex landing page's
# snippets/security-headers.conf, the reference implementation for all the apps).
HSTS_HEADER_VALUE = "max-age=31536000"

# APP_HOST is operator-configured, but the redirect splices it into a Location
# header, so it is validated as a BARE HOSTNAME (no scheme, no port, no path,
# no credentials) before it can be used there. Same shape as taste-twin's
# _HOSTNAME_RE, deliberately, so the sibling apps agree on what a host is.
# Without this: "km.example.com@evil.com" sends the browser to evil.com
# (userinfo trick), "https://km.example.com" yields "https://https://…" (a very
# plausible typo, since the sibling APP_ORIGIN var *does* take a scheme), and an
# interior CR/LF makes Werkzeug raise -> 500 on every request.
# NOTE \A/\Z + fullmatch, NOT ^/$ with match: in Python "$" also matches
# immediately BEFORE A TRAILING NEWLINE, so "evil.net\n" would sail through a
# "^...$" check and reach a response header.
# Per-LABEL pattern (each dot-separated label 1-63 chars, no leading or
# trailing hyphen) — byte-identical to the one in jjho-fan-almanac, so all
# five sibling apps agree on exactly what a hostname is.
#
# ⚠️ At least ONE DOT is required (>=2 labels) and the final label may not be
# all-digits. These are PUBLIC origin pins, and a public hostname always has a
# dot. Without that rule `APP_HOST=localhost` — or a bare IPv4 literal like
# 127.0.0.1 — VALIDATED, so every plain-http visitor was handed a live
# `Location: https://localhost/…`: a redirect broken for everyone, and silent
# precisely BECAUSE the value passed validation, so the loud fail-open branch
# below never fired. Such a value now lands in that fail-open + warn branch
# instead, which is the safe, diagnosable outcome. (IPv6 literals were never
# accepted: ':' and '[' ']' are outside the character class already.)
# Measured on staging by the break-staging sweep, 2026-09-19.
_HOSTNAME_RE = re.compile(
    r"\A(?=.{1,253}\Z)[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*"
    r"\.(?![0-9]+\Z)[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\Z")


def _validated_redirect_host(value):
    """Return `value` if it is a bare hostname safe to splice into a Location.

    Anything else (scheme prefix, userinfo '@', port, path, ANY whitespace
    including a trailing newline, CR/LF, empty) collapses to "" -> the redirect
    fails OPEN.

    Deliberately does NOT strip: APP_HOST is already stripped where it is read,
    and being strict here means this layer still rejects "evil.net\\n" if that
    outer strip is ever removed. Same posture as taste-twin's check.
    """
    return value if value and _HOSTNAME_RE.fullmatch(value) else ""


# The validated host the redirect may point at. Invalid -> treated as blank
# (fail open), matching the unset-APP_HOST posture. Host pinning (_expected_host,
# the CSRF check) deliberately still uses raw APP_HOST and is unaffected.
HTTPS_REDIRECT_HOST = _validated_redirect_host(APP_HOST)

if APP_HOST and not HTTPS_REDIRECT_HOST:
    app.logger.warning(
        "APP_HOST=%r is not a bare hostname — the http->https redirect is "
        "DISABLED (Host pinning is unaffected). Expected e.g. "
        "'km.graham-williams.com', with no scheme, port, path or '@'.",
        APP_HOST,
    )
elif not HTTPS_REDIRECT_HOST and _APP_ENV_IS_EXPLICITLY_PRODUCTION:
    # Fail-open used to be completely silent: a deploy that drops APP_HOST turns
    # enforcement off with zero signal, and HSTS keeps being sent so an external
    # `curl -I` still LOOKS enforced. APP_HOST is a public hostname, so there is
    # nothing sensitive about naming it in a log.
    app.logger.warning(
        "APP_HOST is not set — the http->https redirect is DISABLED. HSTS is "
        "still sent, so this will not show up in `curl -I`. Prod/staging get "
        "APP_HOST from docker-compose.access.yml / docker-compose.staging.yml; "
        "a deploy without those overrides silently loses the redirect."
    )

# Characters that must never reach a Location header (response-splitting) or a
# URL path. Anything with these falls back to the rebuilt-from-WSGI form.
_CTL_CHARS = frozenset(chr(c) for c in range(0x20)) | {"\x7f"}

# Sub-delims + ':' and '@' are legal, unencoded path characters (RFC 3986
# pchar). Keeping them in `safe` means the rebuilt path stays byte-identical to
# a normal request line. '%' is deliberately NOT safe: in the FALLBACK branch
# below PATH_INFO arrives already percent-DECODED, so a literal '%' has to be
# re-encoded to '%25' there. (The RAW_URI passthrough — the branch that actually
# runs in production — echoes the raw request line, so a literal '%' stays a
# bare '%' on that path. That is correct: it is what the client sent.)
_PATH_SAFE = "/:@!$&'()*+,;=~"


def _forwarded_request_target():
    """Return the request target (path + query) to redirect to, byte-for-byte.

    Preferred source is the raw request line the WSGI server recorded, because
    it is the ONLY exact copy of what the client sent. Flask's request.path /
    full_path are already percent-DECODED, so building the target from them
    mangles "%20", "%3F" and friends.

    ⚠️ The two environ keys are NOT equivalent, despite being tried in a loop:
    gunicorn (production) sets RAW_URI only and never REQUEST_URI; werkzeug's
    dev server and the Flask test client set both. REQUEST_URI therefore only
    ever matters off-production.

    Falls back to re-encoding SCRIPT_NAME + PATH_INFO (+ QUERY_STRING) when no
    raw target is available or it isn't a control-char-free origin-form path.
    ⚠️ That fallback is near-dead under gunicorn: RAW_URI is always set, and
    gunicorn itself rejects CR/LF/space in the request line with a 400 before
    the app is ever called. In practice only a raw NUL byte or an absolute-form
    /"*" request target reaches it, so treat its test coverage as documenting
    intent rather than as production behaviour.
    """
    environ = request.environ
    for key in ("RAW_URI", "REQUEST_URI"):
        raw = environ.get(key)
        if not isinstance(raw, str) or not raw.startswith("/"):
            continue  # absent, or absolute-form / "*" — not usable as a path
        if any(ch in _CTL_CHARS for ch in raw):
            continue  # header-injection attempt; fall through to the rebuild
        return raw
    path = (environ.get("SCRIPT_NAME") or "") + (environ.get("PATH_INFO") or "")
    # PATH_INFO is latin-1-encoded bytes per the WSGI "encoding dance"; round-trip
    # through latin-1 to recover the original UTF-8 bytes before quoting them.
    target = quote(path.encode("latin-1", "replace"), safe=_PATH_SAFE)
    if not target.startswith("/"):
        target = "/" + target
    query = environ.get("QUERY_STRING") or ""
    if query:
        target = f"{target}?{quote(query, safe=_PATH_SAFE + '?%')}"
    return target


@app.before_request
def https_redirect():
    """307 plain-http requests to the https origin (registered FIRST, see above)."""
    # Schemes are case-insensitive, so normalise before comparing. Note this
    # must still NOT match a multi-hop "http, https" value — only a lone "http".
    proto = (request.headers.get("X-Forwarded-Proto") or "").strip().lower()
    if proto != "http":
        return  # https, or no header at all (in-network probe / dev / tests)
    if not HTTPS_REDIRECT_HOST:
        return  # fail open — no valid pinned host means no safe target to build
    response = redirect(
        f"https://{HTTPS_REDIRECT_HOST}{_forwarded_request_target()}",
        code=HTTPS_REDIRECT_CODE,
    )
    # Never let this response be cached: with a misconfigured APP_HOST it would
    # otherwise pin a wrong destination into the browser permanently, and the
    # decision depends entirely on a request header shared caches don't key on.
    response.headers["Cache-Control"] = "no-store"
    # .vary.add(), never headers["Vary"] = ...: Flask appends "Cookie" to
    # Vary when the session is touched, and an assignment here would drop it.
    response.vary.add("X-Forwarded-Proto")
    return response


@app.after_request
def hsts_header(response):
    """Advertise HSTS so browsers refuse plain http to this host for a year.

    Sent unconditionally: a browser ignores HSTS delivered over plain http, so
    this is inert in local dev and meaningful the moment the response is served
    over TLS.

    Also stamps ``Vary: X-Forwarded-Proto`` on EVERY response, not just the 307.
    The redirect decision keys entirely off that header, so the 200/302 bodies it
    gates are equally scheme-dependent: without this a shared cache could store an
    https-served 200 and later hand it to a plain-http request. Theoretical behind
    Cloudflare today, but "the edge is one dashboard toggle from regressing" is
    this whole feature's threat model, so the cache-correctness argument is carried
    through. ``.vary.add()`` APPENDS — Flask adds "Cookie" to Vary when the session
    is touched, and ``headers["Vary"] = ...`` would silently clobber it.
    """
    response.headers.setdefault("Strict-Transport-Security", HSTS_HEADER_VALUE)
    response.vary.add("X-Forwarded-Proto")
    return response


@app.before_request
def csrf_origin_check():
    """Block cross-origin state-changing requests (CSRF).

    Browsers always send an Origin header on cross-origin POST/PUT/PATCH/DELETE
    (and on same-origin ones for these methods too), so matching its host against
    our own host blocks real CSRF. Non-browser clients (curl, the Flask test
    client) send neither Origin nor Referer -> allowed, so this doesn't break the
    test suite or API-style callers.
    """
    if not CSRF_PROTECTION:
        return
    if request.method not in STATE_CHANGING_METHODS:
        return
    expected = _expected_host()
    origin = request.headers.get("Origin")
    if origin:
        parts = urlsplit(origin)
        # Exact host match is the CSRF defense. Scheme is NOT required: the app is
        # served over http internally / on the tailnet (and https via Cloudflare),
        # so requiring https here would 403 legitimate http requests.
        if parts.netloc != expected:
            abort(403, description="Cross-origin request blocked.")
        return
    referer = request.headers.get("Referer")
    if referer:
        if urlsplit(referer).netloc != expected:
            abort(403, description="Cross-origin request blocked.")
        return
    # Neither header present -> non-browser client -> allow.
    return


# --- 2. Cloudflare Access JWT verification (defense-in-depth) ---

CF_ACCESS_TEAM_DOMAIN = os.environ.get("CF_ACCESS_TEAM_DOMAIN", "").strip()
CF_ACCESS_AUD = os.environ.get("CF_ACCESS_AUD", "").strip()
# Only enforced in production, i.e. when BOTH are configured. Unset -> skip
# entirely so local dev and the tailnet keep working.
CF_ACCESS_ENABLED = bool(CF_ACCESS_TEAM_DOMAIN and CF_ACCESS_AUD)

_jwks_lock = threading.Lock()
_jwks_keys = {}  # kid -> public key object, cached in-process
_jwks_last_fetch = None  # monotonic timestamp of the last JWKS fetch *attempt* (None = never)
# Minimum seconds between JWKS fetch attempts. An unknown `kid` is attacker-
# controllable (read from the unverified JWT header), so without this throttle a
# flood of bogus-kid requests would trigger an uncached outbound fetch each time
# -> trivial DoS + thundering herd against the two sync gunicorn workers. This
# bounds fetches to at most one per interval while still picking up legitimate
# Cloudflare key rotation within ~REFETCH_MIN_INTERVAL seconds.
REFETCH_MIN_INTERVAL = 60
_JWKS_MAX_BYTES = 1024 * 1024  # cap the response body read (hostile/huge response)


def _fetch_cf_jwks():
    """Fetch the team's JWKS (stdlib urllib, no extra deps). Body read is capped."""
    url = f"https://{CF_ACCESS_TEAM_DOMAIN}/cdn-cgi/access/certs"
    with urllib.request.urlopen(url, timeout=5) as resp:  # noqa: S310 (fixed https host)
        raw = resp.read(_JWKS_MAX_BYTES + 1)
    if len(raw) > _JWKS_MAX_BYTES:
        raise ValueError("JWKS response too large")
    return json.loads(raw.decode("utf-8"))


def _cf_signing_key(kid):
    """Return the cached public key for `kid`, refreshing the JWKS on an unknown kid.

    Fail-closed: any error or uncertainty returns None so the caller aborts 403.
    Refetches are single-flighted (under the lock) and throttled to at most one
    attempt per REFETCH_MIN_INTERVAL seconds, so an attacker spraying unknown
    kids can't force an outbound fetch per request.
    """
    global _jwks_last_fetch, _jwks_keys
    with _jwks_lock:
        key = _jwks_keys.get(kid)
        if key is not None:
            return key
        # Unknown kid: only fetch if we're outside the throttle window. Update the
        # last-attempt timestamp even on failure so failures don't bypass it.
        now = time.monotonic()
        if _jwks_last_fetch is not None and now - _jwks_last_fetch < REFETCH_MIN_INTERVAL:
            return None
        _jwks_last_fetch = now
        try:
            jwks = _fetch_cf_jwks()
            # Replace the cache wholesale so rotated-out keys are evicted, not merged.
            new_keys = {}
            for jwk in jwks.get("keys", []):
                k = jwk.get("kid")
                if k:
                    new_keys[k] = RSAAlgorithm.from_jwk(json.dumps(jwk))
            _jwks_keys = new_keys
        except Exception:
            app.logger.exception("Cloudflare Access JWKS fetch/parse failed")
            return None
        return _jwks_keys.get(kid)


def _verify_cf_access_token(token):
    """Verify an RS256 CF Access JWT: signature, aud, issuer, expiry. Raises on failure."""
    header = jwt.get_unverified_header(token)
    kid = header.get("kid")
    if not kid:
        raise jwt.InvalidTokenError("missing kid")
    key = _cf_signing_key(kid)
    if key is None:
        raise jwt.InvalidTokenError("unknown signing key")
    return jwt.decode(
        token,
        key=key,
        algorithms=["RS256"],
        audience=CF_ACCESS_AUD,
        issuer=f"https://{CF_ACCESS_TEAM_DOMAIN}",
        leeway=10,  # small tolerance for clock skew
        options={"require": ["exp", "iat", "aud", "iss"]},
    )


@app.before_request
def cloudflare_access_check():
    """Require a valid Cloudflare Access identity token in production.

    Enforced only when CF_ACCESS_TEAM_DOMAIN + CF_ACCESS_AUD are both set. Static
    assets are exempt so CSS/JS still load. The token comes from the
    Cf-Access-Jwt-Assertion header (Cloudflare injects it) or the CF_Authorization
    cookie as a fallback.
    """
    if not CF_ACCESS_ENABLED:
        return
    if request.path.startswith("/static/"):
        return
    if request.path == "/healthz":
        # Unauthenticated liveness probe — exempt from BOTH gates.
        return
    token = request.headers.get("Cf-Access-Jwt-Assertion") or request.cookies.get("CF_Authorization")
    if not token:
        abort(403, description="Cloudflare Access token missing.")
    try:
        _verify_cf_access_token(token)
    except Exception:
        # Log server-side (no token contents) so a real outage — e.g. a JWKS
        # fetch failure — is distinguishable from a merely invalid token in the
        # logs. Still fail closed with a 403.
        app.logger.exception("Cloudflare Access token verification failed")
        abort(403, description="Cloudflare Access token invalid.")


# ---------------------------------------------------------------------------
# 3. App-level shared-password login gate
#
# A single shared password (APP_PASSWORD) that Graham hands to friends. Entering
# it once grants a long-lived (30-day) signed-cookie session so they rarely have
# to re-auth. Designed to REPLACE the Cloudflare-Access emailed-PIN flow.
#
# Env-gated: when APP_PASSWORD is set the gate is ACTIVE; when unset/empty the
# gate is OFF and the app behaves exactly as before. This lets the gate ship
# dormant (while Cloudflare Access is still in front) and be switched on during
# cutover just by setting APP_PASSWORD. The two mechanisms are independent and
# meant to run one-at-a-time (Access in front, THEN the password gate after
# cutover); neither interferes with the other's before_request hook.
#
# Security properties:
#   - Constant-time password compare (hmac.compare_digest) — no timing oracle.
#   - The cookie only carries a signed "authenticated" marker (session["kmauth"]),
#     never the password; itsdangerous signs it with SECRET_KEY so it can't be
#     forged. Cookie flags: HttpOnly + Secure + SameSite=Lax (configured above).
#   - Open-redirect-safe `next` (local paths only).
#   - Per-IP brute-force rate limiting (in-memory; single container).
# ---------------------------------------------------------------------------

APP_PASSWORD = os.environ.get("APP_PASSWORD", "")
PASSWORD_GATE_ENABLED = bool(APP_PASSWORD)

# Paths always reachable without a session when the gate is active: the login
# and logout routes themselves, and an unauthenticated health/liveness probe.
# (Static assets are handled separately via the /static/ prefix check.)
GATE_EXEMPT_PATHS = frozenset({"/login", "/logout", "/healthz"})

# Brute-force throttle: after RATE_LIMIT_MAX failed attempts from one client IP
# within RATE_LIMIT_WINDOW seconds, further attempts are refused (429) until the
# burst ages out of the window (~15 min). In-memory + per-process is acceptable
# per the single-container deployment.
RATE_LIMIT_MAX = 10
RATE_LIMIT_WINDOW = 15 * 60  # 15 minutes, in seconds
# Memory / global-abuse backstop: cap the number of distinct client IPs tracked
# at once. Normal traffic tracks a handful of failing IPs; only mass IP/header
# spoofing (which requires bypassing the Cloudflare tunnel — the app publishes
# no host port and CF overwrites CF-Connecting-IP at the edge) could reach this.
# When saturated, a brand-new IP is refused rather than growing the dict without
# bound, keeping the failure table at ~this many entries (concurrent inserts can
# transiently exceed it by at most the worker-thread count — still bounded).
# Reaching saturation would also lock out further new IPs until the process
# recycles; that only bites under the mass-spoof precondition above, an accepted
# tradeoff for a low-stakes single-tunnel app.
RATE_LIMIT_MAX_TRACKED_IPS = 10000
_login_fail_lock = threading.Lock()
_login_failures = {}  # client_ip -> list[timestamps of failures within the window]


def _client_ip():
    """Rate-limiting key for the client. Prefer Cloudflare's CF-Connecting-IP,
    falling back to the socket peer.

    TRUST NOTE: the app is only reachable through the Cloudflare tunnel (no host
    port is published — see docker-compose.yml), and Cloudflare *overwrites*
    CF-Connecting-IP at the edge, so a client cannot forge it on the real path.
    This is the same trust boundary the CF-Access check relies on. If the app
    were ever exposed directly (a published host port / tailnet), this header
    would become client-controllable and the per-IP throttle spoofable — the
    RATE_LIMIT_MAX_TRACKED_IPS cap bounds the blast radius (memory + a global
    ceiling) even in that case.
    """
    return request.headers.get("CF-Connecting-IP") or request.remote_addr or "unknown"


def _prune_failures(ip, now):
    """Return this IP's failure timestamps within the window (caller holds lock)."""
    kept = [t for t in _login_failures.get(ip, ()) if now - t < RATE_LIMIT_WINDOW]
    if kept:
        _login_failures[ip] = kept
    else:
        _login_failures.pop(ip, None)
    return kept


def _is_rate_limited(ip):
    now = time.time()
    with _login_fail_lock:
        if len(_prune_failures(ip, now)) >= RATE_LIMIT_MAX:
            return True
        # Backstop: if we're already tracking a pathological number of distinct
        # failing IPs, refuse a brand-new one instead of growing unbounded. This
        # both caps memory and imposes a very high global ceiling on a spoofing
        # flood. Normal traffic never approaches the cap (only *failing* IPs are
        # tracked and a success clears them), so this is inert in practice.
        if (
            len(_login_failures) >= RATE_LIMIT_MAX_TRACKED_IPS
            and ip not in _login_failures
        ):
            return True
        return False


def _record_login_failure(ip):
    now = time.time()
    with _login_fail_lock:
        kept = _prune_failures(ip, now)
        kept.append(now)
        _login_failures[ip] = kept


def _clear_login_failures(ip):
    with _login_fail_lock:
        _login_failures.pop(ip, None)


def _safe_next(target):
    """Validate a post-login redirect target: local same-site paths only.

    Rejects absolute URLs, protocol-relative (`//host`), and backslash tricks
    (`/\\host`) to prevent open redirects. Returns the safe path or None.
    """
    if not target or not target.startswith("/"):
        return None
    lowered = target.lower()
    # Reject protocol-relative (`//host`), backslash (`/\host`), and encoded-slash
    # (`/%2fhost`, any case) tricks that browsers may resolve to an off-site host.
    if lowered.startswith("//") or lowered.startswith("/\\") or lowered.startswith("/%2f"):
        return None
    parts = urlsplit(target)
    if parts.scheme or parts.netloc:
        return None
    return target


def _is_authenticated():
    return session.get("kmauth") is True


@app.before_request
def password_gate_check():
    """Redirect unauthenticated requests to the login page when the gate is on.

    Exempt: static assets, the login/logout/health routes. Everything else
    requires session["kmauth"]; otherwise 302 -> /login?next=<original-path>.
    Runs AFTER the CSRF and CF-Access hooks (registration order) so those still
    apply to the login POST (same-origin) as normal.
    """
    if not PASSWORD_GATE_ENABLED:
        return
    if request.path.startswith("/static/"):
        return
    if request.path in GATE_EXEMPT_PATHS:
        return
    if _is_authenticated():
        return
    # full_path preserves the query string; werkzeug appends a trailing '?'
    # even when there's no query — strip it so `next` stays clean.
    original = request.full_path
    if original.endswith("?"):
        original = original[:-1]
    return redirect(url_for("login", next=original))


@app.route("/login", methods=["GET", "POST"])
def login():
    """Shared-password login. GET renders the form; POST verifies the password."""
    # Gate off -> there's nothing to log into; send them to the app.
    if not PASSWORD_GATE_ENABLED:
        return redirect(url_for("index"))

    next_target = _safe_next(request.values.get("next"))

    # Already authenticated -> straight through.
    if _is_authenticated():
        return redirect(next_target or url_for("index"))

    if request.method == "POST":
        ip = _client_ip()
        if _is_rate_limited(ip):
            # Don't even check the password while throttled.
            return (
                render_template(
                    "login.html",
                    error="Too many attempts. Please wait a few minutes and try again.",
                    next=next_target or "",
                ),
                429,
            )
        submitted = request.form.get("password", "")
        # Constant-time compare; encode to bytes so non-ASCII passwords work.
        if hmac.compare_digest(submitted.encode("utf-8"), APP_PASSWORD.encode("utf-8")):
            session.clear()
            session["kmauth"] = True
            session.permanent = True  # honor PERMANENT_SESSION_LIFETIME (30d)
            _clear_login_failures(ip)
            return redirect(next_target or url_for("index"))
        # Failure — never log the submitted value.
        _record_login_failure(ip)
        return (
            render_template(
                "login.html",
                error="Incorrect password.",
                next=next_target or "",
            ),
            401,
        )

    return render_template("login.html", error=None, next=next_target or "")


@app.route("/logout")
def logout():
    """Clear the session cookie and return to the login page (or the app)."""
    session.clear()
    return redirect(url_for("login") if PASSWORD_GATE_ENABLED else url_for("index"))


@app.route("/healthz")
def healthz():
    """Unauthenticated liveness probe — always reachable, even with the gate on."""
    return Response("ok\n", mimetype="text/plain")


# ---------------------------------------------------------------------------
# SQLite lock-contention backstop (issue #42)
#
# db.py sets busy_timeout + WAL so writers queue rather than failing instantly,
# which resolves nearly all contention. This handler is the last line of
# defence: if a writer still can't get the lock within busy_timeout, SQLite
# raises "database is locked". Rather than let that surface as a raw HTTP 500,
# we map it to a controlled response — a friendly flash + redirect for page
# navigations, or a 503 JSON body for the fetch()-driven action endpoints.
#
# Scoped narrowly to the lock message: any other OperationalError is a real
# bug and is re-raised so it still 500s (we never mask genuine failures).
# ---------------------------------------------------------------------------


@app.errorhandler(sqlite3.OperationalError)
def handle_sqlite_locked(error):
    if "locked" not in str(error).lower():
        # Not lock contention — a genuine error. Don't swallow it.
        raise error
    app.logger.warning(
        "SQLite lock contention on %s %s: %s", request.method, request.path, error
    )
    message = "The database was busy — please try again."
    # fetch()/XHR callers send Accept: */* (best_match ties to the first entry);
    # browser page navigations send Accept: text/html. Give the former a JSON
    # 503 they can handle, the latter a flash + redirect back.
    wants_json = (
        request.accept_mimetypes.best_match(["application/json", "text/html"])
        == "application/json"
    )
    if wants_json:
        return jsonify({"error": message}), 503
    flash(message, "error")
    # Only honor a same-host referrer (open-redirect guard) — the Referer is
    # browser-supplied. Compare against the same expected host the CSRF check
    # uses; anything cross-host or absent falls back to the index.
    referrer = request.referrer
    if referrer and urlsplit(referrer).netloc == _expected_host():
        return redirect(referrer)
    return redirect(url_for("index"))


@app.errorhandler(OverflowError)
def handle_overflow(error):
    # Belt-and-suspenders for issue #46: an oversized integer that slips past
    # the bounded path converter (e.g. an int form field bound into a query)
    # raises OverflowError. Treat it as a not-found/bad-request rather than 500.
    # RETURN the 404 (#89): abort() raised inside an errorhandler isn't
    # re-dispatched by Flask, so it became a 500.
    return NotFound().get_response()


def resolve_db_path(staging, env):
    if staging:
        staging_path = env.get("STAGING_DB_PATH")
        if not staging_path:
            raise SystemExit(
                "--staging was passed but STAGING_DB_PATH is not set. "
                "Add STAGING_DB_PATH=/path/to/staging.db to your .env file."
            )
        return staging_path
    return env.get("DB_PATH")


@app.template_filter("format_line")
def format_line(value):
    """Format a line value with a sign: +0, +3, -5."""
    n = int(value)
    return f"+{n}" if n >= 0 else str(n)


@app.template_filter("edition_label")
def edition_label_filter(value):
    """Render a stored edition string (e.g. 'wii') as a display label."""
    return edition_label(value)


@app.template_filter("cup_edition_label")
def cup_edition_label_filter(cup):
    """Render a CUP ROW's edition, including a mixed cup's console order.

    Takes the row (not a string) because a mixed cup's label depends on both
    game_edition and first_edition: '{{ cup|cup_edition_label }}' →
    "Wii", "Switch", or "Wii → Switch". Any row passed here MUST have
    first_edition in its SELECT — row_value raises if it doesn't, deliberately,
    so a short SELECT is a loud failure rather than a Switch-first mixed cup
    quietly labeled "Wii → Switch".
    """
    return edition_order_label(cup["game_edition"], row_value(cup, "first_edition"))


def format_cup_date(dt):
    """A cup date as stored: 'YYYY-MM-DD HH:MM:SS', the year always four digits.

    cups.date is compared and sorted as text, and strftime('%Y') does not
    zero-pad on every platform, so a mistyped year such as 0026 would be stored
    as '26-...' and sort after every real date.
    """
    return f"{dt.year:04d}-{dt:%m-%d %H:%M:%S}"


# JS getTimezoneOffset() never exceeds ±14 h; a full day is a safe ceiling.
MAX_TZ_OFFSET_MINUTES = 1440
# cups.date is compared and sorted as text, so only plausible years are stored.
MIN_CUP_YEAR = 2000
MAX_CUP_YEAR = 2100


def parse_tz_offset(raw):
    """The browser's tz_offset (minutes, UTC minus local) as an int (#90).

    Blank means 0 (the date is taken as UTC). Raises InvalidInput on a
    non-number or anything beyond ±MAX_TZ_OFFSET_MINUTES: an unbounded offset
    shifted the date by years and stored rows like '128-10-08 23:20:00'.
    """
    raw = (raw or "").strip()
    if not raw:
        return 0
    try:
        minutes = int(raw)
    except ValueError:
        raise InvalidInput("Invalid date format.")
    if not (-MAX_TZ_OFFSET_MINUTES <= minutes <= MAX_TZ_OFFSET_MINUTES):
        raise InvalidInput("Timezone offset is out of range.")
    return minutes


def local_date_to_utc(date_str, tz_offset_raw):
    """A datetime-local form value plus tz_offset as the stored UTC date
    string. Raises InvalidInput for a malformed date, an out-of-range offset,
    or a resulting year outside MIN_CUP_YEAR..MAX_CUP_YEAR (#90)."""
    try:
        local_dt = datetime.strptime(date_str, "%Y-%m-%dT%H:%M")
    except ValueError:
        raise InvalidInput("Invalid date format.")
    try:
        utc_dt = local_dt + timedelta(minutes=parse_tz_offset(tz_offset_raw))
    except OverflowError:
        utc_dt = None
    if utc_dt is None or not (MIN_CUP_YEAR <= utc_dt.year <= MAX_CUP_YEAR):
        raise InvalidInput(f"Date must be between {MIN_CUP_YEAR} and {MAX_CUP_YEAR}.")
    return format_cup_date(utc_dt)


def default_roster_players(conn):
    """Players preselected on the new-cup forms: the roster of the last cup.

    The last cup is the most recent one by date that is neither soft-deleted
    nor cancelled, so a cup still in progress counts. (cups.date is UNIQUE; the
    id in the ORDER BY only keeps the pick deterministic.)

    Who was on it depends on its state. A cup in progress has its live
    cup_players roster. A finished cup has the players with a score, which is
    the only record a manually entered cup (POST /cups) writes and the one that
    later score edits keep current; cup_players is used only if it has no
    scores at all. With no such cup, or one with nobody on it, every player is
    preselected.
    """
    last_cup = conn.execute(
        "SELECT id, status FROM cups WHERE deleted_at IS NULL AND status != 'cancelled' "
        "ORDER BY date DESC, id DESC LIMIT 1"
    ).fetchone()
    if last_cup is not None:
        sources = ["cup_players"]
        if last_cup["status"] != "in_progress":
            sources.insert(0, "scores")
        for source in sources:
            roster = conn.execute(
                "SELECT id, name, line, has_line FROM players WHERE id IN ("
                f"SELECT player_id FROM {source} WHERE cup_id = ?"
                ") ORDER BY name",
                (last_cup["id"],),
            ).fetchall()
            if roster:
                return roster
    return conn.execute(
        "SELECT id, name, line, has_line FROM players ORDER BY name"
    ).fetchall()


def get_in_progress_cup():
    conn = get_connection()
    cup = conn.execute(
        "SELECT id FROM cups WHERE status = 'in_progress' AND deleted_at IS NULL LIMIT 1"
    ).fetchone()
    conn.close()
    return cup


@app.route("/")
def index():
    in_progress = get_in_progress_cup()
    conn = get_connection()
    cancelled = conn.execute(
        "SELECT id FROM cups WHERE status = 'cancelled' ORDER BY id DESC LIMIT 20"
    ).fetchall()
    conn.close()
    return render_template(
        "index.html", in_progress_cup=in_progress,
        cancelled_cup_ids=[r["id"] for r in cancelled],
    )


MAX_PLAYER_NAME_LENGTH = 30


_NAME_BREAKING_CATEGORIES = ("Cc", "Zl", "Zp")


def clean_player_name(raw, current=None):
    """A submitted player name, ready to store (#87).

    Each run of control characters and Unicode line/paragraph separators (a
    newline or U+2028 in a name broke the inline JS on the cup forms) becomes
    one space, so "tab<TAB>name" reads "tab name"; then the name is trimmed.
    Format characters (Cf) are kept: emoji ZWJ sequences need them.
    Raises InvalidInput for an empty result, or for one over
    MAX_PLAYER_NAME_LENGTH (the cap the forms' maxlength implies) unless it is
    the player's `current` name unchanged: a legacy long name mustn't block
    editing that player's line.
    """
    parts = []
    for ch in raw or "":
        if unicodedata.category(ch) in _NAME_BREAKING_CATEGORIES:
            if parts and parts[-1] != " ":
                parts.append(" ")
        else:
            parts.append(ch)
    name = "".join(parts).strip()
    if not name:
        raise InvalidInput("Name cannot be empty.")
    if len(name) > MAX_PLAYER_NAME_LENGTH and name != current:
        raise InvalidInput(f"Name must be {MAX_PLAYER_NAME_LENGTH} characters or fewer.")
    return name


@app.route("/players")
def players():
    conn = get_connection()
    rows = conn.execute(
        "SELECT id, name, line, has_line FROM players ORDER BY name"
    ).fetchall()
    conn.close()
    return render_template("players.html", players=rows)


@app.route("/players", methods=["POST"])
def create_player():
    try:
        name = clean_player_name(request.form.get("name"))
    except InvalidInput as e:
        flash(str(e))
        return redirect(url_for("players"))
    has_line = request.form.get("has_line") == "on"
    conn = get_connection()
    try:
        conn.execute(
            "INSERT INTO players (name, has_line) VALUES (?, ?)", (name, has_line)
        )
        conn.commit()
    except sqlite3.IntegrityError:
        flash(f"A player named \"{name}\" already exists.")
    finally:
        conn.close()
    return redirect(url_for("players"))


@app.route("/players/<int:player_id>/edit")
def edit_player(player_id):
    conn = get_connection()
    player = conn.execute(
        "SELECT id, name, line, has_line FROM players WHERE id = ?", (player_id,)
    ).fetchone()
    conn.close()
    if player is None:
        abort(404)
    return render_template("player_edit.html", player=player)


@app.route("/players/<int:player_id>/edit", methods=["POST"])
def update_player(player_id):
    conn = get_connection()
    player = conn.execute(
        "SELECT id, name FROM players WHERE id = ?", (player_id,)
    ).fetchone()
    if player is None:
        conn.close()
        abort(404)
    try:
        name = clean_player_name(request.form.get("name"), current=player["name"])
    except InvalidInput as e:
        conn.close()
        flash(str(e))
        return redirect(url_for("edit_player", player_id=player_id))
    has_line = request.form.get("has_line") == "on"
    line = request.form.get("line", "0").strip()
    try:
        line = parse_int_field(line)
    except ValueError:
        conn.close()
        flash("Line must be a number.")
        return redirect(url_for("edit_player", player_id=player_id))
    if not (-MAX_LINE <= line <= MAX_LINE):
        conn.close()
        flash(LINE_RANGE_MSG)
        return redirect(url_for("edit_player", player_id=player_id))
    if not has_line:
        line = 0
    try:
        conn.execute(
            "UPDATE players SET name = ?, line = ?, has_line = ? WHERE id = ?",
            (name, line, has_line, player_id),
        )
        conn.commit()
    except sqlite3.IntegrityError:
        flash(f"A player named \"{name}\" already exists.")
        return redirect(url_for("edit_player", player_id=player_id))
    finally:
        conn.close()
    return redirect(url_for("players"))


@app.route("/players/<int:player_id>/delete", methods=["POST"])
def delete_player(player_id):
    conn = get_connection()
    has_scores = conn.execute(
        "SELECT 1 FROM scores s JOIN cups c ON s.cup_id = c.id "
        "WHERE s.player_id = ? AND c.deleted_at IS NULL LIMIT 1",
        (player_id,),
    ).fetchone()
    if has_scores:
        conn.close()
        flash("Cannot delete a player who has scores recorded.")
        return redirect(url_for("players"))
    # A player attached to a cup (including an in-progress session) has a
    # cup_players row. With foreign_keys=ON and no CASCADE, deleting the player
    # would raise IntegrityError -> uncaught 500. Reject cleanly instead.
    in_cup = conn.execute(
        "SELECT 1 FROM cup_players WHERE player_id = ? LIMIT 1", (player_id,)
    ).fetchone()
    if in_cup:
        conn.close()
        flash("Cannot delete a player who is in a cup.")
        return redirect(url_for("players"))
    try:
        conn.execute("DELETE FROM line_changes WHERE player_id = ?", (player_id,))
        conn.execute("DELETE FROM scores WHERE player_id = ?", (player_id,))
        conn.execute("DELETE FROM players WHERE id = ?", (player_id,))
        conn.commit()
    except sqlite3.IntegrityError:
        flash("Cannot delete a player who is referenced elsewhere.")
    finally:
        conn.close()
    return redirect(url_for("players"))


@app.route("/cups")
def cups():
    conn = get_connection()
    rows = conn.execute(
        "SELECT id, date, notes, bets, game_edition, first_edition FROM cups "
        "WHERE deleted_at IS NULL AND status = 'completed' ORDER BY date DESC"
    ).fetchall()
    cup_ids = [r["id"] for r in rows]
    results = {}
    if cup_ids:
        placeholders = ",".join("?" * len(cup_ids))
        score_rows = conn.execute(
            f"SELECT s.cup_id, s.score, s.line_score, s.won_tiebreaker, p.name "
            f"FROM scores s JOIN players p ON s.player_id = p.id "
            f"WHERE s.cup_id IN ({placeholders}) "
            f"ORDER BY s.line_score DESC, p.name",
            cup_ids,
        ).fetchall()
        for s in score_rows:
            results.setdefault(s["cup_id"], []).append(s)
        lc_rows = conn.execute(
            f"SELECT lc.cup_id, lc.line_before, lc.line_after, p.name "
            f"FROM line_changes lc JOIN players p ON lc.player_id = p.id "
            f"WHERE lc.cup_id IN ({placeholders}) "
            f"ORDER BY p.name",
            cup_ids,
        ).fetchall()
        photo_rows = conn.execute(
            f"SELECT DISTINCT cup_id, block FROM cup_photos WHERE cup_id IN ({placeholders})",
            cup_ids,
        ).fetchall()
        photo_cup_ids = {r["cup_id"] for r in photo_rows}
        # A mixed cup can carry one photo PER CONSOLE BLOCK, so history shows a
        # thumbnail per block, each labelled with the real console. Blockless
        # (NULL) rows stay on the single whole-cup thumbnail.
        photo_blocks = {}
        for r in photo_rows:
            if r["block"] in PHOTO_BLOCKS:
                photo_blocks.setdefault(r["cup_id"], set()).add(r["block"])
    else:
        lc_rows = []
        photo_cup_ids = set()
        photo_blocks = {}
    line_changes = {}
    for lc in lc_rows:
        line_changes.setdefault(lc["cup_id"], []).append(lc)
    conn.close()
    # [(block, console label)] per cup, in played order — only for cups that
    # actually have per-block photos.
    block_photo_labels = {
        cup_id: [
            (b, edition_label(block_edition(cup, b)))
            for b in PHOTO_BLOCKS
            if b in blocks
        ]
        for cup in rows
        for cup_id, blocks in [(cup["id"], photo_blocks.get(cup["id"], set()))]
        if blocks
    }
    return render_template(
        "cups.html",
        cups=rows,
        results=results,
        line_changes=line_changes,
        photo_cup_ids=photo_cup_ids,
        block_photo_labels=block_photo_labels,
    )


@app.route("/cups", methods=["POST"])
def create_cup():
    date_str = request.form.get("date", "").strip()
    notes = request.form.get("notes", "").strip() or None
    bets = request.form.get("bets", "").strip() or None
    tz_offset = request.form.get("tz_offset", "")

    if date_str:
        try:
            date_utc = local_date_to_utc(date_str, tz_offset)
        except InvalidInput as e:
            flash(str(e))
            return redirect(url_for("cups"))
    else:
        # Second precision (not :00) so same-minute auto-dated cups don't collide
        # on the cups.date UNIQUE constraint (issue #32).
        date_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

    try:
        scores_data = parse_scores_from_form(request.form)
    except InvalidInput as e:
        flash(str(e))
        return redirect(url_for("new_cup"))
    if not scores_data:
        flash("A cup must have at least one player with a score.")
        return redirect(url_for("new_cup"))

    conn = get_connection()
    try:
        zero_lines_for_lineless_players(conn, scores_data)
    finally:
        conn.close()
    for s in scores_data:
        s["line_score"] = s["score"] + s["line"]
    lines_by_id = {s["player_id"]: s["line"] for s in scores_data}
    error = validate_scores(scores_data, lines_by_id)
    if error:
        flash(error)
        return redirect(url_for("new_cup"))

    try:
        photo = parse_photo_from_form(request.form)
    except InvalidInput as e:
        flash(str(e))
        return redirect(url_for("new_cup"))

    conn = get_connection()
    try:
        cursor = conn.execute(
            "INSERT INTO cups (date, notes, bets) VALUES (?, ?, ?)",
            (date_utc, notes, bets),
        )
        cup_id = cursor.lastrowid
        save_scores(conn, cup_id, scores_data)
        changes = apply_line_adjustments(conn, cup_id, scores_data)
        if photo:
            save_cup_photo(conn, cup_id, photo)
        conn.commit()
        if photo:
            # Confirm the photo made it — the attach is async client-side, so
            # an explicit "photo saved" closes the loop on silent drops.
            flash("Cup recorded — photo saved.", "success")
        if changes:
            player_names = {
                r["id"]: r["name"]
                for r in conn.execute("SELECT id, name FROM players").fetchall()
            }
            parts = []
            for c in changes:
                if c["line_before"] != c["line_after"]:
                    name = player_names[c["player_id"]]
                    parts.append(
                        f"{name}: {format_line(c['line_before'])} → {format_line(c['line_after'])}"
                    )
            if parts:
                flash("Lines adjusted: " + ", ".join(parts), "info")
    except sqlite3.IntegrityError:
        flash("A cup already exists at that time.")
    finally:
        conn.close()
    return redirect(url_for("cups"))


@app.route("/cups/<int:cup_id>/edit")
def edit_cup(cup_id):
    conn = get_connection()
    cup = conn.execute(
        # Only a finished cup is edited here: a live cup is played from its
        # session page (#120) and a cancelled cup has no scores to edit (#129).
        "SELECT id, date, notes, bets, game_edition, first_edition FROM cups "
        "WHERE id = ? AND deleted_at IS NULL AND status = 'completed'",
        (cup_id,),
    ).fetchone()
    if cup is None:
        conn.close()
        abort(404)
    existing_scores = conn.execute(
        "SELECT s.player_id, s.score, s.line AS score_line, s.won_tiebreaker, p.name, p.line, p.has_line "
        "FROM scores s JOIN players p ON s.player_id = p.id "
        "WHERE s.cup_id = ? ORDER BY p.name",
        (cup_id,),
    ).fetchall()
    all_players = conn.execute(
        "SELECT id, name, line, has_line FROM players ORDER BY name"
    ).fetchall()
    has_photo = (
        conn.execute(
            "SELECT 1 FROM cup_photos WHERE cup_id = ? LIMIT 1", (cup_id,)
        ).fetchone()
        is not None
    )
    # Mixed cups keep one photo per console block; show each, labelled with the
    # real console in played order.
    block_photos = photo_blocks_for_cup(conn, cup_id)
    block_photo_labels = [
        (b, edition_label(block_edition(cup, b)))
        for b in PHOTO_BLOCKS
        if b in block_photos
    ]
    # Single source of truth for the line UI (the template used to re-derive it
    # from a `game_edition == 'wii'` string test in two places, HTML and JS).
    lines_on = cup_uses_lines(conn, cup_id)
    conn.close()
    scores_by_player = {s["player_id"]: s for s in existing_scores}
    cup_players = [{"id": s["player_id"], "name": s["name"], "line": s["line"], "has_line": s["has_line"]} for s in existing_scores]
    lines_by_id = {p["id"]: p["line"] for p in all_players}
    return render_template(
        "cup_edit.html",
        cup=cup,
        players=cup_players,
        all_players=all_players,
        scores_by_player=scores_by_player,
        lines_by_id=lines_by_id,
        lines_on=lines_on,
        has_photo=has_photo,
        block_photo_labels=block_photo_labels,
    )


@app.route("/cups/<int:cup_id>/edit", methods=["POST"])
def update_cup(cup_id):
    conn = get_connection()
    cup = conn.execute(
        "SELECT id, status, game_edition, first_edition FROM cups "
        "WHERE id = ? AND deleted_at IS NULL",
        (cup_id,),
    ).fetchone()
    if cup is None:
        conn.close()
        abort(404)
    if cup["status"] == "in_progress":
        # A live cup's scores are written once, by the completion form (#120).
        # Scores written here would sit on the in-progress cup until completion
        # overwrote them. The edit page isn't linked for a live cup; this
        # catches a direct POST, writing nothing.
        conn.close()
        flash("This cup is still in progress. Finish it from the cup session.")
        return redirect(url_for("cup_session_race", cup_id=cup_id))
    if cup["status"] != "completed":
        # A cancelled cup carries no scores (#129); writing some here broke that.
        conn.close()
        abort(404)

    date_str = request.form.get("date", "").strip()
    notes = request.form.get("notes", "").strip() or None
    # No bets key keeps the stored bets; a present field (even blank) replaces
    # them. Applied inside the guarded UPDATE below.
    bets_sent = "bets" in request.form
    bets = request.form.get("bets", "").strip() or None
    tz_offset = request.form.get("tz_offset", "")

    if not date_str:
        conn.close()
        flash("Date cannot be empty.")
        return redirect(url_for("edit_cup", cup_id=cup_id))

    try:
        date_utc = local_date_to_utc(date_str, tz_offset)
    except InvalidInput as e:
        conn.close()
        flash(str(e))
        return redirect(url_for("edit_cup", cup_id=cup_id))

    try:
        scores_data = parse_scores_from_form(request.form)
    except InvalidInput as e:
        conn.close()
        flash(str(e))
        return redirect(url_for("edit_cup", cup_id=cup_id))
    if not scores_data and conn.execute(
        "SELECT 1 FROM scores WHERE cup_id = ? LIMIT 1", (cup_id,)
    ).fetchone():
        # save_scores DELETEs every row before re-inserting, so an empty
        # submission (every score box cleared, or every row removed) would
        # silently wipe the scoreboard and leave a completed cup with nothing
        # in it (issue #78). Reject it the way create_cup does, writing
        # nothing — not even the date/notes/bets. A cup that already has no
        # scores (e.g. one emptied by that old bug) can still take a
        # date/notes/bets edit.
        conn.close()
        flash("A cup must have at least one player with a score.")
        return redirect(url_for("edit_cup", cup_id=cup_id))
    if scores_data:
        # Switch (mk8dx) cups are lineless — drop any submitted line (incl. from
        # the add-player path) before validation or storage.
        zero_lines_if_lineless(conn, cup_id, scores_data)
        zero_lines_for_lineless_players(conn, scores_data)
        for s in scores_data:
            s["line_score"] = s["score"] + s["line"]
        lines_by_id = {s["player_id"]: s["line"] for s in scores_data}
        error = validate_scores(scores_data, lines_by_id)
        if error:
            conn.close()
            flash(error)
            return redirect(url_for("edit_cup", cup_id=cup_id))

    # This form only knows totals (it renders no block inputs), so a rewrite
    # would blank a mixed cup's halves even on a notes-only edit. Keep each
    # row's breakdown when it still sums to the total being written.
    preserve_block_scores(conn, cup_id, scores_data)
    # Defence in depth, mirroring cup_session_submit: preserve_block_scores only
    # ever re-attaches a pair it read back from this cup, and blocks are only
    # written for mixed cups — but pair the two calls the same way here so a
    # non-mixed cup can never carry a breakdown, whatever a future edit does.
    clear_blocks_if_not_mixed(cup, scores_data)

    try:
        # The status test sits in the UPDATE too, and the scores are written
        # only when it hit the row, so a cup whose status changed since the
        # check above takes nothing.
        result = conn.execute(
            "UPDATE cups SET date = ?, notes = ?, "
            "bets = CASE WHEN ? THEN ? ELSE bets END "
            "WHERE id = ? AND deleted_at IS NULL AND status = 'completed'",
            (date_utc, notes, bets_sent, bets, cup_id),
        )
        if result.rowcount == 0:
            conn.rollback()
            abort(404)
        # Empty here means the cup had no scores at the guard above; skip the
        # DELETE so scores a concurrent request saved since then survive.
        if scores_data:
            save_scores(conn, cup_id, scores_data)
        conn.commit()
    except sqlite3.IntegrityError:
        flash("A cup already exists at that time.")
        return redirect(url_for("edit_cup", cup_id=cup_id))
    finally:
        conn.close()
    return redirect(url_for("cups"))


@app.route("/cups/<int:cup_id>/delete", methods=["POST"])
def delete_cup(cup_id):
    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    conn = get_connection()
    try:
        # Never soft-delete a live cup (#71): it would vanish from /cups while
        # still holding the app-wide in-progress slot, and completing it later
        # would shift players.line from a cup nobody can see. The status test
        # sits in the UPDATE itself so a cup started meanwhile can't slip past.
        cursor = conn.execute(
            "UPDATE cups SET deleted_at = ? "
            "WHERE id = ? AND deleted_at IS NULL AND status != 'in_progress'",
            (now_utc, cup_id),
        )
        if cursor.rowcount == 0 and conn.execute(
            "SELECT 1 FROM cups WHERE id = ? AND deleted_at IS NULL AND status = 'in_progress'",
            (cup_id,),
        ).fetchone():
            flash("A cup in progress can't be deleted. Cancel it from the cup session instead.")
        conn.commit()
    finally:
        conn.close()
    return redirect(url_for("cups"))


def validate_scores(scores_data, lines_by_id=None):
    """Validate tiebreaker rules for a set of scores.

    scores_data is a list of dicts with keys: player_id, score, won_tiebreaker.
    lines_by_id is an optional dict of player_id -> line value. When provided,
    ties are checked against line-adjusted scores (raw + line) instead of raw scores.
    Returns an error message string or None.
    """
    def effective_score(s):
        if lines_by_id is not None:
            return s["score"] + lines_by_id.get(s["player_id"], 0)
        return s["score"]

    score_counts = Counter(effective_score(s) for s in scores_data)
    tiebreaker_winners = [s for s in scores_data if s["won_tiebreaker"]]
    # Each winner must be in a tie group
    for w in tiebreaker_winners:
        if score_counts[effective_score(w)] < 2:
            return "Tiebreaker winner must share their score with at least one other player."
    # At most one winner per score value
    winner_scores = Counter(effective_score(w) for w in tiebreaker_winners)
    for score, count in winner_scores.items():
        if count > 1:
            return "Only one player can win the tiebreaker per tie group."
    return None


# SQLite stores INTEGER as a signed 64-bit value. Anything outside this range
# raises OverflowError when bound as a query parameter, so we reject it up front.
SQLITE_MIN_INT = -(2**63)
SQLITE_MAX_INT = 2**63 - 1


class InvalidInput(Exception):
    """Raised when hostile/malformed form input can't be parsed into valid data.

    Views catch this and turn it into a flash + redirect (a clean 4xx-style
    response) instead of letting a ValueError/OverflowError bubble up as a 500.
    """


def parse_int_field(raw):
    """Parse a form value into an int that fits SQLite's signed 64-bit range.

    Raises ValueError on non-numeric input (from int()) or on a value outside
    the range SQLite's INTEGER column can hold (which would otherwise raise
    OverflowError only later, mid-transaction, at parameter-binding time).
    """
    value = int(raw)
    if not (SQLITE_MIN_INT <= value <= SQLITE_MAX_INT):
        raise ValueError("integer out of range for SQLite INTEGER")
    return value


def checked_line_score(score, line):
    """Return score + line, validated to fit SQLite's signed 64-bit range.

    parse_int_field bounds each operand individually, but the value actually
    bound to the DB is their SUM (line_score). Two in-range operands can still
    add up past ±2^63, which would raise OverflowError at bind time (a 500).
    Reject up front with InvalidInput so callers turn it into a clean 4xx.
    """
    total = score + line
    if not (SQLITE_MIN_INT <= total <= SQLITE_MAX_INT):
        raise InvalidInput("Score plus line adjustment is out of range.")
    return total


# A cup has only a handful of players; anything beyond this is an abusive /
# malformed submission, not a real one. Cap the parsed list length so a caller
# can't force us to iterate/parse an enormous number of rows.
MAX_SCORE_ROWS = 50

# A player's line is a small handicap (it moves by 3 per 3-player cup). Bound
# it on every write so the +3/-3 adjustment can never overflow SQLite's
# INTEGER and an absurd value can't be stored (#89).
MAX_LINE = 999
LINE_RANGE_MSG = f"Lines must be between -{MAX_LINE} and {MAX_LINE}."

# A cup total (or a mixed cup's per-console half) is points earned, never
# negative (#91). Only the lower bound is enforced: the upper bound depends on
# how many races were played and is left to the people entering scores.
NEGATIVE_SCORE_MSG = "Scores can't be negative."


def parse_scores_from_form(form):
    """Extract score data from form submission.

    Expects form fields: player_ids[], scores[], lines[] (optional), tiebreakers[] (list of player_ids).
    Returns list of dicts with keys: player_id, score, line, won_tiebreaker.
    Skips players with empty score fields.

    Raises InvalidInput if a player_id or score is non-numeric or out of the
    SQLite INTEGER range, so callers can reject the request cleanly.
    """
    player_ids = form.getlist("player_ids[]")
    raw_scores = form.getlist("scores[]")
    lines = form.getlist("lines[]")
    tiebreaker_ids = set(form.getlist("tiebreakers[]"))
    # Reject absurdly long lists up front (DoS flank) — a real cup has a
    # handful of players, never dozens.
    if (
        len(player_ids) > MAX_SCORE_ROWS
        or len(raw_scores) > MAX_SCORE_ROWS
        or len(lines) > MAX_SCORE_ROWS
    ):
        raise InvalidInput("Too many players/scores submitted.")
    # player_ids[] and scores[] are paired positionally (zip). If their counts
    # differ, the pairing is ambiguous and would silently misattribute scores to
    # the wrong player (issue #45 — e.g. a removed middle player whose hidden
    # player_ids[] input still submitted while its scores[] input did not).
    # Reject rather than guess.
    if len(player_ids) != len(raw_scores):
        raise InvalidInput("Player and score fields are misaligned.")
    scores_data = []
    for i, (pid, raw) in enumerate(zip(player_ids, raw_scores)):
        raw = raw.strip()
        if raw == "":
            continue
        line_val = 0
        if i < len(lines) and lines[i].strip() != "":
            # Lenient: an unparseable line is treated as no line. A number
            # outside ±MAX_LINE is rejected (#89).
            try:
                line_val = int(lines[i].strip())
            except ValueError:
                line_val = 0
            if not (-MAX_LINE <= line_val <= MAX_LINE):
                raise InvalidInput(LINE_RANGE_MSG)
        try:
            player_id = parse_int_field(pid)
            score = parse_int_field(raw)
        except ValueError:
            raise InvalidInput("Player IDs and scores must be valid whole numbers.")
        if score < 0:
            raise InvalidInput(NEGATIVE_SCORE_MSG)
        # Validate the SUM (score + line) up front; it's what gets bound to the
        # line_score column and can overflow even when both operands are in range.
        checked_line_score(score, line_val)
        scores_data.append({
            "player_id": player_id,
            "score": score,
            "line": line_val,
            "won_tiebreaker": str(pid) in tiebreaker_ids,
        })
    return scores_data


# Rejection message for a half-filled block row. ONE constant because the
# client-side submit guard in cup_session_complete.html shows the same sentence
# before the round trip — two copies would drift, and the wording is the whole
# value of the message.
#
# It says "use 0", not "leave both blank and enter the total": the both-blank
# fallback exists server-side (non-JS / crafted POSTs) but is unreachable from
# the UI, where the total input is readonly on a mixed cup. The realistic case
# is a player who joined mid-cup and scored nothing on the first console, and
# for them 0 is both correct and enterable.
BLOCK_HALF_MISSING_MSG = (
    "Enter both console scores for every player — use 0 if they scored nothing "
    "on that console."
)

# Prefix of the completion form's "missing scores" rejection (issue #73). Same
# one-constant rule as BLOCK_HALF_MISSING_MSG: cup_session_complete.html builds
# the identical sentence client-side from the row names, so the prefix is
# injected into the template rather than retyped there.
MISSING_SCORES_MSG_PREFIX = "Enter a score for "


def missing_scores_message(names):
    """'Enter a score for Alice.' / '... Alice and Bob.' / '... Alice, Bob and Carol.'"""
    names = list(names)
    if len(names) == 1:
        listed = names[0]
    else:
        listed = ", ".join(names[:-1]) + " and " + names[-1]
    return MISSING_SCORES_MSG_PREFIX + listed + "."


def parse_block_scores_from_form(form, scores_data):
    """Fold a MIXED cup's per-console block scores into `scores_data`.

    A mixed cup is scored on two consoles whose results screens each start from
    zero, so the completion form collects the two halves separately and the cup
    total is their SUM. Reads block1_scores[] / block2_scores[] positionally
    against player_ids[] (same cap, same parse, same misalignment reject as the
    issue-#45 guard on scores[]).

    Per row:
      * both blank  -> leave the row alone; whatever total was typed stands
                       (back-compat, non-JS, and crafted POSTs all keep working).
      * both filled -> set block1/block2 AND OVERWRITE the row's total with
                       their sum. The server is authoritative: a submitted total
                       that disagrees with the blocks (stale JS, a lying POST)
                       must never be what gets recorded, or `score ==
                       block1 + block2` stops being an invariant.
      * exactly one -> InvalidInput. That shape CANNOT satisfy the invariant and
                       guessing the missing half is precisely the silently-wrong
                       number this whole feature exists to prevent.

    Runs over the RAW form arrays, not `scores_data`: parse_scores_from_form
    SKIPS rows whose scores[] is empty, and a block-only row (both halves typed,
    total left blank because JS didn't run) produces exactly that — so such a
    row has no entry yet and is INSERTED here, in form order.
    """
    player_ids = form.getlist("player_ids[]")
    raw_scores = form.getlist("scores[]")
    raw_b1 = form.getlist("block1_scores[]")
    raw_b2 = form.getlist("block2_scores[]")
    if not raw_b1 and not raw_b2:
        return
    if len(raw_b1) > MAX_SCORE_ROWS or len(raw_b2) > MAX_SCORE_ROWS:
        raise InvalidInput("Too many players/scores submitted.")
    if (
        len(raw_b1) != len(player_ids)
        or len(raw_b2) != len(player_ids)
        or len(raw_scores) != len(player_ids)
    ):
        raise InvalidInput("Player and block-score fields are misaligned.")

    tiebreaker_ids = set(form.getlist("tiebreakers[]"))
    # scores_data is in form order but SKIPS empty-total rows, so walk the form
    # and advance a cursor in lockstep instead of keying on player_id (which a
    # duplicate-id submit would make ambiguous; the roster guard rejects those
    # later, but this must not misattribute in the meantime).
    cursor = 0
    for i, pid in enumerate(player_ids):
        entry = None
        if raw_scores[i].strip() != "":
            entry = scores_data[cursor]
            cursor += 1
        b1_raw = raw_b1[i].strip()
        b2_raw = raw_b2[i].strip()
        if b1_raw == "" and b2_raw == "":
            continue
        if b1_raw == "" or b2_raw == "":
            raise InvalidInput(BLOCK_HALF_MISSING_MSG)
        try:
            player_id = parse_int_field(pid)
            block1 = parse_int_field(b1_raw)
            block2 = parse_int_field(b2_raw)
        except ValueError:
            raise InvalidInput("Player IDs and scores must be valid whole numbers.")
        if block1 < 0 or block2 < 0:
            raise InvalidInput(NEGATIVE_SCORE_MSG)
        total = block1 + block2
        if not (SQLITE_MIN_INT <= total <= SQLITE_MAX_INT):
            raise InvalidInput("Block scores add up out of range.")
        if entry is None:
            entry = {
                "player_id": player_id,
                "score": total,
                "line": 0,
                "won_tiebreaker": str(pid) in tiebreaker_ids,
            }
            scores_data.insert(cursor, entry)
            cursor += 1
        else:
            entry["score"] = total
        entry["block1"] = block1
        entry["block2"] = block2
        # The stored line_score is score + line; bound it like every other path.
        checked_line_score(entry["score"], entry["line"])


def clear_blocks_if_not_mixed(cup, scores_data):
    """Authoritative server-side guard behind the block UI (mirrors
    zero_lines_if_lineless): only a MIXED cup may store a block breakdown. A
    crafted POST carrying block1_scores[]/block2_scores[] at a Wii or Switch cup
    must leave scores.block1_score/block2_score NULL, so a pure cup's row is
    byte-identical to what it was before this feature existed."""
    if is_mixed_cup(cup):
        return
    for s in scores_data:
        s["block1"] = None
        s["block2"] = None


def preserve_block_scores(conn, cup_id, scores_data):
    """Carry a row's EXISTING block breakdown through a rewrite that didn't
    change its total.

    save_scores DELETEs + re-INSERTs, so a write path that knows nothing about
    blocks (`/cups/<id>/edit`, which renders no block inputs and always
    resubmits the unchanged totals) NULLed every half — a notes-only edit
    silently destroyed a mixed cup's whole breakdown, and the completion page
    then showed blank halves above a readonly total, i.e. unrecoverable without
    retyping.

    The rule that matters is the INVARIANT, not "any rewrite wipes blocks":
    stored `score` must equal `block1 + block2` whenever both are non-NULL. So
    a half pair is carried over ONLY when it still sums to the total being
    written; a genuinely changed total finds no matching pair and its halves
    stay NULL (same as before), and every other row is untouched. Rows the
    caller already resolved (the mixed completion path, which sets block1/
    block2 from the submitted halves) are left exactly as they are.
    """
    if not scores_data:
        return
    existing = {
        r["player_id"]: r
        for r in conn.execute(
            "SELECT player_id, block1_score, block2_score FROM scores WHERE cup_id = ?",
            (cup_id,),
        ).fetchall()
    }
    if not existing:
        return
    for s in scores_data:
        if s.get("block1") is not None or s.get("block2") is not None:
            continue
        prev = existing.get(s["player_id"])
        if prev is None:
            continue
        b1, b2 = prev["block1_score"], prev["block2_score"]
        if b1 is None or b2 is None:
            continue
        if b1 + b2 != s["score"]:
            # The total moved (or the stored pair never matched it) — a
            # breakdown that contradicts the number beside it is worse than no
            # breakdown, so let it go NULL.
            continue
        s["block1"] = b1
        s["block2"] = b2


def save_scores(conn, cup_id, scores_data):
    """Insert or replace scores for a cup.

    DELETE + re-INSERT is deliberate for the block columns: any write path that
    doesn't know about blocks (manual cup create, /cups/<id>/edit) simply omits
    them and the rewritten row gets NULLs — so a stale half can never survive a
    rewrite and contradict the total. `/cups/<id>/edit` first calls
    preserve_block_scores, which re-attaches a breakdown ONLY when it still sums
    to the total being written (see there).
    """
    conn.execute("DELETE FROM scores WHERE cup_id = ?", (cup_id,))
    for s in scores_data:
        conn.execute(
            "INSERT INTO scores (cup_id, player_id, score, line, line_score, won_tiebreaker, "
            "block1_score, block2_score) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                cup_id,
                s["player_id"],
                s["score"],
                s["line"],
                s["line_score"],
                s["won_tiebreaker"] or None,
                s.get("block1"),
                s.get("block2"),
            ),
        )


def calculate_placements(scores_with_lines):
    """Calculate placements from line-adjusted scores.

    scores_with_lines: list of dicts with keys: player_id, score, line, won_tiebreaker.
    Returns the list sorted by placement, with line_score and placement added to each dict.
    """
    for s in scores_with_lines:
        s["line_score"] = s["score"] + s["line"]

    sorted_scores = sorted(
        scores_with_lines,
        key=lambda s: (-s["line_score"], -(1 if s["won_tiebreaker"] else 0)),
    )

    for i, s in enumerate(sorted_scores):
        if i == 0:
            s["placement"] = 1
        elif s["line_score"] != sorted_scores[i - 1]["line_score"]:
            s["placement"] = i + 1
        elif sorted_scores[i - 1]["won_tiebreaker"] and not s["won_tiebreaker"]:
            s["placement"] = i + 1
        else:
            s["placement"] = sorted_scores[i - 1]["placement"]

    return sorted_scores


def cup_uses_lines(conn, cup_id):
    """Whether a cup uses the line handicap. Lines are a Wii-only mechanic;
    Switch (mk8dx) — and any non-Wii edition — cups are lineless.

    MIXED cups are lineless too, by Graham's house rule: the halves are scored
    on two consoles and the line is worked out manually, so the app must never
    touch players.line or write line_changes for a mixed cup. That falls out of
    the `== 'wii'` test below — deliberately NOT special-cased, so there is one
    rule and no second code path to keep in sync.
    """
    row = conn.execute(
        "SELECT game_edition FROM cups WHERE id = ?", (cup_id,)
    ).fetchone()
    return row is not None and row["game_edition"] == "wii"


def zero_lines_if_lineless(conn, cup_id, scores_data):
    """For a lineless (non-Wii) cup, force every score's line to 0 so line_score
    equals the raw score. This is the authoritative server-side guard behind the
    hidden line UI: a crafted POST carrying non-zero lines[] on a Switch cup must
    not persist a handicap in scores.line / line_score."""
    if cup_uses_lines(conn, cup_id):
        return
    for s in scores_data:
        s["line"] = 0
        s["line_score"] = s["score"]


def zero_lines_for_lineless_players(conn, scores_data):
    """Force line = 0 for every player whose players.has_line is 0 (#79).

    The forms render a line input only for has_line players, so a line for
    anyone else is a crafted POST. The player's flag is authoritative, the same
    way zero_lines_if_lineless makes the cup's edition authoritative. Runs
    before line_score is computed.
    """
    if not scores_data:
        return
    ids = [s["player_id"] for s in scores_data]
    placeholders = ",".join("?" * len(ids))
    lined = {
        r["id"]
        for r in conn.execute(
            f"SELECT id FROM players WHERE has_line = 1 AND id IN ({placeholders})", ids
        ).fetchall()
    }
    for s in scores_data:
        if s["player_id"] not in lined:
            s["line"] = 0


def apply_line_adjustments(conn, cup_id, scores_data):
    """Apply line adjustments for a 3-player Wii cup.

    Only applies if exactly 3 players AND the cup is a Wii cup. Lines are a
    Wii-only mechanic — Switch (mk8dx) cups stay lineless, so they never create
    line_changes or adjust players.line. Returns list of changes for display, or
    empty list if no adjustments were made.
    """
    if len(scores_data) != 3:
        return []

    # Lines apply to Wii only; Switch cups are lineless.
    if not cup_uses_lines(conn, cup_id):
        return []

    # Fetch has_line flag and current player line for each player
    player_ids = [s["player_id"] for s in scores_data]
    placeholders = ",".join("?" * len(player_ids))
    rows = conn.execute(
        f"SELECT id, line, has_line FROM players WHERE id IN ({placeholders})", player_ids
    ).fetchall()
    player_line_by_id = {r["id"]: r["line"] for r in rows}
    has_line_by_id = {r["id"]: r["has_line"] for r in rows}

    # Use the per-score line (from the form) for placement calculation
    scores_with_lines = [
        {
            "player_id": s["player_id"],
            "score": s["score"],
            "line": s["line"],
            "won_tiebreaker": s["won_tiebreaker"],
        }
        for s in scores_data
    ]

    placements = calculate_placements(scores_with_lines)

    # Skip adjustments if any unresolved ties exist
    placement_counts = Counter(s["placement"] for s in placements)
    if any(count > 1 for count in placement_counts.values()):
        return []

    changes = []
    for s in placements:
        # Only adjust lines for players who play with a line
        if not has_line_by_id[s["player_id"]]:
            continue

        if s["placement"] == 1:
            delta = -3
        elif s["placement"] == 2:
            delta = 0
        else:
            delta = 3

        line_before = player_line_by_id[s["player_id"]]
        # Clamped to the same ±MAX_LINE bound the forms enforce (#89), or the
        # player's next completion/edit would refuse their own line.
        line_after = max(-MAX_LINE, min(MAX_LINE, line_before + delta))
        conn.execute("UPDATE players SET line = ? WHERE id = ?", (line_after, s["player_id"]))
        conn.execute(
            "INSERT INTO line_changes (cup_id, player_id, line_before, line_after) VALUES (?, ?, ?, ?)",
            (cup_id, s["player_id"], line_before, line_after),
        )
        changes.append({
            "player_id": s["player_id"],
            "line_before": line_before,
            "line_after": line_after,
        })

    return changes


# --- Cup create with scores ---


@app.route("/cups/new")
def new_cup():
    conn = get_connection()
    default_players = default_roster_players(conn)
    all_players = conn.execute(
        "SELECT id, name, line, has_line FROM players ORDER BY name"
    ).fetchall()
    conn.close()
    return render_template(
        "cup_new.html", players=default_players, all_players=all_players
    )


# --- Cup edit with scores (extended) ---
# edit_cup and update_cup are above; we replace them here to add score handling.


# --- Standalone score routes ---


@app.route("/scores")
def scores():
    conn = get_connection()
    rows = conn.execute(
        "SELECT s.id, s.score, s.line_score, s.won_tiebreaker, p.name AS player_name, c.date AS cup_date, "
        # Edit/Delete render only where update_score/delete_score accept them (#63).
        "(c.status = 'in_progress' AND c.deleted_at IS NULL) AS editable "
        "FROM scores s "
        "JOIN players p ON s.player_id = p.id "
        "JOIN cups c ON s.cup_id = c.id "
        "ORDER BY c.date DESC, p.name"
    ).fetchall()
    conn.close()
    return render_template("scores.html", scores=rows)


@app.route("/scores", methods=["POST"])
def create_score():
    cup_id = request.form.get("cup_id", "").strip()
    player_id = request.form.get("player_id", "").strip()
    score = request.form.get("score", "").strip()
    won_tiebreaker = request.form.get("won_tiebreaker") == "on"

    if not cup_id or not player_id or not score:
        flash("Cup, player, and score are required.")
        return redirect(url_for("scores"))

    try:
        cup_id = parse_int_field(cup_id)
        player_id = parse_int_field(player_id)
        score = parse_int_field(score)
    except ValueError:
        flash("Cup, player, and score must be valid whole numbers.")
        return redirect(url_for("scores"))
    if score < 0:
        flash(NEGATIVE_SCORE_MSG)
        return redirect(url_for("scores"))

    conn = get_connection()
    try:
        # Guard the target cup's state (issue #40): a standalone score may only
        # be written to a cup that is actively in progress and not soft-deleted.
        # Writing into a completed/cancelled cup corrupts its finalized standings
        # (placements/lines are computed at completion, not on ad-hoc inserts),
        # and a soft-deleted cup should accept nothing. Reject cleanly, not 500.
        cup = conn.execute(
            "SELECT status, deleted_at FROM cups WHERE id = ?", (cup_id,)
        ).fetchone()
        if cup is None or cup["deleted_at"] is not None or cup["status"] != "in_progress":
            flash("Scores can only be added to a cup that is currently in progress.")
            return redirect(url_for("scores"))
        player = conn.execute(
            "SELECT line FROM players WHERE id = ?", (player_id,)
        ).fetchone()
        player_line = player["line"] if player else 0
        # Lineless cups (Switch and MIXED) never carry a handicap. This route
        # used to stamp players.line in unconditionally, which was a live write
        # path around the "mixed cups are lineless" rule: POST /scores on a
        # mixed cup persisted line=5 / line_score=score+5. The completion paths
        # (cup_session_submit, update_cup) route through zero_lines_if_lineless
        # for exactly this reason; the raw score routes must agree.
        if not cup_uses_lines(conn, cup_id):
            player_line = 0
        try:
            line_score_val = checked_line_score(score, player_line)
        except InvalidInput as e:
            flash(str(e))
            return redirect(url_for("scores"))
        # Fold the in-progress guard into the INSERT (issue #52) to close the
        # TOCTOU between the SELECT above and this write: if the cup is
        # completed/cancelled/deleted in that window, EXISTS is false and no
        # row is inserted. The SELECT above stays for the friendly common-path
        # message; this conditional INSERT is the authoritative guard.
        cursor = conn.execute(
            "INSERT INTO scores (cup_id, player_id, score, line, line_score, won_tiebreaker) "
            "SELECT ?, ?, ?, ?, ?, ? "
            "WHERE EXISTS (SELECT 1 FROM cups WHERE id = ? AND deleted_at IS NULL AND status = 'in_progress')",
            (cup_id, player_id, score, player_line, line_score_val, won_tiebreaker or None, cup_id),
        )
        if cursor.rowcount == 0:
            conn.rollback()
            flash("Scores can only be added to a cup that is currently in progress.")
            return redirect(url_for("scores"))
        conn.commit()
    except sqlite3.IntegrityError:
        flash("A score for that player in that cup already exists.")
    finally:
        conn.close()
    return redirect(url_for("scores"))


SCORE_MODIFY_NOT_IN_PROGRESS_MSG = (
    "Scores can only be modified on a cup that is currently in progress."
)

# WHERE fragment for a statement on `scores`: true only while the row's cup is
# live (in progress, not soft-deleted). Lets the score edit/delete writes carry
# their own guard, closing the gap between the friendly check and the write.
_CUP_IN_PROGRESS_SQL = (
    "EXISTS (SELECT 1 FROM cups WHERE cups.id = scores.cup_id "
    "AND cups.deleted_at IS NULL AND cups.status = 'in_progress')"
)


def cup_accepts_score_writes(conn, cup_id):
    """True when the cup is in progress and not soft-deleted (#40, #63)."""
    cup = conn.execute(
        "SELECT status, deleted_at FROM cups WHERE id = ?", (cup_id,)
    ).fetchone()
    return cup is not None and cup["deleted_at"] is None and cup["status"] == "in_progress"


@app.route("/scores/<int:score_id>/edit")
def edit_score(score_id):
    conn = get_connection()
    score = conn.execute(
        "SELECT id, cup_id, player_id, score, won_tiebreaker FROM scores WHERE id = ?",
        (score_id,),
    ).fetchone()
    conn.close()
    if score is None:
        abort(404)
    return render_template("score_edit.html", score=score)


@app.route("/scores/<int:score_id>/edit", methods=["POST"])
def update_score(score_id):
    conn = get_connection()
    existing = conn.execute(
        "SELECT id, cup_id, player_id FROM scores WHERE id = ?", (score_id,)
    ).fetchone()
    if existing is None:
        conn.close()
        abort(404)

    score_val = request.form.get("score", "").strip()
    won_tiebreaker = request.form.get("won_tiebreaker") == "on"

    if not score_val:
        conn.close()
        flash("Score cannot be empty.")
        return redirect(url_for("edit_score", score_id=score_id))

    try:
        score_int = parse_int_field(score_val)
    except ValueError:
        conn.close()
        flash("Score must be a valid whole number.")
        return redirect(url_for("edit_score", score_id=score_id))
    if score_int < 0:
        conn.close()
        flash(NEGATIVE_SCORE_MSG)
        return redirect(url_for("edit_score", score_id=score_id))

    try:
        # Same cup-state guard as create_score (issues #40, #63): placements and
        # line adjustments are computed at completion, so rewriting a score on a
        # completed/cancelled/deleted cup silently corrupts its standings (and
        # clears won_tiebreaker). Only the live cup's scores are editable here;
        # a finished cup is edited through /cups/<id>/edit.
        if not cup_accepts_score_writes(conn, existing["cup_id"]):
            flash(SCORE_MODIFY_NOT_IN_PROGRESS_MSG)
            return redirect(url_for("scores"))
        player = conn.execute(
            "SELECT line FROM players WHERE id = ?", (existing["player_id"],)
        ).fetchone()
        player_line = player["line"] if player else 0
        # Same lineless gate as create_score: editing a score on a Switch or
        # MIXED cup must not re-stamp players.line onto the row.
        if not cup_uses_lines(conn, existing["cup_id"]):
            player_line = 0
        try:
            line_score_val = checked_line_score(score_int, player_line)
        except InvalidInput as e:
            flash(str(e))
            return redirect(url_for("edit_score", score_id=score_id))
        # Editing the TOTAL here drops any mixed-cup block breakdown: this form
        # only knows the total, so keeping the old halves would leave
        # block1 + block2 != score — a breakdown that lies about the number
        # beside it is worse than no breakdown.
        # The guard is repeated inside the write (as in create_score, #52) so a
        # cup completed between the check above and this UPDATE is untouched.
        cursor = conn.execute(
            "UPDATE scores SET score = ?, line = ?, line_score = ?, won_tiebreaker = ?, "
            "block1_score = NULL, block2_score = NULL WHERE id = ? AND " + _CUP_IN_PROGRESS_SQL,
            (score_int, player_line, line_score_val, won_tiebreaker or None, score_id),
        )
        if cursor.rowcount == 0:
            conn.rollback()
            flash(SCORE_MODIFY_NOT_IN_PROGRESS_MSG)
            return redirect(url_for("scores"))
        conn.commit()
    finally:
        conn.close()
    return redirect(url_for("scores"))


@app.route("/scores/<int:score_id>/delete", methods=["POST"])
def delete_score(score_id):
    conn = get_connection()
    try:
        existing = conn.execute(
            "SELECT cup_id FROM scores WHERE id = ?", (score_id,)
        ).fetchone()
        if existing is None:
            return redirect(url_for("scores"))
        # Same guard as update_score (#63): deleting a finalized score drops a
        # completed cup below its player count while it stays 'completed'.
        if not cup_accepts_score_writes(conn, existing["cup_id"]):
            flash(SCORE_MODIFY_NOT_IN_PROGRESS_MSG)
            return redirect(url_for("scores"))
        cursor = conn.execute(
            "DELETE FROM scores WHERE id = ? AND " + _CUP_IN_PROGRESS_SQL, (score_id,)
        )
        if cursor.rowcount == 0:
            conn.rollback()
            flash(SCORE_MODIFY_NOT_IN_PROGRESS_MSG)
            return redirect(url_for("scores"))
        conn.commit()
    finally:
        conn.close()
    return redirect(url_for("scores"))


# --- Cup Session routes ---

MAX_RACES = 4
MAX_HALF_VETOES = 3
MAX_VOTOES = 4
# "Use it or lose it": a one-time check applied when entering this race. A player
# who still holds ALL their half-vetoes at this point forfeits one.
STALE_VETO_CHECK_RACE = 3
# Minimum roster size for an in-progress cup. Mirrors cup creation, which requires
# "at least one player" (cup_session_create rejects an empty player_ids[]), so a
# mid-cup removal must never drop the roster below this — a cup can never be
# emptied of players.
MIN_ROSTER_SIZE = 1

# --- Mixed-edition cups ("2 Wii + 2 Switch") ---------------------------------
#
# A mixed cup plays in BLOCKS, never alternating: races 1..RACES_PER_BLOCK on
# the console the coin flip picked at cup creation (cups.first_edition), then
# the remaining races on the other one. Exactly one console swap per cup.
#
# The per-race edition is DERIVED, never stored per race. `races` rows are only
# INSERTed as races are played, so a races.game_edition column could never
# answer "which console is the NEXT race on?" — and the wheel has to be drawn
# before that row exists. Deriving from (game_edition, first_edition) makes
# edition_for_race total over race numbers 1..MAX_RACES and makes the 2-2 split
# structurally unbreakable: there is no writable state that could hold a 3-1.
RACES_PER_BLOCK = MAX_RACES // 2


_REQUIRED = object()


def row_value(row, key, default=_REQUIRED):
    """Read a column from a sqlite3.Row, LOUDLY by default.

    sqlite3.Row raises IndexError for an absent column, and cup rows are fetched
    by a dozen routes with differing column lists — so this used to swallow that
    and return None. That was the wrong trade: a route that forgot to SELECT
    `first_edition` would hand None to edition_for_race, which falls back to
    DEFAULT_EDITION, and a **Switch-first mixed cup would silently render and
    validate as Wii-first** with no error anywhere. Reachable today via the
    globally-registered `cup_edition_label` Jinja filter on a short-SELECT row.

    So: omitting `default` means the column is REQUIRED and a missing one raises.
    Pass an explicit `default` only where absence is genuinely expected. The
    documented contract stands — every route that SELECTs a cup row for edition
    purposes must include `first_edition`; this makes violating it a loud 500
    rather than quiet data corruption.
    """
    if row is not None:
        try:
            return row[key]
        except (IndexError, KeyError):
            pass
    if default is _REQUIRED:
        raise KeyError(
            f"row is missing required column {key!r} — add it to this route's "
            f"SELECT (pass an explicit default if absence is expected)"
        )
    return default


def flip_first_console():
    """Coin-flip the console a mixed cup starts on. Called EXACTLY once, at cup
    creation; the result is persisted in cups.first_edition and never re-rolled
    (a refresh must not change which console goes first). Wrapped in its own
    named function so tests can monkeypatch it deterministically instead of
    stubbing random.choice globally."""
    return random.choice(BASE_EDITIONS)


def edition_for_race(cup_edition, first_edition, race_number):
    """Which console race `race_number` is played on.

    Pure cups: always the cup's own edition. Mixed cups: `first_edition` for
    races 1..RACES_PER_BLOCK, the other console after that. A hand-edited
    'mixed' row with a NULL/garbage first_edition falls back deterministically
    to DEFAULT_EDITION — never re-flips, never 500s.
    """
    if cup_edition != MIXED_EDITION:
        return cup_edition
    first = first_edition if first_edition in BASE_EDITIONS else DEFAULT_EDITION
    return first if race_number <= RACES_PER_BLOCK else other_edition(first)


def race_edition(cup, race_number):
    """edition_for_race for a cup ROW (needs game_edition; first_edition optional)."""
    return edition_for_race(
        cup["game_edition"], row_value(cup, "first_edition"), race_number
    )


def block_edition(cup, block):
    """Which console BLOCK `block` (1 or 2) of a mixed cup is played on.

    A block is RACES_PER_BLOCK consecutive races, so block N starts at race
    (N-1)*RACES_PER_BLOCK + 1 — and its console is simply that race's console.
    Everything block-shaped (photos, per-block scores) is tagged by this
    ORDINAL rather than by an edition string, so there is exactly ONE source of
    truth for "which console" (cups.first_edition) and no stored edition that
    could disagree with the coin flip. On a pure cup this returns the cup's own
    edition for either block, which is harmless — callers gate on mixed.
    """
    return race_edition(cup, (block - 1) * RACES_PER_BLOCK + 1)


def courses_for_race(cup, race_number):
    """The track list a given race of this cup may draw from / record."""
    return courses_for(race_edition(cup, race_number))


def race_editions_map(cup):
    """{race_number: edition} for every race of the cup, e.g.
    {1: 'wii', 2: 'wii', 3: 'mk8dx', 4: 'mk8dx'}. Used for per-race console
    badges in the templates."""
    return {n: race_edition(cup, n) for n in range(1, MAX_RACES + 1)}


def played_maps_for_edition(cup, races, edition):
    """Maps already played ON THIS CONSOLE.

    Seven course names exist in BOTH track lists (Rainbow Road, Bowser's Castle,
    Mario Circuit, DS Peach Gardens, GCN DK Mountain, GCN Waluigi Stadium,
    SNES Mario Circuit 3). Excluding played maps cup-wide would mean playing Wii
    Rainbow Road in race 1 silently removed the (different) MK8DX Rainbow Road
    from the Switch half's pool — and greyed the wrong wheel slice. Filtering per
    console keeps each half's pool correct. `races` rows need race_number + map.
    """
    return [
        r["map"] for r in races if race_edition(cup, r["race_number"]) == edition
    ]


def is_mixed_cup(cup):
    return cup["game_edition"] == MIXED_EDITION


def increment_voto(conn, cup_id):
    """Atomically bump a cup's shared voto counter if it's below the cap.

    The cap check lives INSIDE the UPDATE's WHERE clause (issue #36), so a
    read-check-write race can't push the counter past MAX_VOTOES: concurrent
    callers serialize on the write, and only the ones that still see
    voto_count < cap actually increment. Returns the new count, or None if the
    increment was rejected (cup not in progress, or already at the cap). Does
    not commit — the caller owns the transaction.
    """
    result = conn.execute(
        "UPDATE cups SET voto_count = voto_count + 1 "
        "WHERE id = ? AND status = 'in_progress' AND voto_count < ?",
        (cup_id, MAX_VOTOES),
    )
    if result.rowcount == 0:
        return None
    return conn.execute(
        "SELECT voto_count FROM cups WHERE id = ?", (cup_id,)
    ).fetchone()["voto_count"]


def increment_half_veto(conn, cup_id, player_id):
    """Atomically bump a player's half-veto counter if it's below the cap.

    Same atomic cap guard as increment_voto (issue #36): the cap check is in the
    UPDATE's WHERE clause so concurrent increments can't exceed MAX_HALF_VETOES.
    Returns the new count, or None if rejected (player not in this cup, or
    already at the cap). Does not commit — the caller owns the transaction.
    """
    result = conn.execute(
        "UPDATE cup_players SET half_veto_count = half_veto_count + 1 "
        "WHERE cup_id = ? AND player_id = ? AND half_veto_count < ?",
        (cup_id, player_id, MAX_HALF_VETOES),
    )
    if result.rowcount == 0:
        return None
    return conn.execute(
        "SELECT half_veto_count FROM cup_players WHERE cup_id = ? AND player_id = ?",
        (cup_id, player_id),
    ).fetchone()["half_veto_count"]


def apply_stale_veto_forfeit(conn, cup_id):
    """One-time half-veto forfeit when entering race STALE_VETO_CHECK_RACE.

    Each player still holding all their half-vetoes (half_veto_count == 0, i.e.
    used none in the earlier races) forfeits one. Players who have used at least
    one are untouched, and votoes are never affected. Commits and returns the
    names of players who forfeited (for a flash message), or []. Idempotent: a
    player already at count >= 1 is skipped, so re-running never forfeits twice.
    """
    rows = conn.execute(
        "SELECT p.name FROM cup_players cp JOIN players p ON cp.player_id = p.id "
        "WHERE cp.cup_id = ? AND cp.half_veto_count = 0 ORDER BY p.name",
        (cup_id,),
    ).fetchall()
    if not rows:
        return []
    conn.execute(
        "UPDATE cup_players SET half_veto_count = half_veto_count + 1 "
        "WHERE cup_id = ? AND half_veto_count = 0",
        (cup_id,),
    )
    conn.commit()
    return [r["name"] for r in rows]


def json_object_body():
    """Parse the request body as a JSON object, for the fetch() endpoints.

    Returns (data, None), or (None, error_response) for anything that isn't a
    JSON object: a wrong content type, malformed JSON, a valid non-object body
    such as "x", 5 or [1] (#128), or a body nested deeply enough that the
    stdlib parser raises RecursionError, which get_json(silent=True) does not
    catch (#88). Every case is a clean 400 with a JSON error, never a 500.
    """
    try:
        data = request.get_json(silent=True)
    except RecursionError:
        data = None
    if not isinstance(data, dict):
        return None, (jsonify({"error": "JSON body required"}), 400)
    return data, None


@app.route("/cup-session/new")
def cup_session_new():
    in_progress = get_in_progress_cup()
    if in_progress:
        return redirect(url_for("cup_session_race", cup_id=in_progress["id"]))
    conn = get_connection()
    default_players = default_roster_players(conn)
    all_players = conn.execute(
        "SELECT id, name, line, has_line FROM players ORDER BY name"
    ).fetchall()
    conn.close()
    return render_template(
        "cup_session_new.html",
        players=default_players,
        all_players=all_players,
        editions=EDITION_LABELS,
        default_edition=DEFAULT_EDITION,
    )


@app.route("/cup-session/new", methods=["POST"])
def cup_session_create():
    in_progress = get_in_progress_cup()
    if in_progress:
        flash("A cup is already in progress.")
        return redirect(url_for("cup_session_race", cup_id=in_progress["id"]))

    player_ids = request.form.getlist("player_ids[]")
    if not player_ids:
        flash("Select at least one player.")
        return redirect(url_for("cup_session_new"))

    # Validate player ids BEFORE opening a write transaction. Doing the int()
    # parse inside the transaction (after the cup INSERT) meant a bad id threw
    # mid-transaction and leaked an open, uncommitted connection -> later writes
    # on the worker hit "database is locked".
    try:
        player_id_ints = [parse_int_field(pid) for pid in player_ids]
    except ValueError:
        flash("Invalid player selection.")
        return redirect(url_for("cup_session_new"))

    edition = request.form.get("game_edition", DEFAULT_EDITION)
    if edition not in VALID_CUP_EDITIONS:
        edition = DEFAULT_EDITION

    # Mixed cups: flip for the starting console ONCE, here, server-side. The
    # result is persisted and is the only source of truth for race order — a
    # refresh, a re-POST, or a stale page can never re-roll it. Pure cups store
    # NULL.
    first_edition = flip_first_console() if edition == MIXED_EDITION else None

    # Use second precision (not :00) so two sessions started in the same minute
    # don't collide on the cups.date UNIQUE constraint (issue #32).
    date_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    conn = get_connection()
    try:
        # Atomic guard against a concurrent double-start (issue #55). The early
        # get_in_progress_cup() check above handles the friendly common path,
        # but two requests can both pass it before either inserts. This
        # conditional INSERT only creates the cup if no in-progress cup exists,
        # so at most one wins the race; the loser sees rowcount == 0.
        cursor = conn.execute(
            "INSERT INTO cups (date, status, game_edition, first_edition) "
            "SELECT ?, 'in_progress', ?, ? "
            "WHERE NOT EXISTS (SELECT 1 FROM cups WHERE status = 'in_progress' AND deleted_at IS NULL)",
            (date_utc, edition, first_edition),
        )
        if cursor.rowcount == 0:
            # Lost the race: another request started a cup in the gap. Redirect
            # to the existing in-progress cup rather than creating a second one.
            existing = conn.execute(
                "SELECT id FROM cups WHERE status = 'in_progress' AND deleted_at IS NULL "
                "ORDER BY id DESC LIMIT 1"
            ).fetchone()
            conn.rollback()
            flash("A cup is already in progress.")
            if existing:
                return redirect(url_for("cup_session_race", cup_id=existing["id"]))
            return redirect(url_for("cup_session_new"))
        cup_id = cursor.lastrowid
        for pid in player_id_ints:
            conn.execute(
                "INSERT INTO cup_players (cup_id, player_id) VALUES (?, ?)",
                (cup_id, pid),
            )
        conn.commit()
    except sqlite3.IntegrityError:
        flash("Could not create cup session.")
        return redirect(url_for("cup_session_new"))
    finally:
        conn.close()
    # Bets get their own step before the first race: a reminder, not a gate.
    # The race page never redirects here, so skipping it is just a link.
    return redirect(url_for("cup_session_bets", cup_id=cup_id))


@app.route("/cup-session/<int:cup_id>/bets")
def cup_session_bets(cup_id):
    """The "Any bets?" step between Start Cup and the wheel. Also reached from
    the race page's Edit link to change the bets mid-cup."""
    conn = get_connection()
    cup = conn.execute(
        "SELECT id, bets FROM cups "
        "WHERE id = ? AND status = 'in_progress' AND deleted_at IS NULL",
        (cup_id,),
    ).fetchone()
    conn.close()
    if cup is None:
        abort(404)
    return render_template("cup_session_bets.html", cup=cup)


@app.route("/cup-session/<int:cup_id>/bets", methods=["POST"])
def cup_session_save_bets(cup_id):
    """Save a live cup's bets (stripped; blank clears them to NULL). The
    in-progress guard is in the UPDATE itself, so a completed, cancelled,
    deleted or nonexistent cup is a friendly reject that writes nothing."""
    bets = request.form.get("bets", "").strip() or None
    conn = get_connection()
    try:
        result = conn.execute(
            "UPDATE cups SET bets = ? "
            "WHERE id = ? AND status = 'in_progress' AND deleted_at IS NULL",
            (bets, cup_id),
        )
        if result.rowcount == 0:
            conn.rollback()
            flash("Bets can only be changed here while a cup is in progress.")
            return redirect(url_for("cups"))
        conn.commit()
    finally:
        conn.close()
    return redirect(url_for("cup_session_race", cup_id=cup_id))


def _get_cup_session(cup_id):
    """Fetch a cup session with its players, races, and veto state. Returns None if not found."""
    conn = get_connection()
    cup = conn.execute(
        "SELECT id, date, notes, bets, status, voto_count, game_edition, first_edition "
        "FROM cups WHERE id = ? AND status = 'in_progress' AND deleted_at IS NULL",
        (cup_id,),
    ).fetchone()
    if cup is None:
        conn.close()
        return None

    players = conn.execute(
        "SELECT cp.player_id, cp.half_veto_count, p.name, p.line, p.has_line "
        "FROM cup_players cp JOIN players p ON cp.player_id = p.id "
        "WHERE cp.cup_id = ? ORDER BY p.name",
        (cup_id,),
    ).fetchall()

    races = conn.execute(
        "SELECT race_number, map FROM races WHERE cup_id = ? ORDER BY race_number",
        (cup_id,),
    ).fetchall()

    # Players NOT already in this cup — candidates for the mid-cup "add player"
    # control. A player can only be added once (UNIQUE(cup_id, player_id)).
    available_players = conn.execute(
        "SELECT id, name FROM players "
        "WHERE id NOT IN (SELECT player_id FROM cup_players WHERE cup_id = ?) "
        "ORDER BY name",
        (cup_id,),
    ).fetchall()

    # Which console blocks already have a results photo (mixed cups only) —
    # drives the "Saved ✓ — replace" state on the swap capture control.
    block_photos = photo_blocks_for_cup(conn, cup_id)

    conn.close()
    return {
        "cup": cup,
        "players": players,
        "races": races,
        "available_players": available_players,
        "block_photos": block_photos,
    }


@app.route("/cup-session/<int:cup_id>")
def cup_session_race(cup_id):
    session = _get_cup_session(cup_id)
    if session is None:
        abort(404)
    cup = session["cup"]
    races = session["races"]
    current_race = len(races) + 1
    # Clamp for track-list lookups: once all races are played current_race is
    # MAX_RACES + 1, which has no console. The wheel isn't rendered then, but the
    # lookups still run.
    cur = min(current_race, MAX_RACES)
    cur_edition = race_edition(cup, cur)
    mixed = is_mixed_cup(cup)
    first_edition = race_edition(cup, 1)
    swap_edition = race_edition(cup, RACES_PER_BLOCK + 1)
    return render_template(
        "cup_session_race.html",
        cup=cup,
        players=session["players"],
        available_players=session["available_players"],
        races=races,
        # Per-console played maps: a name shared by both track lists (e.g.
        # Rainbow Road) stays available in the other half and only greys out the
        # slice on the console it was actually played on.
        played_maps=played_maps_for_edition(cup, races, cur_edition),
        current_race=current_race,
        max_races=MAX_RACES,
        max_half_vetoes=MAX_HALF_VETOES,
        max_votoes=MAX_VOTOES,
        min_roster_size=MIN_ROSTER_SIZE,
        all_courses=courses_for(cur_edition),
        race_editions=race_editions_map(cup),
        race_edition=cur_edition,
        race_edition_label=edition_label(cur_edition),
        cup_edition_label=edition_order_label(
            cup["game_edition"], row_value(cup, "first_edition")
        ),
        is_mixed=mixed,
        # Console coin-flip reveal: only before race 1 of a mixed cup. The
        # outcome is already persisted, so the modal is pure theater.
        show_console_flip=mixed and not races,
        first_edition_label=edition_label(first_edition),
        # Entering race RACES_PER_BLOCK + 1 = the console swap. Remind them to
        # photograph the standings BEFORE switching — the second console starts
        # scoring from zero.
        show_swap_reminder=mixed and len(races) == RACES_PER_BLOCK,
        next_console_label=edition_label(swap_edition),
        races_per_block=RACES_PER_BLOCK,
        # Capture the FIRST console's results screen while it's still on screen.
        # Offered on the last race of block 1 (before "Next Race" is pressed —
        # the results are up right then) and still on the race-3 page, where the
        # swap reminder fires. It is always optional: skipping it just means
        # that half gets typed in at completion.
        show_block_photo_button=mixed
        and current_race in (RACES_PER_BLOCK, RACES_PER_BLOCK + 1),
        finishing_console_label=edition_label(race_edition(cup, RACES_PER_BLOCK)),
        block1_photo_saved=bool(session["block_photos"].get(1)),
    )


@app.route("/cup-session/<int:cup_id>/spin", methods=["POST"])
def cup_session_spin(cup_id):
    conn = get_connection()
    cup = conn.execute(
        "SELECT id, status, game_edition, first_edition FROM cups "
        "WHERE id = ? AND status = 'in_progress' AND deleted_at IS NULL",
        (cup_id,),
    ).fetchone()
    if cup is None:
        conn.close()
        return jsonify({"error": "Cup not found or not in progress"}), 404

    # race_number is needed per row to resolve which console each played map
    # belongs to on a mixed cup.
    races = conn.execute(
        "SELECT race_number, map FROM races WHERE cup_id = ?", (cup_id,)
    ).fetchall()
    conn.close()

    if len(races) >= MAX_RACES:
        return jsonify({"error": "All races completed"}), 400

    # The pool comes from the console THIS race is played on, and excludes only
    # the maps already played on that same console.
    edition = race_edition(cup, len(races) + 1)
    courses = courses_for(edition)
    played_maps = set(played_maps_for_edition(cup, races, edition))
    valid = [c for c in courses if c not in played_maps]
    if not valid:
        return jsonify({"error": "No valid maps remaining"}), 400

    chosen = random.choice(valid)
    # "edition" lets a stale page (one loaded before the console swapped) notice
    # the result belongs to a different track list and reload instead of
    # rendering an index into the wrong wheel.
    return jsonify(
        {"map": chosen, "index": courses.index(chosen), "edition": edition}
    )


@app.route("/cup-session/<int:cup_id>/half-veto", methods=["POST"])
def cup_session_half_veto(cup_id):
    data, error = json_object_body()
    if error:
        return error
    player_id = data.get("player_id")

    conn = get_connection()
    try:
        cup = conn.execute(
            "SELECT id FROM cups WHERE id = ? AND status = 'in_progress' AND deleted_at IS NULL",
            (cup_id,),
        ).fetchone()
        if cup is None:
            return jsonify({"error": "Cup not found"}), 404

        if player_id is not None:
            # Only a scalar can be bound as a SQL parameter; a JSON list/dict
            # would raise sqlite3.InterfaceError. An out-of-range or non-numeric
            # int/str would raise OverflowError/ValueError at bind time — so
            # validate TYPE (reject bool/non-scalar) and RANGE (parse_int_field)
            # up front and turn either failure into a clean 400.
            if isinstance(player_id, bool) or not isinstance(player_id, (int, str)):
                return jsonify({"error": "Invalid player_id"}), 400
            try:
                player_id = parse_int_field(player_id)
            except ValueError:
                return jsonify({"error": "Invalid player_id"}), 400
            cp = conn.execute(
                "SELECT half_veto_count FROM cup_players WHERE cup_id = ? AND player_id = ?",
                (cup_id, player_id),
            ).fetchone()
            if cp is None:
                return jsonify({"error": "Player not in this cup"}), 400
            # Atomic cap-guarded increment (issue #36): returns None if already
            # at the cap (or lost a concurrent race), so the counter can never
            # exceed MAX_HALF_VETOES.
            new_count = increment_half_veto(conn, cup_id, player_id)
            if new_count is None:
                return jsonify({"error": "No half vetoes remaining"}), 400
            conn.commit()
            remaining = MAX_HALF_VETOES - new_count
        else:
            remaining = None
    finally:
        conn.close()

    success = random.choice([True, False])
    return jsonify({"success": success, "remaining": remaining})


@app.route("/cup-session/<int:cup_id>/voto", methods=["POST"])
def cup_session_voto(cup_id):
    conn = get_connection()
    cup = conn.execute(
        "SELECT id FROM cups WHERE id = ? AND status = 'in_progress' AND deleted_at IS NULL",
        (cup_id,),
    ).fetchone()
    if cup is None:
        conn.close()
        return jsonify({"error": "Cup not found"}), 404

    # Atomic cap-guarded increment (issue #36): the cap check is inside the
    # UPDATE, so concurrent votoes can never push voto_count past MAX_VOTOES.
    new_count = increment_voto(conn, cup_id)
    if new_count is None:
        conn.close()
        return jsonify({"error": "No votoes remaining"}), 400
    conn.commit()
    remaining = MAX_VOTOES - new_count
    conn.close()
    return jsonify({"remaining": remaining})


@app.route("/cup-session/<int:cup_id>/next-race", methods=["POST"])
def cup_session_next_race(cup_id):
    data, error = json_object_body()
    if error:
        return error
    map_name = data.get("map")
    # Must be a non-empty string: a non-scalar (list/dict) would raise
    # sqlite3.InterfaceError when bound as a parameter.
    if not isinstance(map_name, str) or not map_name.strip():
        return jsonify({"error": "Map name required"}), 400

    conn = get_connection()
    cup = conn.execute(
        "SELECT id, game_edition, first_edition FROM cups "
        "WHERE id = ? AND status = 'in_progress' AND deleted_at IS NULL",
        (cup_id,),
    ).fetchone()
    if cup is None:
        conn.close()
        return jsonify({"error": "Cup not found"}), 404

    # Order matters: the race NUMBER decides which console this race is on for a
    # mixed cup, so the count/cap check must run BEFORE the course check (it used
    # to be the other way round, when every race shared one track list).
    races = conn.execute(
        "SELECT race_number, map FROM races WHERE cup_id = ?", (cup_id,)
    ).fetchall()
    race_count = len(races)

    if race_count >= MAX_RACES:
        conn.close()
        return jsonify({"error": "All races completed"}), 400

    race_number = race_count + 1

    # Validate the course against THIS RACE's edition (issue #41). Without this
    # an arbitrary or off-edition course name gets persisted into races/history,
    # polluting stats. On a mixed cup this is also what stops a crafted POST
    # recording a Wii course on a Switch race (or vice versa).
    if map_name not in courses_for_race(cup, race_number):
        conn.close()
        return jsonify({"error": "Invalid course for this edition"}), 400

    # No repeats within a cup, per console (#97): the same filter the wheel
    # applies in cup_session_spin, so a double-click or a crafted POST can't
    # record a course the wheel would never offer.
    if map_name in played_maps_for_edition(cup, races, race_edition(cup, race_number)):
        conn.close()
        return jsonify({"error": "That course was already played in this cup"}), 400

    try:
        conn.execute(
            "INSERT INTO races (cup_id, race_number, map) VALUES (?, ?, ?)",
            (cup_id, race_number, map_name),
        )
        conn.commit()
    except sqlite3.IntegrityError:
        conn.close()
        return jsonify({"error": "Race already recorded"}), 400

    # Recording race N-1 means the player is now entering race N. When that's the
    # stale-veto check race, forfeit a half-veto from anyone who's hoarded them
    # all. The flash renders on the page reload the client does after this call.
    # try/finally so an unexpected error here can't leak the connection.
    try:
        if race_number == STALE_VETO_CHECK_RACE - 1:
            forfeited = apply_stale_veto_forfeit(conn, cup_id)
            if forfeited:
                flash(
                    "Stale veto forfeit — "
                    + ", ".join(forfeited)
                    + f" hadn't used a half-veto by race {STALE_VETO_CHECK_RACE} and lost one.",
                    "info",
                )
    finally:
        conn.close()
    complete = race_number >= MAX_RACES
    return jsonify({"race_number": race_number, "complete": complete})


@app.route("/cup-session/<int:cup_id>/complete")
def cup_session_complete(cup_id):
    conn = get_connection()
    cup = conn.execute(
        "SELECT id, date, notes, bets, status, voto_count, game_edition, first_edition FROM cups "
        "WHERE id = ? AND deleted_at IS NULL",
        (cup_id,),
    ).fetchone()
    if cup is None or cup["status"] not in ("in_progress", "completed"):
        conn.close()
        abort(404)

    players = conn.execute(
        "SELECT cp.player_id, p.name, p.line, p.has_line "
        "FROM cup_players cp JOIN players p ON cp.player_id = p.id "
        "WHERE cp.cup_id = ? ORDER BY p.name",
        (cup_id,),
    ).fetchall()

    races = conn.execute(
        "SELECT race_number, map FROM races WHERE cup_id = ? ORDER BY race_number",
        (cup_id,),
    ).fetchall()

    # If already completed, load existing scores for display
    existing_scores = {}
    if cup["status"] == "completed":
        score_rows = conn.execute(
            "SELECT player_id, score, line, won_tiebreaker, block1_score, block2_score "
            "FROM scores WHERE cup_id = ?",
            (cup_id,),
        ).fetchall()
        existing_scores = {s["player_id"]: s for s in score_rows}

    # Compute before the connection closes.
    lines_on = cup_uses_lines(conn, cup_id)
    # Which console blocks already have a photo (mixed cups only): the page
    # reads those instead of asking for them again.
    block_photos = photo_blocks_for_cup(conn, cup_id)
    conn.close()

    # One dropdown per PLAYED race, each offering only its own console's track
    # list — a mixed cup's race-3 override must not list Wii courses.
    race_choices = [
        {
            "race_number": r["race_number"],
            "map": r["map"],
            "edition": race_edition(cup, r["race_number"]),
            "edition_label": edition_label(race_edition(cup, r["race_number"])),
            "courses": courses_for_race(cup, r["race_number"]),
        }
        for r in races
    ]
    # The scoreboards to photograph, in played order: one per console on a mixed
    # cup, else a single one with no block number.
    if is_mixed_cup(cup):
        consoles = [
            {
                "block": b,
                "label": edition_label(block_edition(cup, b)),
                "races": f"races {2 * b - 1}–{2 * b}",
                "photoSaved": b in block_photos,
                "photoUrl": url_for("cup_block_photo", cup_id=cup_id, block=b),
            }
            for b in PHOTO_BLOCKS
        ]
    else:
        consoles = [{"block": None, "label": edition_label(cup["game_edition"])}]
    return render_template(
        "cup_session_complete.html",
        cup=cup,
        consoles=consoles,
        players=players,
        races=races,
        race_choices=race_choices,
        cup_edition_label=edition_order_label(
            cup["game_edition"], row_value(cup, "first_edition")
        ),
        is_mixed=is_mixed_cup(cup),
        # Per-block console names IN PLAYED ORDER, so the two score boxes are
        # labelled with the real console rather than "half 1"/"half 2".
        block_labels={b: edition_label(block_edition(cup, b)) for b in PHOTO_BLOCKS},
        photo_blocks=PHOTO_BLOCKS,
        # The page mirrors the server's rejections with the SERVER's sentences,
        # so the two can never drift.
        block_half_missing_msg=BLOCK_HALF_MISSING_MSG,
        missing_scores_msg_prefix=MISSING_SCORES_MSG_PREFIX,
        max_line=MAX_LINE,
        lines_on=lines_on,
        existing_scores=existing_scores,
    )


@app.route("/cup-session/<int:cup_id>/complete", methods=["POST"])
def cup_session_submit(cup_id):
    conn = get_connection()
    cup = conn.execute(
        "SELECT id, status, game_edition, first_edition FROM cups "
        "WHERE id = ? AND status = 'in_progress' AND deleted_at IS NULL",
        (cup_id,),
    ).fetchone()
    if cup is None:
        conn.close()
        abort(404)

    # Update races if edited. Validate each edited map against THAT RACE's
    # edition (issue #41 — second door): the completion form lets you override
    # race maps, and a crafted/stale POST could otherwise persist an arbitrary or
    # off-edition course name straight into history, polluting stats. On a mixed
    # cup the check is per race, so a Wii course can't be smuggled onto a Switch
    # race here either. Only submitted (non-empty) values are checked;
    # unchanged/empty fields are skipped as before.
    for i in range(1, MAX_RACES + 1):
        new_map = request.form.get(f"race_{i}")
        if new_map:
            if new_map not in courses_for_race(cup, i):
                conn.close()
                flash("Invalid course for this edition.")
                return redirect(url_for("cup_session_complete", cup_id=cup_id))
            conn.execute(
                "UPDATE races SET map = ? WHERE cup_id = ? AND race_number = ?",
                (new_map, cup_id, i),
            )

    notes = request.form.get("notes", "").strip() or None
    # A request without a bets key keeps the stored bets; a present field (even
    # blank, which clears them) replaces them. Applied inside the guarded UPDATE.
    bets_sent = "bets" in request.form
    bets = request.form.get("bets", "").strip() or None
    tz_offset = request.form.get("tz_offset", "")

    # Parse date or keep existing. A bad date or offset rejects the submit
    # (#90) rather than being dropped silently.
    date_str = request.form.get("date", "").strip()
    date_utc = None
    if date_str:
        try:
            date_utc = local_date_to_utc(date_str, tz_offset)
        except InvalidInput as e:
            conn.close()
            flash(str(e))
            return redirect(url_for("cup_session_complete", cup_id=cup_id))

    try:
        scores_data = parse_scores_from_form(request.form)
    except InvalidInput as e:
        conn.close()
        flash(str(e))
        return redirect(url_for("cup_session_complete", cup_id=cup_id))
    # Mixed cups: fold the two per-console halves into each row BEFORE anything
    # validates or stores a total, so the tie checks below run against the real
    # cup total. Gated on the cup being mixed so a pure cup's submit is
    # byte-identical to before this feature (clear_blocks_if_not_mixed stays the
    # authoritative guard either way).
    if is_mixed_cup(cup):
        try:
            parse_block_scores_from_form(request.form, scores_data)
        except InvalidInput as e:
            conn.close()
            flash(str(e))
            return redirect(url_for("cup_session_complete", cup_id=cup_id))
    clear_blocks_if_not_mixed(cup, scores_data)

    # Roster freshness guard (mid-cup roster editing). The completion form is
    # rendered from cup_players at page-load, but the roster can now be edited
    # mid-cup. A STALE form — submitted after a player was added/removed since it
    # loaded — would otherwise drive save_scores/apply_line_adjustments off the
    # OLD roster: writing a score + line_change (and shifting a *persistent*
    # players.line) for a player no longer in the cup, or skipping/adding the
    # Wii 3-player handicap because len(scores_data) no longer matches the live
    # roster. parse_scores_from_form's #45 guard only catches unequal
    # player_ids[]/scores[] LENGTHS, not a roster mismatch. Require the submitted
    # player-id set to EXACTLY match the live roster (order- and duplicate-robust);
    # otherwise reject, write nothing, leave the cup in_progress, and re-render
    # the fresh form so the user re-confirms against the current players.
    try:
        submitted_ids = [parse_int_field(pid) for pid in request.form.getlist("player_ids[]")]
    except ValueError:
        conn.close()
        flash("Invalid player selection.")
        return redirect(url_for("cup_session_complete", cup_id=cup_id))
    live_roster = {
        r["player_id"]: r["name"]
        for r in conn.execute(
            "SELECT cp.player_id, p.name FROM cup_players cp "
            "JOIN players p ON cp.player_id = p.id WHERE cp.cup_id = ?",
            (cup_id,),
        ).fetchall()
    }
    if len(submitted_ids) != len(set(submitted_ids)) or set(submitted_ids) != set(live_roster):
        conn.close()
        flash(
            "The player roster changed since this page loaded — here are the "
            "current players. Please re-enter the scores."
        )
        return redirect(url_for("cup_session_complete", cup_id=cup_id))

    # Every rostered player must have a score (issue #73). The live roster is
    # exactly who played — mid-cup editing removes anyone who left — so a blank
    # row is a mistake, not a choice, and parse_scores_from_form SKIPPING it
    # would silently complete the cup without that player. Name the missing
    # players in form order, write nothing, and leave the cup in_progress. (The
    # manual history forms keep their blank-row-means-no-score behaviour.)
    scored_ids = {s["player_id"] for s in scores_data}
    missing = [live_roster[pid] for pid in submitted_ids if pid not in scored_ids]
    if missing:
        conn.close()
        flash(missing_scores_message(missing))
        return redirect(url_for("cup_session_complete", cup_id=cup_id))

    # Switch (mk8dx) cups are lineless — drop any submitted line before it can
    # reach validation or storage.
    zero_lines_if_lineless(conn, cup_id, scores_data)
    zero_lines_for_lineless_players(conn, scores_data)
    for s in scores_data:
        s["line_score"] = s["score"] + s["line"]
    lines_by_id = {s["player_id"]: s["line"] for s in scores_data}
    error = validate_scores(scores_data, lines_by_id)
    if error:
        flash(error)
        conn.close()
        return redirect(url_for("cup_session_complete", cup_id=cup_id))

    # A malformed photo rejects the whole submit (flash + redirect) so the
    # attached photo is never silently dropped. Saving the photo does NOT
    # depend on extraction — fully manual scores with a photo work the same.
    #
    # A MIXED cup's form carries no photo payload at all (each console block
    # POSTs its own photo to /cups/<id>/photo/<block>), so anything arriving in
    # photo_data here is a crafted request. Ignore it rather than store it: a
    # blockless row on a mixed cup is invisible behind the per-block thumbnails
    # AND unprunable (the per-block prune compares `block = ?`, which never
    # matches NULL), so it would ride every backup forever.
    if is_mixed_cup(cup):
        photo = None
    else:
        try:
            photo = parse_photo_from_form(request.form)
        except InvalidInput as e:
            conn.close()
            flash(str(e))
            return redirect(url_for("cup_session_complete", cup_id=cup_id))

    try:
        # Complete atomically (issue #39). The status transition is guarded by
        # `WHERE status = 'in_progress'` so that under two concurrent submits
        # only ONE wins — the loser's UPDATE affects 0 rows. Scores and (the
        # non-idempotent) line adjustments are applied ONLY if we won, so lines
        # can never be shifted twice and line_changes can't be duplicated.
        if date_utc:
            result = conn.execute(
                "UPDATE cups SET notes = ?, bets = CASE WHEN ? THEN ? ELSE bets END, "
                "date = ?, status = 'completed' "
                "WHERE id = ? AND status = 'in_progress' AND deleted_at IS NULL",
                (notes, bets_sent, bets, date_utc, cup_id),
            )
        else:
            result = conn.execute(
                "UPDATE cups SET notes = ?, bets = CASE WHEN ? THEN ? ELSE bets END, "
                "status = 'completed' "
                "WHERE id = ? AND status = 'in_progress' AND deleted_at IS NULL",
                (notes, bets_sent, bets, cup_id),
            )
        if result.rowcount == 0:
            # Lost the race: another request completed/cancelled this cup after
            # our initial status check but before this write. Apply nothing.
            conn.rollback()
            conn.close()
            abort(409)
        save_scores(conn, cup_id, scores_data)
        changes = apply_line_adjustments(conn, cup_id, scores_data)
        record_photo_matches(
            conn, cup, parse_photo_matches(request.form), set(live_roster)
        )
        if photo:
            save_cup_photo(conn, cup_id, photo)
        conn.commit()
        if photo:
            # Confirm the photo made it — the attach is async client-side, so
            # an explicit "photo saved" closes the loop on silent drops.
            flash("Cup recorded — photo saved.", "success")
        if changes:
            player_names = {
                r["id"]: r["name"]
                for r in conn.execute("SELECT id, name FROM players").fetchall()
            }
            parts = []
            for c in changes:
                if c["line_before"] != c["line_after"]:
                    name = player_names[c["player_id"]]
                    parts.append(
                        f"{name}: {format_line(c['line_before'])} → {format_line(c['line_after'])}"
                    )
            if parts:
                flash("Lines adjusted: " + ", ".join(parts), "info")
    except sqlite3.IntegrityError:
        flash("Could not save cup.")
    finally:
        conn.close()
    return redirect(url_for("cups"))


@app.route("/cup-session/<int:cup_id>/cancel", methods=["POST"])
def cup_session_cancel(cup_id):
    conn = get_connection()
    try:
        cursor = conn.execute(
            "UPDATE cups SET status = 'cancelled' WHERE id = ? AND status = 'in_progress'",
            (cup_id,),
        )
        if cursor.rowcount == 1:
            # Only completed cups and the live cup carry scores (#129). A
            # standalone POST /scores on the live cup would otherwise outlive
            # the cancel (and block deleting that player). Same transaction as
            # the status change, and only when this request made it.
            conn.execute("DELETE FROM scores WHERE cup_id = ?", (cup_id,))
        conn.commit()
    finally:
        conn.close()
    return redirect(url_for("index"))


# --- Mid-cup roster editing (add / remove a player on an in-progress cup) ---
#
# The roster is otherwise fixed at cup creation. These two routes let the user
# adjust it while a cup is in progress. The session flow writes no scores mid-cup
# (it only writes them at completion), so there is nothing to reconcile here —
# only the cup_players join table changes. Both guards mirror create_score / PR #58:
# the cup must be status='in_progress' AND deleted_at IS NULL, verified inside
# the write itself so a completed/cancelled/deleted/nonexistent cup is rejected
# with a friendly flash (never a 500). The <int:cup_id> path uses the bounded
# converter, so an oversized cup_id 404s before we run.


@app.route("/cup-session/<int:cup_id>/players/add", methods=["POST"])
def cup_session_add_player(cup_id):
    """Add an existing player to an in-progress cup.

    New players start with half_veto_count=0. UNIQUE(cup_id, player_id) makes a
    duplicate add a friendly no-op, not a 500. A player added AFTER the race-3
    stale-veto-forfeit check is intentionally NOT retroactively forfeited: the
    forfeit fires once, in cup_session_next_race when entering race 3, over the
    roster present at that moment. A late-add keeps half_veto_count=0 (all vetoes
    intact) — it simply wasn't subject to that one-time event.
    """
    try:
        player_id = parse_int_field(request.form.get("player_id", "").strip())
    except ValueError:
        flash("Invalid player selection.")
        return redirect(url_for("cup_session_race", cup_id=cup_id))

    conn = get_connection()
    try:
        # Friendly common-path checks (nice messages); the conditional INSERT
        # below is the authoritative, race-safe guard.
        cup = conn.execute(
            "SELECT status, deleted_at FROM cups WHERE id = ?", (cup_id,)
        ).fetchone()
        if cup is None or cup["deleted_at"] is not None or cup["status"] != "in_progress":
            flash("Players can only be edited while a cup is in progress.")
            return redirect(url_for("cups"))
        player = conn.execute(
            "SELECT id, name FROM players WHERE id = ?", (player_id,)
        ).fetchone()
        if player is None:
            flash("That player doesn't exist.")
            return redirect(url_for("cup_session_race", cup_id=cup_id))
        # Fold the in-progress guard into the INSERT to close the TOCTOU between
        # the SELECT above and this write (mirrors create_score, issue #52): if
        # the cup is completed/cancelled/deleted in that window, EXISTS is false
        # and no row is inserted. UNIQUE(cup_id, player_id) blocks a duplicate.
        cursor = conn.execute(
            "INSERT INTO cup_players (cup_id, player_id, half_veto_count) "
            "SELECT ?, ?, 0 "
            "WHERE EXISTS (SELECT 1 FROM cups WHERE id = ? AND deleted_at IS NULL AND status = 'in_progress')",
            (cup_id, player_id, cup_id),
        )
        if cursor.rowcount == 0:
            conn.rollback()
            flash("Players can only be edited while a cup is in progress.")
            return redirect(url_for("cups"))
        conn.commit()
        flash(f"Added {player['name']} to the cup.", "success")
    except sqlite3.IntegrityError:
        conn.rollback()
        flash("That player is already in this cup.")
    finally:
        conn.close()
    return redirect(url_for("cup_session_race", cup_id=cup_id))


@app.route("/cup-session/<int:cup_id>/players/remove", methods=["POST"])
def cup_session_remove_player(cup_id):
    """Remove a player from an in-progress cup.

    Refuses to drop the roster below MIN_ROSTER_SIZE (a cup can never be emptied
    of players). The removed player's half-veto history is dropped with the row
    (acceptable — vetoes are per-cup state). Completion uses the LIVE roster
    (cup_session_complete renders players from cup_players, and
    apply_line_adjustments keys off the submitted scores for that roster), so a
    removal here is reflected correctly at completion — e.g. a 3-player Wii cup
    dropped to 2 no longer triggers the 3-player line adjustment.
    """
    try:
        player_id = parse_int_field(request.form.get("player_id", "").strip())
    except ValueError:
        flash("Invalid player selection.")
        return redirect(url_for("cup_session_race", cup_id=cup_id))

    conn = get_connection()
    try:
        # Friendly common-path checks; the conditional DELETE below is the
        # authoritative, race-safe guard.
        cup = conn.execute(
            "SELECT status, deleted_at FROM cups WHERE id = ?", (cup_id,)
        ).fetchone()
        if cup is None or cup["deleted_at"] is not None or cup["status"] != "in_progress":
            flash("Players can only be edited while a cup is in progress.")
            return redirect(url_for("cups"))
        in_cup = conn.execute(
            "SELECT 1 FROM cup_players WHERE cup_id = ? AND player_id = ?",
            (cup_id, player_id),
        ).fetchone()
        if in_cup is None:
            flash("That player isn't in this cup.")
            return redirect(url_for("cup_session_race", cup_id=cup_id))
        roster_size = conn.execute(
            "SELECT COUNT(*) AS n FROM cup_players WHERE cup_id = ?", (cup_id,)
        ).fetchone()["n"]
        if roster_size <= MIN_ROSTER_SIZE:
            flash(
                f"A cup must keep at least {MIN_ROSTER_SIZE} player"
                f"{'s' if MIN_ROSTER_SIZE != 1 else ''}."
            )
            return redirect(url_for("cup_session_race", cup_id=cup_id))
        # Authoritative atomic DELETE. The min-roster guard lives INSIDE the
        # statement (COUNT > MIN, evaluated against the pre-delete table state)
        # so two concurrent removes can't both pass the read-check above and
        # drop the roster below the minimum — SQLite serializes writers, and a
        # remove only fires while count is still strictly above MIN. The cup
        # in-progress guard is folded in too (TOCTOU-safe).
        cursor = conn.execute(
            "DELETE FROM cup_players "
            "WHERE cup_id = ? AND player_id = ? "
            "AND EXISTS (SELECT 1 FROM cups WHERE id = ? AND deleted_at IS NULL AND status = 'in_progress') "
            "AND (SELECT COUNT(*) FROM cup_players WHERE cup_id = ?) > ?",
            (cup_id, player_id, cup_id, cup_id, MIN_ROSTER_SIZE),
        )
        if cursor.rowcount == 0:
            conn.rollback()
            flash("Could not remove that player.")
            return redirect(url_for("cup_session_race", cup_id=cup_id))
        conn.commit()
        flash("Player removed from the cup.", "success")
    finally:
        conn.close()
    return redirect(url_for("cup_session_race", cup_id=cup_id))


# --- Photo score entry (extraction + photo persistence) ---

PHOTO_ALLOWED_MIMES = ("image/jpeg", "image/png")
# Decoded photo size cap. The client downscales to ~150-300 KB JPEG and the
# whole request body is already capped at 1 MB (MAX_CONTENT_LENGTH), so
# anything near this is a hostile payload, not a real photo.
MAX_PHOTO_BYTES = 900 * 1024


def decode_photo(image_b64, mime_type):
    """Validate and decode a base64 photo payload. Returns the raw bytes.

    Raises InvalidInput (with a user-presentable message) on a non-string /
    non-base64 / empty / oversized payload or an unsupported mime type.
    """
    if not isinstance(image_b64, str) or not image_b64.strip():
        raise InvalidInput("Photo data is missing.")
    if mime_type not in PHOTO_ALLOWED_MIMES:
        raise InvalidInput("Photo must be a JPEG or PNG image.")
    try:
        decoded = base64.b64decode(image_b64, validate=True)
    except (binascii.Error, ValueError):
        raise InvalidInput("Photo data is not valid base64.")
    if not decoded:
        raise InvalidInput("Photo data is empty.")
    if len(decoded) > MAX_PHOTO_BYTES:
        raise InvalidInput("Photo is too large.")
    return decoded


def parse_photo_from_form(form):
    """Return (bytes, mime_type) for a photo attached to a score form, or None
    when no photo was attached. Raises InvalidInput on a malformed payload —
    callers reject the whole submit with a flash (the photo is part of the
    record; silently dropping it would lose data without telling anyone).
    """
    photo_data = (form.get("photo_data") or "").strip()
    if not photo_data:
        return None
    mime_type = (form.get("photo_mime") or "").strip()
    return decode_photo(photo_data, mime_type), mime_type


def save_cup_photo(conn, cup_id, photo, block=None):
    """Insert an attached photo for a cup (photo = (bytes, mime_type)).

    `block` tags a MIXED cup's per-console screen (1 = first console, 2 =
    second); the default NULL means "the cup's photo", which is what every pure
    cup and every pre-existing row is. cup_photos has no UNIQUE constraint —
    readers take the newest row (per block), so replacing a photo is just
    another INSERT and a mis-tagged upload is fixed by uploading again rather
    than by deleting anything. (The per-block upload route additionally prunes
    the superseded rows for that block; see upload_cup_block_photo.)
    """
    image, mime_type = photo
    created_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    conn.execute(
        "INSERT INTO cup_photos (cup_id, image, mime_type, created_at, block) "
        "VALUES (?, ?, ?, ?, ?)",
        (cup_id, image, mime_type, created_at, block),
    )


# A mixed cup has exactly two console blocks; anything else is a bad request.
PHOTO_BLOCKS = (1, 2)


def photo_blocks_for_cup(conn, cup_id):
    """{block: True} for the blocks of `cup_id` that already have a photo.
    Blockless (NULL) rows are excluded — they're the whole-cup photo."""
    return {
        row["block"]: True
        for row in conn.execute(
            "SELECT DISTINCT block FROM cup_photos WHERE cup_id = ? AND block IS NOT NULL",
            (cup_id,),
        ).fetchall()
    }


@app.route("/cups/<int:cup_id>/photo/<int:block>", methods=["POST"])
def upload_cup_block_photo(cup_id, block):
    """Persist ONE console block's results photo for a mixed cup. JSON in
    ({image, mime_type}), JSON out.

    Why its own request instead of riding the completion form like the pure-cup
    photo does: MAX_CONTENT_LENGTH is 1 MB and two downscaled photos are
    ~0.55-1.1 MB of base64 together, so carrying both on the form would
    intermittently 413 with a flash-less error page — the exact silent-drop
    class this feature is built to avoid. Posting each photo on its own also
    means the swap photo can be taken DURING the cup (race 2, long before the
    completion form exists), and it removes the async attach/submit race for
    mixed cups entirely: the mixed completion form carries no photo payload at
    all, and the client gets a server confirmation per photo.
    """
    if block not in PHOTO_BLOCKS:
        return jsonify({"error": "Unknown photo block"}), 400
    data, error = json_object_body()
    if error:
        return error
    try:
        image = decode_photo(data.get("image"), data.get("mime_type"))
    except InvalidInput as e:
        return jsonify({"error": str(e)}), 400
    mime_type = data.get("mime_type")

    conn = get_connection()
    cup = conn.execute(
        "SELECT id, game_edition, first_edition FROM cups "
        "WHERE id = ? AND deleted_at IS NULL AND game_edition = ? "
        "AND status IN ('in_progress', 'completed')",
        (cup_id, MIXED_EDITION),
    ).fetchone()
    created_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    # Fold the state guard into the write (create_score's pattern) so the
    # cup can't be cancelled/deleted between the SELECT above and this INSERT.
    cursor = conn.execute(
        "INSERT INTO cup_photos (cup_id, image, mime_type, created_at, block) "
        "SELECT ?, ?, ?, ?, ? WHERE EXISTS ("
        "  SELECT 1 FROM cups WHERE id = ? AND deleted_at IS NULL "
        "  AND game_edition = ? AND status IN ('in_progress', 'completed'))",
        (cup_id, image, mime_type, created_at, block, cup_id, MIXED_EDITION),
    )
    if cursor.rowcount == 0:
        conn.rollback()
        conn.close()
        # Either no such (live) cup, or a pure cup — which keeps the single
        # whole-cup photo flow on its own form. One door per cup shape.
        return jsonify({"error": "No mixed cup to attach this photo to"}), 404
    # RETENTION: exactly ONE photo per (cup, block) — the newest. "Replace
    # photo" is an ordinary action (a blurry shot, the wrong screen), so without
    # this every retake would live in the DB forever; and scripts/backup.sh
    # snapshots and uploads the WHOLE database file on every change, so each
    # dead ~700 KB photo would be re-uploaded to Drive for the rest of time.
    # Nothing serves an older row — every reader takes the newest per block —
    # so the superseded ones are pure weight.
    #
    # Same transaction as the INSERT: a photo is replaced or it isn't, and a
    # crash can never land between "pruned" and "stored". `block = ?` is a
    # non-NULL comparison, so a legacy blockless (NULL) row can't match it, and
    # the cup_id/block pair keeps other blocks and other cups untouched.
    conn.execute(
        "DELETE FROM cup_photos WHERE cup_id = ? AND block = ? AND id < "
        "(SELECT MAX(id) FROM cup_photos WHERE cup_id = ? AND block = ?)",
        (cup_id, block, cup_id, block),
    )
    if cup is None:
        # The read above missed a row the INSERT then found — the cup became
        # visible in the gap. The photo is stored, so this must not become a
        # 500 (block_edition(None, block) raises) AFTER a committed write:
        # re-read the row for the labelling half of the response.
        cup = conn.execute(
            "SELECT id, game_edition, first_edition FROM cups WHERE id = ?",
            (cup_id,),
        ).fetchone()
    conn.commit()
    conn.close()
    body = {"ok": True, "block": block}
    if cup is not None:
        # Which console this block was played on, for the "Wii photo saved ✓"
        # confirmation. Purely cosmetic — if even the re-read missed (the cup
        # was deleted in the meantime), report the save without a label; the
        # client falls back to the label already on the panel.
        edition = block_edition(cup, block)
        body["edition"] = edition
        body["label"] = edition_label(edition)
    return jsonify(body)


@app.route("/cups/<int:cup_id>/photo")
def cup_photo(cup_id):
    """Serve the newest photo attached to a cup. 404 when there is none (or
    the cup is soft-deleted). Sends ETag + Cache-Control and honors
    If-None-Match with a 304, so /cups doesn't re-download every photo on
    every visit.
    """
    conn = get_connection()
    row = conn.execute(
        "SELECT p.image, p.mime_type FROM cup_photos p"
        " JOIN cups c ON c.id = p.cup_id"
        " WHERE p.cup_id = ? AND c.deleted_at IS NULL"
        " ORDER BY p.id DESC LIMIT 1",
        (cup_id,),
    ).fetchone()
    conn.close()
    if row is None:
        abort(404)
    response = Response(row["image"], mimetype=row["mime_type"])
    response.set_etag(hashlib.sha1(bytes(row["image"])).hexdigest())
    response.headers["Cache-Control"] = "private, max-age=86400"
    return response.make_conditional(request)


@app.route("/cups/<int:cup_id>/photo/<int:block>")
def cup_block_photo(cup_id, block):
    """Serve the newest photo for ONE console block of a mixed cup.

    Identical caching semantics to cup_photo, just scoped to a block. The
    blockless route above deliberately stays "newest photo of ANY block" — the
    /cups thumbnail and the existing tests depend on it.
    """
    if block not in PHOTO_BLOCKS:
        abort(404)
    conn = get_connection()
    row = conn.execute(
        "SELECT p.image, p.mime_type FROM cup_photos p"
        " JOIN cups c ON c.id = p.cup_id"
        " WHERE p.cup_id = ? AND p.block = ? AND c.deleted_at IS NULL"
        " ORDER BY p.id DESC LIMIT 1",
        (cup_id, block),
    ).fetchone()
    conn.close()
    if row is None:
        abort(404)
    response = Response(row["image"], mimetype=row["mime_type"])
    response.set_etag(hashlib.sha1(bytes(row["image"])).hexdigest())
    response.headers["Cache-Control"] = "private, max-age=86400"
    return response.make_conditional(request)


# How long a confirmed match keeps predicting a player's character: a game
# night, not a season.
LIKELY_CHARACTER_HOURS = 24


def likely_characters(conn, player_ids, edition):
    """Each player's likely character on ONE console: the character on the row
    they were last matched to there (photo_matches), if that match was saved
    within the last LIKELY_CHARACTER_HOURS in a completed, non-deleted cup.

    Returns {player_id: {character, cup_id, matched_at, none_reason}}. With no
    likely character, `character` is None and `none_reason` says why:
    "never_matched", or "last_match_too_old" (cup_id/matched_at then still name
    that old match, for the read log).

    The clock is photo_matches.created_at (server UTC, when the cup was saved),
    never cups.date, which people edit and back-date.

    RAISES outside BASE_EDITIONS (same posture as courses_for('mixed')).
    Predicting from one console's character against the other console's screen
    is the most dangerous mistake in the photo feature: a Wii regular appearing
    as a CPU on the Switch screen would be handed that CPU's points, and Switch
    rows carry no highlight to veto it. Every caller resolves the photo's own
    base edition first.
    """
    if edition not in BASE_EDITIONS:
        raise ValueError(
            f"likely_characters needs a base edition, got {edition!r} — "
            "resolve the block/race edition first (block_edition/race_edition)"
        )
    cutoff = (
        datetime.now(timezone.utc) - timedelta(hours=LIKELY_CHARACTER_HOURS)
    ).strftime("%Y-%m-%d %H:%M:%S")
    out = {}
    for player_id in player_ids:
        last = conn.execute(
            "SELECT m.character, m.cup_id, m.created_at FROM photo_matches m "
            "JOIN cups c ON c.id = m.cup_id "
            "WHERE m.player_id = ? AND m.edition = ? AND TRIM(m.character) != '' "
            "AND c.status = 'completed' AND c.deleted_at IS NULL "
            "ORDER BY m.created_at DESC, m.id DESC LIMIT 1",
            (player_id, edition),
        ).fetchone()
        recent = last is not None and last["created_at"] >= cutoff
        out[player_id] = {
            "character": last["character"] if recent else None,
            "cup_id": last["cup_id"] if last else None,
            "matched_at": last["created_at"] if last else None,
            "none_reason": (
                None if recent else "last_match_too_old" if last else "never_matched"
            ),
        }
    return out


# Why match_standings_to_players decided each player the way it did (its
# `diagnostics`). The first two are fills; the rest leave the player blank.
PHOTO_MATCH_REASONS = (
    "matched_highlighted_row",      # exactly one highlighted row wears their character
    "matched_unique_row",           # zero highlights anywhere; exactly one row wears it
    "no_recent_character",          # not matched on this console in the last 24 hours
    "character_shared_by_players",  # 2+ players share the same likely character
    "multiple_highlighted_rows",    # 2+ highlighted rows wear it
    "character_only_on_cpu_rows",   # rows are highlighted, but only CPU rows wear it
    "character_not_on_screen",      # no row wears it at all
    "multiple_rows_no_highlight",   # zero highlights anywhere; 2+ rows wear it
)


def match_standings_to_players(rows, players, diagnostics=None):
    """Match extracted standings rows to players via their likely characters.

    rows: extracted StandingsRow objects (position/character/points).
    players: dicts with player_id, name and likely_character (None when there is
      none), resolved for this photo's own console by likely_characters().

    Returns (scores, ambiguous, unmatched):
      scores    — {player_id: points} for exactly-one-player/exactly-one-row
                  character matches.
      ambiguous — player names left unfilled because their character maps to
                  2+ rows, or 2+ players claim the same character.
      unmatched — player names with no likely character, or whose character
                  isn't on the screen.
    Extracted rows claimed by no player (CPU racers) are ignored.

    diagnostics: optional dict, filled with {player_id: {name, character,
    outcome, reason[, row_index]}} for EVERY player — outcome is 'matched' /
    'ambiguous' / 'unmatched', reason one of PHOTO_MATCH_REASONS, row_index the
    index into `rows` of the row a matched player was given. It is written at
    the exact branch that decides each player, so the photo-read log
    can never disagree with what actually happened. The return value is the
    same with or without it.
    """
    if diagnostics is None:
        diagnostics = {}

    def note(player, outcome, reason, row=None):
        entry = {
            "name": player["name"],
            "character": player["likely_character"],
            "outcome": outcome,
            "reason": reason,
        }
        if row is not None:
            entry["row_index"] = next(i for i, r in enumerate(rows) if r is row)
        diagnostics[player["player_id"]] = entry

    def norm(value):
        return value.strip().casefold()

    # Highlight is a SAFE HINT, not a hard filter (revised 2026-07 after
    # real-photo validation). The human-vs-CPU highlight cue is real but the
    # model misses it under dark/glare photos and across Wii's two different
    # results screens, so we NEVER *require* a highlight to fill — we only use
    # highlight to protect against auto-filling a CPU's score. The human's
    # dropdown (client-side) is the actual guarantee; auto-fill just gets the
    # common case right without ever grabbing a wrong (CPU) row.
    #
    # Build character -> rows over ALL rows (keep the highlight flag on each so
    # we can prefer highlighted matches per character below).
    rows_by_char = {}  # normalized character -> [rows]
    for row in rows:
        rows_by_char.setdefault(norm(row.character), []).append(row)

    # Did the model flag ANY row as highlighted anywhere in the photo? If not,
    # detection clearly failed (or it's an old 3-tuple read) — we then fall
    # back to pure character matching so we never regress below pre-highlight
    # behavior (the "cup-52 under-detection" safety). NOTE: Switch (mk8dx) has
    # no reliable human-vs-CPU cue, so its prompt never sets is_highlighted —
    # every Switch photo therefore flows through this zero-highlight fallback to
    # character-only matching by design (Switch highlight auto-fill is a future
    # follow-up). Highlight-aware safe auto-fill is effectively Wii-only today.
    any_highlighted = any(getattr(r, "is_highlighted", False) for r in rows)

    claims = {}  # normalized character -> [player dicts]
    unmatched = []
    for player in players:
        character = player["likely_character"]
        # Nothing to go on: this player hasn't been matched here recently.
        if not character or not character.strip():
            unmatched.append(player["name"])
            note(player, "unmatched", "no_recent_character")
            continue
        claims.setdefault(norm(character), []).append(player)

    scores = {}
    ambiguous = []
    for key, claimants in claims.items():
        # If 2+ players share the same likely character we can't tell
        # their rows apart -> everyone on that character is ambiguous.
        if len(claimants) != 1:
            ambiguous.extend(p["name"] for p in claimants)
            for p in claimants:
                note(p, "ambiguous", "character_shared_by_players")
            continue
        player = claimants[0]

        matching = rows_by_char.get(key, [])
        hl_matching = [r for r in matching if getattr(r, "is_highlighted", False)]

        if len(hl_matching) == 1:
            # Confident human match: exactly one highlighted row wears this
            # character. Auto-fill it.
            scores[player["player_id"]] = hl_matching[0].points
            note(player, "matched", "matched_highlighted_row", hl_matching[0])
        elif len(hl_matching) >= 2:
            # Two human rows share the character (rare) -> let the human decide.
            ambiguous.append(player["name"])
            note(player, "ambiguous", "multiple_highlighted_rows")
        else:
            # No HIGHLIGHTED row carries this character.
            if any_highlighted:
                # The character appears ONLY on non-highlighted (CPU) rows (or
                # not at all). Do NOT auto-fill a CPU score — leave the player
                # blank so the human picks the right row. This is the
                # off-character protection: e.g. a player's likely character is Toad but
                # Toad is a CPU here while they actually played a highlighted
                # Dry Bowser -> we must not hand them the CPU Toad's points.
                unmatched.append(player["name"])
                note(
                    player,
                    "unmatched",
                    "character_only_on_cpu_rows" if matching else "character_not_on_screen",
                )
            else:
                # Zero highlights detected anywhere -> highlight detection
                # failed; fall back to pre-highlight character matching so we
                # never do worse than before this feature existed.
                if len(matching) == 1:
                    scores[player["player_id"]] = matching[0].points
                    note(player, "matched", "matched_unique_row", matching[0])
                elif len(matching) >= 2:
                    ambiguous.append(player["name"])
                    note(player, "ambiguous", "multiple_rows_no_highlight")
                else:
                    unmatched.append(player["name"])
                    note(player, "unmatched", "character_not_on_screen")
    return scores, sorted(ambiguous), sorted(unmatched)


def parse_photo_block(data):
    """Read an optional `block` from a JSON body. Returns (block, error): the
    block is None when absent, an int in PHOTO_BLOCKS when valid, and anything
    else is a 400."""
    raw = data.get("block")
    if raw is None:
        return None, None
    if isinstance(raw, bool) or not isinstance(raw, (int, str)):
        return None, (jsonify({"error": "Invalid photo block"}), 400)
    try:
        block = parse_int_field(raw)
    except ValueError:
        return None, (jsonify({"error": "Invalid photo block"}), 400)
    if block not in PHOTO_BLOCKS:
        return None, (jsonify({"error": "Unknown photo block"}), 400)
    return block, None


def _load_stored_block_photo(cup_id_raw, block):
    """Load the newest stored photo for one block of a cup, as
    ((image_b64, mime_type, cup_photos_id), None) — or (None, error_response).

    This is how a photo taken at the console SWAP (during race 2, long before
    the completion form exists) later becomes block-1 scores: the completion
    page asks the server to read the photo it already holds, so the image never
    has to make a second round trip through the browser.
    """
    if isinstance(cup_id_raw, bool) or not isinstance(cup_id_raw, (int, str)):
        return None, (jsonify({"error": "Invalid cup_id"}), 400)
    try:
        cup_id = parse_int_field(cup_id_raw)
    except ValueError:
        return None, (jsonify({"error": "Invalid cup_id"}), 400)
    conn = get_connection()
    row = conn.execute(
        "SELECT p.id, p.image, p.mime_type FROM cup_photos p "
        "JOIN cups c ON c.id = p.cup_id "
        "WHERE p.cup_id = ? AND p.block = ? AND c.deleted_at IS NULL "
        "ORDER BY p.id DESC LIMIT 1",
        (cup_id, block),
    ).fetchone()
    conn.close()
    if row is None:
        return None, (jsonify({"error": "No photo saved for this block yet"}), 404)
    return (
        base64.b64encode(bytes(row["image"])).decode("ascii"),
        row["mime_type"],
        row["id"],
    ), None


def _players_for_extraction(data, block=None):
    """Resolve the extraction context for /extract-scores from cup_id OR
    edition + player_ids.

    Returns (edition, players, partial_half, error_response). `partial_half` is
    True when the photo can only ever show PART of the cup's scoring — today
    that means a BLOCKLESS mixed-cup request, where the photographed screen is
    one console's half — which the caller uses to suppress auto-fill entirely.

    `block` (1 or 2, mixed cups only) says "this photo IS the whole of that
    console's block": the edition resolves to THAT block's console and
    partial_half is False, because the numbers are complete for the field they
    fill (the block input, not the cup total).

    THE correctness rule of this feature: exactly ONE base edition is resolved
    per photo, and it is that photo's own console. Never `mixed`, never the
    other half's. Resolving both editions against one screen re-opens the
    character trap — a player's Wii character can be a CPU on the Switch screen, and
    Switch rows carry no highlight to veto the match, so they'd be handed a
    CPU's points with nothing to catch it.
    """
    def with_likely(conn, rows, edition):
        likely = likely_characters(conn, [r["player_id"] for r in rows], edition)
        return [
            {
                "player_id": r["player_id"],
                "name": r["name"],
                "likely_character": likely[r["player_id"]]["character"],
                "likely_cup_id": likely[r["player_id"]]["cup_id"],
                "likely_matched_at": likely[r["player_id"]]["matched_at"],
                "likely_none_reason": likely[r["player_id"]]["none_reason"],
            }
            for r in rows
        ]

    player_select = "SELECT p.id AS player_id, p.name FROM players p"
    cup_id = data.get("cup_id")
    if cup_id is not None:
        if isinstance(cup_id, bool) or not isinstance(cup_id, (int, str)):
            return None, None, False, (jsonify({"error": "Invalid cup_id"}), 400)
        try:
            cup_id = parse_int_field(cup_id)
        except ValueError:
            return None, None, False, (jsonify({"error": "Invalid cup_id"}), 400)
        conn = get_connection()
        cup = conn.execute(
            "SELECT id, game_edition, first_edition FROM cups WHERE id = ? AND deleted_at IS NULL",
            (cup_id,),
        ).fetchone()
        if cup is None:
            conn.close()
            return None, None, False, (jsonify({"error": "Cup not found"}), 404)
        players = conn.execute(
            player_select + " JOIN cup_players cp ON cp.player_id = p.id WHERE cp.cup_id = ?",
            (cup_id,),
        ).fetchall()
        if not players:
            conn.close()
            return None, None, False, (jsonify({"error": "Cup has no players"}), 400)
        is_mixed = is_mixed_cup(cup)
        if block is not None and not is_mixed:
            # A pure cup has one console and one photo; a block tag there is
            # meaningless and would silently pick an edition the screen isn't.
            # Reject rather than reinterpret.
            conn.close()
            return None, None, False, (
                jsonify({"error": "This cup has no console blocks"}),
                400,
            )
        if block is not None:
            # This photo is the WHOLE of its block, so its numbers are complete
            # for the block field they fill — no suppression, and the edition is
            # this block's console (never the other half's).
            edition = block_edition(cup, block)
            partial_half = False
        elif is_mixed:
            # A blockless mixed photo is taken at the END, so the results screen
            # on display belongs to the SECOND half's console — use that edition
            # for matching and the extraction prompt.
            #
            # But that screen only shows the SECOND HALF's points: the first
            # console's scoreboard is gone and its console restarted at zero. So
            # the extracted numbers are HALF totals that look completely
            # plausible next to a cup total (42 where the truth is 88).
            # partial_half=True tells the caller to return NO auto-fill — a
            # plausible-looking wrong number written into the primary record
            # with no signal is the one failure nothing downstream can detect.
            edition = race_edition(cup, MAX_RACES)
            partial_half = True
        else:
            edition = cup["game_edition"]
            partial_half = False
        players = with_likely(conn, players, edition)
        conn.close()
        return edition, players, partial_half, None

    if block is not None:
        # The manual /cups/new path has no cup, so it has no blocks either.
        return None, None, False, (jsonify({"error": "This cup has no console blocks"}), 400)
    edition = data.get("edition")
    if edition not in TRACK_SETS:
        return None, None, False, (jsonify({"error": "Unknown edition"}), 400)
    player_ids = data.get("player_ids")
    if (
        not isinstance(player_ids, list)
        or not player_ids
        or len(player_ids) > MAX_SCORE_ROWS
    ):
        return None, None, False, (jsonify({"error": "player_ids must be a non-empty list"}), 400)
    parsed_ids = []
    for pid in player_ids:
        if isinstance(pid, bool) or not isinstance(pid, (int, str)):
            return None, None, False, (jsonify({"error": "Invalid player id"}), 400)
        try:
            parsed_ids.append(parse_int_field(pid))
        except ValueError:
            return None, None, False, (jsonify({"error": "Invalid player id"}), 400)
    placeholders = ",".join("?" * len(parsed_ids))
    conn = get_connection()
    players = conn.execute(
        player_select + f" WHERE p.id IN ({placeholders})", parsed_ids
    ).fetchall()
    players = with_likely(conn, players, edition)
    conn.close()
    if len(players) != len(set(parsed_ids)):
        return None, None, False, (jsonify({"error": "Unknown player id"}), 400)
    # The manual /cups/new path is single-edition by construction (it rejects
    # anything outside TRACK_SETS above), so its photo is always the whole cup.
    return edition, players, False, None


# --- /extract-scores throttle ----------------------------------------------
# Every extraction is a PAID Anthropic call on Graham's API key, and the app
# sits behind one shared house password that friends have. It used to take an
# uploaded image to trigger one, which was at least a natural brake; the
# stored-photo path removed even that — a 22-byte {"cup_id":1,"block":1} makes
# the server ship ~1 MB to Anthropic, and the caller chose that photo's size.
# Unthrottled, 50 requests cost 50 calls in a quarter of a second.
#
# Same lock+dict shape as the login limiter above (and the same caveats): the
# state is per-process, so with N gunicorn workers the effective ceiling is N
# times this. Acceptable — it turns an unbounded loop into a small constant,
# which is the whole point; shared state isn't worth a Redis for one household.
EXTRACT_RATE_LIMIT_MAX = 10
EXTRACT_RATE_LIMIT_WINDOW = 5 * 60  # seconds
# Memory backstop, mirroring RATE_LIMIT_MAX_TRACKED_IPS.
EXTRACT_RATE_LIMIT_MAX_TRACKED_IPS = 10000
_extract_call_lock = threading.Lock()
_extract_calls = {}  # client_ip -> list[timestamps of paid calls in the window]


def _extract_rate_limited(ip):
    """Count one paid extraction for `ip`; True if it should be refused.

    Sized for real use, not for the attacker: a mixed cup takes TWO photos and
    a couple of retries, so a whole game night of cups stays well inside 10 per
    5 minutes. Only calls that are actually about to reach Anthropic are
    counted — a malformed request costs nothing, so it shouldn't spend quota.

    Two honest limits, both shared with the login limiter and both acceptable
    here because this route sits behind the shared password gate:
      - the window is per gunicorn WORKER (in-process dict, no shared store);
      - `--max-requests 1000` recycles workers, which drops the bucket. So the
        real ceiling against a determined authenticated caller is closer to
        "10 paid calls per ~1000 requests per worker" than a hard 10/5min.
        Same class as issue #68 for the login limiter; fixing it properly needs
        shared state, which this app deliberately doesn't have.
    """
    now = time.time()
    with _extract_call_lock:
        kept = [
            t
            for t in _extract_calls.get(ip, ())
            if now - t < EXTRACT_RATE_LIMIT_WINDOW
        ]
        if len(kept) >= EXTRACT_RATE_LIMIT_MAX:
            _extract_calls[ip] = kept
            return True
        if not kept:
            # Shed the empty entry rather than letting idle IPs accumulate,
            # mirroring _prune_failures. Keeps MAX_TRACKED_IPS from filling
            # with dead keys.
            _extract_calls.pop(ip, None)
        if (
            len(_extract_calls) >= EXTRACT_RATE_LIMIT_MAX_TRACKED_IPS
            and ip not in _extract_calls
        ):
            return True
        kept.append(now)
        _extract_calls[ip] = kept
        return False


# --- /extract-scores read log (debug only) -----------------------------------
# EVERY photo read, good or bad, is written to photo_match_failures (the table
# predates that; the name stuck) with everything needed to replay the decision
# later — see schema.sql and scripts/photo_match_failures.py. Its id goes back
# to the browser as read_id, and the completion form sends it with the rows
# people picked (record_photo_matches), so a wrong guess can be told from a
# right one. The whole DB is snapshotted to Drive every few minutes, so only
# reads worth looking at (PHOTO_LOG_IMAGE_OUTCOMES) keep a photo, and only the
# newest PHOTO_MATCH_LOG_KEEP_IMAGES of those; every row keeps the photo's
# sha256 and size.
PHOTO_LOG_IMAGE_OUTCOMES = ("unmatched", "extraction_error")
PHOTO_MATCH_LOG_KEEP_IMAGES = 15
# Rows are small (no photo), but not free either: older ones go, except the
# ones a saved cup's photo_matches point at.
PHOTO_READ_LOG_KEEP_ROWS = 1000

_PHOTO_MATCH_LOG_COLUMNS = (
    "created_at", "outcome", "request_kind", "cup_id", "block", "photo_source",
    "stored_photo_id", "cup_game_edition", "cup_first_edition", "edition_used",
    "partial_half", "players_json", "raw_rows_json", "any_highlighted",
    "matched_json", "ambiguous_json", "unmatched_json", "response_json",
    "model", "prompt_text", "response_id", "request_id", "stop_reason",
    "input_tokens", "output_tokens", "response_text", "error_text", "image",
    "mime_type", "image_sha256", "image_bytes",
)


def _insert_photo_read(conn, record):
    """INSERT one read and drop the image from all but the newest
    PHOTO_MATCH_LOG_KEEP_IMAGES rows that hold one (counting only rows WITH an
    image, so routine reads never push a useful photo out). Also delete reads
    beyond the newest PHOTO_READ_LOG_KEEP_ROWS that no saved cup's
    photo_matches refer to. Returns the row id. Does not commit — the caller
    owns the transaction, so the insert and the prunes land together."""
    read_id = conn.execute(
        f"INSERT INTO photo_match_failures ({', '.join(_PHOTO_MATCH_LOG_COLUMNS)}) "
        f"VALUES ({', '.join('?' * len(_PHOTO_MATCH_LOG_COLUMNS))})",
        tuple(record[c] for c in _PHOTO_MATCH_LOG_COLUMNS),
    ).lastrowid
    conn.execute(
        "UPDATE photo_match_failures SET image = NULL "
        "WHERE image IS NOT NULL AND id NOT IN "
        "(SELECT id FROM photo_match_failures WHERE image IS NOT NULL "
        "ORDER BY id DESC LIMIT ?)",
        (PHOTO_MATCH_LOG_KEEP_IMAGES,),
    )
    conn.execute(
        "DELETE FROM photo_match_failures WHERE id NOT IN "
        "(SELECT id FROM photo_match_failures ORDER BY id DESC LIMIT ?) "
        "AND id NOT IN (SELECT read_id FROM photo_matches)",
        (PHOTO_READ_LOG_KEEP_ROWS,),
    )
    return read_id


def _row_dict(row):
    return {
        "position": row.position,
        "character": row.character,
        "points": row.points,
        "is_highlighted": bool(getattr(row, "is_highlighted", False)),
    }


def _build_photo_read(
    context, meta, outcome, rows=None, diagnostics=None, error_text=None,
    response_body=None,
):
    """Assemble the photo_match_failures row for one /extract-scores request."""
    data, block, edition = context["data"], context["block"], context["edition"]
    cup_id = data.get("cup_id")
    cup = None
    if cup_id is not None:
        cup_id = parse_int_field(cup_id)  # already validated by the route
        conn = get_connection()
        try:
            cup = conn.execute(
                "SELECT game_edition, first_edition FROM cups WHERE id = ?", (cup_id,)
            ).fetchone()
        finally:
            conn.close()
    matched = ambiguous = unmatched = None
    if diagnostics is not None:
        matched, ambiguous, unmatched = {}, [], []
        for pid, d in diagnostics.items():
            if d["outcome"] == "matched":
                matched[pid] = {
                    "name": d["name"],
                    "character": d["character"],
                    "row_index": d["row_index"],
                    **_row_dict(rows[d["row_index"]]),
                    "reason": d["reason"],
                }
            else:
                entry = {
                    "player_id": pid,
                    "name": d["name"],
                    "character": d["character"],
                    "reason": d["reason"],
                }
                (ambiguous if d["outcome"] == "ambiguous" else unmatched).append(entry)
    image = context["image"]

    def dumps(value):
        return None if value is None else json.dumps(value, sort_keys=True)

    return {
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
        "outcome": outcome,
        "request_kind": "manual" if cup_id is None else ("block" if block else "cup"),
        "cup_id": cup_id,
        "block": block,
        "photo_source": "stored" if context["stored_photo_id"] else "upload",
        "stored_photo_id": context["stored_photo_id"],
        "cup_game_edition": cup["game_edition"] if cup else None,
        "cup_first_edition": cup["first_edition"] if cup else None,
        "edition_used": edition,
        "partial_half": bool(context["partial_half"]),
        "players_json": dumps(context["players"]),
        "raw_rows_json": dumps([_row_dict(r) for r in rows]) if rows is not None else None,
        "any_highlighted": (
            any(getattr(r, "is_highlighted", False) for r in rows)
            if rows is not None else None
        ),
        "matched_json": dumps(matched),
        "ambiguous_json": dumps(ambiguous),
        "unmatched_json": dumps(unmatched),
        "response_json": dumps(response_body),
        # A stubbed extractor (tests) fills no meta; the model and prompt are
        # deterministic, so fall back to what extract_standings would send.
        "model": meta.get("model") or EXTRACTION_MODEL,
        "prompt_text": meta.get("prompt_text") or build_extraction_prompt(edition),
        "response_id": meta.get("response_id"),
        "request_id": meta.get("request_id"),
        "stop_reason": meta.get("stop_reason"),
        "input_tokens": meta.get("input_tokens"),
        "output_tokens": meta.get("output_tokens"),
        "response_text": meta.get("response_text"),
        "error_text": error_text,
        "image": image if outcome in PHOTO_LOG_IMAGE_OUTCOMES else None,
        "mime_type": context["mime_type"],
        "image_sha256": hashlib.sha256(image).hexdigest(),
        "image_bytes": len(image),
    }


def _record_photo_read(context, meta, outcome, **kwargs):
    """Write one read to the log on its own connection and return its id, or
    None if it could not be written. NEVER raises: the log is a debugging aid,
    and a problem writing it must not change what the person scanning sees."""
    conn = None
    try:
        record = _build_photo_read(context, meta, outcome, **kwargs)
        conn = get_connection()
        read_id = _insert_photo_read(conn, record)
        conn.commit()
        return read_id
    except Exception:
        app.logger.exception("Could not write the photo read log")
        return None
    finally:
        if conn is not None:
            conn.close()


def photo_read_outcome(diagnostics):
    """'matched' (nobody blank) | 'no_history' (everyone blank is blank only for
    lack of a recent character, which is routine) | 'unmatched' (a blank worth
    debugging)."""
    blank = {d["reason"] for d in diagnostics.values() if d["outcome"] != "matched"}
    if not blank:
        return "matched"
    return "no_history" if blank == {"no_recent_character"} else "unmatched"


# --- Confirmed photo matches (photo_matches) ----------------------------------
# What people settled on at the end of a cup: which scoreboard row was whose.
# It feeds the next cup's guesses (likely_characters) and, next to the read log,
# shows where the guess was wrong. A guess somebody typed over belongs to nobody,
# so it is no match: it is noted on the read itself (typed_over_json).

# Why the page pre-selected a row for a player, or why it didn't (the reasons
# guessRows in static/js/cup_finish.js gives). Anything else is dropped.
PRESELECT_REASONS = (
    "likely_character",     # exactly one free row wears their likely character
    "last_one_left",        # the only player and the only highlighted row left
    "no_recent_character",  # nothing to guess from
    "shared_character",     # another undecided player has the same likely character
    "look_alike_rows",      # 2+ free rows wear it, so picking one is a gamble
    "not_on_screen",        # no free row wears it
)
MAX_PHOTO_MATCHES_LENGTH = 64 * 1024


def parse_photo_matches(form):
    """The completion form's `photo_matches` JSON as a list of dicts. This is
    debugging data and next cup's guesses, never the scores, so anything
    malformed is dropped rather than rejected."""
    raw = form.get("photo_matches") or ""
    if not raw or len(raw) > MAX_PHOTO_MATCHES_LENGTH:
        return []
    try:
        entries = json.loads(raw)
    except (ValueError, RecursionError):
        return []
    if not isinstance(entries, list) or len(entries) > MAX_SCORE_ROWS * len(PHOTO_BLOCKS):
        return []
    return [e for e in entries if isinstance(e, dict)]


def _is_db_int(value):
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and SQLITE_MIN_INT <= value <= SQLITE_MAX_INT
    )


def _insert_photo_matches(conn, cup, entries, player_ids):
    mixed = is_mixed_cup(cup)
    created_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    seen_players, seen_rows = set(), set()
    typed_over = {}  # read id -> {player id: the guess}
    for entry in entries:
        player_id, read_id = entry.get("player_id"), entry.get("read_id")
        block, row_index = entry.get("block"), entry.get("row_index")
        # No row, but a guess: the person typed another score over it.
        no_row = row_index is None
        if no_row:
            row_index = entry.get("preselected_row_index")
        if not (_is_db_int(player_id) and _is_db_int(read_id) and _is_db_int(row_index)):
            continue
        if player_id not in player_ids:
            continue
        if mixed != (_is_db_int(block) and block in PHOTO_BLOCKS):
            continue
        if not mixed and block is not None:
            continue
        edition = block_edition(cup, block) if mixed else cup["game_edition"]
        read = conn.execute(
            "SELECT raw_rows_json FROM photo_match_failures "
            "WHERE id = ? AND cup_id = ? AND block IS ? AND edition_used = ? "
            "AND raw_rows_json IS NOT NULL",
            (read_id, cup["id"], block, edition),
        ).fetchone()
        if read is None:
            continue
        rows = json.loads(read["raw_rows_json"])
        if not 0 <= row_index < len(rows):
            continue
        reason = entry.get("preselect_reason")
        if not (isinstance(reason, str) and reason in PRESELECT_REASONS):
            reason = None
        row = rows[row_index]
        if no_row:
            typed_over.setdefault(read_id, {})[player_id] = {
                "row_index": row_index, "character": row["character"],
                "points": row["points"], "reason": reason,
            }
            continue
        # One row per player per screen, and one player per row.
        if (player_id, block) in seen_players or (read_id, row_index) in seen_rows:
            continue
        seen_players.add((player_id, block))
        seen_rows.add((read_id, row_index))
        guess = entry.get("preselected_row_index")
        if not (_is_db_int(guess) and 0 <= guess < len(rows)):
            guess = None
        try:
            conn.execute(
                "INSERT INTO photo_matches (created_at, cup_id, player_id, edition, block, "
                "read_id, row_index, character, position, points, preselected_row_index, "
                "preselect_reason, changed) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    created_at, cup["id"], player_id, edition, block, read_id, row_index,
                    row["character"], row["position"], row["points"], guess, reason,
                    guess is not None and guess != row_index,
                ),
            )
        except (OverflowError, UnicodeEncodeError):
            # A misread value SQLite can't hold. Only this player loses out.
            app.logger.warning("Skipped an unstorable photo match")
    for read_id, guesses in typed_over.items():
        conn.execute(
            "UPDATE photo_match_failures SET typed_over_json = ? WHERE id = ?",
            (json.dumps(guesses, sort_keys=True), read_id),
        )


def record_photo_matches(conn, cup, entries, player_ids):
    """Store who was matched to which scoreboard row, inside the caller's
    cup-completion transaction. Call only once that request has won the
    in_progress → completed transition.

    The browser is trusted only for WHICH row of WHICH logged read each player
    took; the character, position and points come from the read's own logged
    rows, and the read must belong to this cup, block and console. An entry
    that fails any check is skipped. A problem here is rolled back on its own
    savepoint and the cup still lands. The one exception: a disk-level error
    (disk full, I/O) can make SQLite roll back the WHOLE transaction, scores
    included, and that has to raise, or the route would report a cup that was
    never saved.
    """
    if not entries:
        return
    try:
        conn.execute("SAVEPOINT photo_matches")
        try:
            _insert_photo_matches(conn, cup, entries, player_ids)
        except Exception:
            conn.execute("ROLLBACK TO photo_matches")
            raise
        finally:
            conn.execute("RELEASE photo_matches")
    except Exception:
        app.logger.exception("Could not record photo matches")
        if not conn.in_transaction:
            raise


@app.route("/extract-scores", methods=["POST"])
def extract_scores():
    """Extract {position, character, points} rows from a standings photo and
    match them to this cup's players. JSON in, JSON out; never auto-submits.

    Request: {image: <base64>, mime_type: image/jpeg|image/png,
              cup_id: <id>}  — live session form, players/edition from the cup
           or {cup_id: <id>, block: 1|2} — ONE console block of a mixed cup.
              With no `image`, the photo already saved for that block is read
              from the DB (the swap photo, taken during the cup).
           or {edition, player_ids: [...]} — manual /cups/new form.
    Response: {scores: {player_id: points}, ambiguous: [names],
               unmatched_players: [names], raw_rows: [...],
               partial_half: bool, block: 1|2|null,
               likely_characters: {player_id: character|null},
               read_id: <log row id>|null}.

    `partial_half` is True only for a BLOCKLESS mixed-cup request, where the
    photographed screen holds one console's half of the scoring but the field it
    would fill is the cup TOTAL. In that case `scores` is ALWAYS empty — the
    client must not auto-fill — while `raw_rows` is still returned so the
    mapping panel can be used as a reference. A request that names a `block`
    fills that block's own field, so it auto-fills normally.
    """
    if not extraction_enabled():
        return jsonify({"error": "extraction not configured"}), 503

    data, error = json_object_body()
    if error:
        return error

    block, error = parse_photo_block(data)
    if error:
        return error

    mime_type = data.get("mime_type")
    image_b64 = data.get("image")
    stored_photo_id = None
    if image_b64 is None and block is not None:
        # "Read scores from this photo" on the completion page: the image is
        # already on the server (uploaded at the swap), so re-read it there.
        loaded, error = _load_stored_block_photo(data.get("cup_id"), block)
        if error:
            return error
        image_b64, mime_type, stored_photo_id = loaded
    try:
        image_bytes = decode_photo(image_b64, mime_type)
    except InvalidInput as e:
        return jsonify({"error": str(e)}), 400

    edition, players, partial_half, error = _players_for_extraction(data, block)
    if error:
        return error

    # Last gate before the paid call. The client surfaces `error` verbatim, so
    # say what to do about it.
    if _extract_rate_limited(_client_ip()):
        return (
            jsonify(
                {
                    "error": "Too many photo reads in the last few minutes — "
                    "wait a bit and try again."
                }
            ),
            429,
        )

    # Everything the read log needs about this request, gathered up front.
    log_context = {
        "data": data,
        "block": block,
        "stored_photo_id": stored_photo_id,
        "edition": edition,
        "players": players,
        "partial_half": partial_half,
        "image": image_bytes,
        "mime_type": mime_type,
    }
    meta = {}
    try:
        standings = extract_standings(image_b64, mime_type, edition=edition, meta=meta)
    except ExtractionError as e:
        app.logger.exception("Photo score extraction failed")
        body = {"error": "Could not read the photo. Try another shot or enter scores manually."}
        body["read_id"] = _record_photo_read(
            log_context, meta, outcome="extraction_error", error_text=str(e),
            response_body=body,
        )
        return jsonify(body), 502

    # `edition` here is ALWAYS a single base edition — this block's console for a
    # block request, the second half's for a blockless mixed one, the cup's own
    # for a pure cup. The players' likely characters were therefore resolved for
    # exactly one console, which is what keeps a player's OTHER console's
    # character from matching a CPU on this screen.
    diagnostics = {}
    scores, ambiguous, unmatched = match_standings_to_players(
        standings.rows, players, diagnostics=diagnostics
    )
    # Logged BEFORE the partial_half suppression below, so the record shows
    # what the matcher actually concluded even when the response hides it.
    outcome = photo_read_outcome(diagnostics)
    if partial_half:
        # Mixed cup: the photo is one HALF of the cup, so every extracted number
        # is a half total. Auto-filling those would silently record roughly half
        # the true points — they look entirely plausible and nothing downstream
        # can catch it. Suppress the fill SERVER-SIDE (not just in the client)
        # so an old cached photo_score.js can't reintroduce it, and drop the
        # ambiguous/unmatched notes, which describe an auto-fill that no longer
        # happens. raw_rows still ships: the mapping panel stays useful as a
        # read-off-the-photo reference.
        scores, ambiguous, unmatched = {}, [], []
    body = {
        "scores": scores,
        "ambiguous": ambiguous,
        "unmatched_players": unmatched,
        "partial_half": partial_half,
        "block": block,
        "raw_rows": [
            {
                "position": r.position,
                "character": r.character,
                "points": r.points,
                "is_highlighted": bool(r.is_highlighted),
            }
            for r in standings.rows
        ],
        "likely_characters": {
            p["player_id"]: p["likely_character"] for p in players
        },
    }
    # Logged without its own read_id, which only exists once the row does.
    body["read_id"] = _record_photo_read(
        log_context, meta, outcome=outcome, rows=standings.rows,
        diagnostics=diagnostics, response_body=body,
    )
    return jsonify(body)



# --- Line Finder (read-only) ---
#
# "How many points should the second player get at the start of a cup for it
# to be a coin flip?" — per format, with the evidence. All the math lives in
# line_finder.py; these routes only validate the query string, load the pair
# and serialise. Both sit behind the password gate like every other page
# (nothing here is in GATE_EXEMPT_PATHS), and there is no write path.


_HALF_LIFE_RE = re.compile(r"[0-9]{1,6}")


def parse_line_finder_params(args):
    """Validate the Line Finder query string — strictly.

    half_life: ASCII digits only, 14..365, or the exact literal "none"/"all"
    for unweighted (default 90). two_player: exactly "0"/"1" (default 0).
    actual/fitted: exactly "0"/"1" (default 1) — view-only flags the page
    reads back so a shared URL opens the same way. An EMPTY value means the
    default; anything else ("+14", " 90", "1_5", non-ASCII digits, "yes")
    raises InvalidInput (-> 400, never a 500).
    """
    raw = args.get("half_life") or ""
    if raw == "":
        half_life = DEFAULT_HALF_LIFE
    elif raw in ("none", "all"):
        half_life = None
    elif _HALF_LIFE_RE.fullmatch(raw):
        half_life = int(raw)
        if not (MIN_HALF_LIFE <= half_life <= MAX_HALF_LIFE):
            raise InvalidInput(
                f"half_life must be between {MIN_HALF_LIFE} and {MAX_HALF_LIFE} days, or 'none'."
            )
    else:
        raise InvalidInput("half_life must be a whole number of days, or 'none'.")
    flags = {}
    for name, default in (("two_player", False), ("actual", True), ("fitted", True)):
        value = args.get(name) or ""
        if value == "":
            flags[name] = default
        elif value in ("0", "1"):
            flags[name] = value == "1"
        else:
            raise InvalidInput(f"{name} must be 0 or 1.")
    return {"half_life": half_life, **flags}


def _line_finder_json(payload, status=200):
    """JSON response that is never cached: the numbers change with every cup
    and the page sits behind a session cookie (defence in depth behind the
    Cloudflare edge)."""
    resp = jsonify(payload)
    resp.status_code = status
    resp.headers["Cache-Control"] = "no-store"
    return resp


def _load_line_finder_pair():
    names = line_finder_players()
    conn = get_connection()
    try:
        return names, load_pair(conn, names)
    finally:
        conn.close()


@app.route("/line-finder")
def line_finder():
    try:
        params = parse_line_finder_params(request.args)
    except InvalidInput as e:
        # Same no-store posture as every other Line Finder response, 400s
        # included (abort() would bypass the header).
        err = BadRequest(description=str(e)).get_response()
        err.headers["Cache-Control"] = "no-store"
        return err
    names, pair = _load_line_finder_pair()
    resp = make_response(
        render_template(
            "line_finder.html",
            params=params,
            player_a=names[0],
            player_b=names[1],
            pair_available=pair is not None,
        )
    )
    # Same posture as the JSON: the page embeds the pair's names and the
    # current controls, and sits behind a session cookie — never cache it.
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/line-finder/data")
def line_finder_data():
    try:
        params = parse_line_finder_params(request.args)
    except InvalidInput as e:
        return _line_finder_json({"error": str(e)}, 400)
    names, pair = _load_line_finder_pair()
    if pair is None:
        return _line_finder_json(
            {
                "available": False,
                "players": {"a": names[0], "b": names[1]},
                "message": (
                    f"Line Finder needs players named {names[0]!r} and {names[1]!r} "
                    f"— one of them isn't in the players list."
                ),
            }
        )
    data = line_finder_compute(
        pair["cups"],
        half_life=params["half_life"],
        two_player=params["two_player"],
        today=datetime.now(timezone.utc).date(),
        players=pair["players"],
        line_changes=pair["line_changes"],
        stored_line=pair["stored_line"],
    )
    return _line_finder_json(data)


if __name__ == "__main__":
    staging = "--staging" in sys.argv
    db_path_override = resolve_db_path(staging, os.environ)
    if db_path_override is not None:
        os.environ["DB_PATH"] = db_path_override
    mode = "STAGING" if staging else "prod"
    debug = os.environ.get("FLASK_DEBUG") == "1"
    # In debug mode, Flask's reloader runs this file twice — once in the
    # parent (watcher) and once in the child (actual server). Only init the
    # DB in the child to avoid double backups.
    is_reloader_parent = debug and os.environ.get("WERKZEUG_RUN_MAIN") is None
    if not is_reloader_parent:
        print(f"[{mode}] Using DB at {get_db_path()}", flush=True)
        init_db()
    app.run(host="0.0.0.0", port=8080, debug=debug)

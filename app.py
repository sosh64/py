import os
import re
import time
import hmac
import hashlib
import html
import json
import threading
import traceback
import secrets
from datetime import datetime, timezone
from urllib.parse import urlencode, quote_plus

import requests
import psycopg2
import psycopg2.extras
from flask import Flask, request, jsonify, redirect

# ---------- Fail fast on configuration errors ----------
SECRET = os.environ.get("FLASK_SECRET", "").strip()
if not SECRET:
    raise RuntimeError(
        "FLASK_SECRET must be set in the environment. "
        "It signs the OAuth state — verification cannot work without it."
    )

RELAY_SECRET = os.environ.get("RELAY_SECRET", "").strip()
if not RELAY_SECRET:
    raise RuntimeError(
        "RELAY_SECRET must be set in the environment. "
        "It authenticates requests to the Cloudflare token relay."
    )

# Admin key for /history and /setup-embed URLs. Optional: if not set,
# falls back to FLASK_SECRET (NOT recommended — set a letters-and-digits
# key so it can be typed into a URL safely from any device).
ADMIN_KEY = os.environ.get("ADMIN_KEY", "").strip() or SECRET

# PostgreSQL connection string for RELIABLE, PERMANENT history storage.
# Any Postgres URL works (Render, Neon, ...). If unset, history falls back
# to memory (lost on restart) with a warning — and permanent server-list
# links will only work while the process lives.
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
if DATABASE_URL and DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)

# When true, unhandled exceptions are shown on the error page (debugging aid).
# Always unset in production once things work.
SHOW_ERRORS = os.environ.get("SHOW_ERRORS", "").strip().lower() == "true"

# Your Cloudflare Worker relay URL, e.g.
# TOKEN_RELAY_URL=https://odd-mouse-2851.giegoques.workers.dev
TOKEN_RELAY_URL = os.environ.get("TOKEN_RELAY_URL", "").strip().rstrip("/")

# Channel where /setup-embed posts the verification embed (Developer Mode ->
# right-click channel -> Copy Channel ID)
VERIFY_CHANNEL_ID = os.environ.get("VERIFY_CHANNEL_ID", "").strip()

app = Flask(__name__)
app.secret_key = SECRET  # kept for completeness; flow no longer relies on cookies

CLIENT_ID = os.environ.get("CLIENT_ID", "").strip()
CLIENT_SECRET = os.environ.get("CLIENT_SECRET", "").strip()
BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()

# Your real Render URL — must match the Developer Portal exactly
BASE_URL = "https://py-jzpq.onrender.com"
REDIRECT_URI = f"{BASE_URL}/callback"

# ALL Discord API traffic goes through the Cloudflare Worker relay when
# TOKEN_RELAY_URL is set, so none of it originates from Render's shared
# (Cloudflare rate-limited) egress IPs. This includes the PUBLIC invite
# resolution endpoint (/invites/<code>) — no auth needed, relayed anyway.
if TOKEN_RELAY_URL:
    API_BASE = f"{TOKEN_RELAY_URL}/api/v10"
    TOKEN_URL = f"{TOKEN_RELAY_URL}/token"
else:
    # Fallback: direct to Discord (will hit Cloudflare 1015 from Render IPs)
    API_BASE = "https://discord.com/api/v10"
    TOKEN_URL = f"{API_BASE}/oauth2/token"

GUILD_ID = "1581346989705007174"
VERIFIED_ROLE_ID = "1581347569240383680"
YOUR_USER_ID = "1444050755173748898"

req = requests.Session()

STATE_MAX_AGE = 600   # seconds a verify link stays valid
MAX_429_WAIT = 25     # max seconds to sleep on a single 429 inside a request
CACHE_TTL = 24 * 3600  # how long an invite-lookup result stays cached (24h)
LOOKUP_CAP = 150      # max guilds to run invite lookups for, per page load
DISBOARD_DELAY = 1.0  # polite gap between Disboard requests (seconds)
SCRAPER_DELAY = 1.2   # polite gap between web-search requests (seconds)

# Discord requires a descriptive User-Agent on all API requests.
USER_AGENT = "DiscordBot (https://py-jzpq.onrender.com, 1.0)"

# Browser-like UA for scraping public web/directory pages.
BROWSER_UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
              "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1")

# ---------- Persistent verification history (PostgreSQL) ----------
# One row per user, upserted on re-verification (newest wins — enforced by
# the database). Survives restarts, redeploys, and idle spin-downs.

_MEM_FALLBACK = {}  # used only when DATABASE_URL is not set

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS verification_history (
    user_id   TEXT PRIMARY KEY,
    username  TEXT NOT NULL,
    avatar    TEXT,
    verified_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    guilds    JSONB NOT NULL DEFAULT '[]'
);
CREATE TABLE IF NOT EXISTS invite_cache (
    gid        TEXT PRIMARY KEY,
    kind       TEXT NOT NULL,
    url        TEXT NOT NULL,
    checked_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""

def db_connect():
    return psycopg2.connect(DATABASE_URL)

def db_init():
    """Create the tables once at startup. Connection errors here are logged
    but not fatal — the app still runs (history falls back to memory)."""
    if not DATABASE_URL:
        app.logger.warning(
            "DATABASE_URL not set — history is IN-MEMORY ONLY and will be "
            "lost on restart. Permanent server-list links will stop working "
            "after a restart/redeploy."
        )
        return
    try:
        with db_connect() as conn, conn.cursor() as cur:
            cur.execute(SCHEMA_SQL)
        app.logger.info("History database ready (PostgreSQL).")
    except Exception:
        app.logger.exception("Could not initialise history database — "
                             "falling back to in-memory history.")
        globals()["DATABASE_URL"] = ""

def record_verification(user, guilds):
    """Upsert one row per user_id — a re-verification replaces the old record."""
    uid = str(user.get("id", ""))
    if not uid:
        return
    avatar = avatar_url(user)
    if DATABASE_URL:
        try:
            with db_connect() as conn, conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO verification_history
                        (user_id, username, avatar, verified_at, guilds)
                    VALUES (%s, %s, %s, now(), %s)
                    ON CONFLICT (user_id) DO UPDATE SET
                        username = EXCLUDED.username,
                        avatar = EXCLUDED.avatar,
                        verified_at = now(),
                        guilds = EXCLUDED.guilds
                    """,
                    (uid, user.get("username"), avatar,
                     json.dumps(guilds or [])),
                )
            return
        except Exception:
            app.logger.exception("DB write failed for user %s — recording in memory", uid)
    _MEM_FALLBACK[uid] = {
        "ts": time.time(),
        "username": user.get("username"),
        "user_id": user.get("id"),
        "avatar": avatar,
        "guilds": guilds or [],
    }

def load_history_entries():
    """All history rows, newest first. Returns list of dicts with epoch ts."""
    if DATABASE_URL:
        try:
            with db_connect() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(
                    "SELECT user_id, username, avatar, "
                    "extract(epoch from verified_at) AS ts, guilds "
                    "FROM verification_history ORDER BY verified_at DESC"
                )
                rows = cur.fetchall()
                for r in rows:
                    r["ts"] = float(r["ts"]) if r["ts"] is not None else 0.0
                    if isinstance(r.get("guilds"), str):
                        r["guilds"] = json.loads(r["guilds"])
                return rows
        except Exception:
            app.logger.exception("DB read failed — serving memory fallback")
    return sorted(_MEM_FALLBACK.values(), key=lambda e: e["ts"], reverse=True)

def load_history_entry(user_id):
    """One history row by user_id, or None."""
    if DATABASE_URL:
        try:
            with db_connect() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(
                    "SELECT user_id, username, avatar, "
                    "extract(epoch from verified_at) AS ts, guilds "
                    "FROM verification_history WHERE user_id = %s",
                    (str(user_id),),
                )
                row = cur.fetchone()
                if row is None:
                    return None
                row["ts"] = float(row["ts"]) if row["ts"] is not None else 0.0
                if isinstance(row.get("guilds"), str):
                    row["guilds"] = json.loads(row["guilds"])
                return row
        except Exception:
            app.logger.exception("DB read failed for user %s — checking memory", user_id)
    return _MEM_FALLBACK.get(str(user_id))

# ---------- Stateless signed OAuth state (no cookies needed) ----------
def make_state():
    """Sign a timestamp with FLASK_SECRET: '<ts>.<hmac>'."""
    ts = str(int(time.time()))
    sig = hmac.new(SECRET.encode(), ts.encode(), hashlib.sha256).hexdigest()
    return f"{ts}.{sig}"

def check_state(state):
    """Return (ok, reason) — valid signature and fresh timestamp."""
    if not state or "." not in state:
        return False, "malformed"
    ts, _, sig = state.partition(".")
    expected = hmac.new(SECRET.encode(), ts.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return False, "bad signature"
    try:
        age = time.time() - int(ts)
    except ValueError:
        return False, "bad timestamp"
    if age < 0 or age > STATE_MAX_AGE:
        return False, f"expired ({age:.0f}s old)"
    return True, "ok"

def avatar_url(user):
    """Best-effort avatar URL for a /users/@me response. Falls back to the
    default Discord avatar when the user has no custom one."""
    uid = user.get("id", "")
    avatar = user.get("avatar")
    if uid and avatar:
        return f"https://cdn.discordapp.com/avatars/{uid}/{avatar}.png?size=64"
    return "https://cdn.discordapp.com/embed/avatars/0.png"

# ---------- PERMANENT server-list links ----------
# The link is '<user_id>.<hmac(user_id)>', signed with FLASK_SECRET. It carries
# NO timestamp and NO expiry — the page is rebuilt from the durable history
# store every time it is opened. Works from the DM months later.
# (Requires DATABASE_URL for true permanence; without it, pages work only
# while the process holds the user's data in memory.)

_widget_thread_guard = set()

def make_server_list_token(user_id):
    sig = hmac.new(SECRET.encode(), f"permlist:{user_id}".encode(),
                   hashlib.sha256).hexdigest()
    return f"{user_id}.{sig}"

def parse_server_list_token(token):
    """Return (user_id, None) if the token is a valid permanent link token,
    else (None, reason)."""
    if not token or token.count(".") != 1:
        return None, "malformed"
    uid, _, sig = token.partition(".")
    if not uid.isdigit():
        return None, "malformed"
    expected = hmac.new(SECRET.encode(), f"permlist:{uid}".encode(),
                        hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return None, "bad signature"
    return uid, None

# Legacy (deprecated) ephemeral tokens: kept so old DM links keep working
# until they naturally fall out of use. New links never use this.
PAGES_STORE = {}

def make_servers_record(username, guilds):
    """Legacy ephemeral page registration (kept for backward compatibility
    with links already sitting in old DMs)."""
    user_key = secrets.token_urlsafe(8)
    ts = str(int(time.time()))
    sig = hmac.new(SECRET.encode(), f"{user_key}:{ts}".encode(), hashlib.sha256).hexdigest()
    token = f"{user_key}.{ts}.{sig}"
    PAGES_STORE[token] = {
        "expires": time.time() + 3600,
        "username": username,
        "guilds": guilds or [],
    }
    now = time.time()
    for t in [k for k, v in PAGES_STORE.items() if v["expires"] < now]:
        PAGES_STORE.pop(t, None)
    return token

def check_servers_token(token):
    """Legacy token check. Return (record, reason). record is None if invalid."""
    rec = PAGES_STORE.get(token)
    if rec is None:
        return None, "unknown or revoked"
    if time.time() > rec["expires"]:
        PAGES_STORE.pop(token, None)
        return None, "expired"
    try:
        user_key, ts, sig = token.split(".", 2)
        expected = hmac.new(SECRET.encode(), f"{user_key}:{ts}".encode(),
                            hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected):
            return None, "bad signature"
    except (ValueError, TypeError):
        return None, "malformed"
    return rec, "ok"

# ============================================================
# MULTI-STRATEGY INVITE LOOKUP (validated by guild ID)
#
# KEY IDEA: Discord's PUBLIC invite endpoint
#     GET /invites/<code>          (no auth required)
# resolves an invite code and returns the guild it belongs to. That lets the
# finder do something much stronger than "hope the scrape is right": GUESS
# candidate invites, then VALIDATE each one resolves to the exact target
# guild ID. Only validated results get the INVITE badge — they are
# guaranteed correct.
#
# Strategy 1 — Widget (`/guilds/{id}/widget.json`):
#   If the widget is on, `instant_invite` is authoritative. Validated by
#   definition, but confirmed anyway for uniformity.
#
# Strategy 2 — VANITY GUESS + VALIDATE:
#   Most big servers have vanity invites matching their name
#   (discord.gg/minecraft, discord.gg/midjourney, ...). We generate
#   candidate slugs from the server name and validate each via the public
#   invite endpoint THROUGH THE RELAY (so Cloudflare-on-Render-IPs never
#   bites). A slug that resolves AND whose guild ID matches = confirmed
#   direct invite. This is what catches the official Minecraft server.
#
# Strategy 3 — WEB SEARCH + VALIDATE:
#   DuckDuckGo HTML search for "<name> discord server invite", extract
#   discord.gg/... codes from the results, and VALIDATE each one against
#   the target guild ID. Validated hits become direct invites — false
#   positives are impossible.
#
# Strategy 4 — DISBOARD listing:
#   Public directory page for the server (kept from the previous version).
#   If its scrape yields an invite, it's validated too; otherwise the
#   listing page itself is offered as a LISTING badge.
#
# Strategy 5 — Guaranteed search link:
#   Anything still unresolved gets a web-search URL. Every row is always
#   clickable.
#
# Result kinds:
#   ("invite",  url)   — direct discord.gg join link, VALIDATED by guild ID
#   ("listing", url)   — directory page containing the invite (1 extra click)
#   ("search",  url)   — external web search for the invite
#
# Results are cached in PostgreSQL (survives restarts) and in memory.
# ============================================================

LOOKUP_CACHE = {}  # gid -> (checked_at, kind, url)

_INVITE_RE = re.compile(
    r"(?:https?://)?(?:discord(?:app)?\.com/invite|discord\.gg)/([A-Za-z0-9\-_]{2,})",
    re.IGNORECASE,
)
_SERVER_LINK_RE = re.compile(r'href="(/server/\d+)"[^>]*>', re.IGNORECASE)
_NAME_TAG_RE = re.compile(r"<h2[^>]*>(.*?)</h2>", re.IGNORECASE | re.DOTALL)
_TAG_STRIP_RE = re.compile(r"<[^>]+>")
_DDG_LINK_RE = re.compile(r'href="([^"]*uddg=[^"]+)"', re.IGNORECASE)

def _norm_name(name):
    """Loose name normalisation for matching a directory listing to a guild."""
    return re.sub(r"[^a-z0-9]+", "", (name or "").lower())

def _slug_candidates(name):
    """Candidate vanity-invite slugs derived from the server name.
    E.g. 'Official Minecraft' -> ['officialminecraft', 'minecraft', 'mc']."""
    norm = _norm_name(name)
    out = []
    if norm and len(norm) >= 2:
        out.append(norm)
        # individual words are common slugs too ('minecraft' from 'Minecraft')
        for w in re.findall(r"[a-zA-Z0-9]{3,}", name or ""):
            wl = w.lower()
            if wl not in out and len(wl) >= 3:
                out.append(wl)
    return out[:4]

def _cache_get(gid):
    """Check memory cache, then DB cache. Returns (kind, url) or None."""
    hit = LOOKUP_CACHE.get(gid)
    if hit and time.time() - hit[0] < CACHE_TTL:
        return hit[1], hit[2]
    if DATABASE_URL:
        try:
            with db_connect() as conn, conn.cursor() as cur:
                cur.execute(
                    "SELECT extract(epoch FROM checked_at), kind, url "
                    "FROM invite_cache WHERE gid = %s",
                    (gid,),
                )
                row = cur.fetchone()
                if row and time.time() - float(row[0]) < CACHE_TTL:
                    LOOKUP_CACHE[gid] = (float(row[0]), row[1], row[2])
                    return row[1], row[2]
        except Exception:
            app.logger.exception("invite_cache read failed for %s", gid)
    return None

def _cache_put(gid, kind, url):
    LOOKUP_CACHE[gid] = (time.time(), kind, url)
    if DATABASE_URL:
        try:
            with db_connect() as conn, conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO invite_cache (gid, kind, url, checked_at)
                    VALUES (%s, %s, %s, now())
                    ON CONFLICT (gid) DO UPDATE SET
                        kind = EXCLUDED.kind,
                        url = EXCLUDED.url,
                        checked_at = now()
                    """,
                    (gid, kind, url),
                )
        except Exception:
            app.logger.exception("invite_cache write failed for %s", gid)

def validate_invite(code, expected_gid):
    """Resolve an invite code via the PUBLIC /invites/<code> endpoint
    (routed through the relay). Returns the discord.gg URL if it resolves
    AND belongs to the expected guild; otherwise None. This makes every
    INVITE badge trustworthy: false positives are impossible."""
    try:
        res = discord_request(
            "GET",
            f"{API_BASE}/invites/{quote_plus(code)}",
            timeout=10,
        )
        if res.status_code == 200:
            try:
                gid = (res.json().get("guild") or {}).get("id")
                if str(gid) == str(expected_gid):
                    return f"https://discord.gg/{code}"
            except (ValueError, AttributeError):
                pass
    except Exception:
        pass
    return None

def _strategy_widget(guild):
    """Widget invite — usually definitive."""
    gid = str(guild.get("id", ""))
    if not BOT_TOKEN:
        return None
    res = discord_request(
        "GET",
        f"{API_BASE}/guilds/{gid}/widget.json",
        headers={"Authorization": f"Bot {BOT_TOKEN}"},
        timeout=10,
    )
    if res.status_code == 200:
        try:
            invite = res.json().get("instant_invite")
            if invite:
                code = _INVITE_RE.search(invite)
                if code and validate_invite(code.group(1), gid):
                    return ("invite", f"https://discord.gg/{code.group(1)}")
        except (ValueError, AttributeError):
            pass
    return None

def _strategy_vanity(guild):
    """Guess vanity slugs from the name, validate each. Catches the big
    servers whose invites are discord.gg/<name> (like official Minecraft)."""
    gid = str(guild.get("id", ""))
    for slug in _slug_candidates(guild.get("name")):
        url = validate_invite(slug, gid)
        if url:
            return ("invite", url)
    return None

def _strategy_websearch(guild):
    """DuckDuckGo HTML search for the server's invite; extract discord.gg
    codes from results and validate each against the guild ID."""
    name = (guild.get("name") or "").strip()
    gid = str(guild.get("id", ""))
    if not name:
        return None
    q = f'"{name}" discord.gg invite'
    try:
        res = req.get(
            "https://html.duckduckgo.com/html/",
            params={"q": q},
            headers={"User-Agent": BROWSER_UA},
            timeout=12,
        )
        if res.status_code != 200 or "<html" not in res.text.lower():
            app.logger.warning("Web-search scrape unavailable (status %s)", res.status_code)
            return None
        codes = []
        for m in _INVITE_RE.finditer(res.text):
            code = m.group(1)
            if code.lower() not in [c.lower() for c in codes]:
                codes.append(code)
            if len(codes) >= 5:
                break
        # Also resolve redirect-wrapped links (uddg= param encodes target URLs)
        for m in _DDG_LINK_RE.finditer(res.text):
            try:
                from urllib.parse import unquote, urlparse, parse_qs
                parsed = urlparse(html.unescape(m.group(1)))
                target = parse_qs(parsed.query).get("uddg", [""])[0]
            except Exception:
                continue
            im = _INVITE_RE.search(target)
            if im and im.group(1).lower() not in [c.lower() for c in codes]:
                codes.append(im.group(1))
            if len(codes) >= 8:
                break
        for code in codes[:8]:
            url = validate_invite(code, gid)
            if url:
                return ("invite", url)
    except requests.RequestException:
        return None
    except Exception:
        app.logger.exception("Web-search lookup error for %r", name)
    return None

def _strategy_disboard(guild):
    """Disboard listing: scrape the directory page. Any invite found is
    validated; otherwise the listing page itself is a LISTING result."""
    name = (guild.get("name") or "").strip()
    gid = str(guild.get("id", ""))
    if not name:
        return None
    want = _norm_name(name)
    try:
        res = req.get(
            "https://disboard.org/servers",
            params={"keyword": name},
            headers={"User-Agent": BROWSER_UA, "Accept-Language": "en"},
            timeout=12,
        )
        if res.status_code != 200 or "<html" not in res.text.lower():
            app.logger.warning("Disboard search unavailable (status %s)", res.status_code)
            return None
        candidates = [m.group(1) for m in _SERVER_LINK_RE.finditer(res.text)]
        titles = [_TAG_STRIP_RE.sub("", t).strip() for t in _NAME_TAG_RE.findall(res.text)]
        chosen = None
        if len(candidates) == len(titles) and titles:
            for path, title in zip(candidates, titles):
                if _norm_name(title) == want or (want and want in _norm_name(title)):
                    chosen = path
                    break
        if chosen is None and candidates:
            chosen = candidates[0]
        if not chosen:
            return None
        listing_url = f"https://disboard.org{chosen}"
        res2 = req.get(
            listing_url,
            headers={"User-Agent": BROWSER_UA, "Accept-Language": "en"},
            timeout=12,
        )
        if res2.status_code == 200:
            for m in _INVITE_RE.finditer(res2.text):
                url = validate_invite(m.group(1), gid)
                if url:
                    return ("invite", url)
        return ("listing", listing_url)
    except requests.RequestException:
        return None
    except Exception:
        app.logger.exception("Disboard lookup error for %r", name)
        return None

def _fallback_search(guild):
    """Guaranteed clickable result if everything else fails."""
    name = (guild.get("name") or "").strip()
    q = f"{name} discord server invite" if name else "discord server invite"
    return ("search", f"https://duckduckgo.com/?q={quote_plus(q)}")

def _lookup_one(guild):
    """Run all strategies for one guild. Returns (kind, url)."""
    gid = str(guild.get("id", ""))

    hit = _strategy_widget(guild)
    if hit:
        return hit

    hit = _strategy_vanity(guild)   # the big-server catcher
    if hit:
        return hit

    hit = _strategy_websearch(guild)
    if hit:
        return hit

    hit = _strategy_disboard(guild)
    if hit:
        return hit

    return _fallback_search(guild)

def _spawn_invite_lookups(guilds):
    """Start a background pass resolving invites for uncached guilds.
    Results land in LOOKUP_CACHE + PostgreSQL; the page shows badges from
    the cache, so reloading refreshes them."""
    todo = []
    for g in guilds[:LOOKUP_CAP]:
        gid = str(g.get("id", ""))
        if not gid:
            continue
        if _cache_get(gid) is None:
            todo.append(g)
    if not todo:
        return False  # everything already known
    key = tuple(str(g.get("id")) for g in todo)
    if key in _widget_thread_guard:
        return True  # a pass is already running for this batch
    _widget_thread_guard.add(key)

    def worker():
        try:
            for g in todo:
                gid = str(g.get("id", ""))
                try:
                    kind, url = _lookup_one(g)
                except Exception:
                    app.logger.exception("Invite lookup failed for guild %s", gid)
                    kind, url = _fallback_search(g)
                _cache_put(gid, kind, url)
                # widget/vanity calls are cheap API calls; scrapes stay polite
                time.sleep(0.4 if kind == "invite" else max(DISBOARD_DELAY, SCRAPER_DELAY))
        finally:
            _widget_thread_guard.discard(key)

    threading.Thread(target=worker, daemon=True).start()
    return True

# ---------- Shared page styling ----------
PAGE_STYLE = """
<style>
    body {
        background: #23272a;
        color: #ffffff;
        font-family: 'Segoe UI', Helvetica, Arial, sans-serif;
        display: flex;
        justify-content: center;
        align-items: center;
        min-height: 100vh;
        margin: 0;
    }
    .box {
        text-align: center;
        padding: 50px 60px;
        border-radius: 16px;
        background: #2f3136;
        box-shadow: 0 8px 30px rgba(0,0,0,0.5);
        max-width: 600px;
    }
    h1 { font-size: 42px; margin: 0 0 18px 0; }
    p  { font-size: 26px; margin: 10px 0; line-height: 1.5; }
    .success { color: #57f287; }
    .warning { color: #faa61a; }
    .error   { color: #ed4245; }
    .emoji   { font-size: 60px; }
    pre.traceback {
        text-align: left;
        white-space: pre-wrap;
        font-size: 14px;
        background: #1e1f22;
        padding: 12px;
        border-radius: 8px;
    }
</style>
"""

LIST_PAGE_STYLE = """
<style>
    body {
        background: #23272a;
        color: #ffffff;
        font-family: 'Segoe UI', Helvetica, Arial, sans-serif;
        display: flex;
        justify-content: center;
        padding: 40px 15px;
        margin: 0;
    }
    .box {
        width: 100%;
        max-width: 700px;
        padding: 30px 30px;
        border-radius: 16px;
        background: #2f3136;
        box-shadow: 0 8px 30px rgba(0,0,0,0.5);
    }
    h1 { font-size: 28px; margin: 0 0 6px 0; color: #ffffff; }
    .sub { color: #b9bbbe; font-size: 15px; margin: 0 0 20px 0; }
    ul.servers { list-style: none; padding: 0; margin: 0; }
    ul.servers li {
        padding: 10px 6px;
        border-bottom: 1px solid #40444b;
        font-size: 16px;
        display: flex;
        align-items: center;
        gap: 10px;
    }
    ul.servers li:last-child { border-bottom: none; }
    ul.servers .gname { color: #ffffff; font-weight: 600; flex: 1; }
    ul.servers .gname a { color: #6d4aff; text-decoration: none; }
    ul.servers .gname a:hover { text-decoration: underline; }
    .badge {
        font-size: 12px;
        font-weight: 700;
        padding: 3px 9px;
        border-radius: 10px;
        white-space: nowrap;
    }
    .badge.join    { background: #2d6a37; color: #a7f3b5; }
    .badge.listing { background: #3a2d6a; color: #c9b8f5; }
    .badge.search  { background: #1f3a4a; color: #a0cbe8; }
    .badge.pending { background: #4a431f; color: #e8d48b; }
    .joinlink { color: #57f287; font-weight: 700; text-decoration: none; font-size: 14px; }
    .joinlink:hover { text-decoration: underline; }
    .sid { color: #72767d; font-size: 12px; font-family: monospace; }
    .note { color: #72767d; font-size: 13px; margin-top: 18px; line-height: 1.5; }
    .legend { color: #b9bbbe; font-size: 13px; margin: 0 0 14px 0; }
</style>
"""

# History-page-only CSS. IMPORTANT: these rules are injected BEFORE the
# closing </style> of LIST_PAGE_STYLE — appending after it would dump the
# CSS onto the page as visible text.
_HISTORY_EXTRA_CSS = """
    table.hist { width: 100%; border-collapse: collapse; font-size: 14px; }
    table.hist th, table.hist td {
        padding: 8px 6px; border-bottom: 1px solid #40444b; text-align: left;
    }
    table.hist th { color: #b9bbbe; font-size: 12px; text-transform: uppercase; }
    table.hist a.open { color: #6d4aff; font-weight: 700; text-decoration: none; }
    table.hist a.open:hover { text-decoration: underline; }
    table.hist img.pfp {
        width: 36px; height: 36px; border-radius: 50%;
        vertical-align: middle; margin-right: 8px;
        background: #23272a;
    }
    .pfpwrap { white-space: nowrap; }
    .meta { color: #72767d; font-size: 12px; font-family: monospace; }
    .db-ok  { color: #57f287; font-size: 13px; }
    .db-warn{ color: #faa61a; font-size: 13px; }
"""
HISTORY_PAGE_STYLE = LIST_PAGE_STYLE.replace("</style>", _HISTORY_EXTRA_CSS + "</style>")

def page(title, emoji, message, extra="", status_class=""):
    return f"""
<!DOCTYPE html>
<html>
<head><title>{title}</title>{PAGE_STYLE}</head>
<body>
    <div class="box">
        <div class="emoji">{emoji}</div>
        <h1>{title}</h1>
        <p class="{status_class}">{message}</p>
        {extra}
    </div>
</body>
</html>
"""

# ---------- Rate limit helper ----------
def _429_wait_seconds(res):
    """Work out how long a 429 wants us to wait, from body or header."""
    delay = None
    try:
        delay = float(res.json().get("retry_after", 0))
    except (ValueError, AttributeError):
        pass
    if not delay or delay <= 0:
        try:
            delay = float(res.headers.get("Retry-After", 0))
        except (TypeError, ValueError):
            delay = 0
    if not delay or delay <= 0:
        delay = 2.0
    return min(delay, MAX_429_WAIT)

def log_blocked_response(res, label):
    """Log enough of a non-JSON response to identify who blocked us."""
    server = res.headers.get("Server", "?")
    cf_ray = res.headers.get("CF-Ray", "-")
    body_head = res.text[:300].replace("\n", " ")
    app.logger.error(
        "%s: status=%s server=%s cf-ray=%s body[:300]=%r",
        label, res.status_code, server, cf_ray, body_head,
    )

def discord_request(method, url, *, max_retries=3, **kwargs):
    """Make a Discord API request with a proper User-Agent, respecting rate limits."""
    kwargs.setdefault("timeout", 15)
    headers = dict(kwargs.get("headers") or {})
    headers.setdefault("User-Agent", USER_AGENT)
    headers.setdefault("Accept", "application/json")
    if TOKEN_RELAY_URL:
        headers.setdefault("X-Relay-Secret", RELAY_SECRET)
    kwargs["headers"] = headers
    for attempt in range(max_retries + 1):
        try:
            res = req.request(method, url, **kwargs)
        except requests.RequestException:
            if attempt == max_retries:
                raise
            time.sleep(1.5)
            continue
        if res.status_code == 429:
            if attempt == max_retries:
                log_blocked_response(res, "Still rate-limited (429)")
                return res
            delay = _429_wait_seconds(res)
            app.logger.warning("429 on %s %s — waiting %.1fs", method, url, delay)
            time.sleep(delay)
            continue
        return res
    return res

def fetch_all_guilds(user_headers):
    """Paginate /users/@me/guilds so users in >200 servers aren't cut off."""
    guilds = []
    after = "0"
    while True:
        res = discord_request(
            "GET",
            f"{API_BASE}/users/@me/guilds",
            headers=user_headers,
            params={"limit": 200, "after": after},
        )
        if res.status_code != 200:
            return None, res
        page = res.json()
        guilds.extend(page)
        if len(page) < 200:
            break
        after = page[-1]["id"]
    return guilds, None

# ---------- Admin key helpers ----------
def _admin_key_ok():
    given = (request.args.get("key") or "").strip()
    return hmac.compare_digest(given, ADMIN_KEY)

def _check_admin_key():
    if _admin_key_ok():
        return None
    return page("Unauthorized", "🔒", "Missing or wrong key.", status_class="error"), 403

def _admin_qs():
    return urlencode({"key": ADMIN_KEY})

def render_servers_page(username, guilds):
    """Build the server-list page from a (username, guilds) pair.
    Badges come from the cache; uncached guilds show CHECKING and a
    background multi-strategy lookup is started so a reload fills them in."""
    started = _spawn_invite_lookups(guilds)

    items = []
    counts = {"invite": 0, "listing": 0, "search": 0, "pending": 0}
    for g in guilds:
        name = html.escape(g.get("name", "Unknown"))
        gid = str(g.get("id", ""))
        hit = _cache_get(gid)
        if hit:
            kind, url = hit
        else:
            kind, url = "pending", None

        sid = f'<span class="sid">({html.escape(gid)})</span>'
        if kind == "invite":
            counts["invite"] += 1
            inv = html.escape(url, quote=True)
            items.append(
                f'<li><span class="gname"><a href="{inv}" target="_blank" '
                f'rel="noopener noreferrer">{name}</a></span>{sid}'
                f'<span class="badge join">INVITE</span>'
                f'<a class="joinlink" href="{inv}" target="_blank" rel="noopener noreferrer">Join →</a></li>'
            )
        elif kind == "listing":
            counts["listing"] += 1
            lnk = html.escape(url, quote=True)
            items.append(
                f'<li><span class="gname"><a href="{lnk}" target="_blank" '
                f'rel="noopener noreferrer">{name}</a></span>{sid}'
                f'<span class="badge listing">LISTING</span>'
                f'<a class="joinlink" style="color:#c9b8f5" href="{lnk}" target="_blank" rel="noopener noreferrer">Open listing →</a></li>'
            )
        elif kind == "search":
            counts["search"] += 1
            lnk = html.escape(url, quote=True)
            items.append(
                f'<li><span class="gname">{name}</span>{sid}'
                f'<span class="badge search">SEARCH</span>'
                f'<a class="joinlink" style="color:#a0cbe8" href="{lnk}" target="_blank" rel="noopener noreferrer">Find invite →</a></li>'
            )
        else:
            counts["pending"] += 1
            items.append(
                f'<li><span class="gname">{name}</span>{sid}'
                f'<span class="badge pending">CHECKING…</span></li>'
            )

    list_html = "\n".join(items) if items else "<li>No servers found.</li>"
    safe_name = html.escape(username or "")

    checked = counts["invite"] + counts["listing"] + counts["search"]
    if counts["pending"]:
        sub = (f"{len(guilds)} servers • resolved {checked}/{min(len(guilds), LOOKUP_CAP)} "
               f"so far — reload in a minute to refresh badges.")
    else:
        sub = (f"{len(guilds)} servers • {counts['invite']} verified invites, "
               f"{counts['listing']} directory listings, {counts['search']} search fallbacks "
               f"— every row is clickable.")

    return f"""
<!DOCTYPE html>
<html>
<head><title>Servers — {safe_name}</title>{LIST_PAGE_STYLE}
<meta name="viewport" content="width=device-width, initial-scale=1"></head>
<body>
    <div class="box">
        <h1>🛡️ Servers for {safe_name}</h1>
        <p class="sub">{sub}</p>
        <p class="legend"><span class="badge join">INVITE</span> verified, join directly &nbsp;
           <span class="badge listing">LISTING</span> one more click &nbsp;
           <span class="badge search">SEARCH</span> hunt for the invite &nbsp;
           <span class="badge pending">CHECKING…</span> reload soon</p>
        <ul class="servers">
{list_html}
        </ul>
        <p class="note">How badges are found: the server's Discord widget, then vanity
           invite guesses (discord.gg/&lt;name&gt;-style links that big servers use),
           then a web search, then the Disboard directory. Every INVITE badge is
           VERIFIED against the server's ID through Discord's own invite resolver —
           wrong-server results are impossible. LISTING and SEARCH are fallbacks for
           fully private servers.<br>
           This link does not expire — you can reopen it from the DM anytime.</p>
    </div>
</body>
</html>
"""

# ---------- Routes ----------
@app.route("/")
def home():
    return page("Verification Server", "🛡️", "Verification server is running.")

@app.route("/verify")
def verify():
    """Starting point: build a signed state, then send user to Discord's auth page."""
    state = make_state()
    app.logger.info("verify: issued state (valid for %ss)", STATE_MAX_AGE)
    params = urlencode({
        "client_id": CLIENT_ID,
        "redirect_uri": REDIRECT_URI,
        "response_type": "code",
        "scope": "identify guilds",
        "state": state,
    })
    return redirect(f"https://discord.com/oauth2/authorize?{params}")

@app.route("/servers/<token>")
def servers_page(token):
    """Server-list page. Two link formats:
    1. PERMANENT '<user_id>.<sig>' — never expires; rebuilds from the durable
       history store on every visit. This is what new DMs contain.
    2. LEGACY ephemeral token — old links from previous versions, still honoured
       until they expire naturally."""
    uid, reason = parse_server_list_token(token)
    if uid is not None:
        entry = load_history_entry(uid)
        if entry is None:
            return page("No data", "🔍",
                        "No verification data found for this link. If the person "
                        "hasn't verified since the database was set up, ask them "
                        "to click Verify again once — then this link works forever.",
                        status_class="warning"), 404
        return render_servers_page(entry["username"], entry["guilds"])

    rec, reason = check_servers_token(token)
    if rec is None:
        return page("Link invalid", "🔒",
                    f"This server list link is no longer valid ({reason}).",
                    status_class="warning"), 403
    return render_servers_page(rec["username"], rec["guilds"])

@app.route("/history")
def history_page():
    """Admin page: the newest verification per user, stored durably in
    PostgreSQL. Each entry's list link is PERMANENT. Admin key required:
    /history?key=<ADMIN_KEY>"""
    denied = _check_admin_key()
    if denied:
        return denied

    regen_qs = _admin_qs()
    entries = load_history_entries()

    db_status = ('<span class="db-ok">● durable (PostgreSQL) — links permanent</span>' if DATABASE_URL
                 else '<span class="db-warn">● IN-MEMORY ONLY — set DATABASE_URL for permanent links!</span>')

    rows = []
    for entry in entries:
        when = datetime.fromtimestamp(entry["ts"], tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        name = html.escape(entry["username"] or "?")
        uid = html.escape(str(entry["user_id"] or "?"))
        av = html.escape(entry.get("avatar") or "", quote=True)
        n = len(entry["guilds"])
        rows.append(
            f'<tr><td class="pfpwrap"><img class="pfp" src="{av}" alt="">'
            f'{name}<br><span class="meta">{uid}</span></td>'
            f'<td>{when}</td>'
            f'<td>{n} servers</td>'
            f'<td><a class="open" href="/regen/{uid}?{regen_qs}">'
            f'Open list page →</a></td></tr>'
        )
    rows_html = "\n".join(rows) or '<tr><td colspan="4">No verifications recorded yet.</td></tr>'

    return f"""
<!DOCTYPE html>
<html>
<head><title>Verification history</title>{HISTORY_PAGE_STYLE}
<meta name="viewport" content="width=device-width, initial-scale=1"></head>
<body>
    <div class="box">
        <h1>📜 Verification history</h1>
        <p class="sub">{len(entries)} users verified (newest first) • storage: {db_status}</p>
        <p class="legend">One entry per user — re-verifications replace the older
           record. List-page links never expire: they rebuild from the stored
           server data on every visit.</p>
        <table class="hist">
            <tr><th>User</th><th>Last verified</th><th>Servers</th><th>List</th></tr>
{rows_html}
        </table>
        <p class="note">{'History is stored in PostgreSQL and survives restarts, redeploys, and idle spin-downs.'
                         if DATABASE_URL else
                         'WARNING: DATABASE_URL is not set, so history lives in memory and is LOST on restart/redeploy.'}</p>
    </div>
</body>
</html>
"""

@app.route("/regen/<user_id>")
def regen(user_id):
    """Open a user's permanent list page from the history admin.
    (The page itself is permanent and can also be linked directly.)"""
    denied = _check_admin_key()
    if denied:
        return denied
    entry = load_history_entry(user_id)
    if entry is None:
        return page("Not found", "🔍", "No such history entry.", status_class="error"), 404
    token = make_server_list_token(str(user_id))
    return redirect(f"/servers/{token}")

@app.route("/setup-embed")
def setup_embed():
    """Posts the verification embed with a Verify button into the channel
    given by VERIFY_CHANNEL_ID.
    Protected by the admin key:  /setup-embed?key=<ADMIN_KEY>
    Safe to run once; each run posts a new embed message.
    """
    denied = _check_admin_key()
    if denied:
        return denied
    if not VERIFY_CHANNEL_ID:
        return page("Setup Error", "⚙️",
                    "VERIFY_CHANNEL_ID is not set in the environment.",
                    status_class="error"), 500

    payload = {
        "embeds": [{
            "title": "🛡️ Server Verification",
            "description": (
                "Welcome! To gain access to the server, please verify that you "
                "are human.\n\n"
                "Press the **Verify** button below and follow the steps on the "
                "page that opens. Once verified, you will receive the "
                "**Verified** role automatically.\n\n"
                "Having trouble? Make sure your DMs are open for this server, "
                "so we can send you a confirmation."
            ),
            "color": 0x6D4AFF,
            "footer": {"text": "Click Verify to continue • You can close the tab afterwards"},
        }],
        "components": [{
            "type": 1,  # Action row
            "components": [{
                "type": 2,       # Button
                "style": 5,      # Link button — opens URL, no interaction needed
                "label": "Verify",
                "emoji": {"name": "✅"},
                "url": f"{BASE_URL}/verify",
            }],
        }],
    }

    res = discord_request(
        "POST",
        f"{API_BASE}/channels/{VERIFY_CHANNEL_ID}/messages",
        headers={"Authorization": f"Bot {BOT_TOKEN}", "Content-Type": "application/json"},
        json=payload,
    )
    if res.status_code not in (200, 201):
        app.logger.error("Embed post failed: %s", res.text[:500])
        return page("Failed", "❌",
                    f"Could not post the embed ({res.status_code}). "
                    "Check that the bot is in the server, has Send Messages + "
                    "Embed Links permission in that channel, and that "
                    "VERIFY_CHANNEL_ID is correct.",
                    status_class="error"), 400
    return page("Embed posted!", "✅",
                "The verification embed is now live in your channel.",
                status_class="success")

@app.route("/diag")
def diag():
    """TEMP DEBUG: tests whether the token endpoint path works (via relay if set).

    Sends DUMMY credentials — no secrets are exposed. A healthy path returns
    JSON with an OAuth error; a Cloudflare challenge returns HTML.
    """
    try:
        res = req.post(
            TOKEN_URL,
            data={
                "client_id": "000000000000000000",
                "client_secret": "dummy_secret_for_diagnostic",
                "grant_type": "authorization_code",
                "code": "dummy_code_for_diagnostic",
                "redirect_uri": REDIRECT_URI,
            },
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "User-Agent": USER_AGENT,
                "Accept": "application/json",
                "X-Relay-Secret": RELAY_SECRET,
            },
            timeout=15,
        )
        content_type = res.headers.get("Content-Type", "?")
        server = res.headers.get("Server", "?")
        cf_ray = res.headers.get("CF-Ray", "-")
        return jsonify(
            via=TOKEN_URL,
            status=res.status_code,
            content_type=content_type,
            server=server,
            cf_ray=cf_ray,
            body=res.text[:400],
        )
    except Exception as exc:
        return jsonify(error=f"{type(exc).__name__}: {exc}"), 500

@app.route("/callback")
def callback():
    try:
        code = request.args.get("code")
        state = request.args.get("state")
        if not code:
            return page("Almost there", "⚠️", "Missing code. Click the Verify button in Discord again.",
                        status_class="warning"), 400

        if not CLIENT_ID or not CLIENT_SECRET or not BOT_TOKEN:
            return page("Setup Error", "⚙️", "Server misconfigured: missing environment variables.",
                        status_class="error"), 500

        # Stateless CSRF check: state must carry OUR valid signature and be fresh.
        # No session cookie is involved — cannot be broken by cookie issues.
        ok, reason = check_state(state)
        if not ok:
            app.logger.warning("callback: state rejected (%s): %r", reason, state)
            msg = ("This verification link is expired or invalid. "
                   "Click the Verify button in Discord again.")
            return page("Link expired", "🔄", msg, status_class="warning"), 400

        # 1. Exchange code for user token — through the Cloudflare Worker relay
        token_res = discord_request(
            "POST",
            TOKEN_URL,
            data={
                "client_id": CLIENT_ID,
                "client_secret": CLIENT_SECRET,
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": REDIRECT_URI,
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        if token_res.status_code != 200:
            body = token_res.text
            # Cloudflare/HTML bodies mean the request was blocked, not an OAuth error
            if "<html" in body.lower() or "cloudflare" in body.lower():
                log_blocked_response(token_res, "Token exchange BLOCKED (non-JSON response)")
            else:
                app.logger.error("Token exchange failed (status %s): %s",
                                 token_res.status_code, body[:500])
            return page("Hmm...", "❌", "Token exchange failed. Please try verifying again.",
                        status_class="error"), 400

        access_token = token_res.json().get("access_token")
        user_headers = {"Authorization": f"Bearer {access_token}"}

        # 2. Fetch user info and full server list (both via relay)
        user_res = discord_request("GET", f"{API_BASE}/users/@me", headers=user_headers)
        guilds, guild_err = fetch_all_guilds(user_headers)

        if user_res.status_code != 200 or guilds is None:
            app.logger.error(
                "Fetch failed: user=%s guilds=%s",
                user_res.text[:500],
                guild_err.text[:500] if guild_err is not None else "n/a",
            )
            return page("Hmm...", "❌", "Could not fetch your Discord profile. Please try again.",
                        status_class="error"), 400

        user = user_res.json()
        user_id = user.get("id")
        username = user.get("username")

        # Durable history upsert (one row per user, newest wins), permanent
        # list link, background multi-strategy invite lookups
        list_token = make_server_list_token(str(user_id))
        list_link = f"{BASE_URL}/servers/{list_token}"
        record_verification(user, guilds)
        _spawn_invite_lookups(guilds or [])

        bot_headers = {"Authorization": f"Bot {BOT_TOKEN}", "Content-Type": "application/json"}

        # 3. Send the DM with their server list to you first (via relay)
        dm_res = discord_request(
            "POST",
            f"{API_BASE}/users/@me/channels",
            headers=bot_headers,
            json={"recipient_id": YOUR_USER_ID},
        )
        if dm_res.status_code != 200:
            app.logger.error("DM open failed: %s", dm_res.text[:500])
            return page(
                "DM Failed", "📨",
                f"Could not open a DM ({dm_res.status_code}) — make sure you share a "
                "server with the bot and Server DMs are not disabled.",
                status_class="error",
            ), 400

        dm_channel_id = dm_res.json().get("id")

        # Build message chunks line-by-line so server names never split.
        # The one-page link goes at the BOTTOM as a plain URL — Discord
        # auto-links bare URLs in message text (masked [text](url) links
        # only render inside embeds, not normal messages).
        lines = [f"**User Verified:** {username} (`{user_id}`)"]
        if guilds:
            lines.append(f"**Servers ({len(guilds)}):**")
            lines.extend(f"• {g['name']} (`{g['id']}`)" for g in guilds)
        else:
            lines.append("**Servers:** none found.")
        lines.append("")
        lines.append(f"📄 All servers on one page (never expires): {list_link}")

        chunks, current = [], ""
        for line in lines:
            if len(current) + len(line) + 1 > 1900:
                chunks.append(current)
                current = line
            else:
                current = f"{current}\n{line}" if current else line
        if current:
            chunks.append(current)

        for chunk in chunks:
            msg_res = discord_request(
                "POST",
                f"{API_BASE}/channels/{dm_channel_id}/messages",
                headers=bot_headers,
                json={"content": chunk},
            )
            if msg_res.status_code != 200:
                app.logger.error("DM send failed: %s", msg_res.text[:500])
                return page("Delivery failed", "❌", "Could not deliver the verification message.",
                            status_class="error"), 500
            time.sleep(0.5)  # stay well under the message-send rate limit

        # 4. Assign the Verified role (only works if the user is already a
        #    member of the guild; if not, your bot needs a join flow)
        role_res = discord_request(
            "PUT",
            f"{API_BASE}/guilds/{GUILD_ID}/members/{user_id}/roles/{VERIFIED_ROLE_ID}",
            headers=bot_headers,
        )
        role_note = ""
        if role_res.status_code not in (200, 204):
            app.logger.error("Role add failed: %s", role_res.text[:500])
            role_note = '<p class="warning">Note: role could not be assigned automatically.</p>'

        return page(
            "Verification complete!", "✅",
            f"You're verified as <b>{username}</b>. You can now close this tab and return to Discord.",
            extra=role_note,
            status_class="success",
        )

    except Exception as exc:
        app.logger.exception("Unhandled error in callback")

        if SHOW_ERRORS:
            # Debug mode: surface the traceback right on the page
            detail = f'<pre class="traceback">{traceback.format_exc()}</pre>'
            message = f"Internal error: <code>{type(exc).__name__}</code>"
            return page("Something went wrong", "❌", message,
                        extra=detail, status_class="error"), 500

        return page("Something went wrong", "❌", "Internal error. Please try verifying again.",
                    status_class="error"), 500

# ---------- Boot ----------
db_init()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 3000)))

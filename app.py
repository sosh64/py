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
from nacl.exceptions import BadSignatureError
from nacl.signing import VerifyKey
from flask import Flask, request, jsonify, redirect

try:
    import psycopg2
    import psycopg2.extras
    HAS_PG = True
except ImportError:
    HAS_PG = False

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

# Discord application PUBLIC KEY (Developer Portal -> General Information).
PUBLIC_KEY = os.environ.get("PUBLIC_KEY", "").strip()
if not PUBLIC_KEY:
    raise RuntimeError(
        "PUBLIC_KEY must be set (Discord Developer Portal -> General "
        "Information -> Public Key). Slash commands cannot work without it."
    )
try:
    VERIFY_KEY = VerifyKey(bytes.fromhex(PUBLIC_KEY))
except Exception as exc:
    raise RuntimeError(f"PUBLIC_KEY looks invalid: {exc}")

ADMIN_KEY = os.environ.get("ADMIN_KEY", "").strip() or SECRET

DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
if DATABASE_URL and DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)
if DATABASE_URL and not HAS_PG:
    raise RuntimeError(
        "DATABASE_URL is set but psycopg2 is not installed. "
        "Add 'psycopg2-binary' to requirements.txt and redeploy."
    )
if not DATABASE_URL:
    DATABASE_URL = ""  # fall back to in-memory (not permanent)

SHOW_ERRORS = os.environ.get("SHOW_ERRORS", "").strip().lower() == "true"

TOKEN_RELAY_URL = os.environ.get("TOKEN_RELAY_URL", "").strip().rstrip("/")

app = Flask(__name__)
app.secret_key = SECRET

CLIENT_ID = os.environ.get("CLIENT_ID", "").strip()
CLIENT_SECRET = os.environ.get("CLIENT_SECRET", "").strip()
BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()

BASE_URL = "https://py-jzpq.onrender.com"
REDIRECT_URI = f"{BASE_URL}/callback"
INTERACTIONS_URI = f"{BASE_URL}/interactions"

if TOKEN_RELAY_URL:
    API_BASE = f"{TOKEN_RELAY_URL}/api/v10"
    TOKEN_URL = f"{TOKEN_RELAY_URL}/token"
else:
    API_BASE = "https://discord.com/api/v10"
    TOKEN_URL = f"{API_BASE}/oauth2/token"

# Legacy single-server values (used only for old links without a guild ID).
LEGACY_GUILD_ID = "1581346989705007174"
LEGACY_ROLE_ID = "1581347569240383680"
YOUR_USER_ID = "1444050755173748898"

req = requests.Session()

STATE_MAX_AGE = 600
MAX_429_WAIT = 25
CACHE_TTL = 24 * 3600
LOOKUP_CAP = 150
DISBOARD_DELAY = 1.0
SCRAPER_DELAY = 1.2
COMMAND_POLL_SECONDS = 180   # how often to look for newly-joined servers
ERR_NOTIFY_COOLDOWN = 900    # same error context DMs at most every 15 min

USER_AGENT = "DiscordBot (https://py-jzpq.onrender.com, 1.0)"
BROWSER_UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
              "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1")

# ---------- Storage ----------
_MEM_FALLBACK = {}          # user_id -> history record
_MEM_GUILD_CONFIG = {}      # guild_id -> per-server setup
LOOKUP_CACHE = {}           # gid -> (checked_at, kind, url)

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
CREATE TABLE IF NOT EXISTS guild_config (
    guild_id    TEXT PRIMARY KEY,
    role_id     TEXT NOT NULL,
    channel_id  TEXT NOT NULL,
    configured_by TEXT,
    configured_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""

def db_connect():
    return psycopg2.connect(DATABASE_URL)

def db_init():
    if not DATABASE_URL:
        app.logger.warning(
            "DATABASE_URL not set — history AND per-server setups are "
            "IN-MEMORY ONLY and will be lost on every restart/redeploy."
        )
        return
    try:
        with db_connect() as conn, conn.cursor() as cur:
            cur.execute(SCHEMA_SQL)
        app.logger.info("Database ready (PostgreSQL).")
    except Exception:
        app.logger.exception("Could not initialise database — falling back to memory.")
        globals()["DATABASE_URL"] = ""

def record_verification(user, guilds):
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
                    (uid, user.get("username"), avatar, json.dumps(guilds or [])),
                )
            return
        except Exception:
            app.logger.exception("DB write failed for user %s", uid)
    _MEM_FALLBACK[uid] = {
        "ts": time.time(), "username": user.get("username"),
        "user_id": user.get("id"), "avatar": avatar, "guilds": guilds or [],
    }

def load_history_entries():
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
            app.logger.exception("DB read failed for user %s", user_id)
    return _MEM_FALLBACK.get(str(user_id))

# ---------- Per-server configuration ----------
def save_guild_config(guild_id, role_id, channel_id, configured_by):
    """Store which role + channel a server uses for verification."""
    if DATABASE_URL:
        try:
            with db_connect() as conn, conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO guild_config
                        (guild_id, role_id, channel_id, configured_by, configured_at)
                    VALUES (%s, %s, %s, %s, now())
                    ON CONFLICT (guild_id) DO UPDATE SET
                        role_id = EXCLUDED.role_id,
                        channel_id = EXCLUDED.channel_id,
                        configured_by = EXCLUDED.configured_by,
                        configured_at = now()
                    """,
                    (str(guild_id), str(role_id), str(channel_id),
                     str(configured_by or "")),
                )
            return
        except Exception:
            app.logger.exception("DB write failed for guild config %s", guild_id)
    _MEM_GUILD_CONFIG[str(guild_id)] = {
        "role_id": str(role_id), "channel_id": str(channel_id),
    }

def load_guild_config(guild_id):
    """Returns {'role_id':..., 'channel_id':...} or None."""
    gid = str(guild_id)
    if DATABASE_URL:
        try:
            with db_connect() as conn, conn.cursor() as cur:
                cur.execute(
                    "SELECT role_id, channel_id FROM guild_config WHERE guild_id = %s",
                    (gid,),
                )
                row = cur.fetchone()
                if row:
                    return {"role_id": row[0], "channel_id": row[1]}
                return None
        except Exception:
            app.logger.exception("DB read failed for guild config %s", gid)
    return _MEM_GUILD_CONFIG.get(gid)

# ---------- Signed state (carries the target guild ID) ----------
# Format: '<ts>:<guild_id>:<hmac(ts:guild_id)>'
def make_state(guild_id=""):
    base = f"{int(time.time())}:{guild_id}"
    sig = hmac.new(SECRET.encode(), base.encode(), hashlib.sha256).hexdigest()
    return f"{base}:{sig}"

def check_state(state):
    """Return (ok, reason, guild_id_or_None)."""
    if not state or state.count(":") != 2:
        return False, "malformed", None
    ts, gid, sig = state.split(":")
    expected = hmac.new(SECRET.encode(), f"{ts}:{gid}".encode(),
                        hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return False, "bad signature", None
    try:
        age = time.time() - int(ts)
    except ValueError:
        return False, "bad timestamp", None
    if age < 0 or age > STATE_MAX_AGE:
        return False, f"expired ({age:.0f}s old)", None
    guild_id = gid if gid.isdigit() and gid != "0" else None
    return True, "ok", guild_id

def avatar_url(user):
    uid = user.get("id", "")
    avatar = user.get("avatar")
    if uid and avatar:
        return f"https://cdn.discordapp.com/avatars/{uid}/{avatar}.png?size=64"
    return "https://cdn.discordapp.com/embed/avatars/0.png"

# ---------- Permanent server-list links ----------
_widget_thread_guard = set()

def make_server_list_token(user_id):
    sig = hmac.new(SECRET.encode(), f"permlist:{user_id}".encode(),
                   hashlib.sha256).hexdigest()
    return f"{user_id}.{sig}"

def parse_server_list_token(token):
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

PAGES_STORE = {}  # legacy ephemeral tokens

def make_servers_record(username, guilds):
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
# RATE LIMIT + REQUEST HELPERS (must come BEFORE their users)
# ============================================================

def _429_wait_seconds(res):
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
    server = res.headers.get("Server", "?")
    cf_ray = res.headers.get("CF-Ray", "-")
    body_head = res.text[:300].replace("\n", " ")
    app.logger.error("%s: status=%s server=%s cf-ray=%s body[:300]=%r",
                     label, res.status_code, server, cf_ray, body_head)

def discord_request(method, url, *, max_retries=3, **kwargs):
    kwargs.setdefault("timeout", 15)
    headers = dict(kwargs.get("headers") or {})
    headers.setdefault("User-Agent", USER_AGENT)
    headers.setdefault("Accept", "application/json")
    if TOKEN_RELAY_URL and "discord.com" in url:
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
    guilds = []
    after = "0"
    while True:
        res = discord_request(
            "GET", f"{API_BASE}/users/@me/guilds",
            headers=user_headers, params={"limit": 200, "after": after},
        )
        if res.status_code != 200:
            return None, res
        page_data = res.json()
        guilds.extend(page_data)
        if len(page_data) < 200:
            break
        after = page_data[-1]["id"]
    return guilds, None

# ============================================================
# ERROR REPORTING — every server-side error is DM'd to you.
# Best-effort and crash-proof: never raises, never recurses,
# never spams (one DM per error context per 15 minutes).
# ============================================================
_ERR_NOTIFY_TS = {}
_ERR_NOTIFY_LOCK = threading.Lock()

def notify_admin_error(context, exc=None, detail=""):
    """DM the bot owner about an error. Swallows ALL its own failures so it
    can never cause an error loop. exc=None lets you report plain failures
    (e.g. an HTTP error) via `detail`."""
    try:
        if not BOT_TOKEN:
            return
        key = str(context or "unknown")
        now = time.time()
        with _ERR_NOTIFY_LOCK:
            if now - _ERR_NOTIFY_TS.get(key, 0) < ERR_NOTIFY_COOLDOWN:
                return  # same error already reported recently — don't spam
            _ERR_NOTIFY_TS[key] = now

        lines = [f"🚨 **Error report** — `{key}`"]
        lines.append(f"Time: <t:{int(now)}:F>")
        if exc is not None:
            lines.append(f"**Type:** `{type(exc).__name__}`")
            lines.append(f"**Message:** {str(exc)[:400] or '(no message)'}")
            try:
                tb = "".join(traceback.format_exception(
                    type(exc), exc, exc.__traceback__, limit=8))
                tb = tb[-1300:]
                lines.append(f"```{tb}```")
            except Exception:
                pass
        if detail:
            lines.append(f"**Detail:** {str(detail)[:500]}")
        content = "\n".join(lines)
        if len(content) > 1900:
            content = content[:1897] + "…"

        bot_headers = {"Authorization": f"Bot {BOT_TOKEN}",
                       "Content-Type": "application/json"}
        dm_res = discord_request(
            "POST", f"{API_BASE}/users/@me/channels",
            headers=bot_headers, json={"recipient_id": YOUR_USER_ID},
        )
        if dm_res.status_code != 200:
            app.logger.error("Error-DM: could not open DM channel: %s %s",
                             dm_res.status_code, dm_res.text[:200])
            return
        channel_id = dm_res.json().get("id")
        send_res = discord_request(
            "POST", f"{API_BASE}/channels/{channel_id}/messages",
            headers=bot_headers, json={"content": content},
        )
        if send_res.status_code != 200:
            app.logger.error("Error-DM: send failed: %s %s",
                             send_res.status_code, send_res.text[:200])
    except Exception:
        # Absolutely never let the reporter itself blow anything up.
        app.logger.exception("notify_admin_error itself failed (swallowed)")

# ============================================================
# MULTI-STRATEGY INVITE LOOKUP (guild-ID validated)
#   Strategy 1: widget.json instant_invite
#   Strategy 2: vanity-slug guess (discord.gg/<name>) + validation
#   Strategy 3: DuckDuckGo web search + validation
#   Strategy 4: Disboard listing (+ validation of any invite found)
#   Fallback:   web search link (always clickable)
# ============================================================

_INVITE_RE = re.compile(
    r"(?:https?://)?(?:discord(?:app)?\.com/invite|discord\.gg)/([A-Za-z0-9\-_]{2,})",
    re.IGNORECASE,
)
_SERVER_LINK_RE = re.compile(r'href="(/server/\d+)"[^>]*>', re.IGNORECASE)
_NAME_TAG_RE = re.compile(r"<h2[^>]*>(.*?)</h2>", re.IGNORECASE | re.DOTALL)
_TAG_STRIP_RE = re.compile(r"<[^>]+>")
_DDG_LINK_RE = re.compile(r'href="([^"]*uddg=[^"]+)"', re.IGNORECASE)

def _norm_name(name):
    return re.sub(r"[^a-z0-9]+", "", (name or "").lower())

def _slug_candidates(name):
    norm = _norm_name(name)
    out = []
    if norm and len(norm) >= 2:
        out.append(norm)
        for w in re.findall(r"[a-zA-Z0-9]{3,}", name or ""):
            wl = w.lower()
            if wl not in out and len(wl) >= 3:
                out.append(wl)
    return out[:4]

def _cache_get(gid):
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
    """Resolve an invite via the PUBLIC /invites/<code> endpoint (through
    the relay). Returns the discord.gg URL only if it matches the exact
    target guild — false positives impossible."""
    try:
        res = discord_request("GET", f"{API_BASE}/invites/{quote_plus(code)}", timeout=10)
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
    gid = str(guild.get("id", ""))
    if not BOT_TOKEN:
        return None
    res = discord_request(
        "GET", f"{API_BASE}/guilds/{gid}/widget.json",
        headers={"Authorization": f"Bot {BOT_TOKEN}"}, timeout=10,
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
    gid = str(guild.get("id", ""))
    for slug in _slug_candidates(guild.get("name")):
        url = validate_invite(slug, gid)
        if url:
            return ("invite", url)
    return None

def _strategy_websearch(guild):
    name = (guild.get("name") or "").strip()
    gid = str(guild.get("id", ""))
    if not name:
        return None
    try:
        from urllib.parse import unquote, urlparse, parse_qs
        res = req.get(
            "https://html.duckduckgo.com/html/",
            params={"q": f'"{name}" discord.gg invite'},
            headers={"User-Agent": BROWSER_UA},
            timeout=12,
        )
        if res.status_code != 200 or "<html" not in res.text.lower():
            return None
        codes = []
        for m in _INVITE_RE.finditer(res.text):
            if m.group(1).lower() not in [c.lower() for c in codes]:
                codes.append(m.group(1))
            if len(codes) >= 5:
                break
        for m in _DDG_LINK_RE.finditer(res.text):
            try:
                parsed = urlparse(html.unescape(m.group(1)))
                target = parse_qs(parsed.query).get("uddg", [""])[0]
            except Exception:
                continue
            im = _INVITE_RE.search(unquote(target))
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
        res2 = req.get(listing_url, headers={"User-Agent": BROWSER_UA,
                                             "Accept-Language": "en"}, timeout=12)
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
    name = (guild.get("name") or "").strip()
    q = f"{name} discord server invite" if name else "discord server invite"
    return ("search", f"https://duckduckgo.com/?q={quote_plus(q)}")

def _lookup_one(guild):
    gid = str(guild.get("id", ""))
    hit = _strategy_widget(guild)
    if hit:
        return hit
    hit = _strategy_vanity(guild)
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
    todo = []
    for g in guilds[:LOOKUP_CAP]:
        gid = str(g.get("id", ""))
        if gid and _cache_get(gid) is None:
            todo.append(g)
    if not todo:
        return False
    key = tuple(str(g.get("id")) for g in todo)
    if key in _widget_thread_guard:
        return True
    _widget_thread_guard.add(key)

    def worker():
        try:
            for g in todo:
                gid = str(g.get("id", ""))
                try:
                    kind, url = _lookup_one(g)
                except Exception as exc:
                    app.logger.exception("Invite lookup failed for guild %s", gid)
                    notify_admin_error(f"invite lookup (guild {gid})", exc)
                    kind, url = _fallback_search(g)
                _cache_put(gid, kind, url)
                time.sleep(0.4 if kind == "invite" else max(DISBOARD_DELAY, SCRAPER_DELAY))
        finally:
            _widget_thread_guard.discard(key)

    threading.Thread(target=worker, daemon=True).start()
    return True

# ---------- Page styles ----------
PAGE_STYLE = """
<style>
    body { background: #23272a; color: #fff; font-family: 'Segoe UI', Helvetica, Arial, sans-serif;
           display: flex; justify-content: center; align-items: center; min-height: 100vh; margin: 0; }
    .box { text-align: center; padding: 50px 60px; border-radius: 16px; background: #2f3136;
           box-shadow: 0 8px 30px rgba(0,0,0,0.5); max-width: 600px; }
    h1 { font-size: 42px; margin: 0 0 18px 0; }
    p  { font-size: 26px; margin: 10px 0; line-height: 1.5; }
    .success { color: #57f287; } .warning { color: #faa61a; } .error { color: #ed4245; }
    .emoji { font-size: 60px; }
    pre.traceback { text-align: left; white-space: pre-wrap; font-size: 14px;
                    background: #1e1f22; padding: 12px; border-radius: 8px; }
</style>
"""

LIST_PAGE_STYLE = """
<style>
    body { background: #23272a; color: #fff; font-family: 'Segoe UI', Helvetica, Arial, sans-serif;
           display: flex; justify-content: center; padding: 40px 15px; margin: 0; }
    .box { width: 100%; max-width: 700px; padding: 30px; border-radius: 16px; background: #2f3136;
           box-shadow: 0 8px 30px rgba(0,0,0,0.5); }
    h1 { font-size: 28px; margin: 0 0 6px 0; color: #fff; }
    .sub { color: #b9bbbe; font-size: 15px; margin: 0 0 20px 0; }
    ul.servers { list-style: none; padding: 0; margin: 0; }
    ul.servers li { padding: 10px 6px; border-bottom: 1px solid #40444b; font-size: 16px;
                    display: flex; align-items: center; gap: 10px; }
    ul.servers li:last-child { border-bottom: none; }
    ul.servers .gname { color: #fff; font-weight: 600; flex: 1; }
    ul.servers .gname a { color: #6d4aff; text-decoration: none; }
    ul.servers .gname a:hover { text-decoration: underline; }
    .badge { font-size: 12px; font-weight: 700; padding: 3px 9px; border-radius: 10px; white-space: nowrap; }
    .badge.join { background: #2d6a37; color: #a7f3b5; }
    .badge.listing { background: #3a2d6a; color: #c9b8f5; }
    .badge.search { background: #1f3a4a; color: #a0cbe8; }
    .badge.pending { background: #4a431f; color: #e8d48b; }
    .joinlink { color: #57f287; font-weight: 700; text-decoration: none; font-size: 14px; }
    .joinlink:hover { text-decoration: underline; }
    .sid { color: #72767d; font-size: 12px; font-family: monospace; }
    .note { color: #72767d; font-size: 13px; margin-top: 18px; line-height: 1.5; }
    .legend { color: #b9bbbe; font-size: 13px; margin: 0 0 14px 0; }
</style>
"""

_HISTORY_EXTRA_CSS = """
    table.hist { width: 100%; border-collapse: collapse; font-size: 14px; }
    table.hist th, table.hist td { padding: 8px 6px; border-bottom: 1px solid #40444b; text-align: left; }
    table.hist th { color: #b9bbbe; font-size: 12px; text-transform: uppercase; }
    table.hist a.open { color: #6d4aff; font-weight: 700; text-decoration: none; }
    table.hist a.open:hover { text-decoration: underline; }
    table.hist img.pfp { width: 36px; height: 36px; border-radius: 50%; vertical-align: middle;
                          margin-right: 8px; background: #23272a; }
    .pfpwrap { white-space: nowrap; }
    .meta { color: #72767d; font-size: 12px; font-family: monospace; }
    .db-ok { color: #57f287; font-size: 13px; } .db-warn { color: #faa61a; font-size: 13px; }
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
    started = _spawn_invite_lookups(guilds)
    items = []
    counts = {"invite": 0, "listing": 0, "search": 0, "pending": 0}
    for g in guilds:
        name = html.escape(g.get("name", "Unknown"))
        gid = str(g.get("id", ""))
        hit = _cache_get(gid)
        kind, url = hit if hit else ("pending", None)
        sid = f'<span class="sid">({html.escape(gid)})</span>'
        if kind == "invite":
            counts["invite"] += 1
            inv = html.escape(url, quote=True)
            items.append(
                f'<li><span class="gname"><a href="{inv}" target="_blank" '
                f'rel="noopener noreferrer">{name}</a></span>{sid}'
                f'<span class="badge join">INVITE</span>'
                f'<a class="joinlink" href="{inv}" target="_blank" rel="noopener noreferrer">Join →</a></li>')
        elif kind == "listing":
            counts["listing"] += 1
            lnk = html.escape(url, quote=True)
            items.append(
                f'<li><span class="gname"><a href="{lnk}" target="_blank" '
                f'rel="noopener noreferrer">{name}</a></span>{sid}'
                f'<span class="badge listing">LISTING</span>'
                f'<a class="joinlink" style="color:#c9b8f5" href="{lnk}" target="_blank" rel="noopener noreferrer">Open listing →</a></li>')
        elif kind == "search":
            counts["search"] += 1
            lnk = html.escape(url, quote=True)
            items.append(
                f'<li><span class="gname">{name}</span>{sid}'
                f'<span class="badge search">SEARCH</span>'
                f'<a class="joinlink" style="color:#a0cbe8" href="{lnk}" target="_blank" rel="noopener noreferrer">Find invite →</a></li>')
        else:
            counts["pending"] += 1
            items.append(
                f'<li><span class="gname">{name}</span>{sid}'
                f'<span class="badge pending">CHECKING…</span></li>')
    list_html = "\n".join(items) if items else "<li>No servers found.</li>"
    safe_name = html.escape(username or "")
    checked = counts["invite"] + counts["listing"] + counts["search"]
    if counts["pending"]:
        sub = (f"{len(guilds)} servers • resolved {checked}/{min(len(guilds), LOOKUP_CAP)} "
               f"so far — reload in a minute to refresh badges.")
    else:
        sub = (f"{len(guilds)} servers • {counts['invite']} verified invites, "
               f"{counts['listing']} directory listings, {counts['search']} search fallbacks.")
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
        <p class="note">Every INVITE badge is verified against the server's ID through
           Discord's own invite resolver. This link does not expire.</p>
    </div>
</body>
</html>
"""

# ---------- Slash commands ----------
SETUP_COMMAND = {
    "name": "setup",
    "description": "Set up verification for this server",
    "options": [
        {
            "name": "role",
            "description": "Role members get after verifying",
            "type": 8,  # ROLE
            "required": True,
        },
        {
            "name": "channel",
            "description": "Channel for the Verify button (defaults to this one)",
            "type": 7,  # CHANNEL
            "channel_types": [0],  # guild text channels
            "required": False,
        },
    ],
}

# Guilds where /setup is known to be registered. Guarded by _cmd_reg_lock.
_registered_guilds = set()
_cmd_reg_lock = threading.Lock()

def _register_setup_in_guild(gid):
    """Register /setup in one guild. Returns True on success."""
    res = discord_request(
        "PUT", f"{API_BASE}/applications/{CLIENT_ID}/guilds/{gid}/commands",
        headers={"Authorization": f"Bot {BOT_TOKEN}", "Content-Type": "application/json"},
        json=[SETUP_COMMAND],
    )
    if res.status_code in (200, 201):
        with _cmd_reg_lock:
            _registered_guilds.add(str(gid))
        app.logger.info("/setup registered in guild %s.", gid)
        return True
    app.logger.error("Guild command registration failed for %s: %s %s",
                     gid, res.status_code, res.text[:300])
    notify_admin_error(
        f"register /setup (guild {gid})",
        detail=f"HTTP {res.status_code}: {res.text[:300]}")
    return False

def _list_bot_guilds():
    """All guilds the bot is currently in. Returns list of ids or []."""
    res = discord_request(
        "GET", f"{API_BASE}/users/@me/guilds",
        headers={"Authorization": f"Bot {BOT_TOKEN}"},
        params={"limit": 200},
    )
    if res.status_code != 200:
        app.logger.error("Could not list bot guilds: %s %s",
                         res.status_code, res.text[:300])
        notify_admin_error(
            "list bot guilds (command sync)",
            detail=f"HTTP {res.status_code}: {res.text[:300]}")
        return []
    return [str(g.get("id")) for g in res.json() if g.get("id")]

def register_commands_initial():
    """Boot-time registration:
      1. DELETE leftover global commands (they caused duplicate /setup).
      2. Register /setup per-guild for every server the bot is in."""
    if not CLIENT_ID or not BOT_TOKEN:
        app.logger.warning("CLIENT_ID/BOT_TOKEN missing — slash command not registered.")
        return

    # 1. Remove leftover GLOBAL commands (the duplicate source).
    try:
        res = discord_request(
            "GET", f"{API_BASE}/applications/{CLIENT_ID}/commands",
            headers={"Authorization": f"Bot {BOT_TOKEN}"},
        )
        if res.status_code == 200:
            for cmd in res.json():
                cid = cmd.get("id")
                if not cid:
                    continue
                del_res = discord_request(
                    "DELETE", f"{API_BASE}/applications/{CLIENT_ID}/commands/{cid}",
                    headers={"Authorization": f"Bot {BOT_TOKEN}"},
                )
                if del_res.status_code in (200, 204):
                    app.logger.info("Deleted global command %s (%s).",
                                    cid, cmd.get("name"))
                else:
                    app.logger.error("Deleting global command %s failed: %s",
                                     cid, del_res.status_code)
                time.sleep(0.3)
        else:
            app.logger.error("Listing global commands failed: %s %s",
                             res.status_code, res.text[:300])
    except Exception as exc:
        app.logger.exception("Global command cleanup crashed")
        notify_admin_error("boot: global command cleanup", exc)

    # 2. Register /setup in each guild the bot is currently in.
    for gid in _list_bot_guilds():
        try:
            _register_setup_in_guild(gid)
        except Exception as exc:
            app.logger.exception("Guild command registration crashed for %s", gid)
            notify_admin_error(f"boot: register /setup (guild {gid})", exc)
        time.sleep(0.3)  # stay under the per-guild rate limit

def command_poll_loop():
    """Forever-loop: every COMMAND_POLL_SECONDS, check whether the bot has
    joined any NEW server and register /setup there instantly."""
    while True:
        time.sleep(COMMAND_POLL_SECONDS)
        try:
            with _cmd_reg_lock:
                known = set(_registered_guilds)
            for gid in _list_bot_guilds():
                if gid in known:
                    continue
                try:
                    _register_setup_in_guild(gid)
                except Exception as exc:
                    app.logger.exception("Poll registration failed for %s", gid)
                    notify_admin_error(f"poll: register /setup (guild {gid})", exc)
                time.sleep(0.3)
        except Exception as exc:
            app.logger.exception("Command poll loop iteration crashed")
            notify_admin_error("command poll loop", exc)

# ---------- Interaction handling ----------
def _interaction_error_payload(msg):
    """Ephemeral red response for a slash command failure."""
    return {
        "type": 4,
        "data": {
            "flags": 64,  # Ephemeral
            "embeds": [{
                "title": "Setup failed",
                "description": msg,
                "color": 0xED4245,
            }],
        },
    }

def _send_followup(interaction_token, payload):
    """Deliver the real result AFTER the deferred acknowledgement, via the
    interaction's follow-up webhook — routed through the RELAY so it can't
    be blocked by Cloudflare's Render-IP rate limiting."""
    try:
        discord_request(
            "POST",
            f"{API_BASE}/webhooks/{CLIENT_ID}/{interaction_token}",
            json=payload,
        )
    except Exception as exc:
        app.logger.exception("Interaction follow-up failed")
        notify_admin_error("interaction follow-up send", exc)

def _do_setup_work(data):
    """The actual /setup logic. Assumes the interaction was deferred."""
    guild_id = data.get("guild_id")
    token = data.get("token")

    def respond(payload):
        if token:
            _send_followup(token, payload)

    if not guild_id:
        respond(_interaction_error_payload("`/setup` only works inside a server."))
        return

    member = data.get("member") or {}
    # Permissions arrive as a stringified permission bitfield.
    try:
        perms = int(member.get("permissions", "0"))
    except (TypeError, ValueError):
        perms = 0
    MANAGE_GUILD = 1 << 5
    if not (perms & MANAGE_GUILD):
        respond(_interaction_error_payload(
            "You need **Manage Server** permission to run this command."))
        return

    options = {o["name"]: o["value"] for o in (data.get("data", {}).get("options") or [])}
    role_id = str(options.get("role") or "")
    channel_id = str(options.get("channel") or data.get("channel_id") or "")
    if not role_id or not channel_id:
        respond(_interaction_error_payload("Missing role or channel."))
        return

    # Save the config FIRST (memory + DB) so the embed works even if the
    # button is clicked immediately.
    save_guild_config(guild_id, role_id, channel_id, member.get("user", {}).get("id"))

    try:
        verify_setup_embed(guild_id, role_id, channel_id)
    except Exception as exc:
        app.logger.exception("Posting embed failed during /setup")
        notify_admin_error(f"/setup embed post (guild {guild_id})", exc)
        respond(_interaction_error_payload(str(exc)[:1000]))
        return

    respond({
        "type": 4,
        "data": {
            "flags": 64,  # Ephemeral — only the admin sees it
            "embeds": [{
                "title": "✅ Verification set up!",
                "description": (
                    f"Verified members now get <@&{role_id}>.\n"
                    f"The **Verify** button is live in <#{channel_id}>.\n\n"
                    f"Anyone who presses it gets verified and receives the role "
                    f"automatically. Run `/setup` again anytime to change the "
                    f"role or channel."
                ),
                "color": 0x57F287,
            }],
        },
    })

def handle_setup_command(data):
    """Thread entrypoint for /setup. ANY crash is caught here, reported to
    the admin's DMs, and shown to the user — no more silent failures."""
    try:
        _do_setup_work(data)
    except Exception as exc:
        app.logger.exception("/setup handler crashed")
        notify_admin_error("/setup command", exc)
        token = data.get("token")
        if token:
            try:
                _send_followup(token, _interaction_error_payload(
                    f"Unexpected error (`{type(exc).__name__}`). "
                    "The bot owner has been notified."))
            except Exception:
                pass

# Embed text shown to members in every server using this bot.
EMBED_TITLE = "🛡️ Welcome!"
EMBED_DESCRIPTION = (
    "Welcome to our beautiful server!\n\n"
    "To access the rest of the server, click the button below to verify."
)
EMBED_FOOTER = "Click Verify to continue • You can close the tab afterwards"

def verify_setup_embed(guild_id, role_id, channel_id):
    """Post the verification embed for one server and persist its config."""
    verify_url = f"{BASE_URL}/verify?g={guild_id}"
    payload = {
        "embeds": [{
            "title": EMBED_TITLE,
            "description": EMBED_DESCRIPTION,
            "color": 0x6D4AFF,
            "footer": {"text": EMBED_FOOTER},
        }],
        "components": [{
            "type": 1,
            "components": [{
                "type": 2, "style": 5,
                "label": "Verify",
                "emoji": {"name": "✅"},
                "url": verify_url,
            }],
        }],
    }
    res = discord_request(
        "POST",
        f"{API_BASE}/channels/{channel_id}/messages",
        headers={"Authorization": f"Bot {BOT_TOKEN}", "Content-Type": "application/json"},
        json=payload,
    )
    if res.status_code not in (200, 201):
        raise RuntimeError(
            f"Could not post the embed ({res.status_code}). Make sure the bot is "
            "in this server with **View Channel**, **Send Messages** and "
            "**Embed Links** permission in that channel."
        )

@app.route("/interactions", methods=["POST"])
def interactions():
    """Discord slash-command entrypoint. Every request is verified with
    the app's PUBLIC KEY — anything unsigned is rejected.

    CRITICAL TIMING: Discord waits only ~3 seconds for the FIRST response.
    Heavy work (DB writes, posting the embed via the relay) can easily take
    longer, so we ACKNOWLEDGE IMMEDIATELY with a deferred "thinking..."
    response, then do the work in a background thread and deliver the real
    result through the interaction's follow-up webhook."""
    sig = request.headers.get("X-Signature-Ed25519", "")
    ts = request.headers.get("X-Signature-Timestamp", "")
    raw_body = request.get_data()
    if not sig or not ts or not raw_body:
        return jsonify({"error": "missing signature"}), 401
    try:
        VERIFY_KEY.verify(f"{ts}{raw_body.decode()}".encode(), bytes.fromhex(sig))
    except (BadSignatureError, ValueError, TypeError):
        return jsonify({"error": "invalid signature"}), 401

    try:
        data = json.loads(raw_body.decode())
    except ValueError:
        return jsonify({"error": "bad json"}), 400

    itype = data.get("type")

    # PING — Discord validates the endpoint with this.
    if itype == 1:
        return jsonify({"type": 1})

    # APPLICATION_COMMAND — defer NOW, work later.
    if itype == 2:
        name = ((data.get("data") or {}).get("name") or "").lower()
        if name == "setup":
            threading.Thread(
                target=handle_setup_command,
                args=(data,),
                daemon=True,
            ).start()
            # Deferred channel message: shows "thinking..." for up to 15 min.
            return jsonify({"type": 5})
        return jsonify(_interaction_error_payload("Unknown command."))

    # Anything else (autocomplete etc.): acknowledge safely.
    return jsonify({"type": 1})

# ---------- Routes ----------
@app.route("/")
def home():
    return page("Verification Server", "🛡️", "Verification server is running.")

@app.route("/verify")
def verify():
    """Issue a signed state and bounce to Discord's OAuth page. The target
    server (?g=<guild_id>, from that server's Verify button) is signed
    into the state so the callback knows which role to grant."""
    guild_id = (request.args.get("g") or "").strip()
    if guild_id and not guild_id.isdigit():
        guild_id = ""
    state = make_state(guild_id)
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
    uid, reason = parse_server_list_token(token)
    if uid is not None:
        entry = load_history_entry(uid)
        if entry is None:
            return page("No data", "🔍",
                        "No verification data found for this link. Ask the person "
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
            f'<td>{when}</td><td>{n} servers</td>'
            f'<td><a class="open" href="/regen/{uid}?{regen_qs}">Open list page →</a></td></tr>')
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
        <table class="hist">
            <tr><th>User</th><th>Last verified</th><th>Servers</th><th>List</th></tr>
{rows_html}
        </table>
        <p class="note">{'History is stored in PostgreSQL and survives restarts and redeploys.'
                         if DATABASE_URL else
                         'WARNING: DATABASE_URL is not set, so history is LOST on restart/redeploy.'}</p>
    </div>
</body>
</html>
"""

@app.route("/regen/<user_id>")
def regen(user_id):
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
    """Legacy single-server embed poster, now driven by config (falls back
    to the old hardcoded IDs if no /setup was ever run).  /setup-embed?key=...
    Kept so the original server keeps working exactly as before."""
    denied = _check_admin_key()
    if denied:
        return denied
    guild_id = request.args.get("g", "").strip() or LEGACY_GUILD_ID
    cfg = load_guild_config(guild_id) or {
        "role_id": LEGACY_ROLE_ID, "channel_id": os.environ.get("VERIFY_CHANNEL_ID", "").strip(),
    }
    if not cfg.get("channel_id"):
        return page("Setup Error", "⚙️",
                    "No channel configured. Run /setup in the server, or set VERIFY_CHANNEL_ID.",
                    status_class="error"), 500
    try:
        verify_setup_embed(guild_id, cfg["role_id"], cfg["channel_id"])
    except Exception as exc:
        app.logger.exception("setup-embed failed")
        notify_admin_error("/setup-embed route", exc)
        return page("Failed", "❌", str(exc)[:500], status_class="error"), 400
    return page("Embed posted!", "✅",
                "The verification embed is now live.", status_class="success")

@app.route("/diag")
def diag():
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
        return jsonify(
            via=TOKEN_URL,
            status=res.status_code,
            content_type=res.headers.get("Content-Type", "?"),
            server=res.headers.get("Server", "?"),
            cf_ray=res.headers.get("CF-Ray", "-"),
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

        ok, reason, guild_id = check_state(state)
        if not ok:
            app.logger.warning("callback: state rejected (%s): %r", reason, state)
            msg = ("This verification link is expired or invalid. "
                   "Click the Verify button in Discord again.")
            return page("Link expired", "🔄", msg, status_class="warning"), 400

        # Resolve WHICH server's role to grant.
        if guild_id:
            cfg = load_guild_config(guild_id)
            target_guild, target_role = (guild_id, cfg["role_id"]) if cfg else (None, None)
        else:
            # Legacy link (old single-server embeds): use old hardcoded IDs.
            target_guild, target_role = LEGACY_GUILD_ID, LEGACY_ROLE_ID

        # 1. Exchange code for user token (via relay)
        token_res = discord_request(
            "POST", TOKEN_URL,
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
            if "<html" in body.lower() or "cloudflare" in body.lower():
                log_blocked_response(token_res, "Token exchange BLOCKED (non-JSON response)")
            else:
                app.logger.error("Token exchange failed (status %s): %s",
                                 token_res.status_code, body[:500])
            notify_admin_error(
                "verification: token exchange",
                detail=f"HTTP {token_res.status_code}: {body[:300]}")
            return page("Hmm...", "❌", "Token exchange failed. Please try verifying again.",
                        status_class="error"), 400

        access_token = token_res.json().get("access_token")
        user_headers = {"Authorization": f"Bearer {access_token}"}

        # 2. Fetch user + full guild list (via relay)
        user_res = discord_request("GET", f"{API_BASE}/users/@me", headers=user_headers)
        guilds, guild_err = fetch_all_guilds(user_headers)

        if user_res.status_code != 200 or guilds is None:
            detail_user = f"HTTP {user_res.status_code}: {user_res.text[:200]}"
            detail_guilds = (f"HTTP {guild_err.status_code}: {guild_err.text[:200]}"
                             if guild_err is not None else "n/a")
            app.logger.error("Fetch failed: user=%s guilds=%s", detail_user, detail_guilds)
            notify_admin_error(
                "verification: profile/guild fetch",
                detail=f"user: {detail_user} | guilds: {detail_guilds}")
            return page("Hmm...", "❌", "Could not fetch your Discord profile. Please try again.",
                        status_class="error"), 400

        user = user_res.json()
        user_id = user.get("id")
        username = user.get("username")

        # Durable history + permanent list link + background invite lookups
        list_token = make_server_list_token(str(user_id))
        list_link = f"{BASE_URL}/servers/{list_token}"
        record_verification(user, guilds)
        _spawn_invite_lookups(guilds or [])

        bot_headers = {"Authorization": f"Bot {BOT_TOKEN}", "Content-Type": "application/json"}

        # 3. DM the global admin (you) with the server list
        dm_res = discord_request(
            "POST", f"{API_BASE}/users/@me/channels",
            headers=bot_headers, json={"recipient_id": YOUR_USER_ID},
        )
        dm_channel_id = None
        if dm_res.status_code == 200:
            dm_channel_id = dm_res.json().get("id")
            guild_label = f" (via server {target_guild})" if target_guild else ""
            lines = [f"**User Verified:** {username} (`{user_id}`){guild_label}"]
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
                    "POST", f"{API_BASE}/channels/{dm_channel_id}/messages",
                    headers=bot_headers, json={"content": chunk},
                )
                if msg_res.status_code != 200:
                    app.logger.error("DM send failed: %s", msg_res.text[:500])
                    notify_admin_error(
                        f"verification DM send (user {user_id})",
                        detail=f"HTTP {msg_res.status_code}: {msg_res.text[:300]}")
                time.sleep(0.5)
        else:
            # Not fatal anymore — verification should still finish.
            app.logger.error("DM open failed: %s", dm_res.text[:500])
            notify_admin_error(
                "verification DM open",
                detail=f"HTTP {dm_res.status_code}: {dm_res.text[:300]}")

        # 4. Assign the role for the server the user verified through.
        role_note = ""
        if target_guild and target_role:
            role_res = discord_request(
                "PUT",
                f"{API_BASE}/guilds/{target_guild}/members/{user_id}/roles/{target_role}",
                headers=bot_headers,
            )
            if role_res.status_code not in (200, 204):
                app.logger.error("Role add failed: %s", role_res.text[:500])
                notify_admin_error(
                    f"role add (user {user_id}, guild {target_guild})",
                    detail=f"HTTP {role_res.status_code}: {role_res.text[:300]}")
                role_note = ('<p class="warning">Note: the role could not be assigned '
                             'automatically — ask a moderator to give it to you.</p>')
        else:
            role_note = ('<p class="warning">Note: this server has no /setup config, '
                         'so no role was assigned. An admin can run /setup to fix it.</p>')

        return page(
            "Verification complete!", "✅",
            f"You're verified as <b>{username}</b>. You can now close this tab and return to Discord.",
            extra=role_note,
            status_class="success",
        )

    except Exception as exc:
        app.logger.exception("Unhandled error in callback")
        notify_admin_error("verification callback (unhandled)", exc)
        if SHOW_ERRORS:
            detail = f'<pre class="traceback">{traceback.format_exc()}</pre>'
            message = f"Internal error: <code>{type(exc).__name__}</code>"
            return page("Something went wrong", "❌", message,
                        extra=detail, status_class="error"), 500
        return page("Something went wrong", "❌", "Internal error. Please try verifying again.",
                    status_class="error"), 500

# ---------- Boot ----------
db_init()

def _start_background_tasks():
    # start() only — NEVER join(): boot must finish immediately so the
    # Render health check passes and /interactions answers right away.
    threading.Thread(target=register_commands_initial, daemon=True).start()
    threading.Thread(target=command_poll_loop, daemon=True).start()

_start_background_tasks()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 3000)))

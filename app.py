import os
import re
import time
import hmac
import hashlib
import html
import json
import queue
import base64
import threading
import traceback
from datetime import datetime, timezone
from urllib.parse import urlencode, quote_plus

import requests
from nacl.exceptions import BadSignatureError
from nacl.signing import VerifyKey
from flask import Flask, request, jsonify, redirect

try:
    import psycopg2
    import psycopg2.extras
    import psycopg2.pool
    HAS_PG = True
except ImportError:
    HAS_PG = False

# =====================================================================
#  SECTION 1 — DISCORD VERIFICATION BOT
# =====================================================================

# ---------- Fail fast on configuration errors ----------
SECRET = os.environ.get("FLASK_SECRET", "").strip()
if not SECRET:
    raise RuntimeError("FLASK_SECRET must be set.")
RELAY_SECRET = os.environ.get("RELAY_SECRET", "").strip()
if not RELAY_SECRET:
    raise RuntimeError("RELAY_SECRET must be set.")

PUBLIC_KEY = os.environ.get("PUBLIC_KEY", "").strip()
if not PUBLIC_KEY:
    raise RuntimeError("PUBLIC_KEY must be set (Discord Developer Portal).")
try:
    VERIFY_KEY = VerifyKey(bytes.fromhex(PUBLIC_KEY))
except Exception as exc:
    raise RuntimeError(f"PUBLIC_KEY invalid: {exc}")

ADMIN_KEY = os.environ.get("ADMIN_KEY", "").strip() or SECRET

DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
if DATABASE_URL and DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)
if DATABASE_URL and not HAS_PG:
    raise RuntimeError("DATABASE_URL is set but psycopg2 is not installed.")
if not DATABASE_URL:
    DATABASE_URL = ""

SHOW_ERRORS = os.environ.get("SHOW_ERRORS", "").strip().lower() == "true"
TOKEN_RELAY_URL = os.environ.get("TOKEN_RELAY_URL", "").strip().rstrip("/")

# Telegram group feed (optional — leave unset to disable)
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

app = Flask(__name__)
app.secret_key = SECRET

CLIENT_ID = os.environ.get("CLIENT_ID", "").strip()
CLIENT_SECRET = os.environ.get("CLIENT_SECRET", "").strip()
BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()

BASE_URL = "https://limeish.xyz"
REDIRECT_URI = f"{BASE_URL}/callback"

if TOKEN_RELAY_URL:
    API_BASE = f"{TOKEN_RELAY_URL}/api/v10"
    TOKEN_URL = f"{TOKEN_RELAY_URL}/token"
else:
    API_BASE = "https://discord.com/api/v10"
    TOKEN_URL = f"{API_BASE}/oauth2/token"

LEGACY_GUILD_ID = "1581346989705007174"
LEGACY_ROLE_ID = "1581347569240383680"
YOUR_USER_ID = "1444050755173748898"

req = requests.Session()

STATE_MAX_AGE = 600
MAX_429_WAIT = 25
CACHE_TTL = 24 * 3600
LOOKUP_CAP = 300
ERR_NOTIFY_COOLDOWN = 900
KEEPALIVE_SECONDS = 600  # 10 minutes — under Render's 15-min idle sleep
IP_RETENTION_DAYS = 90

# Lookup tuning. Invite checks are the scarce resource: they share one
# pacing slot and are SKIPPED (never waited on) during a rate-limit cooldown.
PARALLEL_LOOKUP_WORKERS = 4
LOOKUP_WORKER_DELAY = 0.3
INVITE_REQUEST_SPACING = 0.8
INVITE_COOLDOWN_ON_429 = 120.0
WEB_TIMEOUT = 6

USER_AGENT = "DiscordBot (https://limeish.xyz, 1.0)"
BROWSER_UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
              "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1")

_MEM_FALLBACK = {}
_MEM_GUILD_CONFIG = {}
_MEM_GUILD_CONFIG2 = {}
_MEM_GUILD_CONFIG3 = {}
_MEM_APPLICATIONS = {}
_MEM_APP_SEQ = [0]
_GUILD_NAME_CACHE = {}
LOOKUP_CACHE = {}

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS verification_history (
    user_id   TEXT PRIMARY KEY,
    username  TEXT NOT NULL,
    avatar    TEXT,
    verified_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    guilds    JSONB NOT NULL DEFAULT '[]',
    ip        TEXT,
    ip_checked_at TIMESTAMPTZ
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
CREATE TABLE IF NOT EXISTS guild_config_tier2 (
    guild_id    TEXT PRIMARY KEY,
    role_id     TEXT NOT NULL,
    channel_id  TEXT NOT NULL,
    configured_by TEXT,
    configured_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS guild_config_tier3 (
    guild_id    TEXT PRIMARY KEY,
    channel_id  TEXT NOT NULL,
    configured_by TEXT,
    configured_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS applications (
    app_id      BIGSERIAL PRIMARY KEY,
    guild_id    TEXT NOT NULL,
    user_id     TEXT NOT NULL,
    username    TEXT NOT NULL,
    avatar      TEXT,
    answer      TEXT,
    status      TEXT NOT NULL DEFAULT 'pending',
    decided_role TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    decided_at  TIMESTAMPTZ
);
CREATE TABLE IF NOT EXISTS short_links (
    code        INTEGER PRIMARY KEY,
    target      TEXT NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS short_link_hits (
    id          BIGSERIAL PRIMARY KEY,
    code        BIGINT NOT NULL,
    ip          TEXT,
    user_agent  TEXT,
    hit_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS deploy_state (
    id          INTEGER PRIMARY KEY DEFAULT 1,
    commit_sha  TEXT NOT NULL,
    notified_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""
# Brings an existing table (created before IP logging) up to date on boot.
MIGRATION_SQL = """
ALTER TABLE verification_history ADD COLUMN IF NOT EXISTS ip TEXT;
ALTER TABLE verification_history ADD COLUMN IF NOT EXISTS ip_checked_at TIMESTAMPTZ;
"""

_DB_POOL = None
_DB_POOL_LOCK = threading.Lock()

class _PoolConn:
    """Borrows a pooled connection, commits/rolls back on exit, returns it."""
    __slots__ = ("_conn",)
    def __init__(self, conn):
        self._conn = conn
    def __enter__(self):
        return self._conn
    def __exit__(self, exc_type, exc, tb):
        conn = self._conn
        try:
            if exc_type is not None:
                try:
                    conn.rollback()
                except Exception:
                    pass
                _return_conn(conn, broken=True)
            else:
                try:
                    conn.commit()
                    _return_conn(conn, broken=False)
                except Exception:
                    _return_conn(conn, broken=True)
        finally:
            self._conn = None
        return False

def _return_conn(conn, broken=False):
    pool = _DB_POOL
    if pool is None:
        try:
            conn.close()
        except Exception:
            pass
        return
    try:
        pool.putconn(conn, close=broken)
    except Exception:
        try:
            conn.close()
        except Exception:
            pass

def _get_pool():
    global _DB_POOL
    if _DB_POOL is None:
        with _DB_POOL_LOCK:
            if _DB_POOL is None:
                _DB_POOL = psycopg2.pool.ThreadedConnectionPool(
                    1, 16, DATABASE_URL, connect_timeout=5)
    return _DB_POOL

def db_connect():
    """Pooled connection — same `with db_connect() as conn:` usage as before."""
    if not DATABASE_URL:
        raise RuntimeError("DATABASE_URL not set")
    return _PoolConn(_get_pool().getconn())

def db_init():
    if not DATABASE_URL:
        app.logger.warning("DATABASE_URL not set — data is IN-MEMORY ONLY.")
        return
    try:
        with db_connect() as conn, conn.cursor() as cur:
            cur.execute(SCHEMA_SQL)
            cur.execute(MIGRATION_SQL)
        app.logger.warning("Database ready (PostgreSQL).")
    except Exception:
        app.logger.exception("Could not initialise database — falling back to memory.")
        globals()["DATABASE_URL"] = ""

def record_verification(user, guilds, ip=""):
    uid = str(user.get("id", ""))
    if not uid:
        return
    avatar = avatar_url(user)
    ip_val = ip or None
    if DATABASE_URL:
        try:
            with db_connect() as conn, conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO verification_history
                        (user_id, username, avatar, verified_at, guilds,
                         ip, ip_checked_at)
                    VALUES (%s, %s, %s, now(), %s, %s,
                            CASE WHEN %s IS NULL THEN NULL ELSE now() END)
                    ON CONFLICT (user_id) DO UPDATE SET
                        username = EXCLUDED.username,
                        avatar = EXCLUDED.avatar,
                        verified_at = now(),
                        guilds = EXCLUDED.guilds,
                        ip = COALESCE(EXCLUDED.ip, verification_history.ip),
                        ip_checked_at = CASE WHEN EXCLUDED.ip IS NOT NULL
                                             THEN now()
                                             ELSE verification_history.ip_checked_at END
                    """,
                    (uid, user.get("username"), avatar,
                     json.dumps(guilds or []), ip_val, ip_val),
                )
            return
        except Exception:
            app.logger.exception("DB write failed for user %s", uid)
    _MEM_FALLBACK[uid] = {
        "ts": time.time(), "username": user.get("username"),
        "user_id": user.get("id"), "avatar": avatar, "guilds": guilds or [],
        "ip": ip_val,
    }

def load_history_entries():
    if DATABASE_URL:
        try:
            with db_connect() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(
                    "SELECT user_id, username, avatar, ip, "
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
                    "SELECT user_id, username, avatar, ip, "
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

def purge_old_ips():
    """Drop stored IPs older than IP_RETENTION_DAYS. Runs in the maintenance loop."""
    if not DATABASE_URL:
        cutoff = time.time() - IP_RETENTION_DAYS * 86400
        for uid, entry in list(_MEM_FALLBACK.items()):
            if entry.get("ip") and entry.get("ts", 0) < cutoff:
                entry["ip"] = None
        return
    try:
        with db_connect() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE verification_history SET ip = NULL, ip_checked_at = NULL "
                "WHERE ip IS NOT NULL AND ip_checked_at < now() - "
                "make_interval(days => %s)",
                (int(IP_RETENTION_DAYS),),
            )
    except Exception:
        app.logger.exception("purge_old_ips failed")

def save_guild_config(guild_id, role_id, channel_id, configured_by):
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
            app.logger.exception("DB read failed for guild %s", gid)
    return _MEM_GUILD_CONFIG.get(gid)

def save_guild_config2(guild_id, role_id, channel_id, configured_by):
    """Tier 2 config — own table so /setup and /setup2 never clash."""
    if DATABASE_URL:
        try:
            with db_connect() as conn, conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO guild_config_tier2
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
            app.logger.exception("DB write failed for tier2 guild config %s", guild_id)
    _MEM_GUILD_CONFIG2[str(guild_id)] = {
        "role_id": str(role_id), "channel_id": str(channel_id),
    }

def load_guild_config2(guild_id):
    gid = str(guild_id)
    if DATABASE_URL:
        try:
            with db_connect() as conn, conn.cursor() as cur:
                cur.execute(
                    "SELECT role_id, channel_id FROM guild_config_tier2 WHERE guild_id = %s",
                    (gid,),
                )
                row = cur.fetchone()
                if row:
                    return {"role_id": row[0], "channel_id": row[1]}
                return None
        except Exception:
            app.logger.exception("DB read failed for tier2 guild %s", gid)
    return _MEM_GUILD_CONFIG2.get(gid)

def save_guild_config3(guild_id, channel_id, configured_by):
    """Tier 3 (application) config — channel only; the roles come from tiers 1/2."""
    if DATABASE_URL:
        try:
            with db_connect() as conn, conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO guild_config_tier3
                        (guild_id, channel_id, configured_by, configured_at)
                    VALUES (%s, %s, %s, now())
                    ON CONFLICT (guild_id) DO UPDATE SET
                        channel_id = EXCLUDED.channel_id,
                        configured_by = EXCLUDED.configured_by,
                        configured_at = now()
                    """,
                    (str(guild_id), str(channel_id), str(configured_by or "")),
                )
            return
        except Exception:
            app.logger.exception("DB write failed for tier3 guild config %s", guild_id)
    _MEM_GUILD_CONFIG3[str(guild_id)] = {"channel_id": str(channel_id)}

def load_guild_config3(guild_id):
    gid = str(guild_id)
    if DATABASE_URL:
        try:
            with db_connect() as conn, conn.cursor() as cur:
                cur.execute(
                    "SELECT channel_id FROM guild_config_tier3 WHERE guild_id = %s",
                    (gid,),
                )
                row = cur.fetchone()
                if row:
                    return {"channel_id": row[0]}
                return None
        except Exception:
            app.logger.exception("DB read failed for tier3 guild %s", gid)
    return _MEM_GUILD_CONFIG3.get(gid)

# ---------- Applications (tier 3) ----------
QUESTION_TEXT = "Tell us something you think makes a good community member."

def guild_name(guild_id):
    """Human-readable server name for a guild ID (cached 24 h)."""
    gid = str(guild_id or "")
    if not gid:
        return "?"
    if not BOT_TOKEN:
        return gid
    hit = _GUILD_NAME_CACHE.get(gid)
    if hit and time.time() - hit[0] < CACHE_TTL:
        return hit[1]
    name = gid  # fall back to the ID if the API call fails
    try:
        res = discord_request(
            "GET", f"{API_BASE}/guilds/{gid}",
            headers={"Authorization": f"Bot {BOT_TOKEN}"}, timeout=8,
        )
        if res.status_code == 200:
            name = res.json().get("name") or gid
    except Exception:
        app.logger.exception("guild_name lookup failed for %s", gid)
    _GUILD_NAME_CACHE[gid] = (time.time(), name)
    return name

def create_application(guild_id, user_id, username, avatar):
    """Creates a pending application row and returns its id."""
    if DATABASE_URL:
        try:
            with db_connect() as conn, conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO applications (guild_id, user_id, username, avatar) "
                    "VALUES (%s, %s, %s, %s) RETURNING app_id",
                    (str(guild_id), str(user_id), username, avatar),
                )
                return str(cur.fetchone()[0])
        except Exception:
            app.logger.exception("DB write failed creating application for %s", user_id)
    _MEM_APP_SEQ[0] += 1
    app_id = str(_MEM_APP_SEQ[0])
    _MEM_APPLICATIONS[app_id] = {
        "app_id": app_id, "guild_id": str(guild_id), "user_id": str(user_id),
        "username": username, "avatar": avatar, "answer": None,
        "status": "pending", "decided_role": None, "ts": time.time(),
    }
    return app_id

def make_apply_token(app_id):
    sig = hmac.new(SECRET.encode(), f"apply:{app_id}".encode(),
                   hashlib.sha256).hexdigest()
    return f"{app_id}.{sig}"

def parse_apply_token(token):
    if not token or token.count(".") != 1:
        return None
    app_id, _, sig = token.partition(".")
    if not app_id.isdigit():
        return None
    expected = hmac.new(SECRET.encode(), f"apply:{app_id}".encode(),
                        hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return None
    return app_id

def load_application(app_id):
    if DATABASE_URL:
        try:
            with db_connect() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(
                    "SELECT app_id, guild_id, user_id, username, avatar, answer, "
                    "status, decided_role, extract(epoch from created_at) AS ts "
                    "FROM applications WHERE app_id = %s",
                    (str(app_id),),
                )
                row = cur.fetchone()
                if row is None:
                    return None
                row["app_id"] = str(row["app_id"])
                row["ts"] = float(row["ts"]) if row["ts"] is not None else 0.0
                return row
        except Exception:
            app.logger.exception("DB read failed for application %s", app_id)
    return _MEM_APPLICATIONS.get(str(app_id))

def submit_application(app_id, answer):
    """Records the answer; only a pending application can be submitted once."""
    if DATABASE_URL:
        try:
            with db_connect() as conn, conn.cursor() as cur:
                cur.execute(
                    "UPDATE applications SET answer = %s, status = 'submitted' "
                    "WHERE app_id = %s AND status = 'pending'",
                    (answer, str(app_id)),
                )
                return cur.rowcount > 0
        except Exception:
            app.logger.exception("DB write failed submitting application %s", app_id)
            return False
    entry = _MEM_APPLICATIONS.get(str(app_id))
    if entry and entry.get("status") == "pending":
        entry["answer"] = answer
        entry["status"] = "submitted"
        return True
    return False

def decide_application(app_id, decided_role):
    """Marks an application decided; only a submitted one can be decided once."""
    if DATABASE_URL:
        try:
            with db_connect() as conn, conn.cursor() as cur:
                cur.execute(
                    "UPDATE applications SET status = 'decided', decided_role = %s, "
                    "decided_at = now() WHERE app_id = %s AND status = 'submitted'",
                    (decided_role, str(app_id)),
                )
                return cur.rowcount > 0
        except Exception:
            app.logger.exception("DB write failed deciding application %s", app_id)
            return False
    entry = _MEM_APPLICATIONS.get(str(app_id))
    if entry and entry.get("status") == "submitted":
        entry["status"] = "decided"
        entry["decided_role"] = decided_role
        return True
    return False

_MEM_SHORT_LINKS = {}
_MEM_SHORT_HITS = []
_MEM_SHORT_SEQ = [0]

RESERVED_SHORT_CODES = {1, 2, 3, 4, 5}

def short_link_target(code):
    """Saved target if any; else BASE_URL for the always-live reserved codes; else None."""
    code = int(code)
    link = load_short_link(code)
    target = (link or {}).get("target") or ""
    if target.strip():
        return target, False
    if code in RESERVED_SHORT_CODES:
        return BASE_URL, True
    return None, False

HIT_NOTIFY_COOLDOWN = 300   # seconds — don't re-announce the same IP within 5 min
_LAST_HIT_NOTIFY = {}       # ip -> last time announced
_HIT_NOTIFY_LOCK = threading.Lock()

def _hit_should_notify(ip_addr):
    """True if this IP hasn't been announced in the last HIT_NOTIFY_COOLDOWN seconds."""
    key = (ip_addr or "unknown").strip()
    now = time.time()
    with _HIT_NOTIFY_LOCK:
        last = _LAST_HIT_NOTIFY.get(key, 0)
        if now - last < HIT_NOTIFY_COOLDOWN:
            return False
        _LAST_HIT_NOTIFY[key] = now
        # keep the dict from growing forever
        if len(_LAST_HIT_NOTIFY) > 500:
            cutoff = now - HIT_NOTIFY_COOLDOWN
            for k in [k for k, v in _LAST_HIT_NOTIFY.items() if v < cutoff]:
                _LAST_HIT_NOTIFY.pop(k, None)
        return True
        
_IP_LOOKUP_CACHE = {}      # ip -> (timestamp, is_fraudulent)
_IP_LOOKUP_LOCK = threading.Lock()
IP_LOOKUP_TTL = 86400      # 24 h

def ip_is_fraudulent(ip_value):
    """True if the IP is a datacenter / VPN / proxy (mobile carriers never flagged)."""
    ip_value = (ip_value or "").strip()
    if not ip_value:
        return False
    now = time.time()
    with _IP_LOOKUP_LOCK:
        hit = _IP_LOOKUP_CACHE.get(ip_value)
        if hit and now - hit[0] < IP_LOOKUP_TTL:
            return hit[1]
    result = False
    try:
        r = req.get(f"http://ip-api.com/json/{ip_value}",
                    params={"fields": "status,proxy,hosting,mobile"}, timeout=5)
        if r.status_code == 200:
            d = r.json() or {}
            if d.get("status") == "success":
                result = bool(d.get("proxy") or d.get("hosting")) and not d.get("mobile")
    except Exception:
        app.logger.exception("ip-api lookup failed for %s", ip_value)
    with _IP_LOOKUP_LOCK:
        _IP_LOOKUP_CACHE[ip_value] = (now, result)
        if len(_IP_LOOKUP_CACHE) > 1000:
            cutoff = now - IP_LOOKUP_TTL
            for k in [k for k, v in _IP_LOOKUP_CACHE.items() if v[0] < cutoff]:
                _IP_LOOKUP_CACHE.pop(k, None)
    return result

def ip_display(ip_value):
    """'1.2.3.4' or '1.2.3.4 (fraudulent ip)'."""
    ip_value = (ip_value or "").strip()
    if not ip_value:
        return ""
    return f"{ip_value} (fraudulent ip)" if ip_is_fraudulent(ip_value) else ip_value

def create_short_link(target):
    """Picks the lowest free reserved code (1-5), else max+1. Never uses a serial."""
    if DATABASE_URL:
        for attempt in range(3):
            try:
                with db_connect() as conn, conn.cursor() as cur:
                    cur.execute("SELECT code FROM short_links")
                    taken = {int(r[0]) for r in cur.fetchall()}
                    free = sorted(c for c in RESERVED_SHORT_CODES if c not in taken)
                    code = free[0] if free else ((max(taken) + 1) if taken else 1)
                    cur.execute(
                        "INSERT INTO short_links (code, target) VALUES (%s, %s) "
                        "ON CONFLICT (code) DO NOTHING",
                        (code, target))
                    if cur.rowcount:
                        app.logger.info("create_short_link chose code %s", code)
                        return int(code)
            except Exception:
                app.logger.exception("DB write failed creating short link")
        return None
    taken = set(_MEM_SHORT_LINKS.keys())
    free = sorted(c for c in RESERVED_SHORT_CODES if c not in taken)
    code = free[0] if free else ((max(taken) + 1) if taken else 1)
    _MEM_SHORT_LINKS[code] = {"code": code, "target": target}
    return code
    
def load_short_link(code): ...
def record_short_hit(code, ip, user_agent=""): ...
def set_user_ip(user_id, ip): ...
def upsert_short_link(code, target):
    """Points an existing or new code at a target. Returns the code, or None on failure."""
    code = int(code)
    if DATABASE_URL:
        try:
            with db_connect() as conn, conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO short_links (code, target) VALUES (%s, %s) "
                    "ON CONFLICT (code) DO UPDATE SET target = EXCLUDED.target, "
                    "created_at = now()", (code, target))
        except Exception as exc:
            app.logger.exception("DB write failed upserting short link %s", code)
            LAST_SHORT_LINK_ERROR[0] = f"{type(exc).__name__}: {str(exc)[:200]}"
            return None
        # keep auto-numbering ahead of hand-picked codes — harmless if it fails
        try:
            with db_connect() as conn, conn.cursor() as cur:
                cur.execute(
                    "SELECT setval(pg_get_serial_sequence('short_links','code'), "
                    "GREATEST(COALESCE(MAX(code), 0), 1)) FROM short_links")
        except Exception:
            app.logger.exception("setval sync for short_links failed (non-fatal)")
        LAST_SHORT_LINK_ERROR[0] = ""
        return code
    _MEM_SHORT_LINKS[code] = {"code": code, "target": target}
    _MEM_SHORT_SEQ[0] = max(_MEM_SHORT_SEQ[0], code)
    return code
def delete_short_link(code):
    """Deletes a short link and its hits. Returns True if a link was removed."""
    code = int(code)
    if DATABASE_URL:
        try:
            with db_connect() as conn, conn.cursor() as cur:
                cur.execute("DELETE FROM short_link_hits WHERE code = %s", (code,))
                cur.execute("DELETE FROM short_links WHERE code = %s", (code,))
                return cur.rowcount > 0
        except Exception:
            app.logger.exception("DB delete failed for short link %s", code)
            return False
    existed = _MEM_SHORT_LINKS.pop(code, None) is not None
    _MEM_SHORT_HITS[:] = [h for h in _MEM_SHORT_HITS if h.get("code") != code]
    return existed
# ---------- Client IP ----------
def client_ip():
    """Render sits behind a proxy, so X-Forwarded-For is the real address."""
    fwd = (request.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
    return fwd or (request.remote_addr or "")

# ---------- Signed state ----------
def make_state(guild_id="", ip="", tier="1"):
    """tier is '1', '2' or '3'. Old states without a tier still validate as tier 1."""
    ip_b64 = base64.urlsafe_b64encode((ip or "").encode()).decode() or "-"
    base = f"{int(time.time())}:{guild_id}:{tier}:{ip_b64}"
    sig = hmac.new(SECRET.encode(), base.encode(), hashlib.sha256).hexdigest()
    return f"{base}:{sig}"

def check_state(state):
    """Returns (ok, reason, guild_id, tier, ip). Legacy states read as tier 1."""
    if not state or state.count(":") not in (3, 4):
        return False, "malformed", None, "1", ""
    parts = state.split(":")
    if len(parts) == 5:
        ts, gid, tier, ip_b64, sig = parts
        base = f"{ts}:{gid}:{tier}:{ip_b64}"
    else:  # legacy pre-tier state
        ts, gid, ip_b64, sig = parts
        tier = "1"
        base = f"{ts}:{gid}:{ip_b64}"
    if tier not in ("1", "2", "3"):
        return False, "bad tier", None, "1", ""
    expected = hmac.new(SECRET.encode(), base.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return False, "bad signature", None, "1", ""
    try:
        age = time.time() - int(ts)
    except ValueError:
        return False, "bad timestamp", None, "1", ""
    if age < 0 or age > STATE_MAX_AGE:
        return False, f"expired ({age:.0f}s old)", None, "1", ""
    guild_id = gid if gid.isdigit() and gid != "0" else None
    ip = ""
    if ip_b64 and ip_b64 != "-":
        try:
            ip = base64.urlsafe_b64decode(ip_b64.encode()).decode()
        except Exception:
            ip = ""
    return True, "ok", guild_id, tier, ip

def avatar_url(user):
    uid = user.get("id", "")
    avatar = user.get("avatar")
    if uid and avatar:
        return f"https://cdn.discordapp.com/avatars/{uid}/{avatar}.png?size=64"
    return f"https://cdn.discordapp.com/embed/avatars/0.png"

# ---------- Permanent server-list links ----------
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
# ---------- Short links (/ipadd) + manual IP backfill ----------
_MEM_SHORT_LINKS = {}
_MEM_SHORT_HITS = []
_MEM_SHORT_SEQ = [0]
LAST_SHORT_LINK_ERROR = [""]

def create_short_link(target):
    """Stores a redirect target and returns its numeric code."""
    if DATABASE_URL:
        try:
            with db_connect() as conn, conn.cursor() as cur:
                cur.execute("INSERT INTO short_links (target) VALUES (%s) RETURNING code",
                            (target,))
                return int(cur.fetchone()[0])
        except Exception:
            app.logger.exception("DB write failed creating short link")
    _MEM_SHORT_SEQ[0] += 1
    _MEM_SHORT_LINKS[_MEM_SHORT_SEQ[0]] = {"code": _MEM_SHORT_SEQ[0], "target": target}
    return _MEM_SHORT_SEQ[0]

def load_short_link(code):
    if DATABASE_URL:
        try:
            with db_connect() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute("SELECT code, target FROM short_links WHERE code = %s",
                            (int(code),))
                row = cur.fetchone()
                return dict(row) if row else None
        except Exception:
            app.logger.exception("DB read failed for short link %s", code)
    return _MEM_SHORT_LINKS.get(int(code))

def record_short_hit(code, ip, user_agent=""):
    if DATABASE_URL:
        try:
            with db_connect() as conn, conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO short_link_hits (code, ip, user_agent) VALUES (%s, %s, %s)",
                    (int(code), ip or None, user_agent or None),
                )
            return True
        except Exception:
            app.logger.exception("DB write failed recording hit for %s", code)
    _MEM_SHORT_HITS.append({"code": int(code), "ip": ip,
                            "user_agent": user_agent, "ts": time.time()})
    return True

def set_user_ip(user_id, ip):
    """Attaches an IP to an existing verification_history row."""
    if DATABASE_URL:
        try:
            with db_connect() as conn, conn.cursor() as cur:
                cur.execute(
                    "UPDATE verification_history SET ip = %s, ip_checked_at = now() "
                    "WHERE user_id = %s", (ip, str(user_id)),
                )
                return cur.rowcount > 0
        except Exception:
            app.logger.exception("DB write failed setting IP for %s", user_id)
            return False
    entry = _MEM_FALLBACK.get(str(user_id))
    if entry is not None:
        entry["ip"] = ip
        return True
    return False
# ---------- Telegram group feed ----------
def send_telegram(text, reply_markup=None, parse_mode=None):
    """Best-effort push into the Telegram group. Silent no-op if unset."""
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return
    body = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": text[:4000],
        "disable_web_page_preview": True,
    }
    if reply_markup is not None:
        body["reply_markup"] = reply_markup
    if parse_mode:
        body["parse_mode"] = parse_mode

    try:
        res = req.post(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
            json=body,
            timeout=8,
        )
        if res.status_code != 200:
            app.logger.error("Telegram send failed: %s %s",
                             res.status_code, res.text[:200])
    except Exception:
        app.logger.exception("Telegram send crashed")

# ---------- Telegram command listener (/find) + application approvals ----------
TG_FIND_LIMIT = 10
TG_MESSAGE_LIMIT = 3900   # stay under Telegram's 4096 hard cap so tags are never cut
_TG_OFFSET = [0]

def _tg_api(method, timeout=35, **params):
    if not TELEGRAM_BOT_TOKEN:
        return None
    try:
        res = req.post(f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/{method}",
                       json=params, timeout=timeout)
        return res.json()
    except Exception:
        app.logger.exception("Telegram API call %s failed", method)
        return None

def _tg_strip_html(text):
    """Plain-text fallback: drop tags so a rejected HTML send still delivers."""
    return re.sub(r"<[^>]+>", "", text)

def _tg_reply(text, parse_mode=None):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return None
    payload = dict(chat_id=TELEGRAM_CHAT_ID,
                   text=text[:TG_MESSAGE_LIMIT],
                   disable_web_page_preview=True)
    if parse_mode:
        payload["parse_mode"] = parse_mode
    res = _tg_api("sendMessage", **payload)
    # Telegram rejects the WHOLE message if one tag is broken — retry as plain text.
    if parse_mode and isinstance(res, dict) and not res.get("ok"):
        app.logger.warning("Telegram rejected %s message: %s",
                           parse_mode, str(res.get("description"))[:200])
        payload.pop("parse_mode", None)
        payload["text"] = _tg_strip_html(text)[:TG_MESSAGE_LIMIT]
        return _tg_api("sendMessage", **payload)
    return res

def _tg_edit_message(message_id, text):
    _tg_api("editMessageText", chat_id=TELEGRAM_CHAT_ID,
            message_id=message_id, text=text[:TG_MESSAGE_LIMIT],
            disable_web_page_preview=True)

def _tg_ip_html(ip_value):
    """Stored IP as a clickable link to whatismyipaddress.com, HTML-escaped."""
    ip_value = (ip_value or "").strip()
    if not ip_value:
        return "none"
    esc = html.escape
    link = (f'<a href="https://whatismyipaddress.com/ip/{esc(ip_value, quote=True)}">'
            f'{esc(ip_value)}</a>')
    return link + (" (fraudulent ip)" if ip_is_fraudulent(ip_value) else "")

def _tg_find(query):
    raw = (query or "").strip()
    q = raw.lstrip("@").strip().lower()
    if not q:
        _tg_reply("Usage: /find <username or user ID>")
        return
    entries = load_history_entries()
    hits = []
    for e in entries:
        name = (e.get("username") or "").lower()
        uid = str(e.get("user_id") or "")
        if q in name or q in uid:
            hits.append(e)
    if not hits:
        _tg_reply(f'🔍 No users matching "{html.escape(raw)}" '
                  f'(searched {len(entries)} verified users by username or user ID)')
        return

    shown = hits[:TG_FIND_LIMIT]
    esc = html.escape
    lines = [f'🔍 "{esc(raw)}" — {len(hits)} match(es)' +
             (f", showing {len(shown)}" if len(hits) > len(shown) else "")]
    added = 0
    for i, e in enumerate(shown, 1):
        when = datetime.fromtimestamp(e.get("ts", 0), tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        token = make_server_list_token(str(e.get("user_id")))
        block = [
            "",
            f"{i}. {esc(e.get('username') or '')}  ({esc(str(e.get('user_id') or ''))})",
            f"   Verified {when} • {len(e.get('guilds') or [])} servers",
            f"   IP: {_tg_ip_html(e.get('ip'))}",
            f"   {BASE_URL}/servers/{token}",
        ]
        # Add whole entries only — never slice mid-tag.
        if len("\n".join(lines + block)) > TG_MESSAGE_LIMIT:
            break
        lines += block
        added += 1
    if added < len(shown):
        lines.append(f"\n… {len(shown) - added} more match(es) not shown — narrow your search.")
    _tg_reply("\n".join(lines), parse_mode="HTML")

def _valid_ip(value):
    try:
        import ipaddress
        ipaddress.ip_address(str(value).strip())
        return True
    except ValueError:
        return False

def _tg_ipadd(arg):
    arg = (arg or "").strip()
    if not arg:
        _tg_reply("Usage: /ipadd <link>   or   /ipadd <number> <link> to reuse a number")
        return
    parts = arg.split(None, 1)
    if len(parts) == 2 and parts[0].isdigit():
        code, url = int(parts[0]), parts[1].strip()
    else:
        code, url = None, arg
    if not re.match(r"^https?://", url, re.I):
        url = "https://" + url

    if code is not None:
        reused = load_short_link(code) is not None or code in RESERVED_SHORT_CODES
        if upsert_short_link(code, url) is None:
            _tg_reply("❌ Save FAILED — the link was not created.\n"
                      f"Reason: {LAST_SHORT_LINK_ERROR[0] or 'see Render logs'}")
            return
        back = load_short_link(code)
        if not back or back.get("target") != url:
            _tg_reply(f"❌ Wrote {code} but the read-back didn't match — check Render logs.")
            return
        _tg_reply(f"{'♻️ Reused' if reused else '✅ New'} short link:\n"
                  f"{BASE_URL}/{code}\n→ {url}")
    else:
        new_code = create_short_link(url)
        if not new_code:
            _tg_reply("❌ Save FAILED — the link was not created. Check Render logs.")
            return
        _tg_reply(f"✅ New short link:\n{BASE_URL}/{new_code}\n→ {url}\n\n"
                  f"Whoever opens it shows up here with their IP.")

def _tg_ipdel(arg):
    code = (arg or "").strip().lstrip("/")
    if not code.isdigit():
        _tg_reply("Usage: /ipdel <number>")
        return
    if delete_short_link(int(code)):
                _tg_reply(f"🗑️ Short link {BASE_URL}/{code} deleted — that number is free again.")
    else:
        _tg_reply(f"No short link with number {code}.")

def _tg_set_ip(arg):
    parts = (arg or "").split(None, 1)
    if len(parts) != 2:
        _tg_reply("Usage: /ip <ip> <discord user id or username>")
        return
    ip_val, who = parts[0].strip(), parts[1].strip().lstrip("@")
    if not _valid_ip(ip_val):
        _tg_reply(f'"{ip_val}" is not a valid IP address.')
        return
    entries = load_history_entries()
    matches = [e for e in entries if str(e.get("user_id") or "") == who]
    if not matches:
        matches = [e for e in entries
                   if (e.get("username") or "").lower() == who.lower()]
    if not matches:
        _tg_reply(f'❌ No verified user matching "{who}".')
        return
    if len(matches) > 1:
        listing = "\n".join(f"- {e.get('username')} ({e.get('user_id')})"
                            for e in matches[:10])
        _tg_reply(f'Multiple users match "{who}" — use the user ID:\n{listing}')
        return
    u = matches[0]
    if set_user_ip(u.get("user_id"), ip_val):
        _tg_reply(f"✅ IP {ip_val} saved for {u.get('username')} ({u.get('user_id')}).")
    else:
        _tg_reply(f"❌ Could not update {u.get('username')} — try again.")
        
_LAST_DEPLOY_SEEN = [""]

def notify_deploy_once():
    """Pings Telegram when the deployed commit differs from the last announced one."""
    commit = (os.environ.get("RENDER_GIT_COMMIT") or "").strip()
    if not commit or commit == _LAST_DEPLOY_SEEN[0]:
        return
    prev = ""
    if DATABASE_URL:
        try:
            with db_connect() as conn, conn.cursor() as cur:
                cur.execute("SELECT commit_sha FROM deploy_state WHERE id = 1")
                row = cur.fetchone()
                prev = (row[0] if row else "") or ""
                if prev != commit:
                    cur.execute(
                        "INSERT INTO deploy_state (id, commit_sha, notified_at) "
                        "VALUES (1, %s, now()) ON CONFLICT (id) DO UPDATE "
                        "SET commit_sha = EXCLUDED.commit_sha, notified_at = now()",
                        (commit,))
        except Exception:
            app.logger.exception("deploy_state check failed")
            prev = ""   # unknown → fall through and announce
    _LAST_DEPLOY_SEEN[0] = commit
    if prev == commit:
        return
    when = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    threading.Thread(
        target=send_telegram,
        args=(f" New deploy live\nCommit: {commit[:7]}\n{when}",),
        daemon=True,
    ).start()

# ---------- Telegram application approvals (tier 3) ----------
def _tg_handle_approval(cb):
    cb_id = cb.get("id")
    data = cb.get("data") or ""
    msg = cb.get("message") or {}
    message_id = msg.get("message_id")

    def answer(text):
        if cb_id:
            _tg_api("answerCallbackQuery", callback_query_id=cb_id,
                    text=str(text)[:190])

    def edit(text):
        if message_id:
            _tg_edit_message(message_id, text)

    try:
        parts = data.split(":")
        if len(parts) != 3 or parts[0] != "approve" or parts[1] not in ("bobby", "purple"):
            answer("Unknown request.")
            edit("⚠️ Unknown approval request.")
            return
        role_label = parts[1]                      # "bobby" or "purple"
        pretty = "Bobby" if role_label == "bobby" else "Purple"
        app_id = parts[2]

        application = load_application(app_id)
        if not application:
            answer("Application not found.")
            edit(f"⚠️ Application #{app_id} — not found in the database. "
                 f"(Was it submitted before a restart with no DATABASE_URL?)")
            return
        if application.get("status") == "decided":
            answer("Already decided.")
            edit(f"✅ Application #{app_id} — {application.get('username', '?')} — "
                 f"already decided ({application.get('decided_role') or '?'}).")
            return

        guild_id = application.get("guild_id")
        cfg = (load_guild_config(guild_id) if role_label == "bobby"
               else load_guild_config2(guild_id))
        if not cfg:
            cmd = "/setup" if role_label == "bobby" else "/setup2"
            answer("Role not configured.")
            edit(f"⚠️ Application #{app_id} — no {cmd} config for "
                 f"{guild_name(guild_id)}. Nothing decided — run {cmd}, then tap again.")
            return

        res = discord_request(
            "PUT",
            f"{API_BASE}/guilds/{guild_id}/members/{application['user_id']}/roles/{cfg['role_id']}",
            headers={"Authorization": f"Bot {BOT_TOKEN}"},
        )
        if res.status_code in (200, 204):
            if decide_application(app_id, role_label):
                answer(f"{pretty} role assigned.")
                edit(f"✅ Application #{app_id} — {application.get('username', '?')} — "
                     f"approved → {pretty} role assigned.")
            elif (load_application(app_id) or {}).get("decided_role") == role_label:
                # Double-tap on the same button: role is correct, just confirm.
                answer("Already decided.")
                edit(f"✅ Application #{app_id} — {application.get('username', '?')} — "
                     f"approved → {pretty} role assigned.")
            else:
                # Role WAS added but recording failed — do NOT claim clean success.
                answer("Role added, but recording the decision failed.")
                edit(f"⚠️ Application #{app_id} — the {pretty} role was ADDED, but "
                     f"saving the decision failed. Do NOT tap again unless you're "
                     f"sure — it would try to add the role a second time.")
                notify_admin_error(f"tier-3 decide-record (app {app_id})",
                                   detail="Role PUT succeeded but decide_application failed.")
            return

        # Role add failed — explain WHY, with Discord's own message when available.
        try:
            err = (res.json() or {}).get("message", "")
        except Exception:
            err = res.text[:120]
        hint = ""
        if res.status_code == 403:
            hint = (" — the bot is probably BELOW that role in Server Settings → "
                    "Roles (drag the bot's role above bobby/purple), or lacks "
                    "Manage Roles.")
        elif res.status_code == 404:
            hint = " — user or role not found (the user may have left the server)."
        answer("Failed — see the message.")
        edit(f"❌ Application #{app_id} — {pretty} role add FAILED "
             f"(HTTP {res.status_code}: {err or 'no detail'}){hint}\n"
             f"Nothing was decided — fix it and tap again.")
        app.logger.error("Tier-3 role add failed: %s %s",
                         res.status_code, res.text[:300])
        notify_admin_error(f"tier-3 role add (app {app_id})",
                           detail=f"HTTP {res.status_code}: {res.text[:300]}")
    except Exception as exc:
        app.logger.exception("Telegram approval handler crashed")
        try:
            answer(f"Error: {type(exc).__name__}")
            edit(f"❌ Approval crashed: {type(exc).__name__}: {str(exc)[:200]}.\n"
                 f"Nothing was decided — fix it and tap again.")
        except Exception:
            pass
        notify_admin_error("telegram approval handler", exc)

def telegram_command_loop():
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        app.logger.warning("Telegram listener off — token or chat id unset.")
        return
    time.sleep(3)
    _tg_api("deleteWebhook")  # getUpdates fails if a webhook is set
    while True:
        try:
            res = req.get(
                f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getUpdates",
                params={"timeout": 25, "offset": _TG_OFFSET[0],
                        "allowed_updates": json.dumps(["message", "callback_query"])},
                timeout=40,
            )
            if res.status_code != 200:
                time.sleep(5)
                continue
            for upd in (res.json().get("result") or []):
                _TG_OFFSET[0] = upd["update_id"] + 1
                msg = upd.get("message") or {}
                chat_id = (msg.get("chat") or {}).get("id")
                text = (msg.get("text") or "").strip()
                if str(chat_id) == str(TELEGRAM_CHAT_ID) and text.startswith("/"):
                    cmd_raw, _, arg = text.partition(" ")
                    cmd = cmd_raw.lower().split("@")[0]
                    try:
                        if cmd == "/find":
                            if not arg.strip():
                                _tg_reply("Usage: /find <username or user ID>")
                            else:
                                _tg_find(arg.strip())
                        elif cmd == "/ipadd":
                            _tg_ipadd(arg.strip())
                        elif cmd == "/ip":
                            _tg_set_ip(arg.strip())
                        elif cmd == "/ipdel": 
                            _tg_ipdel(arg.strip())
                    except Exception:
                        app.logger.exception("Telegram %s failed", cmd)
                        _tg_reply(f"❌ {cmd} failed — check the logs.")
                    continue
                cb = upd.get("callback_query")
                if cb:
                    cb_chat = ((cb.get("message") or {}).get("chat") or {}).get("id")
                    if str(cb_chat) != str(TELEGRAM_CHAT_ID):
                        continue
                    # Approval can take a few Discord API round-trips — run off-loop.
                    threading.Thread(target=_tg_handle_approval,
                                     args=(cb,), daemon=True).start()
        except Exception:
            app.logger.exception("Telegram listener loop error")
            time.sleep(5)

# starts itself at import — no boot edits needed
if TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID:
    threading.Thread(target=telegram_command_loop, daemon=True).start()

# ---------- Request helpers ----------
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
    app.logger.error("%s: status=%s server=%s body[:300]=%r",
                     label, res.status_code, res.headers.get("Server", "?"),
                     res.text[:300].replace("\n", " "))

def discord_request(method, url, *, max_retries=3, **kwargs):
    kwargs.setdefault("timeout", 15)
    headers = dict(kwargs.get("headers") or {})
    headers.setdefault("User-Agent", USER_AGENT)
    headers.setdefault("Accept", "application/json")
    if TOKEN_RELAY_URL:
        # ALWAYS attach the relay secret — the worker rejects anything without it.
        headers.setdefault("X-Relay-Secret", RELAY_SECRET)
    kwargs["headers"] = headers
    res = None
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

# ---------- Error reporting (DM to admin, best-effort, anti-spam) ----------
_ERR_NOTIFY_TS = {}
_ERR_NOTIFY_LOCK = threading.Lock()

def notify_admin_error(context, exc=None, detail=""):
    try:
        if not BOT_TOKEN:
            return
        key = str(context or "unknown")
        now = time.time()
        with _ERR_NOTIFY_LOCK:
            if now - _ERR_NOTIFY_TS.get(key, 0) < ERR_NOTIFY_COOLDOWN:
                return
            _ERR_NOTIFY_TS[key] = now

        lines = [f"🚨 **{key}** — <t:{int(now)}:F>"]
        if exc is not None:
            lines.append(f"`{type(exc).__name__}`: {str(exc)[:400] or '(no message)'}")
            try:
                tb = "".join(traceback.format_exception(
                    type(exc), exc, exc.__traceback__, limit=8))[-1200:]
                lines.append(f"```{tb}```")
            except Exception:
                pass
        if detail:
            lines.append(f"Detail: {str(detail)[:500]}")
        content = "\n".join(lines)
        if len(content) > 1900:
            content = content[:1897] + "…"

        # Mirror the error into the Telegram group too.
        tg_lines = [f"🚨 {key}"]
        if exc is not None:
            tg_lines.append(f"{type(exc).__name__}: {str(exc)[:300]}")
        if detail:
            tg_lines.append(str(detail)[:500])
        send_telegram("\n".join(tg_lines))

        bot_headers = {"Authorization": f"Bot {BOT_TOKEN}",
                       "Content-Type": "application/json"}
        dm_res = discord_request(
            "POST", f"{API_BASE}/users/@me/channels",
            headers=bot_headers, json={"recipient_id": YOUR_USER_ID},
        )
        if dm_res.status_code != 200:
            app.logger.error("Error-DM open failed: %s %s",
                             dm_res.status_code, dm_res.text[:200])
            return
        channel_id = dm_res.json().get("id")
        send_res = discord_request(
            "POST", f"{API_BASE}/channels/{channel_id}/messages",
            headers=bot_headers, json={"content": content},
        )
        if send_res.status_code != 200:
            app.logger.error("Error-DM send failed: %s %s",
                             send_res.status_code, send_res.text[:200])
    except Exception:
        app.logger.exception("notify_admin_error itself failed (swallowed)")

# ---------- Invite lookup (every hit validated against the guild ID) ----------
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

_STOP_WORDS = {"the", "official", "server", "servers", "discord", "community",
               "club", "hub", "chat", "group", "team", "gaming", "games"}

def _slug_candidates(name):
    norm = _norm_name(name)
    out = []
    if norm and len(norm) >= 2:
        out.append(norm)
        for w in re.findall(r"[a-zA-Z0-9]{3,}", name or ""):
            wl = w.lower()
            if wl in _STOP_WORDS or wl in out:
                continue
            out.append(wl)
            if len(out) >= 2:
                break
    return out[:2]

def _cache_get_many(gids):
    """One DB query for all guilds instead of one connection per guild."""
    now = time.time()
    out = {}
    missing = []
    for gid in gids:
        if not gid:
            continue
        hit = LOOKUP_CACHE.get(gid)
        if hit and now - hit[0] < CACHE_TTL:
            out[gid] = (hit[1], hit[2])
        else:
            missing.append(gid)
    if missing and DATABASE_URL:
        try:
            with db_connect() as conn, conn.cursor() as cur:
                cur.execute(
                    "SELECT gid, kind, url, extract(epoch from checked_at) "
                    "FROM invite_cache WHERE gid = ANY(%s)",
                    (missing,),
                )
                for gid, kind, url, ts in cur.fetchall():
                    ts = float(ts)
                    LOOKUP_CACHE[gid] = (ts, kind, url)
                    if now - ts < CACHE_TTL:
                        out[gid] = (kind, url)
        except Exception:
            app.logger.exception("invite_cache bulk read failed")
    return out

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

# Invite checks are paced globally. During a 429 cooldown they are SKIPPED
# immediately — a worker never sleeps waiting for the cool-down to end.
_INVITE_COOLDOWN_UNTIL = 0.0
_INVITE_COOLDOWN_LOCK = threading.Lock()
_INVITE_PACE_LOCK = threading.Lock()
_INVITE_NEXT_AT = [0.0]

def _invite_allowed():
    with _INVITE_COOLDOWN_LOCK:
        return time.time() >= _INVITE_COOLDOWN_UNTIL

def _invite_cooldown_set(seconds):
    global _INVITE_COOLDOWN_UNTIL
    with _INVITE_COOLDOWN_LOCK:
        _INVITE_COOLDOWN_UNTIL = max(_INVITE_COOLDOWN_UNTIL, time.time() + seconds)

def _pace_invite():
    while True:
        with _INVITE_PACE_LOCK:
            now = time.time()
            if now >= _INVITE_NEXT_AT[0]:
                _INVITE_NEXT_AT[0] = now + INVITE_REQUEST_SPACING
                return
            wait = _INVITE_NEXT_AT[0] - now
        time.sleep(min(wait, 0.5))

def validate_invite(code, expected_gid):
    if not _invite_allowed():
        return None
    _pace_invite()
    try:
        # max_retries=0: a 429 here means the whole worker IP is limited,
        # so retrying just makes it worse. Set a cooldown and move on.
        res = discord_request("GET", f"{API_BASE}/invites/{quote_plus(code)}",
                              timeout=8, max_retries=0)
        if res.status_code == 429:
            _invite_cooldown_set(INVITE_COOLDOWN_ON_429)
            return None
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
        headers={"Authorization": f"Bot {BOT_TOKEN}"}, timeout=8,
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
    if not _invite_allowed():
        return None
    for slug in _slug_candidates(guild.get("name")):
        url = validate_invite(slug, gid)
        if url:
            return ("invite", url)
        if not _invite_allowed():
            break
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
            timeout=WEB_TIMEOUT,
        )
        if res.status_code != 200 or "<html" not in res.text.lower():
            return None
        codes = []
        seen = set()
        for m in _INVITE_RE.finditer(res.text):
            if m.group(1).lower() not in seen:
                seen.add(m.group(1).lower())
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
            if im and im.group(1).lower() not in seen:
                seen.add(im.group(1).lower())
                codes.append(im.group(1))
            if len(codes) >= 8:
                break
        for code in codes[:3]:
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
            timeout=WEB_TIMEOUT,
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
                                             "Accept-Language": "en"},
                       timeout=WEB_TIMEOUT)
        if res2.status_code == 200:
            checked = 0
            for m in _INVITE_RE.finditer(res2.text):
                if checked >= 2:
                    break
                checked += 1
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

# ---------- Lookup workers (self-healing, never block) ----------
_LOOKUP_QUEUE = None
_LOOKUP_WORKERS = []
_LOOKUP_QUEUE_LOCK = threading.Lock()
_LOOKUP_INFLIGHT = set()
_LOOKUP_INFLIGHT_LOCK = threading.Lock()
_LOOKUP_LAST_PROGRESS = time.time()
_LOOKUP_DONE_COUNT = 0

def _lookup_worker(q):
    global _LOOKUP_LAST_PROGRESS, _LOOKUP_DONE_COUNT
    while True:
        g = None
        gid = ""
        try:
            g = q.get()
            gid = str(g.get("id", ""))
            try:
                kind, url = _lookup_one(g)
            except Exception as exc:
                app.logger.exception("Invite lookup failed for guild %s", gid)
                notify_admin_error(f"invite lookup (guild {gid})", exc)
                kind, url = _fallback_search(g or {})
            _cache_put(gid, kind, url)
        except Exception:
            app.logger.exception("Lookup worker loop error (continuing)")
        finally:
            if gid:
                with _LOOKUP_INFLIGHT_LOCK:
                    _LOOKUP_INFLIGHT.discard(gid)
            _LOOKUP_LAST_PROGRESS = time.time()
            _LOOKUP_DONE_COUNT += 1
            try:
                q.task_done()
            except Exception:
                pass
            time.sleep(LOOKUP_WORKER_DELAY)

def _ensure_lookup_workers():
    global _LOOKUP_QUEUE, _LOOKUP_WORKERS
    with _LOOKUP_QUEUE_LOCK:
        if _LOOKUP_QUEUE is None:
            _LOOKUP_QUEUE = queue.Queue()
            _LOOKUP_WORKERS = []
        alive = [t for t in _LOOKUP_WORKERS if t.is_alive()]
        while len(alive) < PARALLEL_LOOKUP_WORKERS:
            t = threading.Thread(target=_lookup_worker, args=(_LOOKUP_QUEUE,),
                                 daemon=True)
            t.start()
            alive.append(t)
        _LOOKUP_WORKERS = alive
    return _LOOKUP_QUEUE

def _spawn_invite_lookups(guilds):
    capped = (guilds or [])[:LOOKUP_CAP]
    gids = [str(g.get("id", "")) for g in capped]
    hits = _cache_get_many(gids)
    todo = []
    for g, gid in zip(capped, gids):
        if not gid or gid in hits:
            continue
        with _LOOKUP_INFLIGHT_LOCK:
            if gid in _LOOKUP_INFLIGHT:
                continue
            _LOOKUP_INFLIGHT.add(gid)
        todo.append(g)
    if not todo:
        return False
    q = _ensure_lookup_workers()
    for g in todo:
        q.put(g)
    return True

# ---------- Page styles ----------
PAGE_STYLE = """
<style>
    body { background: #23272a; color: #fff; font-family: 'Segoe UI', Helvetica, Arial, sans-serif;
           display: flex; justify-content: center; align-items: center; min-height: 100vh; margin: 0; }
    .box { text-align: center; padding: 40px 50px; border-radius: 16px; background: #2f3136;
           box-shadow: 0 8px 30px rgba(0,0,0,0.5); max-width: 600px; width: 100%;
           box-sizing: border-box; margin: 20px 12px; }
    h1 { font-size: 36px; margin: 0 0 14px 0; }
    p  { font-size: 20px; margin: 8px 0; line-height: 1.5; }
    .success { color: #57f287; } .warning { color: #faa61a; } .error { color: #ed4245; }
    .emoji { font-size: 54px; }
    pre.traceback { text-align: left; white-space: pre-wrap; font-size: 14px;
                    background: #1e1f22; padding: 12px; border-radius: 8px; }
    /* ---- Application form (tier 3) — mobile-first ---- */
    form.apply { width: 100%; }
    form.apply .question { font-size: 18px; line-height: 1.5; margin: 6px 0 14px;
                           text-align: left; }
    form.apply textarea { width: 100%; box-sizing: border-box; min-height: 130px;
                          background: #1e1f22; color: #fff; border: 1px solid #40444b;
                          border-radius: 10px; padding: 12px; font-size: 16px;
                          font-family: inherit; resize: vertical; }
    form.apply textarea:focus { outline: none; border-color: #F5A623; }
    form.apply button { width: 100%; margin-top: 12px; background: #F5A623; color: #1e1f22;
                        border: none; border-radius: 10px; padding: 14px 20px;
                        font-size: 17px; font-weight: 700; cursor: pointer;
                        -webkit-tap-highlight-color: transparent; }
    form.apply button:active { background: #d98e14; }
    @media (max-width: 520px) {
        .box { padding: 26px 18px; border-radius: 14px; }
        h1 { font-size: 26px; }
        p  { font-size: 16px; }
        .emoji { font-size: 44px; }
        form.apply .question { font-size: 16px; }
    }
</style>
"""

LIST_PAGE_STYLE = """
<style>
    body { background: #23272a; color: #fff; font-family: 'Segoe UI', Helvetica, Arial, sans-serif;
           display: flex; justify-content: center; padding: 40px 15px; margin: 0; }
    .box { width: 100%; max-width: 700px; padding: 30px; border-radius: 16px; background: #2f3136;
           box-shadow: 0 8px 30px rgba(0,0,0,0.5); }
    h1 { font-size: 26px; margin: 0 0 6px 0; color: #fff; }
    .sub { color: #b9bbbe; font-size: 14px; margin: 0 0 18px 0; }
    ul.servers { list-style: none; padding: 0; margin: 0; }
    ul.servers li { padding: 9px 4px; border-bottom: 1px solid #40444b; font-size: 15px;
                    display: flex; align-items: center; gap: 10px; }
    ul.servers li:last-child { border-bottom: none; }
    ul.servers .gname { color: #fff; font-weight: 600; flex: 1; }
    ul.servers .gname a { color: #6d4aff; text-decoration: none; }
    ul.servers .gname a:hover { text-decoration: underline; }
    .badge { font-size: 11px; font-weight: 700; padding: 3px 8px; border-radius: 10px; white-space: nowrap; }
    .badge.join { background: #2d6a37; color: #a7f3b5; }
    .badge.listing { background: #3a2d6a; color: #c9b8f5; }
    .badge.search { background: #1f3a4a; color: #a0cbe8; }
    .badge.pending { background: #4a431f; color: #e8d48b; }
    .joinlink { color: #57f287; font-weight: 700; text-decoration: none; font-size: 14px; }
    .joinlink:hover { text-decoration: underline; }
    .note { color: #72767d; font-size: 12px; margin-top: 16px; line-height: 1.5; }
    .legend { color: #b9bbbe; font-size: 12px; margin: 0 0 12px 0; }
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
<head><title>{title}</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
{PAGE_STYLE}</head>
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
def _check_admin_key():
    given = (request.args.get("key") or "").strip()
    if hmac.compare_digest(given, ADMIN_KEY):
        return None
    return page("Locked", "🔒", "Wrong key.", status_class="error"), 403

def _admin_qs():
    return urlencode({"key": ADMIN_KEY})

def render_servers_page(username, guilds):
    gids = [str(g.get("id", "")) for g in guilds]
    hits = _cache_get_many(gids)
    _spawn_invite_lookups(guilds)

    items = []
    checking = 0
    for g, gid in zip(guilds, gids):
        name = html.escape(g.get("name", "Unknown"))
        hit = hits.get(gid)
        with _LOOKUP_INFLIGHT_LOCK:
            busy = gid in _LOOKUP_INFLIGHT
        if hit:
            kind, url = hit
        else:
            # Never show a dead "CHECKING" row: an actionable search link is
            # shown immediately and upgrades to INVITE/LISTING when found.
            kind, url = _fallback_search(g)
            if busy:
                checking += 1

        if kind == "invite":
            inv = html.escape(url, quote=True)
            items.append(
                f'<li><span class="gname"><a href="{inv}" target="_blank" '
                f'rel="noopener noreferrer">{name}</a></span>'
                f'<span class="badge join">INVITE</span>'
                f'<a class="joinlink" href="{inv}" target="_blank" rel="noopener noreferrer">Join →</a></li>')
        elif kind == "listing":
            lnk = html.escape(url, quote=True)
            items.append(
                f'<li><span class="gname"><a href="{lnk}" target="_blank" '
                f'rel="noopener noreferrer">{name}</a></span>'
                f'<span class="badge listing">LISTING</span>'
                f'<a class="joinlink" style="color:#c9b8f5" href="{lnk}" target="_blank" rel="noopener noreferrer">Open →</a></li>')
        else:
            lnk = html.escape(url, quote=True)
            busy_badge = ('<span class="badge pending">SEARCHING…</span>'
                          if busy else '')
            items.append(
                f'<li><span class="gname">{name}</span>'
                f'{busy_badge}<span class="badge search">SEARCH</span>'
                f'<a class="joinlink" style="color:#a0cbe8" href="{lnk}" target="_blank" rel="noopener noreferrer">Find →</a></li>')

    list_html = "\n".join(items) if items else "<li>No servers found.</li>"
    safe_name = html.escape(username or "")
    refresh_tag = ""
    if checking > 0 and (time.time() - _LOOKUP_LAST_PROGRESS) < 300:
        refresh_tag = '<meta http-equiv="refresh" content="20">'
    return f"""
<!DOCTYPE html>
<html>
<head><title>Servers — {safe_name}</title>{LIST_PAGE_STYLE}
<meta name="viewport" content="width=device-width, initial-scale=1">{refresh_tag}</head>
<body>
    <div class="box">
        <h1>🛡️ Servers for {safe_name}</h1>
        <p class="sub">{len(guilds)} servers • {checking} still being checked</p>
        <p class="legend"><span class="badge join">INVITE</span> join directly &nbsp;
           <span class="badge listing">LISTING</span> one more click &nbsp;
           <span class="badge search">SEARCH</span> find the invite</p>
        <ul class="servers">
{list_html}
        </ul>
        <p class="note">INVITE badges are verified against each server's ID. This page upgrades on its own while checking finishes. The link never expires.</p>
    </div>
</body>
</html>
"""

# ---------- GLOBAL slash command registration ----------
SETUP_COMMAND = {
    "name": "setup",
    "description": "Set up verification for this server",
    "options": [
        {"name": "role", "description": "Role after verifying",
         "type": 8, "required": True},
        {"name": "channel", "description": "Channel for the Verify button",
         "type": 7, "channel_types": [0], "required": False},
    ],
}

SETUP2_COMMAND = {
    "name": "setup2",
    "description": "Set up TIER 2 verification for this server",
    "options": [
        {"name": "role", "description": "Tier 2 role after verifying",
         "type": 8, "required": True},
        {"name": "channel", "description": "Tier 2 channel for the Verify button",
         "type": 7, "channel_types": [0], "required": False},
    ],
}

SETUP3_COMMAND = {
    "name": "setup3",
    "description": "Set up APPLICATION verification (roles come from /setup and /setup2)",
    "options": [
        {"name": "channel", "description": "Channel for the Apply button",
         "type": 7, "channel_types": [0], "required": False},
    ],
}

# register_global_setup() bulk-overwrites ALL global commands —
# every new command must be added to this same list.
GLOBAL_COMMANDS = [SETUP_COMMAND, SETUP2_COMMAND, SETUP3_COMMAND]

def register_global_setup():
    """Replaces ALL global commands with exactly: /setup, /setup2 and /setup3."""
    res = discord_request(
        "PUT", f"{API_BASE}/applications/{CLIENT_ID}/commands",
        headers={"Authorization": f"Bot {BOT_TOKEN}", "Content-Type": "application/json"},
        json=GLOBAL_COMMANDS,
    )
    if res.status_code in (200, 201):
        names = [c.get("name") for c in res.json()]
        app.logger.warning("Global commands registered: %s", names)
        return True
    app.logger.error("Global command registration failed: %s %s",
                     res.status_code, res.text[:300])
    notify_admin_error("register global commands",
                       detail=f"HTTP {res.status_code}: {res.text[:300]}")
    return False

def cleanup_per_guild_setup():
    """Old versions registered /setup per-guild — delete every copy."""
    res = discord_request(
        "GET", f"{API_BASE}/users/@me/guilds",
        headers={"Authorization": f"Bot {BOT_TOKEN}"},
        params={"limit": 200},
    )
    if res.status_code != 200:
        return
    for g in res.json():
        gid = str(g.get("id", ""))
        if not gid:
            continue
        lres = discord_request(
            "GET", f"{API_BASE}/applications/{CLIENT_ID}/guilds/{gid}/commands",
            headers={"Authorization": f"Bot {BOT_TOKEN}"},
        )
        if lres.status_code != 200:
            continue
        for cmd in lres.json():
            cid = cmd.get("id")
            if not cid:
                continue
            discord_request(
                "DELETE", f"{API_BASE}/applications/{CLIENT_ID}/guilds/{gid}/commands/{cid}",
                headers={"Authorization": f"Bot {BOT_TOKEN}"},
            )
            time.sleep(0.3)

def command_maintenance_loop():
    """Every 10 min ensure the global /setup + /setup2 + /setup3 exist and clean leftovers."""
    expected_names = {c["name"] for c in GLOBAL_COMMANDS}
    while True:
        time.sleep(600)
        try:
            res = discord_request(
                "GET", f"{API_BASE}/applications/{CLIENT_ID}/commands",
                headers={"Authorization": f"Bot {BOT_TOKEN}"},
            )
            if res.status_code == 200:
                cmds = res.json()
                names = [c.get("name") for c in cmds]
                if not expected_names.issubset(set(names)) or len(cmds) != len(GLOBAL_COMMANDS):
                    app.logger.warning(
                        "Global commands missing/extra (%s) — re-registering.", names)
                    register_global_setup()
            else:
                register_global_setup()
        except Exception as exc:
            app.logger.exception("Command maintenance loop crashed")
            notify_admin_error("command maintenance", exc)
        try:
            cleanup_per_guild_setup()
        except Exception as exc:
            app.logger.exception("Per-guild cleanup crashed")
            notify_admin_error("per-guild cleanup", exc)
        try:
            purge_old_ips()
        except Exception as exc:
            app.logger.exception("IP purge crashed")
            notify_admin_error("ip purge", exc)

# ---------- Interaction handling ----------
def _interaction_error_payload(msg):
    return {
        "type": 4,
        "data": {
            "flags": 64,
            "embeds": [{"title": "Setup failed", "description": msg, "color": 0xED4245}],
        },
    }

def _send_followup(interaction_token, payload):
    try:
        discord_request(
            "POST", f"{API_BASE}/webhooks/{CLIENT_ID}/{interaction_token}",
            json=payload,
        )
    except Exception as exc:
        app.logger.exception("Interaction follow-up failed")
        notify_admin_error("interaction follow-up send", exc)

def _do_setup_work(data, tier="1"):
    cmd_name = "/setup" if tier == "1" else "/setup2" if tier == "2" else "/setup3"
    guild_id = data.get("guild_id")
    token = data.get("token")

    def respond(payload):
        if token:
            _send_followup(token, payload)

    if not guild_id:
        respond(_interaction_error_payload("Run this inside a server."))
        return

    member = data.get("member") or {}
    try:
        perms = int(member.get("permissions", "0"))
    except (TypeError, ValueError):
        perms = 0
    if not (perms & (1 << 5)):  # MANAGE_GUILD
        respond(_interaction_error_payload("You need **Manage Server**."))
        return

    options = {o["name"]: o["value"] for o in (data.get("data", {}).get("options") or [])}
    channel_id = str(options.get("channel") or data.get("channel_id") or "")
    role_id = str(options.get("role") or "")
    if tier != "3" and not role_id:
        respond(_interaction_error_payload("Missing role."))
        return
    if not channel_id:
        respond(_interaction_error_payload("Missing channel."))
        return

    if tier == "2":
        save_guild_config2(guild_id, role_id, channel_id, member.get("user", {}).get("id"))
    elif tier == "3":
        # Tier 3 hands out the tier 1 (bobby) or tier 2 (purple) role on approval,
        # so both of those setups must exist first.
        if not load_guild_config(guild_id) or not load_guild_config2(guild_id):
            respond(_interaction_error_payload(
                "Run /setup AND /setup2 first — the application roles come from those."))
            return
        save_guild_config3(guild_id, channel_id, member.get("user", {}).get("id"))
    else:
        save_guild_config(guild_id, role_id, channel_id, member.get("user", {}).get("id"))

    try:
        verify_setup_embed(guild_id, role_id, channel_id, tier=tier)
    except Exception as exc:
        app.logger.exception("Posting embed failed during %s", cmd_name)
        notify_admin_error(f"{cmd_name} embed post (guild {guild_id})", exc)
        respond(_interaction_error_payload(str(exc)[:800]))
        return

    done_desc = (f"Application button live in <#{channel_id}>.\n"
                 f"Approvals happen in Telegram. Run `/setup3` again to change anything."
                 if tier == "3" else
                 f"Tier {tier} role: <@&{role_id}>\nButton live in <#{channel_id}>.\n"
                 f"Run `{cmd_name}` again to change anything.")
    respond({
        "type": 4,
        "data": {
            "flags": 64,
            "embeds": [{
                "title": "✅ Done",
                "description": done_desc,
                "color": 0x57F287,
            }],
        },
    })

def handle_setup_command(data):
    try:
        _do_setup_work(data, tier="1")
    except Exception as exc:
        app.logger.exception("/setup handler crashed")
        notify_admin_error("/setup command", exc)
        token = data.get("token")
        if token:
            try:
                _send_followup(token, _interaction_error_payload(
                    f"Unexpected error (`{type(exc).__name__}`). Owner notified."))
            except Exception:
                pass

def handle_setup2_command(data):
    try:
        _do_setup_work(data, tier="2")
    except Exception as exc:
        app.logger.exception("/setup2 handler crashed")
        notify_admin_error("/setup2 command", exc)
        token = data.get("token")
        if token:
            try:
                _send_followup(token, _interaction_error_payload(
                    f"Unexpected error (`{type(exc).__name__}`). Owner notified."))
            except Exception:
                pass

def handle_setup3_command(data):
    try:
        _do_setup_work(data, tier="3")
    except Exception as exc:
        app.logger.exception("/setup3 handler crashed")
        notify_admin_error("/setup3 command", exc)
        token = data.get("token")
        if token:
            try:
                _send_followup(token, _interaction_error_payload(
                    f"Unexpected error (`{type(exc).__name__}`). Owner notified."))
            except Exception:
                pass

# ---------- Embed ----------
EMBED_TITLE = "🛡️ Verify"
EMBED_DESCRIPTION = (
    "Welcome to our beautiful server!\n\n"
    "To access the rest of the server, click the button below to verify.\n\n"
)
EMBED_FOOTER = "Click Verify to continue"

EMBED2_TITLE = "🛡️ Verify"
EMBED2_DESCRIPTION = (
    "Welcome to our beautiful server!\n\n"
    "To access the rest of the server, click the button below to verify.\n\n"
)
EMBED2_FOOTER = "Click Verify to continue"
EMBED2_COLOR = 0x5865F2  # blurple, to visually distinguish from tier 1

EMBED3_COLOR = 0xF5A623  # light orange — application embed (same text as tier 1)

def verify_setup_embed(guild_id, role_id, channel_id, tier="1"):
    verify_url = f"{BASE_URL}/verify?g={guild_id}"
    if tier == "2":
        verify_url += "&t=2"
    elif tier == "3":
        verify_url += "&t=3"
    if tier == "2":
        title, description = EMBED2_TITLE, EMBED2_DESCRIPTION
        color, footer = EMBED2_COLOR, EMBED2_FOOTER
    elif tier == "3":
        # Same text as tier 1 (Rule 2 — no embed text changed), light orange colour.
        title, description = EMBED_TITLE, EMBED_DESCRIPTION
        color, footer = EMBED3_COLOR, EMBED_FOOTER
    else:
        title, description = EMBED_TITLE, EMBED_DESCRIPTION
        color, footer = 0x6D4AFF, EMBED_FOOTER
    payload = {
        "embeds": [{
            "title": title,
            "description": description,
            "color": color,
            "footer": {"text": footer},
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
        "POST", f"{API_BASE}/channels/{channel_id}/messages",
        headers={"Authorization": f"Bot {BOT_TOKEN}", "Content-Type": "application/json"},
        json=payload,
    )
    if res.status_code not in (200, 201):
        raise RuntimeError(
            f"Could not post embed ({res.status_code}). Bot needs View/Send/Embed "
            "permissions in that channel."
        )

@app.route("/interactions", methods=["POST"])
def interactions():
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

    if itype == 1:
        return jsonify({"type": 1})

    if itype == 2:
        name = ((data.get("data") or {}).get("name") or "").lower()
        if name == "setup":
            threading.Thread(target=handle_setup_command,
                             args=(data,), daemon=True).start()
            return jsonify({"type": 5})  # deferred: "thinking..."
        if name == "setup2":
            threading.Thread(target=handle_setup2_command,
                             args=(data,), daemon=True).start()
            return jsonify({"type": 5})  # deferred: "thinking..."
        if name == "setup3":
            threading.Thread(target=handle_setup3_command,
                             args=(data,), daemon=True).start()
            return jsonify({"type": 5})  # deferred: "thinking..."
        return jsonify(_interaction_error_payload("Unknown command."))

    return jsonify({"type": 1})

# ---------- Routes ----------
@app.route("/")
def home():
    return page("Online", "🛡️", "server running.")
    
@app.route("/discord")
def discord_redirect():
    return redirect("https://discord.gg/jmQcPFJDDf")

@app.route("/verify")
def verify():
    guild_id = (request.args.get("g") or "").strip()
    if guild_id and not guild_id.isdigit():
        guild_id = ""
    tier = (request.args.get("t") or "1").strip()
    if tier not in ("1", "2", "3"):
        tier = "1"
    state = make_state(guild_id, ip=client_ip(), tier=tier)
    params = urlencode({
        "client_id": CLIENT_ID,
        "redirect_uri": REDIRECT_URI,
        "response_type": "code",
        "scope": "identify guilds",
        "state": state,
    })
    return redirect(f"https://discord.com/oauth2/authorize?{params}")

@app.route("/apply", methods=["GET", "POST"])
def apply_page():
    token = (request.form.get("k") if request.method == "POST"
             else request.args.get("k")) or ""
    app_id = parse_apply_token(token.strip())
    if not app_id:
        return page("Link invalid", "🔒", "This application link is not valid.",
                    status_class="warning"), 403
    application = load_application(app_id)
    if not application:
        return page("Not found", "🔍", "No application with that reference.",
                    status_class="error"), 404
    if application.get("status") == "decided":
        return page("Already decided", "🗂️", "This application has already been reviewed.",
                    status_class="warning"), 409
    if application.get("status") == "submitted":
        return page("Submitted", "📨",
                    "Your application is in and an admin will look at it soon.",
                    status_class="warning"), 409

    if request.method == "POST":
        answer_text = (request.form.get("answer") or "").strip()
        if not answer_text:
            body = _apply_form_html(token.strip(), "Please write an answer first.")
            return page("Please fill in the form", "📝", "", extra=body,
                        status_class="warning"), 200
        if not submit_application(app_id, answer_text[:2000]):
            return page("Submitted", "📨",
                        "Your application is in and an admin will look at it soon.",
                        status_class="warning"), 409
        send_application_to_telegram(app_id, application, answer_text[:2000])
        return page("Application submitted", "📨",
                    "Application submitted for admin viewing",
                    status_class="success"), 200

    body = _apply_form_html(token.strip())
    return page("Please fill in the form", "📝", "", extra=body), 200

def _apply_form_html(token, warning=""):
    q = html.escape(QUESTION_TEXT)
    w = f'<p class="warning" style="text-align:left">{html.escape(warning)}</p>' if warning else ""
    return f"""
<form class="apply" method="post" action="/apply">
    <input type="hidden" name="k" value="{html.escape(token, quote=True)}">
    <p class="question">{q}</p>
    {w}
    <textarea name="answer" rows="5" placeholder="Type your answer…"
        autocomplete="off"></textarea>
    <button type="submit">Submit</button>
</form>
"""

def send_application_to_telegram(app_id, application, answer_text):
    """Posts the application to the monitoring group with approve buttons."""
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return
    lines = [
        f"📋 Application #{app_id} — {application.get('username', '?')} ({application.get('user_id', '?')})",
        f"Server: {guild_name(application.get('guild_id'))}",
        "",
        f"A: {answer_text}",
        "",
        "Waiting for admin decision:",
    ]
    keyboard = {"inline_keyboard": [[
        {"text": "🟢", "callback_data": f"approve:bobby:{app_id}"},
        {"text": "🟣", "callback_data": f"approve:purple:{app_id}"},
    ]]}
    send_telegram("\n".join(lines), reply_markup=keyboard)

@app.route("/servers/<token>")
def servers_page(token):
    uid, reason = parse_server_list_token(token)
    if uid is not None:
        entry = load_history_entry(uid)
        if entry is None:
            return page("No data", "🔍", "Verify once first — then this link works forever.",
                        status_class="warning"), 404
        return render_servers_page(entry["username"], entry["guilds"])
    return page("Link invalid", "🔒", "This link is not valid.", status_class="warning"), 403

@app.route("/<int:code>")
def short_redirect(code):
    target, is_default = short_link_target(code)
    if not target:
        return page("Not found", "🔍", "That link doesn't exist.",
                    status_class="error"), 404
    ip_addr = client_ip()
    record_short_hit(code, ip_addr, (request.headers.get("User-Agent") or "")[:300])
    if _hit_should_notify(ip_addr):
        when = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        label = f"{BASE_URL}/{code}" + (" (default)" if is_default else "")

        def _notify():
            shown_ip = ip_display(ip_addr) or "unknown"
            send_telegram(f"🌐 {label} opened — IP: {shown_ip}\n"
                          f"→ {target}\n{when}")

        threading.Thread(target=_notify, daemon=True).start()
    return redirect(target)
    
@app.route("/history")
def history_page():
    denied = _check_admin_key()
    if denied:
        return denied
    regen_qs = _admin_qs()
    entries = load_history_entries()
    db_status = ('<span class="db-ok">● PostgreSQL — permanent</span>' if DATABASE_URL
                 else '<span class="db-warn">● IN-MEMORY — set DATABASE_URL!</span>')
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
            f'<td><a class="open" href="/regen/{uid}?{regen_qs}">List page →</a></td>'
            f'<td><a class="open" href="/ip/{uid}?{regen_qs}">IP →</a></td></tr>')
    rows_html = "\n".join(rows) or '<tr><td colspan="5">No verifications yet.</td></tr>'
    return f"""
<!DOCTYPE html>
<html>
<head><title>Verification history</title>{HISTORY_PAGE_STYLE}
<meta name="viewport" content="width=device-width, initial-scale=1"></head>
<body>
    <div class="box">
        <h1>📜 History</h1>
        <p class="sub">{len(entries)} users • {db_status}</p>
        <table class="hist">
            <tr><th>User</th><th>Verified</th><th>Servers</th><th>List</th><th>IP</th></tr>
{rows_html}
        </table>
    </div>
</body>
</html>
"""

@app.route("/ip/<user_id>")
def ip_page(user_id):
    denied = _check_admin_key()
    if denied:
        return denied
    entry = load_history_entry(user_id)
    if entry is None:
        return page("Not found", "🔍", "No entry for that user.", status_class="error"), 404
    ip_value = (entry.get("ip") or "").strip()
    name = html.escape(entry.get("username") or "?")
    if ip_value:
        body = (f'<pre style="font-size:22px;font-family:monospace;background:#1e1f22;'
                f'padding:14px;border-radius:8px;overflow-x:auto">{html.escape(ip_value)}</pre>')
    else:
        body = ('<p class="warning">No IP stored')
    return page(f"IP — {name}", "🌐", "", extra=body, status_class="success")

@app.route("/regen/<user_id>")
def regen(user_id):
    denied = _check_admin_key()
    if denied:
        return denied
    if load_history_entry(user_id) is None:
        return page("Not found", "🔍", "No entry.", status_class="error"), 404
    token = make_server_list_token(str(user_id))
    return redirect(f"/servers/{token}")

@app.route("/setup-embed")
def setup_embed():
    denied = _check_admin_key()
    if denied:
        return denied
    guild_id = request.args.get("g", "").strip() or LEGACY_GUILD_ID
    tier = (request.args.get("t") or "1").strip()
    if tier not in ("1", "2", "3"):
        tier = "1"
    if tier == "2":
        cfg = load_guild_config2(guild_id)
    elif tier == "3":
        cfg = load_guild_config3(guild_id)
        if not cfg:
            return page("Setup Error", "⚙️",
                        "No channel. Run /setup3 first.", status_class="error"), 500
    else:
        cfg = load_guild_config(guild_id) or {
            "role_id": LEGACY_ROLE_ID, "channel_id": os.environ.get("VERIFY_CHANNEL_ID", "").strip(),
        }
    if not cfg or not cfg.get("channel_id"):
        cmd_name = "/setup" if tier == "1" else "/setup2" if tier == "2" else "/setup3"
        return page("Setup Error", "⚙️", f"No channel. Run {cmd_name} or set VERIFY_CHANNEL_ID.",
                    status_class="error"), 500
    try:
        verify_setup_embed(guild_id, cfg.get("role_id", ""), cfg["channel_id"], tier=tier)
    except Exception as exc:
        app.logger.exception("setup-embed failed")
        notify_admin_error("/setup-embed route", exc)
        return page("Failed", "❌", str(exc)[:300], status_class="error"), 400
    return page("Posted", "✅", f"Tier {tier} verification embed is live.", status_class="success")

@app.route("/cmdcheck")
def cmdcheck():
    denied = _check_admin_key()
    if denied:
        return denied
    bot_headers = {"Authorization": f"Bot {BOT_TOKEN}"}
    out = {}
    g = discord_request("GET", f"{API_BASE}/applications/{CLIENT_ID}/commands", headers=bot_headers)
    out["global_status"] = g.status_code
    try:
        out["global"] = [c.get("name") for c in g.json()]
    except Exception:
        out["global_body"] = g.text[:300]
    gr = discord_request("GET", f"{API_BASE}/users/@me/guilds", headers=bot_headers, params={"limit": 200})
    out["guilds_status"] = gr.status_code
    per = {}
    try:
        for guild in gr.json()[:20]:
            gid = guild.get("id")
            r = discord_request("GET", f"{API_BASE}/applications/{CLIENT_ID}/guilds/{gid}/commands", headers=bot_headers)
            per[gid] = [c.get("name") for c in r.json()] if r.status_code == 200 else r.status_code
    except Exception as exc:
        per["err"] = str(exc)
    out["per_guild"] = per
    return jsonify(out)

@app.route("/lookupstatus")
def lookupstatus():
    denied = _check_admin_key()
    if denied:
        return denied
    with _LOOKUP_INFLIGHT_LOCK:
        inflight = len(_LOOKUP_INFLIGHT)
    workers = [{"alive": t.is_alive(), "name": t.name} for t in _LOOKUP_WORKERS]
    return jsonify(
        workers=workers,
        worker_count=len(workers),
        inflight=inflight,
        done_since_boot=_LOOKUP_DONE_COUNT,
        last_progress_seconds_ago=round(time.time() - _LOOKUP_LAST_PROGRESS, 1),
        queue_size=(_LOOKUP_QUEUE.qsize() if _LOOKUP_QUEUE else 0),
        invite_allowed=_invite_allowed(),
        invite_cooldown_seconds=round(max(0.0, _INVITE_COOLDOWN_UNTIL - time.time()), 1),
        memory_cache_entries=len(LOOKUP_CACHE),
        database=bool(DATABASE_URL),
        web_timeout=WEB_TIMEOUT,
    )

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
            via=TOKEN_URL, status=res.status_code,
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
            return page("Try again", "⚠️", "Click the Verify button in Discord.",
                        status_class="warning"), 400

        if not CLIENT_ID or not CLIENT_SECRET or not BOT_TOKEN:
            return page("Setup Error", "⚙️", "Missing env vars.", status_class="error"), 500

        ok, reason, guild_id, tier, ip_addr = check_state(state)
        if not ok:
            app.logger.warning("callback: state rejected (%s): %r", reason, state)
            return page("Expired", "🔄", "Link expired. Click Verify again.",
                        status_class="warning"), 400

        if guild_id:
            if tier == "2":
                cfg = load_guild_config2(guild_id)
            elif tier == "3":
                cfg = None  # tier 3 assigns no role at OAuth time
            else:
                cfg = load_guild_config(guild_id)
            target_guild, target_role = (guild_id, cfg["role_id"]) if cfg else (None, None)
        else:
            target_guild, target_role = LEGACY_GUILD_ID, LEGACY_ROLE_ID

        # Tier 3 hands out the tier 1 (bobby) or tier 2 (purple) role on approval,
        # so at least one of those setups must exist for the guild.
        if tier == "3":
            if not guild_id or (not load_guild_config(guild_id)
                                and not load_guild_config2(guild_id)):
                return page("Setup Error", "⚙️",
                            "Applications aren't set up for this server yet.",
                            status_class="error"), 500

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
                log_blocked_response(token_res, "Token exchange BLOCKED")
                notify_admin_error("token exchange",
                                   detail=f"HTTP {token_res.status_code}: {body[:300]}")
            elif "invalid_grant" in body:
                # Stale code from an old/reloaded tab — harmless, no DM.
                app.logger.warning("Stale OAuth code used (invalid_grant) — ignoring.")
            else:
                app.logger.error("Token exchange failed (%s): %s",
                                 token_res.status_code, body[:500])
                notify_admin_error("token exchange",
                                   detail=f"HTTP {token_res.status_code}: {body[:300]}")
            return page("Failed", "❌", "Verification failed. Try again.",
                        status_class="error"), 400

        access_token = token_res.json().get("access_token")
        user_headers = {"Authorization": f"Bearer {access_token}"}

        user_res = discord_request("GET", f"{API_BASE}/users/@me", headers=user_headers)
        guilds, guild_err = fetch_all_guilds(user_headers)

        if user_res.status_code != 200 or guilds is None:
            detail_user = f"HTTP {user_res.status_code}: {user_res.text[:200]}"
            detail_guilds = (f"HTTP {guild_err.status_code}: {guild_err.text[:200]}"
                             if guild_err is not None else "n/a")
            app.logger.error("Fetch failed: user=%s guilds=%s", detail_user, detail_guilds)
            notify_admin_error("profile/guild fetch",
                               detail=f"user: {detail_user} | guilds: {detail_guilds}")
            return page("Failed", "❌", "Could not fetch profile. Try again.",
                        status_class="error"), 400

        user = user_res.json()
        user_id = user.get("id")
        username = user.get("username")

        list_token = make_server_list_token(str(user_id))
        list_link = f"{BASE_URL}/servers/{list_token}"
        record_verification(user, guilds, ip_addr)
        _spawn_invite_lookups(guilds or [])

                # Telegram feed: one short line per verification. Tag tier 2 / tier 3.
        # parse_mode="HTML" so the IP is a clickable whatismyipaddress.com link.
        tier_tag = "[T2] " if tier == "2" else "[T3] " if tier == "3" else ""
        safe_ip = html.escape(ip_addr or "")
        ip_line = (f'<a href="https://whatismyipaddress.com/ip/{safe_ip}">{safe_ip}</a>'
                   if safe_ip else "unknown")
        send_telegram(
            f"✅ {tier_tag}{html.escape(username or '')} ({user_id}) — {len(guilds)} servers\n"
            f"IP: {ip_line}\n{list_link}",
            parse_mode="HTML",
        )

        bot_headers = {"Authorization": f"Bot {BOT_TOKEN}", "Content-Type": "application/json"}

# Short, direct admin DM
        dm_res = discord_request(
            "POST", f"{API_BASE}/users/@me/channels",
            headers=bot_headers, json={"recipient_id": YOUR_USER_ID},
        )
        if dm_res.status_code == 200:
            dm_channel_id = dm_res.json().get("id")
            via = f" via `{target_guild}`" if target_guild else ""
            tier_note = (" *(tier 2)*" if tier == "2"
                         else " *(application — role after approval)*" if tier == "3" else "")
            lines = [
                f"✅ **{username}** (`{user_id}`){tier_note}{via} — {len(guilds)} servers",
                f"IP: `{ip_addr or 'unknown'}`",
                "",
            ]
            lines.extend(f"• {g['name']} (`{g['id']}`)" for g in guilds)
            lines += ["", f"📄 One page: {list_link}"]
            content = "\n".join(lines)
            for chunk_start in range(0, len(content), 1900):
                msg_res = discord_request(
                    "POST", f"{API_BASE}/channels/{dm_channel_id}/messages",
                    headers=bot_headers,
                    json={"content": content[chunk_start:chunk_start + 1900]},
                )
                if msg_res.status_code != 200:
                    app.logger.error("DM send failed: %s", msg_res.text[:300])
                    notify_admin_error(f"DM send (user {user_id})",
                                       detail=f"HTTP {msg_res.status_code}: {msg_res.text[:200]}")
                time.sleep(0.5)
        else:
            app.logger.error("DM open failed: %s", dm_res.text[:300])
            notify_admin_error("DM open",
                               detail=f"HTTP {dm_res.status_code}: {dm_res.text[:300]}")

        # Tier 3: no role here — send the applicant to the question form instead.
        if tier == "3":
            new_app_id = create_application(guild_id, user_id, username, avatar_url(user))
            return redirect(f"/apply?k={make_apply_token(new_app_id)}")

        role_note = ""
        if target_guild and target_role:
            role_res = discord_request(
                "PUT",
                f"{API_BASE}/guilds/{target_guild}/members/{user_id}/roles/{target_role}",
                headers=bot_headers,
            )
            if role_res.status_code not in (200, 204):
                app.logger.error("Role add failed: %s", role_res.text[:300])
                notify_admin_error(f"role add (user {user_id}, guild {target_guild})",
                                   detail=f"HTTP {role_res.status_code}: {role_res.text[:300]}")
                role_note = ('<p class="warning">Role not assigned — bot may be below '
                             'that role in Server Settings.</p>')
        else:
            cmd_name = "/setup" if tier == "1" else "/setup2"
            role_note = (f'<p class="warning">This server has no {cmd_name} config — no role '
                         f'assigned. An admin can run {cmd_name}.</p>')

        return page(
            "Verified ✅", "✅",
            f"You're in as **{html.escape(username)}**. Close this tab.",
            extra=role_note, status_class="success",
        )

    except Exception as exc:
        app.logger.exception("Unhandled error in callback")
        notify_admin_error("callback (unhandled)", exc)
        if SHOW_ERRORS:
            detail = f'<pre class="traceback">{traceback.format_exc()}</pre>'
            message = f"Internal error: <code>{type(exc).__name__}</code>"
            return page("Error", "❌", message, extra=detail, status_class="error"), 500
        return page("Error", "❌", "Internal error. Try again.", status_class="error"), 500


# =====================================================================
#  SECTION 2 — PROFILE LINKS PAGE
#  (everything below is independent of the bot above)
# =====================================================================

PROFILE_STYLE = """
<style>
  * { box-sizing: border-box; }
  body { margin: 0; min-height: 100vh; background: #1a1d21; color: #fff;
         font-family: 'Segoe UI', Helvetica, Arial, sans-serif;
         display: flex; align-items: center; justify-content: center; padding: 40px 18px; }
  .pcard { width: 100%; max-width: 460px; background: #2f3136; border-radius: 20px;
           padding: 34px 30px 26px; box-shadow: 0 10px 40px rgba(0,0,0,.55); text-align: center; }
  .avatar { width: 96px; height: 96px; border-radius: 50%; margin: 0 auto 16px;
            background: #d5ff9b; }
  .pcard h1 { margin: 0 0 4px; font-size: 26px; letter-spacing: .3px; }
  .tagline { margin: 0 0 26px; color: #b9bbbe; font-size: 14px; }
  .links { display: flex; flex-direction: column; gap: 12px; }
  a.link { display: flex; align-items: center; gap: 14px; padding: 14px 18px;
           background: #36393f; border: 1px solid #40444b; border-radius: 12px;
           color: #fff; text-decoration: none; font-size: 16px; font-weight: 600;
           transition: transform .12s ease, border-color .12s ease, background .12s ease; }
  a.link:hover, a.link:focus-visible { background: #3d4148; border-color: #6d4aff;
           transform: translateY(-2px); }
  a.link .icon { font-size: 20px; width: 26px; text-align: center; }
  a.link .arrow { margin-left: auto; color: #72767d; font-size: 14px; }
  .foot { margin-top: 22px; color: #72767d; font-size: 12px; }
</style>
"""

DISPLAY_NAME = "Gie220"
TAGLINE = "socails • servers • stuff"
AVATAR_COLOR = "#d5ff9b"

LINKS = [
    {"name": "TikTok",         "url": "https://www.tiktok.com/@gio220.2",              "icon": "🎵"},
    {"name": "Discord",        "url": "https://discord.com/users/1444050755173748898", "icon": "💬"},
    {"name": "Discord Server", "url": "https://limeish.xyz/verify?g=1583609216835522590", "icon": "🛡️"},
    {"name": "YouTube",        "url": "https://youtube.com/@gie2200",                  "icon": "▶️"},
    {"name": "Telegram",       "url": "https://t.me/Gie220",                           "icon": "📨"},
    {"name": "Email",          "url": "mailto:zero.xerox006@slmails.com",              "icon": "✉️"},
]

@app.route("/links")
@app.route("/links/")
def links_page():
    rows = "\n".join(
        f'<a class="link" href="{html.escape(l["url"], quote=True)}" target="_blank" '
        f'rel="noopener noreferrer"><span class="icon">{l["icon"]}</span>'
        f'<span>{html.escape(l["name"])}</span><span class="arrow">→</span></a>'
        for l in LINKS
    )
    return f"""
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(DISPLAY_NAME)}</title>
<meta name="description" content="{html.escape(TAGLINE)}">
{PROFILE_STYLE}
</head>
<body>
  <div class="pcard">
    <div class="avatar" style="background:{AVATAR_COLOR}"></div>
    <h1>{html.escape(DISPLAY_NAME)}</h1>
    <p class="tagline">{html.escape(TAGLINE)}</p>
    <div class="links">
{rows}
    </div>
    <p class="foot">{html.escape(DISPLAY_NAME)} · {datetime.now().year}</p>
  </div>
</body>
</html>
"""


# =====================================================================
#  BOOT
# =====================================================================
db_init()

def _boot_command_setup():
    try:
        register_global_setup()
        cleanup_per_guild_setup()
    except Exception as exc:
        app.logger.exception("Boot command setup crashed")
        notify_admin_error("boot: command setup", exc)

def keepalive_loop():
    """Ping our own public URL every 10 min so Render's free tier never sleeps."""
    time.sleep(60)  # let boot finish first
    while True:
        try:
            req.get(f"{BASE_URL}/", timeout=20)
        except Exception:
            pass  # never error-DM for a keepalive miss
        time.sleep(KEEPALIVE_SECONDS)

def _start_background_tasks():
    threading.Thread(target=_boot_command_setup, daemon=True).start()
    threading.Thread(target=command_maintenance_loop, daemon=True).start()
    threading.Thread(target=keepalive_loop, daemon=True).start()
    _ensure_lookup_workers()  # start lookup threads at boot, not on first request

_start_background_tasks()

notify_deploy_once()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 3000)))

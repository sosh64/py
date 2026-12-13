import os
import time
import hmac
import hashlib
import traceback
import secrets
from urllib.parse import urlencode

import requests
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

# When true, unhandled exceptions are shown on the error page (debugging aid).
# Always unset in production once things work.
SHOW_ERRORS = os.environ.get("SHOW_ERRORS", "").strip().lower() == "true"

# Your Cloudflare Worker relay URL, e.g.
# TOKEN_RELAY_URL=https://odd-mouse-2851.giegoques.workers.dev
TOKEN_RELAY_URL = os.environ.get("TOKEN_RELAY_URL", "").strip().rstrip("/")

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
# (Cloudflare rate-limited) egress IPs.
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

STATE_MAX_AGE = 600  # seconds a verify link stays valid
MAX_429_WAIT = 25    # max seconds to sleep on a single 429 inside a request

# Discord requires a descriptive User-Agent on all API requests.
USER_AGENT = "DiscordBot (https://py-jzpq.onrender.com, 1.0)"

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
        # Non-JSON 429 (Cloudflare/proxy): fall back to the Retry-After header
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
        # Authenticate ourselves to the Cloudflare Worker relay
        headers.setdefault("X-Relay-Secret", RELAY_SECRET)
    kwargs["headers"] = headers
    for attempt in range(max_retries + 1):
        try:
            res = req.request(method, url, **kwargs)
        except requests.RequestException:
            # Network hiccup (timeout / connection error) — retry instead of
            # letting it bubble up to the generic 500 handler.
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

        # Build message chunks line-by-line so server names never split
        lines = [f"**User Verified:** {username} (`{user_id}`)"]
        if guilds:
            lines.append(f"**Servers ({len(guilds)}):**")
            lines.extend(f"• {g['name']} (`{g['id']}`)" for g in guilds)
        else:
            lines.append("**Servers:** none found.")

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

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 3000)))

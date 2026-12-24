import os
from datetime import datetime
from flask import Flask, render_template_string

# Mounted under /links by wsgi.py — all routes here are relative to that.
app = Flask(__name__)

# ---------- Edit this list to change the page ----------
LINKS = [
    {"name": "TikTok",        "url": "https://www.tiktok.com/@gio220.2",              "icon": "🎵"},
    {"name": "Discord",       "url": "https://discord.com/users/1444050755173748898", "icon": "💬"},
    {"name": "Discord Server","url": "https://py-jzpq.onrender.com/verify?g=1583609216835522590", "icon": "🛡️"},
    {"name": "YouTube",       "url": "https://youtube.com/@gie2200",                  "icon": "▶️"},
    {"name": "Telegram",      "url": "https://t.me/Gie220",                           "icon": "📨"},
    {"name": "Email",         "url": "mailto:zero.xerox006@slmails.com",              "icon": "✉️"},

    # ---- suggestions: uncomment and fill in the ones you use ----
    # {"name": "GitHub",    "url": "https://github.com/yourname",        "icon": "🐙"},
    # {"name": "Twitter / X", "url": "https://x.com/yourname",           "icon": "🐦"},
    # {"name": "Instagram", "url": "https://instagram.com/yourname",     "icon": "📸"},
    # {"name": "Twitch",    "url": "https://twitch.tv/yourname",         "icon": "🎮"},
    # {"name": "Steam",     "url": "https://steamcommunity.com/id/you",  "icon": "🕹️"},
    # {"name": "Spotify",   "url": "https://open.spotify.com/user/you",  "icon": "🎧"},
    # {"name": "Roblox",    "url": "https://www.roblox.com/users/123",   "icon": "🧱"},
]

DISPLAY_NAME = "Giego"
TAGLINE = "code • servers • stuff"
AVATAR_URL = ""  # optional direct image URL; leave empty for a monogram
ACCENT = "#6d4aff"

PAGE = """
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{{ name }}</title>
<meta name="description" content="{{ tagline }}">
<style>
  * { box-sizing: border-box; }
  body {
    margin: 0; min-height: 100vh;
    background: #1a1d21; color: #fff;
    font-family: 'Segoe UI', Helvetica, Arial, sans-serif;
    display: flex; align-items: center; justify-content: center;
    padding: 40px 18px;
  }
  .card {
    width: 100%; max-width: 460px;
    background: #2f3136; border-radius: 20px;
    padding: 34px 30px 26px;
    box-shadow: 0 10px 40px rgba(0,0,0,.55);
    text-align: center;
  }
  .avatar {
    width: 96px; height: 96px; border-radius: 50%;
    margin: 0 auto 16px; background: {{ accent }};
    display: flex; align-items: center; justify-content: center;
    font-size: 40px; font-weight: 700; color: #fff; overflow: hidden;
  }
  .avatar img { width: 100%; height: 100%; object-fit: cover; }
  h1 { margin: 0 0 4px; font-size: 26px; letter-spacing: .3px; }
  .tagline { margin: 0 0 26px; color: #b9bbbe; font-size: 14px; }
  .links { display: flex; flex-direction: column; gap: 12px; }
  a.link {
    display: flex; align-items: center; gap: 14px;
    padding: 14px 18px; background: #36393f;
    border: 1px solid #40444b; border-radius: 12px;
    color: #fff; text-decoration: none;
    font-size: 16px; font-weight: 600;
    transition: transform .12s ease, border-color .12s ease, background .12s ease;
  }
  a.link:hover, a.link:focus-visible {
    background: #3d4148; border-color: {{ accent }}; transform: translateY(-2px);
  }
  a.link .icon { font-size: 20px; width: 26px; text-align: center; }
  a.link .arrow { margin-left: auto; color: #72767d; font-size: 14px; }
  .foot { margin-top: 22px; color: #72767d; font-size: 12px; }
</style>
</head>
<body>
  <div class="card">
    <div class="avatar">
      {% if avatar_url %}<img src="{{ avatar_url }}" alt="{{ name }}">{% else %}{{ name[0]|upper }}{% endif %}
    </div>
    <h1>{{ name }}</h1>
    <p class="tagline">{{ tagline }}</p>
    <div class="links">
      {% for link in links %}
      <a class="link" href="{{ link.url }}" target="_blank" rel="noopener noreferrer">
        <span class="icon">{{ link.icon }}</span>
        <span>{{ link.name }}</span>
        <span class="arrow">→</span>
      </a>
      {% endfor %}
    </div>
    <p class="foot">{{ name }} · {{ year }}</p>
  </div>
</body>
</html>
"""


@app.route("/")
def index():
    return render_template_string(
        PAGE,
        name=DISPLAY_NAME,
        tagline=TAGLINE,
        avatar_url=AVATAR_URL,
        links=LINKS,
        accent=ACCENT,
        year=datetime.now().year,
    )


@app.route("/health")
def health():
    return {"ok": True}

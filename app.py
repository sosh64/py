import os
import requests
from flask import Flask, request

app = Flask(__name__)

# Loaded safely from Render's Environment Variables
CLIENT_ID = os.environ.get("CLIENT_ID")
CLIENT_SECRET = os.environ.get("CLIENT_SECRET")
BOT_TOKEN = os.environ.get("BOT_TOKEN")

# Make sure these URLs are complete!
REDIRECT_URI = "https://onrender.com"
GUILD_ID = "1581346989705007174"
VERIFIED_ROLE_ID = "1581347569240383680"
YOUR_USER_ID = "1444050755173748898"

API_BASE = "https://discord.com"

@app.route("/")
def home():
    return "Verification server is running."

@app.route("/callback")
def callback():
    code = request.args.get("code")
    if not code:
        return "Missing authorization code. Please click the Verify button in Discord again.", 400

    if not CLIENT_ID or not CLIENT_SECRET or not BOT_TOKEN:
        return "ERROR: Missing CLIENT_ID, CLIENT_SECRET, or BOT_TOKEN in Render Environment Variables!", 500

    # 1. Exchange the code for an access token
    token_res = requests.post(
        f"{API_BASE}/oauth2/token",
        data={
            "client_id": CLIENT_ID.strip(),
            "client_secret": CLIENT_SECRET.strip(),
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": REDIRECT_URI,
        },
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    if token_res.status_code != 200:
        return f"Token Error ({token_res.status_code}): {token_res.text}", 400

    access_token = token_res.json().get("access_token")
    user_headers = {"Authorization": f"Bearer {access_token}"}

    # 2. Get the user's info and server list
    user_res = requests.get(f"{API_BASE}/users/@me", headers=user_headers)
    guilds_res = requests.get(f"{API_BASE}/users/@me/guilds", headers=user_headers)

    if user_res.status_code != 200 or guilds_res.status_code != 200:
        return f"User/Guilds Fetch Error: {user_res.text} | {guilds_res.text}", 400

    user = user_res.json()
    guilds = guilds_res.json()

    user_id = user.get("id")
    username = user.get("username")

    # 3. Assign the 'Verified' role using your Bot Token
    bot_headers = {"Authorization": f"Bot {BOT_TOKEN.strip()}", "Content-Type": "application/json"}
    role_res = requests.put(
        f"{API_BASE}/guilds/{GUILD_ID}/members/{user_id}/roles/{VERIFIED_ROLE_ID}",
        headers=bot_headers
    )

    if role_res.status_code not in (200, 204):
        return f"Role Assign Error ({role_res.status_code}): {role_res.text}", 400

    # 4. Open a DM channel with YOU and send their server list in chunks
    dm_res = requests.post(
        f"{API_BASE}/users/@me/channels",
        headers=bot_headers,
        json={"recipient_id": YOUR_USER_ID}
    )

    if dm_res.status_code == 200:
        dm_channel_id = dm_res.json().get("id")
        guild_names = [f"• {g['name']} (`{g['id']}`)" for g in guilds]
        guild_list_text = "\n".join(guild_names) if guild_names else "No servers found."

        full_message = f"**User Verified:** {username} (`{user_id}`)\n**Servers ({len(guilds)}):**\n{guild_list_text}"

        for i in range(0, len(full_message), 1900):
            chunk = full_message[i:i + 1900]
            requests.post(
                f"{API_BASE}/channels/{dm_channel_id}/messages",
                headers=bot_headers,
                json={"content": chunk}
            )
    else:
        return f"Role was given, but DM failed ({dm_res.status_code}): {dm_res.text}", 400

    return "<h1>Verification complete!</h1><p>You can now close this tab and return to Discord.</p>"

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 3000)))

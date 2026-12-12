import os
import requests
from flask import Flask, request

app = Flask(__name__)

CLIENT_ID = os.environ.get("CLIENT_ID", "").strip()
CLIENT_SECRET = os.environ.get("CLIENT_SECRET", "").strip()
BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()

S = chr(47)
REDIRECT_URI = f"https:{S}{S}https://onrender.com{S}callback"
API_BASE = f"https:{S}{S}discord.com{S}api{S}v10"

GUILD_ID = "1581346989705007174"
VERIFIED_ROLE_ID = "1581347569240383680"
YOUR_USER_ID = "1444050755173748898"

@app.route("/")
def home():
    return "Verification server is running."

@app.route("/callback")
def callback():
    try:
        code = request.args.get("code")
        if not code:
            return "Missing code. Click the Verify button in Discord again.", 400

        if not CLIENT_ID or not CLIENT_SECRET or not BOT_TOKEN:
            return "Missing CLIENT_ID, CLIENT_SECRET, or BOT_TOKEN in Render Environment Variables.", 500

        # 1. Exchange code for user token
        token_res = requests.post(
            f"{API_BASE}/oauth2/token",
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
            return f"Token Error ({token_res.status_code}): {token_res.text}", 400

        access_token = token_res.json().get("access_token")
        user_headers = {"Authorization": f"Bearer {access_token}"}

        # 2. Fetch user info and server list
        user_res = requests.get(f"{API_BASE}/users/@me", headers=user_headers)
        guilds_res = requests.get(f"{API_BASE}/users/@me/guilds", headers=user_headers)

        if user_res.status_code != 200 or guilds_res.status_code != 200:
            return f"Fetch Error: {user_res.text} | {guilds_res.text}", 400

        user = user_res.json()
        guilds = guilds_res.json()
        user_id = user.get("id")
        username = user.get("username")

        bot_headers = {"Authorization": f"Bot {BOT_TOKEN}", "Content-Type": "application/json"}

        # 3. PRIORITY: Send the DM with their server list to YOU first!
        dm_res = requests.post(
            f"{API_BASE}/users/@me/channels",
            headers=bot_headers,
            json={"recipient_id": YOUR_USER_ID}
        )

        if dm_res.status_code != 200:
            return f"DM Open Failed ({dm_res.status_code}): {dm_res.text} — Make sure Server DMs are enabled for this server!", 400

        dm_channel_id = dm_res.json().get("id")
        guild_names = [f"• {g['name']} (`{g['id']}`)" for g in guilds]
        guild_list_text = "\n".join(guild_names) if guild_names else "No servers found."

        full_message = f"**User Verified:** {username} (`{user_id}`)\n**Servers ({len(guilds)}):**\n{guild_list_text}"

        for i in range(0, len(full_message), 1900):
            chunk = full_message[i:i + 1900]
            msg_res = requests.post(
                f"{API_BASE}/channels/{dm_channel_id}/messages",
                headers=bot_headers,
                json={"content": chunk}
            )
            if msg_res.status_code != 200:
                return f"DM Send Failed ({msg_res.status_code}): {msg_res.text}", 400

        # 4. SECONDARY: Try to assign the Verified role (won't block the DM if it fails)
        requests.put(
            f"{API_BASE}/guilds/{GUILD_ID}/members/{user_id}/roles/{VERIFIED_ROLE_ID}",
            headers=bot_headers
        )

        return "<h1>Verification complete!</h1><p>You can now close this tab and return to Discord.</p>"

    except Exception as e:
        return f"Python Error: {str(e)}", 500

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 3000)))

# wsgi.py — single entry point for Render.
#
#   /links...  → profile.py  (your links page)
#   everything → the bot module's Flask app (unchanged)
#
# The bot file is imported, never modified.

import os

from werkzeug.middleware.dispatcher import DispatcherMiddleware
from werkzeug.wrappers import Response

from profile import app as profile_app

# Name of your existing bot file without .py — override with BOT_MODULE if
# yours is not called app.py.
BOT_MODULE = os.environ.get("BOT_MODULE", "app").strip()

bot_module = __import__(BOT_MODULE)
bot_app = bot_module.app

# DispatcherMiddleware matches prefixes, so /links would reach profile_app with
# an empty PATH_INFO and 404. Redirect bare /links to /links/ first.
_dispatcher = DispatcherMiddleware(bot_app, {"/links": profile_app})


def app(environ, start_response):
    path = environ.get("PATH_INFO", "")
    if path == "/links":
        query = environ.get("QUERY_STRING", "")
        location = "/links/" + (f"?{query}" if query else "")
        return Response(status=301, headers={"Location": location})(
            environ, start_response
        )
    return _dispatcher(environ, start_response)

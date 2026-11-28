"""Signed-in browser sessions for recording demos (storyboards/prepare.sh): a Django session made
directly for a seeded user and written as a Playwright storage-state file, so no password is typed,
filmed or stored. Local development only; never part of a request path."""
import json
from importlib import import_module
from pathlib import Path

from django.conf import settings
from django.contrib.auth import BACKEND_SESSION_KEY, HASH_SESSION_KEY, SESSION_KEY, get_user_model


def write(usernames, out_dir) -> list[Path]:
    store = import_module(settings.SESSION_ENGINE).SessionStore
    written = []
    for name in usernames:
        user = get_user_model().objects.get(username=name)
        session = store()
        session[SESSION_KEY] = str(user.pk)
        session[BACKEND_SESSION_KEY] = "django.contrib.auth.backends.ModelBackend"
        session[HASH_SESSION_KEY] = user.get_session_auth_hash()
        session.create()
        state = {"cookies": [{"name": settings.SESSION_COOKIE_NAME, "value": session.session_key,
                              "domain": "localhost", "path": "/", "expires": -1, "httpOnly": True,
                              "secure": False, "sameSite": "Lax"}], "origins": []}
        path = Path(out_dir) / f"demo-auth-{name}.json"
        path.write_text(json.dumps(state))
        written.append(path)
    return written

"""Demo sessions for recording storyboards: a signed-in session file, no password involved."""
import json

import pytest
from django.contrib.auth.models import User
from django.test import Client

from incidents.demo_sessions import write

pytestmark = pytest.mark.django_db


def test_writes_a_session_the_app_accepts(tmp_path, settings):  # the cache session store, as in dev
    User.objects.create_user("t2a")
    [path] = write(["t2a"], tmp_path)
    cookie = json.loads(path.read_text())["cookies"][0]
    assert cookie["name"] == settings.SESSION_COOKIE_NAME
    client = Client()
    client.cookies[cookie["name"]] = cookie["value"]
    assert client.get("/ui/incidents/").status_code == 200  # signed in, not redirected to login

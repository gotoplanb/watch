"""ADR-072: the cloud image serves /static/ itself (WhiteNoise). Locally runserver serves static files under
DEBUG, which hid that gunicorn served none: on staging every page loaded with no theme, no htmx and no
Alpine. These tests run the app with DEBUG off, the way gunicorn runs it."""
import pytest
from django.conf import settings
from django.test import Client, override_settings

ASSETS = [
    ("/static/incidents/watch.css", "text/css"),
    ("/static/incidents/theme.js", "javascript"),
    ("/static/vendor/alpine-3.14.9.min.js", "javascript"),
    ("/static/vendor/htmx-2.0.3.min.js", "javascript"),
]


def test_whitenoise_runs_straight_after_the_security_middleware():
    assert settings.MIDDLEWARE[1] == "whitenoise.middleware.WhiteNoiseMiddleware"


@pytest.mark.parametrize(("path", "kind"), ASSETS)
@override_settings(DEBUG=False, WHITENOISE_USE_FINDERS=True, WHITENOISE_AUTOREFRESH=True)
def test_static_assets_are_served_without_debug(path, kind):
    response = Client().get(path)
    assert response.status_code == 200
    assert kind in response["Content-Type"]


@override_settings(DEBUG=False, WHITENOISE_USE_FINDERS=True, WHITENOISE_AUTOREFRESH=True)
def test_a_missing_asset_is_still_a_404():
    assert Client().get("/static/incidents/no-such-file.css").status_code == 404

"""Watch's own sign-in page (#75) on DRF's login path: themed, same field ids, same behavior."""
import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse

pytestmark = pytest.mark.django_db


def test_login_page_is_watchs_and_signs_in():
    assert reverse("rest_framework:login") == "/api-auth/login/"
    client = Client()
    page = client.get("/api-auth/login/?next=/ui/incidents/").content.decode()
    assert "Sign in · Watch" in page
    assert 'id="id_username"' in page
    assert 'value="/ui/incidents/"' in page
    User.objects.create_user("t1", password="a-long-test-pass")
    bad = client.post("/api-auth/login/", {"username": "t1", "password": "wrong"}).content.decode()
    assert 'role="alert"' in bad
    assert 'value="t1"' in bad
    ok = client.post("/api-auth/login/", {"username": "t1", "password": "a-long-test-pass", "next": "/ui/incidents/"})
    assert ok["Location"] == "/ui/incidents/"

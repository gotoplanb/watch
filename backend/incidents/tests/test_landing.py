"""The root landing links the deployment's own status page, never a hard-coded one."""
import pytest


@pytest.mark.django_db
def test_landing_links_the_configured_status_page(client, settings):
    settings.WATCH_STATUS_PAGE_URL = "https://status.example.com/"
    page = client.get("/").content.decode()
    assert 'href="https://status.example.com"' in page
    assert ">status.example.com</a>" in page


@pytest.mark.django_db
def test_landing_hides_the_link_when_unset(client, settings):
    settings.WATCH_STATUS_PAGE_URL = ""
    assert "Public status" not in client.get("/").content.decode()


def test_landing_is_get_only(client):
    assert client.post("/").status_code == 405

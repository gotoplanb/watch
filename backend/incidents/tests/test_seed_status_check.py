"""ADR-074: a cloud environment seeds a saved HTTP check against its own public status page, so the
investigation flow can run a real check there. Locally (plain-HTTP localhost) it seeds nothing."""
import pytest
from django.core.management import call_command
from django.test import override_settings

from incidents.management.commands.seed_demo import STATUS_PAGE_CHECK, seed_status_page_check
from incidents.models import DiagnosticRule

pytestmark = pytest.mark.django_db


@override_settings(WATCH_STATUS_PAGE_URL="https://status-stg.example.test")
def test_a_cloud_environment_seeds_a_check_of_its_own_status_page():
    rule = seed_status_page_check()
    assert (rule.name, rule.provider, rule.query) == (STATUS_PAGE_CHECK, "http", "https://status-stg.example.test")
    assert (rule.comparator, rule.threshold, rule.minimum_samples) == ("above", 0, 3)


@override_settings(WATCH_STATUS_PAGE_URL="http://localhost:5173")
def test_the_local_loop_seeds_no_status_page_check():
    assert seed_status_page_check() is None
    assert not DiagnosticRule.objects.filter(name=STATUS_PAGE_CHECK).exists()


@override_settings(WATCH_STATUS_PAGE_URL="https://status.example.test")
def test_reseeding_follows_a_changed_status_page_url_without_duplicating():
    seed_status_page_check()
    with override_settings(WATCH_STATUS_PAGE_URL="https://status-new.example.test"):
        call_command("seed_demo", "--no-incident")
    rules = DiagnosticRule.objects.filter(name=STATUS_PAGE_CHECK)
    assert rules.count() == 1
    assert rules.get().query == "https://status-new.example.test"

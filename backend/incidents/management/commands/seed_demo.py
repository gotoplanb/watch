"""
Seed a usable local environment (manual use):
- Tier groups T1 / T2 / T3 (ADR-008)
- Two users per tier (t1a/t1b, t2a/t2b, t3a/t3b) plus an admin superuser — two per tier
  so on-call scheduling (rotations/handoffs, ADR-012) can be exercised
- Watch's own telemetry quiet-mode flag (ADR-088)
- An optional demo incident pushed through the real intake path

    python manage.py seed_demo

Passwords come from settings (SEED_USER_PASSWORD / SEED_ADMIN_PASSWORD, default watch/admin) and are
(re)applied every run, so updating .env + re-seeding rotates them. Local/dev only — never a real env.
"""
from django.conf import settings
from django.contrib.auth.models import Group, User
from django.core.management.base import BaseCommand

from incidents.intake import open_incident
from incidents.models import DiagnosticRule, QuietFlag

# Two users per tier so scheduling has someone to rotate between (ADR-012).
TIER_USERS = {
    "t1a": "T1", "t1b": "T1",
    "t2a": "T2", "t2b": "T2",
    "t3a": "T3", "t3b": "T3",
}


# A saved check every cloud environment can run against itself (ADR-074): its own public status page,
# over HTTPS, from the operations service. Locally the status page is plain-HTTP localhost, which HTTP
# checks refuse, so the local loop uses seed_operations' Watchtower Prometheus check instead.
STATUS_PAGE_CHECK = "Watch · public status page reachable"


def seed_status_page_check():
    url = settings.WATCH_STATUS_PAGE_URL
    if not url.startswith("https://"):
        return None
    rule, _ = DiagnosticRule.objects.update_or_create(
        name=STATUS_PAGE_CHECK,
        defaults={"provider": "http", "query": url, "minimum_samples": 3, "comparator": "above", "threshold": 0},
    )
    return rule


class Command(BaseCommand):
    help = "Create tier groups, demo users, and a demo incident for local use."

    def add_arguments(self, parser):
        parser.add_argument("--no-incident", action="store_true",
                            help="Skip creating the demo incident.")

    def handle(self, *args, **opts):
        for tier in ("T1", "T2", "T3"):
            Group.objects.get_or_create(name=tier)

        for username, tier in TIER_USERS.items():
            user, _ = User.objects.get_or_create(username=username)
            user.set_password(settings.SEED_USER_PASSWORD)  # (re)apply so .env changes rotate creds
            user.save()
            user.groups.set([Group.objects.get(name=tier)])
            self.stdout.write(f"  user {username} -> {tier}")

        admin, _ = User.objects.get_or_create(
            username="admin", defaults={"is_staff": True, "is_superuser": True}
        )
        admin.set_password(settings.SEED_ADMIN_PASSWORD)
        admin.save()
        self.stdout.write("  superuser admin (password from SEED_ADMIN_PASSWORD)")

        if seed_status_page_check():
            self.stdout.write(f"  saved check: {STATUS_PAGE_CHECK}")

        # ADR-088: Watch's own quiet-mode flag, in AppConfig (locally, the agent's flags file).
        QuietFlag.objects.get_or_create(service="watch", defaults={
            "provider": "appconfig", "flag_key": "telemetry-quiet-mode-watch",
            "note": "Watch's own logs (QUIET_LOGGING=1); seeded by seed_demo"})
        self.stdout.write("  quiet-mode flag for watch (AppConfig)")

        if not opts["no_incident"]:
            incident, _ = open_incident(
                source="sumo",
                title="Demo: disk usage > 90% on web-1",
                payload={"host": "web-1", "metric": "disk", "value": 0.93},
                source_event_id="demo-alert-1",
            )
            self.stdout.write(f"  demo case {incident.number} [{incident.stage}/{incident.current_tier}]")

        self.stdout.write(self.style.SUCCESS("seed_demo complete"))

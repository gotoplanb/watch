"""
Local stand-in for the SQS intake consumer (spec §4.1).

In prod the consumer is an SQS-triggered worker; locally this command lets you push
a payload through the same idempotent create + execution-start path without a queue.

    python manage.py consume_intake --source sumo --title "Disk full" \\
        --event-id alert-123 --payload '{"host": "web-1"}'
"""
import json

from django.core.management.base import BaseCommand

from incidents.intake import open_incident


class Command(BaseCommand):
    help = "Open a case at the incident stage from a payload via the idempotent intake path."

    def add_arguments(self, parser):
        parser.add_argument("--source", required=True)
        parser.add_argument("--title", required=True)
        parser.add_argument("--event-id", default="")
        parser.add_argument("--payload", default="{}")

    def handle(self, *args, **opts):
        incident, created = open_incident(
            source=opts["source"],
            title=opts["title"],
            payload=json.loads(opts["payload"]),
            source_event_id=opts["event_id"] or None,
        )
        verb = "created" if created else "deduped (no-op)"
        self.stdout.write(self.style.SUCCESS(f"{verb}: {incident.number} [{incident.stage}]"))

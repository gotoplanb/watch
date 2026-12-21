"""Write a status-feed subscriber's `wf_` key to a file (ADR-078), for handing to that customer.
Never printed: the file is created mode 600. `--rotate` rolls the key first, revoking the old one.
`--create NAME --customer C` adds the subscriber first if it doesn't exist (local demos: `make feed-key`).

    manage.py feed_key acme --write ~/.config/watch/feed-acme.key [--rotate]
    manage.py feed_key acme --write ~/.config/watch/feed-acme.key --create "Acme (demo)" --customer acme-co
"""
import os
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from incidents import apikeys
from incidents.models import FeedSubscriber


class Command(BaseCommand):
    help = "Write a status-feed subscriber's wf_ key to a file (mode 600)."

    def add_arguments(self, parser):
        parser.add_argument("slug")
        parser.add_argument("--write", required=True, help="File to write the key to (created mode 600).")
        parser.add_argument("--rotate", action="store_true", help="Roll the key first; the old one stops working.")
        parser.add_argument("--create", metavar="NAME", help="Add the subscriber with this name if it's missing.")
        parser.add_argument("--customer", action="append", default=[],
                            help="With --create: a Case.customer it may see (repeatable).")

    def handle(self, *args, slug, write, rotate, create=None, customer=(), **options):
        if create and not FeedSubscriber.objects.filter(slug=slug).exists():
            if not customer:
                raise CommandError("--create needs at least one --customer the feed may see.")
            FeedSubscriber.objects.create(slug=slug, name=create, customers=list(customer))
            self.stdout.write(f"Added feed:{slug} for {', '.join(customer)}.")
        subscriber = FeedSubscriber.objects.filter(slug=slug, active=True).first()
        if subscriber is None:
            raise CommandError(f"No active feed subscriber {slug!r}; add one in the admin first.")
        if rotate:
            subscriber.rotate()
        key = apikeys.feed_key_for(subscriber)
        if not key:
            raise CommandError("API_KEY_SECRET isn't set, so no feed key can be derived.")
        path = Path(write).expanduser()
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(key + "\n")
        os.chmod(path, 0o600)
        self.stdout.write(f"Wrote feed:{slug}'s key to {path}{' (rotated)' if rotate else ''}.")

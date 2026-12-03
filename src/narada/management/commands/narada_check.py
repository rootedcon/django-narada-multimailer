import sys

from django.core.management.base import BaseCommand

from narada import heartbeat


class Command(BaseCommand):
    help = "Exit 0 if the periodic sweep ran recently, 1 if its heartbeat is stale."

    def handle(self, *args, **options):
        status = heartbeat.status()
        if status["stale"]:
            self.stderr.write(f"STALE: last run {status['last_run_at']}")
            sys.exit(1)
        self.stdout.write(f"OK: last run {status['age']:.0f}s ago")

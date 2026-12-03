import time

from django.core.management.base import BaseCommand

from narada.mailer import process_due


class Command(BaseCommand):
    help = "Process every delivery that is due (pending, retries, doubtful, expiries)."

    def add_arguments(self, parser):
        parser.add_argument("--limit", type=int, default=None)
        parser.add_argument(
            "--loop",
            type=float,
            default=None,
            metavar="SECONDS",
            help="Keep running, sleeping this long between sweeps.",
        )

    def handle(self, *args, **options):
        while True:
            summary = process_due(limit=options["limit"])
            self.stdout.write(
                "processed={processed} sent={sent} recovered={recovered}".format(**summary)
            )
            if options["loop"] is None:
                return
            time.sleep(options["loop"])

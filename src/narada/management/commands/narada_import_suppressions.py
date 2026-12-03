from django.core.management.base import BaseCommand, CommandError

from narada import conf, suppression
from narada.providers import get_provider, suppression_api


class Command(BaseCommand):
    help = "Copy the providers' own suppression lists into Narada's single list."

    def add_arguments(self, parser):
        parser.add_argument("--provider", help="Only this provider (default: all).")
        parser.add_argument("--dry-run", action="store_true")

    def handle(self, *args, **options):
        names = [options["provider"]] if options["provider"] else list(conf.providers_config())
        for name in names:
            provider = get_provider(name)
            if getattr(provider, "esp", "") not in suppression_api.SUPPORTED:
                if options["provider"]:
                    raise CommandError(f"Provider '{name}' has no suppression API")
                continue
            seen, added = suppression.import_from_provider(
                provider, dry_run=options["dry_run"]
            )
            verb = "would add" if options["dry_run"] else "added"
            self.stdout.write(f"{name}: {seen} listed, {verb} {added}")

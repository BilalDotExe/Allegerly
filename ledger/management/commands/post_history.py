from django.core.management.base import BaseCommand

from businesses.db import business_context
from ledger.replay import replay_history
from ._business_args import add_business_arguments, chosen_businesses


class Command(BaseCommand):
    help = ("Post everything recorded before the journal existed (invoices, payments, returns, "
            "deliveries, expenses, stock...) into the journal. Safe to run again: it only adds what is missing.")

    def add_arguments(self, parser):
        add_business_arguments(parser)
        parser.add_argument("--dry-run", action="store_true", help="Count what would be posted, save nothing.")

    def handle(self, **options):
        for business in chosen_businesses(options):
            with business_context(business):
                posted = replay_history(dry_run=options["dry_run"])
            verb = "Would post" if options["dry_run"] else "Posted"
            total = sum(posted.values())
            self.stdout.write(self.style.SUCCESS(f"{business}: {verb.lower()} {total} entries"))
            for name, count in sorted(posted.items()):
                self.stdout.write(f"  {name}: {count}")
        self.stdout.write("Stock moved before the journal existed is valued at each item's current cost price.")

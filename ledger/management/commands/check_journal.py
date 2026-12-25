from django.core.management.base import BaseCommand

from businesses.db import business_context
from ledger.replay import check_journal
from ._business_args import add_business_arguments, chosen_businesses


class Command(BaseCommand):
    help = "Check the journal against the invoices, purchase orders, credit notes and stock."

    def add_arguments(self, parser):
        add_business_arguments(parser)

    def handle(self, **options):
        failures = 0
        for business in chosen_businesses(options):
            self.stdout.write(f"{business}")
            with business_context(business):
                checks = check_journal()
            for check in checks:
                mark = self.style.SUCCESS("OK  ") if check["ok"] else self.style.ERROR("FAIL")
                self.stdout.write(f"  {mark} {check['label']}: journal {check['ledger']}, expected {check['expected']}")
                failures += not check["ok"]
        if failures:
            self.stdout.write(self.style.WARNING(f"{failures} check(s) failed."))

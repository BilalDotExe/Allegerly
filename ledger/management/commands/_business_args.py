"""Shared --business / --all handling for the journal commands."""

from django.core.management.base import CommandError

from businesses.models import Business


def add_business_arguments(parser):
    parser.add_argument("--business", help="Slug of one business (see the Businesses list).")
    parser.add_argument("--all", action="store_true", help="Run for every business.")


def chosen_businesses(options):
    if options["all"]:
        return list(Business.objects.all())
    if options["business"]:
        business = Business.objects.filter(slug=options["business"]).first()
        if business is None:
            raise CommandError(f'No business with slug "{options["business"]}".')
        return [business]
    raise CommandError("Say which books to use: --business <slug> or --all.")

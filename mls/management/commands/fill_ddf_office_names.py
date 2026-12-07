"""Fill the listing brokerage on DDF rows from DDF's Office resource.

DDF's Property resource has no ListOfficeName, only ListOfficeKey, so rows
that come only from DDF showed "Brokerage not provided". Safe to re-run: it
only fills rows that have no brokerage name yet.
"""
from django.core.management.base import BaseCommand

from mls.services.listing_offices import fill_ddf_office_names


class Command(BaseCommand):
    help = "Fill list_office_name on DDF rows from DDF's Office resource."

    def handle(self, *args, **options):
        updated = fill_ddf_office_names(progress_callback=self.stdout.write)
        self.stdout.write(self.style.SUCCESS(f"Done. Filled the brokerage on {updated:,} rows."))

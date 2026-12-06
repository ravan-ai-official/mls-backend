from django.core.management.base import BaseCommand

from mls.models import PreComProperty
from mls.services.precon_search_index import sync_precon_search_fields


class Command(BaseCommand):
    help = (
        "Recompute PreComProperty search columns (city, home_types, occupancy "
        "year, ranges, ...) from admin project details and taxonomies. "
        "Idempotent; run after migration 0069 and after bulk imports."
    )

    def handle(self, *args, **options):
        total = 0
        for precon in PreComProperty.objects.select_related("content").iterator(chunk_size=200):
            if sync_precon_search_fields(precon):
                total += 1
        self.stdout.write(self.style.SUCCESS(f"Synced search fields for {total} pre-con projects."))

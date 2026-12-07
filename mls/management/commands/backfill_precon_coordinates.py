from django.core.management.base import BaseCommand

from mls.models import PreComProperty
from mls.services.precon_geocode import ensure_precon_coordinates


class Command(BaseCommand):
    help = "Give pre-con projects without a map pin one from their address, so they show on map search."

    def handle(self, *args, **options):
        missing = PreComProperty.objects.select_related("content").filter(latitude__isnull=True)
        placed, left = 0, []
        for project in missing.iterator(chunk_size=100):
            if ensure_precon_coordinates(project):
                placed += 1
            else:
                left.append(f"#{project.pk} {getattr(project.content, 'title', '')}".strip())
        self.stdout.write(self.style.SUCCESS(f"Placed {placed} project(s) on the map."))
        for line in left:
            self.stdout.write(f"Could not locate {line}: set its pin in Studio.")

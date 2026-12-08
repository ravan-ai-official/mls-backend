from django.core.management.base import BaseCommand

from mls.models import ListingSubmission
from mls.services.assignment_geocode import ensure_assignment_coordinates


class Command(BaseCommand):
    help = "Give assignments without a map pin one from their address, so they show on map search."

    def handle(self, *args, **options):
        missing = ListingSubmission.objects.filter(
            purpose=ListingSubmission.Purpose.ASSIGNMENT, latitude__isnull=True
        )
        placed, left = 0, []
        for submission in missing.iterator(chunk_size=100):
            if ensure_assignment_coordinates(submission):
                placed += 1
            else:
                left.append(f"#{submission.pk} {submission.address_line_1}, {submission.city}")
        self.stdout.write(self.style.SUCCESS(f"Placed {placed} assignment(s) on the map."))
        for line in left:
            self.stdout.write(f"Could not locate {line}.")

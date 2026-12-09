"""
Re-download Active DDF listings that are stored without their photos.

Finds Active DDF rows with no Media whose photo count is unknown (the row
never received its full DDF record) or above zero (the photos were lost),
downloads their complete DDF records and writes them with the regular sync's
writer. Listings DDF no longer carries are left for reconcile_ddf_listings.

Dry run by default:
    python manage.py repair_ddf_listings
    python manage.py repair_ddf_listings --apply
    python manage.py repair_ddf_listings --apply --limit 2000
"""
from __future__ import annotations

from django.core.management.base import BaseCommand

from mls.helpers import get_access_token
from mls.models import Property
from mls.services.ddf.listing_repair import (
    incomplete_listings,
    refetch_ddf_listings,
    targets_for,
)


class Command(BaseCommand):
    help = "Re-download Active DDF listings stored without photos (dry run unless --apply)."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Download and write.")
        parser.add_argument(
            "--limit",
            type=int,
            default=0,
            help="Repair at most N listings, newest first (default: all).",
        )

    def handle(self, *args, **options):
        qs = incomplete_listings(
            Property.objects.filter(standard_status="Active")
        ).order_by("-id")
        total = qs.count()
        never_full = qs.filter(photos_count__isnull=True).count()
        self.stdout.write(
            f"Active DDF listings without photos: {total:,} "
            f"({never_full:,} never received their full DDF record, "
            f"{total - never_full:,} lost their photos)."
        )
        for prop in qs[:10]:
            self.stdout.write(
                f"  {prop.listing_key}  {prop.listing_id or '-'}  "
                f"{prop.unparsed_address or ''}, {prop.city or ''}"
            )
        if not total:
            return

        limit = max(0, int(options["limit"] or 0))
        props = list(qs[:limit] if limit else qs)
        if not options["apply"]:
            self.stdout.write(
                f"Dry run: would re-download {len(props):,} listings. "
                "Run again with --apply to write."
            )
            return

        token = get_access_token()
        if not token:
            self.stderr.write(self.style.ERROR("Failed to get a DDF access token."))
            return

        from mls.services.ddf.listing_repair import purge_excluded_incomplete

        purged = purge_excluded_incomplete(
            Property.objects.filter(id__in=[prop.id for prop in props])
        )
        remaining = [
            prop
            for prop in props
            if Property.objects.filter(id=prop.id).exists()
        ]
        result = (
            refetch_ddf_listings(
                {"Authorization": f"Bearer {token}"},
                targets_for(remaining),
                progress_callback=self.stdout.write,
            )
            if remaining
            else {"requested": 0, "returned": 0, "written": 0, "removed": 0}
        )
        still = incomplete_listings(
            Property.objects.filter(id__in=[prop.id for prop in props])
        ).count()
        self.stdout.write(
            self.style.SUCCESS(
                f"Requested {result['requested']:,}, DDF returned {result['returned']:,}, "
                f"wrote {result['written']:,}, removed {purged + result.get('removed', 0):,} "
                f"excluded stubs. Still without photos: {still:,} "
                "(no longer in DDF, DDF sent no photos, or Agriculture/Industrial)."
            )
        )

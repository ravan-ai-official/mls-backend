"""Fill the search classification columns (listing_classify.py) on every row.

New and updated listings are classified as they are written; run this once
after the 0073 migration, and again whenever the rules change:

    python manage.py classify_listings            # every row
    python manage.py classify_listings --missing  # only rows never classified
    python manage.py classify_listings --structure modular  # one building type
"""
from django.core.management.base import BaseCommand

from mls.models import Property
from mls.services.display_rules import DISPLAY_FIELDS, FLAG_FIELDS
from mls.services.listing_classify import CLASSIFIED_FIELDS, classify_property

READ_FIELDS = (
    "id",
    "structure_type",
    "property_sub_type",
    "architectural_style",
    "property_attached_yn",
    "common_interest",
    "public_remarks",
    "bedrooms_total",
    "bathrooms_total_integer",
    "stories",
    "unit_number",
    "unparsed_address",
    "list_price",
    "lease_amount",
    "total_actual_rent",
    "standard_status",
    "board_txn_type",
    "is_manual",
    *DISPLAY_FIELDS,
    *FLAG_FIELDS,
    *CLASSIFIED_FIELDS,
)


# classify_property also fixes lease_amount (rent copied from the price, or a
# $1 placeholder cleared on a sale).
WRITE_FIELDS = (*CLASSIFIED_FIELDS, *DISPLAY_FIELDS, "lease_amount")


class Command(BaseCommand):
    help = "Classify listings for search: sale/rent, home type, storeys, unit floor."

    def add_arguments(self, parser):
        parser.add_argument("--missing", action="store_true", help="Only rows with no home_type yet.")
        parser.add_argument("--structure", help="Only rows whose building type contains this.")
        parser.add_argument("--batch-size", type=int, default=2000)

    def handle(self, *args, **options):
        batch_size = max(100, options["batch_size"])
        qs = Property.objects.only(*READ_FIELDS).order_by("id")
        if options["missing"]:
            qs = qs.filter(home_type__isnull=True)
        if options["structure"]:
            qs = qs.filter(structure_type__icontains=options["structure"])
        total = qs.count()
        self.stdout.write(f"Rows to classify: {total:,}")

        last_id = 0
        seen = updated = 0
        while True:
            # Keyset pages: steady memory, and safe while the sync writes.
            batch = list(qs.filter(id__gt=last_id)[:batch_size])
            if not batch:
                break
            last_id = batch[-1].id
            changed = [prop for prop in batch if classify_property(prop)]
            if changed:
                Property.objects.bulk_update(changed, WRITE_FIELDS, batch_size=500)
            seen += len(batch)
            updated += len(changed)
            self.stdout.write(f"  {seen:,}/{total:,} checked, {updated:,} updated")
        self.stdout.write(self.style.SUCCESS(f"Done. {updated:,} rows updated."))

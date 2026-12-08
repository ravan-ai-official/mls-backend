"""Rentals loaded from AMPRE carry their monthly rent only in ``list_price``.

Search, comparables, home-page rails and valuation tell a rental by its rent
(``lease_amount`` / ``total_actual_rent``), so these rentals were missing from
"For Rent" groups and could count as homes for sale at $2,700. Copy the rent
over; ``classify_property`` does the same for every new write.
"""

from django.db import migrations
from django.db.models import F

# A monthly rent; anything above this is not one.
MAX_RENT = 100_000


def fill_rent(apps, schema_editor):
    Property = apps.get_model("mls", "Property")
    Property.objects.filter(
        txn_type="rent",
        lease_amount__isnull=True,
        total_actual_rent__isnull=True,
        list_price__isnull=False,
        list_price__gt=0,
        list_price__lt=MAX_RENT,
    ).update(lease_amount=F("list_price"))


class Migration(migrations.Migration):
    dependencies = [("mls", "0078_property_lookup_indexes")]
    operations = [migrations.RunPython(fill_rent, migrations.RunPython.noop)]

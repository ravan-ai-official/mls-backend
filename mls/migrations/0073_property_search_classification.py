"""Search classification columns on mls_property (see listing_classify.py).

Adding nullable columns (and a boolean with a constant default) is a metadata
change on Postgres 11+, so it does not rewrite the table. The indexes are
built CONCURRENTLY like 0071, so the site and the feed sync keep running
(hence ``atomic = False``). Fill the columns afterwards with
``manage.py classify_listings``.
"""

from django.db import migrations, models

TABLE = "mls_property"

INDEXES = {
    "mls_prop_txn_home_idx": "(txn_type, home_type)",
    "mls_prop_storeys_label_idx": "(storeys_label) WHERE storeys_label IS NOT NULL",
    "mls_prop_unit_floor_idx": "(unit_floor) WHERE unit_floor IS NOT NULL",
}


def create_indexes(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    with schema_editor.connection.cursor() as cursor:
        for name, columns in INDEXES.items():
            cursor.execute(f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {name} ON {TABLE} {columns}")


def drop_indexes(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    with schema_editor.connection.cursor() as cursor:
        for name in INDEXES:
            cursor.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("mls", "0072_listing_submission_signing_lot_garage"),
    ]

    operations = [
        migrations.AddField(
            model_name="property",
            name="txn_type",
            field=models.CharField(blank=True, max_length=10, null=True),
        ),
        migrations.AddField(
            model_name="property",
            name="home_type",
            field=models.CharField(blank=True, max_length=20, null=True),
        ),
        migrations.AddField(
            model_name="property",
            name="storeys",
            field=models.DecimalField(blank=True, decimal_places=1, max_digits=3, null=True),
        ),
        migrations.AddField(
            model_name="property",
            name="storeys_label",
            field=models.CharField(blank=True, max_length=10, null=True),
        ),
        migrations.AddField(
            model_name="property",
            name="unit_floor",
            field=models.SmallIntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="property",
            name="is_penthouse",
            field=models.BooleanField(default=False),
        ),
        migrations.RunPython(create_indexes, drop_indexes),
    ]

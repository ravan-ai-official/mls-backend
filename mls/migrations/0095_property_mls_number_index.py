"""Index ``mls_property.listing_id`` (the MLS number), which 0078 missed.

0078 asked for ``mls_prop_listing_id_idx`` with IF NOT EXISTS, but
``mls_estateproperty`` already had an index of that name, so nothing was
created and every lookup by MLS number scanned the whole table.

Postgres only; a no-op on SQLite (tests).
"""

from django.db import migrations

NAME = "mls_property_mls_number_idx"


def create_index(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {NAME} ON mls_property (listing_id)")
        cursor.execute("ANALYZE mls_property")


def drop_index(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {NAME}")


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("mls", "0094_property_display_rules"),
    ]

    operations = [
        migrations.RunPython(create_index, drop_index),
    ]

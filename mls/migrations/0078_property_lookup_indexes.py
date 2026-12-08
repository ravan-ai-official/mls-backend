"""More mls_property indexes for queries that still scanned the table.

* Detail, office fill and refresh fall back to ``listing_id = %s`` (the
  board MLS number); 0071 only indexed ``UPPER(listing_id)``.
* Listing history matches ``postal_code LIKE 'X%'`` (text_pattern_ops).
* ``sold_days`` filters on ``status_change_timestamp``.

CREATE INDEX CONCURRENTLY like 0071, so the live site and feed sync keep
running while they build. Postgres only; a no-op on SQLite (tests).
"""

from django.db import migrations

TABLE = "mls_property"

INDEXES = {
    "mls_prop_listing_id_idx": "(listing_id)",
    "mls_prop_postal_code_idx": "(postal_code text_pattern_ops)",
    "mls_prop_status_change_idx": "(status_change_timestamp DESC)",
}


def create_indexes(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    with schema_editor.connection.cursor() as cursor:
        for name, columns in INDEXES.items():
            cursor.execute(f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {name} ON {TABLE} {columns}")
        cursor.execute(f"ANALYZE {TABLE}")


def drop_indexes(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    with schema_editor.connection.cursor() as cursor:
        for name in INDEXES:
            cursor.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("mls", "0077_ddf_member"),
    ]

    operations = [
        migrations.RunPython(create_indexes, drop_indexes),
    ]

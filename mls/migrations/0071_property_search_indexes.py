"""Indexes for the listing search, map and compare queries on mls_property.

Until now the table had no index besides the unique listing_key, so every
uncached /properties/filter/ call scanned and sorted the whole catalogue — two
or three times per request (exists, count, page). On production that was
~1.5–2 s of database time per search.

Each index matches the SQL Django actually emits:

* status filters use ``standard_status__iexact`` → ``UPPER(standard_status)``;
  the default sort is ``-modification_timestamp, listing_key``.
* city filters use ``city__iexact`` / ``city__istartswith`` → ``UPPER(city)``
  with ``=`` / ``LIKE 'X (%'`` (text_pattern_ops serves both).
* compare / keyword pins match ``listing_key__iexact`` or ``listing_id__iexact``.
* map / viewport filters compare latitude and longitude directly (see
  ``query_helpers.bbox_q``).

Built with CREATE INDEX CONCURRENTLY so the live site keeps reading and the
feed sync keeps writing while they build (hence ``atomic = False``). Postgres
only; on SQLite (tests) this is a no-op.
"""

from django.db import migrations

TABLE = "mls_property"

INDEXES = {
    "mls_prop_status_mod_idx": "(UPPER(standard_status), modification_timestamp DESC, listing_key)",
    "mls_prop_mod_idx": "(modification_timestamp DESC, listing_key)",
    "mls_prop_city_upper_idx": "(UPPER(city) text_pattern_ops)",
    "mls_prop_listing_id_upper_idx": "(UPPER(listing_id))",
    "mls_prop_listing_key_upper_idx": "(UPPER(listing_key))",
    "mls_prop_lat_lng_idx": "(latitude, longitude)",
    "mls_prop_list_price_idx": "(list_price)",
    "mls_prop_close_date_idx": "(close_date DESC)",
    "mls_prop_entry_idx": "(original_entry_timestamp DESC)",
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
        ("mls", "0070_listingsubmission_featured"),
    ]

    operations = [
        migrations.RunPython(create_indexes, drop_indexes),
    ]

"""Postgres trigger: audit log rows can never be updated or deleted.

Runs only on PostgreSQL (other databases rely on the model-level guards).
"""
from django.db import migrations

FORWARD_SQL = [
    """
    CREATE OR REPLACE FUNCTION access_auditlog_append_only() RETURNS trigger AS $$
    BEGIN
        RAISE EXCEPTION 'audit log is append-only';
    END;
    $$ LANGUAGE plpgsql;
    """,
    "DROP TRIGGER IF EXISTS access_auditlogentry_append_only ON access_auditlogentry;",
    """
    CREATE TRIGGER access_auditlogentry_append_only
    BEFORE UPDATE OR DELETE ON access_auditlogentry
    FOR EACH ROW EXECUTE PROCEDURE access_auditlog_append_only();
    """,
]

REVERSE_SQL = [
    "DROP TRIGGER IF EXISTS access_auditlogentry_append_only ON access_auditlogentry;",
    "DROP FUNCTION IF EXISTS access_auditlog_append_only();",
]


def _run(statements):
    def apply(apps, schema_editor):
        if schema_editor.connection.vendor != "postgresql":
            return
        for statement in statements:
            schema_editor.execute(statement)

    return apply


class Migration(migrations.Migration):

    dependencies = [
        ("access", "0001_initial"),
    ]

    operations = [
        migrations.RunPython(_run(FORWARD_SQL), _run(REVERSE_SQL)),
    ]

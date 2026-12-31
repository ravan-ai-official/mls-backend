from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("mls", "0093_property_board_txn_type"),
    ]

    operations = [
        migrations.AddField(
            model_name="property",
            name="board_hide_address",
            field=models.BooleanField(db_default=False, default=False),
        ),
        migrations.AddField(
            model_name="property",
            name="board_hide_listing",
            field=models.BooleanField(db_default=False, default=False),
        ),
        migrations.AddField(
            model_name="property",
            name="private_location",
            field=models.JSONField(blank=True, editable=False, null=True),
        ),
        migrations.AddField(
            model_name="property",
            name="board_property_type",
            field=models.CharField(blank=True, max_length=100, null=True),
        ),
    ]

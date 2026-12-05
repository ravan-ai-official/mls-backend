from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("homepage", "0006_profitableinvestment"),
    ]

    operations = [
        migrations.CreateModel(
            name="HomepageRailPin",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                (
                    "rail",
                    models.CharField(
                        choices=[("sold-below", "Sold below last purchase"), ("profitable", "Profitable investments")],
                        db_index=True,
                        max_length=24,
                    ),
                ),
                ("listing_key", models.CharField(max_length=64)),
                ("order", models.PositiveSmallIntegerField(blank=True, help_text="1 shows first.", null=True)),
                ("snapshot", models.JSONField(default=dict, help_text="Card fields copied when the row was pinned.")),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
            options={
                "ordering": ["rail", "order", "-created_at"],
                "constraints": [
                    models.UniqueConstraint(fields=("rail", "listing_key"), name="homepage_rail_pin_unique"),
                ],
            },
        ),
    ]

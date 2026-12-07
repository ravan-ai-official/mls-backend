from django.db import migrations, models


class Migration(migrations.Migration):
    """Client's precon form: seven sales stages, wider home-type keys, closing range."""

    dependencies = [
        ("mls", "0073_property_search_classification"),
    ]

    operations = [
        migrations.AlterField(
            model_name="precomproperty",
            name="sales_stage",
            field=models.CharField(
                blank=True,
                choices=[
                    ("coming_soon", "Coming Soon"),
                    ("registering_now", "Registering Now"),
                    ("vip_release", "VIP Launch"),
                    ("now_selling", "Now Selling"),
                    ("under_construction", "Under Construction"),
                    ("move_in_ready", "Move-in Ready"),
                    ("sold_out", "Sold Out"),
                ],
                max_length=32,
            ),
        ),
        migrations.AlterField(
            model_name="precomproperty",
            name="home_types",
            field=models.CharField(blank=True, max_length=160),
        ),
        migrations.AddField(
            model_name="precomproperty",
            name="occupancy_year_max",
            field=models.PositiveSmallIntegerField(blank=True, null=True),
        ),
    ]

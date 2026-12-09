from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("mls", "0079_rentals_rent_from_list_price"),
    ]

    operations = [
        migrations.AddField(
            model_name="precomproperty",
            name="garages_max",
            field=models.PositiveSmallIntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="precomproperty",
            name="stories_max",
            field=models.PositiveSmallIntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="precomproperty",
            name="maintenance_fee_max",
            field=models.DecimalField(blank=True, decimal_places=2, max_digits=10, null=True),
        ),
        migrations.AddField(
            model_name="precomproperty",
            name="lot_frontage_min",
            field=models.DecimalField(blank=True, decimal_places=2, max_digits=7, null=True),
        ),
        migrations.AddField(
            model_name="precomproperty",
            name="lot_frontage_max",
            field=models.DecimalField(blank=True, decimal_places=2, max_digits=7, null=True),
        ),
        migrations.AddField(
            model_name="precomproperty",
            name="has_parking",
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name="precomproperty",
            name="has_locker",
            field=models.BooleanField(default=False),
        ),
    ]

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("mls", "0068_propertyinquiry_metadata_and_sell_intents"),
    ]

    operations = [
        migrations.AddField(
            model_name="precomproperty",
            name="city",
            field=models.CharField(blank=True, db_index=True, max_length=120),
        ),
        migrations.AddField(
            model_name="precomproperty",
            name="neighbourhood",
            field=models.CharField(blank=True, max_length=160),
        ),
        migrations.AddField(
            model_name="precomproperty",
            name="home_types",
            field=models.CharField(blank=True, max_length=80),
        ),
        migrations.AddField(
            model_name="precomproperty",
            name="occupancy_year",
            field=models.PositiveSmallIntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="precomproperty",
            name="ownership_type",
            field=models.CharField(blank=True, max_length=80),
        ),
        migrations.AddField(
            model_name="precomproperty",
            name="stories",
            field=models.PositiveSmallIntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="precomproperty",
            name="basement",
            field=models.CharField(blank=True, max_length=80),
        ),
        migrations.AddField(
            model_name="precomproperty",
            name="maintenance_fee",
            field=models.DecimalField(blank=True, decimal_places=2, max_digits=10, null=True),
        ),
        migrations.AddField(
            model_name="precomproperty",
            name="bedrooms_max",
            field=models.PositiveIntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="precomproperty",
            name="bathrooms_max",
            field=models.DecimalField(blank=True, decimal_places=1, max_digits=4, null=True),
        ),
        migrations.AddField(
            model_name="precomproperty",
            name="area_max",
            field=models.DecimalField(blank=True, decimal_places=2, max_digits=12, null=True),
        ),
        migrations.AddField(
            model_name="precomproperty",
            name="search_text",
            field=models.TextField(blank=True),
        ),
    ]

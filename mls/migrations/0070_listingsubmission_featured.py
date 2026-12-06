from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("mls", "0069_precomproperty_search_fields"),
    ]

    operations = [
        migrations.AddField(
            model_name="listingsubmission",
            name="is_featured",
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name="listingsubmission",
            name="featured_order",
            field=models.PositiveIntegerField(blank=True, null=True),
        ),
    ]

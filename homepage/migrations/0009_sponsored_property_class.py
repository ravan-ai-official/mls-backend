from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("homepage", "0008_sponsored_listings"),
    ]

    operations = [
        migrations.AddField(
            model_name="sponsoredlistingsconfig",
            name="property_class",
            field=models.CharField(
                choices=[
                    ("any", "Any type"),
                    ("residential", "Residential"),
                    ("commercial", "Commercial"),
                ],
                default="any",
                help_text="Optional: residential homes only, commercial only, or both.",
                max_length=12,
            ),
        ),
    ]

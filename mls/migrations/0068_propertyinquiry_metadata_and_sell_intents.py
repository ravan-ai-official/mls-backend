from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("mls", "0067_property_listing_detail_fields"),
    ]

    operations = [
        migrations.AddField(
            model_name="propertyinquiry",
            name="metadata_json",
            field=models.JSONField(blank=True, default=dict),
        ),
        migrations.AlterField(
            model_name="propertyinquiry",
            name="intent",
            field=models.CharField(
                choices=[
                    ("buy", "Buy"),
                    ("sell", "Sell"),
                    ("sell_valuation", "Sell - Valuation"),
                    ("sell_assignment", "Sell - Assignment"),
                    ("rent", "Rent"),
                    ("explore", "Just Exploring"),
                    ("showing", "Request a Showing"),
                ],
                default="buy",
                max_length=20,
            ),
        ),
    ]

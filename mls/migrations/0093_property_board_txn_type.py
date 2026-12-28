from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('mls', '0092_propertysnapshot_events'),
    ]

    operations = [
        migrations.AddField(
            model_name='property',
            name='board_txn_type',
            field=models.CharField(blank=True, max_length=10, null=True),
        ),
    ]

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('mls', '0091_submission_withdrawal_archive'),
    ]

    operations = [
        migrations.AddField(
            model_name='propertysnapshot',
            name='event_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='propertysnapshot',
            name='mls_status',
            field=models.CharField(blank=True, default='', max_length=50),
        ),
        migrations.AddField(
            model_name='propertysnapshot',
            name='close_price',
            field=models.DecimalField(blank=True, decimal_places=2, max_digits=15, null=True),
        ),
        migrations.AddField(
            model_name='propertysnapshot',
            name='close_date',
            field=models.DateField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='propertysnapshot',
            name='txn_type',
            field=models.CharField(blank=True, default='', max_length=10),
        ),
        migrations.AddField(
            model_name='propertysnapshot',
            name='lease_amount',
            field=models.DecimalField(blank=True, decimal_places=2, max_digits=10, null=True),
        ),
        migrations.AddField(
            model_name='propertysnapshot',
            name='previous_status',
            field=models.CharField(blank=True, default='', max_length=80),
        ),
        migrations.AddField(
            model_name='propertysnapshot',
            name='previous_list_price',
            field=models.DecimalField(blank=True, decimal_places=2, max_digits=15, null=True),
        ),
        migrations.AddField(
            model_name='propertysnapshot',
            name='changed_fields',
            field=models.CharField(blank=True, default='', max_length=200),
        ),
        migrations.AddField(
            model_name='propertysnapshot',
            name='source',
            field=models.CharField(blank=True, default='', max_length=20),
        ),
    ]

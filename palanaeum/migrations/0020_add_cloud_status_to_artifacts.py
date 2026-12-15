from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('palanaeum', '0019_navbar_dropdowns'),
    ]

    operations = [
        migrations.AddField(
            model_name='configentry',
            name='cloud_status',
            field=models.JSONField(blank=True, default=dict),
        ),
        migrations.AddField(
            model_name='imagesource',
            name='cloud_status',
            field=models.JSONField(blank=True, default=dict),
        ),
        migrations.AddField(
            model_name='relatedsite',
            name='cloud_status',
            field=models.JSONField(blank=True, default=dict),
        ),
    ]

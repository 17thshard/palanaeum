from django.db import migrations, models


def populate_reading_from_searchable(apps, schema_editor):
    Entry = apps.get_model('palanaeum', 'Entry')
    db_alias = schema_editor.connection.alias
    Entry.objects.using(db_alias).filter(searchable=False).update(reading=True)
    Entry.objects.using(db_alias).filter(searchable=True).update(reading=False)


class Migration(migrations.Migration):

    dependencies = [
        ('palanaeum', '0020_add_cloud_status_to_artifacts'),
    ]

    operations = [
        migrations.AddField(
            model_name='entry',
            name='reading',
            field=models.BooleanField(db_index=True, default=False),
        ),
        migrations.RunPython(
            populate_reading_from_searchable,
            reverse_code=migrations.RunPython.noop,
        ),
    ]

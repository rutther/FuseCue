from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('identity', '0003_mediaquota_mediavolume_mediaupload'),
    ]

    operations = [
        migrations.AddField(
            model_name='mediavolume',
            name='maintenance_id',
            field=models.UUIDField(blank=True, null=True),
        ),
    ]

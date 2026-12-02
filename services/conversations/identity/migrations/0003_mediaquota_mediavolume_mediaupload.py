import django.db.models.deletion
import uuid
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('identity', '0002_serviceinstallation'),
        ('siteos_conversations', '0001_initial'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='MediaQuota',
            fields=[
                ('workspace', models.OneToOneField(on_delete=django.db.models.deletion.PROTECT, primary_key=True, serialize=False, to='identity.workspace')),
                ('limit_bytes', models.PositiveBigIntegerField()),
                ('used_bytes', models.PositiveBigIntegerField(default=0)),
                ('reserved_bytes', models.PositiveBigIntegerField(default=0)),
            ],
        ),
        migrations.CreateModel(
            name='MediaVolume',
            fields=[
                ('id', models.PositiveSmallIntegerField(default=1, editable=False, primary_key=True, serialize=False)),
                ('root_path', models.TextField()),
                ('device', models.PositiveBigIntegerField()),
                ('inode', models.CharField(max_length=80)),
                ('reserved_bytes', models.PositiveBigIntegerField(default=0)),
                ('reserved_files', models.PositiveBigIntegerField(default=0)),
            ],
            options={
                'constraints': [models.CheckConstraint(condition=models.Q(('id', 1)), name='service_media_singleton')],
            },
        ),
        migrations.CreateModel(
            name='MediaUpload',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('key', models.CharField(max_length=100)),
                ('fingerprint', models.CharField(max_length=64)),
                ('state', models.CharField(default='reserved', max_length=12)),
                ('failure_code', models.CharField(blank=True, max_length=40)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('actor', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to=settings.AUTH_USER_MODEL)),
                ('attachment', models.OneToOneField(on_delete=django.db.models.deletion.PROTECT, to='siteos_conversations.attachment')),
                ('workspace', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to='identity.workspace')),
            ],
            options={
                'constraints': [models.UniqueConstraint(fields=('workspace', 'actor', 'key'), name='service_media_upload_key'), models.CheckConstraint(condition=models.Q(('state__in', ['reserved', 'writing', 'ready', 'failed'])), name='service_media_upload_state')],
            },
        ),
    ]

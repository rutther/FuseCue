from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [('siteos_conversations', '0002_configurationreceipt_accountbinding_credential_ref_and_more')]
    operations = [migrations.CreateModel(name='EventPublication', fields=[
        ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
        ('event', models.OneToOneField(on_delete=django.db.models.deletion.PROTECT,
            related_name='publication', to='siteos_conversations.event')),
    ], options={'db_table': 'conversation_event_publication'})]

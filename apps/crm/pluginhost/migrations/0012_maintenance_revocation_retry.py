from django.db import migrations,models

class Migration(migrations.Migration):
    dependencies=[('pluginhost','0011_servicemaintenancesession_servicemaintenanceticket_and_more')]
    operations=[
        migrations.AddField(model_name='servicemaintenancesession',name='revoke_close',field=models.BooleanField(default=False,db_default=False)),
        migrations.AddField(model_name='servicemaintenancesession',name='revoke_attempts',field=models.PositiveIntegerField(default=0,db_default=0)),
        migrations.AddField(model_name='servicemaintenancesession',name='revoke_after',field=models.DateTimeField(null=True,blank=True)),
        migrations.AddField(model_name='servicemaintenancesession',name='revoke_error',field=models.CharField(max_length=48,default='',db_default='',blank=True)),
    ]

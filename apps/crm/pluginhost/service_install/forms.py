"""Host install form consumes target-side metadata, never browser paths/images."""
from pathlib import PurePosixPath
from django import forms
from django.contrib.auth import get_user_model,password_validation
from django.core.exceptions import ValidationError


class InstallForm(forms.Form):
    release_digest=forms.ChoiceField(label='安装版本')
    database_connection=forms.ChoiceField(label='数据库方式')
    program_target=forms.ChoiceField(label='程序配置位置')
    database_target=forms.ChoiceField(label='数据库数据位置',required=False)
    media_target=forms.ChoiceField(label='私有附件位置')
    temporary_target=forms.ChoiceField(label='临时文件位置',help_text='上传和处理临时文件使用此位置；不会自动清除中断任务文件。')
    backup_target=forms.ChoiceField(label='备份位置')
    admin_username=forms.RegexField(r'^[A-Za-z0-9_@.+-]{1,150}$',label='独立软件管理员账号',max_length=150)
    admin_password=forms.CharField(label='独立软件管理员密码',min_length=12,max_length=1000,strip=False,
        widget=forms.PasswordInput(render_value=False,attrs={'autocomplete':'new-password'}))
    workspace_name=forms.CharField(label='初始工作区名称',max_length=120)
    workspace_slug=forms.RegexField(r'^[a-z0-9_-]{1,120}$',label='工作区标识',max_length=120)
    confirm=forms.BooleanField(label='我已核对目标服务器与安装位置')

    def __init__(self,*args,catalog,inventory,**kwargs):
        super().__init__(*args,**kwargs)
        self.catalog=catalog
        self.inventory={row['target_id']:row for row in inventory}
        self.fields['release_digest'].choices=[('','请选择版本')]+[(row['digest'],row['version']) for row in catalog['releases']]
        self.fields['database_connection'].choices=[('','请选择数据库方式')]+[(key,row['label']) for key,row in catalog['connections'].items()]
        choices=[('','请选择存储位置')]+[(row['target_id'],row['target_id']+' · '+row['path']) for row in inventory]
        for name in ('program_target','database_target','media_target','temporary_target','backup_target'):
            self.fields[name].choices=choices

    def clean(self):
        data=super().clean()
        selected=self.catalog['connections'].get(data.get('database_connection'))
        release=next((row for row in self.catalog['releases'] if row['digest']==data.get('release_digest')),None)
        if not selected or not release:
            return data
        names=['program','media','temporary','backup']+(['database'] if selected['kind']=='managed' else [])
        for name in names:
            key=data.get(name+'_target')
            row=self.inventory.get(key)
            if not row:
                self.add_error(name+'_target','请选择此服务器上已批准的位置。')
                continue
            if row['read_only'] is not False or row['writable_by_agent'] is not True:
                self.add_error(name+'_target','该位置不是已确认可写的挂载。')
            elif row['free_bytes']<release['required_bytes']:
                self.add_error(name+'_target','该位置可用容量不足。')
        program=self.catalog['roots'].get(data.get('program_target'))
        if program and not PurePosixPath(release['root']).is_relative_to(PurePosixPath(program)):
            self.add_error('program_target','该目录未准备所选的受信发行物。')
        if data.get('admin_password'):
            try:
                password_validation.validate_password(data['admin_password'],
                    user=get_user_model()(username=data.get('admin_username','')))
            except ValidationError as error:
                self.add_error('admin_password',error)
        return data

    def installation(self):
        if not self.is_valid():
            raise ValueError('安装表单尚未通过核对。')
        data=self.cleaned_data
        database=self.catalog['connections'][data['database_connection']]
        names=['program','media','temporary','backup']+(['database'] if database['kind']=='managed' else [])
        storage={name:data[name+'_target'] for name in names}
        identities={key:{field:self.inventory[key][field] for field in ('device','inode','mount_id')}
                    for key in set(storage.values())}
        plan={'instance_id':self.catalog['instance_id'],'release_digest':data['release_digest'],
              'storage':storage,'storage_identity':identities,'database_mode':database['kind'],
              'database_connection':data['database_connection']}
        if database.get('public_url'):
            plan['public_url']=database['public_url']
        initialization={key:data[name] for key,name in [('username','admin_username'),('password','admin_password'),
            ('workspace_name','workspace_name'),('workspace_slug','workspace_slug')]}
        return plan,initialization

from django import forms

SCOPE_LABELS = [('conversations.read', '读取会话'), ('conversations.reply', '发送回复、内部备注及会话处理'),
    ('conversations.assign', '分配会话'), ('conversations.manage', '管理收件范围'),
    ('conversations.admin', '工作区管理'), ('events.read', '读取事件摘要'), ('panels.read', '读取面板')]


class ConnectionForm(forms.Form):
    registration = forms.CharField(max_length=1200, widget=forms.HiddenInput)
    label = forms.CharField(label='连接名称', max_length=120,
                           widget=forms.TextInput(attrs={'placeholder': '例如：客户支持中心'}))
    origin = forms.URLField(label='独立会话服务地址', max_length=1000,
                            widget=forms.URLInput(attrs={'placeholder': 'https://conversations.example.com'}))
    client_id = forms.CharField(label='客户端 ID', max_length=255)
    client_secret = forms.CharField(label='客户端密钥', min_length=8, max_length=4096,
        widget=forms.PasswordInput(render_value=False, attrs={'autocomplete': 'new-password'}))
    scopes = forms.MultipleChoiceField(label='此连接允许申请的能力', choices=SCOPE_LABELS,
                                      widget=forms.CheckboxSelectMultiple)

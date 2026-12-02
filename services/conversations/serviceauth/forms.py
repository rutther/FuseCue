"""Local cookie/CSRF management forms, independent of the OAuth token endpoint."""
from django import forms
from siteos_conversations.models import Inbox
from .config import SCOPES, MACHINE_SCOPES
from .policy import valid_redirects


class ScopeForm(forms.Form):
    always_enabled = False
    scopes = forms.MultipleChoiceField(label='授权能力', widget=forms.CheckboxSelectMultiple)
    all_inboxes = forms.BooleanField(label='允许当前及以后新增的全部收件箱', required=False)
    inbox_ids = forms.ModelMultipleChoiceField(label='指定收件箱', queryset=Inbox.objects.none(),
                                               required=False, widget=forms.CheckboxSelectMultiple)
    enabled = forms.BooleanField(label='启用此工作区授权', required=False, initial=True)

    def __init__(self, *args, workspace, kind, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['scopes'].choices = [(key, label) for key, label in SCOPES.items()
                                        if kind != 'machine' or key in MACHINE_SCOPES]
        self.fields['inbox_ids'].queryset = Inbox.objects.filter(site=workspace, enabled=True).order_by('name', 'pk')
        self.fields['inbox_ids'].label_from_instance = lambda inbox: inbox.name

    def clean(self):
        values = super().clean()
        if values.get('all_inboxes') and values.get('inbox_ids'):
            self.add_error('inbox_ids', '全部收件箱与指定收件箱只能选择一种。')
        if (values.get('enabled') or self.always_enabled) and not values.get('all_inboxes') and not values.get('inbox_ids'):
            self.add_error('inbox_ids', '请选择至少一个收件箱，或明确允许全部收件箱。')
        return values

    def grant_values(self):
        values = self.cleaned_data
        return {'scopes': values['scopes'], 'all_inboxes': values['all_inboxes'],
                'inbox_ids': [item.pk for item in values['inbox_ids']], 'enabled': values['enabled']}


class RegistrationForm(ScopeForm):
    always_enabled = True
    registration = forms.CharField(widget=forms.HiddenInput, max_length=1000)
    name = forms.CharField(label='客户端名称', max_length=100,
                          widget=forms.TextInput(attrs={'placeholder': '例如：公司网站后台', 'autocomplete': 'off'}))
    kind = forms.ChoiceField(choices=[('delegated', '人员委托'), ('machine', '机器连接')], widget=forms.HiddenInput)
    redirect_uris = forms.CharField(label='准确的 HTTPS 回调地址', max_length=2000, required=False,
        widget=forms.Textarea(attrs={'rows': 3, 'placeholder': 'https://example.com/conversations/callback/',
                                     'spellcheck': 'false'}))

    def clean(self):
        values = super().clean()
        if not valid_redirects(values.get('redirect_uris', ''), values.get('kind')):
            self.add_error('redirect_uris', '人员委托需填写 1–5 个准确的 HTTPS 地址（每行一个）；机器连接不使用回调地址。')
        return values


class GrantForm(ScopeForm):
    expected_revision = forms.IntegerField(min_value=0, widget=forms.HiddenInput)
    confirm = forms.BooleanField(label='我已核对上述范围，保存会使此客户端的现有令牌失效')


class ClientActionForm(forms.Form):
    action = forms.ChoiceField(choices=[('enable', '启用'), ('disable', '停用'), ('rotate', '更换密钥')])
    expected_revision = forms.IntegerField(min_value=1)
    confirm = forms.BooleanField()

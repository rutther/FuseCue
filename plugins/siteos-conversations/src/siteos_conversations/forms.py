from django import forms
from django.contrib.auth import get_user_model


class InboxCreateForm(forms.Form):
    name = forms.CharField(label='收件范围名称', max_length=120,
                           widget=forms.TextInput(attrs={'placeholder': '例如：客户咨询团队'}))
    idempotency_key = forms.CharField(max_length=100, widget=forms.HiddenInput)


class MemberForm(forms.Form):
    user = forms.ModelChoiceField(label='后台账号', queryset=get_user_model().objects.none(), empty_label='选择账号')
    role = forms.ChoiceField(label='范围内角色', choices=[('', '选择角色'), ('viewer', '只读'), ('agent', '成员'), ('manager', '范围管理员')])
    enabled = forms.ChoiceField(label='成员状态', choices=[('', '选择状态'), ('1', '启用'), ('0', '停用')])
    expected_revision = forms.IntegerField(min_value=0, widget=forms.HiddenInput)
    idempotency_key = forms.CharField(max_length=100, widget=forms.HiddenInput)

    def __init__(self, *args, eligible_users, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['user'].queryset = eligible_users

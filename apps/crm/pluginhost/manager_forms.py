from django import forms

from .artifacts import ArchiveLimits


class UploadForm(forms.Form):
    package = forms.FileField(label='插件包', widget=forms.ClearableFileInput(attrs={'accept': '.ncpkg'}))

    def clean_package(self):
        package = self.cleaned_data['package']
        if not package.name.lower().endswith('.ncpkg') or not 0 < package.size <= ArchiveLimits().max_archive_bytes:
            raise forms.ValidationError('请选择64 MiB以内的.ncpkg插件包。')
        return package


class OperationForm(forms.Form):
    action = forms.ChoiceField(choices=[(value, value) for value in ('install', 'upgrade', 'rollback', 'uninstall')])
    plugin_id = forms.RegexField(regex=r'^[a-z][a-z0-9]*(?:[-.][a-z0-9]+)*$', max_length=100)
    artifact = forms.UUIDField(required=False)
    expected_revision = forms.IntegerField(min_value=0, max_value=2**63-1)
    idempotency_key = forms.RegexField(regex=r'^[A-Za-z0-9_-]+$', max_length=100)
    confirm = forms.BooleanField(required=True)


class RecoveryForm(forms.Form):
    expected_revision = forms.IntegerField(min_value=0, max_value=2**63-1)
    idempotency_key = forms.RegexField(regex=r'^[A-Za-z0-9_-]+$', max_length=100)


class SiteOperationForm(OperationForm):
    action = forms.ChoiceField(choices=[('enable', 'enable'), ('disable', 'disable')])
    site = forms.IntegerField(min_value=1, max_value=2**63-1)

    def clean_artifact(self):
        if self.cleaned_data.get('artifact') is not None:
            raise forms.ValidationError('站点启停只作用于当前已安装版本。')
        return None

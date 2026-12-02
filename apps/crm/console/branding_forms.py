from __future__ import annotations

from django import forms

from sitecore.models import MediaAsset, Site

from .branding import is_internal_admin_path


class ConsoleBrandingForm(forms.Form):
    version = forms.CharField(widget=forms.HiddenInput)
    name = forms.CharField(label='后台名称', max_length=40)
    subtitle = forms.CharField(label='品牌说明', max_length=80)
    browser_title = forms.CharField(label='浏览器标题', max_length=80)
    logo_asset = forms.ModelChoiceField(
        label='品牌标志',
        required=False,
        queryset=MediaAsset.objects.none(),
        empty_label='使用系统默认标志',
        error_messages={'invalid_choice': '请选择本站可用的图片素材。'},
    )
    home_url = forms.CharField(label='品牌链接', max_length=255)

    def __init__(self, *args, site: Site, **kwargs):
        super().__init__(*args, **kwargs)
        self.site = site
        self.fields['logo_asset'].queryset = MediaAsset.objects.filter(
            site=site,
            asset_type='image',
            status='active',
        ).order_by('-updated_at', '-id')

    def clean_home_url(self):
        value = self.cleaned_data['home_url'].strip()
        if not is_internal_admin_path(value):
            raise forms.ValidationError('只能填写本站路径，例如 /admin/workbench/。')
        return value

    def brand_values(self):
        logo = self.cleaned_data.get('logo_asset')
        return {
            'name': self.cleaned_data['name'],
            'subtitle': self.cleaned_data['subtitle'],
            'browser_title': self.cleaned_data['browser_title'],
            'logo_asset_id': logo.pk if logo is not None else None,
            'home_url': self.cleaned_data['home_url'],
        }

"""Template-variable contract shared by the inbox UI and queue boundary.

The editor describes typed input; private header media is attached at the
queue boundary and receives its provider ID only during dispatch.
"""
from __future__ import annotations

import re
from urllib.parse import parse_qs, urlsplit


class TemplateCompositionError(ValueError):
    pass


VARIABLE = re.compile(r'{{\s*([0-9]+|[a-z_][a-z0-9_]*)\s*}}')
MEDIA_HEADERS = {
    'image': {'type': 'image', 'label': '图片标题', 'accept': 'image/jpeg,image/png',
              'mime_types': ['image/jpeg', 'image/png'], 'max_bytes': 5 * 1024 * 1024},
    'video': {'type': 'video', 'label': '视频标题', 'accept': 'video/mp4,video/3gpp',
              'mime_types': ['video/mp4', 'video/3gpp'], 'max_bytes': 16 * 1024 * 1024},
    'document': {'type': 'document', 'label': '文档标题（PDF）', 'accept': 'application/pdf',
                 'mime_types': ['application/pdf'], 'max_bytes': 25 * 1024 * 1024},
}


def _authentication_schema(template, schema):
    raw = template.components_json
    if not isinstance(raw, list) or not 2 <= len(raw) <= 3:
        raise TemplateCompositionError('验证码模板结构不完整，请重新同步已批准模板。')
    components = {}
    for item in raw:
        if not isinstance(item, dict):
            raise TemplateCompositionError('验证码模板结构无效，请重新同步。')
        kind = str(item.get('type') or '').lower()
        if kind not in {'body', 'footer', 'buttons'} or kind in components:
            raise TemplateCompositionError('验证码模板不能包含媒体标题、重复组件或普通营销按钮。')
        components[kind] = item
    body = components.get('body', {}).get('text')
    if (not isinstance(body, str) or len(body) > 32768 or set(VARIABLE.findall(body)) != {'1'}
        or '{{' in VARIABLE.sub('', body) or '}}' in VARIABLE.sub('', body)):
        raise TemplateCompositionError('验证码模板必须同步实际正文，且正文只包含验证码变量1。')
    buttons = components.get('buttons', {}).get('buttons')
    if not isinstance(buttons, list) or len(buttons) != 1 or not isinstance(buttons[0], dict):
        raise TemplateCompositionError('验证码模板需要一个已批准的验证码按钮，请重新同步。')
    button = buttons[0]
    kind = str(button.get('type') or '').upper()
    otp_type = str(button.get('otp_type') or '').upper()
    if kind == 'URL':
        try:
            url = urlsplit(str(button.get('url') or ''))
            query = parse_qs(url.query)
        except ValueError:
            raise TemplateCompositionError('验证码按钮地址无效。') from None
        url_otp_type = str((query.get('otp_type') or [''])[0]).upper()
        if (url.scheme != 'https' or url.hostname not in {'www.whatsapp.com', 'whatsapp.com'}
            or url.username or url.password or url.path.rstrip('/') != '/otp/code'
            or query.get('code') != ['otp{{1}}'] or (otp_type and otp_type != url_otp_type)):
            raise TemplateCompositionError('认证模板不能使用普通链接按钮，请重新同步验证码按钮。')
        otp_type = url_otp_type
    elif kind != 'OTP':
        raise TemplateCompositionError('验证码按钮不能使用优惠券复制码或普通营销按钮。')
    if otp_type not in {'COPY_CODE', 'ONE_TAP', 'ZERO_TAP'}:
        raise TemplateCompositionError('无法识别验证码按钮模式，请重新同步。')
    field = {'name': 'template_authentication_code', 'variable': '1', 'label': '验证码',
        'max_length': 15, 'sensitive': True, 'pattern': '[A-Za-z0-9]{1,15}'}
    schema['fields'] = [field]
    schema['authentication'] = {'otp_type': otp_type, 'expires_field': 'template_authentication_expires_at'}
    schema['components'] = [
        {'type': 'body', 'fields': [field]},
        {'type': 'button', 'sub_type': 'url', 'index': '0', 'fields': [field]}]
    schema['preview'] = [{'label': '正文', 'text': body, 'fields': [field]}]
    if 'footer' in components:
        footer = components['footer'].get('text')
        if not isinstance(footer, str) or len(footer) > 32768 or '{{' in footer or '}}' in footer:
            raise TemplateCompositionError('验证码模板页脚不完整，请同步平台实际内容。')
        schema['preview'].append({'label': '页脚', 'text': footer, 'fields': []})
    schema['preview'].append({'label': '验证码按钮', 'text': '验证码按钮：{{1}}', 'fields': [field]})
    return schema


def template_composer_schema(template) -> dict:
    schema = {'name': template.name, 'fields': [], 'components': [], 'preview': [],
              'unsupported_reason': '', 'media_header': None, 'authentication': None}
    try:
        if str(getattr(template, 'category', '')).lower() == 'authentication':
            return _authentication_schema(template, schema)
        raw = template.components_json
        if not isinstance(raw, list) or len(raw) > 10:
            raise TemplateCompositionError('模板结构不完整，请重新同步模板。')
        seen = set()

        def text_component(text, *, kind, key, label, index=None):
            if not isinstance(text, str) or len(text) > 32768:
                raise TemplateCompositionError('模板文本无效，请重新同步模板。')
            names = list(dict.fromkeys(VARIABLE.findall(text)))
            remainder = VARIABLE.sub('', text)
            if '{{' in remainder or '}}' in remainder:
                raise TemplateCompositionError('模板包含无法识别的变量，请检查模板定义。')
            if len(names) > 40:
                raise TemplateCompositionError('模板变量过多，请选用较简单的模板。')
            if names and any(n.isdecimal() for n in names):
                if not all(n.isdecimal() for n in names):
                    raise TemplateCompositionError('模板不能混用编号变量和命名变量。')
                if any(len(n) > 2 for n in names):
                    raise TemplateCompositionError('模板变量编号无效。')
                names.sort(key=int)
                if names != [str(n) for n in range(1, len(names) + 1)]:
                    raise TemplateCompositionError('模板编号变量必须从1开始且连续。')
            fields = [{'name': f'template_{key}_{name}', 'variable': name,
                       'label': f'{label} · {{{{{name}}}}}',
                       'max_length': 60 if kind == 'header' else 1024}
                      for name in names]
            if kind == 'header' and len(fields) > 1:
                raise TemplateCompositionError('文本标题仅支持一个变量。')
            if kind == 'button' and names and names != ['1']:
                raise TemplateCompositionError('动态链接按钮仅支持编号变量1。')
            if kind == 'footer' and fields:
                raise TemplateCompositionError('模板页脚不能包含变量。')
            schema['fields'].extend(fields)
            schema['preview'].append({'label': label, 'text': text, 'fields': fields})
            if fields:
                component = {'type': kind, 'fields': fields}
                if kind == 'button':
                    component.update(sub_type='url', index=str(index))
                schema['components'].append(component)

        # Provider definitions are normalized into one stable API order.
        ordered = []
        for item in raw:
            if not isinstance(item, dict) or not isinstance(item.get('type'), str):
                raise TemplateCompositionError('模板结构不完整，请重新同步模板。')
            kind = item['type'].lower()
            if kind in seen or kind not in {'header', 'body', 'footer', 'buttons'}:
                raise TemplateCompositionError('此模板包含当前编辑器尚不支持的组件。')
            seen.add(kind)
            ordered.append((kind, item))
        for kind, item in sorted(ordered, key=lambda row: ('header', 'body', 'footer', 'buttons').index(row[0])):
            if kind == 'header' and str(item.get('format') or 'TEXT').lower() != 'text':
                media_type = str(item.get('format')).lower()
                if media_type not in MEDIA_HEADERS:
                    raise TemplateCompositionError('此模板标题需要专用参数，当前编辑器尚不支持。')
                schema['media_header'] = dict(MEDIA_HEADERS[media_type])
                continue
            if kind == 'buttons':
                buttons = item.get('buttons')
                if not isinstance(buttons, list) or len(buttons) > 10:
                    raise TemplateCompositionError('模板按钮结构无效，请重新同步模板。')
                for index, button in enumerate(buttons):
                    if not isinstance(button, dict):
                        raise TemplateCompositionError('模板按钮结构无效。')
                    button_type = str(button.get('type') or '').lower()
                    if button_type == 'url':
                        text_component(button.get('url'), kind='button', key=f'button_{index}',
                                       label=f'链接按钮{index + 1}', index=index)
                    elif button_type == 'copy_code':
                        field = {'name': f'template_button_{index}_code', 'variable': 'code',
                                 'label': f'复制码按钮{index + 1}', 'max_length': 15,
                                 'parameter_type': 'coupon_code'}
                        schema['fields'].append(field)
                        schema['components'].append({'type': 'button', 'sub_type': 'copy_code',
                            'index': str(index), 'fields': [field]})
                        schema['preview'].append({'label': field['label'],
                            'text': f'{field["label"]}：{{{{code}}}}', 'fields': [field]})
                    elif button_type not in {'phone_number', 'quick_reply'}:
                        raise TemplateCompositionError('此模板按钮需要专用参数，当前编辑器尚不支持。')
            else:
                text_component(item.get('text'), kind=kind, key=kind,
                               label={'header': '标题', 'body': '正文', 'footer': '页脚'}[kind])
    except TemplateCompositionError as exc:
        schema.update(fields=[], components=[], preview=[], media_header=None, authentication=None, unsupported_reason=str(exc))
    return schema


def compose_template_parameters(template, values) -> list[dict]:
    schema = template_composer_schema(template)
    if schema['unsupported_reason']:
        raise TemplateCompositionError(schema['unsupported_reason'])
    components = []
    for spec in schema['components']:
        parameters = []
        for field in spec['fields']:
            value = values.get(field['name'], '')
            if not isinstance(value, str) or not value.strip():
                raise TemplateCompositionError(f'请填写{field["label"]}。')
            value = value.strip()
            if field.get('sensitive') and not re.fullmatch(r'[A-Za-z0-9]{1,15}', value):
                raise TemplateCompositionError('验证码须为1–15位英文字母或数字，不能含空格或其他符号。')
            if len(value) > field['max_length']:
                raise TemplateCompositionError(f'{field["label"]}不能超过{field["max_length"]}个字符。')
            parameter_type = field.get('parameter_type', 'text')
            parameter = {'type': parameter_type, parameter_type: value}
            if parameter_type == 'text' and not field['variable'].isdecimal():
                parameter['parameter_name'] = field['variable']
            parameters.append(parameter)
        component = {k: v for k, v in spec.items() if k != 'fields'}
        component['parameters'] = parameters
        components.append(component)
    return components


def render_template_text(template, values) -> str:
    # Keep the durable conversation text equal to the selected template, not
    # the unrelated free-text draft left in the ordinary-message editor.
    compose_template_parameters(template, values)
    parts = []
    for part in template_composer_schema(template)['preview']:
        mapping = {f['variable']: values.get(f['name'], '').strip() for f in part['fields']}
        parts.append(VARIABLE.sub(lambda match: mapping[match.group(1)], part['text']))
    text = '\n'.join(parts) or f'模板：{template.name}'
    if len(text) > 4096:
        raise TemplateCompositionError('填写后的模板超过4096个字符，请缩短变量内容。')
    return text


def validate_authentication_parameters(template, parameters):
    """Enforce one shared OTP at queue/dispatch boundaries, including non-UI callers."""
    if str(getattr(template, 'category', '')).lower() != 'authentication':
        return
    schema = template_composer_schema(template)
    if schema['unsupported_reason']:
        raise TemplateCompositionError(schema['unsupported_reason'])
    try:
        code = parameters[0]['parameters'][0]['text']
    except (KeyError, TypeError, IndexError):
        raise TemplateCompositionError('验证码模板参数不完整。') from None
    expected = compose_template_parameters(template, {'template_authentication_code': code})
    if parameters != expected:
        raise TemplateCompositionError('验证码正文与按钮参数必须完全一致。')

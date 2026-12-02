"""Read one template from a fixed provider endpoint; never follow paging URLs."""
import re
from urllib.parse import quote, urlencode
from .types import WhatsAppPolicyError


def fetch(client, *, provider, waba_id, name, language):
    if (not isinstance(waba_id, str) or not re.fullmatch(r'[0-9]{1,40}', waba_id)
            or not isinstance(name, str) or not re.fullmatch(r'[a-z0-9_]{1,512}', name)
            or not isinstance(language, str) or not re.fullmatch(r'[a-zA-Z_]{2,20}', language)):
        raise WhatsAppPolicyError('请填写有效的 WABA ID、模板名称和语言代码。')
    if provider == 'meta':
        url = f'https://graph.facebook.com/{client.api_version}/{waba_id}/message_templates?' + urlencode({
            'name': name, 'fields': 'id,name,language,status,category,components', 'limit': 100})
        headers = {'Authorization': 'Bearer ' + client.token}
    elif provider == 'ycloud':
        url = 'https://api.ycloud.com/v2/whatsapp/templates/' + '/'.join(quote(v, safe='') for v in (waba_id, name, language))
        headers = {'X-API-Key': client.api_key}
    else:
        raise WhatsAppPolicyError('当前渠道不支持模板。')
    parsed, _ = client._http.request(url=url, body=None, content_type='application/json', headers=headers, method='GET')
    if provider == 'meta':
        candidates = parsed.get('data')
        if not isinstance(candidates, list):
            raise WhatsAppPolicyError('平台模板响应不完整。')
        candidates = [row for row in candidates if isinstance(row, dict) and row.get('name') == name and row.get('language') == language]
        if len(candidates) != 1:
            raise WhatsAppPolicyError('未找到唯一匹配的模板和语言，请核对平台配置。')
        parsed = candidates[0]
    if (parsed.get('name') != name or parsed.get('language') != language
            or ('wabaId' in parsed and parsed['wabaId'] != waba_id)
            or not isinstance(parsed.get('components'), list)
            or not isinstance(parsed.get('status'), str)):
        raise WhatsAppPolicyError('平台返回的模板身份或内容不匹配。')
    return {key: parsed.get(key, '') for key in ('id', 'name', 'language', 'status', 'category', 'components')}

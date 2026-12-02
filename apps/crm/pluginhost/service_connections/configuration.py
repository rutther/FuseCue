"""Optional deployment configuration; no network IO or secret generation."""
import base64
import binascii
import re
from .transport import Endpoint, parse_json, ConnectionError


class ConfigurationError(ValueError):
    pass


def deployment_config(environment):
    try:
        keys = parse_json(environment.get('SITEOS_SERVICE_CONNECTOR_KEYS_JSON', '{}'))
        active = environment.get('SITEOS_SERVICE_CONNECTOR_ACTIVE_KEY', '')
        if len(keys) > 20 or (keys and active not in keys) or (not keys and active):
            raise ValueError()
        for key_id, value in keys.items():
            if (not re.fullmatch('[A-Za-z0-9_-]{1,48}', key_id) or not isinstance(value, str)
                    or len(base64.b64decode(value, validate=True)) != 32):
                raise ValueError()
        raw_policies = parse_json(environment.get('SITEOS_SERVICE_NETWORK_POLICIES_JSON', '{}'))
        if len(raw_policies) > 100:
            raise ValueError()
        policies = {}
        for origin, policy in raw_policies.items():
            if (not isinstance(policy, dict) or not set(policy) <= {'private_networks', 'allow_loopback_http'}
                    or not isinstance(policy.get('private_networks', []), list)
                    or len(policy.get('private_networks', [])) > 64
                    or type(policy.get('allow_loopback_http', False)) is not bool):
                raise ValueError()
            endpoint = Endpoint(origin, private_networks=policy.get('private_networks', ()),
                                allow_loopback_http=policy.get('allow_loopback_http', False))
            if endpoint.origin in policies:
                raise ValueError()
            policies[endpoint.origin] = policy
        return {'SITEOS_SERVICE_CONNECTOR_KEYS': keys, 'SITEOS_SERVICE_CONNECTOR_ACTIVE_KEY': active,
                'SITEOS_SERVICE_NETWORK_POLICIES': policies}
    except (TypeError, ValueError, AttributeError, binascii.Error, ConnectionError):
        raise ConfigurationError('服务连接部署配置无效。请核对独立密钥和网络策略；配置内容不会回显。') from None

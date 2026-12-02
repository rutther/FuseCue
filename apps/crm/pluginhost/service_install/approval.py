"""Short-lived, nonsecret operator approval for the target-side catalog."""
import hashlib
import uuid
from django.core import signing

SALT='siteos-host-service-install-v1'


def _session(key):
    if not isinstance(key,str) or not 16<=len(key)<=200:
        raise ValueError('需要当前已登录的浏览器会话。')
    return hashlib.sha256(key.encode()).hexdigest()


def issue(actor,*,session_key,selected,catalog,inventory):
    return signing.dumps({'actor':actor.pk,'session':_session(session_key),'target':selected.key,
        'instance':selected.instance_id,'identity':str(uuid.uuid4()),'catalog':catalog,'inventory':inventory},
        salt=SALT,compress=True)


def read(token,*,actor,session_key,selected):
    try:
        if not isinstance(token,str) or len(token)>131072:
            raise ValueError()
        value=signing.loads(token,salt=SALT,max_age=300)
        if (not isinstance(value,dict) or value.get('actor')!=actor.pk or value.get('session')!=_session(session_key)
                or value.get('target')!=selected.key or value.get('instance')!=selected.instance_id):
            raise ValueError()
        uuid.UUID(value['identity'])
        if value['catalog']['instance_id']!=selected.instance_id:
            raise ValueError()
        return value
    except (ValueError,TypeError,KeyError,signing.BadSignature):
        raise ValueError('安装页面已过期或不属于当前操作人、浏览器和目标，请重新核对。') from None

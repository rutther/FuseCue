"""Closed maintenance cursor captured in an authenticated upgrade request.

The epoch is a maintenance observation, not authority to rewrite application
history. Capturing this value does not authorize recovery or adopt resources.
"""
from dataclasses import asdict,dataclass
import json
from .application_versions import _digest,_uuid


@dataclass(frozen=True)
class DeploymentGuard:
    head_fingerprint:str
    maintenance_id:str|None
    maintenance_epoch:int

    def __post_init__(self):
        if (not _digest(self.head_fingerprint)
                or (self.maintenance_id is not None and not _uuid(self.maintenance_id))
                or type(self.maintenance_epoch) is not int
                or not 1<=self.maintenance_epoch<2**63-1):
            raise ValueError('应用指针或维护代次绑定无效。')

    def document(self):
        return json.dumps(asdict(self),sort_keys=True,separators=(',',':'),allow_nan=False)

    @classmethod
    def parse(cls,document):
        try:
            value=json.loads(document)
            if not isinstance(value,dict) or set(value)!={'head_fingerprint','maintenance_id','maintenance_epoch'}:
                raise ValueError()
            guard=cls(**value)
            if guard.document()!=document:raise ValueError()
            return guard
        except (ValueError,TypeError,KeyError):
            raise ValueError('原升级维护绑定无法解析。') from None

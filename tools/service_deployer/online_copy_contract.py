"""Stdlib-only source-baked online-copy scope; no database or authorization."""
from dataclasses import asdict,dataclass
import re
import uuid
from .signatures import canonical


def validate_copy_fields(*,step_id,table,pk_column,source_column,target_column,batch_size,max_rounds):
    """One source-defined copy step; shared by metadata and native binding."""
    if (not isinstance(step_id,str) or not re.fullmatch('[a-z][a-z0-9-]{0,62}',step_id)
            or any(not isinstance(v,str) or not re.fullmatch('[a-z][a-z0-9_]{0,62}',v)
                for v in (table,pk_column,source_column,target_column))
            or len({pk_column,source_column,target_column})!=3
            or type(batch_size) is not int or not 1<=batch_size<=1000
            or type(max_rounds) is not int or not 1<=max_rounds<=8):
        raise ValueError('在线复制步骤字段或批次范围无效。')


def validate_copy_steps(value):
    if not isinstance(value,list) or not 1<=len(value)<=32:
        raise ValueError('在线复制需要有限的源内步骤。')
    keys={'step_id','table','pk_column','source_column','target_column','batch_size','max_rounds'}
    for step in value:
        if not isinstance(step,dict) or set(step)!=keys:raise ValueError('在线复制步骤合同不完整。')
        validate_copy_fields(**step)
    names=[step['step_id'] for step in value]
    destinations=[(step['table'],step['target_column']) for step in value]
    if names!=sorted(set(names)) or len(set(destinations))!=len(value):
        raise ValueError('在线复制步骤必须唯一、有序且不重复写入目标字段。')


@dataclass(frozen=True)
class OnlineCopySpec:
    operation_id:str
    step_id:str
    installation_id:str
    instance_id:str
    source_release:str
    target_release:str
    source_epoch:int
    plan_digest:str
    table:str
    pk_column:str
    source_column:str
    target_column:str
    batch_size:int=100
    max_rounds:int=4
    schema_version:int=1

    def __post_init__(self):
        try:
            validate_copy_fields(**{name:getattr(self,name) for name in
                ('step_id','table','pk_column','source_column','target_column','batch_size','max_rounds')})
            if any(not isinstance(v,str) or str(uuid.UUID(v))!=v for v in (self.operation_id,self.installation_id)):
                raise ValueError()
            if (not isinstance(self.instance_id,str) or not re.fullmatch('[A-Za-z0-9._-]{1,100}',self.instance_id)
                    or any(not isinstance(v,str) or not re.fullmatch('[a-f0-9]{64}',v)
                        for v in (self.source_release,self.target_release,self.plan_digest))
                    or self.source_release==self.target_release
                    or type(self.source_epoch) is not int or not 1<=self.source_epoch<2**63-1
                    or type(self.schema_version) is not int or self.schema_version!=1):raise ValueError()
        except (ValueError,TypeError,AttributeError):raise ValueError('在线复制需要有界、源内固定且完整绑定的原操作合同。') from None

    def document(self):return canonical(asdict(self))

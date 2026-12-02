"""Stdlib-only one-batch contracts, not execution authority or Web SQL input."""
from dataclasses import dataclass
import hashlib
import json
import re
import uuid

from .migration_plan import MigrationTransition,parse_migration_transition
from .online_copy_contract import OnlineCopySpec
from .signatures import canonical


def _digest(value):return isinstance(value,str) and re.fullmatch('[a-f0-9]{64}',value) is not None


@dataclass(frozen=True)
class OnlineCopyRequest:
    envelope:MigrationTransition
    job_id:str
    action:str
    step_index:int
    expected_checkpoint:str|None=None
    schema_version:int=1

    def __post_init__(self):
        try:
            if (not isinstance(self.envelope,MigrationTransition) or self.envelope.schema_version!=3
                    or not isinstance(self.job_id,str) or str(uuid.UUID(self.job_id))!=self.job_id
                    or self.job_id==self.envelope.transition.request_id
                    or self.action not in ('begin','batch','inspect')
                    or type(self.step_index) is not int or not 0<=self.step_index<32
                    or type(self.schema_version) is not int or self.schema_version!=1
                    or (self.expected_checkpoint is not None if self.action=='inspect'
                        else not _digest(self.expected_checkpoint))):raise ValueError()
        except (ValueError,TypeError,AttributeError):
            raise ValueError('复制子任务需要原计划、独立身份及有界检查点。') from None

    def document(self):
        return canonical({'schema_version':1,'migration':json.loads(self.envelope.document()),
            'job_id':self.job_id,'action':self.action,'step_index':self.step_index,
            'expected_checkpoint':self.expected_checkpoint})


def parse_online_copy_request(body):
    def unique(pairs):
        result={}
        for key,value in pairs:
            if key in result:raise ValueError()
            result[key]=value
        return result
    try:
        if not isinstance(body,(str,bytes)) or len(body if isinstance(body,bytes) else body.encode())>65536:
            raise ValueError()
        value=json.loads(body,object_pairs_hook=unique)
        if not isinstance(value,dict) or set(value)!={'schema_version','migration','job_id','action','step_index','expected_checkpoint'}:
            raise ValueError()
        return OnlineCopyRequest(parse_migration_transition(canonical(value['migration'])),value['job_id'],
            value['action'],value['step_index'],value['expected_checkpoint'],value['schema_version'])
    except (ValueError,TypeError,KeyError,UnicodeError,RecursionError):
        raise ValueError('复制子任务输入无效，未执行数据库操作。') from None


def _progress(spec,state):
    if not isinstance(spec,OnlineCopySpec):raise ValueError('缺少原复制合同。')
    if state is None:return None
    fields={'operation_id','step_id','source_epoch','cursor','upper_bound','rounds','copied_rows','status','updated_rows'}
    if (not isinstance(state,dict) or set(state)!=fields
            or (state['operation_id'],state['step_id'],state['source_epoch'])!=(spec.operation_id,spec.step_id,spec.source_epoch)
            or any(type(state[key]) is not int or not 0<=state[key]<2**63
                for key in ('source_epoch','cursor','upper_bound','rounds','copied_rows','updated_rows'))
            or state['cursor']>state['upper_bound'] or state['rounds']>spec.max_rounds
            or state['updated_rows']>min(spec.batch_size,state['copied_rows'])
            or state['status'] not in ('copying','complete')
            or state['status']=='complete' and state['cursor']!=state['upper_bound']):
        raise ValueError('复制检查点与原步骤或批次范围不匹配。')
    return dict(state)


def checkpoint_digest(spec,state):
    state=_progress(spec,state)
    # Row counts from THIS reply are not durable state: inspect returns zero.
    if state is not None:state['updated_rows']=0
    return hashlib.sha256(canonical({'specification':hashlib.sha256(spec.document()).hexdigest(),
        'checkpoint':state})).hexdigest()


def online_copy_result(request,spec,state):
    if not isinstance(request,OnlineCopyRequest) or not isinstance(spec,OnlineCopySpec):
        raise ValueError('缺少原复制子任务与步骤。')
    t=request.envelope.transition
    if (spec.operation_id,spec.installation_id,spec.instance_id,spec.source_release,spec.target_release,
            spec.source_epoch,spec.plan_digest)!=(t.request_id,t.installation_id,t.instance_id,
                t.from_release,t.to_release,t.from_epoch,request.envelope.plan_digest):
        raise ValueError('复制结果不属于原计划及转换。')
    state=_progress(spec,state)
    if ((state is None and request.action!='inspect')
            or request.action!='batch' and state is not None and state['updated_rows']!=0):
        raise ValueError('复制结果缺少对应动作的真实检查点。')
    return {'schema_version':1,'status':'observed' if request.action=='inspect' else 'completed',
        'job_id':request.job_id,'operation_id':t.request_id,'plan_digest':request.envelope.plan_digest,
        'action':request.action,'step_index':request.step_index,'expected_checkpoint':request.expected_checkpoint,
        'checkpoint':state,'checkpoint_digest':checkpoint_digest(spec,state)}


def parse_online_copy_result(request,spec,value):
    if not isinstance(value,dict):raise ValueError('复制子任务没有返回原检查点。')
    expected=online_copy_result(request,spec,value.get('checkpoint'))
    if (set(value)!=set(expected) or type(value.get('schema_version')) is not int
            or type(value.get('step_index')) is not int or value!=expected):
        raise ValueError('复制子任务回执与原身份或检查点不匹配。')
    return expected

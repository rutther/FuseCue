"""Fixed signed service child for original channel switches; no public RPC."""
import hashlib
import uuid

from .business_maintenance import parse_business_state,business_input,compensation_transition
from .docker_service import DockerService
from .release import CHANNEL_SWITCH_MAINTENANCE_CAPABILITY
from .upgrade_job import UpgradeJob


class BusinessMaintenanceJob(UpgradeJob):
    def __init__(self,service,transition,*,action,inspection_id=None,compensation=None,attempt_id=None):
        if attempt_id is not None:
            if (action!='restore' or not isinstance(attempt_id,str)
                    or str(uuid.UUID(attempt_id))!=attempt_id):
                raise ValueError('业务恢复尝试需要单独的原收尾请求身份。')
        if (not isinstance(service,DockerService) or action not in ('close','pause','inspect','restore')
                or CHANNEL_SWITCH_MAINTENANCE_CAPABILITY not in service.release.capabilities
                or action=='inspect' and inspection_id is None
                or action!='inspect' and inspection_id is not None
                or action in ('close','pause') and compensation is not None):
            raise ValueError('原渠道开关子任务需要单独签名能力及明确动作。')
        super().__init__(service,transition,inspect=action=='inspect',inspection_id=inspection_id)
        self.compensation=compensation_transition(transition,compensation)
        self.business_action=action;self.action='business_'+action
        self.name='siteos-cv-job-'+hashlib.sha256((self.request_id+':'+self.action+
            (':'+inspection_id if inspection_id else '')+
            (':compensation:'+self.compensation.request_id if self.compensation is not None else '')+
            (':attempt:'+attempt_id if attempt_id is not None else '')).encode()).hexdigest()[:24]
        self.labels={**self.labels,'siteos.conversations.upgrade-stage':self.action,
            'siteos.conversations.upgrade-input':hashlib.sha256(self._input_document()).hexdigest()}
        if attempt_id is not None:self.labels['siteos.conversations.business-attempt']=attempt_id
        self.command=['service_business','--'+action]

    def receipt(self,value):
        if not isinstance(value,dict) or set(value)!={'maintenance'}:
            raise ValueError('原渠道开关子任务返回了未知结果。')
        return {'maintenance':parse_business_state(self.transition,value['maintenance'],
            action=self.business_action,compensation=self.compensation)}

    def _input_document(self):
        if self.migration_envelope is not None:
            if self.compensation is not None:raise ValueError('结构变化补偿需要独立兼容回退合同。')
            return self.migration_envelope.document()
        return business_input(self.transition,self.compensation)

    def start_existing(self,identity,environment,*,check_current,before_start):
        if self.business_action not in ('close','pause','restore'):
            raise ValueError('原开关续行不能启动只读核对或已执行任务。')
        return self._start_unstarted(identity,environment,check_current=check_current,before_start=before_start)

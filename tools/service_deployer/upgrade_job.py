"""Fixed signed upgrade/receipt jobs using the existing owned-child engine.

This is not admission or a public RPC operation. A coordinator must verify both
releases, their compatibility and the current deployment/authorization first.
No storage/credential archive is mounted; native input is the closed transition.
"""
import hashlib
import json
import re

from .docker_service import DockerService
from .backup_requests import _identity
from .release import COMPATIBLE_UPGRADE_CAPABILITY,NATIVE_STATE_INSPECTION_CAPABILITY
from .restore_job import RestoreJob
from .upgrade_contract import ReleaseTransition
from .transition_state import parse_transition_state


class UpgradeJob(RestoreJob):
    def __init__(self,service,transition,*,inspect=False,inspection_id=None,inspect_state=False,attempt_id=None):
        if (not isinstance(service,DockerService) or service.image_contract is None
                or not isinstance(transition,ReleaseTransition) or type(inspect) is not bool or type(inspect_state) is not bool
                or COMPATIBLE_UPGRADE_CAPABILITY not in service.release.capabilities
                or transition.instance_id!=service.instance_id):
            raise ValueError('版本切换要求已认证运行镜像、显式能力和精确业务身份。')
        if inspect_state and (not inspect or inspection_id is None
                or NATIVE_STATE_INSPECTION_CAPABILITY not in service.release.capabilities):
            raise ValueError('明确状态核对需要独立核对代次和已签名的新原生能力。')
        if inspection_id is not None:
            if not inspect or _identity(inspection_id)==transition.request_id:
                raise ValueError('独立核对代次只能用于inspect，且不能冒充原转换请求。')
        if attempt_id is not None and (inspect or _identity(attempt_id)==transition.request_id):
            raise ValueError('独立执行尝试必须是不同UUID，且不能用于只读查询。')
        driver=transition.to_release if transition.mode=='upgrade' else transition.from_release
        if service.release.digest!=driver:
            raise ValueError('固定版本切换驱动与已批准发行不匹配。')
        self.service,self.runner,self.transition=service,service.runner,transition
        from .migration_plan import migration_envelope_for_release
        self.migration_envelope=migration_envelope_for_release(service.release,transition)
        self.request_id=transition.request_id
        self.action='inspect_release_state' if inspect_state else 'inspect_release' if inspect else 'transition_release'
        self.inspection_id=inspection_id;self.attempt_id=attempt_id
        child=self.request_id+':'+self.action+(':'+inspection_id if inspection_id is not None else '')
        if attempt_id is not None:child+=':attempt:'+attempt_id
        self.name='siteos-cv-job-'+hashlib.sha256(child.encode()).hexdigest()[:24]
        self.labels={**service.labels,'siteos.conversations.upgrade-request':self.request_id,
            'siteos.conversations.upgrade-contract':transition.contract_hash,
            'siteos.conversations.upgrade-stage':self.action,
            'siteos.conversations.upgrade-input':hashlib.sha256(
                self.migration_envelope.document() if self.migration_envelope is not None else transition.document()).hexdigest()}
        if self.migration_envelope is not None:
            self.labels['siteos.conversations.migration-plan']=self.migration_envelope.plan_digest
        if inspection_id is not None:self.labels['siteos.conversations.upgrade-inspection']=inspection_id
        if attempt_id is not None:self.labels['siteos.conversations.upgrade-attempt']=attempt_id
        self.command=['service_upgrade',*(['--inspect-state'] if inspect_state else ['--inspect'] if inspect else [])]
        self.environment=None

    def mounts(self):return []
    def extra_mounts(self):return []
    def _storage_check(self):pass

    def inspected_terminal(self):
        """Observe an exact exited original; never infer a native outcome.

        A nonzero exit/OOM can follow a PG commit. This reader preserves all
        command/image/environment/mount/network checks. Running, dead and
        created children remain unknown. No start/remove or receipt is issued.
        """
        return self._inspected(allow_created=False,require_success=False)

    def _base_args(self,environment):
        return self.service._base(self.name,environment,include_storage=False)

    def _validate_input(self,input):
        if input!=self._input_document():
            raise ValueError('固定版本切换stdin必须与原请求完整合同相同。')
        return True

    def _input_document(self):
        return self.migration_envelope.document() if self.migration_envelope is not None else self.transition.document()

    def run(self,environment,*,on_created,input=None):
        if input is not None:
            raise ValueError('版本切换不接受外部stdin或任意参数。')
        return super().run(environment,on_created=on_created,input=self._input_document())

    def start_existing(self,identity,environment,*,check_current,before_start):
        """Start one exact never-started apply child under fresh write authority.

        No create/restart/remove or caller stdin. Exited originals, including
        failed/OOM children, require native reconciliation and cannot use this.
        """
        if self.action!='transition_release':
            raise ValueError('原转换续行不能启动其他动作或只读核对。')
        return self._start_unstarted(identity,environment,check_current=check_current,before_start=before_start)

    def _start_unstarted(self,identity,environment,*,check_current,before_start):
        """Shared exact-created child engine; public subclasses choose actions."""
        if (not isinstance(identity,str) or re.fullmatch('[a-f0-9]{64}',identity) is None
                or not callable(check_current) or not callable(before_start)):
            raise ValueError('原转换续行需要精确CID和当前写入授权，不能重启只读或已执行任务。')
        def unstarted():
            row=self.inspected(allow_created=True);state=row['State']
            if (row['Id']!=identity or state['Status']!='created' or state.get('Running') is not False
                    or state.get('Pid')!=0 or state.get('StartedAt')!='0001-01-01T00:00:00Z'
                    or type(row.get('RestartCount')) is not int or row['RestartCount']!=0):
                raise ValueError('原转换子任务不是同一个从未启动的创建结果。')
        check_current();self.environment=dict(environment);self.service.release.revalidate()
        unstarted();before_start(identity);check_current()
        self.service._validate_image();self.service._validate_network();unstarted();check_current()
        result=self._run(['start','--attach','--interactive',identity],input=self._input_document(),timeout=600)
        row=self.inspected()
        if row['Id']!=identity or not isinstance(result.stdout,bytes) or len(result.stdout)>4096:
            raise ValueError('原转换子任务的完成身份或回执未知，保留现场。')
        check_current()
        try:value=json.loads(result.stdout)
        except ValueError:raise ValueError('原转换子任务未返回有效原生回执。') from None
        return self.receipt(value)

    def receipt(self,value):
        if self.action=='inspect_release_state':
            if (not isinstance(value,dict) or set(value)!={'status','action','observation'}
                    or value['status']!='observed' or value['action']!='inspect-state'):
                raise ValueError('固定状态子任务没有返回明确原生观察。')
            return {**value,'observation':parse_transition_state(self.transition,value['observation'])}
        expected={'request_id':self.request_id,'installation_id':self.transition.installation_id,
            'instance_id':self.transition.instance_id,'release_digest':self.transition.to_release,
            'epoch':self.transition.to_epoch,'fingerprint':hashlib.sha256(self.transition.document()).hexdigest()}
        action='inspect' if self.action=='inspect_release' else 'apply'
        if (not isinstance(value,dict) or set(value)!={'status','action','transition'}
                or value['status']!='completed' or value['action']!=action
                or not isinstance(value['transition'],dict)
                or set(value['transition'])!=set(expected)|{'replayed'}
                or type(value['transition']['epoch']) is not int
                or type(value['transition']['replayed']) is not bool
                or any(value['transition'][key]!=item for key,item in expected.items())
                or (action=='inspect' and value['transition']['replayed'] is not True)):
            raise ValueError('版本切换子任务未返回本次原请求的精确结果。')
        return value

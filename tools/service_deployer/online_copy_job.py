"""A fixed one-batch child with current authority before create AND start.

No public route or general Docker command is introduced. The Root preparation
owner must persist intent/CID/result and reconcile an unknown exact child before
issuing the next job with its newly observed checkpoint. This is not a loop.
"""
import hashlib

from .docker_service import DockerService
from .migration_plan import online_copy_specs
from .online_copy_protocol import OnlineCopyRequest,parse_online_copy_result
from .release import ONLINE_COPY_CAPABILITY
from .restore_job import RestoreJob
from .upgrade_job import UpgradeJob


class OnlineCopyJob(UpgradeJob):
    def __init__(self,service,transition,*,job_id,action,step_index,expected_checkpoint=None):
        if not isinstance(service,DockerService) or ONLINE_COPY_CAPABILITY not in service.release.capabilities:
            raise ValueError('在线复制子任务需要单独的签名命令能力。')
        checked=service.release.revalidate()
        if (checked.digest,checked.capabilities)!=(service.release.digest,service.release.capabilities):
            raise ValueError('在线复制能力不在原签名发行物中。')
        super().__init__(service,transition)
        self.copy_request=OnlineCopyRequest(self.migration_envelope,job_id,action,step_index,expected_checkpoint)
        specs=online_copy_specs(service.release.root,self.migration_envelope)
        if step_index>=len(specs):raise ValueError('复制步骤不在原签名计划中。')
        self.copy_spec=specs[step_index]
        self.action='online_copy_'+action
        self.name='siteos-cv-job-'+hashlib.sha256((self.request_id+':online-copy:'+job_id).encode()).hexdigest()[:24]
        self.labels={**self.labels,'siteos.conversations.upgrade-stage':self.action,
            'siteos.conversations.online-copy-job':job_id,'siteos.conversations.online-copy-step':str(step_index),
            'siteos.conversations.upgrade-input':hashlib.sha256(self._input_document()).hexdigest()}
        self.command=['service_online_copy']

    def _input_document(self):return self.copy_request.document()

    def receipt(self,value):return parse_online_copy_result(self.copy_request,self.copy_spec,value)

    def run(self,environment,*,on_created,check_current=None,input=None):
        if input is not None or not callable(check_current):
            raise ValueError('在线复制子任务只接受原固定输入和当前Root执行授权。')
        check_current()
        return RestoreJob.run(self,environment,on_created=on_created,input=self._input_document(),
            before_mutation=check_current)

    def start_existing(self,identity,environment,*,check_current,before_start):
        if self.copy_request.action=='inspect':
            raise ValueError('在线复制续行不能启动旧只读任务。')
        return self._start_unstarted(identity,environment,check_current=check_current,before_start=before_start)

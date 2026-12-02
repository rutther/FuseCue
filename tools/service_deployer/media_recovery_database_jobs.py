"""Bind fixed private DB jobs to the original authenticated Root recovery.

Used only by the offline Root operator, under AgentLease and a checked current
deployment. This layer does not stop applications, clear fences, issue authority,
or manufacture an OS death proof. Its caller supplies the existing current-head
check; no command, environment, or callable is accepted from an HTTP request.
"""
import time
from .media_recovery_job import MediaRecoveryJob
from .media_recovery_state import MediaRecoveryState
from .state import InstallConflict


class MediaRecoveryDatabaseJobs:
    phases={'begin':'fence_intent','apply':'database_intent','finish':'finish_intent'}
    evidence={'begin':('fence_job','fence_manifest'),'apply':('database_job','database_receipt'),
        'finish':('finish_job','finish_receipt')}

    def __init__(self,journal,identity,token,service,bundle,hashes,*,environment,check_current):
        if not isinstance(journal,MediaRecoveryState) or not callable(check_current):
            raise ValueError('original_root_media_checkpoint_required')
        self.journal,self.identity,self.token=journal,identity,token
        self.service,self.bundle,self.hashes=service,bundle,hashes
        self.environment,self.check_current=dict(environment),check_current

    def _check(self,action):
        self.check_current()
        record=self.journal.record(self.identity)
        if record['phase']!=self.phases[action] or record['state']!='running':
            raise InstallConflict('原附件恢复阶段已变化。')
        # Claim validation remains in the same authenticated journal transaction,
        # including on observation-only iterations and lost-result readback.
        self.journal.advance(self.identity,self.token,record['phase'])
        return record

    def cleanup(self):
        """Release only original terminal helpers after durable domain finish.

        All request/result files and Root job history remain. Recording the
        complete plan before the first rm makes a lost rm reply resumable;
        absence before that intent is an inspection failure, never success.
        """
        self.check_current();record=self.journal.record(self.identity)
        if record['state']!='running' or record['phase']!='media_finished':
            raise InstallConflict('附件数据库尚未完成，不能清理维护容器。')
        self.journal.advance(self.identity,self.token,'media_finished')
        version=record['scene']['version'];entries=[]
        for action in self.phases:
            rows=[event for event in record['jobs'] if event['action']==action]
            if not rows or rows[-1]['step']!='finished' or any(
                    key not in record['evidence'] for key in self.evidence[action]):
                raise InstallConflict('原附件数据库任务没有完整完成凭据。')
            request={'format':1,'action':action,'operation':self.identity,
                'instance_id':version['business_instance_id'],'installation_id':version['installation_id']}
            if action=='apply':request['items']=record['evidence']['file_results']
            for created in (row for row in rows if row['step']=='created'):
                terminal=[row for row in rows if row['attempt']==created['attempt'] and row['step'] in ('finished','failed')]
                if len(terminal)!=1:raise InstallConflict('原维护容器尚无确定终态。')
                job=MediaRecoveryJob(self.service,self.bundle,self.hashes,request,created['attempt'])
                if job.digest!=created['contract_hash'] or job.helper_digest!=record['scene']['helper_digest']:
                    raise InstallConflict('原维护容器的清理合同已变化。')
                job.open_existing()
                entries.append((created,terminal[0],job))
        plan=record['evidence'].get('helper_cleanup')
        if plan is None:
            plan=[]
            for created,terminal,job in entries:
                self.check_current();identity=created['container_id']
                snapshot=job.terminal_snapshot(self.environment,identity)
                observed=job.observe(self.environment,identity)
                if terminal['step']=='finished':
                    result_key=self.evidence[created['action']][1]
                    if observed['state']!='succeeded' or observed['receipt']['result']!=record['evidence'][result_key]:
                        raise InstallConflict('原维护容器的完成回执不匹配。')
                elif observed['state']!='failed':raise InstallConflict('原失败维护容器的终态已变化。')
                plan.append({'action':created['action'],'attempt':created['attempt'],
                    'contract_hash':created['contract_hash'],'terminal':snapshot})
            self.journal.advance(self.identity,self.token,'media_finished',{'helper_cleanup':plan})
        expected=[(created['action'],created['attempt'],created['contract_hash'],created['container_id'])
            for created,_,_ in entries]
        actual=[(row['action'],row['attempt'],row['contract_hash'],row['terminal']['container_id']) for row in plan]
        if actual!=expected:raise InstallConflict('原维护容器清理清单不匹配。')
        for (_,_,job),row in zip(entries,plan):
            self.check_current();self.journal.advance(self.identity,self.token,'media_finished')
            job.remove_terminal(self.environment,row['terminal']['container_id'],row['terminal'])
        self.check_current()
        self.journal.advance(self.identity,self.token,'media_finished',{
            'helper_cleanup_done':{'removed_original_terminal_helpers':len(entries)}})

    def run(self,action,*,items=None,retry_failed=False):
        if action not in self.phases or type(retry_failed) is not bool or (action!='apply' and items is not None):
            raise ValueError('invalid_fixed_media_action')
        record=self._check(action);version=record['scene']['version']
        request={'format':1,'action':action,'operation':self.identity,
            'instance_id':version['business_instance_id'],'installation_id':version['installation_id']}
        if action=='apply':request['items']=items
        previous=[row for row in record['jobs'] if row['action']==action]
        last=previous[-1] if previous else None
        attempt=last['attempt'] if last is not None else 1

        def make(attempt):
            job=MediaRecoveryJob(self.service,self.bundle,self.hashes,request,attempt)
            if job.helper_digest!=record['scene']['helper_digest']:
                raise InstallConflict('原受信恢复模块已变化。')
            if last is not None and job.digest!=last['contract_hash']:
                raise InstallConflict('不能更换原维护任务的请求合同。')
            job.prepare();return job

        job=make(attempt)
        if last is not None and last['step']=='failed':
            self._check(action)
            # A known terminal outcome, not its recorded time or an old client
            # error, is the prerequisite for an explicit same-operation retry.
            old=job.observe(self.environment,last['container_id'])
            if old['state']!='failed' or not retry_failed:
                raise InstallConflict('原失败任务需要明确核对，未自动重试。')
            attempt+=1;job=make(attempt);last=None
        elif retry_failed:
            raise InstallConflict('原任务没有已核对的失败结果，不能要求重试。')

        if last is None:
            self._check(action)
            self.journal.job_event(self.identity,self.token,action,attempt,'intent',job.digest)
            last={'step':'intent'}
        if last['step']=='intent':
            self._check(action)
            discovered=job._inspect(job.name)
            def created(identity):
                self._check(action)
                self.journal.job_event(self.identity,self.token,action,attempt,'created',job.digest,container_id=identity)
            if discovered is None:
                identity=job.create(self.environment,on_created=created)
            else:
                # Docker create may have succeeded before Root saved its CID.
                # Adopt ONLY this exact fixed-name, image, request, helper,
                # environment and mount contract. Never create a second job.
                original=job.inspected(self.environment)
                identity=original['Id'];created(identity)
        else:identity=last['container_id']

        self._check(action)
        current=job.observe(self.environment,identity)
        if current['state']=='created':
            self._check(action);job.start(self.environment,identity)
            current=job.observe(self.environment,identity)
        while current['state']=='running':
            self._check(action);time.sleep(1)
            current=job.observe(self.environment,identity)
        self._check(action)
        if current['state']=='failed':
            self.journal.job_event(self.identity,self.token,action,attempt,'failed',job.digest,container_id=identity)
            self.journal.block(self.identity,self.token,'media_helper_failed')
            raise InstallConflict('原附件恢复任务已失败；原任务及文件已保留，未自动重试。')
        if current['state']!='succeeded':raise InstallConflict('原附件恢复任务结果仍未知。')
        self.journal.job_event(self.identity,self.token,action,attempt,'finished',job.digest,container_id=identity)
        job_key,result_key=self.evidence[action]
        result=current['receipt']['result']
        self.journal.advance(self.identity,self.token,self.phases[action],{
            job_key:{'id':identity,'contract_hash':job.digest},result_key:result})
        return result

"""Fixed application transition shared by original and authorized continuation.

Admission, preparation, resource adoption, publication and capacity closure stay
with their authenticated owners. This function accepts only those live facades;
no caller-selected command/SQL/image or generic workflow is introduced.
"""
import hashlib

from .state import InstallConflict


def advance(execution,*,old,target,driver,environments,phase,verify,current,
            application_factory,job_factory,starting=None):
    from .application_upgrades import UpgradeExecution
    from .upgrade_continuation import ContinuedUpgradeExecution
    from .docker_service import DockerService
    if (not isinstance(execution,(UpgradeExecution,ContinuedUpgradeExecution))
            or any(not isinstance(service,DockerService) for service in (old,target,driver))
            or phase not in ('before_stop','quiescent','before_native','after_native','before_start','after_start')):
        raise InstallConflict('应用步骤需要原执行身份及已核对的明确阶段。')
    e=execution;q=e.queue
    current();verify(phase);health=None
    def step(name):
        current()
        with q.store._write() as db:return e._step(db,name)
    def business(action,at_phase):
        from .business_maintenance_job import BusinessMaintenanceJob
        current();job=BusinessMaintenanceJob(driver,e.transition,action=action)
        name='business_'+action
        e.intent(name,{'name':job.name,'image_id':driver.image,'action':action,
            'transition_hash':hashlib.sha256(e.transition.document()).hexdigest()})
        original=step(name)
        if original['result'] is not None:return
        if original.get('business_inspection_id') is not None and original.get('recovered_result') is not None:
            # This is a fresh inspected postcondition plus a complete physical
            # phase/quiescence check, never a fabricated old command receipt.
            current();verify(at_phase);return
        def before(identity):
            current();verify(at_phase)
            if starting is not None:starting(name,identity)
            current()
        def created(identity):e.observe(name,identity);before(identity)
        if original['container_id'] is None:
            result=job.run(environments['migration'],on_created=created)
        else:
            result=job.start_existing(original['container_id'],environments['migration'],
                check_current=current,before_start=before)
        e.business_result(action,result['maintenance']);verify(at_phase)
    if phase=='before_stop':
        if e.business_maintenance_required():business('close','before_stop')
        value=application_factory(old).stop_existing(environments['old_runtime'],e.original.container_id,
            check_current=current,before_stop=lambda identity:e.intent('old_application',{
                'container_id':identity,'image_id':old.image}))
        e.stopped(value);phase='quiescent';verify(phase)
    if phase in ('quiescent','before_native'):
        if e.business_maintenance_required():business('pause',phase)
        current();job=job_factory(driver,e.transition)
        e.intent('database',{'name':job.name,'image_id':driver.image,
            'transition_hash':hashlib.sha256(e.transition.document()).hexdigest()})
        native=step('database')
        def start_native(identity):
            current();verify('before_native')
            if starting is not None:starting('database',identity)
            current()
        def created_native(identity):e.observe('database',identity);start_native(identity)
        if native['container_id'] is None:
            result=job.run(environments['migration'],on_created=created_native)
        else:
            result=job.start_existing(native['container_id'],environments['migration'],
                check_current=current,before_start=start_native)
        e.native_result(result['transition']);phase='after_native';verify(phase)
    if phase in ('after_native','before_start'):
        current()
        e.intent('new_application',{'name':target.name,'image_id':target.image,
            'release_digest':target.release.digest,'generation_id':e.transition.request_id,
            'environment_hash':q._mac(b'application-upgrade-environment-v1\0',{'environment':environments['runtime']})})
        app=step('new_application')
        def start_application(identity):
            current();verify('before_start')
            if starting is not None:starting('new_application',identity)
            current()
        def created_application(identity):e.observe('new_application',identity);start_application(identity)
        application=application_factory(target)
        if app['container_id'] is None:
            started=application.start_new(environments['runtime'],check_current=current,on_created=created_application)
        else:
            started=application.start_existing(environments['runtime'],app['container_id'],
                check_current=current,before_start=start_application)
        health=started['health']
        phase='after_start';verify(phase)
    if phase!='after_start':raise InstallConflict('原任务尚无可发布的明确阶段。')
    identity=step('new_application')['container_id']
    if health is None:health=target.health(container_id=identity)
    current()
    return health

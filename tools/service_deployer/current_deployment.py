"""One private current-resource entry point with distinct authenticated origins."""
from .application_versions import ApplicationVersion
from .restore_resume import RestoreResumeRequests


def retained_deployment_components(resumes,catalog,version,*,permit,extra_container_ids=()):
    if not isinstance(resumes,RestoreResumeRequests) or not isinstance(version,ApplicationVersion):
        raise ValueError('当前部署解析需要同一控制器和认证版本。')
    if version.restore_id is not None:
        from .current_restored_application import retained_restored_components
        return retained_restored_components(resumes,catalog,version,permit=permit)
    from .current_installed_application import retained_installed_components
    return retained_installed_components(resumes.restores.coordinator,catalog,version,permit=permit,
        extra_container_ids=extra_container_ids)


def current_deployment_components(resumes,catalog,version,*,permit,extra_container_ids=()):
    if not isinstance(resumes,RestoreResumeRequests) or not isinstance(version,ApplicationVersion):
        raise ValueError('当前部署解析需要同一控制器和认证版本。')
    if version.restore_id is not None:
        from .current_restored_application import current_restored_components
        return current_restored_components(resumes,catalog,version,permit=permit)
    from .current_installed_application import current_installed_components
    return current_installed_components(resumes.restores.coordinator,catalog,version,permit=permit,
        **({'extra_container_ids':extra_container_ids} if extra_container_ids else {}))


def installed_provenance(resumes,context,fingerprint,*,permit):
    from .current_installed_application import installed_application_provenance
    return installed_application_provenance(resumes.restores.coordinator,context.version,fingerprint,
        context.paths,permit=permit)

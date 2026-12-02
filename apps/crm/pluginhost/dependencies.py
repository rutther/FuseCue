"""Pure dependency preflight. Execution must recheck under a deployment lock."""
from __future__ import annotations

from dataclasses import dataclass

from packaging.specifiers import SpecifierSet
from packaging.version import Version

from .artifacts import VerifiedBundle


class DependencyError(ValueError):
    pass


@dataclass(frozen=True)
class InstallPlan:
    install_order: tuple[str, ...]
    target: tuple[VerifiedBundle, ...]


def plan_install(installed, candidates, *, host_api, retained_schemas=None):
    """Resolve the complete target graph, including installed reverse dependents.

    No dependency downloads or implicit cascading upgrades. Schema compatibility
    permits a rollback only when the selected code accepts retained data. The
    migration/health executor still owns proving that a transition is safe.
    """
    target = dict(installed)
    changed = set()
    seen = set()
    for release in candidates:
        if not isinstance(release, VerifiedBundle):
            raise DependencyError('只能规划已验签制品')
        pid = release.plugin_id
        if pid in seen:
            raise DependencyError(f'候选包含重复插件：{pid}')
        seen.add(pid)
        previous = installed.get(pid)
        if previous and previous.version == release.version:
            if previous.package_sha256 != release.package_sha256:
                raise DependencyError(f'同版本制品禁止替换：{pid}')
        else:
            changed.add(pid)
        target[pid] = release
    manifests = {}
    app_owners = {}
    for pid, release in target.items():
        if not isinstance(release, VerifiedBundle) or pid != release.plugin_id:
            raise DependencyError('已安装制品映射无效')
        manifest = manifests[pid] = release.manifest
        if not SpecifierSet(manifest['host_api']).contains(Version(host_api)):
            raise DependencyError(f'宿主版本不兼容：{pid}')
        schema = (retained_schemas or {}).get(pid)
        if schema is not None and schema not in manifest['compatible_data_schemas']:
            raise DependencyError(f'代码不兼容保留的数据schema：{pid}')
        for app in manifest['django_apps']:
            root = app.split('.')[0]
            owner = app_owners.setdefault(root, pid)
            if owner != pid:
                raise DependencyError(f'插件应用命名空间冲突：{owner} / {pid}')
    for pid, manifest in manifests.items():
        for dependency, constraint in manifest['requires'].items():
            required = target.get(dependency)
            if required is None:
                raise DependencyError(f'{pid}缺少依赖：{dependency}')
            if not SpecifierSet(constraint).contains(Version(required.version)):
                raise DependencyError(f'{pid}依赖版本冲突：{dependency}')
    order = []
    visiting = set()
    visited = set()

    def visit(pid):
        if pid in visiting:
            raise DependencyError(f'插件依赖存在环：{pid}')
        if pid in visited:
            return
        visiting.add(pid)
        for dependency in sorted(manifests[pid]['requires']):
            visit(dependency)
        visiting.remove(pid)
        visited.add(pid)
        order.append(pid)

    for pid in sorted(target):
        visit(pid)
    return InstallPlan(tuple(pid for pid in order if pid in changed), tuple(target[pid] for pid in order))


def check_site_activation(installed, active, plugin_id, *, enable):
    if plugin_id not in installed:
        raise DependencyError('插件尚未安装')
    if enable:
        missing = sorted(set(installed[plugin_id].manifest['requires']) - set(active))
        if missing:
            raise DependencyError('当前站点尚未启用依赖：' + ', '.join(missing))
    else:
        dependents = sorted(pid for pid in active if pid != plugin_id and pid in installed
                            and plugin_id in installed[pid].manifest['requires'])
        if dependents:
            raise DependencyError('当前站点仍有启用中的依赖者：' + ', '.join(dependents))


def check_removal(installed, plugin_id, *, active_sites):
    if plugin_id not in installed:
        raise DependencyError('插件尚未安装')
    dependents = sorted(pid for pid, release in installed.items() if pid != plugin_id
                        and plugin_id in release.manifest['requires'])
    if dependents:
        raise DependencyError('仍有已安装的依赖者：' + ', '.join(dependents))
    if any(plugin_id in active for active in active_sites.values()):
        raise DependencyError('插件仍在站点启用，请先停用')

"""Small explicit HTTP boundary. Session endpoints retain Django CSRF checks.

No user-ID header or health token grants API access. OAuth/connector credentials
are a separate integration and are not simulated by these local-session routes.
"""
from functools import wraps
import json
import re
from django.core.exceptions import PermissionDenied, ValidationError, RequestDataTooBig
from django.http import Http404, JsonResponse, HttpResponseBase
from django.views.csrf import csrf_failure as django_csrf_failure
from django.views.decorators.cache import never_cache
from identity.access import context_for
from siteos_conversations import api
from serviceauth.context import context_for_token
from .media import MediaCapacityError, MediaIntegrityError, MediaStorageError


class InvalidRequest(ValueError):
    pass


class ServiceNotReady(RuntimeError):
    pass


def error(code, detail, status, **extra):
    return JsonResponse({'error': {'code': code, 'detail': detail, **extra}}, status=status)


def endpoint(*methods, workspace=True, created=False, scope=None, allow_machine=False):
    def decorate(view):
        @never_cache
        @wraps(view)
        def wrapped(request, site_id=None, **kwargs):
            oauth = getattr(request, 'service_oauth', None)
            is_machine = oauth is not None and oauth.access_token.application.kind == 'machine'
            if is_machine and not allow_machine:
                return error('person_required', '此操作需要人员委托，机器连接不能代替人员。', 403)
            if not is_machine and (not request.user.is_authenticated or not request.user.is_active or not request.user.is_staff):
                return error('authentication_required', '请先登录此会话服务。', 401)
            if request.method not in methods:
                response = error('method_not_allowed', '此接口不支持该请求方式。', 405)
                response['Allow'] = ', '.join(methods)
                return response
            context = None
            try:
                if workspace:
                    oauth = getattr(request, 'service_oauth', None)
                    if oauth is not None:
                        required = scope or 'conversations.read'
                        if required not in oauth.scopes:
                            raise PermissionDenied('此接口不在令牌权限范围。')
                        context = context_for_token(oauth.access_token, site_id, allow_machine=allow_machine)
                    else:
                        context = context_for(request.user, site_id)
                    result = view(request, context=context, **kwargs)
                    return result if isinstance(result, HttpResponseBase) else JsonResponse(result,
                        status=201 if created and request.method == 'POST' else 200)
                oauth = getattr(request, 'service_oauth', None)
                if oauth is not None and (scope or 'workspaces.read') not in oauth.scopes:
                    raise PermissionDenied('此接口不在令牌权限范围。')
                return JsonResponse(view(request, **kwargs))
            except PermissionDenied as exception:
                from .business_admission import MaintenanceUnavailable,unavailable
                if isinstance(exception,MaintenanceUnavailable):return unavailable()
                return error('permission_denied', '当前账号无权访问或操作此范围。', 403)
            except ServiceNotReady:
                return error('service_not_ready', '服务安装身份尚未就绪，请核对部署状态。', 503)
            except Http404:
                return error('not_found', '记录不存在或不在当前授权范围。', 404)
            except MediaCapacityError:
                return error('media_capacity_exceeded', '附件容量不足，请联系管理员处理存储；已有数据已保留。', 507)
            except MediaIntegrityError:
                return error('media_integrity_failed', '附件大小、摘要或任务状态不匹配，请核对原上传任务。', 409)
            except MediaStorageError:
                return error('media_storage_unavailable', '附件存储不可用，原数据及容量预留已保留。', 503)
            except api.CommandConflict:
                current = None
                if context is not None and kwargs.get('conversation_id'):
                    try:
                        current = api.visible_conversations(context).filter(pk=kwargs['conversation_id']).values_list('revision', flat=True).first()
                    except PermissionDenied:
                        return error('permission_denied', '当前授权已改变。', 403)
                return error('version_conflict', '记录已更新或操作标识重复，请读取当前状态后核对。', 409,
                             current_revision=current)
            except (InvalidRequest, ValidationError, RequestDataTooBig, UnicodeError):
                return error('invalid_request', '请求内容、版本、分页或操作标识无效，请核对接口说明。', 400)
        return wrapped
    return decorate


def integer(value, *, minimum=1, maximum=2**63 - 1):
    if not isinstance(value, str) or not re.fullmatch('[0-9]{1,19}', value):
        raise InvalidRequest
    number = int(value)
    if not minimum <= number <= maximum:
        raise InvalidRequest
    return number


def body(request, fields):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise InvalidRequest
            result[key] = value
        return result
    if request.content_type != 'application/json' or len(request.body) > 100000:
        raise InvalidRequest
    try:
        payload = json.loads(request.body, object_pairs_hook=unique,
                             parse_constant=lambda _: (_ for _ in ()).throw(InvalidRequest()))
    except (ValueError, RecursionError):
        raise InvalidRequest from None
    if not isinstance(payload, dict) or set(payload) != set(fields):
        raise InvalidRequest
    return payload


def command_key(request):
    key = request.headers.get('Idempotency-Key', '')
    if not re.fullmatch('[A-Za-z0-9_.:-]{1,100}', key):
        raise InvalidRequest
    return key


def csrf_failure(request, reason='', template_name='403_csrf.html'):
    if request.path.startswith('/api/v1/'):
        response = error('csrf_failed', '页面授权已过期或缺少CSRF校验，请重新打开页面后重试。', 403)
        response['Cache-Control'] = 'no-store'
        return response
    return django_csrf_failure(request, reason=reason, template_name=template_name)

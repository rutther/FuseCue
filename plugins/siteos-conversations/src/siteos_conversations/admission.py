"""Optional host-owned execution guard; no concrete host/service dependency."""
from functools import wraps
from django.conf import settings
from django.utils.module_loading import import_string


def admitted(kind):
    if kind not in ('write','receive','send'):raise ValueError('Unknown conversation operation kind')
    def decorate(function):
        @wraps(function)
        def guarded(*args,**kwargs):
            handler=getattr(settings,'CONVERSATIONS_COMMAND_GUARD',None)
            if handler is None:return function(*args,**kwargs)
            with import_string(handler)(kind):return function(*args,**kwargs)
        return guarded
    return decorate

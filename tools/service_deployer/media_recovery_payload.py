"""Fixed private one-off DB worker, also usable against the original app image.

The signed Root tools supply this file and the canonical service/media_recovery
module as read-only files. There is no HTTP entry point, SQL input, command input,
credential file, or caller-selected module path. A completed result is fsynced
privately before exit; a lost Docker attach reply does not lose that result.
"""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import stat
import sys
import uuid

LIMIT=16*1024*1024


def encoded(value):
    return json.dumps(value,sort_keys=True,separators=(',',':'),allow_nan=False).encode()


def request_digest(request):
    validate(request)
    return hashlib.sha256(encoded(request)).hexdigest()


def validate(request):
    common={'format','action','operation','instance_id','installation_id'}
    if (not isinstance(request,dict) or request.get('action') not in ('begin','apply','finish')
            or set(request)!=common|({'items'} if request.get('action')=='apply' else set())
            or type(request.get('format')) is not int or request['format']!=1
            or not isinstance(request.get('instance_id'),str)
            or re.fullmatch('[A-Za-z0-9._-]{1,100}',request['instance_id']) is None):
        raise ValueError('invalid_fixed_media_request')
    for key in ('operation','installation_id'):
        try:
            if not isinstance(request[key],str) or str(uuid.UUID(request[key]))!=request[key]:raise ValueError()
        except (ValueError,TypeError,AttributeError):raise ValueError('invalid_fixed_media_request') from None
    if request['action']=='apply':
        items=request['items']
        if not isinstance(items,list) or len(items)>10000:raise ValueError('invalid_fixed_media_request')
        identities=[]
        for item in items:
            if (not isinstance(item,dict) or set(item)!={'contract','outcome'}
                    or not isinstance(item['contract'],dict) or not isinstance(item['outcome'],dict)
                    or not isinstance(item['contract'].get('upload_id'),str)):
                raise ValueError('invalid_fixed_media_request')
            identities.append(item['contract']['upload_id'])
        if len(set(identities))!=len(identities):raise ValueError('duplicate_original_upload')
    if len(encoded(request))>LIMIT:raise ValueError('oversized_fixed_media_request')


def execute(request,recovery):
    validate(request)
    binding={key:request[key] for key in ('instance_id','installation_id')}
    operation=request['operation']
    if request['action']=='begin':return recovery.begin(operation,**binding)
    if request['action']=='finish':return recovery.finish(operation,**binding)
    from django.db import transaction
    with transaction.atomic():
        return [recovery.apply(operation,item['contract'],item['outcome'],**binding) for item in request['items']]


def _pairs(values):
    result={}
    for key,value in values:
        if key in result:raise ValueError('duplicate_private_field')
        result[key]=value
    return result


def read_json(path,*,mode=None):
    fd=os.open(path,os.O_RDONLY|getattr(os,'O_NOFOLLOW',0))
    with os.fdopen(fd,'rb') as stream:
        row=os.fstat(stream.fileno())
        if (not stat.S_ISREG(row.st_mode) or row.st_nlink!=1 or row.st_size>LIMIT
                or mode is not None and os.name=='posix' and stat.S_IMODE(row.st_mode)!=mode):
            raise ValueError('invalid_private_receipt_file')
        raw=stream.read(LIMIT+1)
    if len(raw)>LIMIT:raise ValueError('oversized_private_receipt_file')
    return json.loads(raw,object_pairs_hook=_pairs,parse_constant=lambda _:(_ for _ in ()).throw(ValueError('nonfinite_private_field')))


def receipt(request,path):
    value=read_json(path,mode=0o400)
    if (not isinstance(value,dict) or set(value)!={'format','request_digest','operation','action','result'}
            or type(value.get('format')) is not int or value['format']!=1
            or value['request_digest']!=request_digest(request)
            or value['operation']!=request['operation'] or value['action']!=request['action']):
        raise ValueError('original_private_receipt_changed')
    return value


def perform(request,path,recovery):
    digest=request_digest(request);path=Path(path)
    try:return receipt(request,path)
    except FileNotFoundError:pass
    result=execute(request,recovery)
    value={'format':1,'request_digest':digest,'operation':request['operation'],'action':request['action'],'result':result}
    body=encoded(value)
    if len(body)>LIMIT:raise ValueError('oversized_private_receipt')
    temporary=path.with_name('.result-'+uuid.uuid4().hex+'.pending')
    fd=os.open(temporary,os.O_WRONLY|os.O_CREAT|os.O_EXCL|getattr(os,'O_NOFOLLOW',0),0o600)
    try:
        with os.fdopen(fd,'wb') as stream:
            stream.write(body);stream.flush();os.fsync(stream.fileno())
            if os.name=='posix':os.fchmod(stream.fileno(),0o400)
        try:os.link(temporary,path,follow_symlinks=False)
        except FileExistsError:
            if receipt(request,path)!=value:raise ValueError('original_private_receipt_changed') from None
        temporary.unlink()
        if os.name!='posix':path.chmod(0o400)
        if os.name=='posix':
            directory=os.open(path.parent,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
            try:os.fsync(directory)
            finally:os.close(directory)
    finally:
        if temporary.exists():temporary.unlink()
    return receipt(request,path)


def main():
    if len(sys.argv)!=1:raise ValueError('fixed_worker_has_no_arguments')
    os.umask(0o077)
    import django
    django.setup()
    spec=importlib.util.spec_from_file_location('service.media_recovery','/run/siteos-recovery/database.py')
    recovery=importlib.util.module_from_spec(spec);sys.modules[spec.name]=recovery;spec.loader.exec_module(recovery)
    request=read_json('/run/siteos-recovery/request.json',mode=0o400)
    try:perform(request,Path('/run/siteos-recovery/result/result.json'),recovery)
    finally:
        from django.db import connections
        connections.close_all()


if __name__=='__main__':
    try:main()
    except Exception:
        # No traceback, request, database URI, filesystem path, or secret output.
        sys.stderr.write('fixed_media_recovery_failed\n');raise SystemExit(70)

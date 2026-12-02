"""Verify a signed plugin distribution without extracting or importing it.

Trust roots come from deployment administration, never from the uploaded bundle.
This module intentionally has no Django setup, database, or execution dependency.
"""
from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass
import hashlib
import io
import json
from pathlib import PurePosixPath
import re
import stat
import struct
import sys
import zipfile
import zlib

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import InvalidVersion, Version

SIGNATURE_DOMAIN=b'SiteOS.Plugin.Manifest.v1\x00'
IDENTIFIER=re.compile(r'[a-z][a-z0-9]*(?:[-.][a-z0-9]+)*\Z')
SHA256=re.compile(r'[0-9a-f]{64}\Z')
KEY_ID=re.compile(r'[A-Za-z0-9_-]{1,80}\Z')
REQUIRED_FIELDS=frozenset({'schema_version','id','name','version','host_api','requires','django_apps',
                           'wheel_files','capabilities','permissions','navigation','data_schema',
                           'compatible_data_schemas','files'})
RESERVED_IMPORTS=frozenset({'django','console','leads','marketing','sitecore','siteos_admin','pluginhost',
                            'cryptography','packaging'})|sys.stdlib_module_names
WINDOWS_DEVICES=frozenset({'CON','PRN','AUX','NUL',*(f'COM{i}'for i in range(1,10)),*(f'LPT{i}'for i in range(1,10))})


class BundleError(ValueError):
    """Safe bounded validation message, contains no secret or arbitrary traceback."""


@dataclass(frozen=True)
class ArchiveLimits:
    max_archive_bytes:int=64*1024*1024
    max_expanded_bytes:int=256*1024*1024
    max_file_bytes:int=64*1024*1024
    max_files:int=512
    max_manifest_bytes:int=128*1024
    max_signature_bytes:int=8192
    max_compression_ratio:int=1024


@dataclass(frozen=True)
class TrustRoot:
    public_key:bytes
    revoked:bool=False
    allowed_plugin_ids:tuple[str,...]|None=None


@dataclass(frozen=True)
class VerifiedBundle:
    plugin_id:str
    version:str
    publisher_key_id:str
    package_sha256:str
    manifest_json:bytes
    _payload:tuple[tuple[str,bytes],...]

    @property
    def manifest(self):
        # Callers cannot mutate metadata subsequently passed to the installer.
        return json.loads(self.manifest_json)

    def file_bytes(self,name):
        for key,body in self._payload:
            if key==name:return body
        raise KeyError(name)

    @property
    def file_names(self):
        return tuple(name for name,_ in self._payload)


def canonical_json(value):
    try:return json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False).encode('utf-8')
    except (TypeError,ValueError,UnicodeError)as error:raise BundleError('清单不能规范化为有效UTF-8 JSON')from error


def _unique_object(pairs):
    result={}
    for key,value in pairs:
        if key in result:raise BundleError('JSON中存在重复键')
        result[key]=value
    return result


def _object(body,label):
    try:
        value=json.loads(body.decode('utf-8'),object_pairs_hook=_unique_object,
                         parse_constant=lambda value:(_ for _ in ()).throw(BundleError('JSON不允许NaN或Infinity')))
    except (ValueError,UnicodeError,RecursionError)as error:
        raise BundleError(f'{label}必须是有效且无重复键的UTF-8 JSON')from error
    if not isinstance(value,dict):raise BundleError(f'{label}必须是JSON对象')
    return value


def _path(name):
    if not isinstance(name,str)or not 1<=len(name)<=240 or not re.fullmatch(r'[A-Za-z0-9_./-]+',name):raise BundleError('包内文件路径无效')
    path=PurePosixPath(name)
    if path.is_absolute()or str(path)!=name or any(p in ('..','.')for p in path.parts):raise BundleError('包内存在越界或非规范路径')
    if any(part.split('.')[0].upper()in WINDOWS_DEVICES for part in path.parts):raise BundleError('包内包含保留设备名称')
    return name


def _inspect_eocd(data,limits):
    # Bound the declared directory count before ZipFile allocates ZipInfo objects.
    # The supported format has no SFX prefix, split volumes, ZIP64, or trailing data.
    position=data.rfind(b'PK\x05\x06',max(0,len(data)-65557))
    if position<0 or len(data)<position+22:raise BundleError('不是受支持的插件ZIP文件')
    _,disk,central_disk,disk_count,total_count,central_size,central_offset,comment=struct.unpack_from('<4s4H2LH',data,position)
    if disk or central_disk or disk_count!=total_count or total_count==65535 or central_size==0xffffffff or central_offset==0xffffffff:
        raise BundleError('不支持分卷或ZIP64插件包')
    if position+22+comment!=len(data)or central_offset+central_size!=position:raise BundleError('插件归档边界不一致')
    if not 3<=total_count<=limits.max_files:raise BundleError('插件包文件数量超出限制')


def _inspect_entries(archive, limits):
    """Shared regular-file boundary for the outer bundle and nested wheels."""
    infos = archive.infolist()
    if not 3 <= len(infos) <= limits.max_files:
        raise BundleError('归档文件数超出限制')
    seen = set()
    total = 0
    for info in infos:
        name = _path(info.filename)
        if name.casefold() in seen:
            raise BundleError('包内路径重复或大小写冲突')
        seen.add(name.casefold())
        mode = stat.S_IFMT(info.external_attr >> 16)
        if info.is_dir() or mode not in (0, stat.S_IFREG) or info.flag_bits & 1:
            raise BundleError('不允许目录、链接、特殊文件或加密条目')
        if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
            raise BundleError('不支持的压缩格式')
        total += info.file_size
        if (info.file_size > limits.max_file_bytes or total > limits.max_expanded_bytes
                or info.file_size > max(1, info.compress_size) * limits.max_compression_ratio):
            raise BundleError('归档展开大小或压缩比超出限制')
    for name in seen:
        if any('/'.join(name.split('/')[:index]) in seen for index in range(1, len(name.split('/')))):
            raise BundleError('归档中同一路径不能同时作为文件和父目录')
    return {info.filename: info for info in infos}


def _string(value,label,maximum=200):
    if not isinstance(value,str)or not value.strip()or len(value)>maximum or any(ord(c)<32 for c in value):raise BundleError(f'{label}无效')
    return value


def _identifier(value):
    if not isinstance(value,str)or len(value)>100 or not IDENTIFIER.fullmatch(value):raise BundleError('插件标识无效')
    return value


def _list(value,label,maximum=128,allow_empty=True):
    if not isinstance(value,list)or len(value)>maximum or(not allow_empty and not value):raise BundleError(f'{label}必须是有效列表')
    return value


def _string_list(value,label,maximum=128,allow_empty=True):
    items=_list(value,label,maximum,allow_empty)
    if any(not isinstance(item,str)or not item or len(item)>200 for item in items)or len(set(items))!=len(items):raise BundleError(f'{label}包含无效或重复值')
    return items


def _specifier(value,label):
    _string(value,label,300)
    try:return SpecifierSet(value)
    except InvalidSpecifier as error:raise BundleError(f'{label}不是有效的PEP440版本约束')from error


def _validate_manifest(manifest,host_api):
    if set(manifest)!=REQUIRED_FIELDS:raise BundleError('清单字段缺失或存在当前版本不支持的字段')
    if type(manifest['schema_version'])is not int or manifest['schema_version']!=1:raise BundleError('不支持的清单schema_version')
    pid=_identifier(manifest['id']);_string(manifest['name'],'插件名称',120)
    try:
        version=Version(_string(manifest['version'],'插件版本',100))
        host=Version(host_api)
    except InvalidVersion as error:raise BundleError('插件或宿主版本无效')from error
    if str(version)!=manifest['version']:raise BundleError('插件版本必须使用规范PEP440表示')
    if not _specifier(manifest['host_api'],'宿主API约束').contains(host):raise BundleError('宿主API版本不兼容')
    requires=manifest['requires']
    if not isinstance(requires,dict)or len(requires)>64:raise BundleError('依赖必须是版本约束映射')
    for dependency,rule in requires.items():
        _identifier(dependency);_specifier(rule,'依赖版本')
        if dependency==pid:raise BundleError('插件不能依赖自身')
    for module in _string_list(manifest['django_apps'],'Django应用',32,False):
        if not re.fullmatch(r'(?:[A-Za-z_]\w*\.)+[A-Za-z_]\w*',module)or module.split('.')[0]in RESERVED_IMPORTS:raise BundleError('插件不能声明宿主、标准库或无效应用入口')
    for key in ('capabilities','permissions'):
        for item in _string_list(manifest[key],key):
            if not re.fullmatch(r'[a-z][a-z0-9_.:-]{0,150}',item):raise BundleError(f'{key}标识无效')
    navigation=_list(manifest['navigation'],'导航',64)
    seen=set()
    for item in navigation:
        if not isinstance(item,dict)or set(item)!={'key','label','route','icon'}:raise BundleError('导航声明字段无效')
        key=_identifier(item['key']);_string(item['label'],'导航文字',80)
        if key in seen:raise BundleError('导航键重复')
        seen.add(key)
        if not isinstance(item['route'],str)or not re.fullmatch(r'[A-Za-z_][\w.-]*(?::[A-Za-z_][\w.-]*)+',item['route']):raise BundleError('导航必须使用带命名空间的Django路由名')
        if not isinstance(item['icon'],str)or not re.fullmatch(r'[a-z][a-z0-9-]{0,40}',item['icon']):raise BundleError('导航图标无效')
    schema=manifest['data_schema'];compatible=_list(manifest['compatible_data_schemas'],'兼容数据schema',100,False)
    if type(schema)is not int or not 1<=schema<=65535:raise BundleError('数据schema必须是正整数')
    if any(type(value)is not int or not 1<=value<=65535 for value in compatible)or len(set(compatible))!=len(compatible)or schema not in compatible:raise BundleError('兼容数据schema无效')
    files=manifest['files']
    if not isinstance(files,dict)or not files:raise BundleError('文件清单必须是非空映射')
    for name,digest in files.items():
        _path(name)
        if not name.startswith(('wheels/','assets/','migrations/','docs/'))or not isinstance(digest,str)or not SHA256.fullmatch(digest):raise BundleError('文件必须位于声明的载荷目录并带有效SHA256')
    for name in _string_list(manifest['wheel_files'],'wheel文件',32,False):
        _path(name)
        if not name.startswith('wheels/')or not name.endswith('.whl')or name not in files:raise BundleError('wheel必须存在于签名文件清单中')
    return pid,str(version)


def verify_bundle(data,trust_roots,*,host_api,limits=None):
    limits=limits or ArchiveLimits()
    if not isinstance(data,bytes)or not data or len(data)>limits.max_archive_bytes:raise BundleError('插件包大小超出限制')
    _inspect_eocd(data,limits)
    try:
        with zipfile.ZipFile(io.BytesIO(data))as archive:
            mapping=_inspect_entries(archive,limits)
            if not {'manifest.json','signature.json'}<=mapping.keys():raise BundleError('缺少清单或发布签名')
            if mapping['manifest.json'].file_size>limits.max_manifest_bytes or mapping['signature.json'].file_size>limits.max_signature_bytes:raise BundleError('清单或签名过大')
            manifest_bytes=archive.read('manifest.json');manifest=_object(manifest_bytes,'插件清单')
            if canonical_json(manifest)!=manifest_bytes:raise BundleError('插件清单必须使用规范JSON编码')
            pid,version=_validate_manifest(manifest,host_api)
            signature=_object(archive.read('signature.json'),'发布签名')
            if set(signature)!={'algorithm','key_id','signature'}or signature.get('algorithm')!='Ed25519':raise BundleError('不支持的发布签名格式')
            key_id=signature['key_id']
            if not isinstance(key_id,str)or not KEY_ID.fullmatch(key_id):raise BundleError('发布者密钥标识无效')
            root=trust_roots.get(key_id)
            if not isinstance(root,TrustRoot)or root.revoked:raise BundleError('发布者未知或密钥已撤销')
            if root.allowed_plugin_ids is not None and pid not in root.allowed_plugin_ids:raise BundleError('发布者未获准签署该插件')
            try:
                signed=base64.b64decode(signature['signature'],validate=True)
                if len(signed)!=64:raise ValueError('length')
                Ed25519PublicKey.from_public_bytes(root.public_key).verify(signed,SIGNATURE_DOMAIN+manifest_bytes)
            except (ValueError,TypeError,binascii.Error,InvalidSignature)as error:raise BundleError('发布签名验证失败')from error
            files=manifest['files']
            if set(mapping)!=set(files)|{'manifest.json','signature.json'}:raise BundleError('归档文件与签名清单不一致')
            payload=[]
            for name,digest in sorted(files.items()):
                body=archive.read(name)
                if hashlib.sha256(body).hexdigest()!=digest:raise BundleError('插件文件摘要不匹配')
                payload.append((name,body))
            return VerifiedBundle(pid,version,key_id,hashlib.sha256(data).hexdigest(),manifest_bytes,tuple(payload))
    except BundleError:raise
    except (zipfile.BadZipFile,zlib.error,UnicodeError,ValueError,KeyError,NotImplementedError)as error:
        raise BundleError('插件归档损坏或结构无效')from error

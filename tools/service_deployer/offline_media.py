"""Host-only media descriptor evidence; not a replacement for maintenance admission.

The deployment operator must first fence new uploads and stop the exact managed
runtime. Keep the approved directory descriptor open throughout reconciliation.
This module never stops a process, removes a file, changes quota or assumes that
an elapsed timeout proves a writer dead. Other PID namespaces are not supported.
"""
import os
import hashlib
from pathlib import Path
import re
import stat
import sys
import uuid


class OfflineMediaBlocked(RuntimeError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def _host_view():
    try:
        if (sys.platform != 'linux' or os.geteuid() != 0
                or Path('/.dockerenv').exists() or Path('/run/.containerenv').exists()
                or Path('/proc/1/comm').read_text().strip() != 'systemd'
                or os.readlink('/proc/self/ns/pid') != os.readlink('/proc/1/ns/pid')):
            raise OfflineMediaBlocked('host_root_required')
        first, current = os.stat('/proc/1/root'), os.stat('/')
        if (first.st_dev, first.st_ino) != (current.st_dev, current.st_ino):
            raise OfflineMediaBlocked('host_root_required')
        return Path('/proc/sys/kernel/random/boot_id').read_text().strip()
    except OSError:
        raise OfflineMediaBlocked('host_view_unavailable') from None


def _process_start(pid):
    raw=Path('/proc',str(pid),'stat').read_text()
    prefix,separator,tail=raw.rpartition(') ')
    fields=tail.split()
    if (not separator or prefix.split(' ',1)[0]!=str(pid) or len(fields)<20
            or not fields[19].isdecimal() or int(fields[19])<1):
        raise OfflineMediaBlocked('owner_process_identity_unavailable')
    return fields[19],fields[0]


def process_identity(pid):
    """Bind an observed process to this host boot and its kernel start ticks."""
    if type(pid) is not int or pid<=1:raise OfflineMediaBlocked('invalid_owner_identity')
    boot=_host_view()
    try:start,state=_process_start(pid)
    except OSError:raise OfflineMediaBlocked('owner_process_identity_unavailable') from None
    if state in ('Z','X') or _host_view()!=boot:raise OfflineMediaBlocked('owner_process_not_live')
    return {'boot_id':boot,'pid':pid,'start_ticks':start}


def owner_is_dead(owner):
    """No timeout-based takeover. Missing/reused identity or OS exit is evidence."""
    if (not isinstance(owner,dict) or set(owner)!={'boot_id','pid','start_ticks'}
            or type(owner['pid']) is not int or owner['pid']<=1
            or not isinstance(owner['start_ticks'],str) or not owner['start_ticks'].isdecimal()
            or int(owner['start_ticks'])<1):raise OfflineMediaBlocked('invalid_owner_identity')
    try:
        if str(uuid.UUID(owner['boot_id']))!=owner['boot_id']:raise ValueError()
    except (ValueError,TypeError,AttributeError):raise OfflineMediaBlocked('invalid_owner_identity') from None
    boot=_host_view()
    if owner['boot_id']!=boot:return True
    try:start,state=_process_start(owner['pid'])
    except FileNotFoundError:
        if Path('/proc',str(owner['pid'])).exists():raise OfflineMediaBlocked('owner_process_inventory_changed') from None
        return True
    except OSError:raise OfflineMediaBlocked('owner_process_identity_unavailable') from None
    if _host_view()!=boot:raise OfflineMediaBlocked('host_boot_changed')
    return start!=owner['start_ticks'] or state in ('Z','X')


class OfflineMediaVolume:
    def __init__(self, root, *, device, inode):
        if type(device) is not int or type(inode) is not int or device < 0 or inode < 1:
            raise OfflineMediaBlocked('invalid_volume_identity')
        self.root, self.device, self.inode = Path(root), device, inode
        self.fd = None
        self.boot_id = None
        self.directory_attributes = None

    def __enter__(self):
        self.boot_id = _host_view()
        try:
            if not self.root.is_absolute() or self.root.resolve(strict=True) != self.root:
                raise OfflineMediaBlocked('media_volume_changed')
            self.fd = os.open(self.root, os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW|os.O_CLOEXEC)
            row = os.fstat(self.fd)
            self.directory_attributes = (row.st_uid, row.st_gid, stat.S_IMODE(row.st_mode))
            self._identity()
            return self
        except BaseException:
            self.__exit__(None, None, None)
            raise

    def __exit__(self, *_):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def _identity(self):
        if self.fd is None:
            raise OfflineMediaBlocked('closed_media_proof')
        try:
            row, named = os.fstat(self.fd), self.root.lstat()
            if (not stat.S_ISDIR(row.st_mode) or not stat.S_ISDIR(named.st_mode)
                    or (row.st_dev, row.st_ino) != (self.device, self.inode)
                    or (named.st_dev, named.st_ino) != (self.device, self.inode)
                    or stat.S_IMODE(row.st_mode) & 0o077
                    or (row.st_uid, row.st_gid, stat.S_IMODE(row.st_mode)) != self.directory_attributes):
                raise OfflineMediaBlocked('media_volume_changed')
        except OSError:
            raise OfflineMediaBlocked('media_volume_changed') from None

    def _tree(self):
        result = {}
        try:
            with os.scandir(self.fd) as entries:
                for entry in entries:
                    row = entry.stat(follow_symlinks=False)
                    if not stat.S_ISREG(row.st_mode):
                        raise OfflineMediaBlocked('unsupported_media_entry')
                    result[entry.name] = (row.st_dev, row.st_ino, row.st_size, row.st_nlink,
                        row.st_uid, row.st_gid, row.st_mode, row.st_mtime_ns, row.st_ctime_ns)
                    if len(result) > 100000:
                        raise OfflineMediaBlocked('media_inventory_limit')
        except OSError:
            raise OfflineMediaBlocked('media_inventory_changed') from None
        return result

    def assert_quiescent(self):
        self._identity()
        if _host_view() != self.boot_id:
            raise OfflineMediaBlocked('host_boot_changed')
        initial = self._tree()
        identities = {(self.device, self.inode)} | {(row[0], row[1]) for row in initial.values()}
        try:
            processes = [path for path in Path('/proc').iterdir() if path.name.isdecimal()]
        except OSError:
            raise OfflineMediaBlocked('process_inventory_unavailable') from None
        if len(processes) > 4096:
            raise OfflineMediaBlocked('process_inventory_limit')
        checked = 0
        for process in processes:
            try:
                with os.scandir(process/'fd') as entries:
                    descriptors = [entry.name for entry in entries]
                if len(descriptors) > 65536:
                    raise OfflineMediaBlocked('descriptor_inventory_limit')
                for descriptor in descriptors:
                    # Exempt exactly this observer's directory descriptor, not
                    # the entire process or any unknown reader/writer handle.
                    if process.name == str(os.getpid()) and descriptor == str(self.fd):
                        continue
                    try: row = os.stat(process/'fd'/descriptor)
                    except FileNotFoundError: continue  # A closed FD cannot write.
                    if (row.st_dev, row.st_ino) in identities:
                        raise OfflineMediaBlocked('active_media_descriptor')
                # A shared writable mapping can outlive its original FD.
                with (process/'maps').open('rb') as stream:
                    maps = stream.read(4*1024*1024+1)
                if len(maps) > 4*1024*1024:
                    raise OfflineMediaBlocked('mapping_inventory_limit')
                for line in maps.splitlines():
                    fields = line.split(None, 5)
                    if len(fields) < 5 or fields[4] == b'0': continue
                    major, minor = fields[3].split(b':', 1)
                    identity = (os.makedev(int(major, 16), int(minor, 16)), int(fields[4]))
                    if identity in identities:
                        raise OfflineMediaBlocked('active_media_mapping')
                checked += 1
            except FileNotFoundError:
                if process.exists():
                    raise OfflineMediaBlocked('process_inventory_changed') from None
            except (OSError, ValueError):
                raise OfflineMediaBlocked('process_inspection_unavailable') from None
        self._identity()
        if self._tree() != initial:
            raise OfflineMediaBlocked('media_inventory_changed')
        return {'boot_id': self.boot_id, 'device': self.device, 'inode': self.inode,
                'files': len(initial), 'checked_processes': checked}

    def reconcile_manifest(self, manifest, *, uid, gid):
        """Reject unknown names across the whole volume before any promotion.

        The manifest is the private DB worker's result, bound by Root's journal.
        Ready/retired/reserved uploads are inventoried but never rewritten here.
        Only the exact interrupted originals may change their part/blob links.
        """
        fields={'upload_id','workspace_id','actor_id','fingerprint','attachment_id','message_id','size_bytes','sha256'}
        if (not isinstance(manifest,dict) or set(manifest)!={'operation','instance_id','installation_id','volume','uploads','inventory'}
                or manifest.get('volume')!={'root_path':'/var/lib/conversations/media','device':self.device,'inode':str(self.inode)}
                or not isinstance(manifest.get('uploads'),list) or len(manifest['uploads'])>10000
                or not isinstance(manifest.get('inventory'),list) or len(manifest['inventory'])>100000):
            raise OfflineMediaBlocked('invalid_original_media_manifest')
        originals={};allowed=set()
        for row in manifest['inventory']:
            if (not isinstance(row,dict) or set(row)!=fields|{'state','attachment_status','storage_ref','retired'}
                    or row['state'] not in ('reserved','writing','failed','ready') or type(row['retired']) is not bool):
                raise OfflineMediaBlocked('invalid_original_media_manifest')
            try:
                identity=uuid.UUID(row['upload_id'])
                if str(identity)!=row['upload_id'] or row['upload_id'] in originals:raise ValueError()
            except (ValueError,TypeError,AttributeError):raise OfflineMediaBlocked('invalid_original_media_manifest') from None
            originals[row['upload_id']]=row
            if row['state'] in ('writing','failed'):
                if row['retired'] or row['attachment_status']!='pending' or row['storage_ref']:
                    raise OfflineMediaBlocked('original_attachment_scope_changed')
                allowed|={identity.hex+'.part',identity.hex+'.blob'}
            elif row['state']=='ready':
                # A retired original can still own retained bytes; preserving
                # its known name is not authority to republish its reference.
                if row['storage_ref'] not in ('',identity.hex+'.blob'):
                    raise OfflineMediaBlocked('original_attachment_reference_changed')
                allowed.add(identity.hex+'.blob')
        expected={key:{field:row[field] for field in fields} for key,row in originals.items() if row['state'] in ('writing','failed')}
        supplied={}
        for contract in manifest['uploads']:
            if (not isinstance(contract,dict) or set(contract)!=fields
                    or not isinstance(contract.get('upload_id'),str) or contract['upload_id'] in supplied):
                raise OfflineMediaBlocked('invalid_original_media_manifest')
            supplied[contract['upload_id']]=contract
        if supplied!=expected:raise OfflineMediaBlocked('original_upload_manifest_changed')
        self.assert_quiescent()
        if set(self._tree())-allowed:raise OfflineMediaBlocked('unowned_media_inventory')
        return [{'contract':contract,'outcome':self.reconcile_upload(contract['upload_id'],size=contract['size_bytes'],
            sha256=contract['sha256'],uid=uid,gid=gid)} for contract in manifest['uploads']]

    def reconcile_upload(self, upload_id, *, size, sha256, uid, gid):
        """Reconcile one original upload after the caller's durable DB fence.

        This is the filesystem half only. The caller must bind the original
        upload, attachment, reservation and maintenance operation in its DB
        transaction. An incomplete file is retained and never releases quota.
        Complete content may cross a link/unlink crash boundary; repeating this
        method recognizes only the same UUID and original inode, never copies
        content or overwrites a conflicting final file.
        """
        try:
            identity = uuid.UUID(upload_id)
            if str(identity) != upload_id:
                raise ValueError()
        except (ValueError, TypeError, AttributeError):
            raise OfflineMediaBlocked('invalid_upload_identity') from None
        if (type(size) is not int or not 1 <= size <= 2**60
                or not isinstance(sha256, str) or re.fullmatch('[a-f0-9]{64}', sha256) is None
                or any(type(value) is not int or not 0 <= value < 2**31 for value in (uid, gid))):
            raise OfflineMediaBlocked('invalid_upload_contract')
        partial, final = identity.hex+'.part', identity.hex+'.blob'
        self.assert_quiescent()
        try:
            def sample(name):
                try: row = os.stat(name, dir_fd=self.fd, follow_symlinks=False)
                except FileNotFoundError: return None
                if (not stat.S_ISREG(row.st_mode) or row.st_dev != self.device
                        or (row.st_uid, row.st_gid) != (uid, gid)
                        or stat.S_IMODE(row.st_mode) not in ((0o400,) if name == final else (0o400, 0o600))
                        or row.st_size > size):
                    raise OfflineMediaBlocked('media_file_contract_changed')
                return row

            part_row, final_row = sample(partial), sample(final)
            if part_row is not None and final_row is not None:
                if part_row.st_ino != final_row.st_ino or part_row.st_nlink != 2 or final_row.st_nlink != 2:
                    raise OfflineMediaBlocked('media_file_link_conflict')
            elif any(row.st_nlink != 1 for row in (part_row, final_row) if row is not None):
                raise OfflineMediaBlocked('media_file_external_link')
            row = final_row or part_row
            retained = {'state': 'retained_failed', 'upload_id': upload_id,
                        'reservation_bytes': size, 'storage_ref': ''}
            if row is None:
                return retained
            if row.st_size < size:
                if final_row is not None:
                    raise OfflineMediaBlocked('incomplete_final_media')
                return retained
            name = final if final_row is not None else partial
            descriptor = os.open(name, os.O_RDONLY|os.O_NOFOLLOW|os.O_CLOEXEC, dir_fd=self.fd)
            try:
                opened = os.fstat(descriptor)
                if (opened.st_dev, opened.st_ino, opened.st_size, opened.st_nlink) != (
                        row.st_dev, row.st_ino, row.st_size, row.st_nlink):
                    raise OfflineMediaBlocked('media_file_contract_changed')
                digest = hashlib.sha256()
                with os.fdopen(os.dup(descriptor), 'rb') as stream:
                    for chunk in iter(lambda: stream.read(1024*1024), b''):
                        digest.update(chunk)
                if digest.hexdigest() != sha256:
                    raise OfflineMediaBlocked('media_digest_mismatch')
                after_read = os.fstat(descriptor)
                if any(getattr(after_read, field) != getattr(opened, field) for field in (
                        'st_dev', 'st_ino', 'st_size', 'st_nlink', 'st_uid', 'st_gid',
                        'st_mode', 'st_mtime_ns', 'st_ctime_ns')):
                    raise OfflineMediaBlocked('media_file_contract_changed')
                # fsync content before publishing the original name. No DB
                # receipt may be committed until this method returns.
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
            self.assert_quiescent()
            if part_row is not None:
                descriptor = os.open(partial, os.O_RDONLY|os.O_NOFOLLOW|os.O_CLOEXEC, dir_fd=self.fd)
                try:
                    current = os.fstat(descriptor)
                    if (current.st_dev, current.st_ino, current.st_size, current.st_nlink) != (
                            row.st_dev, row.st_ino, row.st_size, row.st_nlink):
                        raise OfflineMediaBlocked('media_file_contract_changed')
                    os.fchmod(descriptor, 0o400)
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
                if final_row is None:
                    os.link(partial, final, src_dir_fd=self.fd, dst_dir_fd=self.fd, follow_symlinks=False)
                    os.fsync(self.fd)
                os.unlink(partial, dir_fd=self.fd)
                os.fsync(self.fd)
            self.assert_quiescent()
            ready = sample(final)
            if ready is None or ready.st_ino != row.st_ino or ready.st_nlink != 1:
                raise OfflineMediaBlocked('media_file_contract_changed')
            return {'state': 'ready', 'upload_id': upload_id, 'storage_ref': final,
                    'size_bytes': size, 'sha256': sha256, 'device': ready.st_dev, 'inode': ready.st_ino}
        except OSError:
            raise OfflineMediaBlocked('media_reconciliation_io_failed') from None

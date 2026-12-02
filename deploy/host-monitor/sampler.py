"""Linux host sampler. Reads kernel counters and the existing storage-health receipt."""
import argparse
import datetime
import json
import os
import socket
import time
from contextlib import closing
from pathlib import Path

import host_monitor_store as store


def volumes(expected):
    mounts = {}
    for line in Path('/proc/self/mountinfo').read_text().splitlines():
        left, right = line.split(' - ', 1)
        fields = left.split()
        if fields[4] in expected and fields[3] == '/':
            fs, device, *_ = right.split()
            mounts[fields[4]] = (fields[2],fs,device)
    rows, counters = [], []
    for mount, (label, uuid) in expected.items():
        row = {'mount':mount, 'label':label, 'available_mount':False, 'fs':'', 'device':''}
        rows.append(row)
        try:
            major_minor, fs, device = mounts[mount]
            dev_id = os.stat('/dev/disk/by-uuid/'+uuid).st_rdev
            if major_minor != f'{os.major(dev_id)}:{os.minor(dev_id)}' or os.stat(mount).st_dev != dev_id:
                continue
            stats = os.statvfs(mount)
            total = stats.f_blocks*stats.f_frsize
            used = (stats.f_blocks-stats.f_bfree)*stats.f_frsize
            free = stats.f_bavail*stats.f_frsize
            row.update(available_mount=True, device=device, fs=fs, total=total,
                       used=used, free=free, percent=round(100*used/max(used+free,1),1))
            io = (Path('/sys/dev/block')/major_minor/'stat').read_text().split()
            counters.append((major_minor,int(io[2])*512,int(io[6])*512))
        except (OSError, KeyError, IndexError, ValueError):
            continue
    return rows, counters


def network():
    # Count the host uplink once. Container bridges and virtual peers duplicate traffic.
    names = {r[0] for line in Path('/proc/net/route').read_text().splitlines()[1:]
             if len(r:=line.split())>=4 and r[1]=='00000000' and int(r[3],16)&1}
    counters = []
    for name in sorted(names):
        base = Path('/sys/class/net')/name/'statistics'
        try:
            counters.append((name,int((base/'rx_bytes').read_text()),int((base/'tx_bytes').read_text())))
        except OSError:
            continue
    return counters


def rates(previous, current, elapsed, valid):
    if not valid or not current or [x[0] for x in previous]!=[x[0] for x in current]:
        return [None,None]
    result = []
    for index in (1,2):
        deltas = [new[index]-old[index] for old,new in zip(previous,current)]
        result.append(round(sum(deltas)/elapsed) if min(deltas)>=0 else None)
    return result


def health(path):
    try:
        if path is None:
            return None
        data = json.loads(path.read_bytes())
        sample = data['sample']
        epoch = int(datetime.datetime.fromisoformat(data['observed_utc'].replace('Z','+00:00')).timestamp())
        backup = sample.get('backup') or {}
        chat = sample.get('conversation_backup') or {}
        return dict(ts=epoch, issues=[str(i['code']) for i in data['issues']][:32],
                    main_backup=backup.get('last_success_epoch'), main_format=backup.get('format_valid'),
                    main_outcome=backup.get('last_outcome'), chat_backup=chat.get('last_archive_epoch'),
                    chat_state=chat.get('state'))
    except (ValueError, TypeError, OSError, KeyError):
        return None


def read_host(expected):
    # Derive all rates from pairs of observations taken on this host.
    stat = Path('/proc/stat').read_text().splitlines()
    cpu = list(map(int,stat[0].split()[1:9]))
    memory = {k:int(v.split()[0])*1024 for s in Path('/proc/meminfo').read_text().splitlines()
              if (k:=s.partition(':')[0]) in ('MemTotal','MemAvailable') and (v:=s.partition(':')[2])}
    disks, io = volumes(expected)
    net = network()
    return dict(tick=time.monotonic(), cpu=(sum(cpu),cpu[3]+cpu[4]), io=io, net=net,
                values=dict(node=socket.gethostname(),os='Linux',ts=int(time.time()),
                            cores=sum(line.startswith('cpu') and line[3:4].isdigit() for line in stat),
                            boot=int(next(s.split()[1] for s in stat if s.startswith('btime '))),
                            total=memory['MemTotal'],available=memory['MemAvailable'],
                            memory=round(100*(1-memory['MemAvailable']/memory['MemTotal']),1),
                            volumes=disks, interface=', '.join(row[0] for row in net)))


def run(root, expected, receipt):
    previous = read_host(expected)
    if not all(row['available_mount'] for row in previous['values']['volumes']):
        raise RuntimeError('Expected host filesystem missing or replaced at startup')
    with closing(store.connection(root/'samples.db','rw')) as db:
        while True:
            config = store.policy(root)
            delay = config['interval']-(time.monotonic()-previous['tick'])
            if delay > 0:
                time.sleep(min(delay,1))
                continue
            current = read_host(expected)
            elapsed = current['tick']-previous['tick']
            valid = 0 < elapsed <= 3*config['interval']
            total = current['cpu'][0]-previous['cpu'][0]
            idle = current['cpu'][1]-previous['cpu'][1]
            data = current['values']
            data['cpu'] = round(100*(total-idle)/total,1) if valid and total and 0<=idle<=total else None
            data['read'],data['write'] = rates(previous['io'],current['io'],elapsed,valid)
            data['receive'],data['send'] = rates(previous['net'],current['net'],elapsed,valid)
            data.update(interval=config['interval'], sampling_revision=config['sampling_revision'], health=health(receipt))
            store.record(db,data,config['hours'])
            previous = current


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state', type=Path, required=True)
    parser.add_argument('--root-uuid', required=True)
    parser.add_argument('--data-mount', type=Path)
    parser.add_argument('--data-uuid')
    parser.add_argument('--health-receipt', type=Path)
    parser.add_argument('--initialize', action='store_true')
    args = parser.parse_args()
    if bool(args.data_mount) != bool(args.data_uuid):
        parser.error('--data-mount and --data-uuid must be supplied together')
    expected = {'/': ('系统盘', args.root_uuid)}
    if args.data_mount:
        if not args.data_mount.is_absolute() or args.data_mount == Path('/'):
            parser.error('data mount must be a distinct absolute path')
        expected[str(args.data_mount)] = ('数据盘', args.data_uuid)
    if args.initialize:
        store.initialize(args.state)
    else:
        run(args.state, expected, args.health_receipt)

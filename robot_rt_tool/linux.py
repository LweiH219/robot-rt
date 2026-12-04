"""Read and change Linux kernel, process and network settings."""

import ipaddress
import json
import os
from pathlib import Path
import re
import subprocess
import time

from .state import TuningError


LEGACY_UNIT_NAME = 'robot-rt-profile.service'


def cpu_set(value):
    cpus = set()
    for part in value.strip().split(',') if value.strip() else ():
        match = re.fullmatch(r'(\d+)(?:-(\d+))?', part)
        if not match:
            raise ValueError(f'无效 CPU 列表 {value!r}')
        first = int(match[1])
        last = int(match[2] or first)
        if last < first:
            raise ValueError(f'无效 CPU 列表 {value!r}')
        cpus.update(range(first, last + 1))
    return cpus


def optional(path):
    try:
        return path.read_text().strip()
    except (FileNotFoundError, ProcessLookupError):
        return None


def command(*args, timeout=5):
    result = subprocess.run(args, capture_output=True, text=True, timeout=timeout,
                            env={**os.environ, 'LC_ALL': 'C'})
    if result.returncode:
        raise TuningError(result.stderr.strip() or f'{args[0]} 退出 {result.returncode}')
    return result.stdout


def wait_for(check, message, seconds=2):
    deadline = time.monotonic() + seconds
    while True:
        value = check()
        if value:
            return value
        if time.monotonic() >= deadline:
            raise TuningError(message)
        time.sleep(0.05)


def require_native(host):
    kernel = host.kernel()
    if kernel['wsl'] or not kernel['preempt_rt']:
        raise TuningError('应用需要原生 PREEMPT_RT Linux')


class Linux:
    def __init__(self, sysfs=Path('/sys'), proc=Path('/proc')):
        self.sys = sysfs
        self.proc = proc
        self.cpu_root = sysfs / 'devices/system/cpu'

    def kernel(self):
        info = os.uname()
        return {'release': info.release, 'wsl': 'microsoft' in (info.release + info.version).lower(),
                'preempt_rt': optional(self.sys / 'kernel/realtime') == '1'
                or bool(re.search(r'\bPREEMPT_RT\b', info.version))}

    def topology(self):
        online = cpu_set((self.cpu_root / 'online').read_text())
        allowed = os.sched_getaffinity(0)
        pmu = self.sys / 'bus/event_source/devices'
        p_cpus = cpu_set(optional(pmu / 'cpu_core/cpus') or '')
        e_cpus = cpu_set(optional(pmu / 'cpu_atom/cpus') or '')
        topology = []
        for cpu in sorted(online):
            path = self.cpu_root / f'cpu{cpu}/topology'
            siblings = optional(path / 'core_cpus_list') or optional(path / 'thread_siblings_list')
            topology.append({'cpu': cpu, 'allowed': cpu in allowed,
                             'siblings': sorted(cpu_set(siblings)) if siblings else None,
                             'type': 'P' if cpu in p_cpus - e_cpus else
                             'E' if cpu in e_cpus - p_cpus else 'unknown'})
        return topology

    def policies(self):
        policies = []
        for path in sorted((self.cpu_root / 'cpufreq').glob('policy*')):
            related = optional(path / 'related_cpus') or ''
            policies.append({'path': path, 'cpus': sorted(cpu_set(','.join(related.split()))),
                             'driver': optional(path / 'scaling_driver'),
                             'governor': optional(path / 'scaling_governor'),
                             'available': (optional(path / 'scaling_available_governors') or '').split()})
        return policies

    def net_dir(self, iface):
        if not re.fullmatch(r'[A-Za-z0-9_.-]{1,15}', iface) or iface in {'.', '..'}:
            raise TuningError(f'无效网口名 {iface!r}')
        return self.sys / 'class/net' / iface

    def net(self, iface):
        path = self.net_dir(iface)
        if not path.is_dir():
            raise TuningError(f'找不到网口 {iface}')
        device = path / 'device'
        driver = device / 'driver'
        irqs = [int(entry.name) for entry in (device / 'msi_irqs').glob('[0-9]*')
                if entry.name.isdecimal()]
        return {'ifindex': int((path / 'ifindex').read_text()),
                'device': str(device.resolve()) if device.exists() else None,
                'driver': driver.resolve().name if driver.exists() else None,
                'device_interfaces': sorted(entry.name for entry in (device / 'net').iterdir())
                if (device / 'net').is_dir() else [],
                'upper_interfaces': sorted(entry.name.removeprefix('upper_') for entry in path.glob('upper_*')),
                'irqs': sorted(irqs), 'threaded': optional(path / 'threaded')}

    def task_names(self):
        names = {}
        for entry in self.proc.glob('[0-9]*'):
            name = optional(entry / 'comm') if entry.name.isdecimal() else None
            if name:
                names[int(entry.name)] = name
        return names

    def irq_affinity(self, irq, effective=False):
        name = 'effective_affinity_list' if effective else 'smp_affinity_list'
        return self.proc / 'irq' / str(irq) / name

    def irq_counts(self, irqs):
        lines = (self.proc / 'interrupts').read_text().splitlines()
        cpus = [int(cpu[3:]) for cpu in (lines[0].split() if lines else [])
                if re.fullmatch(r'CPU\d+', cpu)]
        counters = {}
        for line in lines[1:]:
            irq, _, fields = line.partition(':')
            if irq.strip().isdigit() and int(irq) in irqs:
                counts = list(map(int, fields.split()[:len(cpus)]))
                if len(counts) != len(cpus):
                    raise TuningError(f'IRQ {irq.strip()} 的逐 CPU 计数不完整')
                counters[int(irq)] = dict(zip(cpus, counts))
        if not cpus or counters.keys() != set(irqs):
            raise TuningError('无法读取全部目标 IRQ 的计数')
        return counters

    def task_info(self, tid):
        try:
            name = (self.proc / str(tid) / 'comm').read_text().strip()
            stat = (self.proc / str(tid) / 'stat').read_text()
            start_time = int(stat.rsplit(')', 1)[1].split()[19])
            return {'name': name, 'start_time': start_time,
                    'cpus': sorted(os.sched_getaffinity(tid)), 'policy': os.sched_getscheduler(tid),
                    'priority': os.sched_getparam(tid).sched_priority}
        except (FileNotFoundError, ProcessLookupError):
            return None

    def set_task(self, tid, settings):
        os.sched_setaffinity(tid, settings['cpus'])
        os.sched_setscheduler(tid, settings['policy'], os.sched_param(settings['priority']))

    def napi(self, iface, names=None):
        prefix = f'napi/{iface}-'
        names = self.task_names() if names is None else names
        return {tid: name for tid, name in names.items()
                if name.startswith(prefix) and name[len(prefix):].isdecimal()}

    def irq_tasks(self, irq, names):
        prefix = f'irq/{irq}-'
        return [{'tid': tid, **info} for tid, name in names.items() if name.startswith(prefix)
                if (info := self.task_info(tid)) is not None]

    def routes(self, iface):
        routes = []
        for family in ('-4', '-6'):
            for route in json.loads(command('ip', '-j', family, 'route', 'show', 'table', 'all')):
                uses_iface = route.get('dev') == iface or any(
                    hop.get('dev') == iface for hop in route.get('nexthops', []))
                if not uses_iface or route.get('type', 'unicast') != 'unicast':
                    continue
                dst = route.get('dst', 'default')
                if dst != 'default':
                    network = ipaddress.ip_network(dst, strict=False)
                    if network.network_address.is_link_local or network.network_address.is_multicast:
                        continue
                routes.append(dst)
        return routes

    def legacy_service_running(self):
        return Path('/run/systemd/system').is_dir() and command(
            'systemctl', 'show', '-p', 'ActiveState', '--value', LEGACY_UNIT_NAME
        ).strip() in {'active', 'activating', 'reloading', 'deactivating'}

    def coalesce(self, iface):
        values = {}
        for line in command('ethtool', '-c', iface).splitlines():
            rx = re.fullmatch(r'\s*(rx-usecs|rx-frames):\s*(\d+)\s*', line)
            adaptive = re.fullmatch(r'\s*Adaptive RX:\s*(on|off)\s+TX:\s*(?:on|off|n/a)\s*', line)
            if rx:
                values[rx[1]] = rx[2]
            if adaptive:
                values['adaptive-rx'] = adaptive[1]
        return values

    def set_coalesce(self, iface, values):
        current = self.coalesce(iface)
        options = [word for key, value in values.items() if current.get(key) != value
                   for word in (key, value)]
        if options:
            command('ethtool', '-C', iface, *options)

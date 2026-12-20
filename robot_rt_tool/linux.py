"""Read and modify Linux kernel, CPU, network, irqbalance and GRUB settings."""

import ipaddress
import json
import os
from pathlib import Path
import platform
import re
import shutil
import stat
import subprocess
import time

from .state import TuningError, atomic_write, cpu_set, format_cpu_list

LEGACY_UNIT_NAME = 'robot-rt-profile.service'
GRUB_MANAGED_HEADER = '# Managed by robot-rt'
GRUB_DROPIN_REL = Path('etc/default/grub.d/90-robot-rt.cfg')
IRQBALANCE_DEFAULT_REL = Path('etc/default/irqbalance')
RT_RUNTIME_REL = Path('sys/kernel/sched_rt_runtime_us')
VM_STAT_INTERVAL_REL = Path('sys/vm/stat_interval')
NMI_WATCHDOG_REL = Path('sys/kernel/nmi_watchdog')
WATCHDOG_REL = Path('sys/kernel/watchdog')
WQ_CPUMASK_REL = Path('devices/virtual/workqueue/cpumask')
WB_CPUMASK_REL = Path('bus/workqueue/devices/writeback/cpumask')
APT_AUTO_UPGRADES_REL = Path('etc/apt/apt.conf.d/20auto-upgrades')
APT_AUTO_UPGRADE_UNITS = (
    'unattended-upgrades.service',
    'apt-daily.timer',
    'apt-daily-upgrade.timer',
)
APT_AUTO_UPGRADES_DISABLED = (
    'APT::Periodic::Update-Package-Lists "0";\n'
    'APT::Periodic::Unattended-Upgrade "0";\n'
)


def optional(path):
    """Read and strip a text file, returning None if missing or unreadable."""
    try:
        return Path(path).read_text(encoding='utf-8', errors='replace').strip()
    except (OSError, ProcessLookupError):
        return None


def command(*args, timeout=10):
    """Run an external system binary with C locale and raise TuningError on failure."""
    try:
        result = subprocess.run(
            args, capture_output=True, text=True, timeout=timeout,
            env={**os.environ, 'LC_ALL': 'C'},
        )
    except FileNotFoundError as exc:
        raise TuningError(f'系统缺少所需命令: {args[0]}') from exc
    except subprocess.TimeoutExpired as exc:
        raise TuningError(f'命令执行超时: {" ".join(args)}') from exc
    if result.returncode:
        raise TuningError(result.stderr.strip() or result.stdout.strip() or f'{args[0]} 退出码 {result.returncode}')
    return result.stdout


def wait_for(check, message, seconds=2.0, interval=0.05):
    """Poll check() until truthy or timeout."""
    deadline = time.monotonic() + seconds
    while True:
        value = check()
        if value:
            return value
        if time.monotonic() >= deadline:
            raise TuningError(message)
        time.sleep(interval)


def require_native(host):
    kernel = host.kernel()
    if kernel['wsl'] or not kernel['preempt_rt']:
        raise TuningError('应用实时调优需要原生 PREEMPT_RT Linux 内核')


class Linux:
    """Encapsulate all Linux sysfs/procfs/etc interactions with injectable roots for testing."""

    def __init__(self, sysfs=Path('/sys'), proc=Path('/proc'), root=Path('/'), runner=command):
        self.sys = Path(sysfs)
        self.proc = Path(proc)
        self.root = Path(root)
        self.cpu_root = self.sys / 'devices/system/cpu'
        self.run_cmd = runner

    def kernel(self):
        info = os.uname()
        cmdline = optional(self.proc / 'cmdline') or ''
        rt_flag = optional(self.sys / 'kernel/realtime')
        preempt_rt = (rt_flag == '1') or bool(re.search(r'\bPREEMPT_RT\b', info.version))
        cpuinfo = optional(self.proc / 'cpuinfo') or ''
        model_match = re.search(r'^model name\s*:\s*(.+)$', cpuinfo, re.MULTILINE)
        vendor_match = re.search(r'^vendor_id\s*:\s*(.+)$', cpuinfo, re.MULTILINE)
        try:
            os_info = platform.freedesktop_os_release()
            system_name = f"{os_info.get('NAME', '')} {os_info.get('VERSION_ID', '')}".strip()
        except OSError:
            system_name = platform.platform()
        isolated_raw = optional(self.cpu_root / 'isolated') or ''
        return {
            'host': platform.node() or 'unknown',
            'architecture': platform.machine(),
            'system': system_name,
            'release': info.release,
            'version': info.version,
            'wsl': 'microsoft' in (info.release + info.version).lower(),
            'preempt_rt': preempt_rt,
            'cmdline': cmdline,
            'isolated_cpus': sorted(cpu_set(isolated_raw)) if isolated_raw else [],
            'cpu_model': model_match.group(1).strip() if model_match else None,
            'cpu_vendor': vendor_match.group(1).strip() if vendor_match else None,
        }

    def topology(self, cpu_vendor=None):
        online_raw = optional(self.cpu_root / 'online') or ''
        online = cpu_set(online_raw) if online_raw else set()
        allowed = set(os.sched_getaffinity(0)) if hasattr(os, 'sched_getaffinity') else set(online)
        pmu = self.sys / 'bus/event_source/devices'
        p_cpus = cpu_set(optional(pmu / 'cpu_core/cpus') or '')
        e_cpus = cpu_set(optional(pmu / 'cpu_atom/cpus') or '')
        pmu_unambiguous = bool(p_cpus and e_cpus and not (p_cpus & e_cpus))
        isolated = set(cpu_set(optional(self.cpu_root / 'isolated') or ''))

        rows = []
        for cpu in sorted(online):
            base = self.cpu_root / f'cpu{cpu}'
            topo = base / 'topology'
            sib_raw = optional(topo / 'core_cpus_list') or optional(topo / 'thread_siblings_list') or str(cpu)
            siblings = sorted(cpu_set(sib_raw))
            package = optional(topo / 'physical_package_id') or '?'
            core = optional(topo / 'core_id') or '?'
            core_type = optional(topo / 'core_type')
            kind = {'1': 'E', '2': 'P'}.get(core_type)
            capacity = optional(base / 'cpu_capacity')
            hw_freq = optional(base / 'cpufreq/cpuinfo_cur_freq')
            drv_freq = optional(base / 'cpufreq/scaling_cur_freq')
            freq_source = 'hardware' if hw_freq else ('driver' if drv_freq else None)
            freq_raw = hw_freq or drv_freq
            try:
                freq_mhz = round(int(freq_raw) / 1000) if freq_raw is not None else None
            except ValueError:
                freq_mhz = None
                freq_source = None
            numa_nodes = sorted(
                int(p.name[4:]) for p in base.glob('node[0-9]*') if re.fullmatch(r'node\d+', p.name)
            )
            rows.append({
                'cpu': cpu,
                'online': True,
                'allowed': cpu in allowed,
                'isolated': cpu in isolated,
                'siblings': siblings,
                'package': package,
                'core': core,
                'type': kind,
                'capacity': capacity,
                'frequency_mhz': freq_mhz,
                'frequency_source': freq_source,
                'numa_nodes': numa_nodes,
            })

        # Also record offline CPUs present in sysfs
        for entry in self.cpu_root.glob('cpu[0-9]*'):
            match = re.fullmatch(r'cpu(\d+)', entry.name)
            if match and int(match[1]) not in online:
                cid = int(match[1])
                rows.append({
                    'cpu': cid,
                    'online': False,
                    'allowed': False,
                    'isolated': cid in isolated,
                    'siblings': [cid],
                    'package': optional(entry / 'topology/physical_package_id') or '?',
                    'core': optional(entry / 'topology/core_id') or '?',
                    'type': None,
                    'capacity': optional(entry / 'cpu_capacity'),
                    'frequency_mhz': None,
                    'frequency_source': None,
                    'numa_nodes': [],
                })

        if cpu_vendor is None:
            cpuinfo = optional(self.proc / 'cpuinfo') or ''
            vm = re.search(r'^vendor_id\s*:\s*(.+)$', cpuinfo, re.MULTILINE)
            cpu_vendor = vm.group(1).strip() if vm else None

        if pmu_unambiguous:
            for row in rows:
                if row['type'] is None:
                    if row['cpu'] in p_cpus:
                        row['type'] = 'P'
                    elif row['cpu'] in e_cpus:
                        row['type'] = 'E'

        if cpu_vendor == 'GenuineIntel':
            core_caps = {}
            for row in rows:
                if not row['online'] or row['capacity'] is None or row['package'] == '?' or row['core'] == '?':
                    continue
                try:
                    val = int(row['capacity'])
                except ValueError:
                    continue
                key = (row['package'], row['core'])
                core_caps[key] = max(val, core_caps.get(key, 0))
            levels = sorted(set(core_caps.values()))
            if len(levels) == 2:
                for row in rows:
                    key = (row['package'], row['core'])
                    if key in core_caps and row['type'] is None:
                        row['type'] = 'P' if core_caps[key] == levels[-1] else 'E'

        for row in rows:
            if row['type'] is None:
                row['type'] = 'unknown'

        return sorted(rows, key=lambda item: item['cpu'])

    def policies(self):
        result = []
        cpufreq = self.cpu_root / 'cpufreq'
        if not cpufreq.is_dir():
            return result
        for path in sorted(cpufreq.glob('policy*'), key=lambda p: (len(p.name), p.name)):
            related = optional(path / 'affected_cpus') or optional(path / 'related_cpus') or ''
            cpus = sorted(cpu_set(related)) if related else []
            result.append({
                'path': str(path),
                'cpus': cpus,
                'driver': optional(path / 'scaling_driver'),
                'governor': optional(path / 'scaling_governor'),
                'available': (optional(path / 'scaling_available_governors') or '').split(),
                'epp': optional(path / 'energy_performance_preference'),
                'available_epp': (optional(path / 'energy_performance_available_preferences') or '').split(),
                'min_freq': optional(path / 'scaling_min_freq'),
                'max_freq': optional(path / 'scaling_max_freq'),
                'base_freq': optional(path / 'base_frequency'),
                'cpuinfo_max_freq': optional(path / 'cpuinfo_max_freq'),
            })
        return result

    def possible_cpus(self):
        raw = optional(self.cpu_root / 'possible')
        if raw:
            try:
                return sorted(cpu_set(raw))
            except ValueError:
                pass
        return sorted(row['cpu'] for row in self.topology())

    def cpuidle_states(self, cpus=None):
        if cpus is None:
            online_raw = optional(self.cpu_root / 'online') or ''
            cpus = sorted(cpu_set(online_raw)) if online_raw else []
        result = {}
        for cpu in sorted(set(cpus)):
            idle_dir = self.cpu_root / f'cpu{cpu}/cpuidle'
            if not idle_dir.is_dir():
                continue
            states = []
            for entry in sorted(idle_dir.glob('state[0-9]*'), key=lambda p: int(p.name[5:])):
                if not re.fullmatch(r'state\d+', entry.name):
                    continue
                idx = int(entry.name[5:])
                states.append({
                    'index': idx,
                    'name': optional(entry / 'name') or entry.name,
                    'latency': optional(entry / 'latency'),
                    'disable': optional(entry / 'disable'),
                    'path': str(entry / 'disable'),
                })
            if states:
                result[cpu] = states
        return result

    def housekeeping_state(self):
        vm_stat = self.proc / VM_STAT_INTERVAL_REL
        nmi_wd = self.proc / NMI_WATCHDOG_REL
        wd = self.proc / WATCHDOG_REL
        wq = self.sys / WQ_CPUMASK_REL
        wb = self.sys / WB_CPUMASK_REL
        return {
            'vm_stat_interval': {'path': str(vm_stat), 'value': optional(vm_stat)},
            'nmi_watchdog': {'path': str(nmi_wd), 'value': optional(nmi_wd)},
            'watchdog': {'path': str(wd), 'value': optional(wd)},
            'workqueue_cpumask': {'path': str(wq), 'value': optional(wq)},
            'writeback_cpumask': {'path': str(wb), 'value': optional(wb)},
        }

    def ktimers_tasks(self, cpus, names=None):
        names = self.task_names() if names is None else names
        targets = {f'ktimers/{cpu}': cpu for cpu in sorted(set(cpus))}
        result = {}
        for tid, name in names.items():
            if name in targets:
                info = self.task_info(tid)
                if info is not None:
                    result[targets[name]] = {'tid': tid, **info}
        return result

    def turbo_state(self):
        return {
            'intel_no_turbo': optional(self.cpu_root / 'intel_pstate/no_turbo'),
            'intel_pstate_status': optional(self.cpu_root / 'intel_pstate/status'),
            'amd_pstate_status': optional(self.cpu_root / 'amd_pstate/status'),
        }

    def smt_state(self):
        return {
            'control': optional(self.cpu_root / 'smt/control'),
            'active': optional(self.cpu_root / 'smt/active'),
            'path': str(self.cpu_root / 'smt/control'),
        }

    def rt_throttling_state(self):
        path = self.proc / RT_RUNTIME_REL
        return {
            'runtime_us': optional(path),
            'period_us': optional(self.proc / 'sys/kernel/sched_rt_period_us'),
            'path': str(path),
        }

    # --- Network / PCI / IRQ / NAPI ---

    def net_dir(self, iface):
        if not isinstance(iface, str) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,15}', iface) or iface in {'.', '..'}:
            raise TuningError(f'无效网口名 {iface!r}')
        return self.sys / 'class/net' / iface

    def _default_routed_ifaces(self):
        routed = set()
        v4 = optional(self.proc / 'net/route')
        if v4:
            for line in v4.splitlines()[1:]:
                parts = line.split()
                if len(parts) > 3 and parts[1] == '00000000':
                    routed.add(parts[0])
        v6 = optional(self.proc / 'net/ipv6_route')
        if v6:
            for line in v6.splitlines():
                parts = line.split()
                if len(parts) >= 10 and parts[0] == '0' * 32 and parts[1] == '00' and parts[9] != 'lo':
                    routed.add(parts[9])
        return routed

    def _permanent_mac(self, iface, path):
        ethtool = shutil.which('ethtool')
        if ethtool:
            try:
                out = self.run_cmd(ethtool, '-P', iface, timeout=2)
                match = re.search(r'Permanent address:\s*([0-9a-fA-F:]{17})', out)
                if match and match.group(1) != '00:00:00:00:00:00':
                    return match.group(1).lower()
            except TuningError:
                pass
        if optional(path / 'addr_assign_type') == '0':
            mac = optional(path / 'address')
            return mac.lower() if mac else None
        return None

    def _irq_detail(self, irq, interrupt_lines):
        req_path = self.proc / 'irq' / str(irq) / 'smp_affinity_list'
        eff_path = self.proc / 'irq' / str(irq) / 'effective_affinity_list'
        label = next(
            (line.split(':', 1)[1].strip() for line in interrupt_lines if re.match(rf'^\s*{irq}:', line)),
            None,
        )
        try:
            mode = stat.S_IMODE(req_path.stat().st_mode)
            writable = bool(mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH))
            if os.geteuid() == 0:
                writable = bool(mode & stat.S_IWUSR) and os.access(req_path, os.W_OK)
        except OSError:
            writable = False
        debug_info = optional(self.sys / 'kernel/debug/irq/irqs' / str(irq)) or ''
        managed = ('IRQD_AFFINITY_MANAGED' in debug_info) if debug_info else None
        actions_match = re.search(r'^\s*actions:\s*(.*)$', debug_info, re.MULTILINE)
        actions = [item.strip() for item in actions_match.group(1).split(',') if item.strip()] if actions_match else []
        shared = (len(actions) > 1) if actions_match else None
        return {
            'irq': irq,
            'label': label or 'unknown',
            'requested': optional(req_path),
            'effective': optional(eff_path),
            'writable': writable,
            'managed': managed,
            'shared': shared,
            'actions': actions,
            'affinity_path': str(req_path),
            'effective_path': str(eff_path) if eff_path.exists() else None,
        }

    def net(self, iface, interrupt_lines=None, default_routed=None):
        path = self.net_dir(iface)
        if not path.is_dir():
            raise TuningError(f'找不到网口 {iface}')
        device = path / 'device'
        resolved_device = device.resolve() if device.exists() else None
        pci_address = (
            resolved_device.name
            if resolved_device and re.fullmatch(r'[0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-7]', resolved_device.name)
            else None
        )
        driver = (device / 'driver').resolve().name if (device / 'driver').exists() else None
        flags_raw = optional(path / 'flags')
        try:
            admin_up = bool(int(flags_raw, 16) & 0x1) if flags_raw else (optional(path / 'operstate') == 'up')
        except ValueError:
            admin_up = optional(path / 'operstate') == 'up'
        if interrupt_lines is None:
            interrupt_lines = (optional(self.proc / 'interrupts') or '').splitlines()
        if default_routed is None:
            default_routed = self._default_routed_ifaces()
        msi_dir = device / 'msi_irqs'
        irqs = sorted(
            int(entry.name) for entry in msi_dir.glob('[0-9]*') if entry.name.isdecimal()
        ) if msi_dir.is_dir() else []
        irq_details = {irq: self._irq_detail(irq, interrupt_lines) for irq in irqs}
        mac = optional(path / 'address')
        ifindex_raw = optional(path / 'ifindex')
        return {
            'name': iface,
            'ifindex': int(ifindex_raw) if ifindex_raw and ifindex_raw.isdigit() else None,
            'mac': mac.lower() if mac else None,
            'permanent_mac': self._permanent_mac(iface, path),
            'pci_address': pci_address,
            'device': str(resolved_device) if resolved_device else None,
            'vendor_id': optional(device / 'vendor'),
            'device_id': optional(device / 'device'),
            'driver': driver,
            'operstate': optional(path / 'operstate') or 'unknown',
            'admin_up': admin_up,
            'default_route': iface in default_routed,
            'device_interfaces': sorted(entry.name for entry in (device / 'net').iterdir())
            if (device / 'net').is_dir() else [iface],
            'upper_interfaces': sorted(entry.name.removeprefix('upper_') for entry in path.glob('upper_*')),
            'irqs': irqs,
            'irq_details': irq_details,
            'threaded': optional(path / 'threaded'),
        }

    def list_wired_interfaces(self):
        net_root = self.sys / 'class/net'
        if not net_root.is_dir():
            return []
        interrupt_lines = (optional(self.proc / 'interrupts') or '').splitlines()
        default_routed = self._default_routed_ifaces()
        result = []
        for entry in sorted(net_root.iterdir()):
            if entry.name == 'lo' or (entry / 'wireless').exists() or not (entry / 'device').exists():
                continue
            try:
                result.append(self.net(entry.name, interrupt_lines=interrupt_lines, default_routed=default_routed))
            except TuningError:
                continue
        return result

    def set_link_up(self, iface, up=True):
        state = 'up' if up else 'down'
        self.run_cmd('ip', 'link', 'set', 'dev', iface, state)

    def routes(self, iface):
        routes = []
        if not shutil.which('ip'):
            return ['default'] if iface in self._default_routed_ifaces() else []
        for family in ('-4', '-6'):
            try:
                out = self.run_cmd('ip', '-j', family, 'route', 'show', 'table', 'all')
                entries = json.loads(out) if out.strip() else []
            except (TuningError, json.JSONDecodeError):
                continue
            for route in entries:
                uses_iface = route.get('dev') == iface or any(
                    hop.get('dev') == iface for hop in route.get('nexthops', [])
                )
                if not uses_iface or route.get('type', 'unicast') != 'unicast':
                    continue
                dst = route.get('dst', 'default')
                if dst != 'default':
                    try:
                        network = ipaddress.ip_network(dst, strict=False)
                        if network.network_address.is_link_local or network.network_address.is_multicast:
                            continue
                    except ValueError:
                        pass
                routes.append(dst)
        return routes

    def coalesce(self, iface):
        values = {}
        for line in self.run_cmd('ethtool', '-c', iface).splitlines():
            rx = re.fullmatch(r'\s*(rx-usecs|rx-frames|tx-usecs|tx-frames):\s*(\d+)\s*', line)
            adaptive = re.fullmatch(r'\s*Adaptive RX:\s*(on|off)\s+TX:\s*(?:on|off|n/a)\s*', line)
            if rx:
                values[rx[1]] = rx[2]
            if adaptive:
                values['adaptive-rx'] = adaptive[1]
        return values

    def set_coalesce(self, iface, values):
        current = self.coalesce(iface)
        options = [word for key, value in values.items() if current.get(key) != value for word in (key, value)]
        if options:
            self.run_cmd('ethtool', '-C', iface, *options)

    def channels(self, iface):
        section = None
        maximums = {}
        current = {}
        for line in self.run_cmd('ethtool', '-l', iface).splitlines():
            stripped = line.strip()
            if stripped.startswith('Pre-set maximums'):
                section = maximums
                continue
            if stripped.startswith('Current hardware settings'):
                section = current
                continue
            if section is None:
                continue
            match = re.fullmatch(r'(RX|TX|Other|Combined):\s*(\d+)', stripped)
            if match:
                section[match[1].lower()] = match[2]
        return {'max': maximums, 'current': current}

    def set_channels(self, iface, values):
        current = self.channels(iface)['current']
        options = [word for key, value in values.items() if current.get(key) != str(value) for word in (key, str(value))]
        if options:
            self.run_cmd('ethtool', '-L', iface, *options)

    def pause(self, iface):
        values = {}
        for line in self.run_cmd('ethtool', '-a', iface).splitlines():
            match = re.fullmatch(r'\s*(Autonegotiate|RX|TX):\s*(on|off)\s*', line)
            if match:
                key = 'autoneg' if match[1] == 'Autonegotiate' else match[1].lower()
                values[key] = match[2]
        return values

    def set_pause(self, iface, values):
        current = self.pause(iface)
        if all(current.get(k) == v for k, v in values.items()):
            return
        options = []
        for key in ('autoneg', 'rx', 'tx'):
            if key in values:
                options.extend((key, values[key]))
        if options:
            self.run_cmd('ethtool', '-A', iface, *options)

    def task_names(self):
        names = {}
        for entry in self.proc.glob('[0-9]*'):
            if entry.name.isdecimal():
                name = optional(entry / 'comm')
                if name:
                    names[int(entry.name)] = name
        return names

    def task_info(self, tid):
        try:
            name = (self.proc / str(tid) / 'comm').read_text(encoding='utf-8').strip()
            stat_text = (self.proc / str(tid) / 'stat').read_text(encoding='utf-8')
            start_time = int(stat_text.rsplit(')', 1)[1].split()[19])
            return {
                'name': name,
                'start_time': start_time,
                'cpus': sorted(os.sched_getaffinity(tid)),
                'policy': os.sched_getscheduler(tid),
                'priority': os.sched_getparam(tid).sched_priority,
            }
        except (OSError, ProcessLookupError, IndexError, ValueError):
            return None

    def set_task(self, tid, settings):
        if settings.get('cpus') is not None:
            os.sched_setaffinity(tid, settings['cpus'])
        os.sched_setscheduler(tid, settings['policy'], os.sched_param(settings['priority']))

    def napi(self, iface, names=None):
        prefix = f'napi/{iface}-'
        names = self.task_names() if names is None else names
        return {
            tid: name for tid, name in names.items()
            if name.startswith(prefix) and name[len(prefix):].isdecimal()
        }

    def irq_tasks(self, irq, names=None):
        prefix = f'irq/{irq}-'
        names = self.task_names() if names is None else names
        return [
            {'tid': tid, **info}
            for tid, name in names.items() if name.startswith(prefix)
            if (info := self.task_info(tid)) is not None
        ]

    def irq_affinity(self, irq, effective=False):
        name = 'effective_affinity_list' if effective else 'smp_affinity_list'
        return self.proc / 'irq' / str(irq) / name

    def irq_counts(self, irqs):
        text = optional(self.proc / 'interrupts')
        if not text:
            raise TuningError('无法读取 /proc/interrupts')
        lines = text.splitlines()
        cpus = [int(cpu[3:]) for cpu in (lines[0].split() if lines else []) if re.fullmatch(r'CPU\d+', cpu)]
        counters = {}
        for line in lines[1:]:
            irq, _, fields = line.partition(':')
            if irq.strip().isdigit() and int(irq) in irqs:
                counts = list(map(int, fields.split()[:len(cpus)]))
                if len(counts) != len(cpus):
                    raise TuningError(f'IRQ {irq.strip()} 的逐 CPU 计数不完整')
                counters[int(irq)] = dict(zip(cpus, counts))
        if not cpus or counters.keys() != set(irqs):
            raise TuningError('无法读取全部目标 IRQ 的中断计数')
        return counters

    # --- irqbalance ---

    def irqbalance_default_path(self):
        return self.root / IRQBALANCE_DEFAULT_REL

    def irqbalance_running(self, names=None):
        names = self.task_names() if names is None else names
        return 'irqbalance' in names.values()

    def irqbalance_state(self, names=None):
        path = self.irqbalance_default_path()
        content = optional(path)
        banned = None
        if content is not None:
            match = re.search(r'^\s*IRQBALANCE_BANNED_CPULIST\s*=\s*"?([^"#\n]+)"?', content, re.MULTILINE)
            if match:
                banned = match.group(1).strip()
        return {
            'running': self.irqbalance_running(names),
            'config_path': str(path),
            'config_exists': path.is_file(),
            'banned_cpulist': banned,
        }

    def set_irqbalance_banned_cpus(self, banned_cpus, original_content=None):
        """Update IRQBALANCE_BANNED_CPULIST in /etc/default/irqbalance and reload service if running."""
        path = self.irqbalance_default_path()
        if original_content is not None and banned_cpus is None:
            atomic_write(path, original_content, mode=0o644)
        elif banned_cpus is None:
            if path.is_file():
                lines = path.read_text(encoding='utf-8').splitlines()
                filtered = [line for line in lines if not re.match(r'^\s*IRQBALANCE_BANNED_CPULIST\s*=', line)]
                atomic_write(path, '\n'.join(filtered) + ('\n' if filtered else ''), mode=0o644)
        else:
            cpulist = format_cpu_list(cpu_set(banned_cpus))
            existing = path.read_text(encoding='utf-8') if path.is_file() else ''
            line_value = f'IRQBALANCE_BANNED_CPULIST="{cpulist}"'
            if re.search(r'^\s*#?\s*IRQBALANCE_BANNED_CPULIST\s*=', existing, re.MULTILINE):
                updated = re.sub(
                    r'^\s*#?\s*IRQBALANCE_BANNED_CPULIST\s*=.*$',
                    line_value,
                    existing,
                    count=1,
                    flags=re.MULTILINE,
                )
            else:
                sep = '' if (not existing or existing.endswith('\n')) else '\n'
                updated = f'{existing}{sep}# Managed by robot-rt\n{line_value}\n'
            atomic_write(path, updated, mode=0o644)
        if self.irqbalance_running() and (self.root / 'run/systemd/system').is_dir():
            self.run_cmd('systemctl', 'try-reload-or-restart', 'irqbalance')

    # --- GRUB CPU isolation ---

    def grub_dropin_path(self):
        return self.root / GRUB_DROPIN_REL

    def grub_isolation_state(self):
        path = self.grub_dropin_path()
        content = optional(path)
        managed = bool(content and GRUB_MANAGED_HEADER in content)
        configured_cpus = None
        nohz_full = False
        rcu_nocbs = False
        if content:
            iso = re.search(r'isolcpus=(?:[A-Za-z_,]+,)?([0-9,-]+)', content)
            if iso:
                configured_cpus = sorted(cpu_set(iso.group(1)))
            nohz_full = 'nohz_full=' in content
            rcu_nocbs = 'rcu_nocbs=' in content
        cmdline = optional(self.proc / 'cmdline') or ''
        live_isolated = sorted(cpu_set(optional(self.cpu_root / 'isolated') or ''))
        return {
            'path': str(path),
            'present': path.is_file(),
            'managed': managed,
            'configured_cpus': configured_cpus,
            'nohz_full': nohz_full,
            'rcu_nocbs': rcu_nocbs,
            'live_isolated_cpus': live_isolated,
            'cmdline_has_isolcpus': 'isolcpus=' in cmdline,
            'cmdline_has_nohz_full': 'nohz_full=' in cmdline,
            'cmdline_has_rcu_nocbs': 'rcu_nocbs=' in cmdline,
            'cmdline_has_irqaffinity': 'irqaffinity=' in cmdline,
            'cmdline_has_iommu_pt': 'iommu=pt' in cmdline,
            'update_grub_available': bool(shutil.which('update-grub') or shutil.which('grub-mkconfig')),
        }

    def render_grub_dropin(self, cpus, nohz_full=True, rcu_nocbs=True, irqaffinity_cpus=None, iommu_pt=False, idle_poll=False):
        cpulist = format_cpu_list(cpus)
        params = [f'isolcpus=managed_irq,domain,{cpulist}']
        if nohz_full:
            params.append(f'nohz_full={cpulist}')
        if rcu_nocbs:
            params.append(f'rcu_nocbs={cpulist}')
        if irqaffinity_cpus:
            params.append(f'irqaffinity={format_cpu_list(irqaffinity_cpus)}')
        if iommu_pt:
            params.append('iommu=pt')
        if idle_poll:
            params.append('idle=poll')
        joined = ' '.join(params)
        return (
            f'{GRUB_MANAGED_HEADER}\n'
            f'GRUB_CMDLINE_LINUX_DEFAULT="$GRUB_CMDLINE_LINUX_DEFAULT {joined}"\n'
        )

    def write_grub_dropin(self, content):
        """Write or remove the managed GRUB drop-in and run update-grub."""
        path = self.grub_dropin_path()
        if path.exists():
            existing = path.read_text(encoding='utf-8', errors='replace')
            if GRUB_MANAGED_HEADER not in existing:
                raise TuningError(f'拒绝覆盖非 robot-rt 管理的 GRUB 文件: {path}')
        if content is None:
            path.unlink(missing_ok=True)
        else:
            atomic_write(path, content, mode=0o644)
        self.refresh_grub()

    def refresh_grub(self):
        if shutil.which('update-grub'):
            self.run_cmd('update-grub', timeout=60)
        elif shutil.which('grub-mkconfig'):
            self.run_cmd('grub-mkconfig', '-o', '/boot/grub/grub.cfg', timeout=60)
        else:
            raise TuningError('未找到 update-grub 或 grub-mkconfig，无法刷新 GRUB 引导配置')

    def legacy_service_running(self):
        if not (self.root / 'run/systemd/system').is_dir():
            return False
        try:
            state = self.run_cmd('systemctl', 'show', '-p', 'ActiveState', '--value', LEGACY_UNIT_NAME).strip()
        except TuningError:
            return False
        return state in {'active', 'activating', 'reloading', 'deactivating'}

    # --- Automatic upgrades & Canonical Livepatch ---

    def apt_auto_upgrades_path(self):
        return self.root / APT_AUTO_UPGRADES_REL

    def write_apt_auto_upgrades(self, content):
        path = self.apt_auto_upgrades_path()
        if content is None:
            path.unlink(missing_ok=True)
        else:
            atomic_write(path, content, mode=0o644)

    def unit_state(self, unit):
        """Return {'enabled': bool, 'active': bool} for an installed systemd unit, or None."""
        if not (self.root / 'run/systemd/system').is_dir():
            return None
        try:
            out = self.run_cmd(
                'systemctl', 'show', '--no-pager',
                '-p', 'LoadState', '-p', 'UnitFileState', '-p', 'ActiveState', unit,
            )
        except TuningError:
            return None
        props = {}
        for line in out.splitlines():
            key, sep, val = line.partition('=')
            if sep:
                props[key.strip()] = val.strip()
        if props.get('LoadState') in {None, '', 'not-found'}:
            return None
        enabled = props.get('UnitFileState') in {'enabled', 'enabled-runtime'}
        active = props.get('ActiveState') in {'active', 'activating', 'reloading'}
        return {'enabled': enabled, 'active': active}

    def set_unit_state(self, unit, desired):
        """Enable/disable and start/stop a systemd unit to match desired {'enabled', 'active'}."""
        want_en = bool(desired.get('enabled', False))
        want_act = bool(desired.get('active', False))
        if not want_en and not want_act:
            self.run_cmd('systemctl', 'disable', '--now', unit, timeout=30)
            return
        if want_en and want_act:
            self.run_cmd('systemctl', 'enable', '--now', unit, timeout=30)
            return
        if want_en:
            self.run_cmd('systemctl', 'enable', unit, timeout=30)
            self.run_cmd('systemctl', 'stop', unit, timeout=30)
        else:
            self.run_cmd('systemctl', 'disable', unit, timeout=30)
            self.run_cmd('systemctl', 'start', unit, timeout=30)

    def livepatch_state(self):
        """Return {'enabled': bool, 'active': bool} for canonical-livepatch snap, or None."""
        if not shutil.which('snap'):
            return None
        try:
            out = self.run_cmd('snap', 'services', 'canonical-livepatch', timeout=10)
        except TuningError:
            return None
        for line in out.splitlines()[1:]:
            parts = line.split()
            if len(parts) >= 3 and parts[0].startswith('canonical-livepatch'):
                return {
                    'enabled': parts[1] == 'enabled',
                    'active': parts[2] == 'active',
                }
        return None

    def set_livepatch_state(self, desired):
        want_en = bool(desired.get('enabled', False))
        want_act = bool(desired.get('active', False))
        if not want_en and not want_act:
            self.run_cmd('snap', 'stop', '--disable', 'canonical-livepatch', timeout=30)
            return
        if want_en and want_act:
            self.run_cmd('snap', 'start', '--enable', 'canonical-livepatch', timeout=30)
            return
        if want_en:
            self.run_cmd('snap', 'start', '--enable', 'canonical-livepatch', timeout=30)
            self.run_cmd('snap', 'stop', 'canonical-livepatch', timeout=30)
        else:
            self.run_cmd('snap', 'stop', '--disable', 'canonical-livepatch', timeout=30)
            self.run_cmd('snap', 'start', 'canonical-livepatch', timeout=30)

    def auto_updates_state(self):
        apt_path = self.apt_auto_upgrades_path()
        units = {}
        for unit in APT_AUTO_UPGRADE_UNITS:
            st = self.unit_state(unit)
            if st is not None:
                units[unit] = st
        return {
            'apt_config_path': str(apt_path),
            'apt_config_present': apt_path.is_file(),
            'apt_config': apt_path.read_text(encoding='utf-8') if apt_path.is_file() else None,
            'units': units,
            'livepatch': self.livepatch_state(),
        }

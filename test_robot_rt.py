"""Comprehensive unit & integration tests for Robot-RT (zero external deps)."""

from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from robot_rt_tool.boot import BootInstall, boot_apply, boot_rollback
from robot_rt_tool.cli import build_parser, run
from robot_rt_tool.linux import GRUB_MANAGED_HEADER, Linux
from robot_rt_tool.planner import build_host_profile, choose_cpus, create_plan, probe, soem_yaml_snippet
from robot_rt_tool.profile import ProfileManager, load_json, match_interface, validate_profile
from robot_rt_tool.state import Journal, TuningError
from robot_rt_tool.transaction import apply, rollback, verify


def _put(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')


class FakeHostFixture:
    """Create a realistic simulated x86 hybrid P/E + PREEMPT_RT + EtherCAT Linux filesystem."""

    def __init__(self, root: Path, *, iface='enp2s0', link_initially_up=True, with_irqbalance=True):
        self.root = root
        self.sys = root / 'sys'
        self.proc = root / 'proc'
        self.iface = iface
        self.commands = []
        self.coalesce_state = {'rx-usecs': '100', 'tx-usecs': '100', 'rx-frames': '8', 'adaptive-rx': 'on'}
        self.channels_state = {'max_combined': '4', 'combined': '4'}
        self.pause_state = {'autoneg': 'on', 'rx': 'on', 'tx': 'off'}
        self.systemd_units = {
            'unattended-upgrades.service': {'enabled': True, 'active': True},
            'apt-daily.timer': {'enabled': True, 'active': True},
            'apt-daily-upgrade.timer': {'enabled': True, 'active': True},
        }
        self.livepatch = {'enabled': True, 'active': True}
        self.napi_tasks = {}  # tid -> {'name', 'start_time', 'cpus', 'policy', 'priority'}
        self.kernel_tasks = {}  # tid -> {'name', 'start_time', 'cpus', 'policy', 'priority'}
        self.interrupt_counts = {44: {cpu: 0 for cpu in range(10)}}
        self.irq_effective_override = None

        # Kernel & boot_id
        _put(self.sys / 'kernel/realtime', '1\n')
        _put(self.proc / 'cmdline', 'BOOT_IMAGE=/vmlinuz quiet\n')
        _put(self.proc / 'sys/kernel/random/boot_id', 'boot-uuid-0001\n')
        _put(self.proc / 'sys/kernel/sched_rt_runtime_us', '950000\n')
        _put(self.proc / 'sys/kernel/sched_rt_period_us', '1000000\n')
        _put(self.proc / 'sys/vm/stat_interval', '1\n')
        _put(self.proc / 'sys/kernel/nmi_watchdog', '1\n')
        _put(self.proc / 'sys/kernel/watchdog', '1\n')
        _put(self.sys / 'devices/virtual/workqueue/cpumask', '3ff\n')
        _put(self.sys / 'bus/workqueue/devices/writeback/cpumask', '3ff\n')
        _put(
            self.root / 'etc/apt/apt.conf.d/20auto-upgrades',
            'APT::Periodic::Update-Package-Lists "1";\nAPT::Periodic::Unattended-Upgrade "1";\n',
        )
        _put(self.proc / 'cpuinfo', 'vendor_id : GenuineIntel\nmodel name : Intel Core i7-13620H\n')

        # Hybrid topology: P-core sibling pairs (0,1), (2,3), (4,5), (6,7) + E-cores (8,9)
        cpu_root = self.sys / 'devices/system/cpu'
        _put(cpu_root / 'possible', '0-9\n')
        _put(cpu_root / 'online', '0-9\n')
        _put(cpu_root / 'isolated', '\n')
        _put(cpu_root / 'smt/control', 'on\n')
        _put(cpu_root / 'smt/active', '1\n')
        _put(cpu_root / 'intel_pstate/no_turbo', '0\n')
        _put(self.sys / 'bus/event_source/devices/cpu_core/cpus', '0-7\n')
        _put(self.sys / 'bus/event_source/devices/cpu_atom/cpus', '8-9\n')

        pairs = [(0, 1), (2, 3), (4, 5), (6, 7)]
        for core_idx, (a, b) in enumerate(pairs):
            for c in (a, b):
                _put(cpu_root / f'cpu{c}/topology/thread_siblings_list', f'{a},{b}\n')
                _put(cpu_root / f'cpu{c}/topology/physical_package_id', '0\n')
                _put(cpu_root / f'cpu{c}/topology/core_id', str(core_idx) + '\n')
                _put(cpu_root / f'cpu{c}/cpufreq/scaling_cur_freq', '3200000\n')
        for e_idx, c in enumerate((8, 9), start=4):
            _put(cpu_root / f'cpu{c}/topology/thread_siblings_list', f'{c}\n')
            _put(cpu_root / f'cpu{c}/topology/physical_package_id', '0\n')
            _put(cpu_root / f'cpu{c}/topology/core_id', str(e_idx) + '\n')
            _put(cpu_root / f'cpu{c}/cpufreq/scaling_cur_freq', '2200000\n')

        # Per-CPU cpufreq policies with EPP, frequencies, cpuidle C-states, and ktimers threads
        for c in range(10):
            pol = cpu_root / f'cpufreq/policy{c}'
            _put(pol / 'affected_cpus', f'{c}\n')
            _put(pol / 'related_cpus', f'{c}\n')
            _put(pol / 'scaling_driver', 'intel_pstate\n')
            _put(pol / 'scaling_governor', 'powersave\n')
            _put(pol / 'scaling_available_governors', 'performance powersave\n')
            _put(pol / 'energy_performance_preference', 'balance_performance\n')
            _put(pol / 'energy_performance_available_preferences', 'default performance balance_performance power\n')
            _put(pol / 'scaling_min_freq', '400000\n')
            _put(pol / 'scaling_max_freq', '4700000\n')
            _put(pol / 'base_frequency', '2600000\n')
            _put(pol / 'cpuinfo_max_freq', '4700000\n')
            for idx, (name, lat) in enumerate((('POLL', '0'), ('C1_ACPI', '1'), ('C2_ACPI', '127'), ('C3_ACPI', '1048'))):
                st = cpu_root / f'cpu{c}/cpuidle/state{idx}'
                _put(st / 'name', f'{name}\n')
                _put(st / 'latency', f'{lat}\n')
                _put(st / 'disable', '0\n')
            self.kernel_tasks[300 + c] = {
                'name': f'ktimers/{c}',
                'start_time': 1000 + c,
                'cpus': [c],
                'policy': os.SCHED_FIFO,
                'priority': 1,
            }

        # Wired PCI NICs: enp2s0 (dedicated EtherCAT) + enp9s0 (management with default route)
        self._add_nic(iface, '0000:02:00.0', '00:11:22:33:44:55', 'igc', ifindex=2,
                      admin_up=link_initially_up, irqs=[44] if link_initially_up else [])
        self._add_nic('enp9s0', '0000:09:00.0', 'aa:bb:cc:dd:ee:ff', 'e1000e', ifindex=3,
                      admin_up=True, irqs=[55])
        _put(self.proc / 'net/route',
             'Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\n'
             'enp9s0\t00000000\t0100A8C0\t0003\t0\t0\t100\t00000000\n')

        if with_irqbalance:
            _put(self.proc / '900/comm', 'irqbalance\n')
            _put(self.root / 'etc/default/irqbalance', '# default config\nENABLED="1"\n')

        # Systemd marker dir for boot tests
        (self.root / 'run/systemd/system').mkdir(parents=True, exist_ok=True)
        self._write_interrupts()

        self.host = self._build_host()
        self.journal = Journal(
            directory=root / 'run/robot-rt',
            audit_path=root / 'var/log/robot-rt/audit.jsonl',
            proc_root=self.proc,
        )

    def _add_nic(self, name, pci, mac, driver, *, ifindex, admin_up, irqs):
        device = self.sys / f'devices/pci0000:00/{pci}'
        (device / 'net' / name).mkdir(parents=True, exist_ok=True)
        _put(device / 'vendor', '0x8086\n')
        _put(device / 'device', '0x15f3\n')
        drv_dir = self.sys / f'bus/pci/drivers/{driver}'
        drv_dir.mkdir(parents=True, exist_ok=True)
        if not (device / 'driver').exists():
            (device / 'driver').symlink_to(drv_dir)
        (device / 'msi_irqs').mkdir(parents=True, exist_ok=True)
        for irq in irqs:
            self._register_irq(device, irq, f'{driver}-{name}')

        netdev = self.sys / 'class/net' / name
        netdev.mkdir(parents=True, exist_ok=True)
        if not (netdev / 'device').exists():
            (netdev / 'device').symlink_to(device)
        _put(netdev / 'ifindex', f'{ifindex}\n')
        _put(netdev / 'address', f'{mac}\n')
        _put(netdev / 'addr_assign_type', '0\n')
        _put(netdev / 'operstate', 'up\n' if admin_up else 'down\n')
        _put(netdev / 'flags', '0x1003\n' if admin_up else '0x1002\n')
        _put(netdev / 'threaded', '0\n')

    def _register_irq(self, device, irq, action_name):
        _put(device / 'msi_irqs' / str(irq), 'msix\n')
        _put(self.proc / f'irq/{irq}/smp_affinity_list', '0-9\n')
        _put(self.proc / f'irq/{irq}/effective_affinity_list', '0\n')
        _put(self.sys / f'kernel/debug/irq/irqs/{irq}', f'actions: {action_name}\ndstate: IRQD_ACTIVATED\n')
        self.kernel_tasks[500 + irq] = {
            'name': f'irq/{irq}-{action_name}',
            'start_time': 2000 + irq,
            'cpus': list(range(10)),
            'policy': os.SCHED_FIFO,
            'priority': 50,
        }

    def _write_interrupts(self):
        header = '           ' + ' '.join(f'CPU{c}' for c in range(10))
        lines = [header]
        for irq, counts in sorted(self.interrupt_counts.items()):
            vals = ' '.join(str(counts[c]) for c in range(10))
            lines.append(f'{irq:>4}: {vals}  PCI-MSI  igc-{self.iface}')
        _put(self.proc / 'interrupts', '\n'.join(lines) + '\n')

    def _runner(self, *args, timeout=10):
        self.commands.append(args)
        if args[0] == 'ethtool' and args[1] == '-c':
            return (
                f"Adaptive RX: {self.coalesce_state['adaptive-rx']}  TX: off\n"
                f"rx-usecs: {self.coalesce_state['rx-usecs']}\n"
                f"rx-frames: {self.coalesce_state['rx-frames']}\n"
                f"tx-usecs: {self.coalesce_state['tx-usecs']}\n"
            )
        if args[0] == 'ethtool' and args[1] == '-C':
            pairs = list(args[3:])
            for idx in range(0, len(pairs), 2):
                self.coalesce_state[pairs[idx]] = pairs[idx + 1]
            return ''
        if args[0] == 'ethtool' and args[1] == '-l':
            return (
                f"Channel parameters for {args[2]}:\n"
                f"Pre-set maximums:\n"
                f"Combined:\t{self.channels_state['max_combined']}\n"
                f"Current hardware settings:\n"
                f"Combined:\t{self.channels_state['combined']}\n"
            )
        if args[0] == 'ethtool' and args[1] == '-L':
            pairs = list(args[3:])
            for idx in range(0, len(pairs), 2):
                if pairs[idx] == 'combined':
                    self.channels_state['combined'] = pairs[idx + 1]
                    # Simulate MSI-X IRQ reallocation when changing combined queues
                    dev = (self.sys / 'class/net' / args[2] / 'device').resolve()
                    for old in list((dev / 'msi_irqs').glob('[0-9]*')):
                        old_irq = int(old.name)
                        old.unlink()
                        self.kernel_tasks.pop(500 + old_irq, None)
                    new_irqs = [44, 45] if pairs[idx + 1] == '1' else [44]
                    self.interrupt_counts = {irq: {c: 0 for c in range(10)} for irq in new_irqs}
                    for irq in new_irqs:
                        self._register_irq(dev, irq, f'igc-{args[2]}')
                    self._write_interrupts()
            return ''
        if args[0] == 'ethtool' and args[1] == '-a':
            return (
                f"Pause parameters for {args[2]}:\n"
                f"Autonegotiate:\t{self.pause_state['autoneg']}\n"
                f"RX:\t\t{self.pause_state['rx']}\n"
                f"TX:\t\t{self.pause_state['tx']}\n"
            )
        if args[0] == 'ethtool' and args[1] == '-A':
            pairs = list(args[3:])
            for idx in range(0, len(pairs), 2):
                self.pause_state[pairs[idx]] = pairs[idx + 1]
            return ''
        if args[0] == 'ethtool' and args[1] == '-P':
            return 'Permanent address: 00:11:22:33:44:55\n'
        if args[0] == 'ip' and args[1:4] == ('link', 'set', 'dev'):
            iface, state = args[4], args[5]
            netdev = self.sys / 'class/net' / iface
            _put(netdev / 'operstate', f'{state}\n')
            _put(netdev / 'flags', '0x1003\n' if state == 'up' else '0x1002\n')
            if state == 'up':
                dev = (netdev / 'device').resolve()
                if not list((dev / 'msi_irqs').glob('[0-9]*')):
                    self._register_irq(dev, 44, f'igc-{iface}')
            return ''
        if args[0] == 'ip' and '-j' in args and 'route' in args:
            return json.dumps([{'dev': 'enp9s0', 'dst': 'default', 'type': 'unicast'}])
        if args[0] == 'systemctl':
            if args[1] == 'enable':
                unit_name = args[-1]
                if unit_name in self.systemd_units:
                    self.systemd_units[unit_name]['enabled'] = True
                    if '--now' in args:
                        self.systemd_units[unit_name]['active'] = True
                else:
                    unit = self.root / 'etc/systemd/system' / unit_name
                    link = unit.parent / 'multi-user.target.wants' / unit_name
                    link.parent.mkdir(parents=True, exist_ok=True)
                    if link.exists() or link.is_symlink():
                        link.unlink()
                    link.symlink_to(unit)
            elif args[1] == 'disable':
                unit_name = args[-1]
                if unit_name in self.systemd_units:
                    self.systemd_units[unit_name]['enabled'] = False
                    if '--now' in args:
                        self.systemd_units[unit_name]['active'] = False
                else:
                    unit = self.root / 'etc/systemd/system' / unit_name
                    link = unit.parent / 'multi-user.target.wants' / unit_name
                    link.unlink(missing_ok=True)
            elif args[1] == 'start' and args[-1] in self.systemd_units:
                self.systemd_units[args[-1]]['active'] = True
            elif args[1] == 'stop' and args[-1] in self.systemd_units:
                self.systemd_units[args[-1]]['active'] = False
            elif args[1] == 'show':
                unit_name = args[-1]
                if unit_name in self.systemd_units:
                    st = self.systemd_units[unit_name]
                    return (
                        f"LoadState=loaded\n"
                        f"UnitFileState={'enabled' if st['enabled'] else 'disabled'}\n"
                        f"ActiveState={'active' if st['active'] else 'inactive'}\n"
                    )
                if '--value' in args:
                    return 'inactive\n'
                return 'LoadState=not-found\nUnitFileState=\nActiveState=inactive\n'
            return ''
        if args[0] == 'snap':
            if args[1] == 'services':
                if self.livepatch is None:
                    raise TuningError('error: snap "canonical-livepatch" not found')
                st = self.livepatch
                return (
                    'Service                                   Startup   Current   Notes\n'
                    f"canonical-livepatch.canonical-livepatchd  {'enabled' if st['enabled'] else 'disabled'}  "
                    f"{'active' if st['active'] else 'inactive'}  -\n"
                )
            if args[1] == 'stop':
                self.livepatch['active'] = False
                if '--disable' in args:
                    self.livepatch['enabled'] = False
            elif args[1] == 'start':
                self.livepatch['active'] = True
                if '--enable' in args:
                    self.livepatch['enabled'] = True
            return ''
        if args[0] in {'update-grub', 'grub-mkconfig'}:
            return 'Generating grub configuration file ...\n'
        return ''

    def _build_host(self):
        fixture = self

        class FakeLinux(Linux):
            def __init__(self):
                super().__init__(sysfs=fixture.sys, proc=fixture.proc, root=fixture.root, runner=fixture._runner)

            def kernel(self):
                data = super().kernel()
                data['wsl'] = False
                data['preempt_rt'] = True
                data['host'] = 'ipc-01'
                return data

            def task_names(self):
                names = super().task_names()
                for tid, info in fixture.kernel_tasks.items():
                    names[tid] = info['name']
                for tid, info in fixture.napi_tasks.items():
                    names[tid] = info['name']
                return names

            def task_info(self, tid):
                if tid in fixture.napi_tasks:
                    return dict(fixture.napi_tasks[tid])
                if tid in fixture.kernel_tasks:
                    return dict(fixture.kernel_tasks[tid])
                return super().task_info(tid)

            def set_task(self, tid, settings):
                store = fixture.napi_tasks if tid in fixture.napi_tasks else fixture.kernel_tasks
                updated = {
                    **store[tid],
                    'policy': settings['policy'],
                    'priority': settings['priority'],
                }
                if settings.get('cpus') is not None:
                    updated['cpus'] = list(settings['cpus'])
                store[tid] = updated

            def napi(self, iface, names=None):
                threaded = (fixture.sys / 'class/net' / iface / 'threaded').read_text().strip()
                if threaded == '1' and not fixture.napi_tasks:
                    fixture.napi_tasks[701] = {
                        'name': f'napi/{iface}-8193',
                        'start_time': 123456,
                        'cpus': list(range(10)),
                        'policy': os.SCHED_OTHER,
                        'priority': 0,
                    }
                elif threaded == '0':
                    fixture.napi_tasks.clear()
                return {tid: info['name'] for tid, info in fixture.napi_tasks.items()
                        if info['name'].startswith(f'napi/{iface}-')}

            def irq_affinity(self, irq, effective=False):
                req_path = fixture.proc / f'irq/{irq}/smp_affinity_list'
                eff_path = fixture.proc / f'irq/{irq}/effective_affinity_list'
                if effective:
                    if fixture.irq_effective_override is not None:
                        _put(eff_path, fixture.irq_effective_override + '\n')
                    else:
                        # Mirror requested affinity's first CPU as realistic MSI routing
                        req = req_path.read_text().strip()
                        first = req.split(',')[0].split('-')[0]
                        _put(eff_path, first + '\n')
                    return eff_path
                return req_path

            def refresh_grub(self):
                fixture._runner('update-grub')

            def livepatch_state(self):
                if fixture.livepatch is None:
                    return None
                return dict(fixture.livepatch)

        return FakeLinux()


class RobotRTTests(unittest.TestCase):
    def test_zero_external_dependencies_help_runs_isolated(self):
        launcher = Path(__file__).with_name('robot_rt.py')
        result = subprocess.run([sys.executable, '-E', '-S', str(launcher), '--help'],
                                capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('robot-rt', result.stdout)

    def test_builtin_templates_are_valid(self):
        manager = ProfileManager(Path(__file__).with_name('configs'))
        listed = manager.list_profiles()
        names = {p.stem for p in listed['templates']}
        self.assertEqual(names, {'ethercat-split', 'ethercat-shared', 'ethercat-isolated', 'ethercat-lowjitter'})
        for tpl in listed['templates']:
            data = validate_profile(load_json(tpl), str(tpl))
            self.assertEqual(data['kind'], 'template')

    def test_choose_cpus_avoids_cpu0_ecores_and_smt_siblings(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = FakeHostFixture(Path(tmp))
            with patch('robot_rt_tool.linux.os.sched_getaffinity', return_value=set(range(10))):
                report = probe(fx.host)
            soem_cpu, net_cpu = choose_cpus(report['topology'], layout='split')
            self.assertEqual((soem_cpu, net_cpu), (2, 4))
            # Shared layout picks primary non-CPU0 P-core
            self.assertEqual(choose_cpus(report['topology'], layout='shared'), (2, 2))
            # Rejects E-core explicitly
            with self.assertRaisesRegex(TuningError, 'E-core'):
                choose_cpus(report['topology'], layout='split', soem_cpu=8, net_cpu=4)
            # Rejects SMT siblings in split layout
            with self.assertRaisesRegex(TuningError, '不同物理核'):
                choose_cpus(report['topology'], layout='split', soem_cpu=2, net_cpu=3)

    def test_hardware_identity_survives_interface_rename(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = FakeHostFixture(Path(tmp), iface='enp2s0')
            tpl = load_json(Path(__file__).with_name('configs') / 'templates/ethercat-split.json')
            with patch('robot_rt_tool.linux.os.sched_getaffinity', return_value=set(range(10))):
                profile = build_host_profile(fx.host, tpl)
            self.assertEqual(profile['interface']['name'], 'enp2s0')
            self.assertEqual(profile['interface']['pci_address'], '0000:02:00.0')

            # Simulate interface renamed on reboot while keeping same PCI + MAC
            renamed_ifaces = [{
                'name': 'enp3s0',
                'pci_address': '0000:02:00.0',
                'permanent_mac': '00:11:22:33:44:55',
                'device': profile['interface']['device_path'],
                'vendor_id': '0x8086',
                'device_id': '0x15f3',
            }]
            matched = match_interface(profile['interface'], renamed_ifaces)
            self.assertEqual(matched['name'], 'enp3s0')

            with self.assertRaisesRegex(TuningError, '未检测到匹配硬件身份'):
                match_interface(profile['interface'], [])

    def test_full_runtime_apply_verify_observe_and_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = FakeHostFixture(Path(tmp))
            tpl = load_json(Path(__file__).with_name('configs') / 'templates/ethercat-split.json')
            with patch('robot_rt_tool.linux.os.sched_getaffinity', return_value=set(range(10))):
                profile = build_host_profile(fx.host, tpl)
                plan, _ = create_plan(fx.host, profile)
                self.assertEqual(plan['blockers'], [])
                self.assertIn('bus_name: "enp2s0"', soem_yaml_snippet(plan))

                res = apply(fx.host, fx.journal, plan)
                self.assertTrue(res['ok'])
                self.assertGreaterEqual(res['changes_applied'], 6)

                # Verify actual system writes
                self.assertEqual((fx.sys / 'devices/system/cpu/intel_pstate/no_turbo').read_text().strip(), '1')
                self.assertEqual((fx.sys / 'devices/system/cpu/cpufreq/policy2/scaling_governor').read_text().strip(), 'performance')
                self.assertEqual((fx.sys / 'devices/system/cpu/cpufreq/policy4/scaling_governor').read_text().strip(), 'performance')
                self.assertEqual(fx.coalesce_state['rx-usecs'], '0')
                self.assertEqual(fx.coalesce_state['adaptive-rx'], 'off')
                self.assertEqual((fx.proc / 'irq/44/smp_affinity_list').read_text().strip(), '4')
                self.assertEqual(fx.napi_tasks[701]['cpus'], [4])
                self.assertEqual(fx.napi_tasks[701]['policy'], os.SCHED_FIFO)
                self.assertEqual(fx.napi_tasks[701]['priority'], 90)
                irqb = (fx.root / 'etc/default/irqbalance').read_text()
                self.assertIn('IRQBALANCE_BANNED_CPULIST="2-5"', irqb)

                # Passive IRQ observe: traffic strictly on target CPU4 passes
                def tick_good(_sec):
                    fx.interrupt_counts[44][4] += 500
                    fx._write_interrupts()

                with patch('robot_rt_tool.transaction.time.sleep', side_effect=tick_good):
                    ver_ok = verify(fx.host, fx.journal.load(), observe=1)
                self.assertTrue(ver_ok['ok'])
                self.assertEqual(ver_ok['delivery']['status'], '通过')

                # Passive IRQ observe: traffic on wrong CPU0 fails
                def tick_bad(_sec):
                    fx.interrupt_counts[44][0] += 5
                    fx._write_interrupts()

                with patch('robot_rt_tool.transaction.time.sleep', side_effect=tick_bad):
                    ver_bad = verify(fx.host, fx.journal.load(), observe=1)
                self.assertFalse(ver_bad['ok'])
                self.assertEqual(ver_bad['delivery']['status'], '失败')

                # Rollback restores everything cleanly including /etc/default/irqbalance
                rb = rollback(fx.host, fx.journal)
                self.assertEqual(rb['conflicts'], [])
                self.assertFalse(fx.journal.path.exists())
                self.assertEqual((fx.sys / 'devices/system/cpu/intel_pstate/no_turbo').read_text().strip(), '0')
                self.assertEqual((fx.sys / 'devices/system/cpu/cpufreq/policy2/scaling_governor').read_text().strip(), 'powersave')
                self.assertEqual((fx.root / 'etc/default/irqbalance').read_text(), '# default config\nENABLED="1"\n')
                self.assertGreater(len(fx.journal.history(50)), 5)

    def test_deferred_irq_when_nic_starts_down_and_multi_cpu_effective_subset(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = FakeHostFixture(Path(tmp), link_initially_up=False)
            tpl = load_json(Path(__file__).with_name('configs') / 'templates/ethercat-split.json')
            with patch('robot_rt_tool.linux.os.sched_getaffinity', return_value=set(range(10))):
                profile = build_host_profile(fx.host, tpl)
                # Request multi-CPU IRQ affinity "4,6" while kernel routes effectively to CPU 4
                profile['optimizations']['irq']['cpus'] = '4,6'
                fx.irq_effective_override = '4'
                plan, _ = create_plan(fx.host, profile)
                self.assertEqual(plan['blockers'], [])
                self.assertTrue(any(c['kind'] == 'irq_deferred' for c in plan['changes']))

                res = apply(fx.host, fx.journal, plan)
                self.assertTrue(res['ok'])
                self.assertEqual((fx.proc / 'irq/44/smp_affinity_list').read_text().strip(), '4,6')
                # Verify accepts effective CPU 4 as valid subset of 4,6 (fixing v2 bug)
                ver = verify(fx.host, fx.journal.load())
                self.assertTrue(ver['ok'])

    def test_advanced_optimizations_epp_smt_rt_throttling_and_grub_isolation(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = FakeHostFixture(Path(tmp))
            tpl = load_json(Path(__file__).with_name('configs') / 'templates/ethercat-isolated.json')
            with patch('robot_rt_tool.linux.os.sched_getaffinity', return_value=set(range(10))):
                profile = build_host_profile(fx.host, tpl)
                profile['optimizations']['smt'] = {'enabled': True, 'enabled_state': False}
                profile['optimizations']['rt_throttling'] = {'enabled': True, 'runtime_us': -1}

                # First verify SMT guard blocks non-primary sibling CPU3
                bad_profile = {**profile, 'soem_cpu': 3}
                bad_plan, _ = create_plan(fx.host, bad_profile)
                self.assertTrue(any('关闭 SMT 会下线同胞线程 CPU3' in b for b in bad_plan['blockers']))

                # Valid primary siblings (2, 4) succeed
                plan, _ = create_plan(fx.host, profile)
                self.assertEqual(plan['blockers'], [])
                self.assertEqual(plan['isolation_cpus'], [2, 3, 4, 5])

                res = apply(fx.host, fx.journal, plan)
                self.assertTrue(res['ok'])
                self.assertTrue(res['reboot_required'])
                self.assertEqual(res['grub_status'], '已写入 GRUB，待重启生效')
                self.assertEqual((fx.sys / 'devices/system/cpu/cpufreq/policy2/energy_performance_preference').read_text().strip(), 'performance')
                self.assertEqual((fx.sys / 'devices/system/cpu/smt/control').read_text().strip(), 'off')
                self.assertEqual((fx.proc / 'sys/kernel/sched_rt_runtime_us').read_text().strip(), '-1')

                grub_file = fx.root / 'etc/default/grub.d/90-robot-rt.cfg'
                self.assertTrue(grub_file.is_file())
                grub_text = grub_file.read_text()
                self.assertIn(GRUB_MANAGED_HEADER, grub_text)
                self.assertIn('isolcpus=managed_irq,domain,2-5', grub_text)
                self.assertIn('nohz_full=2-5', grub_text)
                self.assertIn('rcu_nocbs=2-5', grub_text)
                self.assertIn('irqaffinity=0-1,6-9', grub_text)
                self.assertTrue(any(cmd[0] == 'update-grub' for cmd in fx.commands))

                # Simulate reboot where kernel now reports isolated 2-5
                _put(fx.sys / 'devices/system/cpu/isolated', '2-5\n')
                ver_after_reboot = verify(fx.host, fx.journal.load())
                self.assertEqual(ver_after_reboot['grub_status'], '已生效')

                # Rollback removes GRUB drop-in and restores SMT / RT runtime / EPP
                rb = rollback(fx.host, fx.journal)
                self.assertEqual(rb['conflicts'], [])
                self.assertFalse(grub_file.exists())
                self.assertEqual((fx.sys / 'devices/system/cpu/smt/control').read_text().strip(), 'on')
                self.assertEqual((fx.proc / 'sys/kernel/sched_rt_runtime_us').read_text().strip(), '950000')

    def test_grub_refuses_unmanaged_dropin_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = FakeHostFixture(Path(tmp))
            _put(fx.root / 'etc/default/grub.d/90-robot-rt.cfg', 'GRUB_CMDLINE_LINUX_DEFAULT="custom"\n')
            tpl = load_json(Path(__file__).with_name('configs') / 'templates/ethercat-isolated.json')
            with patch('robot_rt_tool.linux.os.sched_getaffinity', return_value=set(range(10))):
                profile = build_host_profile(fx.host, tpl)
                plan, _ = create_plan(fx.host, profile)
            self.assertTrue(any('非 robot-rt 创建' in b for b in plan['blockers']))

    def test_rollback_protects_external_drift_and_irq_reassignment(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = FakeHostFixture(Path(tmp))
            tpl = load_json(Path(__file__).with_name('configs') / 'templates/ethercat-split.json')
            with patch('robot_rt_tool.linux.os.sched_getaffinity', return_value=set(range(10))):
                profile = build_host_profile(fx.host, tpl)
                plan, _ = create_plan(fx.host, profile)
                apply(fx.host, fx.journal, plan)

                # External tool modifies no_turbo back to '0' -> actually matches before so skipped;
                # modify governor to 'schedutil' -> true drift!
                gov_path = fx.sys / 'devices/system/cpu/cpufreq/policy2/scaling_governor'
                _put(gov_path, 'schedutil\n')
                rb = rollback(fx.host, fx.journal, force=False)
                self.assertEqual(len(rb['conflicts']), 1)
                self.assertIn('外部已修改', rb['conflicts'][0]['reason'])
                self.assertEqual(gov_path.read_text().strip(), 'schedutil')

                # Force rollback clears remaining drift
                rb_force = rollback(fx.host, fx.journal, force=True)
                self.assertEqual(rb_force['conflicts'], [])
                self.assertEqual(gov_path.read_text().strip(), 'powersave')

    def test_boot_install_update_apply_and_remove_with_grub(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = FakeHostFixture(Path(tmp))
            tpl = load_json(Path(__file__).with_name('configs') / 'templates/ethercat-isolated.json')
            with (patch('robot_rt_tool.linux.os.sched_getaffinity', return_value=set(range(10))),
                  patch('robot_rt_tool.boot.require_root')):
                profile = build_host_profile(fx.host, tpl)
                plan, _ = create_plan(fx.host, profile)

                boot_mgr = BootInstall(fx.journal, runner=fx._runner, root=fx.root)
                first = boot_mgr.install(profile, plan)
                self.assertFalse(first['updated'])
                self.assertTrue(boot_mgr.status()['enabled'])
                self.assertTrue(boot_mgr.launcher.is_file())
                self.assertEqual(boot_mgr.profile_path.stat().st_mode & 0o777, 0o600)

                # Updating existing managed installation succeeds in-place
                second = boot_mgr.install(profile, plan)
                self.assertTrue(second['updated'])

                # boot_apply replays runtime changes only (does not re-run update-grub)
                grub_calls_before = sum(1 for c in fx.commands if c[0] == 'update-grub')
                boot_res = boot_apply(fx.host, fx.journal, boot_mgr.profile_path)
                self.assertTrue(boot_res['ok'])
                self.assertEqual(sum(1 for c in fx.commands if c[0] == 'update-grub'), grub_calls_before)

                # Manually create managed GRUB drop-in and verify remove(include_grub=True) cleans it too
                fx.host.write_grub_dropin(fx.host.render_grub_dropin([2, 3, 4, 5]))
                self.assertTrue(fx.host.grub_dropin_path().is_file())

                rm = boot_mgr.remove(host=fx.host, include_grub=True)
                self.assertTrue(rm['grub_removed'])
                self.assertFalse(boot_mgr.unit_path.exists())
                self.assertFalse(boot_mgr.profile_path.exists())
                self.assertFalse(fx.host.grub_dropin_path().exists())

                # boot_rollback when no active state is a clean no-op
                self.assertEqual(boot_rollback(fx.host, fx.journal)['conflicts'], [])

    def test_cli_init_plan_and_profile_export_import(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fx = FakeHostFixture(root)
            workspace = root / 'workspace'
            tpl_src = Path(__file__).with_name('configs') / 'templates'
            (workspace / 'templates').mkdir(parents=True)
            for item in tpl_src.glob('*.json'):
                (workspace / 'templates' / item.name).write_bytes(item.read_bytes())

            p = build_parser()
            with patch('robot_rt_tool.linux.os.sched_getaffinity', return_value=set(range(10))):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    args_init = p.parse_args(['--workspace', str(workspace), '--json', 'init', '--name', 'nuc-a'])
                    self.assertEqual(run(args_init, host=fx.host, journal=fx.journal), 0)
                init_out = json.loads(buf.getvalue())
                self.assertEqual(init_out['profile']['soem_cpu'], 2)
                self.assertEqual(init_out['profile']['net_cpu'], 4)
                self.assertTrue((workspace / 'hosts/nuc-a.json').is_file())

                buf = io.StringIO()
                with redirect_stdout(buf):
                    args_plan = p.parse_args(['--workspace', str(workspace), '--json', 'plan', '--host', 'nuc-a'])
                    self.assertEqual(run(args_plan, host=fx.host, journal=fx.journal), 0)
                plan_out = json.loads(buf.getvalue())
                self.assertEqual(plan_out['plan']['blockers'], [])

                exported = root / 'shared-nuc.json'
                with redirect_stdout(io.StringIO()):
                    args_exp = p.parse_args(['--workspace', str(workspace), 'profile', 'export', 'nuc-a', str(exported)])
                    self.assertEqual(run(args_exp, host=fx.host, journal=fx.journal), 0)
                self.assertTrue(exported.is_file())

                ws2 = root / 'workspace2'
                with redirect_stdout(io.StringIO()):
                    args_imp = p.parse_args(['--workspace', str(ws2), 'profile', 'import', str(exported)])
                    self.assertEqual(run(args_imp, host=fx.host, journal=fx.journal), 0)
                self.assertTrue((ws2 / 'hosts/nuc-a.json').is_file())

    def test_partial_apply_failure_rolls_back_all_earlier_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = FakeHostFixture(Path(tmp))
            tpl = load_json(Path(__file__).with_name('configs') / 'templates/ethercat-split.json')
            with patch('robot_rt_tool.linux.os.sched_getaffinity', return_value=set(range(10))):
                profile = build_host_profile(fx.host, tpl)
                plan, _ = create_plan(fx.host, profile)
                with patch.object(fx.host, 'set_coalesce', side_effect=TuningError('simulated ethtool error')):
                    with self.assertRaisesRegex(TuningError, '已自动回滚'):
                        apply(fx.host, fx.journal, plan)
            # Earlier changes (governor, turbo, irqbalance) must all be restored
            self.assertFalse(fx.journal.path.exists())
            self.assertEqual((fx.sys / 'devices/system/cpu/intel_pstate/no_turbo').read_text().strip(), '0')
            self.assertEqual((fx.sys / 'devices/system/cpu/cpufreq/policy2/scaling_governor').read_text().strip(), 'powersave')
            self.assertEqual((fx.root / 'etc/default/irqbalance').read_text(), '# default config\nENABLED="1"\n')

    def test_rollback_skips_reused_napi_tid_and_rejects_reassigned_irq(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = FakeHostFixture(Path(tmp))
            tpl = load_json(Path(__file__).with_name('configs') / 'templates/ethercat-split.json')
            with patch('robot_rt_tool.linux.os.sched_getaffinity', return_value=set(range(10))):
                profile = build_host_profile(fx.host, tpl)
                plan, _ = create_plan(fx.host, profile)
                apply(fx.host, fx.journal, plan)

                # Simulate NAPI TID reused by a different process (different start_time)
                fx.napi_tasks[701]['start_time'] = 999999
                fx.napi_tasks[701]['priority'] = 10
                # Simulate IRQ 44 detached from PCI device
                (fx.sys / 'devices/pci0000:00/0000:02:00.0/msi_irqs/44').unlink()

                rb = rollback(fx.host, fx.journal, force=False)
                # Reused TID must NOT be touched; reassigned IRQ must be reported as conflict
                self.assertEqual(fx.napi_tasks[701]['priority'], 10)
                self.assertTrue(any('不再属于原绑定 PCI 网卡' in c['reason'] for c in rb['conflicts']))
                self.assertEqual((fx.proc / 'irq/44/smp_affinity_list').read_text().strip(), '4')

    def test_lowjitter_full_lifecycle_apply_verify_boot_and_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fx = FakeHostFixture(root)
            tpl = load_json(Path(__file__).with_name('configs') / 'templates/ethercat-lowjitter.json')

            with patch('robot_rt_tool.linux.os.sched_getaffinity', return_value=set(range(10))), \
                    patch('robot_rt_tool.boot.require_root', lambda: None), \
                    patch('robot_rt_tool.state.require_root', lambda: None):
                profile = build_host_profile(fx.host, tpl, name='ipc-lj')
                self.assertEqual(profile['layout'], 'shared')
                self.assertEqual((profile['soem_cpu'], profile['net_cpu']), (2, 2))

                plan, _ = create_plan(fx.host, profile)
                self.assertEqual(plan['blockers'], [])
                self.assertTrue(plan['irqs_will_rebind'])
                self.assertFalse(plan['napi_threaded'])

                res = apply(fx.host, fx.journal, plan)
                self.assertTrue(res['ok'])

                # Verify CPU frequency lock, C-state disable, SMT, Turbo, EPP
                self.assertEqual((fx.sys / 'devices/system/cpu/smt/control').read_text().strip(), 'off')
                self.assertEqual((fx.sys / 'devices/system/cpu/intel_pstate/no_turbo').read_text().strip(), '1')
                self.assertEqual((fx.sys / 'devices/system/cpu/cpufreq/policy2/scaling_min_freq').read_text().strip(), '2600000')
                self.assertEqual((fx.sys / 'devices/system/cpu/cpu2/cpuidle/state0/disable').read_text().strip(), '0')
                self.assertEqual((fx.sys / 'devices/system/cpu/cpu2/cpuidle/state1/disable').read_text().strip(), '1')
                self.assertEqual((fx.sys / 'devices/system/cpu/cpu2/cpuidle/state2/disable').read_text().strip(), '1')
                self.assertEqual((fx.sys / 'devices/system/cpu/cpu2/cpuidle/state3/disable').read_text().strip(), '1')
                # scope=all with smt=off disables C-states on all primary online CPUs (e.g. CPU4) and skips offline siblings (e.g. CPU3)
                self.assertEqual((fx.sys / 'devices/system/cpu/cpu4/cpuidle/state1/disable').read_text().strip(), '1')
                self.assertEqual((fx.sys / 'devices/system/cpu/cpu3/cpuidle/state1/disable').read_text().strip(), '0')

                # Verify NIC single queue, pause off, coalesce rx/tx=0, threaded=0, deferred IRQ + FIFO 95
                self.assertEqual(fx.channels_state['combined'], '1')
                self.assertEqual(fx.pause_state, {'autoneg': 'off', 'rx': 'off', 'tx': 'off'})
                self.assertEqual(fx.coalesce_state['rx-usecs'], '0')
                self.assertEqual(fx.coalesce_state['tx-usecs'], '0')
                self.assertEqual((fx.sys / 'class/net/enp2s0/threaded').read_text().strip(), '0')
                self.assertEqual((fx.proc / 'irq/44/smp_affinity_list').read_text().strip(), '2')
                self.assertEqual((fx.proc / 'irq/45/smp_affinity_list').read_text().strip(), '2')
                self.assertEqual(fx.kernel_tasks[544]['priority'], 95)
                self.assertEqual(fx.kernel_tasks[545]['priority'], 95)

                # Verify housekeeping: ktimers/2 FIFO 85, vm.stat_interval, watchdog, workqueue cpumask
                self.assertEqual(fx.kernel_tasks[302]['priority'], 85)
                self.assertEqual((fx.proc / 'sys/vm/stat_interval').read_text().strip(), '120')
                self.assertEqual((fx.proc / 'sys/kernel/nmi_watchdog').read_text().strip(), '0')
                self.assertEqual((fx.proc / 'sys/kernel/watchdog').read_text().strip(), '0')
                # CPUs 0-9 minus {2,3} = 0,1,4,5,6,7,8,9 -> 0x3f3
                self.assertEqual((fx.sys / 'devices/virtual/workqueue/cpumask').read_text().strip(), '3f3')
                self.assertEqual((fx.sys / 'bus/workqueue/devices/writeback/cpumask').read_text().strip(), '3f3')

                # Verify auto_updates disabled APT auto-upgrades, systemd timers, and Canonical Livepatch
                self.assertIn('Unattended-Upgrade "0"', (fx.root / 'etc/apt/apt.conf.d/20auto-upgrades').read_text())
                for unit in ('unattended-upgrades.service', 'apt-daily.timer', 'apt-daily-upgrade.timer'):
                    self.assertEqual(fx.systemd_units[unit], {'enabled': False, 'active': False})
                self.assertEqual(fx.livepatch, {'enabled': False, 'active': False})

                # Passive IRQ observe on newly allocated IRQs 44 & 45
                state = fx.journal.load()
                def bump_irqs(_):
                    fx.interrupt_counts[44][2] += 10
                    fx.interrupt_counts[45][2] += 10
                    fx._write_interrupts()
                with patch('robot_rt_tool.transaction.time.sleep', side_effect=bump_irqs):
                    ver = verify(fx.host, state, observe=1)
                self.assertTrue(ver['ok'], ver)
                self.assertEqual(ver['delivery']['status'], '通过')

                # Full rollback must cleanly restore everything with zero conflicts
                rb = rollback(fx.host, fx.journal)
                self.assertEqual(rb['conflicts'], [], rb)
                self.assertEqual(fx.channels_state['combined'], '4')
                self.assertEqual(fx.pause_state, {'autoneg': 'on', 'rx': 'on', 'tx': 'off'})
                self.assertEqual((fx.sys / 'devices/system/cpu/cpufreq/policy2/scaling_min_freq').read_text().strip(), '400000')
                self.assertEqual((fx.sys / 'devices/system/cpu/intel_pstate/no_turbo').read_text().strip(), '0')
                self.assertEqual((fx.sys / 'devices/system/cpu/cpu2/cpuidle/state2/disable').read_text().strip(), '0')
                self.assertEqual(fx.kernel_tasks[302]['priority'], 1)
                self.assertEqual((fx.proc / 'sys/vm/stat_interval').read_text().strip(), '1')
                self.assertEqual((fx.sys / 'devices/virtual/workqueue/cpumask').read_text().strip(), '3ff')
                self.assertIn('Unattended-Upgrade "1"', (fx.root / 'etc/apt/apt.conf.d/20auto-upgrades').read_text())
                self.assertEqual(fx.systemd_units['apt-daily.timer'], {'enabled': True, 'active': True})
                self.assertEqual(fx.livepatch, {'enabled': True, 'active': True})

                # Boot install + boot_apply must succeed cleanly even after isolcpus reboot
                # (where systemd's default sched_getaffinity excludes isolated CPUs 2-3)
                plan2, _ = create_plan(fx.host, profile)
                boot_mgr = BootInstall(fx.journal, runner=fx._runner, root=root)
                boot_mgr.install(profile, plan2)
                _put(fx.sys / 'devices/system/cpu/isolated', '2-3\n')
                with patch('robot_rt_tool.linux.os.sched_getaffinity', return_value={0, 1, 4, 5, 6, 7, 8, 9}):
                    ba = boot_apply(fx.host, fx.journal, boot_mgr.profile_path)
                self.assertTrue(ba['ok'])
                self.assertEqual(fx.channels_state['combined'], '1')
                self.assertEqual(fx.kernel_tasks[544]['priority'], 95)

    def test_lowjitter_handles_single_queue_r8169_and_disabled_cpuidle(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fx = FakeHostFixture(root)
            # Remove cpuidle directories (simulating BIOS-disabled C-states / current_driver=none)
            for c in range(10):
                cpuidle_dir = fx.sys / f'devices/system/cpu/cpu{c}/cpuidle'
                if cpuidle_dir.exists():
                    for p in sorted(cpuidle_dir.rglob('*'), reverse=True):
                        p.unlink() if p.is_file() else p.rmdir()
                    cpuidle_dir.rmdir()
            # Simulate r8169: single IRQ with IRQF_NO_THREAD (no irq/<IRQ>-* thread) and Autonegotiate=on with RX/TX off
            fx.kernel_tasks.pop(544, None)
            fx.pause_state = {'autoneg': 'on', 'rx': 'off', 'tx': 'off'}
            tpl = load_json(Path(__file__).with_name('configs') / 'templates/ethercat-lowjitter.json')
            with patch('robot_rt_tool.linux.os.sched_getaffinity', return_value=set(range(10))), \
                    patch.object(fx.host, 'channels', side_effect=TuningError('Operation not supported')):
                profile = build_host_profile(fx.host, tpl, name='ipc-r8169')
                profile['optimizations']['napi']['threaded'] = True
                profile['optimizations']['napi']['priority'] = 90
                profile['optimizations']['turbo']['disabled'] = False
                profile['optimizations']['freq_lock'].update({'min_khz': 3600000, 'max_khz': 3600000})
                profile['optimizations']['cpu_isolation'].update({'enabled': True, 'idle_poll': True})
                plan, _ = create_plan(fx.host, profile)
                self.assertEqual(plan['blockers'], [])
                self.assertTrue(any('单队列' in w for w in plan['warnings']))
                self.assertTrue(any('cpuidle' in w for w in plan['warnings']))
                self.assertTrue(any('IRQF_NO_THREAD' in w for w in plan['warnings']))
                res = apply(fx.host, fx.journal, plan)
                self.assertTrue(res['ok'])
                grub_text = (fx.root / 'etc/default/grub.d/90-robot-rt.cfg').read_text()
                self.assertIn('iommu=pt', grub_text)
                self.assertIn('idle=poll', grub_text)
                self.assertEqual((fx.sys / 'devices/system/cpu/cpufreq/policy2/scaling_max_freq').read_text().strip(), '3600000')
                self.assertEqual((fx.sys / 'devices/system/cpu/cpufreq/policy2/scaling_min_freq').read_text().strip(), '3600000')

                # Simulate post-reboot state where isolcpus=2-3 is active and smt=off offlined secondary siblings 1,3,5,7
                _put(fx.sys / 'devices/system/cpu/isolated', '2-3\n')
                _put(fx.sys / 'devices/system/cpu/online', '0,2,4,6,8-9\n')
                _put(fx.sys / 'devices/system/cpu/cpu2/topology/thread_siblings_list', '2\n')
                with patch('robot_rt_tool.linux.os.sched_getaffinity', return_value={0, 4, 6, 8, 9}):
                    post_plan, _ = create_plan(fx.host, profile)
                self.assertEqual(post_plan['blockers'], [])
                self.assertEqual(post_plan['item_status']['cpu_isolation']['status'], '已生效')


if __name__ == '__main__':
    unittest.main()

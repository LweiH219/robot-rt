import argparse
from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from robot_rt_tool.boot import BootInstall, STOP_TIMEOUT_SECONDS, UNIT_NAME
from robot_rt_tool.cli import main
from robot_rt_tool.linux import LEGACY_UNIT_NAME, Linux
from robot_rt_tool.optimizations import create_plan
from robot_rt_tool.state import Journal, TuningError
from robot_rt_tool.terminal import interactive
from robot_rt_tool.transaction import apply, rollback, verify


class SimulatedHost(Linux):
    def __init__(self, root):
        super().__init__(root / 'sys', root / 'proc')
        self.cpu_a, self.cpu_b, self.cpu_c = 4, 5, 6
        self.irq_cpu = self.cpu_c
        self.routed = False
        self.values = {'rx-usecs': '3', 'adaptive-rx': 'on'}
        self.napi_original = {'name': 'napi-ecat0', 'start_time': 1, 'cpus': [self.cpu_c],
                              'policy': os.SCHED_OTHER, 'priority': 0}
        self.napi_thread = self.napi_original.copy()
        self.put(self.cpu_root / 'online', f'{self.cpu_a},{self.cpu_b},{self.cpu_c}')
        self.put(self.sys / 'bus/event_source/devices/cpu_core/cpus',
                 f'{self.cpu_a},{self.cpu_b},{self.cpu_c}')
        for cpu, siblings in [(self.cpu_a, f'{self.cpu_a},{self.cpu_b}'),
                              (self.cpu_b, f'{self.cpu_a},{self.cpu_b}'), (self.cpu_c, str(self.cpu_c))]:
            self.put(self.cpu_root / f'cpu{cpu}/topology/core_cpus_list', siblings)
        self.put(self.cpu_root / 'intel_pstate/no_turbo', '0')
        self.governor = self.cpu_root / 'cpufreq/policy0/scaling_governor'
        self.put(self.governor.parent / 'related_cpus', f'{self.cpu_a} {self.cpu_b} {self.cpu_c}')
        self.put(self.governor.parent / 'scaling_available_governors', 'powersave performance')
        self.put(self.governor, 'powersave')
        net = self.net_dir('ecat0')
        self.put(net / 'ifindex', '7')
        self.put(net / 'device/msi_irqs/41', 'msix')
        self.put(net / 'threaded', '0')
        self.put(self.irq_affinity(41), str(self.cpu_c))

    @staticmethod
    def put(path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value + '\n')

    def kernel(self):
        return {'release': 'simulated', 'wsl': False, 'preempt_rt': True}

    def irq_affinity(self, irq, effective=False):
        return super().irq_affinity(irq, False)

    def coalesce(self, iface):
        return self.values.copy()

    def set_coalesce(self, iface, values):
        self.values.update(values)

    def routes(self, iface):
        return ['default'] if self.routed else []

    def legacy_service_running(self):
        return False

    def napi(self, iface, names=None):
        return {42: self.napi_thread['name']} if (
            self.net_dir(iface) / 'threaded').read_text().strip() == '1' else {}

    def task_names(self):
        return {41: 'irq/41-ecat0', **self.napi('ecat0')}

    def task_info(self, tid):
        if tid == 41:
            return {'name': 'irq/41-ecat0', 'start_time': 2, 'cpus': [self.irq_cpu],
                    'policy': os.SCHED_FIFO, 'priority': 50}
        if tid in self.napi('ecat0'):
            return self.napi_thread.copy()
        return None

    def set_task(self, tid, settings):
        self.napi_thread = settings.copy()


class LifecycleTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.host = SimulatedHost(root)
        self.journal = Journal(root / 'state', root / 'log/audit.jsonl')
        self.journal.directory.mkdir()
        affinity = patch('robot_rt_tool.linux.os.sched_getaffinity', return_value={4, 5, 6})
        affinity.start()
        self.addCleanup(affinity.stop)

    def args(self, layout='split', **overrides):
        options = dict(
            iface='ecat0', layout=layout, soem_cpu=None, net_cpu=None, soem_priority=40,
            napi_priority=None, irqbalance_configured=False, skip=())
        return argparse.Namespace(**(options | overrides))

    def plan(self, layout='split', **overrides):
        return create_plan(self.host, self.args(layout, **overrides))

    def test_split_skips_smt_sibling_and_rolls_back(self):
        plan = self.plan()
        self.assertEqual(plan['soem']['thread_cpu'], self.host.cpu_a)
        self.assertEqual(plan['net_cpu'], self.host.cpu_c)
        result = apply(self.host, self.journal, plan)
        self.assertEqual(result['configuration'], '通过')
        state = self.journal.load()
        self.assertEqual(self.host.napi_thread['priority'], 90)
        self.assertEqual(self.host.governor.read_text().strip(), 'performance')
        self.assertEqual(verify(self.host, state)['soem'], plan['soem'])
        rollback(self.host, self.journal, state)
        self.assertEqual(self.host.governor.read_text().strip(), 'powersave')
        self.assertEqual(self.host.values, {'rx-usecs': '3', 'adaptive-rx': 'on'})
        self.assertFalse(self.journal.path.exists())
        self.assertIsNone(self.journal.load())
        records = self.journal.history(100)
        self.assertEqual({record['transaction'] for record in records}, {result['transaction']})
        self.assertIn('apply_completed', [record['event'] for record in records])
        self.assertEqual(records[-1]['event'], 'rollback_completed')
        first_change = next(record for record in records if record['event'] == 'change_started')
        self.assertIn('before', first_change)
        self.assertIn('requested', first_change)

    def test_shared_rolls_back_on_effective_affinity_mismatch(self):
        original = self.host.irq_affinity
        stale = self.host.proc / 'effective'
        self.host.put(stale, str(self.host.cpu_c))
        self.host.irq_affinity = lambda irq, effective=False: stale if effective else original(irq)
        plan = self.plan('shared')
        self.assertEqual(plan['soem']['thread_cpu'], plan['net_cpu'])
        with patch('robot_rt_tool.linux.time.monotonic', side_effect=[0, 0, 3]):
            with self.assertRaisesRegex(TuningError, '已回滚.*有效亲和性'):
                apply(self.host, self.journal, plan)
        self.assertEqual(original(41).read_text().strip(), str(self.host.cpu_c))
        self.assertEqual(self.host.napi_thread, self.host.napi_original)
        self.assertEqual(self.host.net('ecat0')['threaded'], '0')
        self.assertEqual(self.host.governor.read_text().strip(), 'powersave')
        self.assertFalse(self.journal.path.exists())
        events = [record['event'] for record in self.journal.history(100)]
        self.assertIn('apply_failed', events)
        self.assertEqual(events[-1], 'rollback_completed')

    def test_routed_iface_blocks_changes(self):
        self.host.routed = True
        plan = self.plan('shared')
        with self.assertRaisesRegex(TuningError, '承载 IP 路由'):
            apply(self.host, self.journal, plan)
        self.assertEqual(self.host.net('ecat0')['threaded'], '0')
        self.assertFalse(self.journal.path.exists())

    def test_partial_napi_update_can_be_restored(self):
        set_task = self.host.set_task

        def fail_after_affinity(tid, settings):
            if settings['policy'] == os.SCHED_FIFO:
                self.host.napi_thread['cpus'] = settings['cpus']
                raise PermissionError('调度设置失败')
            set_task(tid, settings)

        self.host.set_task = fail_after_affinity
        with self.assertRaisesRegex(TuningError, '已回滚'):
            apply(self.host, self.journal, self.plan('shared'))
        self.assertEqual(self.host.napi_thread, self.host.napi_original)
        self.assertFalse(self.journal.path.exists())

    def test_unwritable_audit_blocks_system_changes(self):
        with patch.object(self.journal, 'event', side_effect=PermissionError('无法写日志')):
            with self.assertRaises(PermissionError):
                apply(self.host, self.journal, self.plan('shared'))
        self.assertEqual(self.host.net('ecat0')['threaded'], '0')
        self.assertIsNone(self.journal.load())

    def test_rollback_recovers_even_if_audit_unavailable(self):
        apply(self.host, self.journal, self.plan('shared'))
        with patch.object(self.journal, 'event', side_effect=OSError('磁盘已满')):
            with self.assertRaisesRegex(TuningError, '主机配置已恢复'):
                rollback(self.host, self.journal, self.journal.load())
        self.assertEqual(self.host.net('ecat0')['threaded'], '0')
        self.assertIsNone(self.journal.load())

    def test_unchecked_items_are_not_applied_or_verified(self):
        plan = self.plan('shared', skip={'irq', 'napi', 'turbo', 'coalesce'})
        self.assertEqual(plan['selected'], ['governor'])
        self.assertEqual([change['path'] for change in plan['changes']], [str(self.host.governor)])
        self.assertEqual(apply(self.host, self.journal, plan)['irq_delivery']['status'], '未选择 IRQ 绑核')
        self.assertEqual(self.host.irq_affinity(41).read_text().strip(), '6')
        self.assertEqual(self.host.net('ecat0')['threaded'], '0')
        self.assertEqual(self.host.values['rx-usecs'], '3')
        self.assertEqual((self.host.cpu_root / 'intel_pstate/no_turbo').read_text().strip(), '0')

    def test_cli_apply_verify_and_rollback(self):
        with (patch('robot_rt_tool.cli.Linux', return_value=self.host),
              patch('robot_rt_tool.cli.Journal', return_value=self.journal),
              patch('robot_rt_tool.cli.os.geteuid', return_value=0),
              patch('robot_rt_tool.cli.signal.signal'), redirect_stdout(StringIO()) as output):
            commands = [('apply', '--iface', 'ecat0', '--layout', 'split'), ('verify',), ('rollback',)]
            for args in commands:
                with patch.object(sys, 'argv', ['robot_rt.py', *args, '--json']):
                    self.assertEqual(main(), 0)
                result = json.loads(output.getvalue())
                self.assertEqual(result['rollback' if args[0] == 'rollback' else 'configuration'], '通过')
                output.seek(0)
                output.truncate()
        self.assertIsNone(self.journal.load())

    def test_plan_reads_coalesce_once_and_rollback_uses_live_value(self):
        with patch.object(self.host, 'coalesce', wraps=self.host.coalesce) as coalesce:
            plan = self.plan('shared')
            coalesce.assert_called_once_with('ecat0')
        self.host.values['rx-usecs'] = '4'
        apply(self.host, self.journal, plan)
        rollback(self.host, self.journal, self.journal.load())
        self.assertEqual(self.host.values['rx-usecs'], '4')

    def test_rx_frames_is_configured_verified_and_restored(self):
        self.host.values['rx-frames'] = '32'
        result = apply(self.host, self.journal, self.plan())
        self.assertEqual(result['configuration'], '通过')
        self.assertEqual(self.host.values['rx-frames'], '1')
        state = self.journal.load()
        self.host.values['rx-frames'] = '8'
        self.assertEqual(verify(self.host, state)['configuration'], '失败')
        rollback(self.host, self.journal, state)
        self.assertEqual(self.host.values['rx-frames'], '32')

    def test_ethtool_rx_frames_parser_keeps_unavailable_distinct(self):
        with patch('robot_rt_tool.linux.command') as ethtool:
            ethtool.return_value = 'Adaptive RX: off  TX: off\nrx-usecs: 3\nrx-frames: 32\n'
            self.assertEqual(Linux.coalesce(self.host, 'ecat0'), {
                'rx-usecs': '3', 'rx-frames': '32', 'adaptive-rx': 'off'})
            ethtool.return_value = 'rx-usecs: 3\nrx-frames: n/a\n'
            self.assertEqual(Linux.coalesce(self.host, 'ecat0'), {'rx-usecs': '3'})

    def test_first_menu_screen_reports_existing_settings_without_writing(self):
        self.host.put(self.host.cpu_root / 'intel_pstate/no_turbo', '1')
        self.host.put(self.host.net_dir('ecat0') / 'threaded', '1')
        args = self.args(skip={'coalesce'})
        args.json = False
        with (patch('robot_rt_tool.terminal.sys.stdin.isatty', return_value=True),
              patch('builtins.input', return_value='q'), redirect_stdout(StringIO()) as output):
            self.assertEqual(interactive(self.host, {}, args), 0)
        screen = output.getvalue()
        self.assertIn('[x] EtherCAT IRQ 绑核 · 已符合', screen)
        self.assertIn('[x] 关闭 Intel Turbo（全机） · 已符合', screen)
        self.assertIn('[x] 设为 performance · 待调整', screen)
        self.assertIn('[ ] 关闭 RX 中断合并 · 待调整', screen)
        self.assertIn('[x] 启用 threaded NAPI 并绑核 · 待调整', screen)
        self.assertEqual(self.host.governor.read_text().strip(), 'powersave')
        self.assertEqual(self.host.napi_thread, self.host.napi_original)
        self.assertIsNone(self.journal.load())

    def test_menu_status_checks_effective_irq_affinity_and_napi_threads(self):
        original = self.host.irq_affinity
        stale = self.host.proc / 'effective'
        self.host.put(stale, str(self.host.cpu_a))
        self.host.irq_affinity = lambda irq, effective=False: stale if effective else original(irq)
        self.host.put(self.host.net_dir('ecat0') / 'threaded', '1')
        self.host.napi = lambda iface, names=None: {}
        status = self.plan()['item_status']
        self.assertEqual(status['irq']['status'], '待调整')
        self.assertEqual(status['napi']['status'], '无法核验')

    def boot_installation(self, enable_fails=False, legacy_state='', stop_times_out=False):
        calls = []

        def systemctl(*args, timeout=5):
            calls.append(args)
            if args == ('systemctl', 'list-unit-files', '--no-legend', '--no-pager', LEGACY_UNIT_NAME):
                return f'{LEGACY_UNIT_NAME} {legacy_state} enabled\n' if legacy_state else ''
            if args == ('systemctl', 'stop', UNIT_NAME):
                self.assertGreater(timeout, STOP_TIMEOUT_SECONDS)
                if stop_times_out:
                    raise subprocess.TimeoutExpired(args, timeout)
            if args == ('systemctl', 'enable', UNIT_NAME):
                installation.enable_link.parent.mkdir(parents=True, exist_ok=True)
                installation.enable_link.symlink_to(installation.unit)
                if enable_fails:
                    raise TuningError('模拟 enable 失败')
            if args == ('systemctl', 'disable', UNIT_NAME):
                installation.enable_link.unlink(missing_ok=True)

        installation = BootInstall(systemctl, self.journal, self.journal.directory.parent / 'installation')
        return installation, calls

    def test_boot_install_replays_selection_and_remove_recovers(self):
        installation, calls = self.boot_installation()
        args = self.args('split', skip={'turbo', 'coalesce'})
        result = installation.install(create_plan(self.host, args), args)
        self.assertTrue(result['enabled'])
        self.assertIn(str(installation.entry), installation.unit.read_text())
        installed = subprocess.run([sys.executable, '-B', str(installation.entry), '--help'],
                                   cwd=installation.runtime, capture_output=True, text=True, check=True)
        self.assertIn('boot-apply', installed.stdout)
        self.assertNotIn(('systemctl', 'start', UNIT_NAME), calls)
        profile = json.loads(installation.profile.read_text())
        self.assertEqual(profile['selected'], ['irq', 'governor', 'napi'])
        self.assertNotIn('irqs', profile)
        self.assertEqual(installation.apply(self.host, installation.profile)['configuration'], '通过')
        self.assertEqual(self.journal.load()['owner'], 'boot')
        self.assertEqual(self.host.values['rx-usecs'], '3')
        result = installation.remove(self.host)
        self.assertFalse(result['enabled'])
        self.assertFalse(installation.runtime.exists())
        self.assertEqual(self.host.net('ecat0')['threaded'], '0')
        self.assertIsNone(self.journal.load())

    def test_boot_install_refuses_enabled_inactive_legacy_service(self):
        for state in ('enabled', 'enabled-runtime'):
            with self.subTest(state=state):
                installation, calls = self.boot_installation(legacy_state=state)
                args = self.args()
                plan = create_plan(self.host, args)
                self.assertFalse(plan['blockers'])
                with self.assertRaisesRegex(TuningError, 'disable --now robot-rt-profile.service'):
                    installation.install(plan, args)
                self.assertFalse(installation.unit.exists())
                self.assertNotIn(('systemctl', 'enable', UNIT_NAME), calls)

    def test_boot_remove_timeout_keeps_config_and_recovery_state(self):
        installation, calls = self.boot_installation(stop_times_out=True)
        args = self.args()
        installation.install(create_plan(self.host, args), args)
        installation.apply(self.host, installation.profile)
        with self.assertRaisesRegex(TuningError, '停止服务超时'):
            installation.remove(self.host)
        self.assertTrue(installation.status()['enabled'])
        self.assertTrue(installation.profile.is_file())
        self.assertTrue(installation.entry.is_file())
        self.assertEqual(self.journal.load()['owner'], 'boot')
        self.assertNotIn(('systemctl', 'disable', UNIT_NAME), calls)

    def test_boot_remove_retries_failed_rollback_before_deleting_files(self):
        installation, calls = self.boot_installation(legacy_state='disabled')
        args = self.args()
        installation.install(create_plan(self.host, args), args)
        installation.apply(self.host, installation.profile)
        with patch.object(self.host, 'set_coalesce', side_effect=PermissionError('恢复网卡配置失败')):
            with self.assertRaisesRegex(TuningError, '部分配置恢复失败'):
                installation.remove(self.host)
        self.assertTrue(installation.entry.is_file())
        self.assertNotIn(('systemctl', 'disable', UNIT_NAME), calls)
        self.assertEqual(len(self.journal.load()['undo']), 1)
        self.assertFalse(installation.remove(self.host)['enabled'])
        self.assertIsNone(self.journal.load())

    def test_failed_boot_enable_cleans_installed_files(self):
        installation, calls = self.boot_installation(enable_fails=True)
        args = self.args()
        with self.assertRaisesRegex(TuningError, '模拟 enable 失败'):
            installation.install(create_plan(self.host, args), args)
        self.assertIn(('systemctl', 'disable', UNIT_NAME), calls)
        for path in (installation.runtime, installation.profile, installation.unit, installation.enable_link):
            self.assertFalse(path.exists())
            self.assertFalse(path.is_symlink())
        self.assertEqual(self.journal.history(1)[0]['event'], 'boot_install_failed')


if __name__ == '__main__':
    unittest.main()

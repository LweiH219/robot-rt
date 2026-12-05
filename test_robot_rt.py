from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from robot_rt_tool.app import apply_changes, apply_managed, build_plan, detect, read, rollback_runtime
from robot_rt_tool.app import TuningError
from robot_rt_tool.configuration import ConfigurationManager, read_yaml, validate_profile, write_yaml
from robot_rt_tool.hardware import network_devices


class RobotRTTests(unittest.TestCase):
    def fixture(self, root):
        sys = root / 'sys'
        proc = root / 'proc'
        cpu_root = sys / 'devices/system/cpu'
        def put(path, value):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(value + '\n')
        put(cpu_root / 'online', '0,2,4-5')
        put(cpu_root / 'cpu0/topology/thread_siblings_list', '0,2')
        put(cpu_root / 'cpu2/topology/thread_siblings_list', '0,2')
        put(cpu_root / 'cpu4/topology/thread_siblings_list', '4')
        put(cpu_root / 'cpu5/topology/thread_siblings_list', '5')
        for cpu, package, core in [(0, 0, 0), (2, 0, 0), (4, 1, 0), (5, 1, 1)]:
            put(cpu_root / f'cpu{cpu}/topology/physical_package_id', str(package))
            put(cpu_root / f'cpu{cpu}/topology/core_id', str(core))
        policy = cpu_root / 'cpufreq/policy0'
        put(policy / 'related_cpus', '0 2 4')
        put(policy / 'scaling_governor', 'powersave')
        put(policy / 'scaling_available_governors', 'powersave performance schedutil')
        put(policy / 'scaling_driver', 'acme')
        put(cpu_root / 'intel_pstate/no_turbo', '0')
        put(proc / 'cmdline', 'quiet')
        return sys, proc, policy

    def test_sparse_topology_and_shared_policy_planning(self):
        with tempfile.TemporaryDirectory() as temp:
            sys, proc, policy = self.fixture(Path(temp))
            with patch('robot_rt_tool.app.os.sched_getaffinity', return_value={0, 2, 4, 5}):
                report = detect(sys, proc)
            self.assertEqual([row['cpu'] for row in report['topology']], [0, 2, 4, 5])
            self.assertEqual(report['topology'][0]['siblings'], [0, 2])
            plan = build_plan({'cpus': [4], 'governor': 'performance', 'turbo_disabled': True}, report)
            self.assertEqual([Path(change['path']).name for change in plan], ['scaling_governor', 'no_turbo'])
            self.assertEqual(plan[0]['current'], 'powersave')

    def test_apply_reads_back_and_restores_on_failure(self):
        with tempfile.TemporaryDirectory() as temp:
            first = Path(temp) / 'first'
            second = Path(temp) / 'second'
            first.write_text('old\n')
            second.write_text('old\n')
            changes = [{'path': str(first), 'current': 'old', 'desired': 'new'},
                       {'path': str(second), 'current': 'old', 'desired': 'new'}]
            original = Path.write_text
            def fail_second(path, data, *args, **kwargs):
                if path == second and data == 'new\n':
                    raise PermissionError('denied')
                return original(path, data, *args, **kwargs)
            with patch.object(Path, 'write_text', fail_second):
                with self.assertRaises(TuningError):
                    apply_changes(changes)
            self.assertEqual(first.read_text().strip(), 'old')

    def test_unsupported_setting_is_rejected(self):
        report = {'topology': [{'cpu': 9, 'allowed': True, 'online': True}], 'policies': [],
                  'turbo': {'intel_no_turbo': None}}
        with self.assertRaises(TuningError):
            build_plan({'cpus': [9], 'governor': 'performance'}, report)
        with self.assertRaises(TuningError):
            build_plan({'cpus': [], 'turbo_disabled': True}, report)

    def test_profile_merge_tracks_leaf_sources_and_preserves_comments(self):
        with tempfile.TemporaryDirectory() as temp:
            workspace = Path(temp)
            generic = workspace / 'generic/common.yaml'
            host = workspace / 'hosts/robot.yaml'
            generic.parent.mkdir()
            host.parent.mkdir()
            generic.write_text('''schema_version: 1
kind: generic
metadata:
  name: common
tuning:
  power:
    governor: performance # common policy comment
    turbo: preserve
  network:
    interfaces:
      ethercat:
        threaded_napi: preserve
''')
            host.write_text('''schema_version: 1
kind: host
metadata:
  name: robot
extends: generic/common.yaml
bindings:
  interfaces:
    ethercat:
      pci_address: "0000:02:00.0"
tuning:
  power:
    turbo: disabled
''')
            manager = ConfigurationManager(workspace)
            resolved = manager.resolve(host)
            self.assertEqual(resolved['tuning']['power'], {'governor': 'performance', 'turbo': 'disabled'})
            self.assertEqual(resolved['sources']['tuning.power.governor'], 'Generic')
            self.assertEqual(resolved['sources']['tuning.power.turbo'], 'Host')
            profile = read_yaml(generic)
            profile['tuning']['power']['governor'] = 'powersave'
            write_yaml(generic, profile)
            self.assertIn('# common policy comment', generic.read_text())

    def test_yaml_rejects_duplicate_keys_unknown_fields_and_null(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'bad.yaml'
            path.write_text('schema_version: 1\nschema_version: 1\n')
            with self.assertRaises(TuningError):
                read_yaml(path)
            valid = {'schema_version': 1, 'kind': 'generic', 'metadata': {'name': 'test'},
                     'unknown': True}
            with self.assertRaises(TuningError):
                validate_profile(valid)
            valid.pop('unknown')
            valid['tuning'] = {'power': {'governor': None}}
            with self.assertRaises(TuningError):
                validate_profile(valid)

    def test_resolved_irq_plan_targets_only_bound_device_irqs(self):
        desired = {'kind': 'resolved', 'bindings': {'interfaces': {'ethercat': {
            'permanent_mac': '00:11:22:33:44:55', 'pci_address': '0000:02:00.0'}}},
            'tuning': {'irq': {'interfaces': {'ethercat': {'affinity': {'mode': 'all', 'cpus': '2-3'}}}}}}
        report = {'topology': [{'cpu': cpu, 'online': True, 'allowed': True} for cpu in range(4)],
                  'policies': [], 'turbo': {'intel_no_turbo': None}, 'interfaces': [{
                      'name': 'enp2s0', 'permanent_mac': '00:11:22:33:44:55', 'pci_address': '0000:02:00.0',
                      'device_path': '/sys/devices/pci0000:00/0000:02:00.0', 'vendor_id': '0x8086',
                      'device_id': '0x1234', 'irqs': [{'irq': 45, 'writable': True, 'current': '0-3',
                      'effective': '0-3', 'effective_path': '/tmp/effective', 'affinity_path': '/tmp/affinity'}]},
                      {'name': 'other', 'permanent_mac': '00:11:22:33:44:66', 'pci_address': '0000:03:00.0',
                       'irqs': [{'irq': 46, 'writable': True, 'current': '0-3', 'effective': '0-3',
                                 'effective_path': '/tmp/effective2', 'affinity_path': '/tmp/affinity2'}]}]}
        changes = build_plan(desired, report)
        self.assertEqual(len(changes), 1)
        self.assertEqual(changes[0]['irq'], 45)
        self.assertEqual(changes[0]['desired'], '2-3')

    def test_resolved_profile_rejects_unknown_hardware_binding(self):
        desired = {'kind': 'resolved', 'bindings': {'interfaces': {'ethercat': {
            'permanent_mac': '00:11:22:33:44:55'}}}, 'tuning': {'irq': {'interfaces': {
                'ethercat': {'affinity': {'mode': 'all', 'cpus': '1'}}}}}}
        report = {'topology': [{'cpu': 1, 'online': True, 'allowed': True}], 'policies': [],
                  'turbo': {'intel_no_turbo': None}, 'interfaces': []}
        with self.assertRaisesRegex(TuningError, 'match exactly one'):
            build_plan(desired, report)

    def test_explicit_empty_cpu_set_does_not_expand_to_all_cpus(self):
        desired = {'kind': 'resolved', 'bindings': {},
                   'tuning': {'power': {'governor': 'performance', 'cpus': []}}}
        report = {'topology': [{'cpu': cpu, 'online': True, 'allowed': True} for cpu in range(3)],
                  'policies': [{'path': '/sys/cpufreq/policy0', 'cpus': [0, 1, 2],
                                'governor': 'powersave', 'available': ['powersave', 'performance']}],
                  'turbo': {'intel_no_turbo': None}, 'interfaces': []}
        self.assertEqual(build_plan(desired, report), [])

    def test_runtime_restore_journal_preserves_original_value_across_updates(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'governor'
            state = Path(temp) / 'runtime.yaml'
            path.write_text('powersave\n')
            original_read = read

            def test_read(target):
                if str(target) == '/proc/sys/kernel/random/boot_id':
                    return 'boot-test'
                return original_read(target)

            with patch('robot_rt_tool.app.read', side_effect=test_read):
                apply_managed([{'path': str(path), 'current': 'powersave', 'desired': 'performance'}], state)
                apply_managed([{'path': str(path), 'current': 'performance', 'desired': 'schedutil'}], state)
                result = rollback_runtime(state)
            self.assertEqual(result['status'], 'Restored Robot-RT runtime values')
            self.assertEqual(path.read_text().strip(), 'powersave')
            self.assertFalse(state.exists())

    def test_runtime_rollback_does_not_overwrite_external_drift(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'governor'
            state = Path(temp) / 'runtime.yaml'
            path.write_text('powersave\n')
            original_read = read

            def test_read(target):
                if str(target) == '/proc/sys/kernel/random/boot_id':
                    return 'boot-test'
                return original_read(target)

            with patch('robot_rt_tool.app.read', side_effect=test_read):
                apply_managed([{'path': str(path), 'current': 'powersave', 'desired': 'performance'}], state)
                path.write_text('schedutil\n')
                result = rollback_runtime(state)
            self.assertEqual(len(result['conflicts']), 1)
            self.assertEqual(path.read_text().strip(), 'schedutil')
            self.assertTrue(state.exists())

    def test_runtime_rollback_rejects_irq_reassigned_to_another_device(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            affinity = root / 'affinity'
            effective = root / 'effective'
            state_path = root / 'runtime.yaml'
            affinity.write_text('2\n')
            effective.write_text('2\n')
            state_path.write_text(f'''boot_id: boot-test
changes:
  {affinity}:
    before: 0-3
    after: "2"
    irq: 44
    identity:
      pci_address: "0000:02:00.0"
      permanent_mac: "00:11:22:33:44:55"
    effective_path: {effective}
''')
            original_read = read

            def test_read(target):
                if str(target) == '/proc/sys/kernel/random/boot_id':
                    return 'boot-test'
                return original_read(target)

            with (patch('robot_rt_tool.app.read', side_effect=test_read),
                  patch('robot_rt_tool.hardware.network_devices', return_value=[])):
                result = rollback_runtime(state_path)
            self.assertEqual(len(result['conflicts']), 1)
            self.assertEqual(affinity.read_text().strip(), '2')

    def test_nic_discovery_uses_sysfs_msi_ownership_and_reads_effective_affinity(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            sys_root, proc_root = root / 'sys', root / 'proc'
            device = sys_root / 'devices/pci0000:00/0000:02:00.0'
            netdev = sys_root / 'class/net/enp2s0'
            (device / 'msi_irqs').mkdir(parents=True)
            (device / 'msi_irqs/44').write_text('msix\n')
            (netdev / 'device').parent.mkdir(parents=True)
            (netdev / 'device').symlink_to(device)
            (netdev / 'device/driver').symlink_to(sys_root / 'bus/pci/drivers/ixgbe')
            for name, value in {'address': '00:11:22:33:44:55', 'addr_assign_type': '0',
                                'operstate': 'up', 'device/vendor': '0x8086', 'device/device': '0x10fb'}.items():
                path = netdev / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(value + '\n')
            (netdev / 'queues/rx-0').mkdir(parents=True)
            (netdev / 'queues/tx-0').mkdir(parents=True)
            proc_irq = proc_root / 'irq/44'
            proc_irq.mkdir(parents=True)
            (proc_irq / 'smp_affinity_list').write_text('0-3\n')
            (proc_irq / 'effective_affinity_list').write_text('2\n')
            (proc_root / 'interrupts').parent.mkdir(parents=True, exist_ok=True)
            (proc_root / 'interrupts').write_text('           CPU0 CPU1\n44: 1 2 PCI-MSI ixgbe-TxRx-0\n')
            (proc_root / 'net/route').parent.mkdir(parents=True, exist_ok=True)
            (proc_root / 'net/route').write_text('Iface Destination Gateway Flags RefCnt Use Metric Mask\n'
                                                 'enp2s0 00000000 00000000 0003 0 0 100 00000000\n')
            (sys_root / 'kernel/debug/irq/irqs').mkdir(parents=True)
            (sys_root / 'kernel/debug/irq/irqs/44').write_text('actions: ixgbe-TxRx-0\ndstate: IRQD_AFFINITY_MANAGED\n')
            interface = network_devices(sys_root, proc_root)[0]
            self.assertEqual(interface['permanent_mac'], '00:11:22:33:44:55')
            self.assertEqual(interface['pci_address'], '0000:02:00.0')
            self.assertTrue(interface['default_route'])
            self.assertEqual(interface['irqs'][0]['irq'], 44)
            self.assertEqual(interface['irqs'][0]['effective'], '2')
            self.assertTrue(interface['irqs'][0]['managed'])


if __name__ == '__main__':
    unittest.main()

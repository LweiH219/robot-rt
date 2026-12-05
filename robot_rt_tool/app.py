"""Robot-RT host discovery and explicit configuration workflow."""

import argparse
import curses
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time



class TuningError(Exception):
    """A host capability, configuration or operation error shown to the user."""


def cpu_set(value):
    result = set()
    if isinstance(value, (list, tuple, set)):
        parsed = {int(item) for item in value}
        if any(item < 0 or item > 65535 for item in parsed):
            raise ValueError(f'Invalid CPU list {value!r}')
        return parsed
    normalized = value.replace(' ', ',')
    for part in normalized.split(',') if normalized.strip() else ():
        match = re.fullmatch(r'(\d+)(?:-(\d+))?', part)
        if not match:
            raise ValueError(f'Invalid CPU list {value!r}')
        first, last = int(match[1]), int(match[2] or match[1])
        if last < first or last > 65535:
            raise ValueError(f'Invalid CPU list {value!r}')
        result.update(range(first, last + 1))
    return result

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
if PACKAGE_ROOT == Path('/usr/local/lib/robot-rt'):
    CONFIG = Path(os.environ.get('XDG_CONFIG_HOME', Path.home() / '.config')) / 'robot-rt/configs'
else:
    CONFIG = PACKAGE_ROOT / 'configs'
UNIT = Path('/etc/systemd/system/robot-rt.service')
UNIT_NAME = 'robot-rt.service'
RUNTIME_STATE = Path('/run/robotrt/runtime.yaml')


def read(path):
    try:
        return path.read_text().strip()
    except (OSError, UnicodeError):
        return None


def topology(sys_root=Path('/sys')):
    root = sys_root / 'devices/system/cpu'
    online = cpu_set(read(root / 'online') or '')
    allowed = sorted(os.sched_getaffinity(0)) if hasattr(os, 'sched_getaffinity') else sorted(online)
    result = []
    for cpu in sorted(online):
        base = root / f'cpu{cpu}'
        siblings = cpu_set(read(base / 'topology/thread_siblings_list') or str(cpu))
        package = read(base / 'topology/physical_package_id') or '?'
        core = read(base / 'topology/core_id') or '?'
        core_type = read(base / 'topology/core_type')
        kind = {'1': 'E', '2': 'P'}.get(core_type)
        numa_nodes = sorted(int(path.name[4:]) for path in base.glob('node[0-9]*')
                            if re.fullmatch(r'node\d+', path.name))
        result.append({'cpu': cpu, 'allowed': cpu in allowed, 'siblings': sorted(siblings),
                       'package': package, 'core': core, 'type': kind, 'numa_nodes': numa_nodes, 'online': True})
    for entry in root.glob('cpu[0-9]*'):
        match = re.fullmatch(r'cpu(\d+)', entry.name)
        if match and int(match[1]) not in online:
            result.append({'cpu': int(match[1]), 'allowed': False, 'siblings': [int(match[1])],
                           'type': None, 'numa_nodes': [],
                           'package': read(entry / 'topology/physical_package_id') or '?',
                           'core': read(entry / 'topology/core_id') or '?', 'online': False})
    return sorted(result, key=lambda row: row['cpu'])


def detect(sys_root=Path('/sys'), proc_root=Path('/proc')):
    from .hardware import irqbalance_running, network_devices

    root = sys_root / 'devices/system/cpu'
    policies = []
    for base in sorted((root / 'cpufreq').glob('policy*')):
        values = {name: read(base / name) for name in ('scaling_governor', 'scaling_available_governors',
                                                         'scaling_driver', 'related_cpus')}
        policies.append({'path': str(base), 'cpus': sorted(cpu_set(values['related_cpus'] or '')),
                         'governor': values['scaling_governor'],
                         'available': (values['scaling_available_governors'] or '').split(),
                         'driver': values['scaling_driver']})
    cmdline = read(proc_root / 'cmdline')
    try:
        cpuinfo = (proc_root / 'cpuinfo').read_text()
    except OSError:
        cpuinfo = ''
    model = re.search(r'^model name\s*:\s*(.+)$', cpuinfo, re.MULTILINE)
    vendor = re.search(r'^vendor_id\s*:\s*(.+)$', cpuinfo, re.MULTILINE)
    realtime = read(sys_root / 'kernel/realtime')
    isolated = sorted(cpu_set(read(root / 'isolated') or ''))
    return {'host': platform.node() or 'unknown', 'architecture': platform.machine(),
            'cpu_model': model.group(1).strip() if model else None,
            'cpu_vendor': vendor.group(1).strip() if vendor else None,
            'system': ' '.join(platform.freedesktop_os_release().get(k, '') for k in ('NAME', 'VERSION_ID')).strip()
            if hasattr(platform, 'freedesktop_os_release') else platform.platform(),
            'kernel': platform.release(), 'kernel_command_line': cmdline,
            'preempt_rt': realtime == '1' if realtime is not None else 'unknown',
            'topology': topology(sys_root), 'policies': policies, 'isolated_cpus': isolated,
            'irqbalance_running': irqbalance_running(proc_root),
            'interfaces': network_devices(sys_root, proc_root),
            'turbo': {'intel_no_turbo': read(root / 'intel_pstate/no_turbo'),
                      'amd_pstate_status': read(root / 'amd_pstate/status')}}


def build_plan(desired, report):
    if desired.get('kind') == 'resolved':
        return build_resolved_plan(desired, report)
    known = {row['cpu'] for row in report['topology'] if row['online'] and row['allowed']}
    selected = set(desired['cpus']) if 'cpus' in desired else known
    if selected - known:
        raise TuningError(f"Unavailable or disallowed CPUs: {', '.join(map(str, sorted(selected - known)))}")
    changes = []
    for policy in report['policies']:
        if selected.intersection(policy['cpus']) and desired.get('governor'):
            value = desired['governor']
            if value not in policy['available']:
                raise TuningError(f"{policy['path']} does not support governor {value}")
            changes.append({'path': f"{policy['path']}/scaling_governor", 'current': policy['governor'], 'desired': value})
    covered = set().union(*(selected.intersection(p['cpus']) for p in report['policies'])) if report['policies'] else set()
    if desired.get('governor') and selected - covered:
        raise TuningError(f"CPUFreq policy is unavailable for CPUs {sorted(selected - covered)}")
    turbo = report['turbo']['intel_no_turbo']
    if desired.get('turbo_disabled') is not None:
        if turbo not in {'0', '1'}:
            raise TuningError('Turbo control is unsupported or unreadable on this host')
        changes.append({'path': '/sys/devices/system/cpu/intel_pstate/no_turbo', 'current': turbo,
                        'desired': '1' if desired['turbo_disabled'] else '0'})
    return changes


def build_resolved_plan(desired, report):
    tuning = desired.get('tuning', {})
    unsupported = []
    power = tuning.get('power', {})
    for name in ('epp', 'smt'):
        section = power if name == 'epp' else tuning.get('cpu', {})
        if section.get(name, 'preserve') != 'preserve':
            unsupported.append(f'tuning.{"power" if name == "epp" else "cpu"}.{name}')
    for section, key in (('kernel', 'preempt_rt'), ('scheduler', 'rt_throttling'), ('irq', 'irqbalance')):
        value = tuning.get(section, {}).get(key, 'preserve')
        if value != 'preserve':
            unsupported.append(f'tuning.{section}.{key}')
    for role, options in tuning.get('network', {}).get('interfaces', {}).items():
        for key, value in options.items():
            if value not in (None, 'preserve'):
                unsupported.append(f'tuning.network.interfaces.{role}.{key}')
    if unsupported:
        raise TuningError('Requested settings are not implemented on this release: ' + ', '.join(unsupported))
    flat = {'governor': None, 'turbo_disabled': None}
    if 'cpus' in power:
        flat['cpus'] = cpu_set(power['cpus'])
    if power.get('governor', 'preserve') != 'preserve':
        flat['governor'] = power['governor']
    turbo = power.get('turbo', 'preserve')
    if turbo != 'preserve':
        if turbo not in {'enabled', 'disabled'}:
            raise TuningError('tuning.power.turbo must be enabled, disabled, or preserve')
        flat['turbo_disabled'] = turbo == 'disabled'
    changes = build_plan(flat, report)
    online = {row['cpu'] for row in report['topology'] if row['online']}
    isolated = tuning.get('cpu', {}).get('isolation', {}).get('cpus', 'preserve')
    if isolated != 'preserve':
        cpus = cpu_set(isolated)
        if not cpus or cpus - online:
            raise TuningError(f'CPU isolation contains offline or missing CPUs: {sorted(cpus - online)}')
        raise TuningError('CPU isolation validation is available, but bootloader persistence is not implemented')
    bindings = desired.get('bindings', {}).get('interfaces', {})
    for role, options in tuning.get('irq', {}).get('interfaces', {}).items():
        affinity = options.get('affinity', {})
        target = affinity.get('cpus', 'preserve')
        if target == 'preserve':
            continue
        cpus = cpu_set(target)
        if not cpus or cpus - online:
            raise TuningError(f'IRQ affinity {role}: CPUs must be online, got {sorted(cpus - online)}')
        identity = bindings.get(role)
        if not identity:
            raise TuningError(f'Network role {role!r} is not bound in the host profile')
        candidates = []
        for interface in report['interfaces']:
            checks = {'permanent_mac': 'permanent_mac', 'pci_address': 'pci_address',
                      'device_path': 'device_path', 'vendor_id': 'vendor_id', 'device_id': 'device_id'}
            requested = [(host_key, field) for host_key, field in checks.items() if identity.get(host_key)]
            if requested and all(interface.get(field) is not None and
                                 str(interface[field]).lower() == str(identity[host_key]).lower()
                                 for host_key, field in requested):
                candidates.append(interface)
        if len(candidates) != 1:
            raise TuningError(f'Network role {role!r} must match exactly one detected device. Rebind it before apply.')
        interface = candidates[0]
        aliases = [name for name in interface.get('pci_interfaces', [interface['name']])
                   if name != interface['name']]
        if aliases:
            raise TuningError(f'PCI device {interface["pci_address"]} is shared by interfaces '
                              f'{", ".join([interface["name"], *aliases])}. Device-wide IRQ changes need an explicit single-device policy.')
        irq_items = interface['irqs']
        if not irq_items:
            raise TuningError(f'No device-associated MSI/MSI-X IRQs were discovered for {interface["name"]}')
        for item in irq_items:
            if item.get('managed') is True:
                raise TuningError(f'IRQ {item["irq"]} is managed by the kernel and cannot be set from userspace')
            if item.get('shared') is True:
                raise TuningError(f'IRQ {item["irq"]} is shared. Robot-RT will not change its device-wide affinity')
            if not item['writable']:
                raise TuningError(f'IRQ {item["irq"]} affinity cannot be changed (managed or unsupported)')
            if not item['effective_path'] or not item['effective']:
                raise TuningError(f'IRQ {item["irq"]} effective affinity cannot be read')
            changes.append({'path': item['affinity_path'], 'current': item['current'],
                            'desired': format_cpu_list(cpus), 'effective_path': item['effective_path'],
                            'effective_before': item['effective'], 'device': interface['name'],
                            'irq': item['irq'], 'shared': item.get('shared'),
                            'identity': identity,
                            'warning': 'Shared-IRQ ownership is unknown because kernel debugfs details are unavailable.'
                            if item.get('shared') is None else None})
    return changes


def format_cpu_list(cpus):
    ordered = sorted(cpus)
    ranges = []
    start = previous = ordered[0]
    for cpu in ordered[1:]:
        if cpu != previous + 1:
            ranges.append(str(start) if start == previous else f'{start}-{previous}')
            start = cpu
        previous = cpu
    ranges.append(str(start) if start == previous else f'{start}-{previous}')
    return ','.join(ranges)


def atomic_write(path, content, mode=0o644, preserve_mode=True):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        existing = path.stat()
        if preserve_mode:
            mode = existing.st_mode & 0o777
        owner = (existing.st_uid, existing.st_gid)
    except FileNotFoundError:
        owner = None
    fd, temp_name = tempfile.mkstemp(prefix=f'.{path.name}.', dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temp_name, mode)
        if owner is not None and os.geteuid() == 0:
            os.chown(temp_name, *owner)
        os.replace(temp_name, path)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def apply_changes(changes, dry_run=False):
    if dry_run:
        return [{'path': c['path'], 'before': c['current'], 'after': c['desired'], 'status': 'preview'} for c in changes]
    applied = []
    try:
        for change in changes:
            path = Path(change['path'])
            before = path.read_text().strip()
            if change.get('current') is not None and before != change['current']:
                raise TuningError(f'Current value changed since preview for {path}: expected '
                                   f'{change["current"]}, read {before}')
            applied.append({'path': str(path), 'before': before, 'after': change['desired'], 'status': 'applied'})
            path.write_text(change['desired'] + '\n')
            actual = path.read_text().strip()
            if actual != change['desired']:
                raise TuningError(f'Could not verify {path}: requested {change["desired"]}, read {actual}')
            effective_path = change.get('effective_path')
            if effective_path:
                effective = read(Path(effective_path))
                if not effective:
                    raise TuningError(f'Effective IRQ affinity is unavailable for {path}')
                if cpu_set(effective) - cpu_set(change['desired']):
                    raise TuningError(f'Effective IRQ affinity exceeds requested CPUs for {path}: {effective}')
                if not cpu_set(effective).intersection(cpu_set(change['desired'])):
                    raise TuningError(f'Effective IRQ affinity does not include requested CPUs for {path}: {effective}')
                applied[-1]['effective'] = effective
                applied[-1]['affinity_status'] = ('matched' if cpu_set(effective) == cpu_set(change['desired'])
                                                   else 'constrained')
    except (OSError, TuningError) as exc:
        failures = []
        for change in reversed(applied):
            try:
                Path(change['path']).write_text(change['before'] + '\n')
            except OSError as rollback_error:
                failures.append(str(rollback_error))
        detail = f' (rollback errors: {"; ".join(failures)})' if failures else ''
        raise TuningError(f'Apply failed, restored changes already made{detail}: {exc}') from exc
    return applied


def apply_managed(changes, state_path=RUNTIME_STATE):
    from .configuration import read_yaml, write_yaml_private

    boot_id = read(Path('/proc/sys/kernel/random/boot_id'))
    if not boot_id:
        raise TuningError('Cannot identify the current boot. Runtime changes were not applied.')
    state_path = Path(state_path)
    if state_path.is_symlink():
        raise TuningError(f'Runtime restore journal must not be a symlink: {state_path}')
    previous = None
    if state_path.exists():
        previous = read_yaml(state_path)
        if not isinstance(previous, dict) or not isinstance(previous.get('changes'), dict) or not previous.get('boot_id'):
            raise TuningError('Runtime restore journal has an invalid schema. Inspect it before applying more settings.')
    previous = previous if previous and previous.get('boot_id') == boot_id else {'boot_id': boot_id, 'changes': {}}
    if not changes:
        return []
    state = {'boot_id': boot_id, 'changes': dict(previous['changes'])}
    prepared = []
    for change in changes:
        current = Path(change['path']).read_text().strip()
        if change.get('current') is not None and current != change['current']:
            raise TuningError(f'Current value changed since preview for {change["path"]}: '
                               f'expected {change["current"]}, read {current}')
        item = dict(change, current=current)
        prior = previous['changes'].get(item['path'])
        before = prior['before'] if prior else current
        state['changes'][item['path']] = {**item, 'before': before, 'after': item['desired']}
        prepared.append(item)
    state_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if state_path.parent.is_symlink():
        raise TuningError(f'Runtime journal directory must not be a symlink: {state_path.parent}')
    os.chmod(state_path.parent, 0o700)
    try:
        write_yaml_private(state_path, state)
    except (OSError, ValueError) as exc:
        raise TuningError(f'Could not save the runtime restore journal. No host values were changed: {exc}') from exc
    try:
        applied = apply_changes(prepared)
    except (OSError, TuningError):
        for item in prepared:
            actual = read(Path(item['path']))
            if actual == item['current']:
                prior = previous['changes'].get(item['path'])
                if prior:
                    state['changes'][item['path']] = prior
                else:
                    state['changes'].pop(item['path'], None)
        if state['changes']:
            write_yaml_private(state_path, state)
        else:
            state_path.unlink(missing_ok=True)
        raise
    for item in applied:
        if state['changes'][item['path']]['before'] == item['after']:
            state['changes'].pop(item['path'], None)
    if state['changes']:
        write_yaml_private(state_path, state)
    else:
        state_path.unlink(missing_ok=True)
    return applied


def rollback_runtime(state_path=RUNTIME_STATE):
    from .configuration import read_yaml, write_yaml_private

    state_path = Path(state_path)
    if not state_path.exists():
        return {'restored': [], 'conflicts': [], 'status': 'No Robot-RT runtime changes to restore'}
    state = read_yaml(state_path)
    boot_id = read(Path('/proc/sys/kernel/random/boot_id'))
    if not isinstance(state, dict) or not isinstance(state.get('changes'), dict) or not boot_id:
        raise TuningError('Runtime restore journal or current boot identity is invalid')
    if state.get('boot_id') != boot_id:
        state_path.unlink(missing_ok=True)
        return {'restored': [], 'conflicts': [], 'status': 'Discarded runtime state from a previous boot'}
    interfaces = []
    if any(change.get('irq') is not None for change in state.get('changes', {}).values()):
        from .hardware import network_devices
        interfaces = network_devices()
    restored, conflicts = [], []
    for path_string, change in reversed(list(state.get('changes', {}).items())):
        path = Path(path_string)
        if change.get('irq') is not None:
            identity = change.get('identity', {})
            identity_fields = {'permanent_mac': 'permanent_mac', 'pci_address': 'pci_address',
                               'device_path': 'device_path', 'vendor_id': 'vendor_id', 'device_id': 'device_id'}
            device = next((item for item in interfaces
                           if any(identity.get(field) for field in identity_fields) and
                           all(not identity.get(field) or
                               str(item.get(target)).lower() == str(identity[field]).lower()
                               for field, target in identity_fields.items())),
                          None)
            current_irq = next((item for item in device['irqs'] if item['irq'] == change['irq']), None) if device else None
            if not current_irq or Path(current_irq['affinity_path']) != path:
                conflicts.append({'path': path_string, 'reason': 'IRQ no longer belongs to the bound device'})
                continue
        try:
            current = path.read_text().strip()
            if current != change['after']:
                conflicts.append({'path': path_string, 'reason': f'Current value drifted to {current}'})
                continue
            path.write_text(change['before'] + '\n')
            actual = path.read_text().strip()
            if actual != change['before']:
                conflicts.append({'path': path_string, 'reason': f'Could not verify restored value {actual}'})
                continue
            if change.get('effective_path'):
                effective = read(Path(change['effective_path']))
                if not effective or cpu_set(effective) - cpu_set(change['before']):
                    conflicts.append({'path': path_string, 'reason': f'Effective restored affinity is {effective}'})
                    continue
            restored.append(path_string)
            state['changes'].pop(path_string)
        except OSError as exc:
            conflicts.append({'path': path_string, 'reason': str(exc)})
    if state['changes']:
        write_yaml_private(state_path, state)
    else:
        state_path.unlink(missing_ok=True)
    return {'restored': restored, 'conflicts': conflicts,
            'status': 'Restored Robot-RT runtime values' if not conflicts else 'Some values need review'}


def require_root():
    if os.geteuid() != 0:
        raise TuningError('This operation requires administrator privileges. Run it with sudo.')


@contextmanager
def configuration_lock():
    lock_path = Path('/run/lock/robotrt.lock')
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open('w') as lock_file:
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        yield


def install():
    require_root()
    try:
        import ruamel.yaml
    except ImportError as exc:
        raise TuningError('Install Python dependencies first with `python3 -m pip install -r requirements.txt`.') from exc
    install_root = Path('/usr/local/lib/robot-rt')
    package_dir = install_root / 'robot_rt_tool'
    package_dir.mkdir(parents=True, exist_ok=True)
    source = Path(__file__).resolve()
    atomic_write(package_dir / 'app.py', source.read_text())
    for module in ('configuration.py', 'hardware.py', 'tui.py'):
        module_source = source.parent / module
        atomic_write(package_dir / module, module_source.read_text())
    source_configs = source.parent.parent / 'configs'
    if source_configs.exists():
        for source_path in source_configs.rglob('*'):
            if source_path.is_file():
                destination = install_root / source_path.relative_to(source_configs.parent)
                if not destination.exists():
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(source_path, destination)
    atomic_write(package_dir / '__init__.py', '"""Installed Robot-RT package."""\n')
    yaml_package = Path(ruamel.yaml.__file__).resolve().parent
    shutil.copytree(yaml_package, install_root / 'ruamel/yaml', dirs_exist_ok=True)
    launcher = Path('/usr/local/bin/robotrt')
    launcher_content = (f'#!{sys.executable}\nimport sys\n'
                        f'sys.path.insert(0, {str(install_root)!r})\n'
                        'from robot_rt_tool.app import main\nraise SystemExit(main())\n')
    atomic_write(launcher, launcher_content, 0o755)
    return {'launcher': str(launcher), 'package': str(install_root), 'status': 'installed'}


def persist(desired, config=Path('/etc/robotrt/active.yaml'), unit=UNIT, systemctl='systemctl'):
    require_root()
    build_plan(desired, detect())
    config = Path(config)
    if config != Path('/etc/robotrt/active.yaml'):
        raise TuningError('Persistent configuration must be stored at /etc/robotrt/active.yaml')
    if not Path('/usr/local/bin/robotrt').is_file() or not Path('/usr/local/lib/robot-rt/robot_rt_tool/app.py').is_file():
        raise TuningError('Robot-RT is not installed. Run `sudo robotrt install` before persisting settings.')
    from .configuration import write_yaml_private

    previous_unit = unit.read_text() if unit.exists() else None
    if previous_unit is not None and '# Managed by Robot-RT' not in previous_unit:
        raise TuningError(f'Refusing to overwrite an unmanaged systemd unit: {unit}')
    config.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if config.parent.is_symlink():
        raise TuningError(f'Active configuration directory must not be a symlink: {config.parent}')
    os.chmod(config.parent, 0o700)
    previous_config = config.read_text() if config.exists() else None
    if previous_config is not None:
        atomic_write(config.with_suffix(config.suffix + '.bak'), previous_config, 0o600,
                     preserve_mode=False)
    write_yaml_private(config, desired)
    launcher = Path('/usr/local/bin/robotrt')
    content = ('[Unit]\nDescription=Apply Robot-RT host configuration\nAfter=systemd-udev-settle.service\n'
               'Wants=systemd-udev-settle.service\n\n[Service]\nType=oneshot\n'
               f'# Managed by Robot-RT\nExecStart={program} apply --persisted\n'
               'RemainAfterExit=yes\n\n'
               '[Install]\nWantedBy=multi-user.target\n')
    try:
        atomic_write(unit, content)
        subprocess.run([systemctl, 'daemon-reload'], check=True, capture_output=True, text=True)
        subprocess.run([systemctl, 'enable', UNIT_NAME], check=True, capture_output=True, text=True)
    except (OSError, subprocess.SubprocessError):
        if previous_unit is None:
            unit.unlink(missing_ok=True)
        else:
            atomic_write(unit, previous_unit)
        if previous_config is None:
            config.unlink(missing_ok=True)
        else:
            atomic_write(config, previous_config, 0o600, preserve_mode=False)
        subprocess.run([systemctl, 'daemon-reload'], check=False, capture_output=True, text=True)
        raise
    return {'config': str(config), 'unit': str(unit), 'status': 'persisted for next boot'}


def restore(config=CONFIG, unit=UNIT, systemctl='systemctl'):
    require_root()
    runtime = rollback_runtime()
    if runtime['conflicts']:
        raise TuningError(f'Runtime restore has conflicts: {runtime["conflicts"]}')
    if unit.exists():
        if '# Managed by Robot-RT' not in unit.read_text():
            raise TuningError(f'Refusing to remove an unmanaged systemd unit: {unit}')
        subprocess.run([systemctl, 'disable', '--now', UNIT_NAME], check=True, capture_output=True, text=True)
        unit.unlink(missing_ok=True)
        subprocess.run([systemctl, 'daemon-reload'], check=False, capture_output=True, text=True)
    config.unlink(missing_ok=True)
    return {'status': 'Robot-RT managed persistence removed. The program installation remains available.',
            'runtime': runtime}


def uninstall():
    require_root()
    if UNIT.exists():
        raise TuningError('Run `robotrt restore` before uninstalling the program.')
    runtime = rollback_runtime()
    if runtime['conflicts']:
        raise TuningError(f'Runtime restore has conflicts: {runtime["conflicts"]}')
    Path('/usr/local/bin/robotrt').unlink(missing_ok=True)
    shutil.rmtree('/usr/local/lib/robot-rt', ignore_errors=True)
    return {'status': 'Robot-RT program removed'}


def print_json(value):
    print(json.dumps(_explicit_unknown(value), indent=2))


def _explicit_unknown(value):
    if value is None:
        return 'unknown'
    if isinstance(value, dict):
        return {key: _explicit_unknown(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_explicit_unknown(item) for item in value]
    return value


def run(args):
    from .configuration import ConfigurationManager, read_yaml, validate_profile, write_yaml
    from .hardware import inventory

    workspace = Path(args.workspace).resolve()
    if not getattr(args, 'persisted', False) and PACKAGE_ROOT == Path('/usr/local/lib/robot-rt') and workspace == CONFIG.resolve():
        installed_profiles = PACKAGE_ROOT / 'configs'
        for source in installed_profiles.rglob('*'):
            if source.is_file():
                destination = workspace / source.relative_to(installed_profiles)
                if not destination.exists():
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(source, destination)
    manager = ConfigurationManager(workspace)
    report = detect()
    if args.command == 'detect':
        print_json(report)
        if args.inventory:
            write_yaml(args.inventory, inventory(report))
        return 0
    if args.command == 'status':
        result = {'host': report['host'], 'kernel': report['kernel'], 'topology': report['topology'],
                  'policies': report['policies'], 'turbo': report['turbo'], 'interfaces': report['interfaces'],
                  'persisted': args.active.exists()}
        if args.profile:
            desired = manager.resolve(args.profile)
            result['desired'] = desired['tuning']
            result['sources'] = desired['sources']
            changes = build_plan(desired, report)
            result['items'] = []
            for change in changes:
                if change.get('effective_before') not in (None, change['desired']):
                    status = 'Drifted'
                elif change['current'] == change['desired']:
                    status = 'Applied'
                else:
                    status = 'Modified'
                result['items'].append({**change, 'status': status, 'persisted': False})
            result['pending'] = [item for item in result['items'] if item['status'] != 'Applied']
            active = read_yaml(args.active) if args.active.exists() else None
            result['persisted_matches_profile'] = bool(active and _same_resolved(active, desired))
            for item in result['items']:
                item['persisted'] = result['persisted_matches_profile']
        print_json(result)
        return 0
    if args.command == 'config':
        if args.action == 'list':
            print_json({kind: [str(path.relative_to(workspace)) for path in paths]
                        for kind, paths in manager.profiles().items()})
        elif args.action == 'validate':
            if args.profile:
                profile_path = manager.ensure_workspace_path(args.profile)
                profile = validate_profile(read_yaml(profile_path), profile_path)
                if profile['kind'] == 'host':
                    manager.resolve(profile_path)
                print_json({'valid': True, 'kind': profile['kind']})
            else:
                result = manager.validate_workspace()
                print_json(result)
                return int(bool(result['errors']))
        elif args.action == 'resolve':
            resolved = manager.resolve(args.profile)
            resolved['hardware'] = inventory(report)
            resolved['plan'] = build_plan(resolved, report)
            output = args.output or (workspace / 'resolved' / f'{resolved["metadata"]["name"]}.yaml')
            if args.output and not output.is_absolute():
                output = workspace / output
            write_yaml(output, resolved)
            print_json({'output': str(output), 'resolved': resolved})
        elif args.action == 'show':
            profile_path = manager.ensure_workspace_path(args.profile)
            profile = validate_profile(read_yaml(profile_path), profile_path)
            print_json(profile if profile['kind'] == 'generic' else manager.resolve(profile_path))
        elif args.action == 'import':
            profile = validate_profile(read_yaml(args.file), args.file)
            destination = manager.ensure_workspace_path(args.destination)
            required_dir = 'generic' if profile['kind'] == 'generic' else 'hosts'
            if destination.parent.name != required_dir or destination.suffix not in {'.yaml', '.yml'}:
                raise TuningError(f'Imported {profile["kind"]} profiles must be saved as YAML in {required_dir}/')
            destination.parent.mkdir(parents=True, exist_ok=True)
            previous = destination.read_text() if destination.exists() else None
            write_yaml(destination, profile)
            try:
                if profile['kind'] == 'host':
                    manager.resolve(destination)
            except (TuningError, OSError, ValueError):
                if previous is None:
                    destination.unlink(missing_ok=True)
                else:
                    atomic_write(destination, previous)
                raise
        elif args.action == 'export':
            profile_path = manager.ensure_workspace_path(args.profile)
            source = validate_profile(read_yaml(profile_path), profile_path)
            write_yaml(args.output, source)
        elif args.action == 'diff':
            resolved = manager.resolve(args.profile)
            print_json({'changes': build_plan(resolved, report), 'sources': resolved['sources'],
                        'warnings': _plan_warnings(report, resolved, args.active)})
        elif args.action == 'set':
            profile_path = manager.ensure_workspace_path(args.profile)
            profile = validate_profile(read_yaml(profile_path), profile_path)
            keys = args.key.split('.')
            if not keys or keys[0] != 'tuning':
                raise TuningError('Settings must use a tuning.* field path')
            parent = profile.setdefault('tuning', {})
            for key in keys[1:-1]:
                if not isinstance(parent, dict):
                    raise TuningError(f'Cannot edit through non-mapping field {key}')
                parent = parent.setdefault(key, {})
            if not isinstance(parent, dict):
                raise TuningError('Cannot edit a value inside a non-mapping setting')
            parent[keys[-1]] = _parse_scalar(args.value)
            validate_profile(profile, profile_path)
            write_yaml(profile_path, profile)
            if profile['kind'] == 'generic':
                print('Saved shared policy. Hosts must explicitly validate and apply it.')
        elif args.action == 'bind':
            profile_path = manager.ensure_workspace_path(args.profile)
            profile = validate_profile(read_yaml(profile_path), profile_path)
            if profile['kind'] != 'host':
                raise TuningError('Device bindings can only be saved in a host profile')
            interface = next((item for item in report['interfaces'] if item['name'] == args.interface), None)
            if not interface:
                raise TuningError(f'No wired interface named {args.interface!r} was detected')
            identity = {field: interface[field] for field in
                        ('permanent_mac', 'pci_address', 'device_path', 'vendor_id', 'device_id')
                        if interface.get(field)}
            if not any(identity.get(key) for key in ('permanent_mac', 'pci_address', 'device_path')):
                raise TuningError('Detected NIC has no stable device identity available for binding')
            profile.setdefault('bindings', {}).setdefault('interfaces', {})[args.role] = identity
            write_yaml(profile_path, profile)
        elif args.action == 'new':
            destination_dir = workspace / ('generic' if args.kind == 'generic' else 'hosts')
            destination = destination_dir / f'{args.name}.yaml'
            if destination.exists():
                raise TuningError(f'Profile already exists: {destination}')
            profile = {'schema_version': 1, 'kind': args.kind,
                       'metadata': {'name': args.name, 'description': 'Robot-RT profile'}}
            if args.kind == 'host':
                profile['extends'] = args.extends
                profile['bindings'] = {'interfaces': {}}
            profile['tuning'] = {}
            validate_profile(profile, destination)
            write_yaml(destination, profile)
            print(destination)
        elif args.action == 'migrate-json':
            legacy = json.loads(args.file.read_text())
            if legacy.get('version') != 1:
                raise TuningError('Unsupported legacy JSON configuration version')
            unknown = set(legacy) - {'version', 'cpus', 'governor', 'turbo_disabled'}
            if unknown:
                raise TuningError(f'Legacy JSON contains unsupported fields: {", ".join(sorted(unknown))}')
            name = _profile_name(args.name)
            destination = workspace / 'hosts' / f'{name}.yaml'
            if destination.exists():
                raise TuningError(f'Profile already exists: {destination}')
            tuning = {'power': {}}
            if legacy.get('governor') is not None:
                tuning['power']['governor'] = legacy['governor']
            if legacy.get('cpus'):
                tuning['power']['cpus'] = sorted(cpu_set(legacy['cpus']))
            if legacy.get('turbo_disabled') is not None:
                if type(legacy['turbo_disabled']) is not bool:
                    raise TuningError('Legacy turbo_disabled value must be boolean')
                tuning['power']['turbo'] = 'disabled' if legacy['turbo_disabled'] else 'enabled'
            profile = {'schema_version': 1, 'kind': 'host',
                       'metadata': {'name': name, 'description': 'Migrated from legacy Robot-RT JSON'},
                       'extends': 'generic/baseline.yaml', 'bindings': {'interfaces': {}}, 'tuning': tuning}
            validate_profile(profile, destination)
            write_yaml(destination, profile)
            print(destination)
        return 0
    if args.command in {'preview', 'apply', 'persist'}:
        if args.persisted:
            desired = read_yaml(args.active)
            if desired.get('kind') != 'resolved':
                raise TuningError('Active system configuration is not a resolved profile')
        else:
            if not args.profile:
                raise TuningError(f'{args.command} requires --profile HOST_PROFILE')
            desired = manager.resolve(args.profile)
        try:
            changes = build_plan(desired, report)
        except TuningError as initial_error:
            retryable = ('No device-associated' in str(initial_error) or
                         'must match exactly one detected device' in str(initial_error) or
                         'effective affinity cannot be read' in str(initial_error))
            if not args.persisted or not retryable:
                raise
            deadline = time.monotonic() + 15
            while True:
                if time.monotonic() >= deadline:
                    raise initial_error
                time.sleep(1)
                report = detect()
                try:
                    changes = build_plan(desired, report)
                    break
                except TuningError as retry_error:
                    retryable = ('No device-associated' in str(retry_error) or
                                 'must match exactly one detected device' in str(retry_error) or
                                 'effective affinity cannot be read' in str(retry_error))
                    if not retryable:
                        raise
        if args.command == 'preview':
            print_json({'changes': changes, 'sources': desired.get('sources', {}),
                        'warnings': _plan_warnings(report, desired, args.active)})
        elif args.command == 'apply':
            if not args.dry_run:
                require_root()
            with configuration_lock():
                applied = apply_changes(changes, args.dry_run) if args.dry_run else apply_managed(changes)
                warnings = _plan_warnings(report, desired, args.active)
                print_json({'changes': applied, 'warnings': warnings,
                            'persisted_matches_profile': args.active.exists() and
                            _same_resolved(read_yaml(args.active), desired)})
        else:
            require_root()
            resolved = dict(desired)
            resolved.pop('source_files', None)
            resolved.pop('hardware', None)
            resolved.pop('plan', None)
            with configuration_lock():
                print_json(persist(resolved, args.active))
        return 0
    if args.command == 'restore':
        with configuration_lock():
            print_json(restore(args.active))
        return 0
    if args.command == 'rollback':
        require_root()
        with configuration_lock():
            result = rollback_runtime()
        print_json(result)
        return int(bool(result['conflicts']))
    if args.command == 'install':
        with configuration_lock():
            print_json(install())
        return 0
    if args.command == 'uninstall':
        with configuration_lock():
            print_json(uninstall())
        return 0
    if args.command == 'tui':
        from .tui import tui
        return curses.wrapper(tui, workspace)
    return 0


def _plan_warnings(report, desired=None, active_path=None):
    warnings = []
    if report.get('irqbalance_running'):
        warnings.append('irqbalance is running and may later change IRQ affinities.')
    if any(irq.get('shared') is None for interface in report['interfaces'] for irq in interface['irqs']):
        warnings.append('Shared-IRQ ownership cannot be verified for every MSI/MSI-X vector.')
    for role in (desired or {}).get('tuning', {}).get('irq', {}).get('interfaces', {}):
        identity = (desired or {}).get('bindings', {}).get('interfaces', {}).get(role, {})
        if any(interface['default_route'] and interface['pci_address'] == identity.get('pci_address')
               for interface in report['interfaces']):
            warnings.append(f'Network role {role!r} carries a default route. IRQ changes can affect management traffic.')
    if active_path and Path(active_path).exists():
        from .configuration import read_yaml
        active = read_yaml(active_path)
        if desired and not _same_resolved(active, desired):
            warnings.append('A different Robot-RT profile is persisted and will be restored at the next boot.')
    return warnings


def _same_resolved(left, right):
    return (left.get('kind') == right.get('kind') == 'resolved' and
            left.get('metadata') == right.get('metadata') and left.get('bindings') == right.get('bindings') and
            left.get('tuning') == right.get('tuning'))


def _profile_name(value):
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,63}', value) or value in {'.', '..'}:
        raise TuningError('Profile names may contain only letters, numbers, dot, underscore and hyphen')
    return value


def _parse_scalar(value):
    if value == 'preserve':
        return value
    if value == 'true':
        return True
    if value == 'false':
        return False
    if re.fullmatch(r'\d+', value):
        return int(value)
    return value


def parser():
    result = argparse.ArgumentParser(prog='robotrt', description='Configure and persist Linux robot-host settings')
    result.add_argument('--workspace', type=Path, default=CONFIG, help='configuration workspace directory')
    result.set_defaults(active=Path('/etc/robotrt/active.yaml'))
    commands = result.add_subparsers(dest='command')
    commands.add_parser('tui', help='open the interactive terminal interface')
    commands.add_parser('install', help='install the robotrt launcher and runtime modules')
    commands.add_parser('uninstall', help='remove the program after restoring persistence')
    detect_parser = commands.add_parser('detect', help='read host, kernel, CPU, power and network capabilities')
    detect_parser.add_argument('--inventory', type=Path, help='save detected hardware as YAML')
    status_parser = commands.add_parser('status', help='show current host status')
    status_parser.add_argument('--profile', type=Path)
    config = commands.add_parser('config', help='manage YAML profiles')
    config_actions = config.add_subparsers(dest='action', required=True)
    config_actions.add_parser('list', help='list generic and host profiles')
    new_profile = config_actions.add_parser('new', help='create a generic or host profile')
    new_profile.add_argument('kind', choices=('generic', 'host'))
    new_profile.add_argument('name')
    new_profile.add_argument('--extends', default='generic/baseline.yaml')
    for action in ('show', 'validate', 'resolve', 'diff'):
        sub = config_actions.add_parser(action)
        sub.add_argument('profile', nargs='?' if action == 'validate' else None, type=Path)
        if action == 'resolve':
            sub.add_argument('--output', type=Path)
    imp = config_actions.add_parser('import')
    imp.add_argument('file', type=Path)
    imp.add_argument('destination', type=Path)
    exp = config_actions.add_parser('export')
    exp.add_argument('profile', type=Path)
    exp.add_argument('output', type=Path)
    edit = config_actions.add_parser('set', help='edit a tuning value and retain YAML comments')
    edit.add_argument('profile', type=Path)
    edit.add_argument('key')
    edit.add_argument('value')
    bind = config_actions.add_parser('bind', help='bind a host-profile role to a detected interface')
    bind.add_argument('profile', type=Path)
    bind.add_argument('role')
    bind.add_argument('interface')
    migrate = config_actions.add_parser('migrate-json', help='convert a legacy Robot-RT v1 JSON config to a Host Profile')
    migrate.add_argument('file', type=Path)
    migrate.add_argument('name')
    preview = commands.add_parser('preview', help='validate and preview a host profile')
    preview.add_argument('--profile', type=Path)
    apply_parser = commands.add_parser('apply', help='apply selected runtime settings')
    apply_parser.add_argument('--profile', type=Path)
    apply_parser.add_argument('--dry-run', action='store_true')
    apply_parser.add_argument('--persisted', action='store_true', help=argparse.SUPPRESS)
    persist_parser = commands.add_parser('persist', help='persist a resolved host profile for boot')
    persist_parser.add_argument('--profile', type=Path)
    commands.add_parser('restore', help='remove Robot-RT managed persistence')
    commands.add_parser('rollback', help='restore runtime settings changed by Robot-RT this boot')
    for name in ('preview', 'apply', 'persist'):
        sub = next(item for item in commands.choices.values() if item.prog.endswith(' ' + name))
        sub.set_defaults(profile=None, persisted=False, dry_run=False)
    return result


def main():
    args = parser().parse_args()
    args.command = args.command or 'tui'
    try:
        return run(args)
    except (OSError, ValueError, json.JSONDecodeError, TuningError, subprocess.SubprocessError) as exc:
        print(f'robotrt: {exc}', file=sys.stderr)
        return 1

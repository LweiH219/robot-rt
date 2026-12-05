"""Keyboard-first TUI for host inspection and YAML profile workflows."""

import curses
import json
from pathlib import Path
import subprocess

from .app import (TuningError, _explicit_unknown, _profile_name, apply_managed, build_plan, configuration_lock,
                  cpu_set, detect, format_cpu_list, persist, require_root, _plan_warnings)
from .configuration import ConfigurationManager


def tui(screen, workspace):
    curses.curs_set(0)
    screen.keypad(True)
    sections = ['Overview', 'CPU', 'Power', 'Profiles']
    section, cursor = 0, 0
    message = '←/→ module  ↑/↓ select  r refresh  c create  g governor  t turbo  u governor CPUs  i IRQ CPUs  n NIC  m import  e export  p preview  a apply  s persist  q quit'
    report = detect()
    while True:
        screen.erase()
        height, width = screen.getmaxyx()
        screen.addnstr(0, 0, 'Robot-RT   Detect · Configure · Persist', max(0, width - 1), curses.A_BOLD)
        screen.addnstr(1, 0, f"{report['host']}  {report['architecture']}  {report['system']}  kernel {report['kernel']}",
                       max(0, width - 1))
        for index, name in enumerate(sections):
            screen.addnstr(3, index * 14, f"[{name}]" if index == section else f" {name} ", 13,
                           curses.A_REVERSE if index == section else curses.A_NORMAL)
        rows = []
        manager = __import__('robot_rt_tool.configuration', fromlist=['ConfigurationManager']).ConfigurationManager(workspace)
        profiles = manager.profiles()
        profile_paths = profiles['generic'] + profiles['hosts']
        if section == 0:
            rows = [f"Kernel PREEMPT_RT: {'yes' if report['preempt_rt'] else 'no'}",
                    f"Online CPUs: {sum(row['online'] for row in report['topology'])}",
                    f"CPUFreq policies: {len(report['policies'])}",
                    f"Configuration workspace: {workspace}",
                    f"Isolated CPUs: {format_cpu_list(set(report['isolated_cpus'])) if report['isolated_cpus'] else 'none'}",
                    f"Ethernet interfaces: {len(report['interfaces'])}"]
            for interface in report['interfaces']:
                irq_detail = ', '.join(f"{irq['irq']} {irq['current'] or 'unknown'}→"
                                       f"{irq['effective'] or 'unknown'} {irq['label']}"
                                       for irq in interface['irqs']) or 'unknown'
                rows.append(f"{interface['name']} {interface['permanent_mac'] or interface['mac']} "
                            f"{interface['pci_address'] or 'PCI unknown'} {interface['driver'] or 'driver unknown'} "
                            f"IRQs {irq_detail}")
        elif section == 1:
            rows = [f"CPU{row['cpu']} {row['type'] or 'core type unknown'} package {row['package']} core {row['core']} "
                    f"siblings {','.join(map(str, row['siblings']))} NUMA {row['numa_nodes'] or 'unknown'} "
                    f"{'isolated' if row['cpu'] in report['isolated_cpus'] else 'housekeeping'} "
                    f"{'online' if row['online'] else 'offline'} {'available' if row['allowed'] else 'outside affinity'}"
                    for row in report['topology']]
            rows.insert(0, 'Topology, SMT siblings, core type and kernel isolation are read from the host.')
        elif section == 2:
            governors = sorted({value for policy in report['policies'] for value in policy['available']})
            rows = [f"Governor available: {', '.join(governors) or 'unsupported'}",
                    f"Intel Turbo control: {report['turbo']['intel_no_turbo'] or 'unsupported'}",
                    f"PREEMPT_RT: {'available' if report['preempt_rt'] else 'not detected'}"]
        elif section == 3:
            rows = [f'{path.name}  ({path})' for path in profile_paths]
            rows.insert(0, f"Generic profiles: {len(profiles['generic'])}   Host profiles: {len(profiles['hosts'])}")
            selected_index = min(max(cursor - 1, 0), len(profile_paths) - 1) if profile_paths else -1
            if selected_index >= 0 and profile_paths[selected_index] in profiles['hosts']:
                try:
                    resolved = manager.resolve(profile_paths[selected_index])
                    for field, source in resolved['sources'].items():
                        value = resolved['tuning']
                        for key in field.split('.')[1:]:
                            value = value[key]
                        rows.append(f'{field.removeprefix("tuning."):<40} {str(value):<18} {source}')
                except (OSError, TuningError, ValueError):
                    pass
        for index, row in enumerate(rows[:max(0, height - 7)]):
            screen.addnstr(5 + index, 2, row, max(0, width - 4),
                           curses.A_REVERSE if index == cursor else curses.A_NORMAL)
        screen.addnstr(max(0, height - 2), 0, message[:max(0, width - 1)], max(0, width - 1))
        screen.refresh()
        key = screen.getch()
        if key in (ord('q'), 27):
            return 0
        if key == ord('r'):
            report = detect()
            message = 'Host capabilities refreshed.'
        if key in (curses.KEY_LEFT, curses.KEY_RIGHT):
            section = (section + (1 if key == curses.KEY_RIGHT else -1)) % len(sections)
            cursor = 0
        elif key in (curses.KEY_UP, curses.KEY_DOWN):
            cursor = max(0, cursor + (1 if key == curses.KEY_DOWN else -1))
        elif key in (ord('p'), ord('a'), ord('s')):
            if section != 3 or not profile_paths:
                message = 'Select a host profile in Profiles first.'
            else:
                try:
                    selected_profile = profile_paths[min(max(cursor - 1, 0), len(profile_paths) - 1)]
                    if selected_profile in profiles['generic']:
                        raise TuningError('Select a Host Profile to preview, apply, or persist.')
                    desired = manager.resolve(selected_profile)
                    changes = build_plan(desired, report)
                    if key == ord('p'):
                        message = json.dumps(_explicit_unknown({'changes': changes, 'sources': desired['sources'],
                                              'warnings': _plan_warnings(report, desired,
                                                                         Path('/etc/robotrt/active.yaml'))}),
                                             ensure_ascii=False)
                    elif key == ord('a'):
                        require_root()
                        with configuration_lock():
                            message = f"Applied {len(apply_managed(changes))} change(s)"
                    else:
                        require_root()
                        desired.pop('source_files', None)
                        with configuration_lock():
                            message = str(persist(desired, Path('/etc/robotrt/active.yaml')))
                except (OSError, subprocess.SubprocessError, TuningError, ValueError) as exc:
                    message = str(exc)
        elif key in (ord('g'), ord('t'), ord('u'), ord('i'), ord('n')) and section == 3 and profile_paths:
            from .configuration import read_yaml, validate_profile, write_yaml

            selected_profile = profile_paths[min(max(cursor - 1, 0), len(profile_paths) - 1)]
            try:
                profile = validate_profile(read_yaml(selected_profile), selected_profile)
                if key == ord('g'):
                    choices = sorted({value for policy in report['policies'] for value in policy['available']})
                    value = _select_item(screen, 'Select CPU Governor', [*choices, 'preserve'])
                    if value:
                        profile.setdefault('tuning', {}).setdefault('power', {})['governor'] = value
                elif key == ord('t'):
                    value = _select_item(screen, 'Turbo preference', ['enabled', 'disabled', 'preserve'])
                    if value:
                        profile.setdefault('tuning', {}).setdefault('power', {})['turbo'] = value
                elif key == ord('u') and profile['kind'] == 'host':
                    initial = profile.get('tuning', {}).get('power', {}).get('cpus', [])
                    selected = _select_cpus(screen, report['topology'], initial)
                    if selected is not None:
                        if selected:
                            profile.setdefault('tuning', {}).setdefault('power', {})['cpus'] = format_cpu_list(selected)
                        else:
                            profile.get('tuning', {}).get('power', {}).pop('cpus', None)
                elif key == ord('i') and profile['kind'] == 'host':
                    irq_profiles = profile.get('tuning', {}).get('irq', {}).get('interfaces', {})
                    role = next(iter(profile.get('bindings', {}).get('interfaces', {})), 'ethercat')
                    initial = irq_profiles.get(role, {}).get('affinity', {}).get('cpus', [])
                    selected = _select_cpus(screen, report['topology'], initial)
                    if selected is not None:
                        profile.setdefault('tuning', {}).setdefault('irq', {}).setdefault('interfaces', {}).setdefault(
                            role, {}).setdefault('affinity', {'mode': 'all'})['cpus'] = format_cpu_list(selected)
                elif key == ord('n') and profile['kind'] == 'host':
                    choices = [f"{item['name']}  {item['permanent_mac'] or item['mac']}  "
                               f"{item['pci_address'] or 'PCI unknown'}  {item['driver'] or 'driver unknown'}"
                               for item in report['interfaces']]
                    selected_nic = _select_item(screen, 'Bind detected network interface', choices)
                    nic = report['interfaces'][choices.index(selected_nic)] if selected_nic in choices else None
                    if nic:
                        identity = {field: nic[field] for field in
                                    ('permanent_mac', 'pci_address', 'device_path', 'vendor_id', 'device_id')
                                    if nic.get(field)}
                        role = next(iter(profile.get('bindings', {}).get('interfaces', {})), 'ethercat')
                        profile.setdefault('bindings', {}).setdefault('interfaces', {})[role] = identity
                validate_profile(profile, selected_profile)
                write_yaml(selected_profile, profile)
                message = ('Saved shared Generic Profile. Referencing hosts must explicitly validate and apply it.'
                           if profile['kind'] == 'generic' else f'Saved Host Profile {selected_profile.name}.')
            except (OSError, TuningError, ValueError) as exc:
                message = str(exc)
        elif key == ord('c') and section == 3:
            try:
                kind = _prompt(screen, 'Create generic or host profile: ').lower()
                if kind not in {'generic', 'host'}:
                    raise TuningError('Enter generic or host')
                name = _profile_name(_prompt(screen, 'Profile name: '))
                destination = Path(workspace) / ('generic' if kind == 'generic' else 'hosts') / f'{name}.yaml'
                if destination.exists():
                    raise TuningError(f'Profile already exists: {destination}')
                profile = {'schema_version': 1, 'kind': kind,
                           'metadata': {'name': name, 'description': 'Robot-RT profile'}, 'tuning': {}}
                if kind == 'host':
                    choices = profiles['generic']
                    selected_generic = _select_item(screen, 'Select Generic Profile', [path.name for path in choices])
                    if selected_generic is None:
                        continue
                    generic_path = next(path for path in choices if path.name == selected_generic)
                    profile['extends'] = str(generic_path.relative_to(Path(workspace)))
                    profile['bindings'] = {'interfaces': {}}
                from .configuration import validate_profile, write_yaml
                validate_profile(profile, destination)
                write_yaml(destination, profile)
                message = f'Created {destination}'
            except (OSError, TuningError, ValueError) as exc:
                message = str(exc)
        elif key in (ord('m'), ord('e')) and section == 3:
            try:
                from .configuration import read_yaml, validate_profile, write_yaml

                if key == ord('m'):
                    source = Path(_prompt(screen, 'YAML profile to import: ')).expanduser()
                    profile = validate_profile(read_yaml(source), source)
                    destination_dir = Path(workspace) / ('generic' if profile['kind'] == 'generic' else 'hosts')
                    destination = destination_dir / source.name
                    if destination.exists():
                        raise TuningError(f'Profile already exists: {destination}')
                    write_yaml(destination, profile)
                    if profile['kind'] == 'host':
                        try:
                            manager.resolve(destination)
                        except (TuningError, OSError, ValueError):
                            destination.unlink(missing_ok=True)
                            raise
                    message = f'Imported {destination}'
                elif profile_paths:
                    selected_profile = profile_paths[min(max(cursor - 1, 0), len(profile_paths) - 1)]
                    destination = Path(_prompt(screen, 'Export YAML to: ')).expanduser()
                    write_yaml(destination, read_yaml(selected_profile))
                    message = f'Exported {destination}'
            except (OSError, TuningError, ValueError) as exc:
                message = str(exc)
        elif key in (10, 13, curses.KEY_ENTER):
            try:
                if section == 1:
                    message = 'CPU topology is read-only. Edit CPU sets in a Host Profile YAML.'
                elif section == 2:
                    message = 'Power capabilities are shown here. Save desired values in a Generic or Host Profile.'
                elif section == 3 and profile_paths:
                    selected_profile = profile_paths[min(max(cursor - 1, 0), len(profile_paths) - 1)]
                    if selected_profile in profiles['generic']:
                        from .configuration import read_yaml
                        message = json.dumps(read_yaml(selected_profile), ensure_ascii=False, indent=2)
                    else:
                        message = json.dumps(manager.resolve(selected_profile), ensure_ascii=False, indent=2)
            except (OSError, TuningError, ValueError) as exc:
                message = str(exc)


def _prompt(screen, label):
    height, width = screen.getmaxyx()
    y = max(0, height - 3)
    screen.move(y, 0)
    screen.clrtoeol()
    screen.addnstr(y, 0, label, max(0, width - 1))
    curses.echo()
    value = screen.getstr(y, min(len(label), max(0, width - 1)), max(1, width - min(len(label), width - 1) - 1))
    curses.noecho()
    return value.decode(errors='replace').strip()


def _select_item(screen, title, choices):
    if not choices:
        return None
    cursor = 0
    screen.keypad(True)
    while True:
        screen.erase()
        height, width = screen.getmaxyx()
        screen.addnstr(0, 0, title, max(0, width - 1), curses.A_BOLD)
        visible_count = max(1, height - 3)
        start = min(max(0, cursor - visible_count + 1), max(0, len(choices) - visible_count))
        for row, index in enumerate(range(start, min(len(choices), start + visible_count))):
            screen.addnstr(row + 2, 2, choices[index], max(0, width - 4),
                           curses.A_REVERSE if index == cursor else curses.A_NORMAL)
        screen.addnstr(max(0, height - 1), 0, '↑/↓ select  Enter choose  Esc cancel', max(0, width - 1))
        screen.refresh()
        key = screen.getch()
        if key in (27, ord('q')):
            return None
        if key == curses.KEY_UP:
            cursor = (cursor - 1) % len(choices)
        elif key == curses.KEY_DOWN:
            cursor = (cursor + 1) % len(choices)
        elif key in (10, 13, curses.KEY_ENTER):
            return choices[cursor]


def _select_cpus(screen, topology_rows, initial):
    available = [row for row in topology_rows if row['online'] and row['allowed']]
    if not available:
        return None
    try:
        selected = cpu_set(initial) if initial and initial != 'preserve' else {row['cpu'] for row in available}
    except ValueError:
        selected = {row['cpu'] for row in available}
    cursor = 0
    screen.keypad(True)
    while True:
        screen.erase()
        height, width = screen.getmaxyx()
        screen.addnstr(0, 0, 'Select CPUs', max(0, width - 1), curses.A_BOLD)
        visible_count = max(1, height - 3)
        start = min(max(0, cursor - visible_count + 1), max(0, len(available) - visible_count))
        visible = available[start:start + visible_count]
        for row_index, row in enumerate(visible, start=start):
            siblings = ','.join(map(str, row['siblings']))
            label = f"[{'x' if row['cpu'] in selected else ' '}] CPU{row['cpu']} "
            label += f"{row['type'] or 'core type unknown'} core {row['core']} siblings {siblings}"
            screen.addnstr(row_index - start + 2, 2, label, max(0, width - 4),
                           curses.A_REVERSE if row_index == cursor else curses.A_NORMAL)
        screen.addnstr(max(0, height - 1), 0, '↑/↓ move  Space toggle  a select all  Enter save  Esc cancel',
                       max(0, width - 1))
        screen.refresh()
        key = screen.getch()
        if key in (27, ord('q')):
            return None
        if key == curses.KEY_UP:
            cursor = (cursor - 1) % len(available)
        elif key == curses.KEY_DOWN:
            cursor = (cursor + 1) % len(available)
        elif key == ord(' '):
            cpu = available[cursor]['cpu']
            if cpu in selected:
                if len(selected) > 1:
                    selected.remove(cpu)
            else:
                selected.add(cpu)
        elif key == ord('a'):
            selected = {row['cpu'] for row in available}
        elif key in (10, 13, curses.KEY_ENTER):
            return selected



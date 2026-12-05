"""Capability discovery for CPU and PCI Ethernet device resources."""

import os
from pathlib import Path
import platform
import re
import shutil
import stat
import subprocess

from .app import cpu_set, read


def network_devices(sys_root=Path('/sys'), proc_root=Path('/proc')):
    root = sys_root / 'class/net'
    try:
        interrupt_lines = (proc_root / 'interrupts').read_text().splitlines()
    except OSError:
        interrupt_lines = []
    routed = set()
    try:
        routes = (proc_root / 'net/route').read_text().splitlines()[1:]
        routed.update(line.split()[0] for line in routes if len(line.split()) > 3 and line.split()[1] == '00000000')
    except OSError:
        pass
    try:
        for line in (proc_root / 'net/ipv6_route').read_text().splitlines():
            fields = line.split()
            if len(fields) >= 10 and fields[0] == '0' * 32 and fields[1] == '00' and fields[9] != 'lo':
                routed.add(fields[9])
    except OSError:
        pass
    result = []
    try:
        netdevs = sorted(root.iterdir())
    except OSError:
        netdevs = []
    for netdev in netdevs:
        if netdev.name == 'lo' or (netdev / 'wireless').exists() or not (netdev / 'device').exists():
            continue
        device = (netdev / 'device').resolve()
        pci_address = device.name if re.fullmatch(r'[0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-7]', device.name) else None
        driver_link = netdev / 'device/driver'
        driver = driver_link.resolve().name if driver_link.exists() else None
        mac = read(netdev / 'address')
        permanent_mac = None
        ethtool = shutil.which('ethtool')
        firmware = None
        if ethtool:
            try:
                completed = subprocess.run([ethtool, '-P', netdev.name], capture_output=True, text=True,
                                           timeout=2, check=False)
                match = re.search(r'Permanent address:\s*([0-9a-fA-F:]{17})', completed.stdout)
                if completed.returncode == 0 and match and match.group(1) != '00:00:00:00:00:00':
                    permanent_mac = match.group(1).lower()
            except (OSError, subprocess.TimeoutExpired):
                pass
            try:
                completed = subprocess.run([ethtool, '-i', netdev.name], capture_output=True, text=True,
                                           timeout=2, check=False)
                match = re.search(r'^firmware-version:\s*(.+)$', completed.stdout, re.MULTILINE)
                firmware = match.group(1).strip() if match else None
            except (OSError, subprocess.TimeoutExpired):
                pass
        if permanent_mac is None and read(netdev / 'addr_assign_type') == '0':
            permanent_mac = mac
        irq_root = netdev / 'device/msi_irqs'
        irqs = []
        if irq_root.exists():
            try:
                irq_entries = sorted(irq_root.iterdir(), key=lambda item: int(item.name)
                                     if item.name.isdigit() else -1)
            except OSError:
                irq_entries = []
            for entry in irq_entries:
                if not entry.name.isdigit():
                    continue
                irq = int(entry.name)
                label = next((line.split(':', 1)[1].strip() for line in interrupt_lines
                              if re.match(rf'^\s*{irq}:', line)), None)
                requested_path = proc_root / 'irq' / str(irq) / 'smp_affinity_list'
                effective_path = proc_root / 'irq' / str(irq) / 'effective_affinity_list'
                try:
                    requested_mode = stat.S_IMODE(requested_path.stat().st_mode)
                    root_can_write = bool(requested_mode & stat.S_IWUSR) and os.access(requested_path, os.W_OK)
                    user_can_write = bool(requested_mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH))
                    writable = requested_path.exists() and (root_can_write if os.geteuid() == 0 else user_can_write)
                except OSError:
                    writable = False
                debug_info = read(sys_root / 'kernel/debug/irq/irqs' / str(irq)) or ''
                managed = 'IRQD_AFFINITY_MANAGED' in debug_info
                actions_match = re.search(r'^\s*actions:\s*(.*)$', debug_info, re.MULTILINE)
                actions = [item.strip() for item in actions_match.group(1).split(',') if item.strip()] \
                    if actions_match else []
                irqs.append({'irq': irq, 'label': label or 'Unknown',
                             'current': read(requested_path), 'effective': read(effective_path),
                             'writable': writable,
                             'managed': managed if debug_info else None,
                             'shared': len(actions) > 1 if actions_match else None,
                             'actions': actions,
                             'affinity_path': str(requested_path),
                             'effective_path': str(effective_path) if effective_path.exists() else None})
        queues = sorted(path.name for path in (netdev / 'queues').glob('rx-*')) if (netdev / 'queues').exists() else []
        result.append({'name': netdev.name, 'mac': mac, 'permanent_mac': permanent_mac,
                       'pci_address': pci_address, 'device_path': str(device),
                       'vendor_id': read(netdev / 'device/vendor'), 'device_id': read(netdev / 'device/device'),
                       'driver': driver, 'firmware': firmware, 'link': read(netdev / 'operstate'),
                       'default_route': netdev.name in routed,
                       'rx_queues': queues, 'tx_queues': sorted(path.name for path in (netdev / 'queues').glob('tx-*'))
                       if (netdev / 'queues').exists() else [], 'irqs': irqs})
    by_pci = {}
    for interface in result:
        if interface['pci_address']:
            by_pci.setdefault(interface['pci_address'], []).append(interface['name'])
    for interface in result:
        interface['pci_interfaces'] = by_pci.get(interface['pci_address'], [interface['name']])
    return result


def irqbalance_running(proc_root=Path('/proc')):
    for entry in proc_root.glob('[0-9]*/comm'):
        if read(entry) == 'irqbalance':
            return True
    return False


def inventory(report, interfaces=None):
    data = {'schema_version': 1, 'kind': 'inventory',
            'host': {'name': report['host'], 'architecture': report['architecture'],
                     'system': report['system'], 'kernel': report['kernel'],
                     'cpu_model': report.get('cpu_model'), 'cpu_vendor': report.get('cpu_vendor'),
                     'preempt_rt': report['preempt_rt']},
            'topology': report['topology'], 'policies': report['policies'],
            'turbo': report['turbo'], 'irqbalance_running': report.get('irqbalance_running', False),
            'interfaces': interfaces if interfaces is not None else network_devices()}

    def explicit_unknown(value):
        if value is None:
            return 'unknown'
        if isinstance(value, dict):
            return {key: explicit_unknown(item) for key, item in value.items()}
        if isinstance(value, list):
            return [explicit_unknown(item) for item in value]
        return value

    return explicit_unknown(data)

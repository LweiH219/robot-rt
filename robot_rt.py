#!/usr/bin/env python3
"""Plan and apply reversible host tuning for a dedicated EtherCAT interface."""

import argparse
import ipaddress
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time
from uuid import uuid4

from rt_state import Journal, TuningError, boot_id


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


def command(*args):
    result = subprocess.run(args, capture_output=True, text=True, timeout=5,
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

    def napi(self, iface):
        prefix = f'napi/{iface}-'
        return {tid: name for tid, name in self.task_names().items()
                if name.startswith(prefix) and name[len(prefix):].isdecimal()}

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
            'systemctl', 'show', '-p', 'ActiveState', '--value', 'robot-rt-profile.service'
        ).strip() in {'active', 'activating', 'reloading', 'deactivating'}

    def coalesce(self, iface):
        values = {}
        for line in command('ethtool', '-c', iface).splitlines():
            rx = re.fullmatch(r'\s*rx-usecs:\s*(\d+)\s*', line)
            adaptive = re.fullmatch(r'\s*Adaptive RX:\s*(on|off)\s+TX:\s*(?:on|off|n/a)\s*', line)
            if rx:
                values['rx-usecs'] = rx[1]
            if adaptive:
                values['adaptive-rx'] = adaptive[1]
        return values

    def set_coalesce(self, iface, values):
        current = self.coalesce(iface)
        options = [word for key, value in values.items() if current.get(key) != value
                   for word in (key, value)]
        if options:
            command('ethtool', '-C', iface, *options)


def choose_cpus(topology, layout, soem_cpu, net_cpu):
    candidates = {row['cpu']: row for row in topology if row['allowed'] and row['siblings']}

    def explicit(cpu):
        row = candidates.get(cpu)
        if row is None or row['type'] == 'E':
            raise TuningError(f'CPU{cpu} 不可用、拓扑不完整或已识别为 E 核')
        return cpu

    p_cpus = sorted((cpu for cpu, row in candidates.items() if row['type'] == 'P'),
                    key=lambda cpu: (0 in candidates[cpu]['siblings'], cpu))
    if layout == 'shared':
        if soem_cpu is not None and net_cpu is not None and soem_cpu != net_cpu:
            raise TuningError('同核布局需要相同的逻辑 CPU')
        requested = soem_cpu if soem_cpu is not None else net_cpu
        if requested is not None:
            cpu = explicit(requested)
        elif p_cpus:
            cpu = p_cpus[0]
        else:
            raise TuningError('没有自动识别到可用 P 核，请核对拓扑后指定 --soem-cpu')
        return cpu, cpu

    soem_options = [explicit(soem_cpu)] if soem_cpu is not None else p_cpus
    net_options = [explicit(net_cpu)] if net_cpu is not None else p_cpus
    for soem in soem_options:
        for net in net_options:
            if net not in candidates[soem]['siblings'] and net != soem:
                return soem, net
    raise TuningError('分核需要两个不同的物理核，无法自动选择时请指定 --soem-cpu 和 --net-cpu')


def irq_status(host, irqs, names):
    status = {}
    for irq in irqs:
        prefix = f'irq/{irq}-'
        tasks = [{'tid': tid, **info} for tid, name in names.items() if name.startswith(prefix)
                 if (info := host.task_info(tid)) is not None]
        status[irq] = {'requested': optional(host.irq_affinity(irq)),
                       'effective': optional(host.irq_affinity(irq, effective=True)), 'tasks': tasks}
    return status


def probe(host, iface):
    report = {'kernel': host.kernel(), 'topology': host.topology(),
              'turbo_disabled': optional(host.cpu_root / 'intel_pstate/no_turbo'),
              'cpufreq': [{**policy, 'path': str(policy['path'])} for policy in host.policies()]}
    if iface:
        net = host.net(iface)
        names = host.task_names()
        report['interface'] = {'name': iface, **net, 'irq_status': irq_status(host, net['irqs'], names),
                               'napi': host.napi(iface), 'irqbalance': 'irqbalance' in names.values()}
    return report


def file_change(path, value):
    return {'kind': 'file', 'path': str(path), 'after': str(value)}


def create_plan(host, args):
    report = probe(host, args.iface)
    net = report['interface']
    soem_cpu, net_cpu = choose_cpus(report['topology'], args.layout, args.soem_cpu, args.net_cpu)
    napi_priority = args.napi_priority or (45 if args.layout == 'shared' else 90)
    blockers, changes = [], []
    if report['kernel']['wsl'] or not report['kernel']['preempt_rt']:
        blockers.append('应用需要原生 PREEMPT_RT Linux')
    if not net['irqs']:
        blockers.append('未发现该网口的 PCI MSI/MSI-X IRQ')
    if set(net['device_interfaces']) - {args.iface}:
        blockers.append('该 PCI 设备下存在其他网口，无法独立调整 MSI/MSI-X IRQ')
    if net['upper_interfaces']:
        blockers.append('网口存在上层接口（例如网桥、bond 或 VLAN），请使用独立 EtherCAT 网口')
    if net['threaded'] not in {'0', '1'} or len(f'napi/{args.iface}-') >= 15:
        blockers.append('网卡不支持 threaded NAPI 或无法从线程名识别目标网口')
    if net['irqbalance'] and not args.irqbalance_configured:
        blockers.append('irqbalance 正在运行，请使其避开目标 IRQ 后使用 --irqbalance-configured')
    if host.legacy_service_running():
        blockers.append('旧 robot-rt-profile.service 正在管理主机参数')
    routes = host.routes(args.iface)
    if routes:
        blockers.append(f'网口承载 IP 路由 {", ".join(routes)}，请使用专用 EtherCAT 网口')
    if args.layout == 'shared' and napi_priority <= args.soem_priority:
        blockers.append('同核布局要求 NAPI 优先级高于 SOEM')
    for irq, status in net['irq_status'].items():
        if status['requested'] is None or status['effective'] is None:
            blockers.append(f'IRQ {irq} 缺少可核验的亲和性接口')
        if args.layout == 'shared' and not any(
                task['policy'] == os.SCHED_FIFO and task['priority'] > args.soem_priority
                for task in status['tasks']):
            blockers.append(f'IRQ {irq} 没有发现优先级高于 SOEM 的 FIFO 线程')
        changes.append({'kind': 'irq', 'irq': irq, 'after': str(net_cpu)})

    if not args.keep_turbo:
        turbo = host.cpu_root / 'intel_pstate/no_turbo'
        if report['turbo_disabled'] in {'0', '1'}:
            changes.append(file_change(turbo, '1'))
        else:
            blockers.append('没有可用的 Intel no_turbo 开关，可使用 --keep-turbo 保持现状')
    if not args.keep_governor:
        covered = set()
        for policy in report['cpufreq']:
            if {soem_cpu, net_cpu}.intersection(policy['cpus']):
                covered.update(policy['cpus'])
                path = Path(policy['path'])
                if 'performance' in policy['available'] and policy['governor'] is not None:
                    changes.append(file_change(path / 'scaling_governor', 'performance'))
                else:
                    blockers.append(f'{path.name} 没有可用的 performance governor')
        if {soem_cpu, net_cpu} - covered:
            blockers.append('目标 CPU 缺少 CPUFreq policy，可使用 --keep-governor 保持现状')
    if not args.keep_coalesce:
        try:
            values = host.coalesce(args.iface)
            if 'rx-usecs' not in values:
                raise TuningError('驱动未报告 rx-usecs')
            target = {'rx-usecs': '0'}
            if 'adaptive-rx' in values:
                target['adaptive-rx'] = 'off'
            changes.append({'kind': 'coalesce', 'after': target})
        except (OSError, TuningError) as error:
            blockers.append(f'无法读取 RX 中断合并（可使用 --keep-coalesce）: {error}')

    changes.append(file_change(host.net_dir(args.iface) / 'threaded', '1'))
    plan = {'iface': args.iface, 'ifindex': net['ifindex'], 'device': net['device'],
            'layout': args.layout, 'net_cpu': net_cpu, 'napi_priority': napi_priority,
            'soem': {'bus_name': args.iface, 'thread_cpu': soem_cpu,
                     'thread_priority': args.soem_priority}, 'blockers': blockers, 'changes': changes}
    for change in changes:
        change['current'] = read_change(host, plan, change, optional_value=True)
    plan['napi_threads'] = [{'tid': tid, **info} for tid in net['napi']
                            if (info := host.task_info(tid)) is not None]
    return plan


def read_change(host, plan, change, optional_value=False):
    kind = change['kind']
    if kind == 'file':
        value = optional(Path(change['path']))
    elif kind == 'irq':
        value = optional(host.irq_affinity(change['irq']))
    elif kind == 'coalesce':
        current = host.coalesce(plan['iface'])
        value = {key: current[key] for key in change['after'] if key in current}
        if value.keys() != change['after'].keys():
            raise TuningError('驱动未返回完整的中断合并参数')
    else:
        value = host.task_info(change['tid'])
    if value is None and not optional_value:
        raise TuningError(f'无法读取 {change_label(change)}')
    return value


def change_label(change):
    if change['kind'] == 'file':
        return change['path']
    if change['kind'] == 'irq':
        return f"IRQ {change['irq']}"
    if change['kind'] == 'task':
        return f"NAPI TID {change['tid']}"
    return 'RX 中断合并'


def set_change(host, plan, change, value):
    kind = change['kind']
    if kind == 'file':
        Path(change['path']).write_text(value + '\n')
    elif kind == 'irq':
        host.irq_affinity(change['irq']).write_text(value + '\n')
    elif kind == 'coalesce':
        host.set_coalesce(plan['iface'], value)
    else:
        host.set_task(change['tid'], value)


def matches(change, actual, expected):
    if change['kind'] == 'irq':
        return actual is not None and cpu_set(actual) == cpu_set(expected)
    return actual == expected


def verify_interface(host, plan):
    actual = host.net(plan['iface'])
    if (actual['ifindex'], actual['device']) != (plan['ifindex'], plan['device']):
        raise TuningError('网口身份已变化，请检查设备')
    return actual


def verify(host, state, observe=0):
    plan = state['plan']
    errors = []
    actual = verify_interface(host, plan)
    irqs = [change['irq'] for change in plan['changes'] if change['kind'] == 'irq']
    if irqs != actual['irqs']:
        errors.append('网卡 IRQ 集合已经变化')
    for change in plan['changes'] + state['napi_changes']:
        current = read_change(host, plan, change, optional_value=True)
        if not matches(change, current, change['after']):
            errors.append(f'{change_label(change)} 期望 {change["after"]}，读到 {current}')
        if change['kind'] == 'irq':
            effective = optional(host.irq_affinity(change['irq'], effective=True))
            if not matches(change, effective, change['after']):
                errors.append(f'{change_label(change)} 有效亲和性为 {effective}')
    names = host.task_names()
    if plan['layout'] == 'shared':
        for irq, info in irq_status(host, irqs, names).items():
            if not any(task['policy'] == os.SCHED_FIFO and task['priority'] > plan['soem']['thread_priority']
                       for task in info['tasks']):
                errors.append(f'IRQ {irq} 缺少优先级高于 SOEM 的 FIFO 线程')
    if set(host.napi(plan['iface'])) != {change['tid'] for change in state['napi_changes']}:
        errors.append('网卡的 NAPI 线程集合已经变化')
    delivery = {'status': '未验证'}
    if observe and not errors:
        before = host.irq_counts(irqs)
        time.sleep(observe)
        after = host.irq_counts(irqs)
        if any(counters.keys() != before[irq].keys() for irq, counters in after.items()):
            raise TuningError('观测过程中 CPU 集合发生变化，请重新观测')
        delta = {irq: {cpu: count - before[irq][cpu] for cpu, count in counters.items()}
                 for irq, counters in after.items()}
        if any(count < 0 for counters in delta.values() for count in counters.values()):
            raise TuningError('观测过程中 IRQ 计数重置，请重新观测')
        wrong = any(count for counters in delta.values() for cpu, count in counters.items()
                    if cpu != plan['net_cpu'])
        active = any(counts.get(plan['net_cpu'], 0) > 0 for counts in delta.values())
        delivery = {'status': '失败' if wrong else '通过' if active else '无 IRQ 流量', 'delta': delta}
        if wrong:
            errors.append('观测窗口内存在目标 CPU 以外的 IRQ 投递')
    return {'configuration': '失败' if errors else '通过', 'errors': errors,
            'soem': plan['soem'], 'irq_delivery': delivery}


def apply_change(host, journal, state, change):
    plan = state['plan']
    before = read_change(host, plan, change)
    if change['kind'] == 'task' and any(before[key] != change['after'][key] for key in ('name', 'start_time')):
        raise TuningError(f'{change_label(change)} 已被其他线程复用')
    if matches(change, before, change['after']):
        return
    state['undo'].append({**change, 'before': before})
    journal.save(state)
    journal.event('change_started', state['id'], target=change_label(change), before=before,
                  requested=change['after'])
    set_change(host, plan, change, change['after'])
    actual = read_change(host, plan, change)
    matched = matches(change, actual, change['after'])
    journal.event('change_verified' if matched else 'change_mismatch', state['id'],
                  target=change_label(change), actual=actual)
    if not matched:
        raise TuningError(f'{change_label(change)} 写入后回读不匹配')


def rollback(host, journal, state):
    plan = state['plan']
    transaction = state['id']
    state['status'] = 'rolling-back'
    journal.save(state)
    audit_errors = []

    def log(event, **details):
        try:
            journal.event(event, transaction, **details)
        except OSError as error:
            audit_errors.append(str(error))

    log('rollback_started')
    errors = []
    for change in reversed(state['undo'].copy()):
        try:
            kind = change['kind']
            if kind != 'file' or change['path'].endswith('/threaded'):
                device = verify_interface(host, plan)
                if kind == 'irq' and change['irq'] not in device['irqs']:
                    raise TuningError('原 IRQ 已不属于目标网口')
            before = change['before']
            current = read_change(host, plan, change, optional_value=True)
            if kind == 'task' and current is not None and (
                    current['name'], current['start_time']) != (before['name'], before['start_time']):
                current = None
            if kind != 'task' or current is not None:
                if not matches(change, current, before):
                    log('restore_started', target=change_label(change), before=current, requested=before)
                    set_change(host, plan, change, before)
                if not matches(change, read_change(host, plan, change), before):
                    raise TuningError('恢复后回读不匹配')
        except (OSError, TuningError, subprocess.TimeoutExpired) as error:
            errors.append(f'{change_label(change)}: {error}')
            log('restore_failed', target=change_label(change), error=str(error))
        else:
            log('restore_skipped' if kind == 'task' and current is None else 'restore_verified',
                target=change_label(change), restored=before)
            state['undo'].remove(change)
            journal.save(state)
    if errors:
        log('rollback_failed', errors=errors)
        if audit_errors:
            errors.append(f'审计日志写入失败: {audit_errors[0]}')
        raise TuningError('部分配置恢复失败，可重试 rollback\n' + '\n'.join(errors))
    journal.clear()
    log('rollback_completed')
    if audit_errors:
        raise TuningError(f'主机配置已恢复，审计日志写入失败: {audit_errors[0]}')


def apply(host, journal, plan):
    if plan['blockers']:
        raise TuningError('\n'.join(plan['blockers']))
    if journal.path.exists():
        raise TuningError(f'已有配置或未完成的操作，请先 verify 或 rollback（{journal.path}）')
    transaction = uuid4().hex
    state = {'id': transaction, 'boot_id': boot_id(), 'status': 'applying', 'plan': plan,
             'napi_changes': [], 'undo': []}
    journal.event('apply_started', transaction, iface=plan['iface'], layout=plan['layout'],
                  net_cpu=plan['net_cpu'], soem=plan['soem'], napi_priority=plan['napi_priority'])
    journal.save(state)
    try:
        irqs = [change['irq'] for change in plan['changes'] if change['kind'] == 'irq']
        if verify_interface(host, plan)['irqs'] != irqs:
            raise TuningError('规划之后网卡 IRQ 集合已变化')
        for change in plan['changes']:
            apply_change(host, journal, state, change)
        names = wait_for(lambda: host.napi(plan['iface']), '启用 threaded NAPI 后未找到网卡的 NAPI 线程')
        for tid, name in sorted(names.items()):
            thread = host.task_info(tid)
            if thread is None or thread['name'] != name:
                raise TuningError(f'NAPI TID {tid} 在应用期间变化')
            change = {'kind': 'task', 'tid': tid, 'after': {**thread, 'cpus': [plan['net_cpu']],
                      'policy': os.SCHED_FIFO, 'priority': plan['napi_priority']}}
            apply_change(host, journal, state, change)
            state['napi_changes'].append(change)
        wait_for(lambda: all(cpu_set(optional(host.irq_affinity(irq, effective=True)) or '') == {plan['net_cpu']}
                             for irq in irqs), 'IRQ 有效亲和性未达到目标')
        result = verify(host, state)
        if result['errors']:
            raise TuningError('\n'.join(result['errors']))
        state['status'] = 'applied'
        journal.save(state)
        journal.event('apply_completed', transaction, changes=len(state['undo']))
        return {'transaction': transaction, **result}
    except (Exception, KeyboardInterrupt) as error:
        try:
            journal.event('apply_failed', transaction, error=str(error) or type(error).__name__)
        except OSError as log_error:
            print(f'robot-rt: 审计日志写入失败: {log_error}', file=sys.stderr)
        try:
            rollback(host, journal, state)
        except (OSError, TuningError) as restore_error:
            raise TuningError(f'应用失败: {error}\n{restore_error}') from error
        raise TuningError(f'应用失败，已回滚: {error or type(error).__name__}') from error


def priority(value):
    number = int(value)
    if not 1 <= number <= 99:
        raise argparse.ArgumentTypeError('FIFO 优先级必须在 1–99')
    return number


def observe_seconds(value):
    number = float(value)
    if not 0 < number <= 30:
        raise argparse.ArgumentTypeError('观测时间必须大于 0 且不超过 30 秒')
    return number


def count(value):
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError('记录数必须是正整数')
    return number


def cli():
    parser = argparse.ArgumentParser(description='为专用 EtherCAT 网卡规划和应用实时性配置')
    commands = parser.add_subparsers(dest='command', required=True, metavar='COMMAND')

    def subcommand(name, help_text):
        sub = commands.add_parser(name, help=help_text)
        sub.add_argument('--json', action='store_true', help='输出原始 JSON')
        return sub

    discover = subcommand('probe', '只读探测内核、CPU 和网卡')
    discover.add_argument('--iface')
    for name, help_text in [('plan', '只读生成配置'), ('apply', '保存原值并应用主机配置')]:
        sub = subcommand(name, help_text)
        sub.add_argument('--iface', required=True)
        sub.add_argument('--layout', required=True, choices=('shared', 'split'))
        sub.add_argument('--soem-cpu', type=int, help='输出给 SOEM 端配置的 CPU 编号')
        sub.add_argument('--net-cpu', type=int)
        sub.add_argument('--soem-priority', type=priority, default=40, help='输出给 SOEM 端的 FIFO 优先级（默认 40）')
        sub.add_argument('--napi-priority', type=priority)
        sub.add_argument('--irqbalance-configured', action='store_true', help='已让 irqbalance 避开目标 IRQ')
        sub.add_argument('--keep-turbo', action='store_true')
        sub.add_argument('--keep-governor', action='store_true')
        sub.add_argument('--keep-coalesce', action='store_true')
    check = subcommand('verify', '核验已应用的主机配置')
    check.add_argument('--observe', type=observe_seconds, default=0, metavar='SECONDS',
                       help='被动观察 IRQ 计数，不发送流量')
    subcommand('rollback', '恢复本次应用前的主机配置')
    subcommand('status', '查看当前事务和待恢复项')
    log = subcommand('history', '查看跨重启保留的审计记录')
    log.add_argument('--limit', type=count, default=30, help='显示最近多少条记录（默认 30）')
    return parser.parse_args()


def terminate(_signum, _frame):
    raise KeyboardInterrupt


def print_soem(configuration):
    print('\n填入 SOEM 端配置文件')
    for key, value in configuration.items():
        print(f'  {key}: {json.dumps(value, ensure_ascii=False)}')


def show(args, result):
    if args.json or args.command == 'probe':
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif args.command == 'plan':
        print(f"{result['iface']} · {result['layout']} · 网卡 CPU{result['net_cpu']}")
        print('主机参数预览（当前 → 目标）')
        for change in result['changes']:
            print(f"  {change_label(change)}  {change['current']} → {change['after']}")
        desired = f"CPU{result['net_cpu']} / FIFO {result['napi_priority']}"
        if result['napi_threads']:
            for thread in result['napi_threads']:
                print(f"  NAPI {thread['tid']}  CPU {thread['cpus']} / 策略 {thread['policy']}"
                      f" / 优先级 {thread['priority']} → {desired}")
        else:
            print(f'  网卡 NAPI 线程（启用时发现） → {desired}')
        if result['blockers']:
            print('\n部署阻塞项')
            for blocker in result['blockers']:
                print(f'  - {blocker}')
        print_soem(result['soem'])
    elif args.command in {'apply', 'verify'}:
        print(f"主机配置{result['configuration']} · 事务 {result['transaction']}")
        print(f"IRQ 投递 {result['irq_delivery']['status']}")
        for error in result['errors']:
            print(f'  - {error}')
        print_soem(result['soem'])
    elif args.command == 'rollback':
        print(f"已恢复主机配置 · 事务 {result['transaction']}")
    elif args.command == 'status':
        if result['transaction'] is None:
            print('当前没有活动事务')
        else:
            print(f"{result['status']} · {result['iface']} · 事务 {result['transaction']}")
            for target in result['restore_targets']:
                print(f'  可恢复 {target}')
            print_soem(result['soem'])
    elif not result:
        print('暂无审计记录')
    else:
        for record in result:
            summary = [record.get(key, '') for key in ('time', 'transaction', 'event', 'target')]
            details = {key: value for key, value in record.items()
                       if key not in {'time', 'transaction', 'event', 'target', 'boot_id', 'uid', 'sudo_uid'}}
            print(' '.join(value for value in summary if value), json.dumps(details, ensure_ascii=False))


def main():
    args = cli()
    host = Linux()
    journal = Journal(Path('/run/robot-rt/tool'), Path('/var/log/robot-rt/audit.jsonl'))
    code = 0
    try:
        if args.command == 'probe':
            result = probe(host, args.iface)
        elif args.command == 'plan':
            result = create_plan(host, args)
            code = 2 if result['blockers'] else 0
        else:
            if os.geteuid() != 0:
                raise TuningError(f'{args.command} 需要 root，请通过 sudo 执行')
            signal.signal(signal.SIGTERM, terminate)
            if args.command == 'status':
                state = journal.load()
                result = {'transaction': None} if state is None else {
                    'transaction': state['id'], 'status': state['status'], 'iface': state['plan']['iface'],
                    'restore_targets': [change_label(change) for change in state['undo']], 'soem': state['plan']['soem']}
            elif args.command == 'history':
                result = journal.history(args.limit)
            elif args.command == 'apply':
                kernel = host.kernel()
                if kernel['wsl'] or not kernel['preempt_rt']:
                    raise TuningError('应用需要原生 PREEMPT_RT Linux')
                with journal.open_lock():
                    plan = create_plan(host, args)
                    if plan['blockers']:
                        journal.event('apply_blocked', None, iface=plan['iface'], blockers=plan['blockers'])
                    result = apply(host, journal, plan)
            else:
                with journal.open_lock():
                    state = journal.load()
                    if state is None:
                        raise TuningError('没有已应用的配置')
                    if args.command == 'rollback':
                        rollback(host, journal, state)
                        result = {'rollback': '通过', 'transaction': state['id']}
                    else:
                        if state['status'] != 'applied':
                            raise TuningError('上一次操作未完成，请先 rollback')
                        result = {'transaction': state['id'], **verify(host, state, args.observe)}
                        journal.event('verify_completed', state['id'], result=result)
                        code = 1 if result['errors'] else 0
        show(args, result)
        return code
    except (OSError, TuningError, ValueError, subprocess.TimeoutExpired) as error:
        print(f'robot-rt: {error}', file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print('robot-rt: 已中断', file=sys.stderr)
        return 130


if __name__ == '__main__':
    sys.exit(main())

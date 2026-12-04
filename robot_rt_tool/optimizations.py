"""Optimization definitions and the host plans used by both CLI and menu."""

import argparse
from dataclasses import dataclass
import os
from pathlib import Path
import subprocess
from typing import Callable

from .changes import matches
from .linux import Linux, optional
from .state import TuningError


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


def irq_priority_above(tasks, priority):
    return any(task['policy'] == os.SCHED_FIFO and task['priority'] > priority for task in tasks)


def probe(host, iface):
    report = {'kernel': host.kernel(), 'topology': host.topology(),
              'turbo_disabled': optional(host.cpu_root / 'intel_pstate/no_turbo'),
              'cpufreq': [{**policy, 'path': str(policy['path'])} for policy in host.policies()]}
    if iface:
        net = host.net(iface)
        names = host.task_names()
        irq_status = {irq: {'requested': optional(host.irq_affinity(irq)),
                            'effective': optional(host.irq_affinity(irq, effective=True)),
                            'tasks': host.irq_tasks(irq, names)} for irq in net['irqs']}
        report['interface'] = {'name': iface, **net, 'irq_status': irq_status,
                               'napi': host.napi(iface, names), 'irqbalance': 'irqbalance' in names.values()}
    return report


def file_change(path, current, target):
    return {'kind': 'file', 'path': str(path), 'current': current, 'after': target}


@dataclass
class Planning:
    host: Linux
    args: argparse.Namespace
    report: dict
    plan: dict

    def block(self, reason):
        self.plan['blockers'].append(reason)

    def add(self, change):
        self.plan['changes'].append(change)


def plan_irq(ctx):
    net = ctx.report['interface']
    if not net['irqs']:
        ctx.block('未发现该网口的 PCI MSI/MSI-X IRQ')
    for irq, status in net['irq_status'].items():
        if status['requested'] is None or status['effective'] is None:
            ctx.block(f'IRQ {irq} 缺少可核验的亲和性接口')
        if ctx.args.layout == 'shared' and not irq_priority_above(status['tasks'], ctx.args.soem_priority):
            ctx.block(f'IRQ {irq} 没有发现优先级高于 SOEM 的 FIFO 线程')
        ctx.add({'kind': 'irq', 'irq': irq, 'after': str(ctx.plan['net_cpu']), 'current': status['requested']})


def plan_napi(ctx):
    iface = ctx.args.iface
    current = ctx.report['interface']['threaded']
    if current not in {'0', '1'} or len(f'napi/{iface}-') >= 15:
        ctx.block('网卡不支持 threaded NAPI 或无法从线程名识别目标网口')
    if ctx.args.layout == 'shared' and ctx.plan['napi_priority'] <= ctx.args.soem_priority:
        ctx.block('同核布局要求 NAPI 优先级高于 SOEM')
    ctx.add(file_change(ctx.host.net_dir(iface) / 'threaded', current, '1'))


def plan_turbo(ctx):
    current = ctx.report['turbo_disabled']
    if current in {'0', '1'}:
        ctx.add(file_change(ctx.host.cpu_root / 'intel_pstate/no_turbo', current, '1'))
    else:
        ctx.block('没有可用的 Intel no_turbo 开关')


def plan_governor(ctx):
    target = {ctx.plan['soem']['thread_cpu'], ctx.plan['net_cpu']}
    covered = set()
    for policy in ctx.report['cpufreq']:
        if target.intersection(policy['cpus']):
            covered.update(policy['cpus'])
            path = Path(policy['path'])
            if 'performance' in policy['available'] and policy['governor'] is not None:
                ctx.add(file_change(path / 'scaling_governor', policy['governor'], 'performance'))
            else:
                ctx.block(f'{path.name} 没有可用的 performance governor')
    if target - covered:
        ctx.block('目标 CPU 缺少 CPUFreq policy')


def plan_coalesce(ctx):
    try:
        values = ctx.host.coalesce(ctx.args.iface)
        if 'rx-usecs' not in values:
            raise TuningError('驱动未报告 rx-usecs')
        target = {'rx-usecs': '0'}
        if 'rx-frames' in values:
            # Some drivers report zero for an unused threshold. Only lower an active batch threshold.
            target['rx-frames'] = str(min(int(values['rx-frames']), 1))
        if 'adaptive-rx' in values:
            target['adaptive-rx'] = 'off'
        ctx.add({'kind': 'coalesce', 'after': target, 'current': {key: values[key] for key in target}})
    except (OSError, TuningError, ValueError, subprocess.TimeoutExpired) as error:
        ctx.block(f'无法读取 RX 中断合并: {error}')


@dataclass(frozen=True)
class Optimization:
    key: str
    label: str
    writes: str
    configure: Callable[[Planning], None]
    net: bool = False


OPTIMIZATIONS = (
    Optimization('irq', 'EtherCAT IRQ 绑核', '/proc/irq/<IRQ>/smp_affinity_list', plan_irq, net=True),
    Optimization('turbo', '关闭 Intel Turbo（全机）', '/sys/devices/system/cpu/intel_pstate/no_turbo', plan_turbo),
    Optimization('governor', '设为 performance', '/sys/devices/system/cpu/cpufreq/policy*/scaling_governor',
                 plan_governor),
    Optimization('coalesce', '关闭 RX 中断合并', '网卡驱动（ethtool）', plan_coalesce, net=True),
    Optimization('napi', '启用 threaded NAPI 并绑核', '/sys/class/net/<网口>/threaded 和 NAPI 调度',
                 plan_napi, net=True),
)


def item_status(ctx, key, changes, blockers):
    if blockers or not changes or any(change['current'] is None for change in changes):
        return {'status': '无法核验', 'reason': blockers[0] if blockers else '缺少当前值'}
    correct = all(matches(change, change['current'], change['after']) for change in changes)
    net = ctx.report['interface']
    if key == 'irq':
        correct = correct and all(matches(change, net['irq_status'][change['irq']]['effective'], change['after'])
                                  for change in changes)
    elif key == 'napi' and correct:
        threads = ctx.plan['napi_threads']
        if not threads or len(threads) != len(net['napi']):
            return {'status': '无法核验', 'reason': '已启用线程化，未读到完整的 NAPI 线程状态'}
        expected = ([ctx.plan['net_cpu']], os.SCHED_FIFO, ctx.plan['napi_priority'])
        correct = all((thread['cpus'], thread['policy'], thread['priority']) == expected for thread in threads)
    return {'status': '已符合' if correct else '待调整'}


def create_plan(host, args):
    report = probe(host, args.iface)
    net = report['interface']
    soem_cpu, net_cpu = choose_cpus(report['topology'], args.layout, args.soem_cpu, args.net_cpu)
    napi_priority = args.napi_priority or (45 if args.layout == 'shared' else 90)
    skipped = set(args.skip or ())
    selected = [item for item in OPTIMIZATIONS if item.key not in skipped]
    plan = {'iface': args.iface, 'ifindex': net['ifindex'], 'device': net['device'],
            'layout': args.layout, 'net_cpu': net_cpu, 'napi_priority': napi_priority,
            'soem': {'bus_name': args.iface, 'thread_cpu': soem_cpu,
                     'thread_priority': args.soem_priority}, 'blockers': [], 'warnings': [], 'changes': [],
            'selected': [item.key for item in selected], 'napi_threads': [], 'item_status': {}}
    ctx = Planning(host, args, report, plan)
    if not selected:
        ctx.block('至少选择一个优化项')
    if report['kernel']['wsl'] or not report['kernel']['preempt_rt']:
        ctx.block('应用需要原生 PREEMPT_RT Linux')
    if host.legacy_service_running():
        ctx.block('旧 robot-rt-profile.service 正在管理主机参数')
    if any(item.net for item in selected):
        if net['upper_interfaces']:
            ctx.block('网口存在上层接口（例如网桥、bond 或 VLAN），请使用独立 EtherCAT 网口')
        routes = host.routes(args.iface)
        if routes:
            ctx.block(f'网口承载 IP 路由 {", ".join(routes)}，请使用专用 EtherCAT 网口')
    if 'irq' in plan['selected']:
        if set(net['device_interfaces']) - {args.iface}:
            ctx.block('该 PCI 设备下存在其他网口，无法独立调整 MSI/MSI-X IRQ')
        if net['irqbalance'] and not args.irqbalance_configured:
            ctx.block('irqbalance 正在运行，请使其避开目标 IRQ 后使用 --irqbalance-configured')
    if args.layout == 'shared' and {'irq', 'napi'} - set(plan['selected']):
        plan['warnings'].append('未同时启用 IRQ 和 NAPI 调优，SOEM 启动前请核对实际收包路径的 CPU 和优先级')
    if 'napi' in plan['selected']:
        plan['napi_threads'] = [{'tid': tid, **info} for tid in net['napi']
                                if (info := host.task_info(tid)) is not None]
    for item in selected:
        first_change = len(plan['changes'])
        first_blocker = len(plan['blockers'])
        item.configure(ctx)
        plan['item_status'][item.key] = item_status(ctx, item.key, plan['changes'][first_change:],
                                                   plan['blockers'][first_blocker:])
    return plan

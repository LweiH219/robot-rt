"""Declarative optimization registry covering all 11 runtime and boot tunings."""

from dataclasses import dataclass
import os
from pathlib import Path
from typing import Callable

from .changes import effective_irq_matches, matches
from .linux import APT_AUTO_UPGRADES_DISABLED, RT_RUNTIME_REL, optional
from .state import cpu_set, format_cpu_list, format_cpumask


def irq_priority_above(tasks, priority):
    return any(task['policy'] == os.SCHED_FIFO and task['priority'] > priority for task in tasks)


def file_change(path, current, target, *, label=None, opt_key=None):
    change = {'kind': 'file', 'path': str(path), 'current': current, 'after': str(target)}
    if label:
        change['label'] = label
    if opt_key:
        change['opt'] = opt_key
    return change


@dataclass
class PlanningContext:
    host: object
    report: dict
    profile: dict
    opts: dict
    plan: dict

    def block(self, reason):
        if reason not in self.plan['blockers']:
            self.plan['blockers'].append(reason)

    def warn(self, message):
        if message not in self.plan['warnings']:
            self.plan['warnings'].append(message)

    def add(self, change):
        self.plan['changes'].append(change)

    def target_rt_cpus(self):
        return sorted({self.plan['soem']['thread_cpu'], self.plan['net_cpu']})

    def target_cpu_set(self, cfg, default_scope='rt_cpus'):
        scope = cfg.get('scope', default_scope)
        online = {
            row['cpu'] for row in self.report['topology']
            if row['online'] and (row['allowed'] or row.get('isolated'))
        }
        if scope == 'all':
            if self.opts['smt'].get('enabled') and not self.opts['smt'].get('enabled_state', False):
                online = {
                    row['cpu'] for row in self.report['topology']
                    if row['online'] and (row['allowed'] or row.get('isolated'))
                    and (not row['siblings'] or row['cpu'] == min(row['siblings']))
                }
            return sorted(online)
        if scope == 'custom' and 'cpus' in cfg:
            return sorted(cpu_set(cfg['cpus']))
        return self.target_rt_cpus()


# --- Individual optimization planners ---


def plan_smt(ctx):
    cfg = ctx.opts['smt']
    smt = ctx.report['smt']
    current = smt['control']
    if current not in {'on', 'off'}:
        ctx.block('当前主机不支持 /sys/devices/system/cpu/smt/control')
        return
    desired = 'on' if cfg.get('enabled_state', False) else 'off'
    if desired == 'off':
        topo_by_cpu = {row['cpu']: row for row in ctx.report['topology']}
        for role_name, cpu in (('SOEM', ctx.plan['soem']['thread_cpu']), ('网卡', ctx.plan['net_cpu'])):
            row = topo_by_cpu.get(cpu)
            if row and row['siblings'] and cpu != min(row['siblings']):
                ctx.block(f'关闭 SMT 会下线同胞线程 CPU{cpu}，请将 {role_name} 核改为同核主线程 CPU{min(row["siblings"])}')
        ctx.warn('关闭 SMT 会将所有非主同胞逻辑核下线，请确认其他服务不依赖这些核')
    ctx.add(file_change(smt['path'], current, desired, label='SMT 超线程开关', opt_key='smt'))


def plan_link_up(ctx):
    net = ctx.report.get('interface')
    if not net:
        ctx.block('未绑定或未检测到目标 EtherCAT 网口')
        return
    current = 'up' if net['admin_up'] else 'down'
    ctx.add({'kind': 'link_up', 'opt': 'link_up', 'iface': net['name'], 'current': current, 'after': 'up'})


def plan_irqbalance(ctx):
    cfg = ctx.opts['irqbalance']
    state = ctx.report['irqbalance']
    if cfg.get('configured_externally'):
        return
    if not state['running']:
        return
    # Ban all physical cores carrying RT threads / NIC IRQs (including SMT siblings)
    topo_by_cpu = {row['cpu']: row for row in ctx.report['topology']}
    banned = set()
    for cpu in ctx.target_rt_cpus():
        row = topo_by_cpu.get(cpu)
        banned.update(row['siblings'] if row and row['siblings'] else [cpu])
    # Preserve any already-banned CPUs so we don't undo other exclusions
    existing = cpu_set(state['banned_cpulist']) if state.get('banned_cpulist') else set()
    target_list = format_cpu_list(existing | banned)
    current_list = format_cpu_list(existing) if existing else None
    ctx.add({
        'kind': 'irqbalance',
        'opt': 'irqbalance',
        'config_path': state['config_path'],
        'current': current_list,
        'after': target_list,
    })


def plan_governor(ctx):
    cfg = ctx.opts['governor']
    desired = cfg.get('value', 'performance')
    target = set(ctx.target_cpu_set(cfg, default_scope='rt_cpus'))
    online = {
        row['cpu'] for row in ctx.report['topology']
        if row['online'] and (row['allowed'] or row.get('isolated'))
    }
    missing = sorted(target - online)
    if missing:
        ctx.block(f'Governor 目标 CPU 不可用或离线: {format_cpu_list(missing)}')
        return
    covered = set()
    for policy in ctx.report['cpufreq']:
        if target.intersection(policy['cpus']):
            covered.update(policy['cpus'])
            if desired not in policy['available']:
                ctx.block(f"{policy['path']} 不支持 governor={desired}（可选: {', '.join(policy['available'])}）")
            else:
                cpus_str = format_cpu_list(policy['cpus'])
                ctx.add(file_change(
                    Path(policy['path']) / 'scaling_governor',
                    policy['governor'],
                    desired,
                    label=f'CPU {cpus_str} Governor',
                    opt_key='governor',
                ))
    uncovered = sorted(target - covered)
    if uncovered:
        ctx.block(f'目标 CPU 缺少 cpufreq 策略: {format_cpu_list(uncovered)}')


def plan_epp(ctx):
    cfg = ctx.opts['epp']
    desired = cfg.get('value', 'performance')
    target = set(ctx.target_cpu_set(cfg, default_scope='rt_cpus'))
    covered = set()
    for policy in ctx.report['cpufreq']:
        if target.intersection(policy['cpus']):
            if policy.get('epp') is None:
                ctx.block(f"{policy['path']} 不支持 EPP（energy_performance_preference）")
                continue
            avail = policy.get('available_epp') or []
            if avail and desired not in avail:
                ctx.block(f"{policy['path']} 不支持 EPP={desired}（可选: {', '.join(avail)}）")
                continue
            covered.update(policy['cpus'])
            cpus_str = format_cpu_list(policy['cpus'])
            ctx.add(file_change(
                Path(policy['path']) / 'energy_performance_preference',
                policy['epp'],
                desired,
                label=f'CPU {cpus_str} EPP',
                opt_key='epp',
            ))
    uncovered = sorted(target - covered)
    if uncovered and not any('EPP' in b for b in ctx.plan['blockers']):
        ctx.block(f'目标 CPU 缺少 EPP 接口: {format_cpu_list(uncovered)}')


def plan_turbo(ctx):
    cfg = ctx.opts['turbo']
    current = ctx.report['turbo']['intel_no_turbo']
    if current not in {'0', '1'}:
        ctx.block('当前主机没有可用的 Intel no_turbo 开关')
        return
    desired = '1' if cfg.get('disabled', True) else '0'
    ctx.add(file_change(
        ctx.host.cpu_root / 'intel_pstate/no_turbo',
        current,
        desired,
        label='Intel Turbo 开关 (no_turbo)',
        opt_key='turbo',
    ))


def plan_freq_lock(ctx):
    cfg = ctx.opts['freq_lock']
    mode = cfg.get('mode', 'base')
    target_cpus = set(ctx.target_cpu_set(cfg, default_scope='rt_cpus'))
    online = {
        row['cpu'] for row in ctx.report['topology']
        if row['online'] and (row['allowed'] or row.get('isolated'))
    }
    missing = sorted(target_cpus - online)
    if missing:
        ctx.block(f'锁频目标 CPU 不可用或离线: {format_cpu_list(missing)}')
        return
    turbo_off = (
        (ctx.opts['turbo'].get('enabled', False) and ctx.opts['turbo'].get('disabled', True))
        or (not ctx.opts['turbo'].get('enabled', False) and ctx.report['turbo'].get('intel_no_turbo') == '1')
    )
    covered = set()
    for policy in ctx.report['cpufreq']:
        if not target_cpus.intersection(policy['cpus']):
            continue
        if policy.get('min_freq') is None:
            ctx.block(f"{policy['path']} 缺少 scaling_min_freq 接口")
            continue
        if 'min_khz' in cfg and cfg['min_khz'] is not None:
            desired = str(cfg['min_khz'])
        elif turbo_off:
            desired = policy.get('base_freq') or policy.get('max_freq') or policy.get('cpuinfo_max_freq')
        elif mode == 'base' and policy.get('base_freq'):
            desired = policy['base_freq']
        else:
            desired = policy.get('max_freq') or policy.get('cpuinfo_max_freq')
        if not desired:
            ctx.block(f"{policy['path']} 无法确定目标锁定频率")
            continue
        covered.update(policy['cpus'])
        cpus_str = format_cpu_list(policy['cpus'])
        if 'max_khz' in cfg and cfg['max_khz'] is not None and policy.get('max_freq') is not None:
            ctx.add(file_change(
                Path(policy['path']) / 'scaling_max_freq',
                policy['max_freq'],
                str(cfg['max_khz']),
                label=f'CPU {cpus_str} 最高频率锁定 (kHz)',
                opt_key='freq_lock',
            ))
        ctx.add(file_change(
            Path(policy['path']) / 'scaling_min_freq',
            policy['min_freq'],
            desired,
            label=f'CPU {cpus_str} 最低频率锁定 (kHz)',
            opt_key='freq_lock',
        ))
    uncovered = sorted(target_cpus - covered)
    if uncovered and not any('频率' in b or 'scaling_min_freq' in b for b in ctx.plan['blockers']):
        ctx.block(f'目标 CPU 缺少 cpufreq 策略: {format_cpu_list(uncovered)}')


def plan_cstate(ctx):
    cfg = ctx.opts['cstate']
    max_cstate = cfg.get('max_cstate', 0)
    target_cpus = ctx.target_cpu_set(cfg, default_scope='rt_cpus')
    cpuidle = ctx.report.get('cpuidle', {})
    found = False
    for cpu in target_cpus:
        states = cpuidle.get(cpu) or []
        if not states:
            continue
        found = True
        for st in states:
            if st['index'] <= max_cstate:
                continue
            if st.get('disable') is None:
                continue
            ctx.add(file_change(
                st['path'],
                st['disable'],
                '1',
                label=f"CPU{cpu} 禁用 {st['name']} (state{st['index']})",
                opt_key='cstate',
            ))
    if not found:
        ctx.warn('目标 CPU 未检测到 cpuidle 状态目录（可能已在 BIOS 或内核中禁用 C-state），跳过 C-state 禁用')


def plan_nic_queues(ctx):
    cfg = ctx.opts['nic_queues']
    net = ctx.report.get('interface')
    if not net:
        ctx.block('未绑定或未检测到目标 EtherCAT 网口')
        return
    desired = str(cfg.get('combined', 1))
    try:
        info = ctx.host.channels(net['name'])
    except Exception as exc:
        if desired == '1' and len(net.get('irqs') or []) <= 1:
            ctx.warn(f"网卡 {net['name']} 驱动不支持队列数调整且当前为单中断，已满足单队列要求")
            return
        ctx.block(f'无法读取网卡队列数参数: {exc}')
        return
    current = info['current']
    maximums = info['max']
    if 'combined' not in current:
        if desired == '1' and len(net.get('irqs') or []) <= 1:
            ctx.warn(f"网卡 {net['name']} 驱动不支持 combined 调整且当前为单中断，已满足单队列要求")
            return
        ctx.block(f"网卡 {net['name']} 驱动不支持 combined 合并队列数调整")
        return
    if 'combined' in maximums and int(desired) > int(maximums['combined']):
        ctx.block(f"网卡 {net['name']} 最大支持 combined={maximums['combined']}，请求值 {desired} 超限")
        return
    if current['combined'] != desired:
        ctx.plan['irqs_will_rebind'] = True
    ctx.add({
        'kind': 'channels',
        'opt': 'nic_queues',
        'iface': net['name'],
        'current': {'combined': current['combined']},
        'after': {'combined': desired},
    })


def plan_pause(ctx):
    cfg = ctx.opts['pause']
    net = ctx.report.get('interface')
    if not net:
        ctx.block('未绑定或未检测到目标 EtherCAT 网口')
        return
    try:
        current = ctx.host.pause(net['name'])
    except Exception as exc:
        ctx.block(f'无法读取网卡流控参数: {exc}')
        return
    if not current:
        ctx.block(f"网卡 {net['name']} 驱动未提供 Pause 流控参数")
        return
    target = {}
    want_rx = 'on' if cfg.get('rx', False) else 'off'
    want_tx = 'on' if cfg.get('tx', False) else 'off'
    want_an = 'on' if cfg.get('autoneg', False) else 'off'
    rx_tx_match = (
        ('rx' not in current or current['rx'] == want_rx)
        and ('tx' not in current or current['tx'] == want_tx)
    )
    if rx_tx_match:
        # Drivers like r8169 keep Autonegotiate=on even when RX/TX pause are already off;
        # avoid pointless autoneg writes that trigger link flap or fail readback.
        for key, want in (('rx', want_rx), ('tx', want_tx)):
            if key in current:
                target[key] = want
    else:
        for key, want in (('autoneg', want_an), ('rx', want_rx), ('tx', want_tx)):
            if key in current:
                target[key] = want
    ctx.add({
        'kind': 'pause',
        'opt': 'pause',
        'iface': net['name'],
        'current': {key: current[key] for key in target},
        'after': target,
    })


def plan_rt_throttling(ctx):
    cfg = ctx.opts['rt_throttling']
    rt = ctx.report['rt_throttling']
    current = rt['runtime_us']
    if current is None:
        ctx.block('无法读取 /proc/sys/kernel/sched_rt_runtime_us')
        return
    desired = str(cfg.get('runtime_us', -1))
    if desired == '-1':
        ctx.warn('将 sched_rt_runtime_us 设为 -1 会关闭 RT 带宽保护，请确保实时线程无死循环风险')
    ctx.add(file_change(
        ctx.host.proc / RT_RUNTIME_REL,
        current,
        desired,
        label='RT 调度带宽上限 (sched_rt_runtime_us)',
        opt_key='rt_throttling',
    ))


def plan_coalesce(ctx):
    cfg = ctx.opts['coalesce']
    net = ctx.report.get('interface')
    if not net:
        ctx.block('未绑定或未检测到目标 EtherCAT 网口')
        return
    try:
        values = ctx.host.coalesce(net['name'])
    except Exception as exc:
        ctx.block(f'无法读取网卡 RX 中断合并参数: {exc}')
        return
    if 'rx-usecs' not in values:
        ctx.block('驱动未提供 rx-usecs 中断合并参数')
        return
    target = {'rx-usecs': str(cfg.get('rx_usecs', 0))}
    if 'tx_usecs' in cfg and 'tx-usecs' in values:
        target['tx-usecs'] = str(cfg['tx_usecs'])
    if 'rx-frames' in values:
        desired_frames = str(cfg.get('rx_frames', 1))
        if int(values['rx-frames']) > 1 or 'rx_frames' in cfg:
            target['rx-frames'] = desired_frames
    if 'adaptive-rx' in values:
        target['adaptive-rx'] = 'on' if cfg.get('adaptive_rx', False) else 'off'
    ctx.add({
        'kind': 'coalesce',
        'opt': 'coalesce',
        'iface': net['name'],
        'current': {key: values[key] for key in target},
        'after': target,
    })


def plan_irq(ctx):
    cfg = ctx.opts['irq']
    net = ctx.report.get('interface')
    if not net:
        ctx.block('未绑定或未检测到目标 EtherCAT 网口')
        return
    target_cpus = format_cpu_list(cpu_set(cfg['cpus'])) if 'cpus' in cfg else str(ctx.plan['net_cpu'])
    online = {row['cpu'] for row in ctx.report['topology'] if row['online']}
    requested_set = cpu_set(target_cpus)
    if not requested_set or requested_set - online:
        ctx.block(f'IRQ 绑核目标包含离线或不存在的 CPU: {sorted(requested_set - online)}')
        return

    if set(net['device_interfaces']) - {net['name']}:
        ctx.block(f"PCI 设备 {net['pci_address'] or net['device']} 被多个网口共享，无法安全修改设备级 IRQ")
        return

    if ctx.report['irqbalance']['running'] and not ctx.opts['irqbalance'].get('enabled') and not ctx.opts['irqbalance'].get('configured_externally'):
        ctx.warn('irqbalance 正在运行且未启用避让规则，后续可能会改写已绑定的 IRQ 亲和性')

    if ctx.plan.get('irqs_will_rebind'):
        ctx.warn(f"网口 {net['name']} 调整队列数后 MSI/MSI-X IRQ 将重新分配，将在应用队列变更后自动探测并绑核")
        ctx.add({
            'kind': 'irq_deferred',
            'opt': 'irq',
            'iface': net['name'],
            'current': None,
            'after': target_cpus,
            'device': net['device'],
        })
        return

    if not net['irqs']:
        if not net['admin_up'] and ctx.opts['link_up'].get('enabled'):
            ctx.warn(f"网口 {net['name']} 当前处于 DOWN 且未注册 MSI IRQ，将在应用 link_up 后自动探测并绑核")
            ctx.add({
                'kind': 'irq_deferred',
                'opt': 'irq',
                'iface': net['name'],
                'current': None,
                'after': target_cpus,
                'device': net['device'],
            })
            return
        ctx.block(f"网口 {net['name']} 未发现 PCI MSI/MSI-X IRQ（若网口为 DOWN，请先启用 link_up）")
        return

    irq_prio_will_raise = (
        ctx.opts['irq_priority'].get('enabled', False)
        and ctx.opts['irq_priority'].get('priority', 95) > ctx.plan['soem']['thread_priority']
    )

    for irq in net['irqs']:
        detail = net['irq_details'][irq]
        if detail.get('managed') is True:
            ctx.block(f'IRQ {irq} 由内核托管 (IRQD_AFFINITY_MANAGED)，用户态无法改写')
            continue
        if detail.get('shared') is True:
            ctx.block(f'IRQ {irq} 为共享中断，拒绝修改设备级亲和性')
            continue
        if detail.get('shared') is None:
            ctx.warn(f'无法读取 debugfs 核验 IRQ {irq} 是否共享（需 root 权限）')
        if not detail.get('writable'):
            ctx.block(f'IRQ {irq} 亲和性文件不可写')
            continue
        if detail.get('requested') is None or detail.get('effective') is None:
            ctx.block(f'IRQ {irq} 缺少可核验的亲和性接口')
            continue
        if ctx.plan['layout'] == 'shared' and not irq_prio_will_raise:
            tasks = ctx.report['irq_tasks'].get(irq, [])
            if tasks and not irq_priority_above(tasks, ctx.plan['soem']['thread_priority']):
                ctx.block(f"同核布局下 IRQ {irq} 未发现优先级高于 SOEM ({ctx.plan['soem']['thread_priority']}) 的 FIFO 线程")
        ctx.add({
            'kind': 'irq',
            'opt': 'irq',
            'iface': net['name'],
            'irq': irq,
            'device': net['device'],
            'pci_address': net['pci_address'],
            'current': detail['requested'],
            'effective_before': detail['effective'],
            'after': target_cpus,
        })


def plan_irq_priority(ctx):
    cfg = ctx.opts['irq_priority']
    net = ctx.report.get('interface')
    if not net:
        ctx.block('未绑定或未检测到目标 EtherCAT 网口')
        return
    priority = cfg.get('priority', 95)
    if ctx.plan['layout'] == 'shared' and priority <= ctx.plan['soem']['thread_priority']:
        ctx.block(f"同核布局要求网卡 IRQ 线程优先级 ({priority}) 高于 SOEM ({ctx.plan['soem']['thread_priority']})")
        return
    deferred_irq = ctx.plan.get('irqs_will_rebind') or any(c['kind'] == 'irq_deferred' for c in ctx.plan['changes'])
    if deferred_irq or (not net['irqs'] and not net['admin_up'] and ctx.opts['link_up'].get('enabled')):
        ctx.add({
            'kind': 'irq_priority_deferred',
            'opt': 'irq_priority',
            'iface': net['name'],
            'current': None,
            'after': {'policy': os.SCHED_FIFO, 'priority': priority},
        })
        return
    if not net['irqs']:
        ctx.block(f"网口 {net['name']} 未发现 PCI MSI/MSI-X IRQ，无法设置 IRQ 线程优先级")
        return
    found = False
    for irq in net['irqs']:
        for task in ctx.report['irq_tasks'].get(irq, []):
            found = True
            ctx.add({
                'kind': 'task',
                'opt': 'irq_priority',
                'tid': task['tid'],
                'label': f"IRQ {irq} 线程 {task['name']} (TID {task['tid']})",
                'current': {
                    'name': task['name'],
                    'start_time': task['start_time'],
                    'cpus': task['cpus'],
                    'policy': task['policy'],
                    'priority': task['priority'],
                },
                'after': {
                    'name': task['name'],
                    'start_time': task['start_time'],
                    'cpus': None,
                    'policy': os.SCHED_FIFO,
                    'priority': priority,
                },
            })
    if not found:
        ctx.warn(f"网口 {net['name']} 未发现独立中断线程 (可能为 r8169 等 IRQF_NO_THREAD 硬中断直通驱动)，跳过 IRQ 线程优先级设置")
        return


def plan_napi(ctx):
    cfg = ctx.opts['napi']
    net = ctx.report.get('interface')
    if not net:
        ctx.block('未绑定或未检测到目标 EtherCAT 网口')
        return
    iface = net['name']
    current = net['threaded']
    threaded = cfg.get('threaded', True)
    desired = '1' if threaded else '0'
    if current not in {'0', '1'}:
        ctx.block(f'网口 {iface} 不支持 /sys/class/net/{iface}/threaded 接口')
        return
    if threaded and len(f'napi/{iface}-') >= 15:
        ctx.block(f'网口 {iface} 线程名前缀过长，无法唯一识别 NAPI 线程')
        return
    if threaded and ctx.plan['layout'] == 'shared' and ctx.plan['napi_priority'] <= ctx.plan['soem']['thread_priority']:
        ctx.block('同核布局启用 threaded NAPI 时要求 NAPI FIFO 优先级高于 SOEM 线程优先级')
        return
    ctx.add(file_change(
        ctx.host.net_dir(iface) / 'threaded',
        current,
        desired,
        label=f'网口 {iface} Threaded NAPI 开关',
        opt_key='napi',
    ))


def plan_housekeeping(ctx):
    cfg = ctx.opts['housekeeping']
    hk = ctx.report.get('housekeeping', {})
    added = 0

    kt_prio = cfg.get('ktimers_priority', 85)
    if kt_prio is not None:
        kt_tasks = ctx.report.get('ktimers', {})
        for cpu in ctx.target_rt_cpus():
            task = kt_tasks.get(cpu)
            if task is None:
                ctx.warn(f'未发现 CPU{cpu} 的 ktimers/{cpu} 线程，跳过该核 ktimers 优先级调整')
                continue
            added += 1
            ctx.add({
                'kind': 'task',
                'opt': 'housekeeping',
                'tid': task['tid'],
                'label': f"ktimers/{cpu} 线程 (TID {task['tid']})",
                'current': {
                    'name': task['name'],
                    'start_time': task['start_time'],
                    'cpus': task['cpus'],
                    'policy': task['policy'],
                    'priority': task['priority'],
                },
                'after': {
                    'name': task['name'],
                    'start_time': task['start_time'],
                    'cpus': None,
                    'policy': os.SCHED_FIFO,
                    'priority': kt_prio,
                },
            })

    vm_stat = cfg.get('vm_stat_interval', 120)
    if vm_stat is not None:
        item = hk.get('vm_stat_interval', {})
        if item.get('value') is not None:
            added += 1
            ctx.add(file_change(
                item['path'],
                item['value'],
                str(vm_stat),
                label='VM 统计刷新周期 (vm.stat_interval)',
                opt_key='housekeeping',
            ))

    if cfg.get('disable_watchdog', True):
        for key, label in (('nmi_watchdog', 'NMI 看门狗 (kernel.nmi_watchdog)'), ('watchdog', '软锁看门狗 (kernel.watchdog)')):
            item = hk.get(key, {})
            if item.get('value') is not None:
                added += 1
                ctx.add(file_change(item['path'], item['value'], '0', label=label, opt_key='housekeeping'))

    if cfg.get('isolate_workqueue', True):
        possible = set(ctx.report.get('possible_cpus') or [row['cpu'] for row in ctx.report['topology']])
        topo_by_cpu = {row['cpu']: row for row in ctx.report['topology']}
        excluded = set(ctx.report['kernel'].get('isolated_cpus') or [])
        for cpu in ctx.target_rt_cpus():
            row = topo_by_cpu.get(cpu)
            excluded.update(row['siblings'] if row and row['siblings'] else [cpu])
        keep = sorted(possible - excluded)
        if not keep:
            ctx.block('非绑定 workqueue 掩码不能排除全部 CPU，至少需保留 1 个系统管理核')
            return
        mask_hex = format_cpumask(keep)
        for key, label in (
            ('workqueue_cpumask', '全局非绑定 Workqueue CPU 掩码'),
            ('writeback_cpumask', 'Writeback Workqueue CPU 掩码'),
        ):
            item = hk.get(key, {})
            if item.get('value') is not None:
                added += 1
                ctx.add({
                    'kind': 'cpumask',
                    'opt': 'housekeeping',
                    'path': item['path'],
                    'label': label,
                    'current': item['value'],
                    'after': mask_hex,
                })

    if added == 0:
        ctx.block('当前主机未发现可配置的内核降噪接口 (ktimers / vm.stat_interval / watchdog / workqueue)')


def plan_auto_updates(ctx):
    cfg = ctx.opts['auto_updates']
    au = ctx.report.get('auto_updates', {})
    if cfg.get('disable_apt', True):
        apt_units = au.get('units') or {}
        if au.get('apt_config_present') or apt_units:
            ctx.add({
                'kind': 'apt_auto_upgrades',
                'opt': 'auto_updates',
                'path': au.get('apt_config_path'),
                'current': au.get('apt_config'),
                'after': APT_AUTO_UPGRADES_DISABLED,
            })
        for unit, state in apt_units.items():
            ctx.add({
                'kind': 'systemd_unit',
                'opt': 'auto_updates',
                'unit': unit,
                'current': state,
                'after': {'enabled': False, 'active': False},
            })
    if cfg.get('disable_livepatch', True):
        lp = au.get('livepatch')
        if lp is not None:
            ctx.add({
                'kind': 'snap_livepatch',
                'opt': 'auto_updates',
                'current': lp,
                'after': {'enabled': False, 'active': False},
            })


def plan_cpu_isolation(ctx):
    cfg = ctx.opts['cpu_isolation']
    grub = ctx.report['grub']
    if grub['present'] and not grub['managed']:
        ctx.block(f"GRUB 配置文件 {grub['path']} 非 robot-rt 创建，拒绝覆盖")
        return
    online = {row['cpu'] for row in ctx.report['topology'] if row['online']}
    offline = {row['cpu'] for row in ctx.report['topology'] if not row['online']}
    possible = set(ctx.report.get('possible_cpus') or (online | offline))
    if cfg.get('mode', 'rt_cores') == 'custom' and 'cpus' in cfg:
        target_cpus = sorted(cpu_set(cfg['cpus']))
    else:
        # Automatically include full physical cores (SMT siblings) of SOEM & net CPUs
        topo_by_cpu = {row['cpu']: row for row in ctx.report['topology']}
        iso = set()
        for cpu in ctx.target_rt_cpus():
            row = topo_by_cpu.get(cpu)
            iso.update(row['siblings'] if row and row['siblings'] else [cpu])
        # When SMT is currently off, secondary siblings are offline and absent from siblings_list;
        # preserve already-configured offline siblings in our managed GRUB drop-in.
        if grub.get('managed') and grub.get('configured_cpus'):
            configured = set(grub['configured_cpus'])
            if iso.issubset(configured) and (configured - iso).issubset(offline):
                iso = configured
        target_cpus = sorted(iso)
    if not target_cpus:
        ctx.block('GRUB CPU 隔离目标不能为空')
        return
    if set(target_cpus) - (online | offline):
        ctx.block(f'GRUB 隔离列表包含不存在的 CPU: {sorted(set(target_cpus) - (online | offline))}')
        return
    if len(online - set(target_cpus)) < 1:
        ctx.block('GRUB 隔离不能占满全部在线 CPU，至少需保留 1 个系统管理核（建议保留 CPU0）')
        return
    if 0 in target_cpus:
        ctx.warn('隔离列表包含 CPU0，部分系统中断与内核线程默认依赖 CPU0，建议改用其他物理核')
    irqaffinity_cpus = sorted(possible - set(target_cpus)) if cfg.get('irqaffinity', True) else None
    desired_content = ctx.host.render_grub_dropin(
        target_cpus,
        nohz_full=cfg.get('nohz_full', True),
        rcu_nocbs=cfg.get('rcu_nocbs', True),
        irqaffinity_cpus=irqaffinity_cpus,
        iommu_pt=cfg.get('iommu_pt', False),
        idle_poll=cfg.get('idle_poll', False),
    )
    grub_path = ctx.host.grub_dropin_path()
    current_content = grub_path.read_text(encoding='utf-8') if grub_path.is_file() else None
    ctx.plan['isolation_cpus'] = target_cpus
    ctx.add({
        'kind': 'grub_isolation',
        'opt': 'cpu_isolation',
        'path': grub['path'],
        'target_cpus': target_cpus,
        'current': current_content,
        'after': desired_content,
    })


@dataclass(frozen=True)
class Optimization:
    key: str
    label: str
    scope: str  # 'runtime' or 'boot'
    writes: str
    configure: Callable[[PlanningContext], None]
    net: bool = False


OPTIMIZATIONS = (
    Optimization('smt', 'SMT 超线程控制', 'runtime', '/sys/devices/system/cpu/smt/control', plan_smt),
    Optimization('link_up', '专用网口 UP 保障', 'runtime', 'ip link set <网口> up', plan_link_up, net=True),
    Optimization('irqbalance', 'irqbalance CPU 避让规则', 'runtime', '/etc/default/irqbalance', plan_irqbalance),
    Optimization('turbo', 'Intel Turbo 开关', 'runtime', '/sys/devices/system/cpu/intel_pstate/no_turbo', plan_turbo),
    Optimization('freq_lock', 'CPU 最低频率锁定', 'runtime', '/sys/devices/system/cpu/cpufreq/policy*/scaling_min_freq', plan_freq_lock),
    Optimization('epp', 'Intel EPP 能效偏好', 'runtime', '/sys/devices/system/cpu/cpufreq/policy*/energy_performance_preference', plan_epp),
    Optimization('governor', 'CPU 调频策略 (Governor)', 'runtime', '/sys/devices/system/cpu/cpufreq/policy*/scaling_governor', plan_governor),
    Optimization('cstate', '禁用 CPU 深度 C-state', 'runtime', '/sys/devices/system/cpu/cpu*/cpuidle/state*/disable', plan_cstate),
    Optimization('rt_throttling', 'RT 调度带宽上限', 'runtime', '/proc/sys/kernel/sched_rt_runtime_us', plan_rt_throttling),
    Optimization('nic_queues', '网卡合并队列数控制', 'runtime', 'ethtool -L <网口> combined', plan_nic_queues, net=True),
    Optimization('pause', '关闭网卡流控 (Pause)', 'runtime', 'ethtool -A <网口>', plan_pause, net=True),
    Optimization('coalesce', '关闭网卡中断合并', 'runtime', 'ethtool -C <网口>', plan_coalesce, net=True),
    Optimization('irq', '网卡 MSI/MSI-X IRQ 绑核', 'runtime', '/proc/irq/<IRQ>/smp_affinity_list', plan_irq, net=True),
    Optimization('irq_priority', '网卡 IRQ 线程 FIFO 优先级', 'runtime', 'irq/<IRQ>-* SCHED_FIFO', plan_irq_priority, net=True),
    Optimization('napi', 'Threaded NAPI 开关与调度', 'runtime', '/sys/class/net/<网口>/threaded 与 NAPI 线程调度', plan_napi, net=True),
    Optimization('housekeeping', '内核实时降噪 (ktimers/看门狗/WQ)', 'runtime', 'ktimers + vm.stat_interval + watchdog + workqueue', plan_housekeeping),
    Optimization('auto_updates', '关闭自动升级与 Livepatch', 'runtime', '20auto-upgrades / apt-daily / canonical-livepatch', plan_auto_updates),
    Optimization('cpu_isolation', 'GRUB 内核 CPU 隔离（需重启）', 'boot', '/etc/default/grub.d/90-robot-rt.cfg', plan_cpu_isolation),
)

OPTIMIZATIONS_BY_KEY = {item.key: item for item in OPTIMIZATIONS}


def evaluate_item_status(ctx, opt, changes, blockers):
    """Compute human-readable live compliance status for a single optimization item."""
    if blockers:
        return {'status': '阻塞', 'reason': blockers[0]}
    if not changes:
        if opt.key == 'irqbalance' and not ctx.report['irqbalance']['running']:
            return {'status': '已符合', 'reason': 'irqbalance 未运行'}
        if opt.key == 'auto_updates':
            return {'status': '已符合', 'reason': '未检测到自动升级或 Livepatch 服务'}
        return {'status': '已符合'}

    if opt.key == 'cpu_isolation':
        change = changes[0]
        grub = ctx.report['grub']
        file_ok = matches(change, change['current'], change['after'])
        live_ok = set(change['target_cpus']).issubset(set(grub['live_isolated_cpus']))
        if file_ok and live_ok:
            return {'status': '已生效'}
        if file_ok and not live_ok:
            return {'status': '待重启生效', 'reason': 'GRUB 已写入，重启后内核隔离生效'}
        return {'status': '待调整'}

    if any(change['kind'] in {'irq_deferred', 'irq_priority_deferred'} for change in changes):
        return {'status': '待调整', 'reason': '网口链路/队列就绪后自动绑定'}

    if any(change.get('current') is None and change['kind'] not in {'irqbalance', 'apt_auto_upgrades'} for change in changes):
        return {'status': '无法核验', 'reason': '缺少当前值'}

    ok = all(matches(change, change.get('current'), change['after']) for change in changes)
    if opt.key == 'irq':
        ok = ok and all(
            effective_irq_matches(change.get('effective_before'), change['after'])
            for change in changes
        )
    elif opt.key == 'napi' and ok and ctx.plan.get('napi_threaded', True):
        threads = ctx.plan['napi_threads']
        net_napi = ctx.report.get('napi', {})
        if not threads or len(threads) != len(net_napi):
            return {'status': '待调整', 'reason': '已启用 threaded，但 NAPI 线程尚未绑定'}
        expected = ([ctx.plan['net_cpu']], os.SCHED_FIFO, ctx.plan['napi_priority'])
        ok = all((t['cpus'], t['policy'], t['priority']) == expected for t in threads)
    return {'status': '已符合' if ok else '待调整'}

"""Read, write, format and semantically compare all supported change types."""

from pathlib import Path

from .linux import optional
from .state import TuningError, cpu_set, format_cpu_list, parse_cpumask

BOOT_CHANGE_KINDS = {'grub_isolation'}


def is_boot_change(change):
    return change['kind'] in BOOT_CHANGE_KINDS


def change_label(change):
    kind = change['kind']
    if kind == 'file':
        return change.get('label') or change['path']
    if kind == 'cpumask':
        return change.get('label') or change['path']
    if kind == 'link_up':
        return f"网口 {change['iface']} 链路启用"
    if kind == 'channels':
        return f"网口 {change['iface']} 队列数 (channels)"
    if kind == 'pause':
        return f"网口 {change['iface']} 流控 (pause)"
    if kind == 'irq':
        return f"IRQ {change['irq']} 亲和性"
    if kind == 'irq_deferred':
        return f"网口 {change['iface']} IRQ 亲和性（队列/链路就绪后绑定）"
    if kind == 'irq_priority_deferred':
        return f"网口 {change['iface']} IRQ 线程 FIFO 优先级（队列/链路就绪后设置）"
    if kind == 'coalesce':
        return f"网口 {change['iface']} 中断合并"
    if kind == 'task':
        return change.get('label') or f"NAPI 线程 TID {change['tid']}"
    if kind == 'irqbalance':
        return 'irqbalance CPU 避让规则'
    if kind == 'apt_auto_upgrades':
        return 'APT 自动升级配置 (20auto-upgrades)'
    if kind == 'systemd_unit':
        return f"systemd 自动升级单元 ({change['unit']})"
    if kind == 'snap_livepatch':
        return 'Canonical Livepatch 服务'
    if kind == 'grub_isolation':
        return 'GRUB 内核 CPU 隔离配置'
    return kind


def read_change(host, plan, change, optional_value=False):
    kind = change['kind']
    if kind in {'file', 'cpumask'}:
        value = optional(Path(change['path']))
    elif kind == 'link_up':
        try:
            value = 'up' if host.net(plan['iface'])['admin_up'] else 'down'
        except TuningError:
            value = None
    elif kind == 'channels':
        try:
            current = host.channels(plan['iface'])['current']
            value = {key: current[key] for key in change['after'] if key in current}
            if value.keys() != change['after'].keys():
                if optional_value:
                    return None
                raise TuningError('驱动未返回完整的队列数参数')
        except TuningError:
            if optional_value:
                return None
            raise
    elif kind == 'pause':
        try:
            current = host.pause(plan['iface'])
            value = {key: current[key] for key in change['after'] if key in current}
            if value.keys() != change['after'].keys():
                if optional_value:
                    return None
                raise TuningError('驱动未返回完整的流控参数')
        except TuningError:
            if optional_value:
                return None
            raise
    elif kind == 'irq':
        value = optional(host.irq_affinity(change['irq']))
    elif kind in {'irq_deferred', 'irq_priority_deferred'}:
        value = None
    elif kind == 'coalesce':
        try:
            current = host.coalesce(plan['iface'])
            value = {key: current[key] for key in change['after'] if key in current}
            if value.keys() != change['after'].keys():
                if optional_value:
                    return None
                raise TuningError('驱动未返回完整的中断合并参数')
        except TuningError:
            if optional_value:
                return None
            raise
    elif kind == 'task':
        value = host.task_info(change['tid'])
    elif kind == 'irqbalance':
        state = host.irqbalance_state()
        raw = state['banned_cpulist']
        value = format_cpu_list(cpu_set(raw)) if raw else None
    elif kind == 'apt_auto_upgrades':
        path = host.apt_auto_upgrades_path()
        value = path.read_text(encoding='utf-8') if path.is_file() else None
    elif kind == 'systemd_unit':
        value = host.unit_state(change['unit'])
    elif kind == 'snap_livepatch':
        value = host.livepatch_state()
    elif kind == 'grub_isolation':
        path = host.grub_dropin_path()
        value = path.read_text(encoding='utf-8') if path.is_file() else None
    else:
        raise TuningError(f'未知变更类型: {kind}')

    if value is None and not optional_value and kind not in {
        'irqbalance', 'apt_auto_upgrades', 'grub_isolation', 'irq_deferred', 'irq_priority_deferred',
    }:
        raise TuningError(f'无法读取 {change_label(change)}')
    return value


def set_change(host, plan, change, value, *, original_content=None):
    kind = change['kind']
    if kind in {'file', 'cpumask'}:
        Path(change['path']).write_text(str(value) + '\n', encoding='utf-8')
    elif kind == 'link_up':
        host.set_link_up(plan['iface'], up=(value == 'up'))
    elif kind == 'channels':
        host.set_channels(plan['iface'], value)
    elif kind == 'pause':
        host.set_pause(plan['iface'], value)
    elif kind == 'irq':
        host.irq_affinity(change['irq']).write_text(str(value) + '\n', encoding='utf-8')
    elif kind == 'coalesce':
        host.set_coalesce(plan['iface'], value)
    elif kind == 'task':
        host.set_task(change['tid'], value)
    elif kind == 'irqbalance':
        host.set_irqbalance_banned_cpus(value, original_content=original_content)
    elif kind == 'apt_auto_upgrades':
        host.write_apt_auto_upgrades(value)
    elif kind == 'systemd_unit':
        host.set_unit_state(change['unit'], value)
    elif kind == 'snap_livepatch':
        host.set_livepatch_state(value)
    elif kind == 'grub_isolation':
        host.write_grub_dropin(value)
    else:
        raise TuningError(f'不支持写入变更类型: {kind}')


def matches(change, actual, expected):
    kind = change['kind']
    if kind == 'cpumask':
        if actual is None or expected is None:
            return False
        try:
            return parse_cpumask(actual) == parse_cpumask(expected)
        except ValueError:
            return False
    if kind == 'irq':
        if actual is None or expected is None:
            return False
        return cpu_set(actual) == cpu_set(expected)
    if kind == 'irqbalance':
        if actual is None and expected is None:
            return True
        if actual is None or expected is None:
            return False
        return cpu_set(actual) == cpu_set(expected)
    if kind == 'task':
        if actual is None or expected is None:
            return False
        cpus_ok = True if expected.get('cpus') is None else (actual.get('cpus') == expected.get('cpus'))
        return (
            cpus_ok
            and actual.get('policy') == expected.get('policy')
            and actual.get('priority') == expected.get('priority')
        )
    return actual == expected


def effective_irq_matches(effective, requested):
    """Effective affinity on MSI/MSI-X may be a non-empty subset of requested CPUs."""
    if not effective or not requested:
        return False
    try:
        eff = cpu_set(effective)
        req = cpu_set(requested)
    except ValueError:
        return False
    return bool(eff) and eff.issubset(req)

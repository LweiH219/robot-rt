"""Read, write and compare the change types used by host transactions."""

from pathlib import Path

from .linux import cpu_set, optional
from .state import TuningError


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

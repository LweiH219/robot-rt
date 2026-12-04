"""Apply, verify and recover a single transaction within the current boot."""

import os
import subprocess
import sys
import time
from uuid import uuid4

from .changes import change_label, matches, read_change, set_change
from .linux import cpu_set, optional, wait_for
from .optimizations import irq_priority_above
from .state import TuningError, boot_id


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
    if irqs and irqs != actual['irqs']:
        errors.append('网卡 IRQ 集合已经变化')
    for change in plan['changes'] + state['napi_changes']:
        current = read_change(host, plan, change, optional_value=True)
        if not matches(change, current, change['after']):
            errors.append(f'{change_label(change)} 期望 {change["after"]}，读到 {current}')
        if change['kind'] == 'irq':
            effective = optional(host.irq_affinity(change['irq'], effective=True))
            if not matches(change, effective, change['after']):
                errors.append(f'{change_label(change)} 有效亲和性为 {effective}')
    if irqs and plan['layout'] == 'shared':
        names = host.task_names()
        for irq in irqs:
            if not irq_priority_above(host.irq_tasks(irq, names), plan['soem']['thread_priority']):
                errors.append(f'IRQ {irq} 缺少优先级高于 SOEM 的 FIFO 线程')
    if 'napi' in plan.get('selected', ['napi']) and set(host.napi(plan['iface'])) != {
            change['tid'] for change in state['napi_changes']}:
        errors.append('网卡的 NAPI 线程集合已经变化')
    delivery = {'status': '未验证' if irqs else '未选择 IRQ 绑核'}
    if observe and irqs and not errors:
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


def apply(host, journal, plan, owner='manual'):
    if plan['blockers']:
        journal.event('apply_blocked', None, owner=owner, iface=plan['iface'], blockers=plan['blockers'])
        raise TuningError('\n'.join(plan['blockers']))
    if journal.path.exists():
        raise TuningError(f'已有配置或未完成的操作，请先 verify 或 rollback（{journal.path}）')
    transaction = uuid4().hex
    # Preview values can be stale. Only execution settings belong in recovery state.
    plan = {key: value for key, value in plan.items()
            if key not in {'blockers', 'warnings', 'napi_threads', 'item_status'}}
    plan['changes'] = [{key: value for key, value in change.items() if key != 'current'}
                       for change in plan['changes']]
    state = {'id': transaction, 'boot_id': boot_id(), 'status': 'applying', 'owner': owner, 'plan': plan,
             'napi_changes': [], 'undo': []}
    journal.event('apply_started', transaction, owner=owner, iface=plan['iface'], layout=plan['layout'],
                  selected=plan['selected'],
                  net_cpu=plan['net_cpu'], soem=plan['soem'], napi_priority=plan['napi_priority'])
    journal.save(state)
    try:
        irqs = [change['irq'] for change in plan['changes'] if change['kind'] == 'irq']
        device = verify_interface(host, plan)
        if irqs and device['irqs'] != irqs:
            raise TuningError('规划之后网卡 IRQ 集合已变化')
        for change in plan['changes']:
            apply_change(host, journal, state, change)
        if 'napi' in plan['selected']:
            names = wait_for(lambda: host.napi(plan['iface']), '启用 threaded NAPI 后未找到网卡的 NAPI 线程')
            for tid, name in sorted(names.items()):
                thread = host.task_info(tid)
                if thread is None or thread['name'] != name:
                    raise TuningError(f'NAPI TID {tid} 在应用期间变化')
                change = {'kind': 'task', 'tid': tid, 'after': {
                    **thread, 'cpus': [plan['net_cpu']], 'policy': os.SCHED_FIFO, 'priority': plan['napi_priority']}}
                apply_change(host, journal, state, change)
                state['napi_changes'].append(change)
        if irqs:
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

"""Transactional apply, readback & passive IRQ verification, and drift-safe rollback."""

from copy import deepcopy
import os
from pathlib import Path
import subprocess
import sys
import time
from uuid import uuid4

from .changes import change_label, effective_irq_matches, is_boot_change, matches, read_change, set_change
from .linux import optional, wait_for
from .optimizations import irq_priority_above
from .profile import match_interface
from .state import TuningError, cpu_set


def _resolve_live_interface(host, plan):
    """Re-identify the target network interface using its stable hardware binding."""
    binding = plan.get('interface_binding')
    if binding:
        nic = match_interface(binding, host.list_wired_interfaces())
        if nic is None:
            raise TuningError('无法定位已绑定的 EtherCAT 网口')
        return nic
    if plan.get('iface'):
        return host.net(plan['iface'])
    return None


def _readback_after_write(host, plan, change, expected, *, optional_value=False, wait_seconds=0.5):
    """Read back a written value, allowing brief asynchronous kernel settle (e.g. cpufreq PM QoS)."""
    actual = read_change(host, plan, change, optional_value=optional_value)
    if matches(change, actual, expected):
        return actual
    if change['kind'] in {'file', 'cpumask', 'channels', 'pause', 'coalesce', 'systemd_unit', 'snap_livepatch'} and wait_seconds > 0:
        deadline = time.monotonic() + wait_seconds
        while time.monotonic() < deadline:
            time.sleep(0.02)
            actual = read_change(host, plan, change, optional_value=optional_value)
            if matches(change, actual, expected):
                return actual
    return actual


def _apply_one(host, journal, state, plan, change):
    opt_val = change['kind'] in {'irqbalance', 'apt_auto_upgrades', 'grub_isolation'}
    before = read_change(host, plan, change, optional_value=opt_val)
    if matches(change, before, change['after']):
        journal.event('change_skipped', state['id'], target=change_label(change), value=before)
        return False

    undo_entry = deepcopy(change)
    if change['kind'] == 'task' and change['after'].get('cpus') is None and isinstance(before, dict):
        undo_entry['before'] = {**before, 'cpus': None}
    else:
        undo_entry['before'] = before
    if change['kind'] == 'irqbalance':
        cfg_path = Path(change['config_path'])
        undo_entry['original_content'] = cfg_path.read_text(encoding='utf-8') if cfg_path.is_file() else None

    state['undo'].append(undo_entry)
    journal.save(state)
    journal.event('change_started', state['id'], target=change_label(change), before=before, after=change['after'])
    set_change(host, plan, change, change['after'])
    actual = _readback_after_write(
        host, plan, change, change['after'],
        optional_value=opt_val,
    )
    if not matches(change, actual, change['after']):
        raise TuningError(f"{change_label(change)} 写入后回读不匹配: 期望 {change['after']}，实际 {actual}")
    journal.event('change_verified', state['id'], target=change_label(change), actual=actual)
    return True


def _resolve_deferred_irqs(host, plan, deferred):
    """After link_up brings a NIC administratively UP, wait for MSI/MSI-X IRQs and validate them."""
    iface = plan['iface']
    net = wait_for(
        lambda: (info if (info := host.net(iface))['irqs'] else None),
        f'网口 {iface} 启用后仍未注册 PCI MSI/MSI-X IRQ',
        seconds=5.0,
    )
    resolved = []
    for irq in net['irqs']:
        detail = net['irq_details'][irq]
        if detail.get('managed') is True:
            raise TuningError(f'IRQ {irq} 由内核托管 (IRQD_AFFINITY_MANAGED)，拒绝改写')
        if detail.get('shared') is True:
            raise TuningError(f'IRQ {irq} 为共享中断，拒绝修改设备级亲和性')
        if not detail.get('writable'):
            raise TuningError(f'IRQ {irq} 亲和性文件不可写')
        if detail.get('requested') is None or detail.get('effective') is None:
            raise TuningError(f'IRQ {irq} 缺少可核验的亲和性接口')
        resolved.append({
            'kind': 'irq',
            'opt': 'irq',
            'iface': iface,
            'irq': irq,
            'device': net['device'],
            'pci_address': net['pci_address'],
            'after': deferred['after'],
        })
    return resolved


def _resolve_deferred_irq_priorities(host, plan, deferred):
    """After link_up / nic_queues stabilizes MSI-X IRQs, discover irq/<IRQ>-* threads."""
    iface = plan['iface']
    net = wait_for(
        lambda: (info if (info := host.net(iface))['irqs'] else None),
        f'网口 {iface} 仍未发现 PCI MSI/MSI-X IRQ',
        seconds=5.0,
    )

    def _find_tasks():
        names = host.task_names()
        found = []
        for irq in net['irqs']:
            for task in host.irq_tasks(irq, names):
                found.append((irq, task))
        return found if found else None

    tasks = wait_for(
        _find_tasks,
        f'未找到网口 {iface} 对应的 PREEMPT_RT 中断线程 (irq/<IRQ>-*)',
        seconds=3.0,
    )
    resolved = []
    for irq, task in tasks:
        resolved.append({
            'kind': 'task',
            'opt': 'irq_priority',
            'tid': task['tid'],
            'label': f"IRQ {irq} 线程 {task['name']} (TID {task['tid']})",
            'after': {
                'name': task['name'],
                'start_time': task['start_time'],
                'cpus': None,
                'policy': deferred['after']['policy'],
                'priority': deferred['after']['priority'],
            },
        })
    return resolved


def verify(host, state, observe=0):
    """Readback-verify all applied changes and optionally passively observe IRQ counts."""
    plan = state['plan']
    errors = []
    warnings = []
    grub_status = None

    needs_net = any(
        c['kind'] in {'link_up', 'channels', 'pause', 'coalesce', 'irq', 'task'}
        or (c['kind'] == 'file' and c.get('opt') == 'napi')
        for c in (
            plan['changes']
            + state.get('resolved_irq_changes', [])
            + state.get('irq_priority_changes', [])
            + state.get('napi_changes', [])
        )
    )
    actual_net = None
    if needs_net:
        try:
            actual_net = _resolve_live_interface(host, plan)
            plan = {**plan, 'iface': actual_net['name']}
        except TuningError as exc:
            errors.append(str(exc))

    concrete_changes = [
        c for c in plan['changes'] if c['kind'] not in {'irq_deferred', 'irq_priority_deferred'}
    ] + state.get('resolved_irq_changes', []) + state.get('irq_priority_changes', []) + state.get('napi_changes', [])

    irq_changes = [c for c in concrete_changes if c['kind'] == 'irq']
    if irq_changes and actual_net is not None:
        expected_irqs = sorted(c['irq'] for c in irq_changes)
        if expected_irqs != actual_net['irqs']:
            errors.append(f"网卡 IRQ 集合已变化: 期望 {expected_irqs}，当前 {actual_net['irqs']}")

    for change in concrete_changes:
        current = read_change(host, plan, change, optional_value=True)
        if not matches(change, current, change['after']):
            errors.append(f"{change_label(change)} 期望 {change['after']}，实际读到 {current}")
        if change['kind'] == 'irq':
            effective = optional(host.irq_affinity(change['irq'], effective=True))
            if not effective_irq_matches(effective, change['after']):
                errors.append(f"IRQ {change['irq']} 有效亲和性为 {effective}，不在目标集合 {change['after']} 内")
        elif change['kind'] == 'grub_isolation':
            live_iso = host.grub_isolation_state()['live_isolated_cpus']
            if set(change['target_cpus']).issubset(set(live_iso)):
                grub_status = '已生效'
            else:
                grub_status = '已写入 GRUB，待重启生效'
                warnings.append('GRUB CPU 隔离已写入配置文件，需重启主机后生效')

    if irq_changes and plan.get('layout') == 'shared':
        names = host.task_names()
        for change in irq_changes:
            tasks = host.irq_tasks(change['irq'], names)
            if tasks and not irq_priority_above(tasks, plan['soem']['thread_priority']):
                errors.append(f"IRQ {change['irq']} 缺少优先级高于 SOEM 的 FIFO 线程")

    if 'napi' in plan.get('selected', []) and plan.get('napi_threaded', True) and actual_net is not None:
        live_napi = set(host.napi(actual_net['name']))
        recorded_napi = {c['tid'] for c in state.get('napi_changes', [])}
        if live_napi != recorded_napi:
            errors.append(f'网卡 NAPI 线程集合已变化: 记录 {sorted(recorded_napi)}，当前 {sorted(live_napi)}')

    delivery = {'status': '未观测' if irq_changes else '未启用 IRQ 绑核'}
    if observe > 0 and irq_changes and not errors:
        irqs = [c['irq'] for c in irq_changes]
        target_by_irq = {c['irq']: cpu_set(c['after']) for c in irq_changes}
        before = host.irq_counts(irqs)
        time.sleep(observe)
        after = host.irq_counts(irqs)
        if any(after[irq].keys() != before[irq].keys() for irq in irqs):
            raise TuningError('观测期间在线 CPU 集合发生变化，请重新观测')
        delta = {
            irq: {cpu: after[irq][cpu] - before[irq][cpu] for cpu in after[irq]}
            for irq in irqs
        }
        if any(count < 0 for counts in delta.values() for count in counts.values()):
            raise TuningError('观测期间 IRQ 计数重置，请重新观测')
        wrong = any(
            count > 0 and cpu not in target_by_irq[irq]
            for irq, counts in delta.items()
            for cpu, count in counts.items()
        )
        active = any(
            count > 0 and cpu in target_by_irq[irq]
            for irq, counts in delta.items()
            for cpu, count in counts.items()
        )
        delivery = {
            'status': '失败' if wrong else ('通过' if active else '无 IRQ 流量'),
            'seconds': observe,
            'delta': delta,
        }
        if wrong:
            errors.append('被动观测期间检测到目标网卡 IRQ 投递到了目标核之外的 CPU')

    return {
        'ok': not errors,
        'errors': errors,
        'warnings': warnings,
        'grub_status': grub_status,
        'delivery': delivery,
    }


def rollback(host, journal, state=None, *, force=False):
    """Restore recorded changes in reverse order with external-drift protection."""
    if state is None:
        state = journal.load(discard_stale=True)
        if state is None:
            return {'status': '当前启动内没有待回滚的 robot-rt 运行时更改', 'restored': [], 'conflicts': [], 'skipped': []}

    plan = state['plan']
    tx_id = state['id']
    audit_errors = []

    def log(event, **details):
        try:
            journal.event(event, tx_id, **details)
        except OSError as exc:
            audit_errors.append(str(exc))

    log('rollback_started', owner=state.get('owner'), pending=len(state.get('undo', [])), force=force)

    restored = []
    skipped = []
    conflicts = []

    # Refresh live interface list once if IRQ changes need ownership verification
    interfaces = None
    if any(c['kind'] == 'irq' for c in state.get('undo', [])):
        interfaces = host.list_wired_interfaces()

    for change in list(reversed(state.get('undo', []))):
        kind = change['kind']
        before = change['before']
        label = change_label(change)
        try:
            if kind == 'irq' and not force:
                # Ensure IRQ still belongs to the bound PCI device
                matched_dev = next(
                    (
                        nic for nic in (interfaces or [])
                        if (change.get('device') and nic.get('device') == change['device'])
                        or (change.get('pci_address') and nic.get('pci_address') == change['pci_address'])
                    ),
                    None,
                )
                if matched_dev is None or change['irq'] not in matched_dev['irqs']:
                    conflicts.append({'target': label, 'reason': '该 IRQ 已不再属于原绑定 PCI 网卡，拒绝写入'})
                    log('restore_conflict', target=label, reason='irq_reassigned')
                    continue

            current = read_change(host, plan, change, optional_value=True)

            if kind == 'task':
                if current is None or (current['name'], current['start_time']) != (before['name'], before['start_time']):
                    skipped.append(label)
                    log('restore_skipped', target=label, reason='task_exited_or_reused')
                    state['undo'].remove(change)
                    journal.save(state)
                    continue

            if matches(change, current, before):
                skipped.append(label)
                log('restore_skipped', target=label, reason='already_at_original')
                state['undo'].remove(change)
                journal.save(state)
                continue

            if not force and not matches(change, current, change['after']):
                conflicts.append({
                    'target': label,
                    'reason': f"外部已修改该项（当前值 {current!r}，robot-rt 写入值为 {change['after']!r}）；如需强行恢复请加 --force",
                })
                log('restore_conflict', target=label, current=current, expected=change['after'])
                continue

            log('restore_started', target=label, current=current, restore_to=before)
            set_change(host, plan, change, before, original_content=change.get('original_content'))
            after_restore = _readback_after_write(
                host, plan, change, before,
                optional_value=(kind in {'irqbalance', 'apt_auto_upgrades', 'grub_isolation'}),
            )
            if not matches(change, after_restore, before):
                raise TuningError(f'恢复后回读不匹配: 期望 {before!r}，实际 {after_restore!r}')
            if kind == 'irq':
                eff = optional(host.irq_affinity(change['irq'], effective=True))
                if not effective_irq_matches(eff, before):
                    raise TuningError(f'恢复后 IRQ 有效亲和性异常: {eff}')

            restored.append(label)
            log('restore_verified', target=label, restored=before)
            state['undo'].remove(change)
            journal.save(state)
        except (OSError, TuningError, subprocess.TimeoutExpired) as exc:
            conflicts.append({'target': label, 'reason': str(exc)})
            log('restore_failed', target=label, error=str(exc))

    if not state.get('undo'):
        journal.clear()
        log('rollback_completed', restored=len(restored), skipped=len(skipped))
        status = '主机配置已完整回滚'
    else:
        log('rollback_partial', conflicts=len(conflicts), remaining=len(state['undo']))
        status = '部分配置存在冲突或恢复失败，请人工核查后重试'

    if audit_errors:
        conflicts.append({'target': 'audit_log', 'reason': f'审计日志写入失败: {audit_errors[0]}'})

    return {'status': status, 'restored': restored, 'skipped': skipped, 'conflicts': conflicts}


def apply(host, journal, plan, *, owner='manual', skip_boot_changes=False):
    """Apply a validated plan transactionally; automatically roll back on any failure."""
    if plan['blockers']:
        try:
            journal.event('apply_blocked', None, owner=owner, profile=plan.get('profile_name'), blockers=plan['blockers'])
        except OSError:
            pass
        raise TuningError('存在阻塞项，已中止应用:\n' + '\n'.join(f'- {b}' for b in plan['blockers']))

    existing = journal.load(discard_stale=True)
    if existing is not None:
        raise TuningError(f"当前启动已有活动事务 ({existing['id'][:8]})，请先执行 verify 或 rollback")

    tx_id = uuid4().hex
    clean_plan = {
        key: deepcopy(value)
        for key, value in plan.items()
        if key not in {'blockers', 'warnings', 'napi_threads', 'item_status'}
    }
    clean_plan['changes'] = [
        {k: v for k, v in change.items() if k not in {'current', 'effective_before'}}
        for change in clean_plan['changes']
        if not (skip_boot_changes and is_boot_change(change))
    ]

    state = {
        'id': tx_id,
        'boot_id': journal.current_boot_id(),
        'status': 'applying',
        'owner': owner,
        'plan': clean_plan,
        'resolved_irq_changes': [],
        'irq_priority_changes': [],
        'napi_changes': [],
        'undo': [],
        'reboot_required': False,
    }
    journal.event(
        'apply_started', tx_id, owner=owner, profile=clean_plan.get('profile_name'),
        iface=clean_plan.get('iface'), layout=clean_plan.get('layout'),
        selected=clean_plan.get('selected'), net_cpu=clean_plan.get('net_cpu'),
        soem=clean_plan.get('soem'), napi_priority=clean_plan.get('napi_priority'),
    )
    journal.save(state)

    try:
        # Re-verify hardware binding before mutating any network parameters
        if clean_plan.get('interface_binding'):
            live_nic = _resolve_live_interface(host, clean_plan)
            clean_plan['iface'] = live_nic['name']
            clean_plan['soem']['bus_name'] = live_nic['name']
            for change in clean_plan['changes']:
                if 'iface' in change:
                    change['iface'] = live_nic['name']

        applied_irqs = []
        for change in clean_plan['changes']:
            if change['kind'] == 'irq_deferred':
                resolved = _resolve_deferred_irqs(host, clean_plan, change)
                state['resolved_irq_changes'].extend(resolved)
                journal.save(state)
                for irq_change in resolved:
                    _apply_one(host, journal, state, clean_plan, irq_change)
                    applied_irqs.append(irq_change)
                continue

            if change['kind'] == 'irq_priority_deferred':
                resolved = _resolve_deferred_irq_priorities(host, clean_plan, change)
                state['irq_priority_changes'].extend(resolved)
                journal.save(state)
                for task_change in resolved:
                    _apply_one(host, journal, state, clean_plan, task_change)
                continue

            changed = _apply_one(host, journal, state, clean_plan, change)
            if change['kind'] == 'irq':
                applied_irqs.append(change)
            elif change['kind'] == 'grub_isolation' and changed:
                state['reboot_required'] = True

        if 'napi' in clean_plan['selected'] and clean_plan.get('napi_threaded', True):
            names = wait_for(
                lambda: host.napi(clean_plan['iface']),
                f"启用 threaded NAPI 后未发现网口 {clean_plan['iface']} 的 NAPI 线程",
                seconds=3.0,
            )
            for tid, name in sorted(names.items()):
                thread = host.task_info(tid)
                if thread is None or thread['name'] != name:
                    raise TuningError(f'NAPI 线程 TID {tid} 在应用期间失效或变化')
                task_change = {
                    'kind': 'task',
                    'opt': 'napi',
                    'tid': tid,
                    'after': {
                        **thread,
                        'cpus': [clean_plan['net_cpu']],
                        'policy': os.SCHED_FIFO,
                        'priority': clean_plan['napi_priority'],
                    },
                }
                _apply_one(host, journal, state, clean_plan, task_change)
                state['napi_changes'].append(task_change)
                journal.save(state)

        if applied_irqs:
            wait_for(
                lambda: all(
                    effective_irq_matches(
                        optional(host.irq_affinity(c['irq'], effective=True)),
                        c['after'],
                    )
                    for c in applied_irqs
                ),
                'IRQ 有效亲和性未在预期时间内收敛到目标 CPU 集合',
                seconds=3.0,
            )

        verification = verify(host, state)
        if not verification['ok']:
            raise TuningError('应用后核验失败:\n' + '\n'.join(f'- {e}' for e in verification['errors']))

        state['status'] = 'applied'
        journal.save(state)
        journal.event(
            'apply_completed', tx_id,
            changes_recorded=len(state['undo']),
            reboot_required=state['reboot_required'],
        )
        return {
            'transaction': tx_id,
            'changes_applied': len(state['undo']),
            'reboot_required': state['reboot_required'],
            **verification,
        }
    except (Exception, KeyboardInterrupt) as exc:
        try:
            journal.event('apply_failed', tx_id, error=str(exc) or type(exc).__name__)
        except OSError as log_err:
            print(f'robot-rt: 审计日志写入失败: {log_err}', file=sys.stderr)
        try:
            rb = rollback(host, journal, state, force=True)
            if rb['conflicts']:
                detail = '; '.join(f"{c['target']}: {c['reason']}" for c in rb['conflicts'])
                raise TuningError(f'应用失败 ({exc})，且回滚存在异常: {detail}') from exc
        except TuningError:
            raise
        except Exception as rb_err:
            raise TuningError(f'应用失败 ({exc})，回滚异常: {rb_err}') from exc
        raise TuningError(f'应用失败，已自动回滚本次更改: {exc}') from exc

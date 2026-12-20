"""Zero-dependency interactive terminal menu for Robot-RT."""

import os
import sys

from .boot import BootInstall
from .changes import change_label, is_boot_change
from .optimizations import OPTIMIZATIONS
from .planner import build_host_profile, choose_cpus, create_plan, probe, soem_yaml_snippet
from .profile import interface_binding_from_net, merged_optimizations
from .state import TuningError, format_cpu_list
from .transaction import apply, rollback, verify


def _use_color():
    return sys.stdout.isatty() and not os.environ.get('NO_COLOR')


def _style(text, code):
    if not _use_color():
        return text
    return f'\033[{code}m{text}\033[0m'


def _status_badge(status):
    colors = {
        '已符合': '32',
        '已生效': '32',
        '待调整': '33',
        '待重启生效': '36',
        '阻塞': '31',
        '无法核验': '31',
        '已禁用': '90',
    }
    code = colors.get(status)
    return _style(status, code) if code else status


def render_topology_summary(report):
    topo = report['topology']
    online = [r for r in topo if r['online']]
    p_cpus = [r['cpu'] for r in online if r['type'] == 'P']
    e_cpus = [r['cpu'] for r in online if r['type'] == 'E']
    phys_cores = sorted({tuple(r['siblings']) for r in online if r['siblings']})
    parts = [f"在线逻辑核 {len(online)} 个 / 物理核 {len(phys_cores)} 个"]
    if p_cpus:
        parts.append(f"P 核: {format_cpu_list(p_cpus)}")
    if e_cpus:
        parts.append(f"E 核: {format_cpu_list(e_cpus)}")
    if report['kernel']['isolated_cpus']:
        parts.append(f"当前已隔离: {format_cpu_list(report['kernel']['isolated_cpus'])}")
    return ' | '.join(parts)


def render_plan_preview(plan):
    lines = []
    lines.append(_style(f"=== 方案预览: {plan['profile_name']} ===", '1;36'))
    napi_desc = (
        f"FIFO {plan['napi_priority']}"
        if plan.get('napi_threaded', True)
        else f"IRQ FIFO {plan.get('irq_priority', 95)} (threaded=0)"
    )
    lines.append(
        f"布局: {plan['layout']} | 网口: {plan['iface'] or '未绑定'} "
        f"| SOEM: CPU{plan['soem']['thread_cpu']} FIFO {plan['soem']['thread_priority']} "
        f"| 网卡: CPU{plan['net_cpu']} {napi_desc}"
    )
    if plan['blockers']:
        lines.append(_style('\n[阻塞项 - 解决前不可应用]', '1;31'))
        for item in plan['blockers']:
            lines.append(f'  ! {item}')
    if plan['warnings']:
        lines.append(_style('\n[注意事项]', '1;33'))
        for item in plan['warnings']:
            lines.append(f'  * {item}')

    runtime_changes = [c for c in plan['changes'] if not is_boot_change(c)]
    boot_changes = [c for c in plan['changes'] if is_boot_change(c)]

    lines.append(_style('\n[运行时变更（即时生效，可回滚）]', '1'))
    if not runtime_changes:
        lines.append('  (无)')
    for c in runtime_changes:
        cur = c.get('current')
        extra = f" (有效核: {c['effective_before']})" if c.get('effective_before') else ''
        lines.append(f"  - {change_label(c)}: {cur!r} -> {c['after']!r}{extra}")
    if 'napi' in plan['selected'] and plan.get('napi_threaded', True):
        lines.append(f"  - NAPI 线程调度: 绑定 CPU{plan['net_cpu']} + SCHED_FIFO {plan['napi_priority']}")

    if boot_changes:
        lines.append(_style('\n[内核启动项变更（需重启主机生效）]', '1;35'))
        for c in boot_changes:
            lines.append(f"  - {change_label(c)} ({c['path']})")
            lines.append(f"    隔离 CPU 集合: {format_cpu_list(c['target_cpus'])}")

    lines.append(_style('\n[SOEM 主站建议配置片段 (master_config.yaml)]', '1;32'))
    for row in soem_yaml_snippet(plan).splitlines():
        lines.append(f'  {row}')
    return '\n'.join(lines)


def _prompt(text, default=None):
    suffix = f' [{default}]' if default is not None else ''
    try:
        raw = input(f'{text}{suffix}: ').strip()
    except EOFError:
        return ''
    return raw if raw else ('' if default is None else str(default))


def _confirm(question):
    ans = _prompt(f'{question} (y/N)', 'N').lower()
    return ans in {'y', 'yes'}


def _pick_or_init_host(host, journal, manager, initial_ref=None):
    if initial_ref:
        return manager.load(initial_ref, kind='host')

    profiles = manager.list_profiles()
    hosts = profiles['hosts']
    local_host = (probe(host)['kernel']['host'].split('.')[0] or '').lower()
    active_boot_name = None
    try:
        boot_st = BootInstall(journal).status()
        if boot_st.get('profile') and isinstance(boot_st['profile'], dict):
            active_boot_name = boot_st['profile'].get('name')
    except Exception:
        pass

    if len(hosts) == 1 and (
        hosts[0].stem.lower() == local_host
        or (active_boot_name and hosts[0].stem == active_boot_name)
    ):
        return manager.load(hosts[0], kind='host')

    if hosts:
        print(_style('\n检测到工作区中已有主机配置（可为本机配置或其他工控机的云端备份）:', '1'))
        default_idx = '0'
        for idx, path in enumerate(hosts, 1):
            tags = []
            if active_boot_name and path.stem == active_boot_name:
                tags.append('当前开机固化')
                default_idx = str(idx)
            elif path.stem.lower() == local_host and default_idx == '0':
                tags.append('匹配本机主机名')
                default_idx = str(idx)
            suffix = f" [{' / '.join(tags)}]" if tags else ''
            print(f'  {idx}. {path.stem} ({path}){suffix}')
        print('  0. 从模板新建本机配置')
        choice = _prompt('请选择编号', default_idx)
        if choice.isdigit():
            num = int(choice)
            if 1 <= num <= len(hosts):
                return manager.load(hosts[num - 1], kind='host')

    # Initialize a new host profile from a template
    templates = profiles['templates']
    if not templates:
        raise TuningError('工作区中未找到任何配置模板 (configs/templates/*.json)')
    print(_style('\n选择用于本机的配置模板:', '1'))
    loaded = [manager.load(path, kind='template') for path in templates]
    for idx, (_, tpl) in enumerate(loaded, 1):
        print(f"  {idx}. {tpl['name']} - {tpl.get('description', '')}")
    choice = _prompt('模板编号', '1')
    idx = int(choice) - 1 if choice.isdigit() and 1 <= int(choice) <= len(loaded) else 0
    _, template = loaded[idx]

    report = probe(host)
    ifaces = report['interfaces']
    if not ifaces:
        raise TuningError('未检测到任何 PCI 有线网卡')
    iface_name = ifaces[0]['name']
    if len(ifaces) > 1:
        print(_style('\n选择专用 EtherCAT 有线网口:', '1'))
        for i, nic in enumerate(ifaces, 1):
            route_tag = ' [默认路由!]' if nic['default_route'] else ''
            print(
                f"  {i}. {nic['name']}  {nic['operstate']}  驱动={nic['driver'] or '?'}  "
                f"PCI={nic['pci_address'] or '?'}  IRQ数={len(nic['irqs'])}{route_tag}"
            )
        pick = _prompt('网口编号', '1')
        if pick.isdigit() and 1 <= int(pick) <= len(ifaces):
            iface_name = ifaces[int(pick) - 1]['name']

    default_name = report['kernel']['host'].split('.')[0] or 'robot-host'
    host_name = _prompt('本机配置名', default_name)
    profile = build_host_profile(host, template, name=host_name, iface=iface_name)
    saved = manager.save(profile, overwrite=True)
    print(_style(f'已生成并保存本机配置: {saved}', '32'))
    return saved, profile


def _edit_host_settings(host, manager, profile, report):
    print(_style('\n=== 修改本机基础参数 ===', '1'))
    print(f"当前拓扑: {render_topology_summary(report)}")
    print('  1. 切换布局 (split / shared) 与重算 CPU')
    print('  2. 手动指定 SOEM CPU / 网卡 CPU / 优先级')
    print('  3. 重新绑定 EtherCAT 网卡')
    print('  4. 修改高级参数（Governor/EPP/RT节流/隔离CPU）')
    print('  0. 返回')
    sel = _prompt('选择', '0')
    if sel == '1':
        new_layout = 'shared' if profile['layout'] == 'split' else 'split'
        s_cpu, n_cpu = choose_cpus(report['topology'], layout=new_layout)
        profile['layout'] = new_layout
        profile['soem_cpu'] = s_cpu
        profile['net_cpu'] = n_cpu
        profile['napi_priority'] = 45 if new_layout == 'shared' else 90
        manager.save(profile, overwrite=True)
        print(_style(f'已切换为 {new_layout}，SOEM=CPU{s_cpu}，网卡/NAPI=CPU{n_cpu}', '32'))
    elif sel == '2':
        s_raw = _prompt('SOEM CPU 编号', profile['soem_cpu'])
        n_raw = _prompt('网卡 IRQ/NAPI CPU 编号', profile['net_cpu'])
        sp_raw = _prompt('SOEM FIFO 优先级 (1-99)', profile.get('soem_priority', 40))
        np_raw = _prompt('NAPI FIFO 优先级 (1-99)', profile.get('napi_priority', 90))
        s_cpu, n_cpu = choose_cpus(report['topology'], profile['layout'], int(s_raw), int(n_raw))
        profile['soem_cpu'] = s_cpu
        profile['net_cpu'] = n_cpu
        profile['soem_priority'] = int(sp_raw)
        profile['napi_priority'] = int(np_raw)
        manager.save(profile, overwrite=True)
        print(_style('已更新 CPU 与优先级设置。', '32'))
    elif sel == '3':
        ifaces = report['interfaces']
        if not ifaces:
            print(_style('未检测到有线网卡。', '31'))
            return
        for i, nic in enumerate(ifaces, 1):
            route_tag = ' [默认路由!]' if nic['default_route'] else ''
            print(f"  {i}. {nic['name']}  {nic['operstate']}  PCI={nic['pci_address'] or '?'}  MAC={nic['permanent_mac'] or '?'}{route_tag}")
        pick = _prompt('网口编号', '1')
        if pick.isdigit() and 1 <= int(pick) <= len(ifaces):
            profile['interface'] = interface_binding_from_net(ifaces[int(pick) - 1])
            manager.save(profile, overwrite=True)
            print(_style(f"已绑定网口: {profile['interface']['name']}", '32'))
    elif sel == '4':
        opts = merged_optimizations(profile)
        gov = _prompt('Governor 目标策略 (如 performance / powersave)', opts['governor'].get('value', 'performance'))
        scope = _prompt('Governor 作用范围 (rt_cpus / all)', opts['governor'].get('scope', 'rt_cpus'))
        turbo_off = _prompt('关闭 Intel Turbo? (y/n)', 'y' if opts['turbo'].get('disabled', True) else 'n').lower() == 'y'
        epp_val = _prompt('EPP 目标值 (如 performance / balance_performance)', opts['epp'].get('value', 'performance'))
        rt_us = _prompt('sched_rt_runtime_us (-1 关闭节流, 950000 默认)', opts['rt_throttling'].get('runtime_us', -1))
        opts['governor']['value'] = gov
        opts['governor']['scope'] = scope if scope in {'rt_cpus', 'all'} else 'rt_cpus'
        opts['turbo']['disabled'] = turbo_off
        opts['epp']['value'] = epp_val
        opts['rt_throttling']['runtime_us'] = int(rt_us)
        profile['optimizations'] = opts
        manager.save(profile, overwrite=True)
        print(_style('已保存高级参数。', '32'))


def run_menu(host, journal, manager, *, host_ref=None, allow_non_rt=False):
    """Run the interactive single-screen configuration & deployment menu."""
    if not sys.stdin.isatty():
        raise TuningError('交互菜单需要 TTY 终端，通过 SSH 执行请加 -t，或改用 CLI 子命令')

    profile_path, profile = _pick_or_init_host(host, journal, manager, initial_ref=host_ref)
    boot_mgr = BootInstall(journal)

    while True:
        plan, report = create_plan(host, profile, allow_non_rt=allow_non_rt)
        opts = merged_optimizations(profile)
        tx_state = None
        try:
            tx_state = journal.load(discard_stale=True)
        except TuningError:
            pass
        boot_st = boot_mgr.status()

        kernel = report['kernel']
        rt_label = _style('PREEMPT_RT', '32') if kernel['preempt_rt'] else _style('非实时内核', '31')
        boot_label = _style('已启用', '32') if boot_st['enabled'] else '未安装'
        tx_label = _style(f"已应用 ({tx_state['id'][:8]})", '32') if tx_state else '无活动事务'

        print('\n' + '=' * 76)
        print(_style(f" Robot-RT 工控机实时调优控制台  [{profile['name']}]", '1;36'))
        print('=' * 76)
        print(f" 主机: {kernel['host']} | 系统: {kernel['system']} | 内核: {kernel['release']} ({rt_label})")
        print(f" 拓扑: {render_topology_summary(report)}")
        print(
            f" 布局: {plan['layout']} | 网口: {plan['iface'] or '未匹配'} "
            f"| SOEM: CPU{plan['soem']['thread_cpu']}/FIFO{plan['soem']['thread_priority']} "
            f"| 网卡/NAPI: CPU{plan['net_cpu']}/FIFO{plan['napi_priority']}"
        )
        print(f" 状态: 运行时={tx_label} | 开机固化={boot_label} | 配置文件={profile_path.name}")
        print('-' * 76)

        for idx, opt in enumerate(OPTIMIZATIONS, 1):
            enabled = opts[opt.key].get('enabled', False)
            mark = '[x]' if enabled else '[ ]'
            scope_tag = '需重启' if opt.scope == 'boot' else '运行时'
            if enabled:
                st = plan['item_status'].get(opt.key, {'status': '未知'})
                badge = _status_badge(st['status'])
                reason = f" ({st['reason']})" if st.get('reason') else ''
            else:
                badge = _status_badge('已禁用')
                reason = ''
            print(f" {idx:>2}. {mark} {opt.label:<26} [{scope_tag}]  {badge}{reason}")

        if plan['blockers']:
            print(_style(f"\n 当前存在 {len(plan['blockers'])} 个阻塞项（输入 p 查看详情）", '31'))

        print('-' * 76)
        print(f' 指令: [1-{len(OPTIMIZATIONS)}] 切换开关 | [p] 预览与SOEM配置 | [a] 应用 | [v 5] 核验/观测5秒')
        print('       [r] 回滚 | [b] 开机固化 | [u] 卸载固化 | [c] 修改核/网卡/参数 | [q] 退出')
        raw = _prompt('请输入指令').strip()
        if not raw:
            continue
        parts = raw.split()
        cmd = parts[0].lower()

        try:
            if cmd == 'q':
                return 0
            if cmd.isdigit() and 1 <= int(cmd) <= len(OPTIMIZATIONS):
                opt = OPTIMIZATIONS[int(cmd) - 1]
                opts[opt.key]['enabled'] = not opts[opt.key].get('enabled', False)
                profile['optimizations'] = opts
                manager.save(profile, overwrite=True)
                continue
            if cmd == 'p':
                print('\n' + render_plan_preview(plan))
                input('\n按 Enter 返回菜单...')
            elif cmd == 'c':
                _edit_host_settings(host, manager, profile, report)
            elif cmd == 'a':
                print('\n' + render_plan_preview(plan))
                if plan['blockers']:
                    print(_style('\n存在阻塞项，无法执行应用。', '31'))
                elif _confirm('确认立即应用以上配置'):
                    with journal.lock():
                        result = apply(host, journal, plan, owner='manual')
                    print(_style(f"\n应用成功！共写入 {result['changes_applied']} 项（事务 {result['transaction'][:8]}）。", '32'))
                    if result['reboot_required']:
                        print(_style('提示: 已更新 GRUB CPU 隔离配置，重启主机后生效。', '36'))
                    input('\n按 Enter 继续...')
            elif cmd == 'v':
                obs = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
                state = journal.load(discard_stale=True)
                if state is None:
                    print(_style('当前没有由 robot-rt 应用的活动事务（可先按 p 查看实时状态，或按 a 应用）。', '33'))
                else:
                    res = verify(host, state, observe=obs)
                    badge = _style('通过', '32') if res['ok'] else _style('存在异常', '31')
                    print(f"\n核验结果: {badge} | IRQ 投递观测: {res['delivery']['status']}")
                    if res.get('grub_status'):
                        print(f"GRUB 隔离状态: {res['grub_status']}")
                    for err in res['errors']:
                        print(_style(f'  ! {err}', '31'))
                    for warn in res['warnings']:
                        print(_style(f'  * {warn}', '33'))
                input('\n按 Enter 继续...')
            elif cmd == 'r':
                if _confirm('确认回滚本次启动内的 robot-rt 运行时变更'):
                    with journal.lock():
                        res = rollback(host, journal)
                    print(f"\n{res['status']}（恢复 {len(res['restored'])} 项，跳过 {len(res['skipped'])} 项，冲突 {len(res['conflicts'])} 项）")
                    for c in res['conflicts']:
                        print(_style(f"  ! {c['target']}: {c['reason']}", '31'))
                    input('\n按 Enter 继续...')
            elif cmd == 'b':
                print('\n' + render_plan_preview(plan))
                if _confirm('确认安装/更新 systemd 开机固化服务'):
                    with journal.lock():
                        res = boot_mgr.install(profile, plan)
                    print(_style(f"\n{res['status']} ({res['paths']['unit']})", '32'))
                    input('\n按 Enter 继续...')
            elif cmd == 'u':
                include_grub = _confirm('是否同时清理受控 GRUB CPU 隔离文件')
                if _confirm('确认停用并卸载 robot-rt 开机固化服务'):
                    with journal.lock():
                        res = boot_mgr.remove(host=host, include_grub=include_grub)
                    print(_style(f"\n{res['status']}", '32'))
                    input('\n按 Enter 继续...')
            else:
                print(_style(f'无法识别的指令: {raw}', '33'))
        except (TuningError, ValueError, OSError) as exc:
            print(_style(f'\n操作失败: {exc}', '31'))
            input('按 Enter 继续...')

"""Command-line interface for Robot-RT (zero external dependencies)."""

import argparse
import json
import os
from pathlib import Path
import sys

from .boot import BootInstall, boot_apply, boot_rollback
from .linux import Linux
from .menu import render_plan_preview, render_topology_summary, run_menu
from .planner import build_host_profile, create_plan, probe, soem_yaml_snippet
from .profile import ProfileManager
from .state import Journal, TuningError, format_cpu_list, require_root
from .transaction import apply, rollback, verify

PACKAGE_ROOT = Path(__file__).resolve().parent.parent


def default_workspace():
    if PACKAGE_ROOT == Path('/usr/local/lib/robot-rt/boot'):
        return Path(os.environ.get('XDG_CONFIG_HOME', Path.home() / '.config')) / 'robot-rt/configs'
    return PACKAGE_ROOT / 'configs'


def emit(data, as_json):
    if as_json:
        print(json.dumps(data, ensure_ascii=False, indent=2))


def build_parser():
    p = argparse.ArgumentParser(
        prog='robot-rt',
        description='面向多台 x86 机器人工控机的一站式实时调优、核验与开机固化工具（零外部依赖）',
    )
    p.add_argument('--workspace', type=Path, default=default_workspace(), help='配置目录路径（默认 configs/）')
    p.add_argument('--json', action='store_true', help='以 JSON 格式输出结果（便于脚本集成）')

    sub = p.add_subparsers(dest='command')

    menu_p = sub.add_parser('menu', help='打开轻量级一屏交互菜单')
    menu_p.add_argument('--host', help='直接打开指定主机配置')
    menu_p.add_argument('--allow-non-rt', action='store_true', help='允许在非 PREEMPT_RT 环境下预览（仅调试）')

    probe_p = sub.add_parser('probe', help='只读探测主机内核、拓扑、电源、网卡与 GRUB 状态')
    probe_p.add_argument('--iface', help='指定重点探测的有线网口名')

    init_p = sub.add_parser('init', help='根据模板与本机硬件自动生成绑定配置文件')
    init_p.add_argument('--template', default='ethercat-split', help='模板名称或路径（默认 ethercat-split）')
    init_p.add_argument('--name', help='主机配置名（默认使用本机 hostname）')
    init_p.add_argument('--iface', help='指定 EtherCAT 有线网口（默认自动识别专用口）')
    init_p.add_argument('--layout', choices=('split', 'shared'), help='覆盖模板布局')
    init_p.add_argument('--soem-cpu', type=int, help='手动指定 SOEM 通信线程 CPU')
    init_p.add_argument('--net-cpu', type=int, help='手动指定网卡 IRQ/NAPI CPU')
    init_p.add_argument('--soem-priority', type=int, help='SOEM 线程 FIFO 优先级')
    init_p.add_argument('--napi-priority', type=int, help='NAPI 线程 FIFO 优先级')
    init_p.add_argument('--overwrite', action='store_true', help='覆盖同名主机配置')

    prof_p = sub.add_parser('profile', help='管理跨机模板与主机绑定配置')
    prof_sub = prof_p.add_subparsers(dest='profile_action', required=True)
    prof_sub.add_parser('list', help='列出模板与主机配置')
    show_p = prof_sub.add_parser('show', help='查看配置内容')
    show_p.add_argument('ref', help='配置名称或路径')
    exp_p = prof_sub.add_parser('export', help='导出配置供其他工控机共享')
    exp_p.add_argument('ref', help='配置名称或路径')
    exp_p.add_argument('output', type=Path, help='导出文件路径')
    imp_p = prof_sub.add_parser('import', help='导入模板或主机配置到工作区')
    imp_p.add_argument('file', type=Path, help='源 JSON 文件')
    imp_p.add_argument('--overwrite', action='store_true', help='允许覆盖同名配置')

    plan_p = sub.add_parser('plan', help='只读预览目标变更、阻塞项与 SOEM 配置片段')
    plan_p.add_argument('--host', required=True, help='主机配置名或路径')
    plan_p.add_argument('--allow-non-rt', action='store_true', help='跳过 PREEMPT_RT 检查（仅用于调试预览）')

    apply_p = sub.add_parser('apply', help='事务式应用本机实时配置（需 sudo）')
    apply_p.add_argument('--host', required=True, help='主机配置名或路径')
    apply_p.add_argument('--allow-non-rt', action='store_true', help='允许非 PREEMPT_RT 内核（仅限测试）')

    ver_p = sub.add_parser('verify', help='核验当前已应用的实时配置，可选被动观测 IRQ 投递')
    ver_p.add_argument('--observe', type=int, default=0, help='被动观测 IRQ 逐核计数秒数（如 5）')

    sub.add_parser('status', help='查看当前活动事务、开机固化与 GRUB 隔离状态')

    rb_p = sub.add_parser('rollback', help='按逆序安全回滚本次启动的运行时变更（需 sudo）')
    rb_p.add_argument('--force', action='store_true', help='忽略外部漂移强制恢复原值')

    hist_p = sub.add_parser('history', help='查看审计日志 (/var/log/robot-rt/audit.jsonl)')
    hist_p.add_argument('--limit', type=int, default=30, help='返回最近条数（默认 30）')

    bi_p = sub.add_parser('boot-install', help='安装或更新 systemd 开机固化服务（需 sudo）')
    bi_p.add_argument('--host', required=True, help='要固化的主机配置名或路径')
    bi_p.add_argument('--allow-non-rt', action='store_true', help=argparse.SUPPRESS)

    sub.add_parser('boot-status', help='查看开机固化服务状态')

    br_p = sub.add_parser('boot-remove', help='停用并卸载开机固化服务（需 sudo）')
    br_p.add_argument('--include-grub', action='store_true', help='同时删除受控 GRUB CPU 隔离文件并刷新 GRUB')

    ba_p = sub.add_parser('boot-apply', help=argparse.SUPPRESS)
    ba_p.add_argument('--profile', type=Path, required=True)
    sub.add_parser('boot-rollback', help=argparse.SUPPRESS)

    return p


def _ensure_installed_templates(workspace):
    installed_tpl = PACKAGE_ROOT / 'configs/templates'
    target_tpl = workspace / 'templates'
    if PACKAGE_ROOT == Path('/usr/local/lib/robot-rt/boot') and installed_tpl.is_dir():
        target_tpl.mkdir(parents=True, exist_ok=True)
        for src in installed_tpl.glob('*.json'):
            dst = target_tpl / src.name
            if not dst.exists():
                dst.write_bytes(src.read_bytes())


def run(args, *, host=None, journal=None):
    host = host or Linux()
    journal = journal or Journal()
    workspace = Path(args.workspace).resolve()
    _ensure_installed_templates(workspace)
    manager = ProfileManager(workspace)
    as_json = bool(args.json)

    cmd = args.command or 'menu'

    if cmd == 'menu':
        return run_menu(host, journal, manager, host_ref=getattr(args, 'host', None),
                        allow_non_rt=getattr(args, 'allow_non_rt', False))

    if cmd == 'probe':
        report = probe(host, interface_identity=args.iface)
        if as_json:
            emit(report, True)
        else:
            k = report['kernel']
            print(f"主机: {k['host']} | 系统: {k['system']} | 内核: {k['release']} | PREEMPT_RT: {k['preempt_rt']}")
            print(f"拓扑: {render_topology_summary(report)}")
            print(f"Turbo no_turbo={report['turbo']['intel_no_turbo']} | SMT={report['smt']['control']} | irqbalance运行={report['irqbalance']['running']}")
            print(f"GRUB 隔离文件={report['grub']['present']} (已管理={report['grub']['managed']}) | 当前内核隔离={format_cpu_list(report['grub']['live_isolated_cpus']) or '无'}")
            print('有线网口:')
            for nic in report['interfaces']:
                rt = ' [默认路由]' if nic['default_route'] else ''
                print(
                    f"  - {nic['name']}: {nic['operstate']} | 驱动={nic['driver'] or '?'} "
                    f"| PCI={nic['pci_address'] or '?'} | MAC={nic['permanent_mac'] or '?'} "
                    f"| IRQ={nic['irqs']} | threaded={nic['threaded']}{rt}"
                )
        return 0

    if cmd == 'init':
        _, template = manager.load(args.template, kind='template')
        profile = build_host_profile(
            host,
            template,
            name=args.name,
            iface=args.iface,
            soem_cpu=args.soem_cpu,
            net_cpu=args.net_cpu,
            layout=args.layout,
            soem_priority=args.soem_priority,
            napi_priority=args.napi_priority,
        )
        saved = manager.save(profile, overwrite=args.overwrite)
        plan, _ = create_plan(host, profile, allow_non_rt=True)
        out = {'path': str(saved), 'profile': profile, 'soem_yaml': soem_yaml_snippet(plan)}
        if as_json:
            emit(out, True)
        else:
            print(f'已生成主机配置: {saved}')
            print(
                f"布局={profile['layout']} | 网口={profile['interface']['name']} "
                f"(PCI={profile['interface'].get('pci_address')}, MAC={profile['interface'].get('permanent_mac')}) "
                f"| SOEM=CPU{profile['soem_cpu']} | 网卡/NAPI=CPU{profile['net_cpu']}"
            )
            print('\n建议填入 SOEM master_config.yaml:')
            print(soem_yaml_snippet(plan).rstrip())
        return 0

    if cmd == 'profile':
        if args.profile_action == 'list':
            listed = manager.list_profiles()
            data = {k: [p.stem for p in paths] for k, paths in listed.items()}
            if as_json:
                emit(data, True)
            else:
                print('模板 (templates):', ', '.join(data['templates']) or '(无)')
                print('主机 (hosts):    ', ', '.join(data['hosts']) or '(无)')
        elif args.profile_action == 'show':
            _, data = manager.load(args.ref)
            print(json.dumps(data, ensure_ascii=False, indent=2))
        elif args.profile_action == 'export':
            out = manager.export_profile(args.ref, args.output)
            if as_json:
                emit({'exported': str(out)}, True)
            else:
                print(f'已导出到: {out}')
        elif args.profile_action == 'import':
            saved = manager.import_profile(args.file, overwrite=args.overwrite)
            if as_json:
                emit({'imported': str(saved)}, True)
            else:
                print(f'已导入到: {saved}')
        return 0

    if cmd == 'plan':
        _, profile = manager.load(args.host, kind='host')
        plan, _ = create_plan(host, profile, allow_non_rt=args.allow_non_rt)
        if as_json:
            emit({'plan': plan, 'soem_yaml': soem_yaml_snippet(plan)}, True)
        else:
            print(render_plan_preview(plan))
        return 2 if plan['blockers'] else 0

    if cmd == 'apply':
        require_root()
        _, profile = manager.load(args.host, kind='host')
        plan, _ = create_plan(host, profile, allow_non_rt=args.allow_non_rt)
        with journal.lock():
            result = apply(host, journal, plan, owner='manual')
        if as_json:
            emit(result, True)
        else:
            print(f"应用成功（事务 {result['transaction'][:8]}），共记录 {result['changes_applied']} 项可回滚变更。")
            if result['reboot_required']:
                print('提示: 已写入 GRUB CPU 隔离配置，重启后生效。')
        return 0

    if cmd == 'verify':
        state = journal.load(discard_stale=True)
        if state is None:
            raise TuningError('当前启动没有由 robot-rt 应用的活动事务')
        result = verify(host, state, observe=args.observe)
        if as_json:
            emit(result, True)
        else:
            print(f"核验结果: {'通过' if result['ok'] else '失败'} | IRQ 观测: {result['delivery']['status']}")
            if result.get('grub_status'):
                print(f"GRUB 隔离: {result['grub_status']}")
            for err in result['errors']:
                print(f'  ! {err}')
            for warn in result['warnings']:
                print(f'  * {warn}')
        return 0 if result['ok'] else 1

    if cmd == 'status':
        state = None
        try:
            state = journal.load(discard_stale=True)
        except TuningError as exc:
            state = {'error': str(exc)}
        boot_st = BootInstall(journal).status()
        grub_st = host.grub_isolation_state()
        data = {'transaction': state, 'boot': boot_st, 'grub': grub_st}
        if as_json:
            emit(data, True)
        else:
            if state and 'id' in state:
                print(f"运行时事务: {state['id'][:8]} (状态={state['status']}, 来源={state['owner']}, 待回滚项={len(state['undo'])})")
            else:
                print('运行时事务: 无活动事务')
            print(f"开机固化:   {'已启用' if boot_st['enabled'] else '未启用'} ({boot_st['paths']['unit']})")
            print(
                f"GRUB 隔离:  文件={'已托管' if grub_st['managed'] else '未配置'} | "
                f"当前内核生效={format_cpu_list(grub_st['live_isolated_cpus']) or '无'}"
            )
        return 0

    if cmd == 'rollback':
        require_root()
        with journal.lock():
            result = rollback(host, journal, force=args.force)
        if as_json:
            emit(result, True)
        else:
            print(result['status'])
            for item in result['restored']:
                print(f'  已恢复: {item}')
            for conflict in result['conflicts']:
                print(f"  ! 冲突 ({conflict['target']}): {conflict['reason']}")
        return 1 if result['conflicts'] else 0

    if cmd == 'history':
        records = journal.history(limit=args.limit)
        if as_json:
            emit(records, True)
        else:
            if not records:
                print('暂无审计记录。')
            for rec in records:
                tx = (rec.get('transaction') or '-')[:8]
                print(f"{rec.get('time', '?')}  [{tx}]  {rec.get('event', '?')}  {rec.get('target', '')}")
        return 0

    if cmd == 'boot-install':
        require_root()
        _, profile = manager.load(args.host, kind='host')
        plan, _ = create_plan(host, profile, allow_non_rt=args.allow_non_rt)
        with journal.lock():
            result = BootInstall(journal).install(profile, plan)
        if as_json:
            emit(result, True)
        else:
            print(result['status'])
            print(f"systemd 单元: {result['paths']['unit']}")
            print(f"固化配置:     {result['paths']['profile']}")
        return 0

    if cmd == 'boot-status':
        result = BootInstall(journal).status()
        if as_json:
            emit(result, True)
        else:
            print(f"服务状态: {'已启用' if result['enabled'] else '未启用'} | 单元文件={result['unit_present']} | 配置文件={result['profile_present']}")
            if result['profile']:
                print(f"固化主机: {result['profile']}")
        return 0

    if cmd == 'boot-remove':
        require_root()
        with journal.lock():
            result = BootInstall(journal).remove(host=host, include_grub=args.include_grub)
        if as_json:
            emit(result, True)
        else:
            print(result['status'])
            if result['grub_removed']:
                print('已清理受控 GRUB 隔离文件并刷新 GRUB（重启后解除隔离）。')
        return 0

    if cmd == 'boot-apply':
        require_root()
        with journal.lock():
            result = boot_apply(host, journal, args.profile)
        emit(result, as_json)
        return 0

    if cmd == 'boot-rollback':
        require_root()
        with journal.lock():
            result = boot_rollback(host, journal)
        emit(result, as_json)
        return 1 if result.get('conflicts') else 0

    return 0


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        return run(args)
    except (TuningError, OSError, ValueError) as exc:
        print(f'robot-rt: {exc}', file=sys.stderr)
        return 1

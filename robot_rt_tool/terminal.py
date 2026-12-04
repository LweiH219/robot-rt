"""Render plans and provide the interactive terminal menu."""

import argparse
import json
import sys

from .changes import change_label
from .deploy import execute_apply, execute_boot_install
from .optimizations import OPTIMIZATIONS, create_plan
from .state import TuningError


def print_soem(configuration):
    print('\n填入 SOEM 端配置文件')
    for key, value in configuration.items():
        print(f'  {key}: {json.dumps(value, ensure_ascii=False)}')


def show_plan(result):
    print(f"{result['iface']} · {result['layout']} · 网卡 CPU{result['net_cpu']}")
    print('主机参数预览（当前 → 目标）')
    for change in result['changes']:
        print(f"  {change_label(change)}  {change['current']} → {change['after']}")
    desired = f"CPU{result['net_cpu']} / FIFO {result['napi_priority']}"
    if result['napi_threads']:
        for thread in result['napi_threads']:
            print(f"  NAPI {thread['tid']}  CPU {thread['cpus']} / 策略 {thread['policy']}"
                  f" / 优先级 {thread['priority']} → {desired}")
    elif 'napi' in result['selected']:
        print(f'  网卡 NAPI 线程（启用时发现） → {desired}')
    if result['blockers']:
        print('\n部署阻塞项')
        for blocker in result['blockers']:
            print(f'  - {blocker}')
    for warning in result['warnings']:
        print(f'  提示 {warning}')
    print_soem(result['soem'])


def show_boot_paths(paths):
    for key, label in [('entry', '自启入口'), ('modules', '程序模块'), ('profile', '开机配置'), ('unit', 'systemd 单元'),
                       ('enable_link', '启用链接')]:
        print(f'  {label}  {paths[key]}')


def show(args, result):
    if args.json or args.command == 'probe':
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif args.command == 'plan':
        show_plan(result)
    elif args.command in {'apply', 'verify', 'boot-apply'}:
        print(f"主机配置{result['configuration']} · 事务 {result['transaction']}")
        print(f"IRQ 投递 {result['irq_delivery']['status']}")
        for error in result['errors']:
            print(f'  - {error}')
        print_soem(result['soem'])
    elif args.command in {'rollback', 'boot-rollback'}:
        print(f"已恢复主机配置 · 事务 {result['transaction']}" if result['transaction'] else '没有开机服务的活动事务')
    elif args.command in {'boot-install', 'boot-remove', 'boot-status'}:
        print('开机应用已启用' if result['enabled'] else '开机应用未启用')
        print(f"单元文件 {'存在' if result['unit_present'] else '缺失'} · "
              f"配置文件 {'存在' if result['profile_present'] else '缺失'}")
        if 'transaction' in result:
            print(f"事务 {result['transaction']}")
        show_boot_paths(result['paths'])
        if 'soem' in result:
            print_soem(result['soem'])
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


def interactive(host, journal, installation, args):
    if args.json or not sys.stdin.isatty():
        raise TuningError('交互菜单需要终端；自动化请使用 plan、apply 和 boot-install')
    while True:
        print(f'\nRobot RT · {args.iface} · {args.layout}')
        for index, item in enumerate(OPTIMIZATIONS, 1):
            checked = ' ' if getattr(args, f'keep_{item.key}') else 'x'
            print(f'  {index}. [{checked}] {item.label}')
            print(f'         运行时写入 {item.writes}')
        print('\n输入编号切换，a 全选，n 全清，Enter 预览，q 退出')
        print('开机自启默认关闭，可在预览通过后单独启用。')
        choice = input('选择 > ').strip().lower()
        if choice == 'q':
            return 0
        if choice in {'a', 'n'}:
            for item in OPTIMIZATIONS:
                setattr(args, f'keep_{item.key}', choice == 'n')
        elif choice.isdecimal() and 1 <= int(choice) <= len(OPTIMIZATIONS):
            item = OPTIMIZATIONS[int(choice) - 1]
            option = f'keep_{item.key}'
            setattr(args, option, not getattr(args, option))
        elif not choice:
            print()
            plan = create_plan(host, args)
            show_plan(plan)
            if plan['blockers']:
                if input('\nEnter 返回调整，q 退出 > ').strip().lower() == 'q':
                    return 2
                continue
            print('\n1. 仅应用本次启动   2. 安装开机应用   Enter 返回调整   q 退出')
            choice = input('操作 > ').strip().lower()
            if choice == 'q':
                return 0
            if choice == '1' and input('应用主机参数？输入 y 确认 > ').strip().lower() == 'y':
                show(argparse.Namespace(command='apply', json=False), execute_apply(host, journal, args))
                return 0
            if choice == '2':
                print('将写入以下持久化文件并启用 systemd 服务，从下次启动起生效。')
                show_boot_paths(installation.paths())
                if input('安装开机应用？输入 y 确认 > ').strip().lower() == 'y':
                    result = execute_boot_install(host, journal, installation, args)
                    show(argparse.Namespace(command='boot-install', json=False), result)
                    return 0
        else:
            print('请输入列表编号或显示的快捷键。')

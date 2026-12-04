"""Command-line arguments and dispatch."""

import argparse
import os
from pathlib import Path
import signal
import subprocess
import sys

from .boot import BootInstall, require_systemd
from .changes import change_label
from .linux import Linux, command, require_native
from .optimizations import OPTIMIZATIONS, create_plan, probe
from .state import Journal, TuningError
from .terminal import interactive, show
from .transaction import apply, rollback, verify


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
    for name, help_text in [('plan', '只读生成配置'), ('apply', '保存原值并应用主机配置'),
                            ('menu', '在终端交互选择优化项'), ('boot-install', '安装并启用开机应用配置')]:
        sub = subcommand(name, help_text)
        sub.add_argument('--iface', required=True)
        sub.add_argument('--layout', required=name != 'menu', default='shared', choices=('shared', 'split'))
        sub.add_argument('--soem-cpu', type=int, help='输出给 SOEM 端配置的 CPU 编号')
        sub.add_argument('--net-cpu', type=int)
        sub.add_argument('--soem-priority', type=priority, default=40, help='输出给 SOEM 端的 FIFO 优先级（默认 40）')
        sub.add_argument('--napi-priority', type=priority)
        sub.add_argument('--irqbalance-configured', action='store_true', help='已让 irqbalance 避开目标 IRQ')
        for item in OPTIMIZATIONS:
            sub.add_argument(f'--keep-{item.key}', dest='skip', action='append_const', const=item.key,
                             help=f'跳过 {item.label}')
    subcommand('boot-remove', '移除本工具安装的开机配置')
    subcommand('boot-status', '查看开机配置状态与安装路径')
    boot = subcommand('boot-apply', '由 systemd 读取并应用已安装的配置')
    boot.add_argument('--profile', type=Path, required=True)
    subcommand('boot-rollback', '由 systemd 停止服务时恢复本次启动的配置')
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


def main():
    args = cli()
    host = Linux()
    journal = Journal(Path('/run/robot-rt/tool'), Path('/var/log/robot-rt/audit.jsonl'))
    installation = BootInstall(command, journal)
    action = args.command
    try:
        if action == 'menu':
            action = interactive(host, installation.paths(), args)
            if isinstance(action, int):
                return action
        if action not in {'probe', 'plan', 'boot-status'}:
            if os.geteuid() != 0:
                raise TuningError(f'{action} 需要 root，请通过 sudo 执行')
            signal.signal(signal.SIGTERM, terminate)

        if action == 'probe':
            result = probe(host, args.iface)
        elif action == 'plan':
            result = create_plan(host, args)
        elif action == 'boot-status':
            result = installation.status()
        elif action == 'status':
            state = journal.load()
            result = {'transaction': None}
            if state is not None:
                result.update(transaction=state['id'], status=state['status'], iface=state['plan']['iface'],
                              restore_targets=[change_label(change) for change in state['undo']],
                              soem=state['plan']['soem'])
        elif action == 'history':
            result = journal.history(args.limit)
        elif action == 'apply':
            require_native(host)
            with journal.open_lock():
                result = apply(host, journal, create_plan(host, args))
        elif action in {'boot-install', 'boot-remove'}:
            require_systemd()
            with journal.open_lock('boot.lock'):
                if action == 'boot-install':
                    require_native(host)
                    result = installation.install(create_plan(host, args), args)
                else:
                    result = installation.remove(host)
        elif action == 'boot-apply':
            result = installation.apply(host, args.profile)
        elif action == 'boot-rollback':
            result = {'transaction': installation.rollback(host)}
        else:
            with journal.open_lock():
                state = journal.load()
                if state is None:
                    raise TuningError('没有已应用的配置')
                if action == 'rollback':
                    if state.get('owner') == 'boot':
                        raise TuningError('此事务由开机服务持有，请运行 systemctl stop robot-rt-boot.service 或 boot-remove')
                    rollback(host, journal, state)
                    result = {'rollback': '通过', 'transaction': state['id']}
                else:
                    if state['status'] != 'applied':
                        raise TuningError('上一次操作未完成，请先 rollback')
                    result = {'transaction': state['id'], **verify(host, state, args.observe)}
                    journal.event('verify_completed', state['id'], result=result)
        show(action, result, as_json=args.json)
        if action == 'plan' and result['blockers']:
            return 2
        return int(action == 'verify' and bool(result['errors']))
    except (OSError, TuningError, ValueError, subprocess.TimeoutExpired) as error:
        print(f'robot-rt: {error}', file=sys.stderr)
        return 1
    except (KeyboardInterrupt, EOFError):
        print('robot-rt: 已中断', file=sys.stderr)
        return 130

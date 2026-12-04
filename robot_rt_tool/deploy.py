"""Coordinate interactive, CLI and systemd deployment requests."""

import argparse
import json
import os
from pathlib import Path

from .linux import wait_for
from .optimizations import OPTIMIZATIONS, create_plan
from .state import TuningError
from .transaction import apply, rollback


def require_native(host):
    kernel = host.kernel()
    if kernel['wsl'] or not kernel['preempt_rt']:
        raise TuningError('应用需要原生 PREEMPT_RT Linux')


def require_root(action):
    if os.geteuid() != 0:
        raise TuningError(f'{action} 需要 root，请通过 sudo 执行')


def execute_apply(host, journal, args):
    require_root('apply')
    require_native(host)
    with journal.open_lock():
        plan = create_plan(host, args)
        if plan['blockers']:
            journal.event('apply_blocked', None, iface=plan['iface'], blockers=plan['blockers'])
        return apply(host, journal, plan)


def execute_boot_install(host, journal, installation, args):
    require_root('boot-install')
    require_native(host)
    if not Path('/run/systemd/system').is_dir():
        raise TuningError('开机部署需要正在运行的 systemd')
    with journal.open_lock('boot.lock'):
        return installation.install(create_plan(host, args), args)


def boot_apply(host, journal, installation, path):
    require_native(host)
    if path != installation.profile or path.is_symlink():
        raise TuningError(f'请使用 {installation.profile}')
    profile = json.loads(path.read_text())
    if profile['version'] != 1:
        raise TuningError('无法读取此版本的开机配置')
    selected = set(profile['selected'])
    if selected - {item.key for item in OPTIMIZATIONS}:
        raise TuningError('开机配置包含未知优化项')
    args = argparse.Namespace(**profile)
    for item in OPTIMIZATIONS:
        setattr(args, f'keep_{item.key}', item.key not in selected)
    net_dir = host.net_dir(args.iface)
    wait_for(lambda: (net_dir / 'ifindex').is_file(), '开机时未发现目标网口', seconds=20)
    if 'irq' in selected:
        wait_for(lambda: host.net(args.iface)['irqs'], '开机时网卡未注册 MSI/MSI-X IRQ，请检查网口是否为 UP',
                 seconds=10)
    with journal.open_lock():
        plan = create_plan(host, args)
        if plan['device'] != profile['device']:
            raise TuningError('目标网口的设备路径与已安装配置不符')
        return apply(host, journal, plan, owner='boot')


def boot_rollback(host, journal):
    with journal.open_lock():
        state = journal.load()
        if state is not None and state.get('owner') == 'boot':
            rollback(host, journal, state)
            return state['id']
    return None

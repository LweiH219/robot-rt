"""Install a stable systemd entry point for an explicitly selected host profile."""

import argparse
import json
import os
from pathlib import Path
import subprocess
from uuid import uuid4

from .linux import LEGACY_UNIT_NAME, require_native, wait_for
from .optimizations import OPTIMIZATIONS, create_plan
from .state import TuningError
from .transaction import apply, rollback


UNIT_NAME = 'robot-rt-boot.service'
STOP_TIMEOUT_SECONDS = 90
PACKAGE = Path(__file__).parent
SOURCE_ROOT = PACKAGE.parent
RUNTIME_FILES = (Path('robot_rt.py'), *(path.relative_to(SOURCE_ROOT)
                 for path in sorted(PACKAGE.glob('*.py'))))


def require_systemd():
    if not Path('/run/systemd/system').is_dir():
        raise TuningError('开机部署需要正在运行的 systemd')


class BootInstall:
    def __init__(self, command, journal, root=Path('/')):
        self.command = command
        self.journal = journal
        self.runtime = root / 'usr/local/lib/robot-rt/boot'
        self.profile = root / 'etc/robot-rt/boot-profile.json'
        self.unit = root / 'etc/systemd/system' / UNIT_NAME
        self.enable_link = self.unit.parent / 'multi-user.target.wants' / UNIT_NAME
        self.entry = self.runtime / 'robot_rt.py'
        self.unit_text = (
            '# Managed by robot-rt boot-install\n'
            '[Unit]\n'
            'Description=Apply Robot RT EtherCAT host profile\n'
            'Wants=network-online.target\n'
            'After=network-online.target\n\n'
            '[Service]\n'
            'Type=oneshot\n'
            'RemainAfterExit=yes\n'
            f'TimeoutStopSec={STOP_TIMEOUT_SECONDS}s\n'
            'Environment=PYTHONDONTWRITEBYTECODE=1\n'
            f'ExecStart=/usr/bin/python3 {self.entry} boot-apply --profile {self.profile}\n'
            f'ExecStop=/usr/bin/python3 {self.entry} boot-rollback\n\n'
            '[Install]\n'
            'WantedBy=multi-user.target\n'
        )

    def paths(self):
        return {'entry': str(self.entry), 'modules': str(self.runtime / PACKAGE.name),
                'profile': str(self.profile), 'unit': str(self.unit),
                'enable_link': str(self.enable_link)}

    def status(self):
        return {'paths': self.paths(), 'unit_present': self.unit.is_file(),
                'profile_present': self.profile.is_file(),
                'enabled': self.enable_link.is_symlink() and self.enable_link.resolve() == self.unit.resolve()}

    def install(self, plan, args):
        legacy_units = self.command('systemctl', 'list-unit-files', '--no-legend', '--no-pager', LEGACY_UNIT_NAME)
        for row in legacy_units.splitlines():
            fields = row.split()
            if len(fields) >= 2 and fields[0] == LEGACY_UNIT_NAME and fields[1] in {'enabled', 'enabled-runtime'}:
                raise TuningError(f'旧服务仍已启用，请先运行 sudo systemctl disable --now {LEGACY_UNIT_NAME}')
        if plan['blockers']:
            raise TuningError('\n'.join(plan['blockers']))
        paths = (self.runtime, self.profile, self.unit, self.enable_link)
        if any(path.exists() or path.is_symlink() for path in paths):
            raise TuningError('开机配置路径已存在，请先检查 boot-status 或执行 boot-remove')
        transaction = uuid4().hex
        profile = {'version': 1,
                   'iface': plan['iface'], 'device': plan['device'], 'layout': plan['layout'],
                   'soem_cpu': plan['soem']['thread_cpu'], 'net_cpu': plan['net_cpu'],
                   'soem_priority': plan['soem']['thread_priority'], 'napi_priority': plan['napi_priority'],
                   'irqbalance_configured': args.irqbalance_configured, 'selected': plan['selected']}
        self.journal.event('boot_install_started', transaction, profile=profile, paths=self.paths())
        written = []
        runtime_created = enable_attempted = False
        try:
            self.runtime.mkdir(mode=0o755, parents=True)
            runtime_created = True
            for path in RUNTIME_FILES:
                self.write(self.runtime / path, (SOURCE_ROOT / path).read_bytes(), written, transaction)
            self.write(self.profile, (json.dumps(profile, ensure_ascii=False, indent=2) + '\n').encode(),
                       written, transaction)
            self.write(self.unit, self.unit_text.encode(), written, transaction)
            self.command('systemctl', 'daemon-reload')
            enable_attempted = True
            self.command('systemctl', 'enable', UNIT_NAME)
            if not self.enable_link.is_symlink() or self.enable_link.resolve() != self.unit.resolve():
                raise TuningError('systemd 启用后未发现预期链接')
            self.journal.event('boot_install_completed', transaction, paths=self.paths())
        except (Exception, KeyboardInterrupt) as error:
            try:
                if enable_attempted:
                    self.command('systemctl', 'disable', UNIT_NAME)
                for path in reversed(written):
                    path.unlink()
                if runtime_created:
                    self.remove_runtime_dirs()
                if written:
                    self.command('systemctl', 'daemon-reload')
                self.journal.event('boot_install_failed', transaction, error=str(error))
            except (OSError, TuningError, subprocess.TimeoutExpired) as cleanup:
                raise TuningError(f'开机安装失败: {error}。清理失败: {cleanup}。请检查 boot-status') from error
            raise
        return {**self.status(), 'transaction': transaction, 'soem': plan['soem']}

    def write(self, path, data, written, transaction):
        path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
        self.journal.event('boot_file_started', transaction, path=str(path))
        with path.open('xb') as stream:
            written.append(path)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        self.journal.event('boot_file_written', transaction, path=str(path))

    def remove_runtime_dirs(self):
        package = self.runtime / PACKAGE.name
        if package.is_dir():
            package.rmdir()
        if self.runtime.is_dir():
            self.runtime.rmdir()

    def remove(self, host):
        transaction = uuid4().hex
        unit_exists = self.unit.exists() or self.unit.is_symlink()
        if unit_exists and (self.unit.is_symlink() or not self.unit.read_text().startswith(
                '# Managed by robot-rt boot-install\n')):
            raise TuningError(f'{self.unit} 已被替换或修改，请先检查该文件')
        if self.enable_link.is_symlink() and self.enable_link.resolve() != self.unit.resolve():
            raise TuningError(f'{self.enable_link} 指向其他文件，请先检查该链接')
        if self.runtime.is_symlink() or self.profile.is_symlink():
            raise TuningError('开机程序目录或配置已被替换为符号链接，请先检查')
        if (self.runtime / PACKAGE.name).is_symlink():
            raise TuningError('已安装程序包被替换为符号链接，请先检查')
        known_paths = set(RUNTIME_FILES) | {Path(PACKAGE.name)}
        unexpected = {path.relative_to(self.runtime) for path in self.runtime.rglob('*')} - known_paths
        if unexpected:
            raise TuningError(f'{self.runtime} 内有额外文件，请先检查')
        self.journal.event('boot_remove_started', transaction, paths=self.paths())
        try:
            if unit_exists:
                try:
                    self.command('systemctl', 'stop', UNIT_NAME, timeout=STOP_TIMEOUT_SECONDS + 30)
                except subprocess.TimeoutExpired as error:
                    raise TuningError('等待 systemd 停止服务超时，请检查服务状态后重试 boot-remove') from error
            self.rollback(host)
            if unit_exists:
                self.command('systemctl', 'disable', UNIT_NAME)
            if self.enable_link.is_symlink():
                self.enable_link.unlink()
            self.unit.unlink(missing_ok=True)
            self.command('systemctl', 'daemon-reload')
            self.profile.unlink(missing_ok=True)
            for path in RUNTIME_FILES:
                (self.runtime / path).unlink(missing_ok=True)
            self.remove_runtime_dirs()
        except (OSError, TuningError, subprocess.TimeoutExpired, KeyboardInterrupt) as error:
            self.journal.event('boot_remove_failed', transaction, error=str(error))
            raise
        self.journal.event('boot_remove_completed', transaction, paths=self.paths())
        return {**self.status(), 'transaction': transaction}

    def apply(self, host, path):
        require_native(host)
        if path != self.profile or path.is_symlink():
            raise TuningError(f'请使用 {self.profile}')
        profile = json.loads(path.read_text())
        if profile.get('version') != 1:
            raise TuningError('无法读取此版本的开机配置')
        keys = {item.key for item in OPTIMIZATIONS}
        selected = set(profile['selected'])
        if selected - keys:
            raise TuningError('开机配置包含未知优化项')
        args = argparse.Namespace(**profile, skip=keys - selected)
        net_dir = host.net_dir(args.iface)
        wait_for(lambda: (net_dir / 'ifindex').is_file(), '开机时未发现目标网口', seconds=20)
        if 'irq' in selected:
            wait_for(lambda: host.net(args.iface)['irqs'],
                     '开机时网卡未注册 MSI/MSI-X IRQ，请检查网口是否为 UP', seconds=10)
        with self.journal.open_lock():
            plan = create_plan(host, args)
            if plan['device'] != profile['device']:
                raise TuningError('目标网口的设备路径与已安装配置不符')
            return apply(host, self.journal, plan, owner='boot')

    def rollback(self, host):
        with self.journal.open_lock():
            state = self.journal.load()
            if state is not None and state.get('owner') == 'boot':
                rollback(host, self.journal, state)
                return state['id']
        return None

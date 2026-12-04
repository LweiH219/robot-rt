"""Install a stable systemd entry point for an explicitly selected host profile."""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
from uuid import uuid4

from .state import TuningError


UNIT_NAME = 'robot-rt-boot.service'
PACKAGE = Path(__file__).parent
SOURCE_ROOT = PACKAGE.parent
RUNTIME_FILES = (Path('robot_rt.py'), *(path.relative_to(SOURCE_ROOT)
                 for path in sorted(PACKAGE.glob('*.py'))))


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
        if plan['blockers']:
            raise TuningError('\n'.join(plan['blockers']))
        paths = (self.runtime, self.profile, self.unit, self.enable_link)
        if any(path.exists() or path.is_symlink() for path in paths):
            raise TuningError('开机配置路径已存在，请先检查 boot-status 或执行 boot-remove')
        transaction = uuid4().hex
        profile = {'version': 1, 'created': datetime.now(timezone.utc).isoformat(),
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
                    self.remove_runtime()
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

    def remove_runtime(self):
        for path in RUNTIME_FILES:
            (self.runtime / path).unlink(missing_ok=True)
        package = self.runtime / PACKAGE.name
        if package.is_dir():
            package.rmdir()
        if self.runtime.is_dir():
            self.runtime.rmdir()

    def remove(self, recover):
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
                self.command('systemctl', 'stop', UNIT_NAME)
                self.command('systemctl', 'disable', UNIT_NAME)
            recover()
            if self.enable_link.is_symlink():
                self.enable_link.unlink()
            self.unit.unlink(missing_ok=True)
            self.command('systemctl', 'daemon-reload')
            self.profile.unlink(missing_ok=True)
            self.remove_runtime()
        except (OSError, TuningError, subprocess.TimeoutExpired, KeyboardInterrupt) as error:
            self.journal.event('boot_remove_failed', transaction, error=str(error))
            raise
        self.journal.event('boot_remove_completed', transaction, paths=self.paths())
        return {**self.status(), 'transaction': transaction}

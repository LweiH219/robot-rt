"""Boot-time persistence via systemd (zero external deps, safe upgrade & removal)."""

import json
import os
from pathlib import Path
import shutil
import sys
import time
from uuid import uuid4

from .linux import LEGACY_UNIT_NAME, command
from .planner import create_plan
from .profile import load_json, validate_profile
from .state import TuningError, atomic_write, require_root
from .transaction import apply, rollback

UNIT_NAME = 'robot-rt-boot.service'
MANAGED_MARKER = '# Managed by robot-rt boot-install'
STOP_TIMEOUT_SECONDS = 90
PACKAGE_DIR = Path(__file__).resolve().parent
SOURCE_ROOT = PACKAGE_DIR.parent


def runtime_source_files():
    """Return all zero-dep Python source files needed for the installed boot runtime."""
    files = [Path('robot_rt.py')]
    for py_file in sorted(PACKAGE_DIR.glob('*.py')):
        files.append(py_file.relative_to(SOURCE_ROOT))
    return tuple(files)


def require_systemd(root=Path('/')):
    if not (Path(root) / 'run/systemd/system').is_dir():
        raise TuningError('开机固化需要正在运行的 systemd')


class BootInstall:
    """Install, update, inspect and remove Robot-RT systemd boot persistence."""

    def __init__(self, journal, runner=command, root=Path('/')):
        self.journal = journal
        self.run_cmd = runner
        self.root = Path(root)
        self.runtime = self.root / 'usr/local/lib/robot-rt/boot'
        self.launcher = self.root / 'usr/local/bin/robot-rt'
        self.profile_path = self.root / 'etc/robot-rt/boot-profile.json'
        self.unit_path = self.root / 'etc/systemd/system' / UNIT_NAME
        self.enable_link = self.unit_path.parent / 'multi-user.target.wants' / UNIT_NAME
        self.entry = self.runtime / 'robot_rt.py'

    def _unit_content(self):
        # Always target /usr/bin/python3 (zero external deps) so systemd never depends on a checkout venv.
        python_bin = '/usr/bin/python3'
        return (
            f'{MANAGED_MARKER}\n'
            '[Unit]\n'
            'Description=Apply Robot-RT EtherCAT real-time host profile\n'
            'Wants=systemd-udev-settle.service\n'
            'After=systemd-udev-settle.service network-pre.target\n\n'
            '[Service]\n'
            'Type=oneshot\n'
            'RemainAfterExit=yes\n'
            f'TimeoutStopSec={STOP_TIMEOUT_SECONDS}s\n'
            'Environment=PYTHONDONTWRITEBYTECODE=1\n'
            f'ExecStart={python_bin} {self.entry} boot-apply --profile {self.profile_path}\n'
            f'ExecStop={python_bin} {self.entry} boot-rollback\n\n'
            '[Install]\n'
            'WantedBy=multi-user.target\n'
        )

    def _launcher_content(self):
        return (
            '#!/usr/bin/python3\n'
            'import sys\n'
            f'sys.path.insert(0, {str(self.runtime)!r})\n'
            'from robot_rt_tool.cli import main\n'
            'raise SystemExit(main())\n'
        )

    def paths(self):
        return {
            'entry': str(self.entry),
            'launcher': str(self.launcher),
            'profile': str(self.profile_path),
            'unit': str(self.unit_path),
            'enable_link': str(self.enable_link),
        }

    def status(self):
        unit_present = self.unit_path.is_file()
        managed = unit_present and MANAGED_MARKER in self.unit_path.read_text(encoding='utf-8', errors='replace')
        enabled = self.enable_link.is_symlink() and unit_present and (
            self.enable_link.resolve() == self.unit_path.resolve()
        )
        profile_summary = None
        if self.profile_path.is_file():
            try:
                data = load_json(self.profile_path)
                profile_summary = {
                    'name': data.get('name'),
                    'layout': data.get('layout'),
                    'soem_cpu': data.get('soem_cpu'),
                    'net_cpu': data.get('net_cpu'),
                    'interface': data.get('interface'),
                }
            except TuningError:
                profile_summary = {'error': 'unreadable'}
        return {
            'paths': self.paths(),
            'unit_present': unit_present,
            'managed': managed,
            'profile_present': self.profile_path.is_file(),
            'enabled': enabled,
            'profile': profile_summary,
        }

    def _check_legacy_unit(self):
        try:
            out = self.run_cmd('systemctl', 'list-unit-files', '--no-legend', '--no-pager', LEGACY_UNIT_NAME)
        except TuningError:
            return
        for row in out.splitlines():
            parts = row.split()
            if len(parts) >= 2 and parts[0] == LEGACY_UNIT_NAME and parts[1] in {'enabled', 'enabled-runtime'}:
                raise TuningError(f'旧服务 {LEGACY_UNIT_NAME} 仍已启用，请先执行: sudo systemctl disable --now {LEGACY_UNIT_NAME}')

    def install(self, host_profile, plan):
        """Install or safely update systemd boot persistence for a validated host profile."""
        require_root()
        require_systemd(self.root)
        validate_profile(host_profile)
        if plan['blockers']:
            raise TuningError('存在阻塞项，无法开机固化:\n' + '\n'.join(f'- {b}' for b in plan['blockers']))
        self._check_legacy_unit()

        if self.unit_path.exists():
            existing_unit = self.unit_path.read_text(encoding='utf-8', errors='replace')
            if MANAGED_MARKER not in existing_unit:
                raise TuningError(f'拒绝覆盖非 robot-rt 管理的 systemd 单元: {self.unit_path}')
        else:
            existing_unit = None

        existing_profile = self.profile_path.read_text(encoding='utf-8') if self.profile_path.is_file() else None
        tx_id = uuid4().hex
        self.journal.event('boot_install_started', tx_id, profile=host_profile['name'], paths=self.paths())

        try:
            # Copy full zero-dep runtime package atomically
            self.runtime.mkdir(mode=0o755, parents=True, exist_ok=True)
            for rel in runtime_source_files():
                src = SOURCE_ROOT / rel
                dst = self.runtime / rel
                mode = 0o755 if rel.name == 'robot_rt.py' else 0o644
                atomic_write(dst, src.read_bytes(), mode=mode, preserve_mode=False)

            # Copy templates so installed launcher also has baseline templates
            src_templates = SOURCE_ROOT / 'configs/templates'
            if src_templates.is_dir():
                for tpl in src_templates.glob('*.json'):
                    atomic_write(self.runtime / 'configs/templates' / tpl.name, tpl.read_bytes(), mode=0o644, preserve_mode=False)

            atomic_write(self.launcher, self._launcher_content(), mode=0o755, preserve_mode=False)
            profile_text = json.dumps(host_profile, ensure_ascii=False, indent=2) + '\n'
            self.profile_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.chmod(self.profile_path.parent, 0o700)
            atomic_write(self.profile_path, profile_text, mode=0o600, preserve_mode=False)
            atomic_write(self.unit_path, self._unit_content(), mode=0o644, preserve_mode=False)

            self.run_cmd('systemctl', 'daemon-reload')
            self.run_cmd('systemctl', 'enable', UNIT_NAME)
            self.journal.event('boot_install_completed', tx_id, profile=host_profile['name'])
            return {
                'status': '开机配置已固化并启用（重启后自动应用）',
                'updated': existing_unit is not None,
                'paths': self.paths(),
            }
        except Exception as exc:
            # Roll back unit and profile to prior state on failure
            if existing_unit is None:
                self.unit_path.unlink(missing_ok=True)
            else:
                atomic_write(self.unit_path, existing_unit, mode=0o644, preserve_mode=False)
            if existing_profile is None:
                self.profile_path.unlink(missing_ok=True)
            else:
                atomic_write(self.profile_path, existing_profile, mode=0o600, preserve_mode=False)
            try:
                self.run_cmd('systemctl', 'daemon-reload')
            except TuningError:
                pass
            try:
                self.journal.event('boot_install_failed', tx_id, error=str(exc))
            except OSError:
                pass
            raise TuningError(f'开机固化失败: {exc}') from exc

    def remove(self, host=None, *, include_grub=False):
        """Disable systemd service, roll back active boot state, and clean up installed files."""
        require_root()
        require_systemd(self.root)
        tx_id = uuid4().hex
        if self.unit_path.exists():
            text = self.unit_path.read_text(encoding='utf-8', errors='replace')
            if MANAGED_MARKER not in text:
                raise TuningError(f'拒绝卸载非 robot-rt 管理的 systemd 单元: {self.unit_path}')
        self.journal.event('boot_remove_started', tx_id, include_grub=include_grub)

        if self.unit_path.exists():
            self.run_cmd('systemctl', 'disable', '--now', UNIT_NAME, timeout=STOP_TIMEOUT_SECONDS)

        # Ensure any remaining runtime transaction is rolled back cleanly
        runtime_rb = None
        if host is not None and self.journal.path.exists():
            runtime_rb = rollback(host, self.journal)
            if runtime_rb['conflicts']:
                raise TuningError('停用服务后运行时回滚存在冲突，已保留安装文件供排查')

        grub_removed = False
        if include_grub and host is not None:
            grub_state = host.grub_isolation_state()
            if grub_state['present']:
                if not grub_state['managed']:
                    raise TuningError(f"GRUB 文件 {grub_state['path']} 非 robot-rt 管理，拒绝删除")
                host.write_grub_dropin(None)
                grub_removed = True

        self.unit_path.unlink(missing_ok=True)
        self.profile_path.unlink(missing_ok=True)
        self.launcher.unlink(missing_ok=True)
        if self.runtime.exists():
            shutil.rmtree(self.runtime)
        try:
            self.run_cmd('systemctl', 'daemon-reload')
        except TuningError:
            pass
        self.journal.event('boot_remove_completed', tx_id, grub_removed=grub_removed)
        return {
            'status': '已移除开机固化服务与安装文件',
            'grub_removed': grub_removed,
            'runtime_rollback': runtime_rb,
        }


def boot_apply(host, journal, profile_path, *, retry_seconds=15):
    """Entry point invoked by systemd ExecStart on boot."""
    profile = validate_profile(load_json(profile_path), str(profile_path))
    deadline = time.monotonic() + retry_seconds
    last_error = None
    while True:
        try:
            plan, _ = create_plan(host, profile)
            if plan['blockers']:
                retryable = any(
                    '未检测到' in b or '未发现 PCI MSI/MSI-X IRQ' in b or '缺少可核验' in b
                    for b in plan['blockers']
                )
                if retryable and time.monotonic() < deadline:
                    last_error = TuningError('\n'.join(plan['blockers']))
                    time.sleep(1.0)
                    continue
            # Boot service replays runtime tunings only; GRUB drop-in is already persisted on disk.
            return apply(host, journal, plan, owner='boot', skip_boot_changes=True)
        except TuningError as exc:
            retryable = ('未检测到' in str(exc) or '找不到网口' in str(exc) or 'IRQ' in str(exc))
            if retryable and time.monotonic() < deadline:
                last_error = exc
                time.sleep(1.0)
                continue
            raise last_error or exc


def boot_rollback(host, journal):
    """Entry point invoked by systemd ExecStop."""
    state = journal.load(discard_stale=True)
    if state is None:
        return {'status': '无待回滚状态', 'restored': [], 'conflicts': [], 'skipped': []}
    if state.get('owner') != 'boot':
        return {'status': '当前活动事务非开机服务创建，跳过自动回滚', 'restored': [], 'conflicts': [], 'skipped': []}
    return rollback(host, journal, state)

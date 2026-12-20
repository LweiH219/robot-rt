"""Per-boot recovery state, locking, atomic I/O and persistent audit log."""

from collections import deque
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import tempfile


class TuningError(Exception):
    """Operational, capability or validation error displayed to the user."""


def cpu_set(value):
    """Parse a Linux CPU list string (e.g. '0,2-4') or int sequence into a set of ints."""
    if isinstance(value, (list, tuple, set)):
        parsed = set()
        for item in value:
            if type(item) is not int or item < 0 or item > 65535:
                raise ValueError(f'无效 CPU 列表 {value!r}')
            parsed.add(item)
        return parsed
    if not isinstance(value, str):
        raise ValueError(f'无效 CPU 列表 {value!r}')
    cpus = set()
    normalized = value.strip().replace(' ', ',')
    for part in normalized.split(',') if normalized else ():
        if not part:
            continue
        match = re.fullmatch(r'(\d+)(?:-(\d+))?', part)
        if not match:
            raise ValueError(f'无效 CPU 列表 {value!r}')
        first = int(match[1])
        last = int(match[2] or first)
        if last < first or last > 65535:
            raise ValueError(f'无效 CPU 列表 {value!r}')
        cpus.update(range(first, last + 1))
    return cpus


def format_cpu_list(cpus):
    """Format an iterable of CPU IDs into canonical Linux range notation."""
    ordered = sorted(set(cpus))
    if not ordered:
        return ''
    ranges = []
    start = previous = ordered[0]
    for cpu in ordered[1:]:
        if cpu != previous + 1:
            ranges.append(str(start) if start == previous else f'{start}-{previous}')
            start = cpu
        previous = cpu
    ranges.append(str(start) if start == previous else f'{start}-{previous}')
    return ','.join(ranges)


def parse_cpumask(text):
    """Parse a Linux hex cpumask string (e.g. 'ff41' or '00000000,0000ff41') into a set of CPU IDs."""
    if not isinstance(text, str):
        raise ValueError(f'无效 cpumask {text!r}')
    cleaned = text.strip().replace(',', '').replace(' ', '')
    if not cleaned or not re.fullmatch(r'[0-9a-fA-F]+', cleaned):
        raise ValueError(f'无效 cpumask {text!r}')
    mask = int(cleaned, 16)
    cpus = set()
    bit = 0
    while mask:
        if mask & 1:
            cpus.add(bit)
        mask >>= 1
        bit += 1
    return cpus


def format_cpumask(cpus):
    """Format a set of CPU IDs into canonical Linux hex cpumask notation."""
    ordered = sorted(set(cpus))
    if not ordered:
        return '0'
    mask = 0
    for cpu in ordered:
        mask |= 1 << cpu
    hex_str = f'{mask:x}'
    # Group into 8-hex-char (32-bit) chunks from the right for >32 CPUs
    chunks = []
    while len(hex_str) > 8:
        chunks.append(hex_str[-8:])
        hex_str = hex_str[:-8]
    chunks.append(hex_str)
    return ','.join(reversed(chunks))


def boot_id(proc_root=Path('/proc')):
    """Read the current Linux kernel boot UUID."""
    try:
        value = (proc_root / 'sys/kernel/random/boot_id').read_text().strip()
    except OSError as exc:
        raise TuningError(f'无法读取当前系统 boot_id: {exc}') from exc
    if not value:
        raise TuningError('当前系统 boot_id 为空')
    return value


def atomic_write(path, content, mode=0o644, preserve_mode=True):
    """Write text or bytes atomically with fsync and safe permissions."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise TuningError(f'拒绝覆盖符号链接目标: {path}')
    try:
        existing = path.stat()
        if preserve_mode:
            mode = existing.st_mode & 0o777
        owner = (existing.st_uid, existing.st_gid)
    except FileNotFoundError:
        owner = None
    data = content.encode('utf-8') if isinstance(content, str) else content
    fd, temp_name = tempfile.mkstemp(prefix=f'.{path.name}.', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temp_name, mode)
        if owner is not None and os.geteuid() == 0:
            os.chown(temp_name, *owner)
        os.replace(temp_name, path)
        dir_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def require_root():
    if os.geteuid() != 0:
        raise TuningError('该操作需要管理员权限，请使用 sudo 运行')


class Journal:
    """Manage per-boot runtime transaction state, exclusive locks and audit logs."""

    def __init__(self, directory=Path('/run/robot-rt'),
                 audit_path=Path('/var/log/robot-rt/audit.jsonl'),
                 proc_root=Path('/proc')):
        self.directory = Path(directory)
        self.path = self.directory / 'state.json'
        self.audit_path = Path(audit_path)
        self.proc_root = Path(proc_root)

    @contextmanager
    def lock(self, name='lock'):
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.directory.is_symlink():
            raise TuningError(f'运行状态目录不得为符号链接: {self.directory}')
        os.chmod(self.directory, 0o700)
        lock_file = self.directory / name
        stream = lock_file.open('a')
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            stream.close()
            raise TuningError('另一个 robot-rt 进程正在操作主机，请稍后重试') from None
        try:
            yield
        finally:
            try:
                fcntl.flock(stream, fcntl.LOCK_UN)
            finally:
                stream.close()

    def current_boot_id(self):
        return boot_id(self.proc_root)

    def load(self, discard_stale=False):
        if not self.path.exists():
            return None
        if self.path.is_symlink():
            raise TuningError(f'运行状态文件不得为符号链接: {self.path}')
        try:
            state = json.loads(self.path.read_text(encoding='utf-8'))
        except (OSError, json.JSONDecodeError) as exc:
            raise TuningError(f'无法解析运行状态文件 {self.path}: {exc}') from exc
        if not isinstance(state, dict) or 'boot_id' not in state:
            raise TuningError(f'运行状态文件格式损坏: {self.path}')
        if state['boot_id'] != self.current_boot_id():
            if discard_stale:
                self.clear()
                return None
            raise TuningError(f'状态文件来自上一次启动，请核对主机后清理 {self.path}')
        return state

    def save(self, state):
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.directory, 0o700)
        text = json.dumps(state, ensure_ascii=False, indent=2) + '\n'
        atomic_write(self.path, text, mode=0o600, preserve_mode=False)

    def clear(self):
        self.path.unlink(missing_ok=True)
        if self.directory.is_dir():
            dir_fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)

    def event(self, event, transaction, **details):
        self.audit_path.parent.mkdir(mode=0o750, parents=True, exist_ok=True)
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, 'O_NOFOLLOW', 0)
        fd = os.open(self.audit_path, flags, 0o640)
        record = {
            'time': datetime.now(timezone.utc).isoformat(timespec='milliseconds'),
            'boot_id': self.current_boot_id(),
            'uid': os.getuid(),
            'sudo_uid': os.environ.get('SUDO_UID'),
            'transaction': transaction,
            'event': event,
            **details,
        }
        with os.fdopen(fd, 'a', encoding='utf-8') as stream:
            stream.write(json.dumps(record, ensure_ascii=False) + '\n')
            stream.flush()
            os.fsync(stream.fileno())

    def history(self, limit=30):
        try:
            with self.audit_path.open(encoding='utf-8') as stream:
                recent = deque(stream, maxlen=limit)
        except FileNotFoundError:
            return []
        records = []
        for line in recent:
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                records.append({'event': 'unreadable_record', 'raw': line.strip()})
        return records

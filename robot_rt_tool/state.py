"""Per-boot recovery state and persistent audit records for Robot RT."""

from collections import deque
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path


class TuningError(Exception):
    pass


def boot_id():
    return Path('/proc/sys/kernel/random/boot_id').read_text().strip()


class Journal:
    def __init__(self, directory, audit_path):
        self.directory = directory
        self.path = directory / 'state.json'
        self.audit_path = audit_path

    def open_lock(self, name='lock'):
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        stream = (self.directory / name).open('a')
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            stream.close()
            raise TuningError('另一个 robot-rt 命令正在操作主机') from None
        return stream

    def load(self):
        try:
            state = json.loads(self.path.read_text())
        except FileNotFoundError:
            return None
        if state['boot_id'] != boot_id():
            raise TuningError(f'状态来自上一次启动，请检查主机后归档 {self.path}')
        return state

    def sync_directory(self):
        fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def save(self, state):
        temporary = self.path.with_suffix('.tmp')
        with temporary.open('w') as stream:
            json.dump(state, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(self.path)
        self.sync_directory()

    def clear(self):
        self.path.unlink()
        self.sync_directory()

    def event(self, event, transaction, **details):
        self.audit_path.parent.mkdir(mode=0o750, parents=True, exist_ok=True)
        fd = os.open(self.audit_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o640)
        record = {'time': datetime.now(timezone.utc).isoformat(timespec='milliseconds'),
                  'boot_id': boot_id(), 'uid': os.getuid(), 'sudo_uid': os.environ.get('SUDO_UID'),
                  'transaction': transaction, 'event': event, **details}
        with os.fdopen(fd, 'a') as stream:
            stream.write(json.dumps(record, ensure_ascii=False) + '\n')
            stream.flush()
            os.fsync(stream.fileno())

    def history(self, limit):
        try:
            with self.audit_path.open() as stream:
                recent = deque(stream, maxlen=limit)
        except FileNotFoundError:
            return []
        records = []
        for line in recent:
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                records.append({'event': 'unreadable_record'})
        return records

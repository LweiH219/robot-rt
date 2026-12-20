#!/usr/bin/env python3
"""Sync the local robot-rt workspace to a remote IPC safely (zero external deps).

Excludes .git, __pycache__, *.pyc, configs/hosts/, and sensitive local notes.
Supports SSH key auth by default, or password auth via ROBOT_RT_SSH_PASS env var.
"""

import argparse
import os
from pathlib import Path
import pty
import select
import sys
import time

DEFAULT_EXCLUDES = (
    ".git",
    "__pycache__",
    "*.pyc",
    "configs/hosts/",
    "X86主机实时性优化记录.md",
)


def repo_root() -> Path:
    return Path(__file__).resolve().parents[4]


def run_with_pty(cmd: list[str], password: str | None, timeout: int) -> int:
    pid, fd = pty.fork()
    if pid == 0:
        os.execvp(cmd[0], cmd)

    sent_password = False
    prompt_buf = b""
    output = bytearray()
    deadline = time.time() + timeout

    while time.time() < deadline:
        ready, _, _ = select.select([fd], [], [], 0.2)
        if fd in ready:
            try:
                chunk = os.read(fd, 4096)
            except OSError:
                break
            if not chunk:
                break
            if password is not None and not sent_password:
                prompt_buf += chunk
                lower = prompt_buf.lower()
                if b"are you sure you want to continue connecting" in lower:
                    os.write(fd, b"yes\n")
                    prompt_buf = b""
                elif b"password:" in lower:
                    os.write(fd, (password + "\n").encode("utf-8"))
                    sent_password = True
                    prompt_buf = b""
            else:
                output.extend(chunk)
        else:
            wpid, status = os.waitpid(pid, os.WNOHANG)
            if wpid == pid:
                while True:
                    r2, _, _ = select.select([fd], [], [], 0.05)
                    if not r2:
                        break
                    try:
                        chunk = os.read(fd, 4096)
                    except OSError:
                        break
                    if not chunk:
                        break
                    output.extend(chunk)
                sys.stdout.buffer.write(output)
                sys.stdout.flush()
                return os.waitstatus_to_exitcode(status)

    try:
        os.close(fd)
    except OSError:
        pass
    try:
        _, status = os.waitpid(pid, 0)
        rc = os.waitstatus_to_exitcode(status)
    except ChildProcessError:
        rc = 0
    sys.stdout.buffer.write(output)
    sys.stdout.flush()
    return rc


def main() -> int:
    parser = argparse.ArgumentParser(description="Safe rsync deployment of robot-rt to a target IPC")
    parser.add_argument("--host", required=True, help="Target IPC IP or hostname")
    parser.add_argument("--user", required=True, help="SSH username on target IPC")
    parser.add_argument("--port", type=int, default=22, help="SSH port (default: 22)")
    parser.add_argument("--remote-dir", default="~/robot-rt/", help="Remote target directory (default: ~/robot-rt/)")
    parser.add_argument("--source", type=Path, default=repo_root(), help="Local robot-rt repo root")
    parser.add_argument("--timeout", type=int, default=60, help="Timeout in seconds (default: 60)")
    args = parser.parse_args()

    src = str(args.source.resolve()).rstrip("/") + "/"
    dst_dir = args.remote_dir.rstrip("/") + "/"
    ssh_cmd = f"ssh -p {args.port} -o StrictHostKeyChecking=accept-new -o ConnectTimeout=10"

    cmd = ["rsync", "-avz", "-e", ssh_cmd]
    for pattern in DEFAULT_EXCLUDES:
        cmd.append(f"--exclude={pattern}")
    cmd.extend([src, f"{args.user}@{args.host}:{dst_dir}"])

    password = os.environ.get("ROBOT_RT_SSH_PASS")
    return run_with_pty(cmd, password, args.timeout)


if __name__ == "__main__":
    raise SystemExit(main())

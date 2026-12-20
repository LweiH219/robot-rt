#!/usr/bin/env python3
"""Execute a shell command on a remote IPC over SSH (zero external deps).

Supports SSH key auth by default, or password auth via ROBOT_RT_SSH_PASS env var.
"""

import argparse
import os
import pty
import select
import sys
import time


def run_ssh(host: str, user: str, port: int, remote_cmd: str, password: str | None, timeout: int) -> int:
    cmd = [
        "ssh",
        "-p", str(port),
        "-o", "StrictHostKeyChecking=accept-new",
        "-o", "ConnectTimeout=10",
        f"{user}@{host}",
        remote_cmd,
    ]
    pid, fd = pty.fork()
    if pid == 0:
        os.execvp("ssh", cmd)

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
        rc = -1
    sys.stdout.buffer.write(output)
    sys.stdout.flush()
    return rc


def main() -> int:
    parser = argparse.ArgumentParser(description="Run a remote command on a target IPC over SSH")
    parser.add_argument("--host", required=True, help="Target IPC IP or hostname")
    parser.add_argument("--user", required=True, help="SSH username on target IPC")
    parser.add_argument("--port", type=int, default=22, help="SSH port (default: 22)")
    parser.add_argument("--cmd", required=True, help="Remote shell command to execute")
    parser.add_argument("--timeout", type=int, default=60, help="Timeout in seconds (default: 60)")
    args = parser.parse_args()

    password = os.environ.get("ROBOT_RT_SSH_PASS")
    return run_ssh(args.host, args.user, args.port, args.cmd, password, args.timeout)


if __name__ == "__main__":
    raise SystemExit(main())

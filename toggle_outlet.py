#!/usr/bin/env python3
"""
Toggle an APC PDU outlet over SSH (paramiko) — no SNMP.

Usage: ./toggle_outlet.py on|off|reboot|status [outlet_num]
Reads credentials from ./.env next to this script.
"""
import os
import sys
from pathlib import Path

# Auto-reexec into sibling .venv if present and we're not already in it.
_here = Path(__file__).resolve().parent
_venv = _here / ".venv"
_venv_py = _venv / "bin" / "python"
if _venv_py.exists() and Path(sys.prefix).resolve() != _venv.resolve():
    os.execv(str(_venv_py), [str(_venv_py), __file__, *sys.argv[1:]])

import argparse
import socket
import time

import paramiko

sys.path.insert(0, str(_here))
from thermal_ctl import _ssh

PROMPT = b"apc>"
CMD = {"on": "olOn", "off": "olOff", "reboot": "olReboot", "status": "olStatus"}


def load_env(path):
    env = {}
    for line in Path(path).read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        env[k.strip()] = v.strip()
    return env


def recv_until(chan, needle, timeout):
    buf = b""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if needle in buf:
            return buf
        try:
            chunk = chan.recv(65535)
        except socket.timeout:
            chunk = b""
        if chunk:
            buf += chunk
        else:
            time.sleep(0.05)
    raise TimeoutError(f"prompt not seen in {timeout}s; got: {buf!r}")


def run(host, user, pw, cli_cmd, timeout=10):
    c = _ssh.build_client()
    try:
        c.connect(host, username=user, password=pw, timeout=timeout,
                  banner_timeout=timeout, allow_agent=False, look_for_keys=False)
    except paramiko.BadHostKeyException as e:
        raise SystemExit(f"[!] {_ssh.host_key_changed_hint(host)}") from e
    try:
        chan = c.invoke_shell()
        chan.settimeout(timeout)
        recv_until(chan, PROMPT, timeout)
        chan.send(cli_cmd + "\r\n")
        out = recv_until(chan, PROMPT, timeout).decode("latin-1", errors="replace")
        return out
    finally:
        c.close()


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=list(CMD))
    ap.add_argument("outlet", nargs="?", type=int, default=1)
    args = ap.parse_args()

    env = load_env(_here / ".env")
    host = env["APC_HOST"]
    user = env["APC_SSH_USER"]
    pw = env["APC_SSH_PASS"]

    cli_cmd = f"{CMD[args.cmd]} {args.outlet}"
    out = run(host, user, pw, cli_cmd)
    # Strip the echoed command and trailing prompt for readability.
    lines = [ln.rstrip() for ln in out.splitlines()
             if ln.strip() and ln.strip() != cli_cmd and not ln.strip().endswith("apc>")]
    for ln in lines:
        print(ln)


if __name__ == "__main__":
    main()

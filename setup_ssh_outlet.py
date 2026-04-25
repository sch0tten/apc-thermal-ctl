#!/usr/bin/env python3
"""
Provision a restricted Outlet user on an APC PDU over its admin CLI
(SSH if open, telnet otherwise), enable SSH, and write credentials to
./.env for use by toggle_outlet.py.

Usage:
    ./setup_ssh_outlet.py -i 192.168.10.100                       # default apc/apc, outlet 1
    ./setup_ssh_outlet.py -i 192.168.10.100 -P                    # prompt for admin password
    ./setup_ssh_outlet.py -i 192.168.10.100 --outlets 1,2,3       # multiple outlets
    ./setup_ssh_outlet.py -i 192.168.10.100 \\
        --outlet-user fan_ctl --outlet-pass 'Sup3rSecret!'        # pin specific creds
    ./setup_ssh_outlet.py -i 192.168.10.100 \\
        --outlet-user fan_ctl --outlet-pass-prompt                # prompt for outlet pass
    ./setup_ssh_outlet.py -i 192.168.10.100 --transport telnet    # force telnet

If you already have an Outlet user provisioned out-of-band (web UI, manual
CLI, ansible, etc.) just write ./.env yourself — see README.

No SNMP is used; all writes go through the APC command-line interface.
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
import getpass
import re
import secrets
import socket
import string
import time
import warnings

import paramiko

sys.path.insert(0, str(_here))
from thermal_ctl import _ssh


def _import_telnetlib():
    """Lazy import: stdlib ``telnetlib`` is deprecated in 3.12 and removed in
    3.13. Importing only when the telnet path is actually used means SSH-only
    operation works on 3.13+ without telnetlib3."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            import telnetlib
        return telnetlib
    except ImportError as e:
        raise RuntimeError(
            "telnet support requires Python <3.13 (stdlib telnetlib). "
            "On 3.13+ either install telnetlib3 and adapt this script, or "
            "enable SSH on the PDU out-of-band and re-run with "
            "--transport ssh.") from e


ALPHABET = string.ascii_letters + string.digits
PW_LEN = 16
PROMPT = b"apc>"


def randstr(n, alpha=ALPHABET):
    return "".join(secrets.choice(alpha) for _ in range(n))


def port_open(host, port, timeout=3):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except (socket.timeout, ConnectionError, OSError):
        return False


class AdminCli:
    """Common interface over SSH or telnet to the APC NMC CLI."""

    def __init__(self, host, user, password, transport, timeout=15):
        self.host, self.user, self.password = host, user, password
        self.transport, self.timeout = transport, timeout
        self._ssh = None
        self._chan = None
        self._tn = None

    def connect(self):
        if self.transport == "ssh":
            self._connect_ssh()
        else:
            self._connect_telnet()

    def _connect_ssh(self):
        c = _ssh.build_client()
        try:
            c.connect(
                self.host, username=self.user, password=self.password,
                timeout=self.timeout, banner_timeout=self.timeout,
                allow_agent=False, look_for_keys=False,
            )
        except paramiko.BadHostKeyException as e:
            raise RuntimeError(_ssh.host_key_changed_hint(self.host)) from e
        self._ssh = c
        ch = c.invoke_shell()
        ch.settimeout(self.timeout)
        self._chan = ch
        # Drain login banner until prompt.
        self._recv_until(PROMPT, timeout=self.timeout)

    def _connect_telnet(self):
        telnetlib = _import_telnetlib()
        tn = telnetlib.Telnet(self.host, 23, timeout=self.timeout)
        tn.read_until(b"User Name", timeout=self.timeout)
        tn.read_until(b":", timeout=3)
        tn.write(self.user.encode() + b"\r\n")
        tn.read_until(b"Password", timeout=self.timeout)
        tn.read_until(b":", timeout=3)
        tn.write(self.password.encode() + b"\r\n")
        idx, _, _ = tn.expect([PROMPT, rb"User Name"], timeout=self.timeout)
        if idx != 0:
            raise RuntimeError("telnet login rejected (check credentials)")
        self._tn = tn

    def _recv_until(self, needle, timeout):
        """Read from SSH channel until `needle` is seen or timeout elapses."""
        buf = b""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if needle in buf:
                return buf
            try:
                chunk = self._chan.recv(65535)
            except socket.timeout:
                chunk = b""
            if chunk:
                buf += chunk
            else:
                time.sleep(0.05)
        raise TimeoutError(f"prompt {needle!r} not seen in {timeout}s; got: {buf!r}")

    def run(self, cmd, timeout=8):
        if self._tn is not None:
            self._tn.write(cmd.encode() + b"\r\n")
            return self._tn.read_until(PROMPT, timeout=timeout).decode(
                "latin-1", errors="replace")
        self._chan.send(cmd + "\r\n")
        return self._recv_until(PROMPT, timeout=timeout).decode(
            "latin-1", errors="replace")

    def close(self):
        try:
            if self._tn is not None:
                try:
                    self._tn.write(b"quit\r\n")
                except OSError:
                    pass
                self._tn.close()
            if self._chan is not None:
                self._chan.send("quit\r\n")
                time.sleep(0.3)
                self._chan.close()
            if self._ssh is not None:
                self._ssh.close()
        except Exception:
            pass


def pick_transport(host, prefer="auto", probe_timeout=3):
    if prefer in ("ssh", "telnet"):
        return prefer
    if port_open(host, 22, probe_timeout):
        return "ssh"
    if port_open(host, 23, probe_timeout):
        return "telnet"
    raise RuntimeError(f"neither SSH (22) nor telnet (23) open on {host}")


def parse_outlets(spec):
    """Accept '1', '1,2', '1-3', '1,3-5'. Return sorted list of ints 1..24."""
    out = set()
    for chunk in spec.split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        if "-" in chunk:
            a, b = (int(x) for x in chunk.split("-", 1))
            if a > b:
                a, b = b, a
            out.update(range(a, b + 1))
        else:
            out.add(int(chunk))
    bad = [n for n in out if not (1 <= n <= 24)]
    if bad:
        raise argparse.ArgumentTypeError(f"outlet#s out of range: {bad}")
    return sorted(out)


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-i", "--ip", required=True, help="PDU IP")
    ap.add_argument("-u", "--user", default="apc", help="admin user (default: apc)")
    ap.add_argument("-p", "--password", default=None,
                    help="admin password (default: apc, unless -P)")
    ap.add_argument("-P", "--prompt", action="store_true",
                    help="prompt for admin password interactively")
    ap.add_argument("--transport", choices=["auto", "ssh", "telnet"], default="auto",
                    help="admin CLI transport (default: auto-detect)")
    ap.add_argument("--outlets", default="1", type=parse_outlets,
                    help="outlets to assign, e.g. '1', '1,2', '1-3' (default: 1)")
    ap.add_argument("--outlet-user", default=None,
                    help="username for the outlet user "
                         "(default: random 'pdu_<6chars>')")
    ap.add_argument("--outlet-pass", default=None,
                    help="password for the outlet user "
                         "(default: random 16 chars). APC requires >= 8 chars.")
    ap.add_argument("--outlet-pass-prompt", action="store_true",
                    help="prompt for the outlet user password interactively")
    ap.add_argument("--outdir", default=".", help="where to write .env")
    ap.add_argument("--keep-existing", action="store_true",
                    help="do not delete an existing user with the same name "
                         "(by default we userDelete first so password resets cleanly)")
    args = ap.parse_args()

    admin_pw = getpass.getpass(f"admin password for {args.user}@{args.ip}: ") \
        if args.prompt else (args.password or "apc")

    new_user = args.outlet_user or ("pdu_" + randstr(6).lower())
    if args.outlet_pass_prompt:
        new_pw = getpass.getpass(f"password for outlet user {new_user!r}: ")
    else:
        new_pw = args.outlet_pass or randstr(PW_LEN)
    if len(new_pw) < 8:
        print("[!] outlet password must be >= 8 characters (APC requirement)",
              file=sys.stderr); sys.exit(2)

    try:
        transport = pick_transport(args.ip, prefer=args.transport)
    except RuntimeError as e:
        print(f"[!] {e}", file=sys.stderr); sys.exit(1)

    print(f"[*] connecting to {args.ip} via {transport.upper()} as {args.user}...")
    cli = AdminCli(args.ip, args.user, admin_pw, transport)
    try:
        cli.connect()
    except paramiko.AuthenticationException:
        print("[!] SSH auth failed. Retry with -P to enter a rotated password.",
              file=sys.stderr); sys.exit(1)
    except Exception as e:
        print(f"[!] {transport} connect error: {e}", file=sys.stderr); sys.exit(1)

    transcript = []

    def send(cmd, to=8, redact=None):
        """Run *cmd* on the device, capture the response in the transcript.

        If *redact* is given, the literal string is replaced with ``***`` in
        the captured copy before it ever lands in the transcript buffer —
        used so the new outlet password is never echoed to stdout when the
        transcript is printed at the end of the run.
        """
        out = cli.run(cmd, timeout=to)
        captured = out.replace(redact, "***") if redact else out
        transcript.append(captured)
        return out

    # 1. Enable SSH (idempotent).
    send("console -s enable")

    # 2. Create outlet user. userDelete first (ignored if absent) unless told not to.
    if not args.keep_existing:
        send(f"userDelete {new_user}")
    send(f"userAdd {new_user}")
    # The CLI echoes its argv back; redact the password so it doesn't reach
    # stdout / pipes / CI logs via the transcript print below.
    send(f"userPasswd {new_user} {new_pw} {new_pw}", redact=new_pw)

    # 3. Assign outlets.
    for n in args.outlets:
        send(f"olAssignUsr {n} {new_user}")

    # 4. Verify.
    verify = send("userList")
    cli.close()

    print("\n----- device transcript (password redacted) -----")
    print("".join(transcript))
    print("----- end transcript -----\n")

    # Confirm our user shows up with the expected outlets.
    m = re.search(rf"^{re.escape(new_user)}\s+(\S+)\s+(\S+)\s+(\S+)",
                  verify, re.MULTILINE)
    if not m:
        print(f"[!] user {new_user!r} not found in userList output — check transcript.",
              file=sys.stderr); sys.exit(2)
    utype, status, outlets = m.group(1), m.group(2), m.group(3)
    print(f"[+] created user: {new_user}  type={utype}  status={status}  outlets={outlets}")

    outdir = Path(args.outdir).resolve()
    outdir.mkdir(parents=True, exist_ok=True)
    env_path = outdir / ".env"

    env_path.write_text(
        "# Generated by setup_ssh_outlet.py - DO NOT COMMIT\n"
        f"APC_HOST={args.ip}\n"
        f"APC_SSH_USER={new_user}\n"
        f"APC_SSH_PASS={new_pw}\n"
    )
    os.chmod(env_path, 0o600)

    print(f"[+] wrote {env_path}  (mode 0600)")
    print(f"\n[*] test:  ./toggle_outlet.py status {args.outlets[0]}")
    print(f"           ./toggle_outlet.py off    {args.outlets[0]}")


if __name__ == "__main__":
    main()

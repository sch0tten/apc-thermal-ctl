"""APC NMC SSH client. One paramiko connect per .session(); use the session
to amortize the connect cost when issuing several outlet commands per tick.
"""
import socket
import time
from contextlib import contextmanager

import paramiko

from . import _ssh

PROMPT = b"apc>"
DEFAULT_TIMEOUT = 10
CONNECT_RETRIES = 3


class PduError(RuntimeError):
    pass


class _Session:
    def __init__(self, chan, timeout):
        self.chan = chan
        self.timeout = timeout

    def run(self, cmd):
        self.chan.send(cmd + "\r\n")
        return _recv_until(self.chan, PROMPT, self.timeout).decode(
            "latin-1", errors="replace")


class ApcPdu:
    """APC switched-rack PDU controlled via the NMC SSH CLI."""

    def __init__(self, host, user, password, *, timeout=DEFAULT_TIMEOUT):
        self.host = host
        self.user = user
        self.password = password
        self.timeout = timeout

    def _connect(self):
        last = None
        for _ in range(CONNECT_RETRIES):
            try:
                c = _ssh.build_client()
                c.connect(
                    self.host, username=self.user, password=self.password,
                    timeout=self.timeout, banner_timeout=self.timeout,
                    allow_agent=False, look_for_keys=False,
                )
                return c
            except paramiko.BadHostKeyException as e:
                # Don't retry on host-key mismatch — that's not a flake.
                raise PduError(_ssh.host_key_changed_hint(self.host)) from e
            except (socket.timeout, TimeoutError, paramiko.SSHException) as e:
                last = e
                time.sleep(1.0)
        raise PduError(f"SSH connect to {self.host} failed: {last}")

    @contextmanager
    def session(self):
        c = self._connect()
        try:
            chan = c.invoke_shell()
            chan.settimeout(self.timeout)
            _recv_until(chan, PROMPT, self.timeout)
            yield _Session(chan, self.timeout)
        finally:
            c.close()

    # -- High-level outlet ops --
    def outlet_on(self, n):
        with self.session() as s:
            return _expect_success(s.run(f"olOn {n}"), f"olOn {n}")

    def outlet_off(self, n):
        with self.session() as s:
            return _expect_success(s.run(f"olOff {n}"), f"olOff {n}")

    def outlet_status(self, n):
        with self.session() as s:
            out = s.run(f"olStatus {n}")
        return _parse_status(out)

    def outlet_status_all(self):
        with self.session() as s:
            out = s.run("olStatus all")
        results = {}
        for line in out.splitlines():
            line = line.strip()
            if ":" not in line:
                continue
            # " 1: Outlet 1: On"
            parts = line.split(":")
            if len(parts) >= 3 and parts[0].strip().isdigit():
                results[int(parts[0].strip())] = parts[-1].strip().lower()
        return results


def _recv_until(chan, needle, timeout):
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
    raise PduError(f"prompt {needle!r} not seen in {timeout}s; got: {buf!r}")


def _expect_success(output, what):
    if "E000: Success" not in output:
        raise PduError(f"{what} unexpected response: {output!r}")
    return output


def _parse_status(output):
    """Pull 'on' / 'off' / None from olStatus output."""
    for line in output.splitlines():
        line = line.strip()
        if line.endswith("On"):
            return "on"
        if line.endswith("Off"):
            return "off"
    return None

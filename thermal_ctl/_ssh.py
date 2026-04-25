"""Shared SSH client construction with TOFU host-key verification.

Modeled on OpenSSH's ``StrictHostKeyChecking=accept-new``: on first contact
with a host, record its key to a project-local ``known_hosts`` file and
proceed (printing the fingerprint to stderr). On subsequent contacts,
verify strictly — paramiko raises ``BadHostKeyException`` if the key
changed, which callers should translate into a domain-level error with a
remediation hint.

Environment overrides:
  APC_SSH_KNOWN_HOSTS   path to known_hosts file (default: <project>/.state/known_hosts)
  APC_SSH_INSECURE      if set to "1", revert to AutoAddPolicy with a stderr
                        warning. Use only for explicit re-key / firmware-reset
                        recovery; not for normal operation.

Why a project-local known_hosts file rather than ``~/.ssh/known_hosts``:
the controller typically runs from cron, where the system known_hosts may
not be curated by the same user that ran the smoke-test interactively. A
project-local file makes the trust boundary explicit and per-project.
"""
import os
import sys
from pathlib import Path

import paramiko

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_KNOWN_HOSTS = PROJECT_ROOT / ".state" / "known_hosts"


def _format_fp(key):
    """OpenSSH-style 'ssh-rsa SHA256:abc...' fingerprint."""
    import base64
    import hashlib
    sha = hashlib.sha256(key.asbytes()).digest()
    b64 = base64.b64encode(sha).decode().rstrip("=")
    return f"{key.get_name()} SHA256:{b64}"


class _AcceptNewPolicy(paramiko.MissingHostKeyPolicy):
    """Trust on first use: record an unseen host key, refuse on later mismatch."""

    def __init__(self, known_hosts_path):
        self.path = Path(known_hosts_path)

    def missing_host_key(self, client, hostname, key):
        print(f"[apc-ssh] new host key for {hostname}: {_format_fp(key)}\n"
              f"[apc-ssh] recorded to {self.path} — verify against the PDU's "
              f"web UI (Configuration > Network > SSH) on first deploy.",
              file=sys.stderr)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        client.get_host_keys().add(hostname, key.get_name(), key)
        # save_host_keys writes the in-memory known_hosts (now including the
        # newly accepted key) to disk in OpenSSH format.
        client.save_host_keys(str(self.path))


def known_hosts_path():
    return Path(os.environ.get("APC_SSH_KNOWN_HOSTS") or DEFAULT_KNOWN_HOSTS)


def build_client():
    """Return a paramiko.SSHClient configured with TOFU host-key verification.

    Caller is responsible for calling .connect() and .close()."""
    c = paramiko.SSHClient()

    if os.environ.get("APC_SSH_INSECURE") == "1":
        print("[apc-ssh] WARNING: APC_SSH_INSECURE=1 — accepting any host key. "
              "This disables MITM protection.", file=sys.stderr)
        c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        return c

    kh = known_hosts_path()
    if kh.exists():
        try:
            c.load_host_keys(str(kh))
        except (IOError, OSError) as e:
            raise RuntimeError(
                f"can't read APC_SSH_KNOWN_HOSTS at {kh}: {e}") from e
    c.set_missing_host_key_policy(_AcceptNewPolicy(kh))
    return c


def host_key_changed_hint(host):
    """Human-readable remediation for a BadHostKeyException."""
    kh = known_hosts_path()
    return (
        f"PDU host key for {host} no longer matches the one recorded in {kh}. "
        f"This means either (a) the NMC was reset / re-flashed and got a new "
        f"key, (b) the IP now points at a different device, or (c) someone is "
        f"intercepting the connection. If you trust the change, remove the "
        f"entry for {host} from {kh} (or delete the file and re-record on "
        f"next connect)."
    )

# Security

## Reporting a vulnerability

Please report security issues privately by opening a
[GitHub security advisory](../../security/advisories/new) on this repo,
**not** as a public issue. If you can't use security advisories, email the
maintainer (address in `git log`).

Please give us a reasonable window to respond before public disclosure. A
realistic target is 30 days; longer if a coordinated PDU-firmware fix is
required upstream.

## Scope

In scope:

- Anything in `thermal_ctl/`, `setup_ssh_outlet.py`, `toggle_outlet.py`,
  `discover.py`, `weekly_report.py`.
- Misuse of credentials read from `.env` or passed via CLI.
- SSH host-key handling and any path that could enable MITM against a PDU.
- Command construction / injection via the APC NMC CLI.

Out of scope:

- Vulnerabilities in upstream dependencies — please report those upstream
  (paramiko, pysnmp, scapy). We will track and bump.
- Vulnerabilities in the APC NMC firmware itself — report to Schneider
  Electric. We may add a workaround if one is feasible.
- Anything that requires already having root on the host running the
  controller (the controller reads `.env` and runs `nvidia-smi`; any
  compromise at that level already owns the box).

## Threat model

This project is designed for a **trusted private network** between the host
and the PDU — typically a management VLAN or rack-internal subnet. It is
**not** designed to be safe against an attacker on the same L2 segment as
the PDU.

Specifically:

- The APC NMC CLI requires a password over SSH; there is no key-based auth.
  An attacker who can sniff the wire and break the channel can read the
  outlet user's password.
- An attacker who can intercept the first SSH connection (before
  `.state/known_hosts` records the host key) can perform a host-key
  substitution attack. See "Host-key handling" in the README — verify the
  fingerprint printed on first contact against the PDU's web UI before
  committing to it.
- The Outlet user this project provisions is restricted to specific outlets
  via `olAssignUsr`, but it can still cycle those outlets at will. Treat
  the credential as having that blast radius.

## What we do to reduce risk

- **TOFU host-key verification.** First connection records the PDU's host
  key to `.state/known_hosts`; subsequent connections refuse to proceed if
  the key changed. Override via `APC_SSH_INSECURE=1` (with a stderr
  warning) only for explicit firmware-reset / rekey scenarios.
- **Least-privilege provisioning.** `setup_ssh_outlet.py` creates an
  `Outlet`-type APC user scoped to the outlets you name, never an
  Administrator user.
- **`.env` written mode 0600.** Generated credentials are not echoed to
  stdout; `userPasswd` lines are redacted from the device transcript the
  provisioner prints.
- **Failsafe-on-sensor-loss.** If the temperature sensor stops reading for
  longer than the configured threshold, all cooling devices are forced ON.
  Errs toward over-cooling, never silent under-cooling.

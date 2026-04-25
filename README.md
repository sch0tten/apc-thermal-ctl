# apc-thermal-ctl

Closed-loop thermal control for ML / MLOps workstations: read GPU silicon
temperature with `nvidia-smi`, decide with hysteresis + soak detection, and
modulate external rack-cooling actuators (fans, pumps, air movers) by
switching their power outlets on an **APC Switched Rack PDU**.

The control plane talks to the PDU over **SSH + the APC CLI** rather than
SNMP — for the reasons in [Why not SNMP](#why-not-snmp).

What you get:

- A one-shot **provisioning** script that enables SSH on a fresh PDU, creates
  a least-privilege Outlet user, and writes credentials to a local `.env`.
- A small **manual outlet toggle** (on / off / reboot / status) over SSH.
- `thermal_ctl/` — a rack-level **thermal controller** with per-device
  hysteresis, thermal-soak detection, min-dwell relay protection, and a
  sensor-loss failsafe. Designed for ML / MLOps workstations doing long
  training runs that thermally saturate the GPU.
- A weekly log audit script that summarises transitions, time-on, soak events
  and anomalies in markdown.
- A network discovery script (ARP + SNMP fingerprint) for finding APC devices
  on a /24.

Tested on **APC AP7900B** with AOS firmware **v6.4.6** driving an
**NVIDIA RTX PRO 6000 Blackwell Max-Q**. The CLI verbs used here
(`olOn`, `olOff`, `olStatus`, `userAdd`, `userPasswd`, `olAssignUsr`,
`console -s enable`) are stable across AOS 6.x and present on most
rPDU2-class boards.

---

## Motivation

NVIDIA and the rest of the accelerator industry will tell you that an 82 °C
GPU die temperature is "within healthy operating range." On paper they're
right — the silicon won't throttle until the high 80s and won't damage
itself until well past that. In practice, an **RTX PRO 6000 Blackwell
Max-Q** holding 80-something for the duration of a multi-hour training run
is running hot: the package is dumping heat into the chassis, the internal
blower is flat-out at the top of its curve, and the rest of the box —
DIMMs, NVMe controllers, VRMs, the air the *next* job inhales — is
breathing it.

The card itself can't do much about that. A Max-Q part is, by definition,
constrained to a thermal envelope the workstation form factor will
tolerate; you get the cooling the internal blower can move at its loudest
setting, and that's the ceiling.

What you *can* do is push more air through the rack from the outside, with
a **booster** — a high-static-pressure 120 mm pusher, a ducted desk fan,
whatever moves CFM through the chassis intake. That has historically been
a manual, always-on accessory: spin it up when training starts, forget to
turn it off when training ends, listen to it whine through every idle
weekend.

This repo closes the loop. It reads `nvidia-smi --query-gpu=temperature.gpu`
once a minute and engages the booster — fan, pump, air mover, whatever
you've wired in — by switching its outlet on the rack PDU. The default
trip point is **70 °C**: well clear of the silicon's danger zone, and far
enough below sustained-workload temps that the booster has runway to
*prevent* the soak rather than chase it. Hysteresis keeps the relay from
chattering, min-dwell protects its cycle life, and soak detection catches
the failure mode plain hysteresis misses — a GPU that sits at 68 °C for
ninety minutes during a training plateau, never quite tripping `on_at`
but absolutely thermally soaking the chassis.

As far as we know this is the first server-shaped take on the pattern.
Datacenter chassis fans key off **inlet-air** temperature, not **workload
silicon** temperature, and PDUs have historically not been part of the
cooling control plane. They are now.

---

## Why not SNMP

SNMP works for read paths (and we still use it for discovery), but for **writes**
to a switched PDU it has three problems we hit live:

1. **Config creep.** Every SNMPv3 user added to the NMC persists in the device
   database forever. Over time you accumulate forgotten users with various
   permissions across firmware upgrades. SNMPv1/v2c is worse — write community
   strings give *plenary* access to every OID on the device.

2. **No per-outlet authorization.** SNMP communities and v3 users don't have
   outlet-level scope. A write community / write-capable v3 user can flip any
   outlet, change network config, reset the NMC, etc. The APC CLI has a
   first-class `Outlet` user type that is restricted to a specific list of
   outlets via `olAssignUsr` — exactly the granularity you want.

3. **OID drift across firmware.** AP7900B with the rPDU2 firmware exposes the
   *same outlet* through both the legacy `rPDUOutletControlOutletCommand`
   (`...318.1.1.4.4.2.1.3`) and the modern
   `rPDU2OutletSwitchedStatusState` (`...318.1.1.26.9.2.3.1.5`) OIDs — and they
   *disagree*: the legacy OID acts as a "last command" register while the new
   one reflects actual switch state. SET writes to one returned `genErr` while
   SET writes to the other succeeded silently. The behaviour is poorly
   documented and changes across AOS releases. The CLI returns
   `E000: Success` or an explicit error string and is unambiguous.

The CLI also writes a real audit trail to the device's event log
(`username executed olOff 1`), which SNMP writes generally don't.

So: SNMP for **discovery** (what's on the wire), SSH for **control**.

---

## Security model

Full threat model and disclosure process: [SECURITY.md](SECURITY.md). The
short version:

- This project is designed for a **trusted private network** between the
  host and the PDU (a management VLAN, or rack-internal subnet). It is
  not designed to be safe against an attacker on the same L2 segment.
- The Outlet user this project provisions is restricted via `olAssignUsr`
  to specific outlets — that's the blast radius if the credential leaks.
  Don't point the controller at an Administrator-level account.

### Host-key handling (TOFU)

All three SSH callers (`thermal_ctl`, `toggle_outlet.py`,
`setup_ssh_outlet.py`) use **trust-on-first-use** verification, modeled on
OpenSSH's `StrictHostKeyChecking=accept-new`:

- On the first connection to a PDU, the host key is recorded in
  `.state/known_hosts` (project-local, not `~/.ssh/known_hosts`) and the
  fingerprint is printed to stderr. **Verify it against the PDU's web UI**
  (Configuration → Network → SSH → Host Key Fingerprint) before trusting
  subsequent runs.
- On every subsequent connection, the key is verified strictly. If it
  changed, the connect is refused with a remediation hint — this catches
  both rotated NMC keys (after a firmware reset) and active MITM.

Environment overrides:

| var                    | meaning                                                                                              |
|------------------------|------------------------------------------------------------------------------------------------------|
| `APC_SSH_KNOWN_HOSTS`  | path to known_hosts file (default: `<project>/.state/known_hosts`)                                   |
| `APC_SSH_INSECURE=1`   | revert to AutoAddPolicy (accept any key, every time). Prints a warning. Use only for re-key recovery. |

If you reset the NMC and need to re-record the host key:

```sh
# remove the entry for that host (or delete the file entirely if you only
# manage one PDU)
ssh-keygen -R 192.0.2.10 -f .state/known_hosts
./toggle_outlet.py status 1   # records the new key, prints fingerprint
```

### Credentials handling

- `setup_ssh_outlet.py` writes the generated outlet password to `.env`
  (mode 0600) and **redacts it** from the device transcript that gets
  printed at the end of the run. The password never lands in stdout, pipes,
  or CI logs.
- `.env` and `configs/<rack>.toml` are both gitignored. The committed
  templates are `.env.example` and `configs/example.toml`.

---

## What's in this repo

```
apc-thermal-ctl/
├── README.md                    # this file
├── LICENSE                      # MIT
├── SECURITY.md                  # threat model + reporting
├── requirements.txt             # paramiko, pysnmp (discovery only), scapy (discovery only)
│
├── discover.py                  # ARP sweep + SNMP/HTTP fingerprint over a CIDR
├── setup_ssh_outlet.py          # provision an Outlet user, enable SSH, write .env
├── toggle_outlet.py             # manual on/off/reboot/status over SSH
│
├── thermal_ctl/                 # rack-level thermal controller (the "MLOps" layer)
│   ├── pdu.py                   #   APC NMC SSH client (multi-outlet sessions)
│   ├── _ssh.py                  #   shared TOFU host-key verification
│   ├── sensors.py               #   nvidia-smi sensor (extension point)
│   ├── strategies.py            #   hysteresis + soak + min-dwell
│   ├── state.py                 #   JSON state + sample ring
│   ├── config.py                #   TOML loader (stdlib tomllib, no PyYAML)
│   ├── controller.py            #   orchestrator
│   └── cli.py                   #   run | dryrun | status
├── thermalctl.py                # launcher (venv auto-reexec)
├── configs/example.toml         # rack config template — copy to configs/<your-rack>.toml
├── weekly_report.py             # audit logs/thermal_ctl.log → markdown report
├── tests/                       # stdlib unittest tests for the strategy code
│
├── .env.example                 # template for .env (mode 0600 when filled)
└── .state/                      # runtime state + TOFU known_hosts (gitignored)
```

`configs/<your-rack>.toml` and `.env` are gitignored — `configs/example.toml`
and `.env.example` are the only versioned templates.

---

## Install

Python **3.11 or newer** (for stdlib `tomllib`). The `setup_ssh_outlet.py`
provisioner's telnet fallback uses stdlib `telnetlib`, which was removed in
Python 3.13 — on 3.13+ the SSH path still works (`--transport ssh`), but
the telnet path will raise. See [Caveats](#caveats-and-quirks).

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

The scripts auto-reexec into `./.venv/bin/python` if it exists, so you can
invoke them directly (`./toggle_outlet.py status 1`) without activating the
venv.

---

## Quick start

### Path A — fresh PDU, provision an Outlet user

This is the common case: brand-new (or factory-reset) PDU with default
`apc / apc` admin credentials and SSH disabled.

```sh
./setup_ssh_outlet.py -i 192.0.2.10 --outlets 1
```

The script:

1. Auto-detects whether SSH or telnet is open and connects as `apc / apc`.
2. Issues `console -s enable` to turn on SSH (no reboot needed in practice on
   AOS 6.x — the listener comes up on its own within a few seconds).
3. Runs `userAdd <name>` and `userPasswd <name> <pw> <pw>` to create an
   Outlet-type user with a random username (`pdu_<6 chars>`) and a 16-character
   random password.
4. Runs `olAssignUsr <n> <name>` for each outlet listed in `--outlets`.
5. Verifies via `userList` that the user exists with the expected outlet scope.
6. Writes `./.env` (mode 0600) with the host, username and password.

You can pin specific credentials instead of random:

```sh
# Specific username + specific password
./setup_ssh_outlet.py -i 192.0.2.10 \
    --outlet-user fan_ctl --outlet-pass 'Sup3rSecret!' --outlets 1

# Specific username, prompt for password
./setup_ssh_outlet.py -i 192.0.2.10 \
    --outlet-user fan_ctl --outlet-pass-prompt --outlets 1
```

If your admin credentials are not the factory default:

```sh
./setup_ssh_outlet.py -i 192.0.2.10 -u admin -P --outlets 1
# (-P prompts for admin password; -p PW takes it on the command line)
```

Multiple outlets in one call:

```sh
./setup_ssh_outlet.py -i 192.0.2.10 --outlets 1,2,3
./setup_ssh_outlet.py -i 192.0.2.10 --outlets 1-4
```

### Path B — PDU is already provisioned

If you already have an Outlet user (provisioned via the APC web UI, your
configuration-management system, or another run of this script), skip
`setup_ssh_outlet.py` entirely and copy the template:

```sh
cp .env.example .env
chmod 0600 .env
$EDITOR .env       # fill in APC_HOST / APC_SSH_USER / APC_SSH_PASS
```

Then test:

```sh
./toggle_outlet.py status 1
```

The Outlet user only needs `Outlet` permission scoped to the outlets you care
about — see the APC NMC user guide for `userAdd` / `user -pe Outlet` /
`olAssignUsr`. **Do not point this at an Administrator-level account**: if the
credentials leak, the blast radius is the entire PDU, not one outlet.

---

## Manual control: `toggle_outlet.py`

```sh
./toggle_outlet.py status 1     # query outlet
./toggle_outlet.py on 1         # immediate on
./toggle_outlet.py off 1        # immediate off
./toggle_outlet.py reboot 1     # cycle (off, wait, on)
```

It opens one SSH session per call, runs the corresponding APC CLI verb
(`olStatus` / `olOn` / `olOff` / `olReboot`), and prints the device response.
Reads `APC_HOST`, `APC_SSH_USER`, `APC_SSH_PASS` from `./.env`.

---

## Rack-level thermal control: `thermal_ctl`

A small controller that polls a sensor, applies a per-device strategy, and
toggles outlets accordingly. Designed for the use case "I'm running long ML
training jobs and the GPU thermally saturates around 75 °C; I want a fan on
outlet 1 to engage automatically, plus a pump and a booster on outlets 2 and
3 if I add them later."

### Run modes

```sh
./thermalctl.py -c configs/example.toml status   # read sensors + cached state
./thermalctl.py -c configs/example.toml dryrun   # decide but do not touch PDU
./thermalctl.py -c configs/example.toml run      # decide and apply
```

`run` is intended to be invoked once per minute from cron:

```cron
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
* * * * * /path/to/apc-thermal-ctl/thermalctl.py -c /path/to/apc-thermal-ctl/configs/<your-rack>.toml run >/dev/null 2>&1
```

### Strategies

Each cooling device has its own strategy; today the only implemented strategy
is `hysteresis`, which combines four guardrails:

1. **Hysteresis** — engage at `on_at`, disengage at `off_at`. The deadband
   between the two is what stops the relay from chattering.
2. **Min-dwell** — refuse to flip back within `min_dwell_sec` of the previous
   transition, regardless of temperature. Protects relay cycle life.
3. **Soak detection** — if the rolling **mean** over `soak_window_sec` is
   above `soak_temp` (and we have at least `soak_min_samples` samples), force
   engage even if the instantaneous temp is in the deadband. This catches the
   "GPU sits at 68 °C for 90 minutes during training" failure mode where
   plain hysteresis would never fire.
4. **Failsafe** — if sensor reads have been failing for
   `failsafe_on_sensor_loss_sec` (set in `[settings]`), force every cooling
   device under that strategy ON. Errs on the side of over-cooling rather
   than under-cooling unattended hardware.

### Staged cooling

To stage fan → pump → booster, give each device its own thresholds:

```toml
[[strategies.devices]]
device  = "rack-a-fan"
on_at   = 70
off_at  = 65

[[strategies.devices]]
device  = "rack-a-pump"
on_at   = 75
off_at  = 70
min_dwell_sec = 300

[[strategies.devices]]
device  = "rack-a-booster"
on_at   = 80
off_at  = 72
min_dwell_sec = 300
```

The fan engages first, the pump joins it five degrees later, the booster
last — no separate "staged" strategy class needed; staging falls out of
threshold ordering.

### Multi-rack

Drop a second config (`configs/<other-rack>.toml`) declaring its own PDUs /
sensors / devices and add a second cron line. The package itself is
rack-agnostic.

### Logs and state

- `logs/thermal_ctl.log` — rotating log (1 MB × 5 backups). Every transition
  is logged with the strategy reason; min-dwell skips and decisions are at
  INFO so you can audit what *almost* happened.
- `.state/state.json` — last-known device state per strategy plus the rolling
  sample ring used for soak detection. Survives reboots.

### Weekly audit

```sh
./weekly_report.py            # last 7 days
./weekly_report.py --days 30  # last 30 days
```

Markdown to stdout. Columns: transitions, time-on, soak engagements,
min-dwell skips. Flags any week with > 20 min-dwell skips on a device
(a sign the deadband is too narrow), and surfaces failsafe / sensor-error
counts. Pipe to `mail` if you want it in your inbox.

---

## Discovery: `discover.py`

Sweep a /24 by ARP, fingerprint each responder via SNMPv1 `sysDescr` and an
HTTP `<title>` grab, and tag anything that looks APC by OUI or banner.

```sh
sudo ./discover.py --list-ifaces                   # show usable NICs
sudo ./discover.py -I enp3s0                       # sweep iface's own subnet
sudo ./discover.py -I enp3s0 -n 192.168.10.0/24    # sweep explicit CIDR
sudo ./discover.py -I enp3s0 -i 192.0.2.10     # arping + fingerprint one IP
     ./discover.py -i 192.0.2.10               # fingerprint only (no root)
```

ARP sweep needs root / `CAP_NET_RAW`. The single-IP fingerprint mode without
`-I` is unprivileged.

---

## Caveats and quirks

- **APC NMC SSH stack is `cryptlib`**, not OpenSSH. It announces itself as
  `SSH-2.0-cryptlib` in the banner. Modern paramiko (≥ 3.0) handles it, but
  the *first* connect after enabling SSH occasionally races the listener
  coming fully up — `toggle_outlet.py` and `thermalctl.py` both retry a few
  times to absorb this.
- **"Reboot required" messages** appear in the CLI after `console -s enable`
  on AP7900B. In practice the listener comes up within a few seconds without
  a reboot. If your firmware genuinely needs the reboot, do `reboot` from
  the CLI — only the NMC restarts; outlet state is preserved on AP79xx-class
  boards.
- **Telnet is on by default** on factory-reset boards. The provisioning
  script uses it as a fallback to enable SSH; once SSH is up you can disable
  telnet with `console -t disable`.
- **Python 3.13+ removes stdlib `telnetlib`.** Importing it is therefore
  lazy: the SSH path of `setup_ssh_outlet.py` works on any supported
  Python, but the telnet fallback raises a clear error on 3.13+. If your
  PDU has SSH already enabled, pass `--transport ssh` and you're fine.
  Otherwise stay on 3.11 / 3.12 for provisioning, or enable SSH from the
  PDU's web UI first.
- **Outlet user passwords must be ≥ 8 characters** (APC firmware constraint).
  `setup_ssh_outlet.py` validates this when you supply `--outlet-pass` and
  generates 16 chars when randomising.

---

## Tests

Stdlib `unittest`, no extra dependencies. The tests cover the strategy
code (the part most likely to silently misbehave under boundary conditions):

```sh
.venv/bin/python -m unittest discover -s tests -v
```

Add cases as you add strategies; the existing tests are a template for
deadband / min-dwell / soak-window coverage.

---

## Files you'll edit

- `configs/<rack>.toml` — your rack's PDUs, sensors, cooling devices, and
  strategy thresholds. Copy `configs/example.toml` (heavily commented) and
  edit. Gitignored.
- `.env` — `APC_HOST`, `APC_SSH_USER`, `APC_SSH_PASS`. Mode 0600.
  Gitignored. Generated by `setup_ssh_outlet.py`, or copy from
  `.env.example` if you provisioned the Outlet user out-of-band.

## Files you probably won't edit

- Anything in `thermal_ctl/`. Adding a sensor type means a small change to
  `sensors.py` (one factory entry); adding a strategy type means a small
  change to `strategies.py` (one factory entry). Both have explicit
  registries at the bottom of the file.

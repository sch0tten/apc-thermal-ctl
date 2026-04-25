#!/usr/bin/env python3
"""
Weekly thermal_ctl log report. Run by hand:

    ./weekly_report.py                       # last 7 days, default config + log dir
    ./weekly_report.py --days 14
    ./weekly_report.py --config configs/ai02.toml --log-dir logs

Stdlib-only. Parses logs/thermal_ctl.log (and rotated *.log.1, .log.2, ...),
counts transitions, time-on, soak engagements, min-dwell skips, failsafe
events, and sensor errors. Prints a markdown summary suitable for piping
to mail or just reading.
"""
import argparse
import re
import sys
import tomllib
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_CONFIG = HERE / "configs" / "ai02.toml"
DEFAULT_LOG_DIR = HERE / "logs"
MIN_DWELL_FLAG = 20            # >this many skips/week → flag

TS = r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})"
RE_APPLY = re.compile(
    rf"^{TS}\s+INFO\s+(\S+)\s+outlet\s+(\d+):\s+(on|off)\s+OK\s+\((.+)\)\s*$")
RE_DECIDE = re.compile(
    rf"^{TS}\s+INFO\s+\[(\S+?)/\S+?\]\s+cur=\S+\s+->\s+(\S+)\s+\((.+)\)\s*$")
RE_SENSOR_FAIL = re.compile(rf"^{TS}\s+ERROR\s+\[\S+\]\s+sensor read failed:")
RE_FAILSAFE = re.compile(rf"^{TS}\s+WARNING\s+\[\S+\]\s+FAILSAFE engaging")


def load_outlet_map(config_path):
    """{ (pdu_name, outlet_n): device_name } from TOML, ignoring secrets."""
    if not config_path.exists():
        return {}
    data = tomllib.loads(config_path.read_text())
    return {(d["pdu"], int(d["outlet"])): name
            for name, d in data.get("cooling_devices", {}).items()}


def iter_log_files(log_dir):
    """Yield log files in chronological order: oldest rotated first, current
    last. RotatingFileHandler names rotated files .log.1 .log.2 ... where
    higher number = older."""
    main = log_dir / "thermal_ctl.log"
    rotated = sorted(
        log_dir.glob("thermal_ctl.log.*"),
        key=lambda p: int(p.suffix.lstrip(".")),
        reverse=True,
    )
    for p in rotated:
        yield p
    if main.exists():
        yield main


def parse_logs(log_dir, since):
    apply_events = []      # (ts, pdu, outlet, action, reason)
    decide_events = []     # (ts, device, action, reason)
    sensor_errors = 0
    failsafe_count = 0

    for f in iter_log_files(log_dir):
        for line in f.read_text(errors="replace").splitlines():
            m = RE_APPLY.match(line)
            if m:
                ts = datetime.fromisoformat(m.group(1))
                if ts >= since:
                    apply_events.append(
                        (ts, m.group(2), int(m.group(3)), m.group(4), m.group(5)))
                continue
            m = RE_DECIDE.match(line)
            if m:
                ts = datetime.fromisoformat(m.group(1))
                if ts >= since:
                    decide_events.append(
                        (ts, m.group(2), m.group(3), m.group(4)))
                continue
            if RE_SENSOR_FAIL.match(line):
                ts = datetime.fromisoformat(line[:19])
                if ts >= since:
                    sensor_errors += 1
                continue
            if RE_FAILSAFE.match(line):
                ts = datetime.fromisoformat(line[:19])
                if ts >= since:
                    failsafe_count += 1

    return apply_events, decide_events, sensor_errors, failsafe_count


def fmt_duration(seconds):
    if seconds >= 3600:
        return f"{seconds / 3600:.1f} h"
    if seconds >= 60:
        return f"{seconds / 60:.0f} min"
    return f"{seconds:.0f} s"


def main():
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=DEFAULT_CONFIG, type=Path)
    ap.add_argument("--log-dir", default=DEFAULT_LOG_DIR, type=Path)
    ap.add_argument("--days", type=int, default=7)
    args = ap.parse_args()

    outlet_map = load_outlet_map(args.config)
    since = datetime.now() - timedelta(days=args.days)

    apply_ev, decide_ev, sensor_errors, failsafe_count = parse_logs(
        args.log_dir, since)

    print(f"## thermal_ctl report — last {args.days} days")

    if not apply_ev and not decide_ev:
        print(f"\nNo log activity since {since:%Y-%m-%d %H:%M}.")
        return

    apply_ev.sort(key=lambda x: x[0])
    decide_ev.sort(key=lambda x: x[0])
    latest_ts = max(apply_ev[-1][0] if apply_ev else since,
                    decide_ev[-1][0] if decide_ev else since)
    print(f"_window: {since:%Y-%m-%d %H:%M} → {latest_ts:%Y-%m-%d %H:%M}_")

    transitions = defaultdict(lambda: {"on": 0, "off": 0})
    soak_engagements = defaultdict(int)
    time_on_sec = defaultdict(float)
    last_on_ts = {}

    for ts, pdu, outlet, action, reason in apply_ev:
        device = outlet_map.get((pdu, outlet)) or f"{pdu}:out{outlet}"
        transitions[device][action] += 1
        if action == "on" and reason.startswith("soak "):
            soak_engagements[device] += 1
        if action == "on":
            last_on_ts[device] = ts
        elif action == "off" and device in last_on_ts:
            time_on_sec[device] += (ts - last_on_ts.pop(device)).total_seconds()

    # Devices still on at end of window: count up to the latest log timestamp.
    for device, ts in last_on_ts.items():
        time_on_sec[device] += (latest_ts - ts).total_seconds()

    min_dwell_skips = defaultdict(int)
    for _, device, action, reason in decide_ev:
        if action == "noop" and reason.startswith("min-dwell"):
            min_dwell_skips[device] += 1

    flagged = []
    if failsafe_count:
        flagged.append(f"failsafe engaged **{failsafe_count}×** — investigate sensor path")
    if sensor_errors:
        flagged.append(f"sensor read failed **{sensor_errors}×**")
    for d, n in min_dwell_skips.items():
        if n > MIN_DWELL_FLAG:
            flagged.append(
                f"`{d}`: min-dwell skipped **{n}×** "
                f"(>20 — hysteresis band may be too tight)")

    devices = sorted(set(transitions) | set(min_dwell_skips) |
                     set(soak_engagements) | set(time_on_sec))
    total_transitions = sum(t["on"] + t["off"] for t in transitions.values())

    if not flagged and total_transitions < 200:
        print("\n**Status: healthy.** No failsafe, no sensor errors, no flags.")
        # Still show the table for context — keeps it 2-3 extra lines.

    print()
    print("| Device | Off→On | On→Off | Time on | Soak engages | Min-dwell skips |")
    print("|---|---:|---:|---:|---:|---:|")
    for d in devices:
        skips = min_dwell_skips[d]
        skips_cell = f"{skips}" + (" ⚠" if skips > MIN_DWELL_FLAG else "")
        print(f"| `{d}` | {transitions[d]['on']} | {transitions[d]['off']} "
              f"| {fmt_duration(time_on_sec[d])} | {soak_engagements[d]} "
              f"| {skips_cell} |")

    print(f"\nFailsafe engagements: **{failsafe_count}** · "
          f"Sensor read errors: **{sensor_errors}**")

    if flagged:
        print("\n**Anomalies:**")
        for f in flagged:
            print(f"- {f}")


if __name__ == "__main__":
    main()

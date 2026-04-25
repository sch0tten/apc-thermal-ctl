"""Orchestrator. One tick = read every sensor, decide per-device, apply
state changes, persist."""
import logging
import time
from itertools import groupby

from .config import Config
from .pdu import ApcPdu, PduError
from .sensors import build_sensor, SensorError
from .state import StateStore
from .strategies import build_strategy


log = logging.getLogger("thermal_ctl")


class Controller:
    def __init__(self, config: Config, *, dry_run=False):
        self.cfg = config
        self.dry_run = dry_run
        self.state_path = config.settings.state_dir / "state.json"
        self.store = StateStore(self.state_path,
                                sample_limit=config.settings.sample_history_limit)

    def _make_pdu(self, name):
        p = self.cfg.pdus[name]
        return ApcPdu(p.host, p.resolved_user, p.resolved_password)

    def _evaluate(self, now):
        """Return list of (pdu_name, outlet, action, reason, strategy, device)
        actions to apply. Updates self.store with samples."""
        actions = []

        for strat in self.cfg.strategies:
            sensor_cfg = self.cfg.sensors[strat.sensor]
            try:
                sensor = build_sensor(sensor_cfg)
                values = sensor.read()
                temp = sensor.aggregate(values, sensor_cfg.aggregate)
                self.store.add_sample(strat.name, now, temp)
                log.info(f"[{strat.name}] sensor={strat.sensor} "
                         f"temp={temp:.1f}C ({sensor_cfg.aggregate} of {len(values)})")
            except SensorError as e:
                log.error(f"[{strat.name}] sensor read failed: {e}")
                actions.extend(self._failsafe(strat, now, str(e)))
                continue

            samples = self.store.strategy(strat.name)["samples"]

            for sd in strat.devices:
                dev = self.cfg.devices[sd.device]
                dstate = self.store.device(strat.name, sd.device)
                try:
                    strategy_obj = build_strategy(sd)
                except Exception as e:
                    log.error(f"  [{sd.device}] bad strategy config: {e}")
                    continue
                decision = strategy_obj.decide(
                    temp=temp, samples=samples,
                    current_state=dstate["state"],
                    last_change_ts=dstate["last_change_ts"],
                    now=now,
                )
                log.info(f"  [{sd.device}/{dev.role}] cur={dstate['state']} "
                         f"-> {decision.action} ({decision.reason})")
                if decision.action != "noop":
                    actions.append((dev.pdu, dev.outlet, decision.action,
                                    decision.reason, strat.name, sd.device))
        return actions

    def _failsafe(self, strat, now, why):
        """If the last good sample is older than the failsafe threshold,
        force every device under this strategy ON."""
        threshold = self.cfg.settings.failsafe_on_sensor_loss_sec
        if threshold <= 0:
            return []
        samples = self.store.strategy(strat.name)["samples"]
        last_ts = samples[-1][0] if samples else 0
        age = now - last_ts if last_ts else float("inf")
        if age <= threshold:
            log.info(f"[{strat.name}] sensor failed but last sample {age:.0f}s "
                     f"old (< {threshold}s) — holding")
            return []
        log.warning(f"[{strat.name}] FAILSAFE engaging: sensor lost for "
                    f"{age:.0f}s (> {threshold}s); reason={why}")
        out = []
        for sd in strat.devices:
            dev = self.cfg.devices[sd.device]
            dstate = self.store.device(strat.name, sd.device)
            if dstate["state"] != "on":
                out.append((dev.pdu, dev.outlet, "on",
                            f"failsafe ({why})", strat.name, sd.device))
        return out

    def _apply(self, actions, now):
        actions.sort(key=lambda a: a[0])
        for pdu_name, group in groupby(actions, key=lambda a: a[0]):
            grouped = list(group)
            if self.dry_run:
                for _, outlet, action, reason, strat, dev in grouped:
                    log.info(f"[dry-run] {pdu_name} outlet {outlet}: {action} ({reason})")
                continue
            try:
                pdu = self._make_pdu(pdu_name)
                with pdu.session() as sess:
                    for _, outlet, action, reason, strat, dev in grouped:
                        cmd = {"on": "olOn", "off": "olOff"}[action]
                        out = sess.run(f"{cmd} {outlet}")
                        if "E000: Success" in out:
                            log.info(f"{pdu_name} outlet {outlet}: {action} "
                                     f"OK ({reason})")
                            self.store.update_device(
                                strat, dev,
                                state=action, last_change_ts=now,
                                last_action_reason=reason,
                            )
                        else:
                            log.error(f"{pdu_name} outlet {outlet} {action} "
                                      f"unexpected: {out!r}")
            except PduError as e:
                log.error(f"{pdu_name}: PDU error: {e}")

    def run_once(self):
        now = time.time()
        actions = self._evaluate(now)
        self._apply(actions, now)
        self.store.save()

    def status(self):
        """Read sensors and print current state without changing the PDU."""
        now = time.time()
        for strat in self.cfg.strategies:
            sensor_cfg = self.cfg.sensors[strat.sensor]
            try:
                sensor = build_sensor(sensor_cfg)
                values = sensor.read()
                temp = sensor.aggregate(values, sensor_cfg.aggregate)
                print(f"[{strat.name}] sensor={strat.sensor} "
                      f"temp={temp:.1f}C ({sensor_cfg.aggregate} of "
                      f"{len(values)} reading(s))")
            except SensorError as e:
                print(f"[{strat.name}] sensor read failed: {e}")
            for sd in strat.devices:
                dev = self.cfg.devices[sd.device]
                dstate = self.store.device(strat.name, sd.device)
                age = (now - dstate["last_change_ts"]) if dstate["last_change_ts"] else None
                age_str = f"{age:.0f}s ago" if age is not None else "never"
                print(f"  device={sd.device:<20} pdu={dev.pdu} "
                      f"outlet={dev.outlet} role={dev.role:<8} "
                      f"state={dstate['state']!s:<5} last_change={age_str} "
                      f"reason={dstate.get('last_action_reason', '')!r}")

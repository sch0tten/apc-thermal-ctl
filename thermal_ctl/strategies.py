"""Per-cooling-device strategies. Each .decide() returns a Decision indicating
whether to engage, disengage, or hold the device.

Strategies are stateless objects; all dynamic state (last action, last change
timestamp, recent samples) is supplied as arguments.
"""
from dataclasses import dataclass


@dataclass
class Decision:
    action: str   # "on" | "off" | "noop"
    reason: str


@dataclass
class Hysteresis:
    """Classic on/off thresholds with two production-friendly extensions:

    1. ``min_dwell_sec`` — relay-protection. After a transition we won't issue
       another within this window. Set high enough that thermal mass damps
       any oscillation around the deadband.
    2. ``soak_window_sec`` / ``soak_temp`` — *thermal soak* guard. If the
       rolling mean over the soak window stays at or above ``soak_temp`` even
       though the instantaneous temp is in the deadband, force-engage. This
       catches sustained workloads that hover just below ``on_at`` for long
       runs (typical of LLM training plateaus) — exactly the regime that
       underspec'd cooling lets soak. ``soak_release_temp`` lets the override
       latch off only once the rolling mean drops well clear.
    """
    on_at: float
    off_at: float
    min_dwell_sec: int = 60
    soak_window_sec: int = 0      # 0 disables soak guard
    soak_temp: float = 0.0
    soak_release_temp: float = 0.0
    soak_min_samples: int = 3     # require this many samples in the window
                                  # before soak logic engages — avoids false
                                  # positives on first ticks after restart

    def decide(self, *, temp, samples, current_state, last_change_ts, now):
        # Min-dwell: refuse to flip back too quickly.
        if last_change_ts and (now - last_change_ts) < self.min_dwell_sec:
            return Decision("noop",
                            f"min-dwell {now - last_change_ts:.0f}s < {self.min_dwell_sec}s")

        # Soak guard.
        if self.soak_window_sec > 0 and self.soak_temp > 0:
            window = [t for ts, t in samples if (now - ts) <= self.soak_window_sec]
            if len(window) >= self.soak_min_samples:
                window_mean = sum(window) / len(window)
                # Engage if soaking and we're not already on.
                if window_mean >= self.soak_temp and current_state != "on":
                    return Decision(
                        "on",
                        f"soak {window_mean:.1f}>={self.soak_temp} over {len(window)} samples")
                # Once engaged via soak, only release when both instantaneous
                # and window-mean clear the release threshold (and instantaneous
                # is below standard off_at — belt and braces).
                if (current_state == "on"
                        and window_mean < self.soak_release_temp
                        and temp <= self.off_at):
                    return Decision(
                        "off",
                        f"soak release: mean {window_mean:.1f}<{self.soak_release_temp}, "
                        f"temp {temp:.1f}<={self.off_at}")

        # Standard hysteresis.
        if temp >= self.on_at and current_state != "on":
            return Decision("on", f"temp {temp:.1f}>={self.on_at}")
        if temp <= self.off_at and current_state == "on":
            return Decision("off", f"temp {temp:.1f}<={self.off_at}")
        return Decision("noop", f"temp {temp:.1f} in deadband or already at target")


STRATEGY_FACTORIES = {
    "hysteresis": lambda p: Hysteresis(
        on_at=float(p["on_at"]),
        off_at=float(p["off_at"]),
        min_dwell_sec=int(p.get("min_dwell_sec", 60)),
        soak_window_sec=int(p.get("soak_window_sec", 0)),
        soak_temp=float(p.get("soak_temp", 0)),
        soak_release_temp=float(p.get("soak_release_temp", 0)),
        soak_min_samples=int(p.get("soak_min_samples", 3)),
    ),
}


def build_strategy(device_strategy_cfg):
    factory = STRATEGY_FACTORIES.get(device_strategy_cfg.type)
    if not factory:
        raise ValueError(f"unknown strategy type: {device_strategy_cfg.type!r}; "
                         f"available: {sorted(STRATEGY_FACTORIES)}")
    return factory(device_strategy_cfg.params)

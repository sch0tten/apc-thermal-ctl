"""JSON state file. One file holds all strategies' state plus the rolling
sample window per strategy.
"""
import json
from pathlib import Path


class StateStore:
    def __init__(self, path, *, sample_limit=1024):
        self.path = Path(path)
        self.sample_limit = sample_limit
        self.data = {"strategies": {}}
        if self.path.exists():
            try:
                d = json.loads(self.path.read_text())
                if isinstance(d, dict):
                    self.data = d
                    self.data.setdefault("strategies", {})
            except (json.JSONDecodeError, OSError):
                pass

    def strategy(self, name):
        return self.data["strategies"].setdefault(name, {
            "samples": [],   # list of [ts, temp]
            "devices": {},
        })

    def device(self, strategy, name):
        s = self.strategy(strategy)
        return s["devices"].setdefault(name, {
            "state": None,         # 'on' | 'off' | None (unknown)
            "last_change_ts": 0,
            "last_action_reason": "",
        })

    def add_sample(self, strategy, ts, temp):
        s = self.strategy(strategy)
        s["samples"].append([float(ts), float(temp)])
        if len(s["samples"]) > self.sample_limit:
            s["samples"] = s["samples"][-self.sample_limit:]

    def update_device(self, strategy, name, **kwargs):
        d = self.device(strategy, name)
        d.update(kwargs)

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(self.data, indent=2))
        tmp.replace(self.path)

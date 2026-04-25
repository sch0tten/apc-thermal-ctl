"""TOML config loader. Stdlib tomllib (Python 3.11+) — no PyYAML dep."""
import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class PduConfig:
    name: str
    host: str
    user: str = ""
    user_env: str = ""
    password_env: str = ""
    # populated after env load:
    resolved_user: str = ""
    resolved_password: str = ""


@dataclass
class SensorConfig:
    name: str
    type: str
    aggregate: str = "max"
    params: dict = field(default_factory=dict)


@dataclass
class CoolingDeviceConfig:
    name: str
    pdu: str
    outlet: int
    role: str = "fan"   # informational: fan | pump | booster | other


@dataclass
class StrategyDeviceConfig:
    device: str
    type: str = "hysteresis"
    params: dict = field(default_factory=dict)


@dataclass
class StrategyConfig:
    name: str
    sensor: str
    devices: list[StrategyDeviceConfig]


@dataclass
class Settings:
    state_dir: Path
    log_dir: Path
    failsafe_on_sensor_loss_sec: int = 0
    sample_history_limit: int = 1024


@dataclass
class Config:
    pdus: dict
    sensors: dict
    devices: dict
    strategies: list
    settings: Settings


def _resolve_path(p, base):
    p = Path(p)
    return p if p.is_absolute() else (base / p).resolve()


def load(config_path, dotenv=None):
    """Parse TOML at *config_path* and resolve env-var references using
    *dotenv* (a dict) and ``os.environ``."""
    path = Path(config_path).resolve()
    data = tomllib.loads(path.read_text())
    here = path.parent
    dotenv = dotenv or {}

    def env_lookup(name, *, required=True, hint=""):
        v = dotenv.get(name) or os.environ.get(name)
        if not v and required:
            raise RuntimeError(f"env var {name!r} not set ({hint})")
        return v or ""

    # PDUs
    pdus = {}
    for name, p in data.get("pdus", {}).items():
        pc = PduConfig(
            name=name,
            host=p["host"],
            user=p.get("user", ""),
            user_env=p.get("user_env", ""),
            password_env=p.get("password_env", ""),
        )
        pc.resolved_user = pc.user or env_lookup(
            pc.user_env or "APC_SSH_USER", hint=f"pdu {name}")
        pc.resolved_password = env_lookup(
            pc.password_env or "APC_SSH_PASS", hint=f"pdu {name}")
        pdus[name] = pc

    # Sensors
    sensors = {}
    for name, s in data.get("sensors", {}).items():
        sensors[name] = SensorConfig(
            name=name,
            type=s["type"],
            aggregate=s.get("aggregate", "max"),
            params={k: v for k, v in s.items() if k not in ("type", "aggregate")},
        )

    # Cooling devices
    devices = {}
    for name, d in data.get("cooling_devices", {}).items():
        devices[name] = CoolingDeviceConfig(
            name=name,
            pdu=d["pdu"],
            outlet=int(d["outlet"]),
            role=d.get("role", "fan"),
        )

    # Strategies
    strategies = []
    for s in data.get("strategies", []):
        sd_list = []
        for d in s.get("devices", []):
            sd_list.append(StrategyDeviceConfig(
                device=d["device"],
                type=d.get("type", "hysteresis"),
                params={k: v for k, v in d.items() if k not in ("device", "type")},
            ))
        strategies.append(StrategyConfig(
            name=s["name"], sensor=s["sensor"], devices=sd_list))

    # Settings
    st = data.get("settings", {})
    state_dir = _resolve_path(st.get("state_dir", ".state"), here)
    log_dir = _resolve_path(st.get("log_dir", "logs"), here)
    settings = Settings(
        state_dir=state_dir,
        log_dir=log_dir,
        failsafe_on_sensor_loss_sec=int(st.get("failsafe_on_sensor_loss_sec", 0)),
        sample_history_limit=int(st.get("sample_history_limit", 1024)),
    )

    # Cross-reference validation.
    for s in strategies:
        if s.sensor not in sensors:
            raise ValueError(f"strategy {s.name!r}: unknown sensor {s.sensor!r}")
        for d in s.devices:
            if d.device not in devices:
                raise ValueError(f"strategy {s.name!r}: unknown device {d.device!r}")
            if devices[d.device].pdu not in pdus:
                raise ValueError(f"device {d.device!r}: unknown pdu "
                                 f"{devices[d.device].pdu!r}")

    return Config(pdus=pdus, sensors=sensors, devices=devices,
                  strategies=strategies, settings=settings)


def load_dotenv(path):
    env = {}
    p = Path(path)
    if not p.exists():
        return env
    for line in p.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        env[k.strip()] = v.strip()
    return env

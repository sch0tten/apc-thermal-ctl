"""Thermal sensors. Each sensor returns one or more readings (e.g. one per
GPU); the controller aggregates with the configured mode (max/mean/min).
"""
import shutil
import subprocess
from abc import ABC, abstractmethod


class SensorError(RuntimeError):
    pass


class Sensor(ABC):
    @abstractmethod
    def read(self) -> list[float]:
        """Return one or more numeric readings."""

    @staticmethod
    def aggregate(values, mode):
        if not values:
            raise SensorError("no values to aggregate")
        if mode == "max":
            return max(values)
        if mode == "min":
            return min(values)
        if mode == "mean":
            return sum(values) / len(values)
        raise ValueError(f"unknown aggregate mode: {mode}")


class NvidiaSmiSensor(Sensor):
    """nvidia-smi --query-gpu=<query>. Default 'temperature.gpu' (GPU die temp,
    °C). Other useful queries: 'temperature.memory' (HBM/VRAM)."""

    def __init__(self, query="temperature.gpu", timeout=10):
        if not shutil.which("nvidia-smi"):
            raise SensorError("nvidia-smi not found in PATH")
        self.query = query
        self.timeout = timeout

    def read(self):
        try:
            out = subprocess.check_output(
                ["nvidia-smi", f"--query-gpu={self.query}",
                 "--format=csv,noheader,nounits"],
                text=True, timeout=self.timeout,
                stderr=subprocess.STDOUT,
            )
        except subprocess.CalledProcessError as e:
            raise SensorError(f"nvidia-smi failed: {e.output.strip()}") from e
        except subprocess.TimeoutExpired as e:
            raise SensorError(f"nvidia-smi timed out after {self.timeout}s") from e

        values = []
        for line in out.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                values.append(float(line))
            except ValueError:
                raise SensorError(f"nvidia-smi returned non-numeric: {line!r}")
        if not values:
            raise SensorError("nvidia-smi returned no readings")
        return values


SENSOR_FACTORIES = {
    "nvidia-smi": lambda p: NvidiaSmiSensor(
        query=p.get("query", "temperature.gpu"),
    ),
}


def build_sensor(sensor_cfg):
    factory = SENSOR_FACTORIES.get(sensor_cfg.type)
    if not factory:
        raise ValueError(f"unknown sensor type: {sensor_cfg.type!r}; "
                         f"available: {sorted(SENSOR_FACTORIES)}")
    return factory(sensor_cfg.params)

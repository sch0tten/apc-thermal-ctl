"""thermal_ctl — rack-level thermal control over APC switched PDUs.

Designed for ML/MLOps workloads where sustained training runs cause thermal
soaking. Reads sensors (e.g. nvidia-smi), evaluates per-device strategies
(hysteresis, soak detection), and engages cooling devices (fans, pumps,
boosters) by toggling APC outlets via SSH.
"""
__version__ = "0.1.0"

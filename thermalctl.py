#!/usr/bin/env python3
"""Launcher for thermal_ctl with venv auto-reexec.

Usage:
    ./thermalctl.py run    -c configs/ai02.toml
    ./thermalctl.py dryrun -c configs/ai02.toml
    ./thermalctl.py status -c configs/ai02.toml
"""
import os
import sys
from pathlib import Path

_here = Path(__file__).resolve().parent
_venv = _here / ".venv"
_venv_py = _venv / "bin" / "python"
if _venv_py.exists() and Path(sys.prefix).resolve() != _venv.resolve():
    os.execv(str(_venv_py), [str(_venv_py), __file__, *sys.argv[1:]])

sys.path.insert(0, str(_here))
from thermal_ctl.cli import main
sys.exit(main())

"""CLI: thermal_ctl run|status|dryrun -c <config.toml>"""
import argparse
import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

from . import __version__, config as cfgmod
from .controller import Controller


def _setup_logging(log_dir, verbose):
    log_dir = Path(log_dir)
    log_dir.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter(
        "%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S")
    root = logging.getLogger("thermal_ctl")
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    root.handlers.clear()

    fh = RotatingFileHandler(log_dir / "thermal_ctl.log",
                             maxBytes=1_000_000, backupCount=5)
    fh.setFormatter(fmt)
    root.addHandler(fh)

    sh = logging.StreamHandler(sys.stderr)
    sh.setFormatter(fmt)
    root.addHandler(sh)


def main(argv=None):
    ap = argparse.ArgumentParser(
        prog="thermal_ctl",
        description="Rack-level thermal control over APC switched PDUs.")
    ap.add_argument("--version", action="version", version=__version__)
    ap.add_argument("-c", "--config", required=True,
                    help="path to TOML config")
    ap.add_argument("--dotenv", default=None,
                    help="path to .env file (default: ./.env next to config)")
    ap.add_argument("-v", "--verbose", action="store_true")

    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run", help="evaluate strategies and apply outlet changes")
    sub.add_parser("dryrun",
                   help="evaluate strategies but never touch the PDU")
    sub.add_parser("status",
                   help="print sensor readings and last known device state")

    args = ap.parse_args(argv)

    config_path = Path(args.config).resolve()
    dotenv_path = Path(args.dotenv).resolve() if args.dotenv \
        else config_path.parent.parent / ".env"
    dotenv = cfgmod.load_dotenv(dotenv_path)

    try:
        cfg = cfgmod.load(config_path, dotenv=dotenv)
    except Exception as e:
        print(f"[!] config error: {e}", file=sys.stderr)
        return 2

    _setup_logging(cfg.settings.log_dir, args.verbose)

    if args.cmd == "status":
        Controller(cfg).status()
        return 0

    ctrl = Controller(cfg, dry_run=(args.cmd == "dryrun"))
    try:
        ctrl.run_once()
    except Exception as e:
        logging.getLogger("thermal_ctl").exception(f"run failed: {e}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""restore-drill backup --dsn DSN --dir DIR   |   restore-drill drill --dir DIR [--checks FILE] [--metrics FILE]"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import shutil
import sys
from pathlib import Path

from restore_drill.drill import Report, backup, drill, write_metrics

UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}


def duration(value: str) -> float:
    """'90s', '15m', '26h', '7d' -> seconds."""
    if len(value) < 2 or value[-1] not in UNITS:
        raise argparse.ArgumentTypeError(f"{value!r}: use a number and s, m, h or d, e.g. 26h")
    return float(value[:-1]) * UNITS[value[-1]]


def pg_bin(value: str | None) -> Path:
    found = value or os.environ.get("RESTORE_DRILL_PG_BIN") or shutil.which("initdb")
    if not found:
        raise SystemExit("restore-drill: no Postgres binaries: pass --pg-bin or set RESTORE_DRILL_PG_BIN")
    path = Path(found)
    return path.parent if path.name == "initdb" else path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="restore-drill")
    parser.add_argument("--pg-bin", help="directory with initdb, pg_ctl, pg_dump, pg_restore")
    sub = parser.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("backup", help="pg_dump plus a manifest of exact row counts from the same snapshot")
    b.add_argument("--dsn", required=True, help="libpq connection string; prefer ~/.pgpass for the password")
    b.add_argument("--dir", required=True, type=Path)
    d = sub.add_parser("drill", help="restore the newest backup into a throwaway server and check it")
    d.add_argument("--dir", required=True, type=Path)
    d.add_argument("--checks", type=Path, help="file of SQL queries, one per line, each must return true")
    d.add_argument("--heartbeat", default="select max(ts) from drill_heartbeat", help="SQL for the newest timestamp")
    d.add_argument("--max-data-age", type=duration, default=duration("26h"))
    d.add_argument("--max-restore-time", type=duration, default=duration("15m"))
    d.add_argument("--metrics", type=Path, help="write Prometheus textfile metrics here")
    args = parser.parse_args(argv)
    bin_dir = pg_bin(args.pg_bin)

    if args.cmd == "backup":
        print(backup(args.dsn, args.dir, bin_dir))
        return 0

    checks = []
    if args.checks:
        lines = (line.strip() for line in args.checks.read_text().splitlines())
        checks = [line for line in lines if line and not line.startswith("--")]
    try:
        report = drill(args.dir, bin_dir, checks, args.heartbeat, args.max_data_age, args.max_restore_time)
    except Exception as e:  # a crash is a failed drill: page now, not 26 h later when no metrics arrived
        report = Report(failures=[f"drill crashed: {type(e).__name__}: {e}"])
    if args.metrics:
        write_metrics(report, args.metrics)
    print(json.dumps(dataclasses.asdict(report), indent=2))
    return 0 if report.ok else 1


if __name__ == "__main__":
    sys.exit(main())

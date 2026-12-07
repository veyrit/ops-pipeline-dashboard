"""Local command line for the operations pipeline."""

import argparse
import csv
import json
import sqlite3
from pathlib import Path

from . import core, dashboard


def main(argv=None):
    parser = argparse.ArgumentParser(prog="ops-pipeline")
    commands = parser.add_subparsers(dest="command", required=True)
    ingest = commands.add_parser("ingest", help="ingest orders, prices, and optional inventory and returns atomically")
    ingest.add_argument("--db", type=Path, required=True)
    ingest.add_argument("--orders", type=Path, required=True)
    ingest.add_argument("--prices", type=Path, required=True)
    ingest.add_argument("--inventory", type=Path, help="optional dated inventory CSV")
    ingest.add_argument("--returns", type=Path, help="optional returns CSV")
    query = commands.add_parser("report", help="print the read-only reconciliation as JSON")
    query.add_argument("--db", type=Path, required=True)
    dashboard.register(commands)
    args = parser.parse_args(argv)
    try:
        if args.command == "ingest":
            result = core.ingest(args.db, args.orders, args.prices, args.inventory, args.returns)
        elif args.command == "report":
            result = core.report(args.db)
        else:
            args.handler(args)
            return 0
        print(json.dumps(result, sort_keys=True, separators=(",", ":"), allow_nan=False))
    except (ValueError, OSError, sqlite3.Error, csv.Error, RecursionError) as exc:
        parser.exit(2, f"ops-pipeline: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

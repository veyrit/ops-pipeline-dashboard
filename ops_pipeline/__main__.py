"""Local command line for the operations pipeline."""

import argparse
import json
from pathlib import Path

from . import core, dashboard, runner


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
    batch = commands.add_parser("run-batch", help="verify the local manifest and ingest all four feeds")
    scheduled = commands.add_parser("schedule", help="run a bounded sequence of foreground batch attempts")
    for command in (batch, scheduled):
        command.add_argument("--db", type=Path, required=True)
        command.add_argument("--batch-dir", type=Path, required=True)
    scheduled.add_argument("--ticks", type=int, required=True)
    scheduled.add_argument("--interval-seconds", type=int, required=True)
    receipt = commands.add_parser("receipt", help="look up a committed batch by its manifest ID")
    receipt.add_argument("--db", type=Path, required=True)
    receipt.add_argument("--batch-id", required=True)
    dashboard.register(commands)
    args = parser.parse_args(argv)
    try:
        if args.command == "ingest":
            result = core.ingest(args.db, args.orders, args.prices, args.inventory, args.returns)
        elif args.command == "report":
            result = core.report(args.db)
        elif args.command == "run-batch":
            result = runner.run_batch(args.db, args.batch_dir)
        elif args.command == "receipt":
            result = core.batch_receipt(args.db, args.batch_id)
        elif args.command == "schedule":
            return runner.schedule(args.db, args.batch_dir, args.ticks, args.interval_seconds)
        else:
            args.handler(args)
            return 0
        print(json.dumps(result, sort_keys=True, separators=(",", ":"), allow_nan=False))
    except runner.OPERATION_ERRORS as exc:
        parser.exit(2, f"ops-pipeline: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Synthetic benchmark feeds and a closed-form reference for their reconciliation."""

from __future__ import annotations

import csv
import errno
import hashlib
import json
from pathlib import Path
import tempfile


FILES = {"orders": "orders.csv", "prices": "prices.json",
         "inventory": "inventory.csv", "returns": "returns.csv"}
MAX_BLOCKS = 1000
MAX_FEED_BYTES = 4 * 1024 * 1024


def _check_blocks(blocks):
    if type(blocks) is not int or not 1 <= blocks <= MAX_BLOCKS:
        raise ValueError("blocks must be an integer from 1 to 1000")


def _json_bytes(value):
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode("ascii")


def _emit(directory, blocks):
    prices = []
    with ((directory / FILES["orders"]).open("w", encoding="ascii", newline="") as order_stream,
          (directory / FILES["inventory"]).open("w", encoding="ascii", newline="") as inventory_stream,
          (directory / FILES["returns"]).open("w", encoding="ascii", newline="") as return_stream):
        orders = csv.writer(order_stream, lineterminator="\n")
        inventory = csv.writer(inventory_stream, lineterminator="\n")
        returns = csv.writer(return_stream, lineterminator="\n")
        orders.writerow(("order_id", "sku", "quantity", "unit_cents"))
        inventory.writerow(("sku", "as_of", "on_hand", "reorder_point"))
        returns.writerow(("return_id", "order_id", "quantity"))
        for index in range(blocks):
            block = f"{index:03d}"
            is_exception = index % 10 == 0
            a, b, c, d = (letter + block for letter in "ABCD")
            for slot in range(98):
                orders.writerow((f"O{block}-{slot:02d}", a, 1 + slot % 3, 100 + index))
            orders.writerow((f"O{block}-98", b, 2, 200 + index + int(is_exception)))
            orders.writerow((f"O{block}-99", c, 1, 300 + index))
            prices.append({"sku": a, "unit_cents": 100 + index})
            prices.append({"sku": b, "unit_cents": 200 + index})
            inventory.writerow((a, "2026-12-01", 9, 2))
            inventory.writerow((a, "2026-12-02", 0 if is_exception else 8, 2))
            inventory.writerow((b, "2026-12-02", 2 if is_exception else 5, 3))
            if not is_exception:
                prices.append({"sku": c, "unit_cents": 300 + index})
                inventory.writerow((c, "2026-12-02", 3, 3))
            inventory.writerow((d, "2026-12-02", 4, 4))
            returns.writerow((f"R{block}-0", f"O{block}-00", 1))
            returns.writerow((f"R{block}-1", f"O{block}-98", 1))
            returns.writerow((f"R{block}-2", f"O{block}-98", 1))
            if is_exception:
                returns.writerow((f"R{block}-3", f"O{block}-99", 2))
                returns.writerow((f"R{block}-4", f"X{block}", 1))
    (directory / FILES["prices"]).write_bytes(_json_bytes(prices))
    hashes = {}
    for role, name in FILES.items():
        data = (directory / name).read_bytes()
        if len(data) > MAX_FEED_BYTES:
            raise ValueError(f"generated feed exceeds the batch limit: {name}")
        hashes[role] = hashlib.sha256(data).hexdigest()
    manifest = {"version": 1, "batch_id": f"bench-{blocks:04d}", "sha256": hashes}
    (directory / "manifest.json").write_bytes(_json_bytes(manifest))


def write_workload(directory: Path, blocks: int) -> None:
    """Publish one complete batch. An identical rerun preserves the existing files."""
    _check_blocks(blocks)
    directory = Path(directory)
    if directory.is_symlink():
        raise ValueError("choose a real directory for the benchmark feeds")
    directory.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=directory.parent) as work:
        stage = Path(work) / "batch"
        stage.mkdir(mode=0o700)
        _emit(stage, blocks)
        try:
            stage.rename(directory)
        except OSError as exc:
            if exc.errno not in (errno.ENOTEMPTY, errno.EEXIST):
                raise
            if {p.name for p in directory.iterdir()} != {p.name for p in stage.iterdir()}:
                raise ValueError("benchmark directory already contains other files") from exc
            for new in stage.iterdir():
                old = directory / new.name
                if (old.is_symlink() or not old.is_file() or old.stat().st_size != new.stat().st_size
                        or old.read_bytes() != new.read_bytes()):
                    raise ValueError("existing benchmark batch differs") from exc


def expected_counts(blocks: int) -> dict:
    """Count all accepted source facts, including historical snapshots and return events."""
    _check_blocks(blocks)
    exceptional = (blocks + 9) // 10
    return {"orders": 100 * blocks, "prices": 3 * blocks - exceptional,
            "inventory_snapshots": 5 * blocks - exceptional, "returns": 3 * blocks + 2 * exceptional}


def expected_report(blocks: int) -> dict:
    """Derive every expected KPI and ordered alert directly from the workload specification."""
    _check_blocks(blocks)
    special_blocks = range(0, blocks, 10)
    exceptional = len(special_blocks)
    index_sum = blocks * (blocks - 1) // 2
    prices = []
    stock = []
    returns = []
    for index in special_blocks:
        block = f"{index:03d}"
        prices.extend([
            {"order_id": f"O{block}-98", "code": "PRICE_MISMATCH",
             "observed_cents": 201 + index, "expected_cents": 200 + index},
            {"order_id": f"O{block}-99", "code": "MISSING_PRICE",
             "observed_cents": 300 + index, "expected_cents": None},
        ])
        stock.extend([
            {"sku": f"A{block}", "as_of": "2026-12-02", "code": "OUT_OF_STOCK",
             "on_hand": 0, "reorder_point": 2},
            {"sku": f"B{block}", "as_of": "2026-12-02", "code": "LOW_STOCK",
             "on_hand": 2, "reorder_point": 3},
            {"sku": f"C{block}", "as_of": None, "code": "MISSING_INVENTORY",
             "on_hand": None, "reorder_point": None},
        ])
        returns.extend([
            {"order_id": f"O{block}-99", "code": "RETURN_EXCEEDS_ORDER",
             "returned_units": 2, "ordered_units": 1},
            {"order_id": f"X{block}", "code": "RETURN_ORDER_MISSING",
             "returned_units": 1, "ordered_units": None},
        ])
    # The first 98 quantities sum to 195. The final two orders add 2 and 1.
    # Two returned units use the observed B price, including the one-cent discrepancy.
    return {
        "kpis": {"orders": 100 * blocks, "units": 198 * blocks,
                 "gross_cents": 20_200 * blocks + 198 * index_sum + 2 * exceptional,
                 "anomalies": 2 * exceptional},
        "alerts": prices,
        "inventory": {
            "kpis": {"tracked_skus": 4 * blocks - exceptional, "on_hand_units": 20 * blocks - 14 * exceptional,
                     "exceptions": 3 * exceptional},
            "alerts": sorted(stock, key=lambda row: row["sku"]),
        },
        "returns": {
            "kpis": {"recognized_return_units": 3 * blocks,
                     "recognized_return_cents": 500 * blocks + 3 * index_sum + 2 * exceptional,
                     "net_units": 195 * blocks, "net_cents": 19_700 * blocks + 195 * index_sum,
                     "exception_orders": 2 * exceptional},
            "alerts": sorted(returns, key=lambda row: row["order_id"]),
        },
    }

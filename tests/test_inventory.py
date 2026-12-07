"""Prove inventory reconciliation and immutable snapshot history across schema versions."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import csv
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from ops_pipeline import core


ROOT = Path(__file__).resolve().parents[1]
HEADER = ("sku", "as_of", "on_hand", "reorder_point")
DAY = "2026-12-02"
EXPECTED_ALERTS = [
    {"sku": "SKU-A", "as_of": DAY, "code": "OUT_OF_STOCK", "on_hand": 0, "reorder_point": 2},
    {"sku": "SKU-B", "as_of": DAY, "code": "LOW_STOCK", "on_hand": 2, "reorder_point": 3},
    {"sku": "SKU-C", "as_of": None, "code": "MISSING_INVENTORY", "on_hand": None, "reorder_point": None},
]
EXPECTED = {"kpis": {"tracked_skus": 3, "on_hand_units": 5, "exceptions": 3},
            "alerts": EXPECTED_ALERTS}

# Frozen Step 1 DDL from the Step 1 checkpoint. Build a real
# v1 file independently of the current writer so both sides cannot drift together.
LEGACY_SCHEMA = """CREATE TABLE prices (
        sku TEXT PRIMARY KEY, unit_cents INTEGER NOT NULL CHECK(unit_cents >= 0)
    ) STRICT, WITHOUT ROWID;
CREATE TABLE orders (
        order_id TEXT PRIMARY KEY, sku TEXT NOT NULL,
        quantity INTEGER NOT NULL CHECK(quantity > 0),
        unit_cents INTEGER NOT NULL CHECK(unit_cents >= 0)
    ) STRICT, WITHOUT ROWID;
PRAGMA application_id = 0x4F505331;
PRAGMA user_version = 1;
"""


class InventoryTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        self.db = self.work / "warehouse.sqlite3"
        self.orders = self.work / "orders.csv"
        self.prices = self.work / "prices.json"
        self.inventory = self.work / "inventory.csv"
        for target in (self.orders, self.prices, self.inventory):
            target.write_bytes((ROOT / "fixtures" / target.name).read_bytes())

    def feed(self, rows, fields=HEADER):
        with self.inventory.open("w", encoding="utf-8", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(fields)
            writer.writerows(rows)

    def ingest(self):
        return core.ingest(self.db, self.orders, self.prices, self.inventory)

    def stock(self):
        return core.report(self.db)["inventory"]

    def legacy(self):
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.executescript(LEGACY_SCHEMA)
            conn.execute("INSERT INTO orders VALUES ('L0','LEGACY',1,200)")
            conn.execute("INSERT INTO prices VALUES ('LEGACY',200)")

    def state(self):
        with closing(sqlite3.connect(self.db.as_uri() + "?mode=ro", uri=True)) as conn:
            return conn.execute("PRAGMA user_version").fetchone()[0], list(conn.iterdump())

    def cli(self, action):
        args = [sys.executable, "-B", "-m", "ops_pipeline", action, "--db", str(self.db)]
        if action == "ingest":
            args.extend(["--orders", str(self.orders), "--prices", str(self.prices),
                         "--inventory", str(self.inventory)])
        result = subprocess.run(args, cwd=ROOT, capture_output=True, timeout=20, check=True,
                                env={**os.environ, "PYTHONPATH": ""})
        return json.loads(result.stdout)

    def test_cli_receipt_and_latest_stock_oracle(self):
        for _ in range(2):
            self.assertEqual(self.cli("ingest"), {"orders": 3, "prices": 2, "inventory_snapshots": 4})
            self.assertEqual(self.cli("report")["inventory"], EXPECTED, "INVENTORY_ORACLE")
        self.assertEqual(self.state()[0], 2)

    def test_out_of_order_snapshots_across_batches(self):
        self.ingest()
        self.feed([("SKU-A", "2026-11-30", 100, 10), ("SKU-A", DAY, 0, 2)])
        self.assertEqual(self.ingest()["inventory_snapshots"], 5)
        self.assertEqual(self.stock(), EXPECTED, "LATEST_DATE")
        self.feed([("SKU-A", "2026-12-03", 10, 2)])
        self.ingest()
        expected = {"kpis": {"tracked_skus": 3, "on_hand_units": 15, "exceptions": 2},
                    "alerts": EXPECTED_ALERTS[1:]}
        self.assertEqual(self.stock(), expected, "LATEST_DATE")

    def test_threshold_equality_and_zero_precedence(self):
        self.feed([("SKU-A", DAY, 0, 0), ("SKU-B", DAY, 1, 1), ("SKU-C", DAY, 9, 10)])
        self.ingest()
        self.assertEqual([(a["sku"], a["code"]) for a in self.stock()["alerts"]],
                         [("SKU-A", "OUT_OF_STOCK"), ("SKU-C", "LOW_STOCK")], "STOCK_BOUNDARY")

    def test_missing_stock_is_unknown(self):
        self.feed([])
        self.ingest()
        stock = self.stock()
        self.assertEqual(stock["kpis"], {"tracked_skus": 0, "on_hand_units": 0, "exceptions": 3})
        self.assertEqual(stock["alerts"], [{**EXPECTED_ALERTS[2], "sku": f"SKU-{s}"} for s in "ABC"],
                         "MISSING_EVIDENCE")

    def test_stock_sum_is_exact_beyond_sqlite_integer(self):
        max_int = 9_223_372_036_854_775_807
        self.feed([("SKU-A", DAY, max_int, 1), ("SKU-B", DAY, max_int, 1)])
        self.ingest()
        self.assertEqual(self.stock()["kpis"]["on_hand_units"], 18_446_744_073_709_551_614, "STOCK_TOTAL")

    def test_migration_from_real_v1(self):
        self.legacy()
        before = core.report(self.db)
        self.assertNotIn("inventory", before)
        self.assertEqual(before["kpis"], {"orders": 1, "units": 1, "gross_cents": 200, "anomalies": 0})
        self.assertEqual(self.state()[0], 1)
        result = self.ingest()
        self.assertEqual(result, {"orders": 4, "prices": 3, "inventory_snapshots": 4})
        self.assertEqual(self.state()[0], 2)
        self.assertEqual(core.report(self.db)["kpis"]["gross_cents"], 4400)
        self.assertEqual(core.ingest(self.db, self.orders, self.prices), {"orders": 4, "prices": 3})
        self.assertEqual(self.state()[0], 2)

    def test_failed_migration_rolls_back_ddl_and_facts(self):
        self.legacy()
        original = self.state()
        self.orders.write_text("order_id,sku,quantity,unit_cents\nA0,X,1,5\nL0,LEGACY,2,200\n")
        with self.assertRaises(core.InputError):
            self.ingest()
        self.assertEqual(self.state(), original, "V1_MIGRATION_ATOMIC")
        self.assertNotIn("inventory", core.report(self.db))

    def test_conflicting_existing_inventory_rolls_back_all_feeds(self):
        self.ingest()
        original = self.state()
        self.orders.write_text("order_id,sku,quantity,unit_cents\nN1,SKU-Z,3,39\n")
        self.prices.write_text('[{"sku":"SKU-Z","unit_cents":39}]')
        self.feed([("SKU-Z", DAY, 7, 3), ("SKU-A", DAY, 1, 2)])
        with self.assertRaises(core.InputError, msg="IMMUTABLE_SNAPSHOT"):
            self.ingest()
        self.assertEqual(self.state(), original, "ATOMIC_THREE_FEEDS")

    def test_duplicate_snapshot_in_batch(self):
        row = ("SKU-B", DAY, 4, 2)
        self.feed([row, row])
        self.assertEqual(self.ingest()["inventory_snapshots"], 1)
        before = self.state()
        self.feed([("SKU-A", DAY, 7, 1), ("SKU-A", DAY, 7, 2)])
        with self.assertRaises(core.InputError, msg="DUPLICATE_SNAPSHOT"):
            self.ingest()
        self.assertEqual(self.state(), before)

    def test_inventory_aliases_preserve_bytes(self):
        self.ingest()
        original = self.state()
        for suffix in ("-journal", "-wal", "-shm"):
            with self.subTest(suffix=suffix):
                sidecar = Path(str(self.db) + suffix)
                sidecar.hardlink_to(self.inventory)
                expected = self.inventory.read_bytes()
                try:
                    with self.assertRaises(core.InputError):
                        self.ingest()
                    self.assertEqual(sidecar.read_bytes(), expected)
                    self.assertEqual(self.inventory.read_bytes(), expected)
                finally:
                    sidecar.unlink()
        self.assertEqual(self.state(), original)
        with self.assertRaises(core.InputError):
            core.ingest(self.inventory, self.orders, self.prices, self.inventory)
        self.assertEqual(self.inventory.read_bytes(), expected)

    def test_bad_inventory_does_not_create_a_warehouse(self):
        for date in ("", "2026-02-29", "2026-2-02", "20261202", "2026-12-02T00:00:00"):
            with self.subTest(date=date):
                self.feed([("SKU", date, 5, 1)])
                with self.assertRaises(core.InputError):
                    self.ingest()
                self.assertFalse(self.db.exists())
        for qty, level in (("", 0), (1, "-1"), ("1.0", 0), (0, "00"), (1, 2**63)):
            with self.subTest(qty=qty, level=level):
                self.feed([("SKU", DAY, qty, level)])
                with self.assertRaises(core.InputError):
                    self.ingest()
                self.assertFalse(self.db.exists())
        for bad in (b"sku,as_of,on_hand,on_hand\n", b"sku,as_of,on_hand,reorder_point\n\xff"):
            self.inventory.write_bytes(bad)
            with self.assertRaises(core.InputError):
                self.ingest()
            self.assertFalse(self.db.exists())

    def test_overlapping_migrations(self):
        self.legacy()
        with ThreadPoolExecutor(max_workers=3) as pool:
            jobs = [pool.submit(self.ingest) for _ in range(3)]
            for job in jobs:
                self.assertEqual(job.result(timeout=20), {"orders": 4, "prices": 3, "inventory_snapshots": 4})
        self.assertEqual(self.state()[0], 2)

    def test_price_only_skus_and_duplicate_order_skus(self):
        self.feed([("STOCK-ONLY", DAY, 8, 1)])
        self.orders.write_text("order_id,sku,quantity,unit_cents\nP1,P,2,250\nP2,P,1,250\n")
        self.prices.write_text('[{"sku":"PRICE-ONLY","unit_cents":80}]')
        self.ingest()
        self.assertEqual(self.stock(), {
            "kpis": {"tracked_skus": 1, "on_hand_units": 8, "exceptions": 1},
            "alerts": [{**EXPECTED_ALERTS[2], "sku": "P"}],
        }, "SKU_UNIVERSE")

    def test_externally_wal_converted_warehouse_is_untouched(self):
        self.ingest()
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute("PRAGMA journal_mode=WAL").fetchone(), ("wal",))
        original = self.db.read_bytes()
        self.assertEqual(original[18:20], b"\x02\x02")
        contents = set(self.work.iterdir())
        for suffix in ("-wal", "-shm", "-journal"):
            self.assertNotIn(Path(str(self.db) + suffix), contents)
        for operation in (lambda: core.report(self.db), self.ingest):
            with self.assertRaises(core.InputError):
                operation()
            self.assertEqual(self.db.read_bytes(), original)
            self.assertEqual(set(self.work.iterdir()), contents)

    def test_writer_recovers_interrupted_legacy_transaction(self):
        self.legacy()
        # Crash a child that owns only this disposable v1 fixture. Force dirty
        # pages out of its tiny cache while its transaction is still uncommitted.
        crash = """
import os, sqlite3, sys
db = sqlite3.connect(sys.argv[1], isolation_level=None)
db.execute("PRAGMA synchronous=FULL")
db.execute("PRAGMA cache_size=3")
db.execute("BEGIN IMMEDIATE")
db.execute("UPDATE orders SET quantity=19 WHERE order_id='L0'")
db.executemany("INSERT INTO orders VALUES (?,'LEGACY',1,200)",
               [(f'ABORT-{n:05d}',) for n in range(4096)])
os._exit(42)
"""
        stopped = subprocess.run([sys.executable, "-IB", "-c", crash, str(self.db)],
                                 cwd=self.work, capture_output=True, timeout=20)
        self.assertEqual(stopped.returncode, 42, stopped.stderr)
        journal = Path(str(self.db) + "-journal")
        with journal.open("rb") as source:
            self.assertEqual(source.read(8), bytes.fromhex("d9d505f920a163d7"))
        self.assertGreater(journal.stat().st_size, 512)
        self.assertEqual(self.ingest(), {"orders": 4, "prices": 3, "inventory_snapshots": 4})
        with closing(sqlite3.connect(self.db.as_uri() + "?mode=ro", uri=True)) as conn:
            self.assertEqual(conn.execute("SELECT quantity FROM orders WHERE order_id='L0'").fetchone(), (1,))
            self.assertEqual(conn.execute("SELECT count(*) FROM orders WHERE order_id LIKE 'ABORT-%'").fetchone(), (0,))
            self.assertEqual(conn.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
        self.assertFalse(journal.exists())

    def assert_fresh_header_check(self, action):
        self.ingest()
        operation = self.ingest if action == "ingest" else lambda: core.report(self.db)
        operation()  # Establish a successful prior observation.
        before = self.db.stat()
        failed_probe = subprocess.CompletedProcess([], 1, stdout=b"", stderr=b"")
        with patch.object(core.subprocess, "run", return_value=failed_probe) as probe:
            with self.assertRaises(core.InputError, msg="FRESH_HEADER_REQUIRED"):
                operation()
            self.assertEqual(probe.call_count, 1, "FRESH_HEADER_REQUIRED")
        after = self.db.stat()
        for attr in ("st_dev", "st_ino", "st_size", "st_ctime_ns"):
            self.assertEqual(getattr(after, attr), getattr(before, attr))

    def test_read_rechecks_unchanged_file_identity(self):
        self.assert_fresh_header_check("read")

    def test_ingest_rechecks_unchanged_file_identity(self):
        self.assert_fresh_header_check("ingest")

    def assert_orphan_sidecar_refusal(self, suffix):
        self.ingest()
        sidecar = Path(str(self.db) + suffix)
        sidecar.write_bytes(b"synthetic sidecar fixture")
        initial = {p.name: p.read_bytes() for p in self.work.iterdir()}
        # A forbidden open is intercepted before SQLite could touch either file.
        for operation in (lambda: core.report(self.db), self.ingest):
            rejection = None
            with patch.object(core.sqlite3, "connect", side_effect=RuntimeError("unexpected open")) as connect:
                try:
                    operation()
                except (core.InputError, RuntimeError) as exc:
                    rejection = exc
                self.assertEqual(connect.call_count, 0, "SIDECAR_BEFORE_SQLITE")
                self.assertIsInstance(rejection, core.InputError, "SIDECAR_BEFORE_SQLITE")
            self.assertEqual({p.name: p.read_bytes() for p in self.work.iterdir()}, initial)

    def test_orphan_wal_blocks_open(self):
        self.assert_orphan_sidecar_refusal("-wal")

    def test_orphan_shm_blocks_open(self):
        self.assert_orphan_sidecar_refusal("-shm")

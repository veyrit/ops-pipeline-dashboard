"""Exercise returns via public commands and independent warehouse and money oracles."""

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
from threading import Barrier
import unittest
from unittest.mock import patch

from ops_pipeline import core


ROOT = Path(__file__).resolve().parents[1]
FIELDS = ("return_id", "order_id", "quantity")
METRICS = {"recognized_return_units": 3, "recognized_return_cents": 2600,
           "net_units": 2, "net_cents": 1600, "exception_orders": 2}
ALERTS = [{"order_id": "O-003", "code": "RETURN_EXCEEDS_ORDER", "returned_units": 2, "ordered_units": 1},
          {"order_id": "O-404", "code": "RETURN_ORDER_MISSING", "returned_units": 1, "ordered_units": None}]
# Frozen DDL of the preceding releases. Never initialize migration controls
# with schema metadata imported from the candidate writer.
V1 = """CREATE TABLE prices (
        sku TEXT PRIMARY KEY, unit_cents INTEGER NOT NULL CHECK(unit_cents >= 0)
    ) STRICT, WITHOUT ROWID;
CREATE TABLE orders (
        order_id TEXT PRIMARY KEY, sku TEXT NOT NULL,
        quantity INTEGER NOT NULL CHECK(quantity > 0),
        unit_cents INTEGER NOT NULL CHECK(unit_cents >= 0)
    ) STRICT, WITHOUT ROWID;
PRAGMA application_id=0x4F505331;
PRAGMA user_version=1;
INSERT INTO prices VALUES ('OLD',42);
INSERT INTO orders VALUES ('L0','OLD',4,42);
"""
V2 = """CREATE TABLE inventory (
    sku TEXT NOT NULL, as_of TEXT NOT NULL,
    on_hand INTEGER NOT NULL CHECK(on_hand >= 0),
    reorder_point INTEGER NOT NULL CHECK(reorder_point >= 0),
    PRIMARY KEY(sku, as_of)
) STRICT, WITHOUT ROWID;
PRAGMA user_version=2;
INSERT INTO inventory VALUES ('OLD','2026-11-30',9,1);
"""


class ReturnsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        self.db = self.work / "ops.db"
        self.orders = self.work / "orders.csv"
        self.prices = self.work / "prices.json"
        self.stock = self.work / "inventory.csv"
        self.events = self.work / "returns.csv"
        for path in (self.orders, self.prices, self.stock, self.events):
            path.write_bytes((ROOT / "fixtures" / path.name).read_bytes())

    def ingest(self, stock=False):
        return core.ingest(self.db, self.orders, self.prices, self.stock if stock else None, returns=self.events)

    def report(self):
        return core.report(self.db)["returns"]

    def feed(self, rows):
        with self.events.open("w", encoding="utf-8", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(FIELDS)
            writer.writerows(rows)

    def legacy(self, version):
        with closing(sqlite3.connect(self.db)) as conn:
            conn.executescript(V1 + (V2 if version == 2 else ""))

    def state(self):
        with closing(sqlite3.connect(self.db.as_uri() + "?mode=ro", uri=True)) as conn:
            return conn.execute("PRAGMA user_version").fetchone()[0], list(conn.iterdump())

    def cli(self, action):
        args = [sys.executable, "-B", "-m", "ops_pipeline", action, "--db", str(self.db)]
        if action == "ingest":
            args.extend(["--orders", str(self.orders), "--prices", str(self.prices), "--returns", str(self.events)])
        result = subprocess.run(args, cwd=ROOT, capture_output=True, check=True, timeout=20,
                                env={**os.environ, "PYTHONPATH": ""})
        return json.loads(result.stdout)

    def test_cli_replay_and_exact_fixture(self):
        for _ in range(2):
            self.assertEqual(self.cli("ingest"), {"orders": 3, "prices": 2, "returns": 5})
            report = self.cli("report")
            self.assertEqual(report["returns"], {"kpis": METRICS, "alerts": ALERTS}, "RETURN_ORACLE")
            self.assertNotIn("inventory", report)
        self.assertEqual(self.state()[0], 3)

    def test_group_inclusive_order_quantity_and_observed_price(self):
        self.feed([("A", "O-002", 1), ("B", "O-002", 1)])
        self.ingest()
        self.assertEqual(self.report(), {"kpis": {
            "recognized_return_units": 2, "recognized_return_cents": 1600,
            "net_units": 3, "net_cents": 2600, "exception_orders": 0}, "alerts": []}, "MATCHED_GROUP")

    def test_excess_revokes_prior_recognition(self):
        self.feed([("FIRST", "O-001", 1)])
        self.ingest()
        self.assertEqual(self.report()["kpis"]["recognized_return_cents"], 1000)
        self.feed([("LATE", "O-001", 2)])
        self.ingest()
        self.assertEqual(self.report(), {"kpis": {
            "recognized_return_units": 0, "recognized_return_cents": 0, "net_units": 5,
            "net_cents": 4200, "exception_orders": 1}, "alerts": [
                {"order_id": "O-001", "code": "RETURN_EXCEEDS_ORDER", "returned_units": 3, "ordered_units": 2}
            ]}, "GROUP_ALL_OR_NONE")

    def test_missing_order_can_arrive_later(self):
        self.feed([("X", "LATE", 1), ("Y", "LATE", 2)])
        self.ingest()
        self.assertEqual(self.report()["alerts"], [
            {"order_id": "LATE", "code": "RETURN_ORDER_MISSING", "ordered_units": None, "returned_units": 3}
        ], "ORPHAN_GROUP")
        self.orders.write_text("order_id,sku,quantity,unit_cents\nLATE,L,4,25\n")
        self.ingest()
        self.assertEqual(self.report(), {"kpis": {
            "recognized_return_units": 3, "recognized_return_cents": 75, "net_units": 6,
            "net_cents": 4225, "exception_orders": 0}, "alerts": []})

    def test_large_values_and_zero_price(self):
        self.orders.write_text("order_id,sku,quantity,unit_cents\nA,X,4,9007199254740993\nB,X,2,0\n")
        self.feed([("R1", "A", 3), ("R2", "B", 2), ("R3", "M", 2**63-1), ("R4", "M", 1)])
        self.ingest()
        result = self.report()
        self.assertEqual(result["kpis"], {"recognized_return_units": 5, "recognized_return_cents": 27021597764222979,
                         "net_units": 1, "net_cents": 9007199254740993, "exception_orders": 1}, "RETURN_EXACT")
        self.assertEqual(result["alerts"], [{"order_id": "M", "code": "RETURN_ORDER_MISSING",
                         "ordered_units": None, "returned_units": 9223372036854775808}])

    def test_duplicate_reordered_and_conflicting_events(self):
        rows = [("A", "O-001", 1), ("B", "O-001", 1), ("C", "O-002", 1)]
        self.feed([*rows, rows[0]])
        self.ingest()
        before = self.state()
        self.feed(list(reversed(rows)))
        self.ingest()
        self.assertEqual(self.state(), before, "RETURN_REPLAY")
        self.feed([("NEW", "O-001", 1), ("NEW", "O-002", 1)])
        with self.assertRaises(core.InputError):
            self.ingest()
        self.assertEqual(self.state(), before)

    def test_existing_return_conflict_rolls_back_four_feeds(self):
        self.ingest(stock=True)
        before = self.state()
        self.orders.write_text("order_id,sku,quantity,unit_cents\nNEW,NEW,1,13\n")
        self.prices.write_text('[{"sku":"NEW","unit_cents":13}]')
        self.stock.write_text("sku,as_of,on_hand,reorder_point\nNEW,2026-12-03,4,1\n")
        self.feed([("NEW", "NEW", 1), ("R-001", "O-001", 2)])
        with self.assertRaises(core.InputError, msg="RETURN_IMMUTABLE"):
            self.ingest(stock=True)
        self.assertEqual(self.state(), before, "FOUR_FEED_ROLLBACK")

    def test_migrate_frozen_v1_and_v2(self):
        for version in (1, 2):
            with self.subTest(version=version):
                self.db = self.work / f"v{version}.db"
                self.legacy(version)
                before = core.report(self.db)
                self.assertNotIn("returns", before)
                self.assertEqual(self.ingest(), {"orders": 4, "prices": 3, "returns": 5})
                self.assertEqual(self.state()[0], 3 if version == 1 else 4)
                after = core.report(self.db)
                self.assertEqual(after["kpis"]["gross_cents"], 4368)
                self.assertEqual(after["returns"]["kpis"]["net_cents"], 1768)
                if version == 2:
                    self.assertEqual(after["inventory"]["kpis"]["on_hand_units"], 9)
                else:
                    self.assertNotIn("inventory", after)
                    core.ingest(self.db, self.orders, self.prices, self.stock)
                    self.assertEqual(self.state()[0], 4)
                    self.assertEqual(self.report(), after["returns"])

    def test_conflict_rolls_back_v2_upgrade(self):
        self.legacy(2)
        before = self.state()
        self.orders.write_text("order_id,sku,quantity,unit_cents\nN,X,1,13\nL0,OLD,3,42\n")
        with self.assertRaises(core.InputError):
            self.ingest(stock=True)
        self.assertEqual(self.state(), before, "RETURN_DDL_ROLLBACK")
        self.assertNotIn("returns", core.report(self.db))

    def test_header_only_feed_and_v4_optional_counts(self):
        self.feed([])
        self.assertEqual(self.ingest(stock=True)["returns"], 0)
        self.assertEqual(self.state()[0], 4)
        self.assertEqual(core.ingest(self.db, self.orders, self.prices), {"orders": 3, "prices": 2})
        self.assertEqual(self.report()["kpis"], {"recognized_return_units": 0, "recognized_return_cents": 0,
                         "net_units": 5, "net_cents": 4200, "exception_orders": 0})

    def test_reject_malformed_return_records(self):
        for row in (("X", "", 1), ("", "O-001", 1), ("X", "O-001", "0"), ("X", "O-001", "-1"),
                    ("X", "O-001", "1.0"), ("X", "O-001", str(2**63)), ("X", "O-001", "01")):
            with self.subTest(row=row):
                self.feed([row])
                with self.assertRaises(core.InputError):
                    self.ingest()
                self.assertFalse(self.db.exists())
        for invalid in (b"return_id,quantity,quantity\n", b"return_id,order_id,quantity\nX,Y,\xff\n"):
            self.events.write_bytes(invalid)
            with self.assertRaises(core.InputError):
                self.ingest()

    def test_returns_path_and_sidecar_guard(self):
        self.ingest()
        before = self.state()
        for suffix in ("-shm", "-wal", "-journal"):
            sidecar = Path(str(self.db) + suffix)
            self.events.rename(sidecar)
            try:
                with self.subTest(suffix=suffix):
                    initial = sidecar.read_bytes()
                    with self.assertRaises(core.InputError), patch.object(core.sqlite3, "connect", side_effect=AssertionError):
                        core.ingest(self.db, self.orders, self.prices, returns=sidecar)
                    self.assertEqual(sidecar.read_bytes(), initial)
            finally:
                sidecar.rename(self.events)
        with self.assertRaises(core.InputError):
            core.ingest(self.events, self.orders, self.prices, returns=self.events)
        self.assertEqual(self.state(), before)

    def test_concurrent_optional_migrations(self):
        self.legacy(1)
        gate = Barrier(2)
        def add(stock):
            gate.wait(timeout=10)
            if stock:
                return core.ingest(self.db, self.orders, self.prices, self.stock)
            return self.ingest()
        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(add, choice) for choice in (True, False)]
            for job in jobs:
                job.result(timeout=20)
        self.assertEqual(self.state()[0], 4)
        self.assertEqual(self.report()["kpis"]["net_cents"], 1768)
        self.assertIn("inventory", core.report(self.db))

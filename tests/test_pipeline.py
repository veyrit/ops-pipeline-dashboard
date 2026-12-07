"""Independent expectations for the two synthetic operational feeds."""

import csv
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from ops_pipeline import core


ROOT = Path(__file__).resolve().parents[1]
FIELDS = ("order_id", "sku", "quantity", "unit_cents")
ORDERS = [
    ("O-001", "SKU-A", 2, 1000),
    ("O-002", "SKU-B", 2, 800),
    ("O-003", "SKU-C", 1, 600),
]
PRICES = [
    {"sku": "SKU-A", "unit_cents": 1000},
    {"sku": "SKU-B", "unit_cents": 750},
]
EXPECTED = {
    "kpis": {"orders": 3, "units": 5, "gross_cents": 4200, "anomalies": 2},
    "alerts": [
        {"order_id": "O-002", "code": "PRICE_MISMATCH",
         "observed_cents": 800, "expected_cents": 750},
        {"order_id": "O-003", "code": "MISSING_PRICE",
         "observed_cents": 600, "expected_cents": None},
    ],
}


class PipelineTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.db = self.work / "warehouse.sqlite3"
        self.orders = self.work / "orders.csv"
        self.prices = self.work / "prices.json"
        self.orders.write_bytes((ROOT / "fixtures/orders.csv").read_bytes())
        self.prices.write_bytes((ROOT / "fixtures/prices.json").read_bytes())

    def feeds(self, orders, prices):
        with self.orders.open("w", encoding="utf-8", newline="") as writer:
            out = csv.writer(writer)
            out.writerow(FIELDS)
            out.writerows(orders)
        self.prices.write_text(json.dumps(prices), encoding="utf-8")

    def ingest(self):
        return core.ingest(self.db, self.orders, self.prices)

    def facts(self):
        with sqlite3.connect(self.db.as_uri() + "?mode=ro", uri=True) as conn:
            return (
                conn.execute("SELECT order_id,sku,quantity,unit_cents FROM orders ORDER BY order_id").fetchall(),
                conn.execute("SELECT sku,unit_cents FROM prices ORDER BY sku").fetchall(),
            )

    def cli(self, action, *, expected_code=0):
        args = [sys.executable, "-B", "-m", "ops_pipeline", action, "--db", str(self.db)]
        if action == "ingest":
            args.extend(["--orders", str(self.orders), "--prices", str(self.prices)])
        result = subprocess.run(args, cwd=ROOT, env={**os.environ, "PYTHONPATH": ""},
                                capture_output=True, check=False, timeout=20)
        self.assertEqual(result.returncode, expected_code, result.stderr.decode(errors="replace"))
        return result

    def test_cli_demo_and_replay(self):
        for _ in range(2):
            self.assertEqual(json.loads(self.cli("ingest").stdout), {"orders": 3, "prices": 2})
            self.assertEqual(json.loads(self.cli("report").stdout), EXPECTED)
            self.assertEqual(self.facts(), (ORDERS, [("SKU-A", 1000), ("SKU-B", 750)]))

    def test_reordered_and_duplicate_facts(self):
        self.feeds([*reversed(ORDERS), ORDERS[0]], [*reversed(PRICES), PRICES[1]])
        self.ingest()
        self.feeds([ORDERS[2], ORDERS[0], ORDERS[1]], PRICES)
        self.ingest()
        self.assertEqual(core.report(self.db), EXPECTED, "UNIQUE_REPLAY")
        self.assertEqual(self.facts(), (ORDERS, [("SKU-A", 1000), ("SKU-B", 750)]))

    def test_gross_and_units(self):
        self.ingest()
        self.assertEqual(core.report(self.db)["kpis"], EXPECTED["kpis"], "WEIGHTED_GROSS")

    def test_missing_price_is_unknown(self):
        self.ingest()
        alert = [a for a in core.report(self.db)["alerts"] if a["code"] == "MISSING_PRICE"]
        self.assertEqual(alert, [EXPECTED["alerts"][1]], "MISSING_PRICE_PRESERVED")

    def test_one_cent_mismatch_and_zero_price(self):
        self.feeds([("A", "S", 3, 1), ("B", "S", 1, 0)], [{"sku": "S", "unit_cents": 0}])
        self.ingest()
        self.assertEqual(core.report(self.db)["alerts"], [
            {"code": "PRICE_MISMATCH", "order_id": "A", "observed_cents": 1, "expected_cents": 0}
        ], "ONE_CENT_MISMATCH")

    def test_late_price_resolves_missing_alert(self):
        self.ingest()
        self.feeds([], [{"sku": "SKU-C", "unit_cents": 600}])
        self.assertEqual(self.ingest(), {"orders": 3, "prices": 3})
        report = core.report(self.db)
        self.assertEqual(report["alerts"], [EXPECTED["alerts"][0]], "LATE_PRICE")
        self.assertEqual(report["kpis"], {**EXPECTED["kpis"], "anomalies": 1})

    def test_existing_order_conflict_rolls_back_earlier_price(self):
        self.ingest()
        before = self.facts()
        self.feeds([("O-000", "SKU-Z", 1, 125), ("O-001", "SKU-A", 3, 1000)],
                   [{"sku": "SKU-Z", "unit_cents": 125}])
        with self.assertRaises(core.InputError, msg="ORDER_CONFLICT"):
            self.ingest()
        self.assertEqual(self.facts(), before, "ATOMIC_ROLLBACK")
        self.feeds([("O-000", "SKU-Z", 1, 125)], [{"sku": "SKU-Z", "unit_cents": 125}])
        self.assertEqual(self.ingest(), {"orders": 4, "prices": 3})

    def test_existing_and_in_batch_price_conflict(self):
        self.ingest()
        before = self.facts()
        for prices in ([{"sku": "NEW", "unit_cents": 0}, {"sku": "SKU-A", "unit_cents": 999}],
                       [{"sku": "NEW", "unit_cents": 0}, {"sku": "NEW", "unit_cents": 1}]):
            self.feeds([], prices)
            with self.assertRaises(core.InputError, msg="PRICE_CONFLICT"):
                self.ingest()
            self.assertEqual(self.facts(), before, "PRICE_ROLLBACK")

    def test_strict_inputs_leave_old_facts_intact(self):
        self.ingest()
        before = self.facts()
        for field, value in (("quantity", "0"), ("quantity", ""), ("unit_cents", "1.0"),
                             ("unit_cents", "-1"), ("unit_cents", "1e2")):
            with self.subTest(field=field, value=value):
                row = ["N", "SKU-A", 1, 5]
                row[FIELDS.index(field)] = value
                self.feeds([row], [])
                with self.assertRaises(core.InputError, msg="BAD_MEASURE"):
                    self.ingest()
                self.assertEqual(self.facts(), before)
        for raw in ('[{"sku":"Q","unit_cents":true}]', '[{"sku":"Q","unit_cents":1.0}]',
                    '[{"sku":"Q","unit_cents":null}]', '{', '[{"sku":"Q"}]'):
            with self.subTest(raw=raw):
                self.feeds([], [])
                self.prices.write_text(raw, encoding="utf-8")
                with self.assertRaises(core.InputError):
                    self.ingest()
                self.assertEqual(self.facts(), before)
        self.orders.write_bytes(b'order_id,sku,unit_cents\nN,S,1\n')
        self.prices.write_text("[]", encoding="utf-8")
        self.cli("ingest", expected_code=2)
        self.assertEqual(self.facts(), before)

    def test_empty_feeds(self):
        self.feeds([], [])
        self.assertEqual(self.ingest(), {"orders": 0, "prices": 0})
        self.assertEqual(core.report(self.db), {
            "kpis": {"orders": 0, "units": 0, "gross_cents": 0, "anomalies": 0}, "alerts": []
        })

    def test_large_integer_money_is_exact(self):
        self.feeds([("CERT", "PRICE", 3, 9_007_199_254_740_993)],
                   [{"sku": "PRICE", "unit_cents": 9_007_199_254_740_993}])
        self.ingest()
        self.assertEqual(core.report(self.db)["kpis"]["gross_cents"], 27_021_597_764_222_979,
                         "EXACT_CENTS")

    def test_boolean_price_rejected(self):
        self.feeds([], [{"sku": "BOOL", "unit_cents": True}])
        with self.assertRaises(core.InputError, msg="BOOL_IS_NOT_CENTS"):
            self.ingest()

    def test_duplicate_order_conflict_inside_single_feed(self):
        self.feeds([("DUP", "SKU", 1, 10), ("DUP", "SKU", 1, 11)], [])
        with self.assertRaises(core.InputError, msg="CONFLICTING_DUPLICATE"):
            self.ingest()

    def test_overlapping_replays(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier

        ready = Barrier(3)

        def sync_ingest():
            ready.wait(timeout=10)
            return self.ingest()

        with ThreadPoolExecutor(max_workers=3) as pool:
            futures = [pool.submit(sync_ingest) for _ in range(3)]
            for result in futures:
                self.assertEqual(result.result(timeout=15), {"orders": 3, "prices": 2})
        self.assertEqual(self.facts(), (ORDERS, [("SKU-A", 1000), ("SKU-B", 750)]))

    def test_reader_enforces_scope_and_write_isolation(self):
        self.ingest()
        before = self.facts()
        with core.reader(self.db) as reader:
            self.assertEqual(reader.execute("SELECT unit_cents FROM prices ORDER BY sku").fetchall(),
                             [(1000,), (750,)])
            with self.assertRaises(sqlite3.DatabaseError, msg="READ_SCOPE"):
                reader.execute("SELECT name FROM sqlite_schema").fetchall()
            with self.assertRaises(sqlite3.DatabaseError):
                reader.execute("UPDATE prices SET unit_cents=0")
        self.assertEqual(self.facts(), before)

    def test_preexisting_empty_and_foreign_databases_survive(self):
        self.db.touch()
        foreign = self.work / "accounts.sqlite3"
        with sqlite3.connect(foreign) as conn:
            conn.execute("CREATE TABLE accounts(label TEXT)")
            conn.execute("INSERT INTO accounts VALUES ('keep')")
        blank_schema = self.work / "archived.sqlite3"
        with sqlite3.connect(blank_schema) as conn:
            conn.execute("CREATE TABLE retired(id INTEGER)")
            conn.execute("DROP TABLE retired")
        self.assertGreater(blank_schema.stat().st_size, 0)
        for candidate in (self.db, foreign, blank_schema):
            with self.subTest(name=candidate.name):
                original = candidate.read_bytes()
                with self.assertRaises(core.InputError):
                    core.ingest(candidate, self.orders, self.prices)
                self.assertEqual(candidate.read_bytes(), original)

    def test_database_as_source_refused_without_input_changes(self):
        for candidate in (self.orders, self.prices):
            with self.subTest(db=candidate.name):
                before = [path.read_bytes() for path in (self.orders, self.prices)]
                with self.assertRaises(core.InputError):
                    core.ingest(candidate, self.orders, self.prices)
                self.assertEqual([path.read_bytes() for path in (self.orders, self.prices)], before)

    def test_sqlite_sidecar_aliases_preserve_payloads(self):
        for suffix in ("-journal", "-wal", "-shm"):
            for link in ("direct", "symlink", "hardlink"):
                with self.subTest(suffix=suffix, link=link):
                    source = self.work / ("source" + suffix + "." + link)
                    db = self.work / ("db." + link + suffix + ".sqlite3")
                    companion = Path(str(db) + suffix)
                    original = self.prices.read_bytes()
                    companion.write_bytes(original)
                    if link == "symlink":
                        source.symlink_to(companion)
                    elif link == "hardlink":
                        source.hardlink_to(companion)
                    else:
                        source = companion
                    with self.assertRaises(core.InputError):
                        core.ingest(db, self.orders, source)
                    self.assertEqual(companion.read_bytes(), original)
                    self.assertEqual(source.read_bytes(), original)
                    self.assertFalse(db.exists())

    def test_database_target_named_as_sidecar_refused(self):
        for suffix in ("-journal", "-wal", "-shm"):
            db = Path(str(self.db) + suffix)
            with self.subTest(suffix=suffix), self.assertRaises(core.InputError):
                core.ingest(db, self.orders, self.prices)
            self.assertFalse(db.exists())

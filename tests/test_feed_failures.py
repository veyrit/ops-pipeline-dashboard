"""Run complete four-feed publications through the CLI and inspect durable state."""

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
FILES = {"orders": "orders.csv", "prices": "prices.json", "inventory": "inventory.csv", "returns": "returns.csv"}
BASE = {
    "orders": b"order_id,sku,quantity,unit_cents\nO-BASE,CORE,3,100\n",
    "prices": b'[{"sku":"CORE","unit_cents":100}]\n',
    "inventory": b"sku,as_of,on_hand,reorder_point\nCORE,2026-12-01,4,1\n",
    "returns": b"return_id,order_id,quantity\nR-BASE,O-BASE,1\n",
}
NEXT = {
    "orders": b"order_id,sku,quantity,unit_cents\nO-FREE,FREE,1,0\nO-OPEN,OPEN,1,43\n",
    "prices": b'[{"sku":"FREE","unit_cents":0}]\n',
    "inventory": b"sku,as_of,on_hand,reorder_point\nFREE,2026-12-02,0,0\n",
    # Order and return identifiers belong to separate feeds. A matching spelling is legal.
    "returns": b"return_id,order_id,quantity\nO-FREE,O-FREE,2\nR-LATE,O-LATE,1\n",
}


class FeedFailureTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        self.feed = self.work / "feeds"
        self.feed.mkdir()
        warehouse = self.work / "data"
        warehouse.mkdir()
        self.db = warehouse / "ops.sqlite"

    def publish(self, batch_id, feeds):
        hashes = {}
        for role, name in FILES.items():
            data = feeds[role]
            (self.feed / name).write_bytes(data)
            hashes[role] = hashlib.sha256(data).hexdigest()
        manifest = {"version": 1, "batch_id": batch_id, "sha256": hashes}
        pending = self.feed / "manifest.pending"
        pending.write_text(json.dumps(manifest), encoding="utf-8")
        pending.replace(self.feed / "manifest.json")
        return manifest

    def cli(self, action, *args):
        return subprocess.run([sys.executable, "-B", "-m", "ops_pipeline", action, "--db", str(self.db), *args],
                              cwd=ROOT, env={**os.environ, "PYTHONPATH": ""}, capture_output=True, timeout=15)

    def success(self, action, *args):
        result = self.cli(action, *args)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def reject(self, marker, diagnostic):
        result = self.cli("run-batch", "--batch-dir", self.feed)
        self.assertEqual(result.returncode, 2, marker)
        self.assertIn(diagnostic.encode(), result.stderr, marker)
        self.assertEqual(result.stdout, b"", marker)

    def committed_view(self):
        # Observe the underlying schema/facts as well as the CLI, since stale
        # rendered totals alone cannot reveal a partial write to an unused row.
        with closing(sqlite3.connect(self.db.as_uri() + "?mode=ro", uri=True)) as conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            sql = tuple(conn.iterdump())
        report = self.success("report")
        receipt = self.success("receipt", "--batch-id", "baseline")
        with tempfile.TemporaryDirectory(dir=self.work) as tmp:
            dest = Path(tmp) / "snapshot"
            self.success("snapshot", "--out", dest)
            outputs = {p.name: p.read_bytes() for p in dest.iterdir()}
        self.assertEqual(set(outputs), {"index.html", "chart.svg", "report.json"})
        self.assertEqual(outputs["report.json"], report)
        self.assertEqual(version, 5)
        self.assertEqual(set(self.db.parent.iterdir()), {self.db})
        return self.db.read_bytes(), version, sql, receipt, report, outputs

    def test_correctly_hashed_bad_records_on_first_creation(self):
        cases = [
            ("EXTRA_HEADER_ALIAS", "orders", b"order_id,sku,quantity,unit_cents,unit_cents\nO-1,S,1,2,3\n",
             "each required column exactly once"),
            ("DUPLICATE_PRICE_MEMBER", "prices", b'[{"sku":"FREE","unit_cents":0,"unit_cents":7}]',
             "duplicate JSON object member"),
            ("HASHED_UTF8", "orders", b"order_id,sku,quantity,unit_cents\nO-\xff1,S,1,0\n", "UTF-8"),
            ("TRUNCATED_CSV", "orders", b'order_id,sku,quantity,unit_cents\nO-1,S,1,"0', "invalid feed CSV"),
            ("CALENDAR_DATE", "inventory", NEXT["inventory"] + b"CORE,2026-02-29,4,1\n", "real date"),
            ("EMPTY_STOCK", "inventory", NEXT["inventory"] + b"CORE,2026-12-03,,1\n", "unsigned decimal"),
            ("SIGNED_RANGE", "returns", NEXT["returns"] + b"R-BIG,O-FREE,9223372036854775808\n",
             "outside the supported range"),
        ]
        for marker, role, raw, error in cases:
            self.publish("candidate", {**NEXT, role: raw})
            self.reject(marker, error)
            self.assertEqual(list(self.db.parent.iterdir()), [], marker)
        self.publish("candidate", NEXT)
        observed = self.success("run-batch", "--batch-dir", self.feed)
        self.assertEqual(observed, self.success("receipt", "--batch-id", "candidate"))

    def test_mismatched_digest_and_malformed_content_are_distinct(self):
        self.publish("baseline", BASE)
        self.success("run-batch", "--batch-dir", self.feed)
        before = self.committed_view()
        self.publish("candidate", NEXT)
        incomplete = b'[{"sku":"FREE","unit_cents":0}'
        (self.feed / FILES["prices"]).write_bytes(incomplete)
        self.reject("STALE_MANIFEST", "SHA-256 mismatch for prices.json")
        self.assertEqual(self.committed_view(), before)
        self.publish("candidate", {**NEXT, "prices": incomplete})
        self.reject("INCOMPLETE_JSON", "invalid prices JSON")
        self.assertEqual(self.committed_view(), before)
        lookup = self.cli("receipt", "--batch-id", "candidate")
        self.assertEqual((lookup.returncode, lookup.stdout), (2, b""))
        self.assertIn(b"batch receipt not found", lookup.stderr)

    def test_late_conflicts_then_corrected_retry_and_replay(self):
        self.publish("baseline", BASE)
        seed = self.success("run-batch", "--batch-dir", self.feed)
        before = self.committed_view()
        for row, diagnostic in [
            (b"R-LATE,O-LATE,3\n", "conflicting records for R-LATE"),
            (b"R-BASE,O-BASE,2\n", "immutable key conflict for R-BASE"),
        ]:
            self.publish("candidate", {**NEXT, "returns": NEXT["returns"] + row})
            self.reject("LATE_RETURN_CONFLICT", diagnostic)
            self.assertEqual(self.committed_view(), before, "WHOLE_BATCH_ROLLBACK")
            rejected = self.cli("receipt", "--batch-id", "candidate")
            self.assertEqual((rejected.returncode, rejected.stdout), (2, b""))
            self.assertIn(b"batch receipt not found", rejected.stderr)

        manifest = self.publish("candidate", NEXT)
        accepted = self.success("run-batch", "--batch-dir", self.feed)
        self.assertEqual(json.loads(accepted), {**manifest, "warehouse_counts": {
            "orders": 3, "prices": 2, "inventory_snapshots": 2, "returns": 3}})
        self.assertEqual(self.success("receipt", "--batch-id", "baseline"), seed)
        self.assertEqual(self.success("receipt", "--batch-id", "candidate"), accepted)
        # Valid source rows can produce a business exception. Preserve those
        # observations and compute recognition only from the eligible group.
        report = json.loads(self.success("report"))
        self.assertEqual(report, {
            "kpis": {"orders": 3, "units": 5, "gross_cents": 343, "anomalies": 1},
            "alerts": [{"code": "MISSING_PRICE", "order_id": "O-OPEN", "observed_cents": 43, "expected_cents": None}],
            "inventory": {
                "kpis": {"tracked_skus": 2, "on_hand_units": 4, "exceptions": 2},
                "alerts": [
                    {"sku": "FREE", "as_of": "2026-12-02", "code": "OUT_OF_STOCK", "on_hand": 0, "reorder_point": 0},
                    {"sku": "OPEN", "as_of": None, "code": "MISSING_INVENTORY", "on_hand": None, "reorder_point": None},
                ],
            },
            "returns": {
                "kpis": {"recognized_return_units": 1, "recognized_return_cents": 100, "net_units": 4,
                         "net_cents": 243, "exception_orders": 2},
                "alerts": [
                    {"order_id": "O-FREE", "code": "RETURN_EXCEEDS_ORDER", "returned_units": 2, "ordered_units": 1},
                    {"order_id": "O-LATE", "code": "RETURN_ORDER_MISSING", "returned_units": 1, "ordered_units": None},
                ],
            },
        }, "COMMITTED_EXCEPTIONS")
        after = self.committed_view()
        self.assertEqual(self.success("run-batch", "--batch-dir", self.feed), accepted)
        self.assertEqual(self.committed_view(), after, "CORRECTED_BATCH_REPLAY")

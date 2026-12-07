"""Batch identity, transaction, scheduling, and public command regressions."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
from threading import Barrier
import unittest
from unittest.mock import patch

from ops_pipeline import core, runner


ROOT = Path(__file__).resolve().parents[1]
FILES = {"orders": "orders.csv", "prices": "prices.json", "inventory": "inventory.csv", "returns": "returns.csv"}
FIRST = "test-001"
SECOND = "test-002"
COUNTS = {"orders": 3, "prices": 2, "inventory_snapshots": 4, "returns": 5}


def hashes(raw):
    return {role: hashlib.sha256(data).hexdigest() for role, data in raw.items()}


class BatchTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        self.db = self.work / "warehouse.db"
        self.folder = self.work / "publication"
        self.folder.mkdir()
        self.manifest = self.folder / "manifest.json"
        self.raw = {role: (ROOT / "fixtures" / name).read_bytes() for role, name in FILES.items()}
        self.publish()

    def publish(self, batch=FIRST, raw=None):
        raw = self.raw if raw is None else raw
        manifest = {"version": 1, "batch_id": batch, "sha256": hashes(raw)}
        for role, name in FILES.items():
            (self.folder / name).write_bytes(raw[role])
        pending = self.folder / "next.json"
        pending.write_text(json.dumps(manifest), encoding="utf-8")
        pending.replace(self.manifest)
        return manifest

    def receipt(self, batch=FIRST, raw=None, counts=COUNTS):
        return {"version": 1, "batch_id": batch, "sha256": hashes(self.raw if raw is None else raw),
                "warehouse_counts": counts}

    def later(self):
        return {**self.raw, "orders": self.raw["orders"] + b"O-010,SKU-A,1,1000\n",
                "returns": self.raw["returns"] + b"R-010,O-010,1\n"}

    def run_batch(self):
        return runner.run_batch(self.db, self.folder)

    def cli(self, command, *options, code=0):
        args = [sys.executable, "-B", "-m", "ops_pipeline", command, "--db", str(self.db), *map(str, options)]
        result = subprocess.run(args, cwd=ROOT, env={**os.environ, "PYTHONPATH": ""}, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, code, result.stderr)
        return result.stdout

    def state(self):
        with closing(sqlite3.connect(self.db.as_uri() + "?mode=ro", uri=True)) as conn:
            return conn.execute("PRAGMA user_version").fetchone()[0], list(conn.iterdump())

    def legacy(self, version=4):
        fixtures = ROOT / "fixtures"
        core.ingest(self.db, fixtures / "orders.csv", fixtures / "prices.json",
                    fixtures / "inventory.csv" if version in (2, 4) else None,
                    fixtures / "returns.csv" if version in (3, 4) else None)
        self.assertEqual(self.state()[0], version)

    def test_cli_and_receipt_survive_restart(self):
        original = self.cli("run-batch", "--batch-dir", self.folder)
        self.assertEqual(json.loads(original), self.receipt())
        self.assertEqual(self.cli("receipt", "--batch-id", FIRST), original)
        self.assertEqual(self.cli("run-batch", "--batch-dir", self.folder), original)
        self.assertEqual(self.state()[0], 5)
        self.cli("receipt", "--batch-id", "unknown", code=2)

    def test_original_receipt_after_unrelated_new_batch(self):
        self.assertEqual(self.run_batch(), self.receipt())
        later = self.later()
        self.publish(SECOND, later)
        current = {**COUNTS, "orders": 4, "returns": 6}
        self.assertEqual(self.run_batch(), self.receipt(SECOND, later, current))
        self.publish()
        self.assertEqual(self.run_batch(), self.receipt(), "ORIGINAL_RECEIPT")
        self.assertEqual(core.batch_receipt(self.db, FIRST), self.receipt())
        self.assertEqual(core.batch_receipt(self.db, SECOND), self.receipt(SECOND, later, current))
        self.assertEqual(core.report(self.db)["kpis"]["orders"], 4)

    def test_same_parsed_rows_with_changed_source_bytes_conflict(self):
        self.run_batch()
        original = self.state()
        for role in FILES:
            changed = dict(self.raw)
            changed[role] = changed[role].replace(b"\n", b"\r\n")
            self.publish(FIRST, changed)
            with self.assertRaises(core.InputError, msg="RAW_ID_CONFLICT"):
                self.run_batch()
            self.assertEqual(self.state(), original)

    def test_hash_mismatch_never_enters_writer(self):
        raw = self.folder / "orders.csv"
        raw.write_bytes(self.later()["orders"])
        with patch.object(core, "ingest_batch", wraps=core.ingest_batch) as ingest:
            with self.assertRaises(ValueError, msg="MANIFEST_DIGEST"):
                self.run_batch()
            ingest.assert_not_called()
        self.assertFalse(self.db.exists())

    def test_missing_malformed_duplicate_and_oversize_manifest(self):
        valid = self.publish()
        rows = [b"{}", b"[]", b"bad", b"x" * (65536 + 1),
                json.dumps({**valid, "version": True}).encode(), json.dumps({**valid, "extra": 3}).encode(),
                json.dumps({**valid, "batch_id": ""}).encode(),
                json.dumps({**valid, "sha256": {"orders": "0" * 64}}).encode(),
                json.dumps({**valid, "sha256": {**valid["sha256"], "returns": "F" * 64}}).encode(),
                b'{"version":1,' + json.dumps(valid).encode()[1:],
                json.dumps(valid).replace('"sha256": {', '"sha256": {"orders":"bad",').encode()]
        for data in rows:
            with self.subTest(sample=data[:100]):
                self.manifest.write_bytes(data)
                with self.assertRaises(ValueError):
                    self.run_batch()
                self.assertFalse(self.db.exists())
        self.manifest.unlink()
        with self.assertRaises((OSError, ValueError)):
            self.run_batch()
        self.publish()
        (self.folder / "prices.json").unlink()
        with self.assertRaises((OSError, ValueError)):
            self.run_batch()
        self.assertFalse(self.db.exists())

    def test_invalid_digest_matched_fact_preserves_ledger(self):
        self.run_batch()
        before = self.state()
        corrupt = {**self.raw, "returns": b"return_id,order_id,quantity\nN,O,0\n"}
        self.publish(SECOND, corrupt)
        with self.assertRaises(core.InputError):
            self.run_batch()
        self.assertEqual(self.state(), before)
        with self.assertRaises(core.InputError):
            core.batch_receipt(self.db, SECOND)

    def test_versions_migrate_in_one_successful_batch(self):
        for v in range(1, 5):
            with self.subTest(version=v):
                self.db = self.work / f"v{v}.db"
                self.legacy(v)
                with self.assertRaises(core.InputError):
                    core.batch_receipt(self.db, FIRST)
                self.assertEqual(self.run_batch(), self.receipt())
                self.assertEqual(self.state()[0], 5)
                report = core.report(self.db)
                self.assertEqual(report["kpis"]["gross_cents"], 4200)
                self.assertEqual(report["inventory"]["kpis"]["on_hand_units"], 5)
                self.assertEqual(report["returns"]["kpis"]["net_cents"], 1600)
                before = self.state()
                self.assertEqual(core.batch_receipt(self.db, FIRST), self.receipt())
                self.assertEqual(self.state(), before)

    def test_receipt_insert_failure_rolls_back_schema_and_rows(self):
        self.legacy(2)
        before = self.state()
        actual_connect = sqlite3.connect
        reached = []

        class FullLedger(sqlite3.Connection):
            def execute(self, sql, parameters=()):
                if sql.strip().upper().startswith("INSERT INTO BATCHES"):
                    reached.append(True)
                    raise sqlite3.OperationalError("simulated receipt insert failure")
                return super().execute(sql, parameters)

        def connect(*args, **kwargs):
            return actual_connect(*args, **kwargs, factory=FullLedger)

        self.publish(SECOND, self.later())
        with patch.object(core.sqlite3, "connect", side_effect=connect):
            with self.assertRaisesRegex(sqlite3.OperationalError, "receipt insert"):
                self.run_batch()
        self.assertEqual(reached, [True])
        self.assertEqual(self.state(), before, "LEDGER_ATOMIC")
        self.assertEqual(self.run_batch()["warehouse_counts"]["orders"], 4)

    def test_concurrent_publish_replay_and_conflict(self):
        contender = self.later()
        gate = Barrier(3)
        def submit(raw):
            gate.wait(timeout=10)
            try:
                return core.ingest_batch(self.db, FIRST, raw)
            except core.InputError:
                return None
        with ThreadPoolExecutor(max_workers=3) as pool:
            jobs = [pool.submit(submit, raw) for raw in (self.raw, self.raw, contender)]
            replies = [job.result(timeout=15) for job in jobs]
        winner = core.batch_receipt(self.db, FIRST)
        if winner["sha256"] == hashes(self.raw):
            self.assertEqual(replies, [self.receipt(), self.receipt(), None])
        else:
            self.assertEqual(winner, self.receipt(FIRST, contender, {**COUNTS, "orders": 4, "returns": 6}))
            self.assertEqual(replies, [None, None, winner])
        self.assertEqual(self.state()[0], 5)

    def test_links_and_database_source_collisions_preserve_bytes(self):
        source = self.folder / "prices.json"
        outside = self.work / "saved.json"
        source.rename(outside)
        source.symlink_to(outside)
        with self.assertRaises((OSError, ValueError)):
            self.run_batch()
        self.assertEqual(outside.read_bytes(), self.raw["prices"])
        self.assertFalse(self.db.exists())
        source.unlink()
        outside.rename(source)
        for target in (source, self.manifest):
            with self.subTest(target=target.name):
                original = target.read_bytes()
                with self.assertRaises((OSError, ValueError)):
                    runner.run_batch(target, self.folder)
                self.assertEqual(target.read_bytes(), original)
        self.legacy(4)
        before = self.state()
        for suffix in ("-journal", "-wal", "-shm"):
            sidecar = Path(str(self.db) + suffix)
            sidecar.hardlink_to(source)
            try:
                with self.subTest(suffix=suffix), self.assertRaises((OSError, ValueError)):
                    self.run_batch()
                self.assertEqual(sidecar.read_bytes(), self.raw["prices"])
            finally:
                sidecar.unlink()
        self.assertEqual(self.state(), before)

    def schedule(self, ticks, interval=1, wake=None):
        out = io.StringIO()
        with redirect_stdout(out), patch.object(runner, "time") as clock:
            clock.sleep.side_effect = wake
            code = runner.schedule(self.db, self.folder, ticks, interval)
        return code, [json.loads(line) for line in out.getvalue().splitlines()], clock.sleep.call_args_list

    def test_schedule_reads_every_tick_and_waits_only_between(self):
        system_sleep = time.sleep

        def republish(seconds):
            self.assertEqual(seconds, 3)
            self.assertIs(time.sleep, system_sleep, "SCHEDULER_CLOCK_ISOLATION")
            self.assertEqual(core.batch_receipt(self.db, FIRST), self.receipt())
            self.publish(SECOND, self.later())
        code, lines, waits = self.schedule(2, interval=3, wake=republish)
        self.assertEqual(code, 0)
        self.assertEqual([(r["tick"], r["status"], r["receipt"]["batch_id"]) for r in lines],
                         [(1, "ok", FIRST), (2, "ok", SECOND)], "FRESH_TICK")
        self.assertEqual(len(waits), 1, "WAIT_BETWEEN")
        self.assertEqual(lines[1]["receipt"]["warehouse_counts"]["orders"], 4)

    def test_schedule_retries_fresh_inputs_after_failure(self):
        self.manifest.write_bytes(b"{")
        code, lines, waits = self.schedule(2, wake=lambda _: self.publish())
        self.assertEqual(code, 0, "LAST_TICK_STATUS")
        self.assertEqual([(s["tick"], s["status"]) for s in lines], [(1, "error"), (2, "ok")])
        self.assertTrue(lines[0]["error"])
        self.assertEqual(lines[1]["receipt"], self.receipt())
        self.assertEqual(len(waits), 1)

    def test_schedule_final_failure_retains_successful_receipt(self):
        code, lines, waits = self.schedule(2, wake=lambda _: self.manifest.unlink())
        self.assertEqual(code, 1, "SCHEDULE_FINAL_ERROR")
        self.assertEqual([row["status"] for row in lines], ["ok", "error"])
        self.assertTrue(lines[1]["error"])
        self.assertEqual(core.batch_receipt(self.db, FIRST), self.receipt())
        self.assertEqual(len(waits), 1)

    def test_schedule_one_tick_and_cli_limits(self):
        code, lines, waits = self.schedule(1, interval=3600)
        self.assertEqual((code, lines), (0, [{"tick": 1, "status": "ok", "receipt": self.receipt()}]))
        self.assertEqual(len(waits), 0, "WAIT_BETWEEN")
        self.assertEqual(json.loads(self.cli("schedule", "--batch-dir", self.folder, "--ticks", 1,
                                             "--interval-seconds", 1)), lines[0])
        self.manifest.write_text("{}")
        self.cli("schedule", "--batch-dir", self.folder, "--ticks", 1, "--interval-seconds", 1, code=1)
        for ticks, seconds in ((0, 1), (61, 1), (1, 0), (1, 3601), (True, 1)):
            with self.subTest(ticks=ticks, seconds=seconds), self.assertRaises(ValueError):
                self.schedule(ticks, seconds)

    def test_writer_receives_exact_bytes_verified_before_publication_changed(self):
        captured_writer = core.ingest_batch
        def publish_then_write(db, batch_id, feeds):
            self.publish(SECOND, self.later())
            return captured_writer(db, batch_id, feeds)
        with patch.object(core, "ingest_batch", side_effect=publish_then_write):
            self.assertEqual(self.run_batch(), self.receipt(), "CAPTURED_BYTES")
        self.assertEqual(core.report(self.db)["kpis"]["orders"], 3)
        self.assertEqual(self.run_batch()["warehouse_counts"]["orders"], 4)

    def test_exact_manifest_limit_with_valid_json(self):
        document = self.manifest.read_bytes().ljust(65536, b" ")
        self.manifest.write_bytes(document)
        self.assertEqual(self.run_batch(), self.receipt())
        before = self.state()
        self.manifest.write_bytes(document + b" ")
        with self.assertRaises(ValueError, msg="MANIFEST_BYTE_LIMIT"):
            self.run_batch()
        self.assertEqual(self.state(), before)

    def test_receipt_lookup_never_creates_db_and_uses_read_only_connection(self):
        with self.assertRaises(core.InputError):
            core.batch_receipt(self.db, FIRST)
        self.assertFalse(self.db.exists())
        self.run_batch()
        initial = self.db.read_bytes()
        original_connect = sqlite3.connect
        modes = []
        def observe(database, *args, **kwargs):
            modes.append((database, kwargs.get("uri")))
            return original_connect(database, *args, **kwargs)
        with patch.object(core.sqlite3, "connect", side_effect=observe):
            self.assertEqual(core.batch_receipt(self.db, FIRST), self.receipt())
        self.assertTrue(modes)
        self.assertTrue(all("?mode=ro" in uri and is_uri for uri, is_uri in modes), "READ_ONLY_RECEIPT")
        self.assertEqual(self.db.read_bytes(), initial)

    def test_receipt_and_report_readers_have_distinct_query_scopes(self):
        self.run_batch()
        with core.reader(self.db) as read_facts:
            with self.assertRaises(sqlite3.DatabaseError, msg="LEDGER_ISOLATION"):
                read_facts.execute("SELECT receipt FROM batches").fetchall()
        stored_reader = core._stored_receipt
        def read_ledger(conn, batch_id):
            with self.assertRaises(sqlite3.DatabaseError, msg="LEDGER_ISOLATION"):
                conn.execute("SELECT order_id FROM orders").fetchall()
            return stored_reader(conn, batch_id)
        with patch.object(core, "_stored_receipt", side_effect=read_ledger):
            self.assertEqual(core.batch_receipt(self.db, FIRST), self.receipt())

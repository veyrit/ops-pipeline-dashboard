"""Independent checks of the synthetic workload and measured CLI evidence."""

from __future__ import annotations

import csv
import hashlib
import json
import os
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from scripts import benchmark, workload


ROOT = Path(__file__).resolve().parents[1]
NAMES = {"orders": "orders.csv", "prices": "prices.json", "inventory": "inventory.csv", "returns": "returns.csv"}
CODES = ("PRICE_MISMATCH", "MISSING_PRICE", "OUT_OF_STOCK", "LOW_STOCK", "MISSING_INVENTORY",
         "RETURN_EXCEEDS_ORDER", "RETURN_ORDER_MISSING")
PHASES = {"run_batch", "replay", "report", "snapshot"}


def first_report():
    return {
        "kpis": {"orders": 100, "units": 198, "gross_cents": 20202, "anomalies": 2},
        "alerts": [
            {"order_id": "O000-98", "code": "PRICE_MISMATCH", "observed_cents": 201, "expected_cents": 200},
            {"order_id": "O000-99", "code": "MISSING_PRICE", "observed_cents": 300, "expected_cents": None}
        ],
        "inventory": {"kpis": {"tracked_skus": 3, "on_hand_units": 6, "exceptions": 3}, "alerts": [
            {"sku": "A000", "as_of": "2026-12-02", "code": "OUT_OF_STOCK", "on_hand": 0, "reorder_point": 2},
            {"sku": "B000", "as_of": "2026-12-02", "code": "LOW_STOCK", "on_hand": 2, "reorder_point": 3},
            {"sku": "C000", "as_of": None, "code": "MISSING_INVENTORY", "on_hand": None, "reorder_point": None}
        ]},
        "returns": {"kpis": {"recognized_return_units": 3, "recognized_return_cents": 502,
                             "net_units": 195, "net_cents": 19700, "exception_orders": 2}, "alerts": [
            {"order_id": "O000-99", "code": "RETURN_EXCEEDS_ORDER", "returned_units": 2, "ordered_units": 1},
            {"order_id": "X000", "code": "RETURN_ORDER_MISSING", "returned_units": 1, "ordered_units": None}
        ]}
    }


def csv_rows(file):
    with file.open(encoding="utf-8", newline="") as source:
        return list(csv.DictReader(source))


class BenchmarkTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)

    def generate(self, name, blocks):
        dest = self.work / name
        workload.write_workload(dest, blocks)
        return dest

    def cli(self, *args):
        cmd = [sys.executable, "-B", "-m", "ops_pipeline", *map(str, args)]
        return subprocess.run(cmd, cwd=ROOT, env={**os.environ, "PYTHONPATH": ""}, capture_output=True,
                              check=True, timeout=30).stdout

    def actual_snapshot(self):
        feeds = self.generate("batch", 1)
        db = self.work / "warehouse.db"
        self.cli("run-batch", "--db", db, "--batch-dir", feeds)
        report = self.cli("report", "--db", db)
        snapshot = self.work / "snapshot"
        self.cli("snapshot", "--db", db, "--out", snapshot)
        self.assertEqual(json.loads(report), first_report(), "HAND_ORACLE")
        return snapshot, report

    def test_source_bytes_and_record_counts_at_second_special_block(self):
        feeds = self.generate("first", 11)
        replay = self.generate("second", 11)
        expected_names = set(NAMES.values()) | {"manifest.json"}
        self.assertEqual({p.name for p in feeds.iterdir()}, expected_names)
        self.assertEqual({p.name: p.read_bytes() for p in feeds.iterdir()}, {p.name: p.read_bytes() for p in replay.iterdir()})
        manifest = json.loads((feeds / "manifest.json").read_bytes())
        self.assertEqual(manifest, {"version": 1, "batch_id": "bench-0011", "sha256":
                         {role: hashlib.sha256((feeds / name).read_bytes()).hexdigest() for role, name in NAMES.items()}})
        orders = csv_rows(feeds / "orders.csv")
        prices = json.loads((feeds / "prices.json").read_bytes())
        inv = csv_rows(feeds / "inventory.csv")
        returns = csv_rows(feeds / "returns.csv")
        self.assertEqual([len(orders), len(prices), len(inv), len(returns)], [1100, 31, 53, 37], "WORKLOAD_COUNTS")
        by_id = {o["order_id"]: o for o in orders}
        self.assertEqual(len(by_id), len(orders))
        for key, units, cents in (("O000-98", 2, 201), ("O009-98", 2, 209), ("O010-98", 2, 211),
                                  ("O010-97", 2, 110), ("O010-99", 1, 310)):
            self.assertEqual((int(by_id[key]["quantity"]), int(by_id[key]["unit_cents"])), (units, cents),
                             "SPECIAL_BLOCK")
        self.assertEqual(sum(int(o["quantity"]) * int(o["unit_cents"]) for o in orders), 233094, "SOURCE_MONEY")
        counts = workload.expected_counts(11)
        self.assertEqual(counts, {"orders": 1100, "prices": 31, "inventory_snapshots": 53, "returns": 37})
        report = workload.expected_report(11)
        self.assertEqual(report["kpis"], {"orders": 1100, "units": 2178, "gross_cents": 233094, "anomalies": 4})
        self.assertEqual(report["inventory"]["kpis"], {"tracked_skus": 42, "on_hand_units": 192, "exceptions": 6})
        self.assertEqual(report["returns"]["kpis"], {"recognized_return_units": 33, "recognized_return_cents": 5669,
                         "net_units": 2145, "net_cents": 227425, "exception_orders": 4}, "EXPECTED_NET")

    def test_one_block_oracle_and_cli_snapshot(self):
        self.assertEqual(workload.expected_report(1), first_report(), "HAND_ORACLE")
        snapshot, report = self.actual_snapshot()
        meta = benchmark.verify_snapshot(snapshot, report, first_report())
        self.assertEqual(meta, {p.name: {"bytes": p.stat().st_size, "sha256": hashlib.sha256(p.read_bytes()).hexdigest()}
                                for p in snapshot.iterdir()})

    def test_benchmark_rejects_coherent_wrong_json(self):
        dest, raw = self.actual_snapshot()
        bad = json.loads(raw)
        bad["alerts"][0]["expected_cents"] = 201
        altered = (json.dumps(bad, separators=(",", ":"), sort_keys=True) + "\n").encode()
        (dest / "report.json").write_bytes(altered)
        with self.assertRaises(ValueError, msg="CHECK_REPORT_VALUES"):
            benchmark.verify_snapshot(dest, altered, first_report())

    def test_benchmark_rejects_chart_geometry_changed_in_both_copies(self):
        dest, raw = self.actual_snapshot()
        svg = (dest / "chart.svg").read_bytes()
        # Match the first actual nonzero chart bar, preserving all JSON values
        # and the exact byte agreement between embedded and standalone SVG.
        self.assertIn(b'width="200" height="19"', svg)
        altered = svg.replace(b'width="200" height="19"', b'width="199" height="19"', 1)
        page = (dest / "index.html").read_bytes()
        self.assertEqual(page.count(svg.strip()), 1)
        (dest / "index.html").write_bytes(page.replace(svg.strip(), altered.strip()))
        (dest / "chart.svg").write_bytes(altered)
        with self.assertRaises(ValueError, msg="VERIFY_SCALED_WIDTH"):
            benchmark.verify_snapshot(dest, raw, first_report())

    def test_benchmark_rejects_wrong_visible_card_or_exception(self):
        dest, raw = self.actual_snapshot()
        page = (dest / "index.html").read_bytes()
        for old, new in ((b'data-kpi="orders">100<', b'data-kpi="orders">999<'),
                         (b'data-field="observed_cents">201<', b'data-field="observed_cents">202<')):
            self.assertIn(old, page)
            (dest / "index.html").write_bytes(page.replace(old, new, 1))
            with self.assertRaises(ValueError, msg="CHECK_DASHBOARD_VALUES"):
                benchmark.verify_snapshot(dest, raw, first_report())

    def test_bounds_reject_invalid_values_before_creating_files(self):
        for blocks, reps in ((0, 1), (1001, 1), (1, 0), (1, 6), (True, 1), (1, True)):
            with self.subTest(blocks=blocks, repeats=reps), self.assertRaises(ValueError):
                benchmark.benchmark(blocks, reps)
        for blocks in (0, 1001, True):
            with self.assertRaises(ValueError):
                self.generate("invalid", blocks)
        self.assertFalse(list(self.work.iterdir()))

    def test_command_evidence_matches_actual_artifacts_and_raw_medians(self):
        args = [sys.executable, "-IB", str(ROOT / "scripts/benchmark.py"), "--blocks", "1", "--repeats", "3"]
        result = subprocess.run(args, cwd=self.work, capture_output=True, check=True, timeout=45)
        data = json.loads(result.stdout)
        self.assertEqual(set(data), {"version", "environment", "workload", "result", "timing"})
        self.assertEqual(data["version"], 1)
        env = data["environment"]
        for key, value in env.items():
            if key == "affinity_cpus":
                self.assertTrue(value is None or (type(value) is int and value > 0))
                continue
            if key in {"os_version", "os_id", "cpu_model"} and value is None:
                continue
            self.assertTrue(isinstance(value, str) and value)
        self.assertEqual(set(data["environment"]), {"implementation", "python", "sqlite", "system", "kernel", "machine",
                                                  "os_id", "os_version", "cpu_model", "affinity_cpus"})
        runtime = data["timing"]
        self.assertEqual((runtime["clock"], runtime["repeats"]), ("perf_counter_ns", 3))
        self.assertEqual(len(runtime["raw_ns"]), 3)
        for sample in runtime["raw_ns"]:
            self.assertEqual(set(sample), PHASES)
            self.assertTrue(all(type(ns) is int and ns > 0 for ns in sample.values()))
        median = {phase: statistics.median([s[phase] for s in runtime["raw_ns"]]) for phase in PHASES}
        self.assertEqual(runtime["median_ns"], median, "ACTUAL_RAW_MEDIANS")
        self.assertEqual(set(self.work.iterdir()), set())
        feeds = self.generate("recreate", 1)
        summary = data["workload"]
        self.assertEqual((summary["blocks"], summary["batch_id"], summary["total_rows"]), (1, "bench-0001", 111))
        rows = {"orders.csv": 100, "prices.json": 2, "inventory.csv": 4, "returns.csv": 5, "manifest.json": None}
        self.assertEqual(summary["files"], {p.name: {"bytes": p.stat().st_size, "sha256": hashlib.sha256(p.read_bytes()).hexdigest(),
                                                      "rows": rows[p.name]} for p in feeds.iterdir()})
        reported = data["result"]
        self.assertEqual(reported["warehouse_counts"], {"orders": 100, "prices": 2, "inventory_snapshots": 4, "returns": 5})
        expected = first_report()
        self.assertEqual(reported["kpis"], {"orders": expected["kpis"], "inventory": expected["inventory"]["kpis"],
                                           "returns": expected["returns"]["kpis"]})
        self.assertEqual(reported["alert_counts"], dict.fromkeys(CODES, 1))
        dest, raw = self.actual_snapshot()
        self.assertEqual(reported["snapshot"], {p.name: {"bytes": p.stat().st_size, "sha256": hashlib.sha256(p.read_bytes()).hexdigest()}
                                                for p in dest.iterdir()})
        receipt = self.cli("receipt", "--db", self.work / "warehouse.db", "--batch-id", "bench-0001")
        self.assertEqual(reported["receipt_sha256"], hashlib.sha256(receipt).hexdigest())

    def test_each_repetition_contains_one_fresh_warehouse(self):
        original = subprocess.run
        observed = []
        def watch(args, *pos, **kw):
            argv = [str(arg) for arg in args]
            if "--db" in argv:
                db = Path(argv[argv.index("--db") + 1])
                action = next((name for name in ("run-batch", "report", "snapshot") if name in argv), None)
                if action:
                    observed.append((action, db, db.exists()))
            return original(args, *pos, **kw)
        with patch.object(benchmark.subprocess, "run", side_effect=watch):
            benchmark.benchmark(1, 2)
        self.assertEqual([(name, existed) for name, _, existed in observed],
                         [("run-batch", False), ("run-batch", True), ("report", True), ("snapshot", True)] * 2,
                         "FRESH_REPETITIONS")
        for offset in (0, 4):
            self.assertEqual(len({db for _, db, _ in observed[offset:offset+4]}), 1)
        self.assertTrue(all(not db.exists() for _, db, _ in observed))

    def test_maximum_count_oracle(self):
        counts = workload.expected_counts(1000)
        self.assertEqual(counts, {"orders": 100000, "prices": 2900, "inventory_snapshots": 4900, "returns": 3200})
        self.assertEqual(sum(counts.values()), 111000)

    def test_failed_verification_leaves_work_directory_clean(self):
        with patch.object(tempfile, "tempdir", str(self.work)):
            with patch.object(benchmark, "verify_snapshot", side_effect=ValueError("synthetic validation failure")):
                with self.assertRaisesRegex(ValueError, "synthetic validation failure"):
                    benchmark.benchmark(1, 1)
        self.assertFalse(list(self.work.iterdir()))

    def test_measured_medians_and_between_trial_drift(self):
        # Select distinct synthetic observations deliberately so this check
        # distinguishes median, first, minimum, maximum and arithmetic mean.
        phase_names = ("run_batch", "replay", "report", "snapshot")
        observations = [{name: base + i for i, name in enumerate(phase_names)} for base in (25, 5, 10)]
        with patch.object(benchmark, "trial", side_effect=[({"fixed": 1}, s) for s in observations]):
            result = benchmark.benchmark(1, 3)
        self.assertEqual(result["timing"]["raw_ns"], observations)
        self.assertEqual(result["timing"]["median_ns"], observations[2], "MEDIAN_FROM_RAW")
        with patch.object(benchmark, "trial", side_effect=[({"digest": "one"}, observations[0]),
                                                           ({"digest": "two"}, observations[1])]):
            with self.assertRaises(ValueError, msg="IDENTICAL_TRIAL_OUTPUT"):
                benchmark.benchmark(1, 2)

    def test_byte_reproducible_generator_preserves_existing_destinations(self):
        dest = self.generate("sample", 1)
        original = {p.name: p.read_bytes() for p in dest.iterdir()}
        self.assertEqual(hashlib.sha256(original["manifest.json"]).hexdigest(),
                         "9ad037fc5a1f9f9471b9d9b0ec78db365f0dfc59078d1189fb2d54d04709603f")
        workload.write_workload(dest, 1)
        with self.assertRaises(ValueError):
            workload.write_workload(dest, 2)
        self.assertEqual({p.name: p.read_bytes() for p in dest.iterdir()}, original)

    def test_clock_brackets_command_and_preserves_phase_assignment(self):
        calls = []
        ticks = iter((1000, 1090))
        def clock():
            calls.append("clock")
            return next(ticks)
        def fake_run(*args, **kwargs):
            calls.append("process")
            return subprocess.CompletedProcess(args, 0, b"measured", b"")
        with patch.object(benchmark, "perf_counter_ns", side_effect=clock):
            with patch.object(benchmark.subprocess, "run", side_effect=fake_run):
                self.assertEqual(benchmark.invoke("report"), (b"measured", 90))
        self.assertEqual(calls, ["clock", "process", "clock"], "CLI_TIME_BRACKET")

        actual_invoke = benchmark.invoke
        durations = iter((110, 220, 330, 440, 550))  # receipt lookup is verification only
        def stamp(*args):
            output, _ = actual_invoke(*args)
            return output, next(durations)
        with patch.object(benchmark, "invoke", side_effect=stamp):
            evidence = benchmark.benchmark(1, 1)
        self.assertEqual(evidence["timing"]["raw_ns"], [
            {"run_batch": 110, "replay": 220, "report": 330, "snapshot": 440}
        ], "PHASE_ASSIGNMENT")
